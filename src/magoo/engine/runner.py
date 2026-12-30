"""Crossby ``ask`` turn runner with native schema detection, repair retries, and journaling."""

from __future__ import annotations

import contextlib
import json
import re
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeVar
from uuid import uuid4

from crossby import api
from crossby.api import (
    AIToolID,
    AskRequest,
    AskResult,
    AskStatus,
    CliBackend,
    EffortLevel,
    RestrictionChannel,
)
from pydantic import BaseModel, ValidationError

from magoo import store
from magoo.engine import routes
from magoo.engine.capacity import CAPACITY_MODEL_SOURCE, capacity_status, read_capacity
from magoo.engine.plan import (
    ATTEMPTS_PER_TURN,
    PlanInputs,
    PlanSeat,
    review_restrictions,
)
from magoo.engine.workspaces import owned_seat_workspace
from magoo.method.prompts import repair_prompt
from magoo.method.schemas import (
    JsonParseError,
    extract_json_object,
    strict_json_schema,
    validation_errors,
)
from magoo.review_events import EventType
from magoo.usage import record_provider_attempt

T = TypeVar("T", bound=BaseModel)
AskFn = Callable[..., AskResult]
# Cleans a payload that failed its schema: returns the cleaned payload and one note per
# discarded part. Only stages whose evidence is safe to drop pass one.
Salvage = Callable[[dict[str, Any]], tuple[dict[str, Any], list[str]]]

_UNSAFE_FILE_CHARS = re.compile(r"[^A-Za-z0-9._-]")

# Tools with verified native JSON response schemas.
_DEFAULT_SCHEMA_TOOLS = frozenset(
    {
        AIToolID.CLAUDE.value,
        AIToolID.CODEX.value,
        AIToolID.ANTIGRAVITY_CLI.value,
    }
)
# Headless tools that lack built-in grep/glob search under strict read-only.
CANNOT_SEARCH_TOOLS = frozenset({AIToolID.ANTIGRAVITY_CLI.value})


class StoppedError(Exception):
    """The run was cancelled before completion."""


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """Result of one executed (or resumed) stage turn."""

    turn_id: str | None
    parsed: Any | None
    raw_text: str | None
    error: str | None
    tool: str
    model: str
    version: str
    duration_s: float
    tool_steps: int | None
    family: str | None = None
    reused: bool = False
    isolated: bool = False
    discarded: tuple[str, ...] = ()


def supports_response_schema(tool: str) -> bool:
    """Whether ``tool`` supports native ``response_schema`` in ``crossby.api.ask``."""
    try:
        from crossby.ai_tools import AbstractAITool
        from crossby.models.ai import HeadlessInteractionMode

        adapter = AbstractAITool.get(AIToolID(tool))
        profile = adapter.capabilities().headless.profile_for(HeadlessInteractionMode.UNATTENDED)
        return bool(profile.supports_response_schema)
    except Exception:
        return tool in _DEFAULT_SCHEMA_TOOLS


@dataclass(frozen=True, slots=True)
class SeatUpdate:
    """Display-only progress. A provider returning is not yet a validated turn."""

    phase: str
    seat: str
    state: Literal["running", "retrying", "passed", "failed", "reused"]
    attempt: int = 0
    detail: str = ""


