"""Project-spanning usage reports and shared provider attempt accounting."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path

from crossby import api
from pydantic import ValidationError

from magoo import store
from magoo.review_events import ConversationEvent, EventType

_LOG = logging.getLogger(__name__)
USAGE_METRICS = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "total_tokens",
    "premium_requests",
    "reported_cost_usd",
)


def finished_attempts(events: Sequence[ConversationEvent]) -> Iterator[ConversationEvent]:
    """Yield each completed provider attempt once, including failed attempts."""
    seen: set[tuple[str, str]] = set()
    for event in events:
        if event.type is not EventType.TURN_FINISHED or event.data.get("status") == "refused":
            continue
        identity = str(event.data.get("attempt_id") or event.seq)
        key = event.run_id, identity
        if key not in seen:
            seen.add(key)
            yield event


def recorded_usage(event: ConversationEvent) -> dict[str, int | float]:
    raw = event.data.get("usage")
    if not isinstance(raw, dict) or raw.get("scope", "invocation") != "invocation":
        return {}
    return {
        field: value for field in USAGE_METRICS if (value := _quantity(raw.get(field))) is not None
    }


def _quantity(value: object) -> int | float | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, float) and isfinite(value) and value >= 0:
        return value
    return None


def project_key(path: Path) -> str:
    try:
        return str(api.resolve_usage_project(path))
    except api.UsageHistoryError:
        return str(path.resolve())


@dataclass
class UsageGroup:
    project: str
    tool: str
    model: str | None
    effort: str | None
    role: str | None
    attempts: int = 0
    seconds: float = 0.0
    totals: dict[str, int | float | None] = field(
        default_factory=lambda: dict.fromkeys(USAGE_METRICS)
    )
    reported_attempts: dict[str, int] = field(default_factory=dict)

    def add(self, event: ConversationEvent) -> None:
        self.attempts += 1
        duration = _quantity(event.data.get("duration_seconds"))
        if duration is not None:
            self.seconds += duration
            self.reported_attempts["duration_seconds"] = (
                self.reported_attempts.get("duration_seconds", 0) + 1
            )
        for metric, value in recorded_usage(event).items():
            self.totals[metric] = (self.totals[metric] or 0) + value
            self.reported_attempts[metric] = self.reported_attempts.get(metric, 0) + 1


def _label(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def review_usage(
    *,
    gaps: dict[str, int] | None = None,
    project: Path | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[UsageGroup]:
    """Report local journals across repos and worktrees, with a UTC start date filter."""
    selected = project_key(project) if project is not None else None
    projects: dict[str, str] = {}
    groups: dict[tuple[str, str, str | None, str | None, str | None], UsageGroup] = {}
    for path in sorted((store.home() / "projects").glob("*/runs/*/plan.json")):
        if not path.parent.name.isdigit():
            continue
        try:
            plan = store.read_json(path)
        except (store.StoreError, OSError):
            if gaps is not None and selected is None:
                gaps["skipped_journals"] += 1
            continue
        if not isinstance(plan, dict):
            if gaps is not None and selected is None:
                gaps["skipped_journals"] += 1
            continue
        source = _label(plan.get("root"))
        if source is not None and Path(source).is_absolute():
            if source not in projects:
                projects[source] = project_key(Path(source))
            key = projects[source]
        else:
            key = path.parents[2].name
        if selected is not None and selected != key:
            continue
        try:
            journal = path.with_name("events.jsonl")
            events = store.read_events(journal)
            if gaps is not None:
                with journal.open("rb") as stream:
                    gaps["skipped_records"] += max(
                        0, sum(1 for line in stream if line.strip()) - len(events)
                    )
        except (store.StoreError, OSError):
            if gaps is not None:
                gaps["skipped_journals"] += 1
            continue
        snapshots = plan.get("seats")
        seats = {
            str(seat.get("id")): seat
            for seat in (snapshots if isinstance(snapshots, list) else [])
            if isinstance(seat, dict)
        }
        starts = {
            (event.run_id, identity): event.ts
            for event in events
            if event.type is EventType.TURN_STARTED
            if (identity := _label(event.data.get("attempt_id")) or _label(event.data.get("turn")))
            is not None
        }
        for event in finished_attempts(events):
            identity = _label(event.data.get("attempt_id")) or _label(event.data.get("turn"))
            timestamp = starts.get((event.run_id, identity), event.ts) if identity else event.ts
            if timestamp.utcoffset() is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            if (since is not None and timestamp < since) or (
                until is not None and timestamp >= until
            ):
                continue
            if gaps is not None and (not identity or (event.run_id, identity) not in starts):
                gaps["finish_time_fallbacks"] += 1
            raw_provenance = event.data.get("provenance")
            provenance = raw_provenance if isinstance(raw_provenance, dict) else {}
            seat = seats.get(str(event.data.get("participant")), {})
            tool = _label(provenance.get("tool")) or _label(seat.get("tool")) or "unknown"
            model = (
                _label(provenance.get("observed_model"))
                or _label(provenance.get("requested_model"))
                or _label(seat.get("model"))
            )
            effort = _label(seat.get("effort"))
            role = _label(event.data.get("phase"))
            group_key = key, tool, model, effort, role
            if group_key not in groups:
                groups[group_key] = UsageGroup(*group_key)
            groups[group_key].add(event)
    return [
        groups[key] for key in sorted(groups, key=lambda key: tuple(value or "" for value in key))
    ]


def record_provider_attempt(
    *,
    attempt_id: str,
    project: Path,
    working_dir: Path,
    phase: str,
    effort: api.EffortLevel | None,
    result: api.AskResult,
    started_at: datetime,
    finished_at: datetime,
    target: api.CapacityTarget | None = None,
    before: api.CapacityPreview | None = None,
) -> None:
    """Share an attempt after its outcome has been saved to Magoo's journal."""
    try:
        native = result.provenance
        attempt = api.UsageAttempt(
            attempt_id=attempt_id,
            app="magoo",
            workflow=f"magoo.review.{phase}",
            project=project,
            working_dir=working_dir.resolve(),
            tool=native.tool,
            model=native.observed_model or native.requested_model,
            effort=effort,
            started_at=started_at,
            finished_at=finished_at,
            outcome=result.status.value,
            usage=api.RunUsage.model_validate(result.usage.model_dump()) if result.usage else None,
            diff_lines=target.diff_lines if target is not None else None,
        )
        if (
            target is not None
            and before is not None
            and result.status is not api.AskStatus.CANCELLED
        ):
            try:
                from magoo.engine.capacity import read_capacity

                after = read_capacity(target, estimate=False)
                charges = api.measure_capacity_charges(attempt, before, after)
                attempt = attempt.model_copy(update={"quota_charges": charges})
            except (api.UsageHistoryError, OSError, ValidationError) as exc:
                _LOG.warning("Could not measure review quota (%s)", type(exc).__name__)
        api.record_usage_attempt(attempt)
    except (api.UsageHistoryError, OSError, ValidationError) as exc:
        _LOG.warning("Could not record review usage (%s)", type(exc).__name__)