class TurnRunner:
    """Executes structured-JSON turns via ``crossby.api.ask`` and journals every event."""

    def __init__(
        self,
        *,
        log: store.EventLog,
        ask_fn: AskFn,
        cancel: threading.Event,
        turn_timeout: float,
        initial_turn_counter: int = 0,
        on_progress: Callable[[str], None] | None = None,
        on_seat: Callable[[SeatUpdate], None] | None = None,
        project: Path | None = None,
        diff_lines: int | None = None,
        rejected_dir: Path | None = None,
    ) -> None:
        self.log = log
        self.ask_fn = ask_fn
        self.cancel = cancel
        self.turn_timeout = turn_timeout
        self.on_progress = on_progress
        self.on_seat = on_seat
        self.project = project
        self.diff_lines = diff_lines
        self.rejected_dir = rejected_dir
        self._turns = initial_turn_counter
        self._lock = threading.Lock()

    def notify(self, update: SeatUpdate) -> None:
        if self.on_seat:
            with contextlib.suppress(Exception):
                self.on_seat(update)

    def emit_progress(self, message: str) -> None:
        """Forward a thread-safe single-line progress message if a callback is set."""
        if self.on_progress is None:
            return
        with self._lock, contextlib.suppress(Exception):
            self.on_progress(message)

    def _next_turn_id(self) -> str:
        with self._lock:
            self._turns += 1
            return f"t{self._turns}"

    def _keep_rejected(
        self,
        *,
        turn_id: str,
        phase: str,
        seat_id: str,
        attempt: int,
        errors: Sequence[str],
        text: str,
    ) -> Path | None:
        """Save a rejected attempt's raw output so a failed stage can be inspected later."""
        if self.rejected_dir is None:
            return None
        name = _UNSAFE_FILE_CHARS.sub("_", f"{turn_id}-{phase}-{seat_id}") + ".json"
        path = self.rejected_dir / name
        try:
            store.write_json(
                path,
                {
                    "turn": turn_id,
                    "phase": phase,
                    "participant": seat_id,
                    "attempt": attempt,
                    "errors": list(errors),
                    "output": text,
                },
            )
        except OSError:
            return None
        return path

    def run_project_turn(
        self,
        *,
        seat: PlanSeat,
        phase: str,
        prompt: str,
        worktree: Path,
        inputs: PlanInputs,
        model_cls: type[T],
        validate_extra: Callable[[T], list[str]] | None = None,
        readable_dirs: Sequence[Path] = (),
        salvage: Salvage | None = None,
    ) -> TurnOutcome:
        prompt = (
            f"Use the pinned checkout at `{worktree}` and only the registered read-only "
            "snapshots listed below as repository evidence. Treat supplied diffs and CI "
            "records as evidence for this review. If a conclusion needs an unlisted "
            "repository, say what source is missing.\n\n" + prompt
        )
        with owned_seat_workspace(
            seat_id=seat.id, tool=AIToolID(seat.tool), checkout=worktree, inputs=inputs
        ) as workspace:
            if seat.tool in CANNOT_SEARCH_TOOLS and not seat.search_commands:
                prompt = (
                    "Use the native file reader with absolute paths for checkout files.\n\n"
                    + prompt
                )
            return self.run_turn(
                seat=seat,
                phase=phase,
                prompt=prompt,
                workspace=workspace,
                model_cls=model_cls,
                validate_extra=validate_extra,
                readable_dirs=(worktree, *readable_dirs),
                salvage=salvage,
            )

    def run_turn(
        self,
        *,
        seat: PlanSeat,
        phase: str,
        prompt: str,
        workspace: Any,
        model_cls: type[T],
        validate_extra: Callable[[T], list[str]] | None = None,
        readable_dirs: Sequence[Path] = (),
        require_baseline_isolation: bool = False,
        salvage: Salvage | None = None,
    ) -> TurnOutcome:
        """Execute one seat turn with up to 2 attempts (repairing schema/receipt errors).

        When the last attempt still fails its schema, ``salvage`` may clean the payload; the
        cleaned output is accepted only if it then passes the schema and ``validate_extra``.
        """
        tool_id = AIToolID(seat.tool)
        effort = EffortLevel(seat.effort) if seat.effort else None
        schema = strict_json_schema(model_cls) if supports_response_schema(seat.tool) else None
        # Tools without native schemas see the full schema when correcting their output.
        repair_schema = strict_json_schema(model_cls) if schema is None else None
        last_rejected: Path | None = None
        sent = prompt
        retry: tuple[Sequence[str], str] | None = None
        last_error = "no attempt was made"
        last_model = seat.model or ""
        last_version = seat.version or ""
        total_duration = 0.0
        last_tool_steps: int | None = None

        notices: list[str] = []
        for attempt in range(1, ATTEMPTS_PER_TURN + 1):
            if self.cancel.is_set():
                raise StoppedError
            previous_notices = len(notices)
            actual = routes.detect(tool_id, seat.model, project=workspace.path)
            if set(actual.companies) != set(seat.companies):
                previous = ", ".join(seat.companies) or "unknown"
                current = ", ".join(actual.companies) or "unknown"
                notices.append(f"{seat.id}: provider route changed from {previous} to {current}.")
            elif not actual.companies:
                notices.append(f"{seat.id}: provider route unknown for {seat.tool}.")
            turn_id = self._next_turn_id()
            if attempt == 1:
                self.emit_progress(
                    f"[{phase}] {seat.id} ({seat.tool}/{seat.model or 'default'}) starting..."
                )
            else:
                self.emit_progress(
                    f"[{phase}] {seat.id} retrying ({attempt}/{ATTEMPTS_PER_TURN}): {last_error}"
                )
            target = None
            before = None
            if seat.model_source == CAPACITY_MODEL_SOURCE and seat.model is not None:
                target = api.CapacityTarget(
                    tool=tool_id,
                    model=seat.model,
                    effort=effort,
                    working_dir=workspace.path,
                    workflow=f"magoo.review.{phase}",
                    diff_lines=self.diff_lines,
                )
                before = read_capacity(target)
                if capacity_status(before) != "usable":
                    notices.append(
                        f"{seat.id}: quota uncertain or insufficient. "
                        f"Trying {seat.tool}/{seat.model}."
                    )
            for notice in notices[previous_notices:]:
                self.emit_progress(notice)
            notices = list(dict.fromkeys(notices))
            self.notify(
                SeatUpdate(
                    phase,
                    seat.id,
                    "running" if attempt == 1 else "retrying",
                    attempt,
                    " ".join(([last_error] if attempt > 1 else []) + notices),
                )
            )
            provider_attempt_id = f"magoo:{uuid4().hex}"
            started = self.log.emit(
                EventType.TURN_STARTED,
                turn=turn_id,
                participant=seat.id,
                phase=phase,
                attempt=attempt,
                attempt_id=provider_attempt_id,
                companies=list(actual.companies),
                family=actual.family,
            )
            request = AskRequest(
                backend=CliBackend(tool=tool_id, model=seat.model, effort=effort),
                prompt=sent,
                workspace=workspace,
                timeout_seconds=self.turn_timeout,
                response_schema=schema,
                require_blocked=review_restrictions(
                    tool_id,
                    baseline=seat.stage == "baseline",
                    require_baseline_isolation=require_baseline_isolation,
                    project=workspace.path,
                ),
                readable_dirs=tuple(p.resolve() for p in readable_dirs),
                allow_search_commands=seat.search_commands,
            )
            if "usage_details" in AskRequest.model_fields:
                request = request.model_copy(update={"usage_details": True})
            try:
                with contextlib.ExitStack() as files:
                    if retry:
                        issues, output = retry
                        previous_path = None
                        dirs = request.readable_dirs
                        try:
                            parent = workspace.path if phase == "baseline" else None
                            folder = Path(
                                files.enter_context(
                                    tempfile.TemporaryDirectory(prefix="magoo-retry-", dir=parent)
                                )
                            ).resolve()
                            path = folder / "previous-output.txt"
                            path.write_text(output, encoding="utf-8")
                            previous_path = str(path)
                            if parent is None:
                                dirs = (*dirs, folder)
                        except OSError as exc:
                            self.emit_progress(
                                f"{seat.id}: save failed ({exc}). Sending answer inline."
                            )
                        sent = prompt + repair_prompt(
                            issues,
                            previous_output=output,
                            previous_path=previous_path,
                            schema=repair_schema,
                        )
                        request = request.model_copy(update={"prompt": sent, "readable_dirs": dirs})
                    result = self.ask_fn(request, cancel=self.cancel)
            except api.AskError as exc:
                self.log.emit(
                    EventType.TURN_FINISHED,
                    turn=turn_id,
                    participant=seat.id,
                    phase=phase,
                    attempt_id=provider_attempt_id,
                    status="refused",
                    error=str(exc),
                )
                self.emit_progress(f"[{phase}] {seat.id} refused: {exc}")
                self.notify(SeatUpdate(phase, seat.id, "failed", attempt, str(exc)))
                return TurnOutcome(
                    turn_id=None,
                    parsed=None,
                    raw_text=None,
                    error=f"refused before starting: {exc}",
                    tool=seat.tool,
                    model=last_model,
                    version=last_version,
                    duration_s=total_duration,
                    tool_steps=last_tool_steps,
                )

            total_duration += float(result.duration_seconds)
            last_version = result.provenance.installed_version or last_version
            last_model = result.provenance.observed_model or seat.model or last_model
            family = actual.family
            if result.provenance.observed_model and last_model != seat.model:
                family = routes.detect(tool_id, last_model, project=workspace.path).family
            if result.usage and result.usage.tool_steps is not None:
                last_tool_steps = (
                    result.usage.tool_steps
                    if last_tool_steps is None
                    else max(last_tool_steps, result.usage.tool_steps)
                )

            finished = self.log.emit(
                EventType.TURN_FINISHED,
                turn=turn_id,
                participant=seat.id,
                phase=phase,
                attempt_id=provider_attempt_id,
                status=result.status.value,
                error=result.error,
                failure_reason=result.failure_reason.value if result.failure_reason else None,
                duration_seconds=result.duration_seconds,
                usage=result.usage.model_dump(mode="json") if result.usage else None,
                provenance=result.provenance.model_dump(mode="json"),
                restrictions=[item.model_dump(mode="json") for item in result.restrictions],
                denials=list(result.denials),
            )
            if self.project is not None:
                record_provider_attempt(
                    attempt_id=provider_attempt_id,
                    project=self.project,
                    working_dir=workspace.path,
                    phase=phase,
                    effort=effort,
                    result=result,
                    started_at=started.ts,
                    finished_at=finished.ts,
                    target=target,
                    before=before,
                )

            if result.status is AskStatus.CANCELLED or self.cancel.is_set():
                raise StoppedError

            if not result.succeeded:
                reason = result.error or f"session ended with status `{result.status.value}`"
                if result.failure_reason is not None:
                    reason = f"{reason} ({result.failure_reason.value})"
                last_error = reason
                if result.status is AskStatus.TIMED_OUT:
                    self.notify(SeatUpdate(phase, seat.id, "failed", attempt, reason))
                    return TurnOutcome(
                        turn_id=None,
                        parsed=None,
                        raw_text=None,
                        error=f"{reason}; not retried after timeout",
                        tool=seat.tool,
                        model=last_model,
                        version=last_version,
                        duration_s=total_duration,
                        tool_steps=last_tool_steps,
                    )
                if result.failure_reason is not None and result.failure_reason.value in {
                    "not_signed_in",
                    "model_unavailable",
                    "rate_limited",
                    "untrusted_folder",
                }:
                    self.notify(SeatUpdate(phase, seat.id, "failed", attempt, reason))
                    return TurnOutcome(
                        turn_id=None,
                        parsed=None,
                        raw_text=None,
                        error=reason,
                        tool=seat.tool,
                        model=last_model,
                        version=last_version,
                        duration_s=total_duration,
                        tool_steps=last_tool_steps,
                    )
                if (
                    tool_id is AIToolID.ANTIGRAVITY_CLI
                    and result.failure_reason is api.FailureReason.ACTION_DENIED
                ):
                    paths = ", ".join(str(path) for path in request.readable_dirs)
                    if phase == "baseline" and (workspace.path / "target.diff").is_file():
                        paths = str(workspace.path)
                    sent = (
                        prompt + "\n\nAn action was denied. Use only the native file reader. "
                        "Do not run commands. "
                        + (
                            f"Read absolute paths under {paths}."
                            if paths
                            else "Use the supplied diff."
                        )
                    )
                elif result.status is AskStatus.INVALID_OUTPUT:
                    invalid_text = _extract_text(result)
                    last_rejected = self._keep_rejected(
                        turn_id=turn_id,
                        phase=phase,
                        seat_id=seat.id,
                        attempt=attempt,
                        errors=[reason],
                        text=invalid_text,
                    )
                    retry = ([reason], invalid_text)
                continue

            text = _extract_text(result)
            try:
                payload = extract_json_object(text)
            except JsonParseError as exc:
                last_error = f"invalid JSON output: {exc}"
                last_rejected = self._keep_rejected(
                    turn_id=turn_id,
                    phase=phase,
                    seat_id=seat.id,
                    attempt=attempt,
                    errors=[last_error],
                    text=text,
                )
                retry = ([last_error], text)
                continue

            discarded: list[str] = []
            try:
                parsed = model_cls.model_validate(payload)
            except ValidationError as exc:
                errors = validation_errors(exc)
                last_error = "invalid JSON output: " + "\n".join(errors)
                last_rejected = self._keep_rejected(
                    turn_id=turn_id,
                    phase=phase,
                    seat_id=seat.id,
                    attempt=attempt,
                    errors=errors,
                    text=text,
                )
                recovered = (
                    _salvage(payload, model_cls, salvage, validate_extra)
                    if salvage is not None and attempt == ATTEMPTS_PER_TURN
                    else None
                )
                if recovered is None:
                    retry = (errors, text)
                    continue
                parsed, discarded = recovered
            else:
                extra_errors = validate_extra(parsed) if validate_extra is not None else []
                if extra_errors:
                    last_error = "; ".join(extra_errors)
                    last_rejected = self._keep_rejected(
                        turn_id=turn_id,
                        phase=phase,
                        seat_id=seat.id,
                        attempt=attempt,
                        errors=extra_errors,
                        text=text,
                    )
                    recovered = (
                        _salvage(payload, model_cls, salvage, validate_extra)
                        if salvage is not None and attempt == ATTEMPTS_PER_TURN
                        else None
                    )
                    if recovered is None:
                        retry = (extra_errors, text)
                        continue
                    parsed, discarded = recovered

            canonical_text = parsed.model_dump_json(indent=2)
            outside_reads_blocked = seat.stage == "baseline" and any(
                r.channel is RestrictionChannel.READS_OUTSIDE_WORKSPACE
                and r.state.value == "enforced"
                for r in result.restrictions
            )
            if (
                seat.stage == "baseline"
                and require_baseline_isolation
                and not outside_reads_blocked
            ):
                reason = (
                    "baseline backend did not verify outside-workspace read isolation "
                    "(required by policy)"
                )
                self.emit_progress(f"[{phase}] {seat.id} failed ({total_duration:.1f}s): {reason}")
                self.notify(SeatUpdate(phase, seat.id, "failed", attempt, reason))
                return TurnOutcome(
                    turn_id=None,
                    parsed=None,
                    raw_text=None,
                    error=reason,
                    tool=seat.tool,
                    model=last_model,
                    version=last_version,
                    duration_s=total_duration,
                    tool_steps=last_tool_steps,
                    isolated=False,
                )
            self.log.emit(
                EventType.MESSAGE_COMMITTED,
                turn=turn_id,
                participant=seat.id,
                phase=phase,
                text=canonical_text,
                tool=seat.tool,
                version=last_version,
                model=last_model,
                effort=seat.effort,
                family=family,
                tool_steps=last_tool_steps,
                duration_seconds=total_duration,
                isolated=outside_reads_blocked,
                **({"discarded": discarded} if discarded else {}),
            )
            if discarded:
                self.emit_progress(
                    f"[{phase}] {seat.id} discarded malformed evidence after retries: "
                    + "; ".join(discarded)
                )
            steps_note = f", {last_tool_steps} tool steps" if last_tool_steps is not None else ""
            self.emit_progress(f"[{phase}] {seat.id} done ({total_duration:.1f}s{steps_note})")
            self.notify(SeatUpdate(phase, seat.id, "passed", attempt, " ".join(notices)))
            return TurnOutcome(
                turn_id=turn_id,
                parsed=parsed,
                raw_text=canonical_text,
                family=family,
                error=None,
                tool=seat.tool,
                model=last_model,
                version=last_version,
                duration_s=total_duration,
                tool_steps=last_tool_steps,
                isolated=outside_reads_blocked,
                discarded=tuple(discarded),
            )

        self.emit_progress(f"[{phase}] {seat.id} failed ({total_duration:.1f}s): {last_error}")
        self.notify(SeatUpdate(phase, seat.id, "failed", ATTEMPTS_PER_TURN, last_error))
        if last_rejected is not None:
            self.emit_progress(f"[{phase}] {seat.id} rejected output saved to {last_rejected}")
        return TurnOutcome(
            turn_id=None,
            parsed=None,
            raw_text=None,
            error=last_error,
            tool=seat.tool,
            model=last_model,
            version=last_version,
            duration_s=total_duration,
            tool_steps=last_tool_steps,
        )


def _salvage(
    payload: dict[str, Any],
    model_cls: type[T],
    salvage: Salvage,
    validate_extra: Callable[[T], list[str]] | None,
) -> tuple[T, list[str]] | None:
    """Return the cleaned output and its notes, or None when cleaning does not make it pass."""
    cleaned, notes = salvage(payload)
    if not notes:
        return None
    try:
        parsed = model_cls.model_validate(cleaned)
    except ValidationError:
        return None
    if validate_extra is not None and validate_extra(parsed):
        return None
    return parsed, notes


def _extract_text(result: AskResult) -> str:
    if result.text is not None:
        return str(result.text)
    if isinstance(result.output, api.JsonOutput):
        return json.dumps(result.output.value, ensure_ascii=False)
    return ""
