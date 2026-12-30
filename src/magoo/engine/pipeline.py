"""Multi-stage review pipeline with verifiable receipts, parallel lenses, --prior, and resume."""

from __future__ import annotations

import base64
import contextlib
import difflib
import json
import os
import stat
import tempfile
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from crossby import api
from pydantic import ValidationError

from magoo import store
from magoo.engine import receipts as rc
from magoo.engine import routes
from magoo.engine.plan import (
    Plan,
    PlanError,
    PlanInputs,
    PlanSeat,
    capture_target_material,
    restore_mcp_definitions,
    verify_target_material,
)
from magoo.engine.runner import (
    CANNOT_SEARCH_TOOLS,
    AskFn,
    SeatUpdate,
    StoppedError,
    TurnOutcome,
    TurnRunner,
)
from magoo.engine.workspaces import review_directory
from magoo.findings import evidence as ev
from magoo.findings.models import (
    Disagreement,
    Failure,
    Finding,
    HistoryEntry,
    Objection,
    Position,
    ResolvedEvidence,
    ReviewCheckpoint,
    RunOutcome,
    Status,
    TurnRef,
    Unclassified,
)
from magoo.findings.policy import EXIT_GATE_FAILED, EXIT_HARNESS_ERROR, apply_policy, exit_code_for
from magoo.method import artifacts as art
from magoo.method import prompts
from magoo.method.lenses import resolve_lens
from magoo.method.prompts import ConfirmedDraft, IndexedDraft
from magoo.method.schemas import (
    BaselineConcern,
    BaselineOutput,
    ChallengeOutput,
    ChallengeVerdict,
    CIEvidenceRef,
    ClassifiedFinding,
    DigOutput,
    FinalChallengeOutput,
    FinalChallengeVerdict,
    PriorVerdictItem,
    QuickChallengeClassifyOutput,
    ReconcileClassifyOutput,
    ReconciliationSection,
    ReviewerOutput,
    discard_malformed_challenge_evidence,
)
from magoo.recipes.models import PRIORITY_ORDER, Priority, ReportingPolicy, ResolvedRunConfig
from magoo.recipes.related import RelatedRepository, snapshot_id_for
from magoo.report.diff import DiffIndex
from magoo.report.walk import parse_anchor
from magoo.review_events import EventType
from magoo.sandbox import related as related_snapshots
from magoo.sandbox.worktree import Sandbox, create_detached_worktree, write_untracked_snapshot
from magoo.targets.base import ReviewTarget, UntrackedSnapshot
from magoo.targets.ci import CISnapshot, verify_ci_evidence
from magoo.usage import finished_attempts, recorded_usage

log = structlog.get_logger(__name__)

_MAX_INLINE_BASELINE_DIFF_BYTES = 180_000
_MAX_PRIOR_DIFF_LINES = 400
_MAX_PARALLEL_SEATS = 5


@dataclass(slots=True)
class SessionResult:
    """Outcome of a completed, partial, or failed review run."""

    run_id: int
    exit_code: int
    run_dir: Path
    plan: Plan
    receipts: rc.RunReceipts
    outcome: RunOutcome | None = None
    target: ReviewTarget | None = None
    config: ResolvedRunConfig | None = None

    @property
    def trustworthy(self) -> bool:
        return self.receipts.overall_passed and self.outcome is not None

    @property
    def checkpoint(self) -> ReviewCheckpoint | None:
        if self.trustworthy:
            return None
        return ev.load_checkpoint(self.run_dir, self.run_id, self.plan.plan_id)


def _checkpoint(
    run: store.RunFolder,
    plan: Plan,
    phase: str,
    *,
    outcome: RunOutcome | None = None,
    confirmed: Sequence[ConfirmedDraft] = (),
) -> None:
    saved = ReviewCheckpoint(
        run=run.id,
        plan_id=plan.plan_id,
        revision=plan.target.checkout_revision or "",
        phase=phase,
        outcome=outcome,
        unclassified=[
            Unclassified(
                id=item.draft.id,
                title=item.draft.title,
                location=item.draft.location,
                evidence=item.draft.evidence + "\n" + item.verdict.challenge,
            )
            for item in confirmed
        ],
    )
    store.write_json(run.checkpoint, saved.model_dump(mode="json"))


def prepare_run(
    *,
    repo_root: Path,
    target: ReviewTarget,
    config: ResolvedRunConfig,
    plan: Plan,
    inputs: PlanInputs,
) -> store.RunFolder:
    """Create a numbered run folder with frozen plan, diff, context, and resume metadata."""
    run = store.create_run(repo_root)
    store.write_json(run.plan, plan.dump())
    store.write_json(run.inputs, inputs.model_dump(mode="json"))
    run.diff.write_text(target.diff, encoding="utf-8")

    # Persist target metadata needed for resume and decoupled `magoo post`.
    target_meta: dict[str, Any] = {
        "kind": target.kind,
        "label": target.label,
        "slug": target.slug,
        "base": target.base,
        "checkout_ref": target.checkout_ref,
        **capture_target_material(target),
        "pull_request": plan.target.pull_request,
        "keep_worktree": config.keep_worktree,
        "extra_repos": [
            {
                "name": r.name,
                "revision": r.revision,
                "snapshot_id": r.snapshot_id,
                "source_root": str(r.source_root),
            }
            for r in config.extra_repos
        ],
    }
    store.write_json(run.target_meta, target_meta)

    context_text = art.render_context_md(
        target=target,
        worktree_path=str(run.worktree),
        release_context=config.release_context,
        recipe_name=plan.recipe,
    )
    run.context_md.write_text(context_text, encoding="utf-8")
    run.update_state(
        status="starting",
        started=store.now(),
        recipe=plan.recipe,
        target=f"{target.kind}: {target.label}",
        pid=None,
    )
    return run


def _load_ci_snapshot(meta: dict[str, Any]) -> CISnapshot | None:
    raw = meta.get("ci_snapshot")
    if not isinstance(raw, dict):
        return None
    try:
        return CISnapshot.model_validate(raw)
    except ValueError:
        return None


@store.lock_review
def execute_run(
    run: store.RunFolder,
    *,
    ask: AskFn = api.ask,
    cancel: threading.Event | None = None,
    resume: bool = False,
    target: ReviewTarget | None = None,
    config: ResolvedRunConfig | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_seat: Callable[[SeatUpdate], None] | None = None,
) -> SessionResult:
    """Execute (or resume) a prepared run folder end-to-end with verified stage receipts."""
    stop_event = cancel or threading.Event()
    plan = Plan.model_validate(store.read_json(run.plan))
    if resume:
        state = run.read_state()
        if state.get("status") == "done":
            saved_result = ev.load_completed_outcome(run)
            saved_receipts = rc.RunReceipts.model_validate(store.read_json(run.receipts))
            code = exit_code_for(receipts_passed=True, outcome=saved_result)
            return SessionResult(run.id, code, run.path, plan, saved_receipts, outcome=saved_result)
    if plan.repo_workspace != "owned":
        raise PlanError(
            "Preview and start a new review. This saved plan predates owned workspaces."
        )
    inputs = PlanInputs.model_validate(store.read_json(run.inputs))
    meta = store.read_json(run.target_meta)
    repo_root = Path(plan.root)
    reporting = ReportingPolicy.model_validate(plan.reporting)
    diff_text = run.diff.read_text(encoding="utf-8")
    event_log = store.EventLog(run.events, run_id=str(run.id))

    # Restore previously committed stage outputs when resuming.
    kept_turns, max_turn_num = _restore_committed(run) if resume else ({}, 0)
    runner = TurnRunner(
        log=event_log,
        ask_fn=ask,
        cancel=stop_event,
        turn_timeout=plan.turn_timeout,
        initial_turn_counter=max_turn_num,
        on_progress=on_progress,
        on_seat=on_seat,
        project=repo_root,
        diff_lines=len(diff_text.splitlines()),
        rejected_dir=run.rejected_outputs,
    )

    def _progress(msg: str) -> None:
        if on_progress is not None:
            with contextlib.suppress(Exception):
                on_progress(msg)

    receipts = rc.RunReceipts(
        recipe=plan.recipe,
        scoped_lenses=list(plan.scoped_lenses),
        require_baseline_isolation=plan.require_baseline_isolation,
    )
    if resume and run.receipts.is_file():
        with contextlib.suppress(Exception):
            receipts = rc.RunReceipts.model_validate(store.read_json(run.receipts))
            receipts.require_baseline_isolation = plan.require_baseline_isolation

    if plan.requires_full_phases and plan.combine_challenge_and_classify:
        raise ValueError("The saved plan combines stages that must run separately.")

    sandbox: Sandbox | None = None
    snapshots: related_snapshots.RelatedSnapshots | None = None
    outcome: RunOutcome | None = None

    try:
        run.update_state(status="running", pid=os.getpid(), reason=None, ended=None, exit_code=None)
        if resume:
            event_log.emit(EventType.CONVERSATION_CONTINUED, run=run.id, plan_id=plan.plan_id)
        else:
            from magoo.ui.execution import estimate

            event_log.emit(
                EventType.CONVERSATION_STARTED,
                estimate=estimate(repo_root, plan),
                run=run.id,
                plan_id=plan.plan_id,
                recipe=plan.recipe,
                prior=plan.prior,
                target=plan.target.model_dump(mode="json"),
                participants=[s.model_dump(mode="json") for s in plan.seats],
            )
        restore_mcp_definitions(plan, inputs, repo_root)
        verify_target_material(plan, meta, diff_text)

        ci_snapshot = _load_ci_snapshot(meta)
        ci_block = ci_snapshot.render_context_block() if ci_snapshot is not None else ""
        reviewer_ci_block = (
            ci_snapshot.render_context_block(cite_evidence=False) if ci_snapshot is not None else ""
        )
        if ci_snapshot is not None:
            receipts.ci_status = ci_snapshot.status
            receipts.ci_commit_sha = ci_snapshot.reviewed_commit_sha
            receipts.ci_counts = {str(k): v for k, v in ci_snapshot.counts().items()}
        else:
            receipts.ci_status = "missing"
            receipts.ci_commit_sha = plan.target.checkout_revision or str(
                meta.get("checkout_ref") or ""
            )
            receipts.ci_counts = {"passing": 0, "failing": 0, "stale": 0, "missing": 0}

        snapshots, related_pairs = _restore_related_snapshots(plan, meta)
        related_dirs = [Path(path) for _, path in related_pairs]

        # Create detached disposable worktree and apply local/stash changes if any.
        if run.worktree.exists():
            Sandbox(path=run.worktree, repo_root=repo_root, keep=False).cleanup()
        checkout_revision = plan.target.checkout_revision or str(meta["checkout_ref"])
        create_detached_worktree(repo_root, run.worktree, checkout_revision)
        sandbox = Sandbox(
            path=run.worktree,
            repo_root=repo_root,
            keep=plan.keep_worktree
            if plan.keep_worktree is not None
            else bool(meta.get("keep_worktree", False)),
        )
        _materialize_meta(meta, run.worktree)
        if plan.requires_full_phases:
            context_bytes = run.context_md.read_bytes()
            receipts.context_sha256 = store.sha256(context_bytes) if context_bytes.strip() else ""
        earlier_findings: list[Finding] = []
        prior_files: dict[str, str | None] = {}
        prior_diff = None
        if plan.prior is not None:
            prior_folder = store.RunFolder(repo_root, plan.prior)
            prior_outcome = ev.load_completed_outcome(prior_folder)
            earlier_findings = [
                f.model_copy(update={"new": False, "remarks": []})
                for f in (prior_outcome.raw_findings or prior_outcome.findings)
            ]
            prior_files = ev.material_files(prior_folder)
            if prior_folder.diff.is_file():
                prior_diff = prior_folder.diff.read_text(encoding="utf-8", errors="replace")
        touched = [*_finding_paths(earlier_findings), *meta.get("files", []), *prior_files]
        if plan.prior is not None:
            from magoo.git.repo import GitError, run_git

            with contextlib.suppress(store.StoreError, GitError):
                previous = store.read_json(prior_folder.target_meta)
                touched.extend(previous.get("files", []))
                if prior_revision := previous.get("checkout_ref"):
                    changed = run_git(
                        "diff",
                        "--name-only",
                        "--no-renames",
                        "-z",
                        prior_revision,
                        checkout_revision,
                        "--",
                        cwd=repo_root,
                        text=False,
                    )
                    for path in changed.stdout.split(b"\0"):
                        if path:
                            with contextlib.suppress(UnicodeDecodeError):
                                touched.append(path.decode("utf-8"))
            missing = set(touched).difference(prior_files)
            if missing:
                prior_files.update(_recover_files(prior_folder, missing))
        current_files = _snapshot_touched_files(run, run.worktree, touched, checkout_revision)

        # Precompute file list once for Antigravity CLI seats.
        file_list_cache: tuple[list[str], int] | None = None

        def _files_for(seat: PlanSeat) -> tuple[list[str], int] | None:
            nonlocal file_list_cache
            if seat.tool not in CANNOT_SEARCH_TOOLS or seat.search_commands:
                return None
            if file_list_cache is None:
                file_list_cache = store.project_files(run.worktree, 300)
            return file_list_cache

        target_summary = (
            f"{plan.target.kind} — {plan.target.label} "
            f"(base `{plan.target.base or 'unspecified'}`, {plan.target.files_changed} file(s))"
        )
        omissions = [(str(o["path"]), str(o["reason"])) for o in meta.get("omissions") or []]

        # ------------------------------------------------------------------
        # STAGE 1: Parallel Blind Baseline (Phase 0) + Lens Reviewers (Phases 2-4)
        # ------------------------------------------------------------------
        baseline_seat = next((s for s in plan.seats if s.stage == "baseline"), None)
        reviewer_seats = [s for s in plan.seats if s.stage == "reviewer"]

        saved_first_turns = [receipts.baseline.turn_id, *(r.turn_id for r in receipts.reviewers)]

        baseline_output: BaselineOutput | None = None
        baseline_turn_id = ""
        observed_families: dict[str, str | None] = {}
        reviewer_outputs: dict[str, ReviewerOutput] = {}
        reviewer_turns: dict[str, str] = {}
        stage1_failures: list[Failure] = []

        def _run_baseline() -> tuple[BaselineOutput | None, TurnOutcome | None]:
            if baseline_seat is None:
                return None, None
            reused = _try_reuse(kept_turns, "baseline", "baseline", BaselineOutput)
            if reused is not None and (not plan.require_baseline_isolation or reused.isolated):
                runner.notify(SeatUpdate("baseline", baseline_seat.id, "reused"))
                return reused.parsed, reused
            with review_directory(run.worktree) as empty_path:
                diff_bytes = len(diff_text.encode("utf-8"))
                diff_file_name: str | None = None
                if diff_bytes > _MAX_INLINE_BASELINE_DIFF_BYTES:
                    diff_file_name = "target.diff"
                    (empty_path / diff_file_name).write_text(diff_text, encoding="utf-8")
                prompt_text = prompts.baseline_prompt(
                    diff_text=diff_text,
                    target_label=plan.target.label,
                    base_ref=plan.target.base,
                    diff_file_name=diff_file_name,
                )
                out = runner.run_turn(
                    seat=baseline_seat,
                    phase="baseline",
                    prompt=prompt_text,
                    workspace=api.ProjectWorkspace(path=empty_path),
                    model_cls=BaselineOutput,
                    readable_dirs=(),
                    require_baseline_isolation=plan.require_baseline_isolation,
                )
                return out.parsed, out

        def _run_reviewer(seat: PlanSeat) -> tuple[str, ReviewerOutput | None, TurnOutcome]:
            def _validate_reviewer(parsed: ReviewerOutput) -> list[str]:
                return rc.validate_reviewer_output(
                    parsed,
                    seat.lenses,
                    require_checked=plan.requires_full_phases,
                    extra={item.id: item.heading for item in plan.custom_lenses},
                )

            reused = _try_reuse(kept_turns, "reviewer", seat.id, ReviewerOutput, _validate_reviewer)
            if reused is not None:
                runner.notify(SeatUpdate("reviewer", seat.id, "reused"))
                return seat.id, reused.parsed, reused
            prompt_text = prompts.reviewer_prompt(
                seat_id=seat.id,
                lenses=seat.lenses,
                lens_instructions=seat.lens_instructions,
                weighted=inputs.weight,
                target_summary=target_summary,
                intent=str(meta.get("intent") or ""),
                diff_text=diff_text,
                diff_file_path=str(diff_path),
                worktree_path=str(run.worktree),
                context_items=inputs.context,
                instructions=inputs.user_instructions,
                seat_instructions=inputs.instructions.get(seat.id),
                related_snapshots=related_pairs,
                omissions=omissions,
                release_context=inputs.release_context,
                search_commands=seat.search_commands,
                files=_files_for(seat),
                ci_block=reviewer_ci_block,
                lens_catalog={
                    item.id: (item.heading, item.instructions) for item in plan.custom_lenses
                },
            )

            out = runner.run_project_turn(
                seat=seat,
                phase="reviewer",
                prompt=prompt_text,
                worktree=run.worktree,
                inputs=inputs,
                model_cls=ReviewerOutput,
                validate_extra=_validate_reviewer,
                readable_dirs=[*related_dirs, *diff_dirs],
            )
            return seat.id, out.parsed, out

        diff_dirs: list[Path] = []
        diff_path = run.diff
        if plan.prior is not None or len(diff_text.encode("utf-8")) > prompts.MAX_INLINE_DIFF_BYTES:
            diff_dir = run.path / "review-material"
            diff_dir.mkdir(exist_ok=True)
            diff_path = diff_dir / "target.diff"
            diff_path.write_text(diff_text, encoding="utf-8")
            diff_dirs.append(diff_dir)

        parallel_baseline = baseline_seat is not None and baseline_seat.tool == "claude"
        separate_baseline = (
            _run_baseline() if baseline_seat is not None and not parallel_baseline else None
        )
        worker_count = min(_MAX_PARALLEL_SEATS, len(reviewer_seats) + int(parallel_baseline))
        b_label = "blind baseline + " if parallel_baseline else ""
        _progress(f"Stage 1: {b_label}{len(reviewer_seats)} reviewer seat(s) in parallel")
        with ThreadPoolExecutor(max_workers=max(1, worker_count)) as pool:
            baseline_future = pool.submit(_run_baseline) if parallel_baseline else None
            reviewer_futures = [pool.submit(_run_reviewer, seat) for seat in reviewer_seats]

            baseline_result = baseline_future.result() if baseline_future else separate_baseline
            if baseline_result is not None:
                baseline_output, b_turn = baseline_result
                assert b_turn is not None
                if baseline_output is not None and b_turn.turn_id is not None:
                    baseline_turn_id = b_turn.turn_id
                    observed_families["baseline"] = b_turn.family
                    if not (b_turn.reused and run.baseline_md.is_file()):
                        run.baseline_md.write_text(
                            art.render_baseline_md(baseline_output), encoding="utf-8"
                        )
                    sealed_sha = (
                        receipts.baseline.sha256
                        if (b_turn.reused and receipts.baseline.sha256)
                        else store.sha256(run.baseline_md.read_bytes())
                    )
                    receipts.baseline = rc.BaselineReceipt(
                        status="confirmed",
                        sha256=sealed_sha,
                        concern_ids=[c.id for c in baseline_output.concerns],
                        tool=b_turn.tool,
                        model=b_turn.model,
                        version=b_turn.version,
                        duration_s=round(b_turn.duration_s, 2),
                        tool_steps=b_turn.tool_steps,
                        turn_id=b_turn.turn_id,
                        isolated=b_turn.isolated,
                    )
                else:
                    err = b_turn.error or "baseline failed"
                    stage1_failures.append(Failure(who="baseline", phase="baseline", cause=err))
                    receipts.baseline = rc.BaselineReceipt(
                        status="failed",
                        tool=b_turn.tool,
                        model=b_turn.model,
                        version=b_turn.version,
                        duration_s=round(b_turn.duration_s, 2),
                        tool_steps=b_turn.tool_steps,
                        error=err,
                    )
            else:
                receipts.baseline = rc.BaselineReceipt(status="skipped")

            receipts.reviewers = []
            for future, seat in zip(reviewer_futures, reviewer_seats, strict=True):
                seat_id, parsed_rev, r_turn = future.result()
                if parsed_rev is not None and r_turn.turn_id is not None:
                    reviewer_outputs[seat_id] = parsed_rev
                    observed_families[seat_id] = r_turn.family
                    reviewer_turns[seat_id] = r_turn.turn_id
                    headings = {item.id: item.heading for item in plan.custom_lenses}
                    covered = sorted(
                        {
                            slug
                            for note in parsed_rev.lens_notes
                            if (slug := resolve_lens(note.lens, extra=headings)) is not None
                        }
                    )
                    missing_lenses = [lens for lens in seat.lenses if lens not in covered]
                    receipts.reviewers.append(
                        rc.ReviewerReceipt(
                            seat_id=seat_id,
                            status="confirmed" if not missing_lenses else "failed",
                            lenses_assigned=list(seat.lenses),
                            lenses_covered=covered,
                            lenses_missing=missing_lenses,
                            tool=r_turn.tool,
                            model=r_turn.model,
                            version=r_turn.version,
                            duration_s=round(r_turn.duration_s, 2),
                            tool_steps=r_turn.tool_steps,
                            turn_id=r_turn.turn_id,
                        )
                    )
                else:
                    err = r_turn.error or "reviewer failed"
                    stage1_failures.append(Failure(who=seat_id, phase="reviewer", cause=err))
                    receipts.reviewers.append(
                        rc.ReviewerReceipt(
                            seat_id=seat_id,
                            status="failed",
                            lenses_assigned=list(seat.lenses),
                            lenses_missing=list(seat.lenses),
                            tool=r_turn.tool,
                            model=r_turn.model,
                            version=r_turn.version,
                            duration_s=round(r_turn.duration_s, 2),
                            tool_steps=r_turn.tool_steps,
                            error=err,
                        )
                    )

        receipts.write(run)

        # Fail closed (resumable!) if Stage 1 failed any required seat.
        if stage1_failures:
            receipts.evaluate(plan=plan)
            receipts.write(run)
            status = "partial" if reviewer_outputs or baseline_output else "failed"
            reason = "; ".join(f"{f.who}: {f.cause}" for f in stage1_failures)
            _finish_run(run, event_log, status=status, reason=reason, exit_code=EXIT_GATE_FAILED)
            return SessionResult(
                run_id=run.id,
                exit_code=EXIT_GATE_FAILED,
                run_dir=run.path,
                plan=plan,
                receipts=receipts,
                outcome=None,
                target=target,
                config=config,
            )

        first_turns = [receipts.baseline.turn_id, *(r.turn_id for r in receipts.reviewers)]
        if first_turns != saved_first_turns:
            # A new draft can reuse the same ID. Downstream decisions belonged to the old text.
            kept_turns = {
                key: value
                for key, value in kept_turns.items()
                if key[0] in {"baseline", "reviewer"}
            }

        # Write Phases 2-4 artifacts and assign deterministic F1..Fn draft IDs.
        run.comprehension_md.write_text(
            art.render_comprehension_md(reviewer_outputs), encoding="utf-8"
        )
        lens_headings = {item.id: item.heading for item in plan.custom_lenses}
        run.deep_review_md.write_text(
            art.render_deep_review_md(reviewer_outputs, headings=lens_headings),
            encoding="utf-8",
        )
        drafts: list[IndexedDraft] = []
        seat_draft_ids: dict[str, list[str]] = {s.id: [] for s in reviewer_seats}
        for seat in reviewer_seats:
            rev_out = reviewer_outputs[seat.id]
            for cand in rev_out.findings:
                fid = f"F{len(drafts) + 1}"
                seat_draft_ids[seat.id].append(fid)
                drafts.append(
                    IndexedDraft(
                        id=fid,
                        seat_id=seat.id,
                        family=observed_families[seat.id],
                        lens=resolve_lens(cand.lens, extra=lens_headings) or cand.lens,
                        title=cand.title,
                        location=cand.location,
                        evidence=cand.evidence,
                        quote=cand.quote,
                        why=cand.why,
                    )
                )
        for rec_rev in receipts.reviewers:
            rec_rev.draft_ids = seat_draft_ids.get(rec_rev.seat_id, [])
        run.findings_draft_md.write_text(art.render_findings_draft_md(drafts), encoding="utf-8")
        receipts.write(run)

        # Give the classifier the earlier findings and context for its proposed verdicts.
        prior_block = None
        if plan.prior is not None:
            prior_block = prompts._format_prior_block(
                prior_run=plan.prior,
                open_findings=[
                    f.model_dump(mode="json") for f in earlier_findings if f.status == "open"
                ],
                dismissed_findings=[
                    f.model_dump(mode="json") for f in earlier_findings if f.status == "dismissed"
                ],
                material_diff=_prior_comparison(
                    prior_diff, diff_text, diff_path.with_name("comparison.diff")
                ),
            )

        # ------------------------------------------------------------------
        # STAGE 2 & STAGE 3
        # ------------------------------------------------------------------
        challenger_seat = plan.seat("challenger")
        rigor = _challenger_rigor(config, plan)
        deferred: list[_UnreconciledDraft] = []

        if plan.combine_challenge_and_classify:
            outcome = _run_quick_stage2(
                run=run,
                plan=plan,
                inputs=inputs,
                runner=runner,
                kept_turns=kept_turns,
                challenger_seat=challenger_seat,
                rigor=rigor,
                drafts=drafts,
                target_summary=target_summary,
                reporting=reporting,
                related_pairs=related_pairs,
                related_dirs=[*related_dirs, *diff_dirs],
                diff_text=diff_text,
                diff_path=diff_path,
                files_for=_files_for,
                earlier_findings=earlier_findings,
                prior_files=prior_files,
                current_files=current_files,
                prior_block=prior_block,
                reviewer_turns=reviewer_turns,
                receipts=receipts,
                ci_snapshot=ci_snapshot,
                ci_block=ci_block,
            )
        else:
            outcome, deferred = _run_full_stages2_and_3(
                run=run,
                plan=plan,
                inputs=inputs,
                runner=runner,
                kept_turns=kept_turns,
                challenger_seat=challenger_seat,
                synthesizer_seat=plan.seat("synthesizer"),
                rigor=rigor,
                baseline_concerns=baseline_output.concerns if baseline_output else [],
                baseline_enabled=baseline_seat is not None,
                baseline_turn_id=baseline_turn_id,
                baseline_family=observed_families.get("baseline"),
                drafts=drafts,
                target_summary=target_summary,
                reporting=reporting,
                related_pairs=related_pairs,
                related_dirs=[*related_dirs, *diff_dirs],
                diff_text=diff_text,
                diff_path=diff_path,
                files_for=_files_for,
                earlier_findings=earlier_findings,
                prior_files=prior_files,
                current_files=current_files,
                prior_block=prior_block,
                reviewer_turns=reviewer_turns,
                receipts=receipts,
                ci_snapshot=ci_snapshot,
                ci_block=ci_block,
            )

        if outcome is not None and receipts.reconciler.baseline_seal_intact:
            _checkpoint(run, plan, "synthesizer", outcome=outcome)

        if (
            plan.requires_full_phases
            and outcome is not None
            and receipts.reconciler.baseline_seal_intact
        ):
            final_challenge_seat = plan.final_challenge_seat()
            outcome = _run_final_challenge(
                run=run,
                outcome=outcome,
                runner=runner,
                seat=final_challenge_seat,
                inputs=inputs,
                kept_turns=kept_turns,
                receipts=receipts,
                reporting=reporting,
                target_summary=target_summary,
                diff_text=diff_text,
                reviewed_diff=_reviewed_diff(diff_text, diff_path),
                related_pairs=related_pairs,
                readable_dirs=[*related_dirs, *diff_dirs],
                files=_files_for(final_challenge_seat),
                ci_snapshot=ci_snapshot,
                ci_block=ci_block,
                deferred=deferred,
            )
            receipts.reconciler.baseline_seal_intact = rc.verify_baseline_seal(
                run, receipts.baseline.sha256
            )
            if outcome is not None and receipts.reconciler.baseline_seal_intact:
                _checkpoint(run, plan, "final-challenge", outcome=outcome)
        receipts.evaluate(plan=plan)
        receipts.write(run)

        if outcome is not None and receipts.overall_passed:
            _snapshot_touched_files(
                run,
                run.worktree,
                [*_finding_paths(outcome.raw_findings), *touched],
                checkout_revision,
            )
            _persist_outcome_artifacts(run, plan, receipts, outcome, reporting)

        code = exit_code_for(receipts_passed=receipts.overall_passed, outcome=outcome)
        final_status = "done" if receipts.overall_passed and outcome is not None else "failed"
        final_reason = "; ".join(receipts.reasons) if receipts.reasons else None
        _finish_run(run, event_log, status=final_status, reason=final_reason, exit_code=code)

        return SessionResult(
            run_id=run.id,
            exit_code=code,
            run_dir=run.path,
            plan=plan,
            receipts=receipts,
            outcome=outcome,
            target=target,
            config=config,
        )

    except StoppedError:
        receipts.evaluate(plan=plan)
        receipts.write(run)
        _finish_run(
            run,
            event_log,
            status="stopped",
            reason="run interrupted by user",
            exit_code=EXIT_HARNESS_ERROR,
        )
        return SessionResult(
            run_id=run.id,
            exit_code=EXIT_HARNESS_ERROR,
            run_dir=run.path,
            plan=plan,
            receipts=receipts,
            outcome=None,
            target=target,
            config=config,
        )
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        receipts.evaluate(plan=plan)
        receipts.overall_passed = False
        receipts.reasons.append(reason)
        with contextlib.suppress(OSError):
            receipts.write(run)
        partial = ev.load_checkpoint(run.path, run.id, plan.plan_id)
        code = EXIT_GATE_FAILED if partial else EXIT_HARNESS_ERROR
        with contextlib.suppress(OSError):
            _finish_run(run, event_log, status="failed", reason=reason, exit_code=code)
        if partial:
            return SessionResult(
                run.id, code, run.path, plan, receipts, target=target, config=config
            )
        raise
    finally:
        if sandbox is not None:
            sandbox.cleanup()
        if snapshots is not None:
            snapshots.cleanup()


def _run_quick_stage2(
    *,
    run: store.RunFolder,
    plan: Plan,
    inputs: PlanInputs,
    runner: TurnRunner,
    kept_turns: dict[tuple[str, str], TurnOutcome],
    challenger_seat: PlanSeat,
    rigor: str,
    drafts: list[IndexedDraft],
    target_summary: str,
    reporting: ReportingPolicy,
    related_pairs: list[tuple[str, str]],
    related_dirs: list[Path],
    diff_text: str,
    diff_path: Path,
    files_for: Any,
    earlier_findings: list[Finding],
    prior_files: dict[str, str | None],
    current_files: dict[str, str | None],
    prior_block: prompts.PriorReview | None,
    reviewer_turns: dict[str, str],
    receipts: rc.RunReceipts,
    ci_snapshot: CISnapshot | None = None,
    ci_block: str = "",
) -> RunOutcome | None:
    """Combined Stage 2 for the fast ``quick`` recipe."""
    if not drafts and not earlier_findings:
        run.challenge_md.write_text(art.render_challenge_md([]), encoding="utf-8")
        run.findings_final_md.write_text(art.render_findings_final_md([]), encoding="utf-8")
        receipts.challenger = rc.ChallengerReceipt(status="confirmed")
        receipts.reconciler = rc.ReconcilerReceipt(status="skipped")
        return RunOutcome(run=run.id, prior=plan.prior, status="clean")

    draft_ids = [d.id for d in drafts]

    def validate_quick(out: QuickChallengeClassifyOutput) -> list[str]:
        return (
            rc.validate_challenge_output(out, draft_ids)
            + rc.validate_prior_verdicts(out.prior_verdicts, out.findings, earlier_findings)
            + _validate_challenge_ci(out.verdicts, ci_snapshot)
        )

    reused = _try_reuse(
        kept_turns,
        "quick_challenge",
        challenger_seat.id,
        QuickChallengeClassifyOutput,
        validate_quick,
    )
    if reused is not None:
        runner.notify(SeatUpdate("quick_challenge", challenger_seat.id, "reused"))
        turn_out = reused
    else:
        prompt_text = prompts.quick_challenge_classify_prompt(
            drafts=drafts,
            rigor=rigor,
            target_summary=target_summary,
            worktree_path=str(run.worktree),
            min_priority=reporting.min_priority,
            confidence_floor=reporting.confidence,
            max_findings=reporting.max_findings,
            verbosity=reporting.verbosity,
            instructions=inputs.user_instructions,
            prior_block=prior_block,
            reviewed_diff=_reviewed_diff(diff_text, diff_path),
            related_snapshots=related_pairs,
            search_commands=challenger_seat.search_commands,
            files=files_for(challenger_seat),
            ci_block=ci_block,
        )
        turn_out = runner.run_project_turn(
            seat=challenger_seat,
            phase="quick_challenge",
            prompt=prompt_text,
            worktree=run.worktree,
            inputs=inputs,
            model_cls=QuickChallengeClassifyOutput,
            validate_extra=validate_quick,
            readable_dirs=related_dirs,
            salvage=discard_malformed_challenge_evidence,
        )

    if turn_out.parsed is None or turn_out.turn_id is None:
        receipts.challenger = rc.ChallengerReceipt(
            status="failed",
            input_ids=draft_ids,
            missing_ids=draft_ids,
            tool=turn_out.tool,
            model=turn_out.model,
            version=turn_out.version,
            duration_s=round(turn_out.duration_s, 2),
            tool_steps=turn_out.tool_steps,
            error=turn_out.error or "challenge/classify failed",
        )
        receipts.reconciler = rc.ReconcilerReceipt(status="skipped")
        return None

    parsed: QuickChallengeClassifyOutput = turn_out.parsed
    verdicts_by_id = {v.id: v for v in parsed.verdicts}
    confirmed = [
        ConfirmedDraft(draft=d, verdict=verdicts_by_id[d.id])
        for d in drafts
        if d.id in verdicts_by_id and verdicts_by_id[d.id].verdict == "confirmed"
    ]
    run.challenge_md.write_text(art.render_challenge_md(parsed.verdicts), encoding="utf-8")
    run.findings_final_md.write_text(art.render_findings_final_md(confirmed), encoding="utf-8")

    receipts.challenger = rc.ChallengerReceipt(
        status="confirmed",
        input_ids=draft_ids,
        verdicted_ids=[v.id for v in parsed.verdicts],
        confirmed_ids=[v.id for v in parsed.verdicts if v.verdict == "confirmed"],
        unconfirmed_ids=[v.id for v in parsed.verdicts if v.verdict == "unconfirmed"],
        dropped_ids=[v.id for v in parsed.verdicts if v.verdict == "dropped"],
        discarded_evidence=list(turn_out.discarded),
        tool=turn_out.tool,
        model=turn_out.model,
        version=turn_out.version,
        duration_s=round(turn_out.duration_s, 2),
        tool_steps=turn_out.tool_steps,
        turn_id=turn_out.turn_id,
    )
    receipts.reconciler = rc.ReconcilerReceipt(status="skipped")

    return _assemble_outcome(
        run_id=run.id,
        plan=plan,
        reporting=reporting,
        classified=parsed.findings,
        release_checks=parsed.release_checks,
        dropped=[f"{d.id} — {d.reason}" for d in parsed.dropped],
        disagreements=[],
        prior_verdicts=parsed.prior_verdicts,
        earlier_findings=earlier_findings,
        prior_files=prior_files,
        current_files=current_files,
        drafts_by_id={d.id: d for d in drafts},
        reviewer_turns=reviewer_turns,
        baseline_turn_id="",
        baseline_family=None,
        judge_seat=challenger_seat,
        judge_family=turn_out.family,
        judge_turn_id=turn_out.turn_id,
        challenge_ci_by_id=_verified_challenge_ci(parsed.verdicts, ci_snapshot),
    )


@dataclass(frozen=True, slots=True)
class _UnreconciledDraft:
    draft: IndexedDraft
    challenge: str
    reviewer_turn_id: str
    baseline_turn: TurnRef | None
    baseline_family: str | None

    def confirmed_finding(self, verdict: FinalChallengeVerdict, turn: TurnRef) -> Finding:
        assessment = verdict.assessment
        assert verdict.priority is not None and assessment is not None
        draft = self.draft
        turns = [turn]
        if self.reviewer_turn_id:
            turns.insert(
                0, TurnRef(run=turn.run, turn=self.reviewer_turn_id, participant=draft.seat_id)
            )
        raised_by = [draft.seat_id]
        families = [draft.family] if draft.family else []
        if self.baseline_turn is not None:
            raised_by.insert(0, "baseline")
            turns.insert(0, self.baseline_turn)
            if self.baseline_family and self.baseline_family not in families:
                families.insert(0, self.baseline_family)
        return Finding(
            id=verdict.id,
            title=draft.title,
            location=draft.location,
            priority=verdict.priority,
            quote=draft.quote,
            evidence=verdict.evidence,
            impact=assessment.impact,
            action=assessment.action,
            confidence=assessment.confidence,
            introduced=assessment.introduced,
            first_run=turn.run,
            raised_by=raised_by,
            families=families,
            lenses=[draft.lens],
            turns=turns,
            challenge_summary=f"{self.challenge}\nFinal challenge: {verdict.evidence}",
            requires_snapshot_evidence=True,
            ci_evidence=verdict.ci_evidence,
            history=[HistoryEntry(run=turn.run, status="open", note="Confirmed in Phase 9")],
        )


def _run_full_stages2_and_3(
    *,
    run: store.RunFolder,
    plan: Plan,
    inputs: PlanInputs,
    runner: TurnRunner,
    kept_turns: dict[tuple[str, str], TurnOutcome],
    challenger_seat: PlanSeat,
    synthesizer_seat: PlanSeat,
    rigor: str,
    baseline_concerns: list[BaselineConcern],
    baseline_enabled: bool,
    baseline_turn_id: str,
    baseline_family: str | None,
    drafts: list[IndexedDraft],
    target_summary: str,
    reporting: ReportingPolicy,
    related_pairs: list[tuple[str, str]],
    related_dirs: list[Path],
    diff_text: str,
    diff_path: Path,
    files_for: Any,
    earlier_findings: list[Finding],
    prior_files: dict[str, str | None],
    current_files: dict[str, str | None],
    prior_block: prompts.PriorReview | None,
    reviewer_turns: dict[str, str],
    receipts: rc.RunReceipts,
    ci_snapshot: CISnapshot | None = None,
    ci_block: str = "",
) -> tuple[RunOutcome | None, list[_UnreconciledDraft]]:
    """Full Stage 2 (fresh Challenger) + Stage 3 (Reconciler & Classifier)."""
    draft_ids = [d.id for d in drafts]
    baseline_ids = [c.id for c in baseline_concerns]

    # Version-2 plans were approved with empty-stage shortcuts.
    skip_legacy_challenge = not plan.requires_full_phases and not drafts
    if skip_legacy_challenge:
        run.challenge_md.write_text(art.render_challenge_md([]), encoding="utf-8")
        run.findings_final_md.write_text(art.render_findings_final_md([]), encoding="utf-8")
        receipts.challenger = rc.ChallengerReceipt(status="confirmed")
        if not baseline_concerns and not earlier_findings:
            run.reconciliation_md.write_text(
                art.render_reconciliation_md(
                    ReconciliationSection(in_both=[], baseline_only=[], method_only=[])
                ),
                encoding="utf-8",
            )
            receipts.reconciler = rc.ReconcilerReceipt(
                status="confirmed",
                baseline_seal_intact=rc.verify_baseline_seal(run, receipts.baseline.sha256),
            )
            return RunOutcome(run=run.id, prior=plan.prior, status="clean"), []

    # --- Stage 2: Adversarial Challenge ---
    confirmed: list[ConfirmedDraft] = []
    dropped_in_challenge: list[tuple[IndexedDraft, ChallengeVerdict]] = []
    challenge_ci_by_id: dict[str, list[CIEvidenceRef]] = {}
    evidence_pending_ids: set[str] = set()
    snapshot_evidence_ids: set[str] = set()

    challenge_reused = skip_legacy_challenge
    if not skip_legacy_challenge:
        runner.emit_progress(
            f"Stage 2: fresh adversarial challenger ({challenger_seat.tool}, rigor={rigor}) "
            f"on {len(drafts)} draft(s)"
        )

        diff_index = DiffIndex.parse(diff_text)
        outside_diff_ids = {d.id for d in drafts if _location_outside_diff(d.location, diff_index)}
        related_roots = {snapshot_id: Path(path) for snapshot_id, path in related_pairs}
        registered_snapshots = {name.casefold() for name in related_roots} | {
            repo["name"].casefold() for repo in plan.related_repositories
        }
        rejected_evidence_ids: set[str] = set()

        def citation_errors(verdict: ChallengeVerdict) -> list[str]:
            needs_code = verdict.verdict != "unconfirmed" and (
                verdict.depends_on_outside_diff
                or verdict.id in outside_diff_ids
                or verdict.id in rejected_evidence_ids
            )
            ci_only_drop = verdict.verdict == "dropped" and bool(verdict.ci_evidence)
            if not verdict.code_evidence and (not needs_code or ci_only_drop):
                return []
            _, errors = ev.verify_code_evidence(
                verdict.code_evidence, worktree=run.worktree, related_roots=related_roots
            )
            return errors

        def validate_challenge(out: ChallengeOutput) -> list[str]:
            errors = rc.validate_challenge_output(out, draft_ids) + _validate_challenge_ci(
                out.verdicts, ci_snapshot
            )
            if errors or not plan.requires_full_phases:
                return errors
            for verdict in out.verdicts:
                issues = citation_errors(verdict)
                if issues:
                    rejected_evidence_ids.add(verdict.id)
                    errors.extend(f"{verdict.id} code_evidence: {issue}" for issue in issues)
            return errors

        def salvage_challenge(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
            cleaned, notes = discard_malformed_challenge_evidence(payload)
            verdicts = cleaned.get("verdicts")
            if not plan.requires_full_phases or not isinstance(verdicts, list):
                return cleaned, notes
            for item in verdicts:
                try:
                    verdict = ChallengeVerdict.model_validate(item)
                except ValidationError:
                    continue
                code_notes = [
                    note for note in notes if note.startswith(f"{verdict.id} code_evidence")
                ]
                issues = citation_errors(verdict)
                if code_notes or issues:
                    notes.extend(f"{verdict.id} code_evidence: {issue}" for issue in issues)
                    item["verdict"] = "unconfirmed"
                    if issues:
                        item["code_evidence"] = [
                            ref.model_dump(mode="json")
                            for ref in verdict.code_evidence
                            if not ev.code_evidence_issues(
                                [ref], worktree=run.worktree, related_roots=related_roots
                            )
                        ]
                    item["challenge"] += " Evidence verification failed: " + "; ".join(
                        [*code_notes, *issues]
                    )
            return cleaned, notes

        reused_ch = _try_reuse(
            kept_turns, "challenger", challenger_seat.id, ChallengeOutput, validate_challenge
        )
        if reused_ch is not None:
            runner.notify(SeatUpdate("challenger", challenger_seat.id, "reused"))
            ch_out = reused_ch
        else:
            prompt_text = prompts.challenger_prompt(
                drafts=drafts,
                rigor=rigor,
                target_summary=target_summary,
                worktree_path=str(run.worktree),
                related_snapshots=related_pairs,
                instructions=inputs.user_instructions,
                reviewed_diff=_reviewed_diff(diff_text, diff_path),
                search_commands=challenger_seat.search_commands,
                files=files_for(challenger_seat),
                ci_block=ci_block,
            )
            ch_out = runner.run_project_turn(
                seat=challenger_seat,
                phase="challenger",
                prompt=prompt_text,
                worktree=run.worktree,
                inputs=inputs,
                model_cls=ChallengeOutput,
                validate_extra=validate_challenge,
                readable_dirs=related_dirs,
                salvage=salvage_challenge,
            )
        if ch_out.parsed is None or ch_out.turn_id is None:
            receipts.challenger = rc.ChallengerReceipt(
                status="failed",
                input_ids=draft_ids,
                missing_ids=draft_ids,
                tool=ch_out.tool,
                model=ch_out.model,
                version=ch_out.version,
                duration_s=round(ch_out.duration_s, 2),
                tool_steps=ch_out.tool_steps,
                error=ch_out.error or "challenger failed",
            )
            receipts.reconciler = rc.ReconcilerReceipt(
                status="failed",
                baseline_seal_intact=rc.verify_baseline_seal(run, receipts.baseline.sha256),
                error="blocked because Stage 2 challenger failed",
            )
            return None, []

        ch_parsed: ChallengeOutput = ch_out.parsed
        challenge_ci_by_id = _verified_challenge_ci(ch_parsed.verdicts, ci_snapshot)
        verdicts_by_id = {v.id: v for v in ch_parsed.verdicts}
        for d in drafts:
            v = verdicts_by_id[d.id]
            if v.verdict == "confirmed":
                confirmed.append(ConfirmedDraft(draft=d, verdict=v))
                if plan.requires_full_phases and (
                    v.depends_on_outside_diff
                    or d.id in outside_diff_ids
                    or any(
                        not diff_index.contains_range(ref.path, ref.start_line, ref.end_line)
                        for ref in v.code_evidence
                    )
                ):
                    snapshot_evidence_ids.add(d.id)
            else:
                dropped_in_challenge.append((d, v))
            if (
                plan.requires_full_phases
                and v.verdict == "unconfirmed"
                and (
                    (
                        v.missing_snapshot
                        and v.missing_snapshot.casefold() not in registered_snapshots
                    )
                    or any(note.startswith(f"{d.id} code_evidence") for note in ch_out.discarded)
                )
            ):
                evidence_pending_ids.add(d.id)

        _checkpoint(run, plan, "challenger", confirmed=confirmed)
        run.challenge_md.write_text(art.render_challenge_md(ch_parsed.verdicts), encoding="utf-8")
        run.findings_final_md.write_text(art.render_findings_final_md(confirmed), encoding="utf-8")
        challenge_reused = ch_out.reused and evidence_pending_ids == set(
            receipts.challenger.evidence_pending_ids
        )
        receipts.challenger = rc.ChallengerReceipt(
            status="confirmed",
            input_ids=draft_ids,
            verdicted_ids=[v.id for v in ch_parsed.verdicts],
            confirmed_ids=[c.draft.id for c in confirmed],
            unconfirmed_ids=[v.id for v in ch_parsed.verdicts if v.verdict == "unconfirmed"],
            evidence_pending_ids=sorted(evidence_pending_ids),
            dropped_ids=[v.id for v in ch_parsed.verdicts if v.verdict == "dropped"],
            discarded_evidence=list(ch_out.discarded),
            tool=ch_out.tool,
            model=ch_out.model,
            version=ch_out.version,
            duration_s=round(ch_out.duration_s, 2),
            tool_steps=ch_out.tool_steps,
            turn_id=ch_out.turn_id,
        )
    receipts.write(run)

    # --- Stage 3: Verify baseline seal, Reconcile & Classify ---
    runner.emit_progress(
        f"Stage 3: reconciler & classifier ({synthesizer_seat.tool}) "
        f"on {len(baseline_concerns)} baseline + {len(confirmed)} confirmed finding(s)"
    )
    seal_before = rc.verify_baseline_seal(run, receipts.baseline.sha256)
    confirmed_ids = [c.draft.id for c in confirmed]

    def validate_synthesis(out: ReconcileClassifyOutput) -> list[str]:
        return rc.validate_reconcile_output(
            out,
            baseline_ids=baseline_ids,
            confirmed_ids=confirmed_ids,
            evidence_pending_ids=evidence_pending_ids,
        ) + rc.validate_prior_verdicts(out.prior_verdicts, out.findings, earlier_findings)

    reused_syn = (
        _try_reuse(
            kept_turns,
            "synthesizer",
            synthesizer_seat.id,
            ReconcileClassifyOutput,
            validate_synthesis,
        )
        if challenge_reused
        else None
    )
    if reused_syn is not None:
        runner.notify(SeatUpdate("synthesizer", synthesizer_seat.id, "reused"))
        syn_out = reused_syn
    else:
        prompt_text = prompts.reconcile_classify_prompt(
            baseline_concerns=baseline_concerns,
            baseline_enabled=baseline_enabled,
            confirmed=confirmed,
            dropped_in_challenge=dropped_in_challenge,
            evidence_pending_ids=evidence_pending_ids,
            target_summary=target_summary,
            worktree_path=str(run.worktree),
            release_context=inputs.release_context,
            min_priority=reporting.min_priority,
            confidence_floor=reporting.confidence,
            max_findings=reporting.max_findings,
            verbosity=reporting.verbosity,
            instructions=inputs.user_instructions,
            prior_block=prior_block,
            reviewed_diff=_reviewed_diff(diff_text, diff_path),
            related_snapshots=related_pairs,
            search_commands=synthesizer_seat.search_commands,
            files=files_for(synthesizer_seat),
        )
        syn_out = runner.run_project_turn(
            seat=synthesizer_seat,
            phase="synthesizer",
            prompt=prompt_text,
            worktree=run.worktree,
            inputs=inputs,
            model_cls=ReconcileClassifyOutput,
            validate_extra=validate_synthesis,
            readable_dirs=related_dirs,
        )

    seal_after = rc.verify_baseline_seal(run, receipts.baseline.sha256)
    seal_intact = seal_before and seal_after

    if syn_out.parsed is None or syn_out.turn_id is None:
        receipts.reconciler = rc.ReconcilerReceipt(
            status="failed",
            baseline_seal_intact=seal_intact,
            baseline_ids_expected=baseline_ids,
            confirmed_ids_expected=confirmed_ids,
            missing_ids=[*baseline_ids, *confirmed_ids],
            tool=syn_out.tool,
            model=syn_out.model,
            version=syn_out.version,
            duration_s=round(syn_out.duration_s, 2),
            tool_steps=syn_out.tool_steps,
            error=syn_out.error or "reconciler/classifier failed",
        )
        return None, []

    syn_parsed: ReconcileClassifyOutput = syn_out.parsed
    rec = syn_parsed.reconciliation
    accounted_b = sorted(
        {item.baseline_id for item in rec.in_both}
        | {item.baseline_id for item in rec.baseline_only}
    )
    accounted_f = sorted(
        {fid for item in rec.in_both for fid in item.finding_ids}
        | {item.finding_id for item in rec.method_only}
    )
    promoted_b = sorted(item.baseline_id for item in rec.baseline_only if item.promoted)
    run.reconciliation_md.write_text(art.render_reconciliation_md(rec), encoding="utf-8")

    classified_sources = {
        source for finding in syn_parsed.findings for source in finding.source_ids
    }
    deferred_ids = evidence_pending_ids - classified_sources
    synthesized_drops = {item.id: item.reason for item in syn_parsed.dropped}
    overlaps: dict[str, list[str]] = {}
    for overlap in rec.in_both:
        for finding_id in deferred_ids.intersection(overlap.finding_ids):
            overlaps.setdefault(finding_id, []).append(f"{overlap.baseline_id}: {overlap.note}")
    reconciliation_notes = {item.finding_id: item.reason for item in rec.method_only}
    reconciliation_notes.update(synthesized_drops)
    deferred = [
        _UnreconciledDraft(
            draft=draft,
            challenge=verdict.challenge
            + (
                f" Missing snapshot: {verdict.missing_snapshot}."
                if verdict.missing_snapshot
                else ""
            )
            + (
                " Baseline overlap: " + "; ".join(overlaps[draft.id])
                if draft.id in overlaps
                else ""
            )
            + (
                f" Reconciler: {reconciliation_notes[draft.id]}"
                if draft.id in reconciliation_notes
                else ""
            ),
            reviewer_turn_id=reviewer_turns.get(draft.seat_id, ""),
            baseline_turn=TurnRef(run=run.id, turn=baseline_turn_id, participant="baseline")
            if baseline_turn_id and draft.id in overlaps
            else None,
            baseline_family=baseline_family,
        )
        for draft, verdict in dropped_in_challenge
        if draft.id in deferred_ids
    ]

    receipts.reconciler = rc.ReconcilerReceipt(
        status="confirmed",
        baseline_seal_intact=seal_intact,
        baseline_ids_expected=baseline_ids,
        baseline_ids_accounted=accounted_b,
        confirmed_ids_expected=confirmed_ids,
        confirmed_ids_accounted=accounted_f,
        promoted_ids=promoted_b,
        deferred_evidence_ids=sorted(deferred_ids),
        tool=syn_out.tool,
        model=syn_out.model,
        version=syn_out.version,
        duration_s=round(syn_out.duration_s, 2),
        tool_steps=syn_out.tool_steps,
        turn_id=syn_out.turn_id,
    )

    dropped_lines = [
        *(
            f"{d.id} — {v.verdict} in Phase 5: {v.challenge}"
            for d, v in dropped_in_challenge
            if d.id not in evidence_pending_ids and d.id not in synthesized_drops
        ),
        *(
            f"{item.id} — {item.reason}"
            for item in syn_parsed.dropped
            if item.id not in deferred_ids
        ),
    ]
    disagreements = [
        Disagreement(
            topic=item.topic,
            positions=[
                Position(participant=p.participant, position=p.position) for p in item.positions
            ],
        )
        for item in syn_parsed.disagreements
    ]
    outcome = _assemble_outcome(
        run_id=run.id,
        plan=plan,
        reporting=reporting,
        classified=syn_parsed.findings,
        release_checks=syn_parsed.release_checks,
        dropped=dropped_lines,
        disagreements=disagreements,
        prior_verdicts=syn_parsed.prior_verdicts,
        earlier_findings=earlier_findings,
        prior_files=prior_files,
        current_files=current_files,
        drafts_by_id={d.id: d for d in drafts},
        reviewer_turns=reviewer_turns,
        baseline_turn_id=baseline_turn_id,
        baseline_family=baseline_family,
        judge_seat=synthesizer_seat,
        judge_family=syn_out.family,
        judge_turn_id=syn_out.turn_id,
        challenge_ci_by_id=challenge_ci_by_id,
        snapshot_evidence_ids=snapshot_evidence_ids | evidence_pending_ids,
    )
    return outcome, deferred


def _location_outside_diff(location: str, diff_index: DiffIndex) -> bool:
    """Return True when ``location`` points outside the hunks of the pinned diff."""
    anchor = parse_anchor(location)
    if anchor is not None:
        path, start_line, end_line = anchor
        if end_line is None:
            return not diff_index.contains(path, start_line)
        return not diff_index.contains_range(path, start_line, end_line)
    cleaned = location.strip().strip("`")
    if cleaned and " " not in cleaned and ("/" in cleaned or "." in cleaned):
        return not diff_index.has_file(cleaned)
    return False


@dataclass(frozen=True, slots=True)
class _FinalEvidenceFailure:
    priority: Priority | None
    code_errors: list[ev.EvidenceIssue]

    @property
    def blocking(self) -> bool:
        return self.priority is None or PRIORITY_ORDER[self.priority] <= 1


def _verify_final_verdicts(
    verdicts: list[FinalChallengeVerdict],
    *,
    candidates: dict[str, Finding],
    diff_index: DiffIndex,
    worktree: Path,
    related_roots: dict[str, Path],
    ci_snapshot: CISnapshot | None = None,
) -> tuple[list[FinalChallengeVerdict], dict[str, _FinalEvidenceFailure]]:
    """Verify structured snapshot code and CI evidence for blocking Phase 9 decisions."""
    verified: list[FinalChallengeVerdict] = []
    evidence_failures: dict[str, _FinalEvidenceFailure] = {}
    for verdict in verdicts:
        finding = candidates.get(verdict.id)
        is_blocking = finding is None or finding.rank <= 1 or verdict.priority in {"P0", "P1"}
        bounded_draft = finding is None and verdict.max_unconfirmed_priority is not None
        if verdict.verdict in {"confirmed", "refuted"} or bounded_draft:
            errors: list[str] = []
            code_errors: list[ev.EvidenceIssue] = []
            outside_diff = (
                finding is None
                or finding.requires_snapshot_evidence
                or verdict.depends_on_outside_diff
                or (is_blocking and _location_outside_diff(finding.location, diff_index))
            )
            ci_only_refute = (
                verdict.verdict == "refuted"
                and bool(verdict.ci_evidence)
                and not verdict.code_evidence
            )
            if verdict.ci_evidence and (is_blocking or (outside_diff and ci_only_refute)):
                ci_ok, ci_errs = verify_ci_evidence(
                    verdict.ci_evidence,
                    ci_snapshot,
                    require_trigger_path_for_refute=ci_only_refute,
                )
                if not ci_ok:
                    errors.extend(ci_errs)
            need_code_check = bool(verdict.code_evidence) or (
                outside_diff and not (ci_only_refute and not errors)
            )
            if need_code_check:
                code_errors = ev.code_evidence_issues(
                    verdict.code_evidence,
                    worktree=worktree,
                    related_roots=related_roots,
                )
                errors.extend(message for _, message in code_errors)
            if errors:
                reason = "; ".join(errors)
                priority = finding.priority if finding is not None else None
                if verdict.priority in {"P0", "P1"}:
                    priority = verdict.priority
                evidence_failures[verdict.id] = _FinalEvidenceFailure(
                    priority=priority,
                    code_errors=code_errors,
                )
                verdict = verdict.model_copy(
                    update={
                        "verdict": "unconfirmed",
                        "priority": None,
                        "max_unconfirmed_priority": None,
                        "evidence": (
                            f"{verdict.evidence} [Evidence verification failed: {reason}]"
                        ).strip(),
                    }
                )
        verified.append(verdict)
    return verified, evidence_failures


def _run_final_challenge(
    *,
    run: store.RunFolder,
    outcome: RunOutcome,
    runner: TurnRunner,
    seat: PlanSeat,
    inputs: PlanInputs,
    kept_turns: dict[tuple[str, str], TurnOutcome],
    receipts: rc.RunReceipts,
    reporting: ReportingPolicy,
    target_summary: str,
    diff_text: str,
    reviewed_diff: str,
    related_pairs: list[tuple[str, str]],
    readable_dirs: list[Path],
    files: tuple[list[str], int] | None,
    ci_snapshot: CISnapshot | None = None,
    ci_block: str = "",
    worktree: Path | None = None,
    write_final_md: bool = True,
    final_md_out: list[str] | None = None,
    deferred: Sequence[_UnreconciledDraft] = (),
) -> RunOutcome | None:
    active_worktree = worktree or run.worktree
    candidates = {
        finding.id: finding for finding in outcome.raw_findings if finding.status == "open"
    }
    occupied_ids = {finding.id.upper() for finding in outcome.raw_findings}
    deferred_by_id: dict[str, _UnreconciledDraft] = {}
    numbers = [finding.number for finding in outcome.raw_findings]
    numbers.extend(int(item.draft.id[1:]) for item in deferred)
    next_number = max(numbers, default=0) + 1
    for item in deferred:
        # A synthesized or carried-over finding can already use this draft's ID.
        candidate_id = item.draft.id
        if candidate_id in occupied_ids:
            candidate_id = f"F{next_number}"
            next_number += 1
        deferred_by_id[candidate_id] = item
    ids = [*candidates, *deferred_by_id]
    candidate_rows = [
        finding.model_dump(
            mode="json",
            include={
                "id",
                "title",
                "location",
                "priority",
                "evidence",
                "impact",
                "action",
                "introduced",
                "raised_by",
                "challenge_summary",
                "requires_snapshot_evidence",
            },
        )
        for finding in candidates.values()
    ]
    for candidate_id, item in deferred_by_id.items():
        candidate_rows.append(
            {
                "id": candidate_id,
                "source_id": item.draft.id,
                "title": item.draft.title,
                "location": item.draft.location,
                "priority": None,
                "evidence": item.draft.evidence,
                "quote": item.draft.quote,
                "why": item.draft.why,
                "raised_by": (["baseline"] if item.baseline_turn is not None else [])
                + [item.draft.seat_id],
                "challenge_summary": item.challenge,
                "requires_snapshot_evidence": True,
            }
        )
    candidate_json = json.dumps(candidate_rows, ensure_ascii=False)
    witness_artifacts = (
        run.baseline_md,
        run.findings_draft_md,
        run.challenge_md,
        run.reconciliation_md,
    )
    witnesses = "\n\n".join(
        [
            *(path.read_text(encoding="utf-8") for path in witness_artifacts if path.is_file()),
            "Provisional release checks: " + json.dumps(outcome.release_checks, ensure_ascii=False),
            "Dropped candidates: " + json.dumps(outcome.dropped, ensure_ascii=False),
        ]
    )
    prompt = prompts.final_challenge_prompt(
        target_summary=target_summary,
        worktree_path=str(active_worktree),
        reviewed_diff=reviewed_diff,
        candidate_json=candidate_json,
        witnesses=witnesses,
        related_snapshots=related_pairs,
        instructions=inputs.user_instructions,
        search_commands=seat.search_commands,
        files=files,
        ci_block=ci_block,
        has_unclassified=bool(deferred_by_id),
    )
    # The related snapshot directory is newly provisioned on resume. Hash the material
    # that informs the decision, with the upstream turn IDs tying it to this execution.
    basis = json.dumps(
        [
            candidate_json,
            witnesses,
            receipts.baseline.turn_id,
            receipts.challenger.turn_id,
            receipts.reconciler.turn_id,
            *[item.turn_id for item in receipts.reviewers],
        ],
        ensure_ascii=False,
    )
    input_sha = store.sha256(basis.encode())
    diff_index = DiffIndex.parse(diff_text)
    related_roots = {snap_id: Path(snap_path) for snap_id, snap_path in related_pairs}
    rejected_output: FinalChallengeOutput | None = None

    def verify(
        parsed: FinalChallengeOutput,
    ) -> tuple[list[FinalChallengeVerdict], dict[str, _FinalEvidenceFailure]]:
        return _verify_final_verdicts(
            parsed.verdicts,
            candidates=candidates,
            diff_index=diff_index,
            worktree=active_worktree,
            related_roots=related_roots,
            ci_snapshot=ci_snapshot,
        )

    def validate(parsed: FinalChallengeOutput) -> list[str]:
        nonlocal rejected_output
        errors = rc.validate_final_challenge(parsed, ids)
        if errors:
            return errors
        _, failures = verify(parsed)
        errors = [
            f"{finding_id} code_evidence: {error}"
            for finding_id, failure in failures.items()
            if failure.blocking
            for _, error in failure.code_errors
        ]
        if errors:
            rejected_output = parsed
            if any(
                kind == "citation"
                for failure in failures.values()
                if failure.blocking
                for kind, _ in failure.code_errors
            ):
                errors.append(
                    "Reread the pinned snapshot. Quote contiguous verbatim excerpts, including "
                    "intervening comments, and use separate references for disjoint excerpts."
                )
        return errors + [
            f"{item.id}: a confirmed draft with no provisional priority needs an assessment."
            for item in parsed.verdicts
            if item.id in deferred_by_id and item.verdict == "confirmed" and item.assessment is None
        ]

    previous = receipts.final_challenge
    turn = None
    if previous and previous.status == "confirmed" and previous.input_sha256 == input_sha:
        reused = _try_reuse(kept_turns, "final-challenge", seat.id, FinalChallengeOutput, validate)
        if reused and reused.turn_id == previous.turn_id:
            runner.notify(SeatUpdate("final-challenge", seat.id, "reused"))
            turn = reused
    if turn is None:
        rejected_output = None
        runner.emit_progress(f"Stage 4: final challenge of the report ({len(ids)} finding(s))")
        turn = runner.run_project_turn(
            seat=seat,
            phase="final-challenge",
            prompt=prompt,
            worktree=active_worktree,
            inputs=inputs,
            model_cls=FinalChallengeOutput,
            validate_extra=validate,
            readable_dirs=readable_dirs,
        )
    receipt = rc.FinalChallengeReceipt(
        status="failed",
        input_ids=ids,
        input_sha256=input_sha,
        tool=turn.tool,
        model=turn.model,
        version=turn.version,
        duration_s=round(turn.duration_s, 2),
        tool_steps=turn.tool_steps,
        turn_id=turn.turn_id or "",
        error=turn.error,
    )
    receipts.final_challenge = receipt
    # Keep rejected citations available in the failed receipt and report after retries.
    parsed: FinalChallengeOutput | None = (
        turn.parsed if turn.turn_id is not None else rejected_output
    )
    receipt.review_complete = (
        turn.turn_id is not None and parsed is not None and parsed.review_complete
    )
    if parsed is None:
        return None

    verified_verdicts, evidence_failures = verify(parsed)
    if turn.turn_id is not None and rejected_output is not None:
        _, rejected_failures = verify(rejected_output)
        for index, verdict in enumerate(verified_verdicts):
            failure = rejected_failures.get(verdict.id)
            if (
                verdict.verdict == "unconfirmed"
                and verdict.max_unconfirmed_priority is None
                and failure
                and failure.code_errors
            ):
                explanation = "; ".join(message for _, message in failure.code_errors)
                verified_verdicts[index] = verdict.model_copy(
                    update={
                        "evidence": (
                            f"{verdict.evidence} [Evidence verification failed: {explanation}]"
                        )
                    }
                )
                evidence_failures[verdict.id] = failure
    receipt.summary = parsed.summary
    receipt.verdicts = verified_verdicts
    lines = ["# Final challenge", "", parsed.summary, ""]
    for verdict in verified_verdicts:
        priority = f" ({verdict.priority})" if verdict.priority else ""
        lines.append(f"- {verdict.id} — {verdict.verdict}{priority}: {verdict.evidence}")
        for ref in verdict.code_evidence:
            span = (
                f"{ref.start_line}-{ref.end_line}"
                if ref.end_line != ref.start_line
                else str(ref.start_line)
            )
            lines.append(f"  - Evidence: `{ref.path}:{span}` — `{ref.excerpt}`")
        for ci_ref in verdict.ci_evidence:
            covers = "yes" if ci_ref.addresses_trigger_path else "no"
            lines.append(
                f"  - CI evidence: `{ci_ref.check_name}` [{ci_ref.status} @ "
                f"`{ci_ref.commit_sha[:10]}`, covers trigger path: {covers}] — {ci_ref.relevance}"
            )
    rendered_md = "\n".join(lines) + "\n"
    if final_md_out is not None:
        final_md_out.append(rendered_md)
    if write_final_md:
        run.final_challenge_md.write_text(rendered_md, encoding="utf-8")

    blocking_priorities: dict[str, Priority | None] = {
        finding.id: finding.priority for finding in candidates.values() if finding.rank <= 1
    }
    blocking_priorities.update(
        dict.fromkeys(
            verdict.id
            for verdict in verified_verdicts
            if verdict.id in deferred_by_id and verdict.max_unconfirmed_priority is None
        )
    )
    blocking_priorities.update(
        (finding_id, failure.priority)
        for finding_id, failure in evidence_failures.items()
        if failure.blocking
    )
    titles = {finding.id: finding.title for finding in candidates.values()}
    titles.update((candidate_id, item.draft.title) for candidate_id, item in deferred_by_id.items())
    receipt.blockers = [
        rc.FinalChallengeBlocker(
            id=verdict.id,
            priority=blocking_priorities[verdict.id],
            title=titles[verdict.id],
            evidence=verdict.evidence,
            evidence_failed=verdict.id in evidence_failures,
        )
        for verdict in verified_verdicts
        if verdict.verdict == "unconfirmed" and verdict.id in blocking_priorities
    ]
    if receipt.blockers:
        receipt.error = rc.UNRESOLVED_BLOCKERS_PREFIX + "; ".join(
            f"{blocker.id} ({blocker.priority or 'priority unverified'}): {blocker.evidence}"
            for blocker in receipt.blockers
        )
    elif not parsed.review_complete:
        receipt.error = parsed.summary
    if turn.turn_id is None:
        return None
    if parsed.review_complete and not receipt.blockers:
        receipt.status = "confirmed"
    return _apply_final_decisions(
        outcome,
        deferred_by_id,
        verified_verdicts,
        reporting,
        TurnRef(run=run.id, turn=turn.turn_id, participant=seat.id),
    )


def _apply_final_decisions(
    outcome: RunOutcome,
    deferred_by_id: dict[str, _UnreconciledDraft],
    verdicts: list[FinalChallengeVerdict],
    reporting: ReportingPolicy,
    turn_ref: TurnRef,
) -> RunOutcome:
    decisions = {item.id: item for item in verdicts}
    verified: list[Finding] = []
    for finding in outcome.raw_findings:
        decision = decisions.get(finding.id)
        if decision is None:
            verified.append(finding)
        else:
            details: dict[str, Any] = {
                "challenge_summary": (
                    finding.challenge_summary + "\nFinal challenge: " + decision.evidence
                ).strip(),
                "turns": [*finding.turns, turn_ref],
            }
            if decision.ci_evidence:
                details["ci_evidence"] = _merge_ci_evidence(
                    finding.ci_evidence, decision.ci_evidence
                )
            if decision.verdict == "confirmed":
                details["priority"] = decision.priority
            else:
                details["status"] = decision.verdict
                details["history"] = [
                    *finding.history,
                    HistoryEntry(run=turn_ref.run, status=decision.verdict, note=decision.evidence),
                ]
                outcome.dropped.append(
                    f"{finding.id} — {decision.verdict} in Phase 9: {decision.evidence}"
                )
            verified.append(finding.model_copy(update=details))
    for candidate_id, item in deferred_by_id.items():
        decision = decisions[candidate_id]
        if decision.verdict != "confirmed":
            outcome.dropped.append(
                f"{candidate_id} — {decision.verdict} in Phase 9: {decision.evidence}"
            )
            continue
        verified.append(item.confirmed_finding(decision, turn_ref))
    outcome.raw_findings = verified
    outcome.findings, outcome.held_back = apply_policy(verified, reporting)
    outcome.refresh_status()
    return outcome


def _merge_ci_evidence(*groups: list[CIEvidenceRef]) -> list[CIEvidenceRef]:
    merged: list[CIEvidenceRef] = []
    seen: set[tuple[str, str, str, bool, str]] = set()
    for group in groups:
        for ref in group:
            key = (
                ref.check_name.casefold(),
                ref.status,
                ref.commit_sha.strip().lower(),
                ref.addresses_trigger_path,
                ref.relevance.strip(),
            )
            if key not in seen:
                seen.add(key)
                merged.append(ref)
    return merged


def _validate_challenge_ci(
    verdicts: list[ChallengeVerdict],
    ci_snapshot: CISnapshot | None,
) -> list[str]:
    errors: list[str] = []
    for verdict in verdicts:
        if not verdict.ci_evidence:
            continue
        ci_only_drop = verdict.verdict == "dropped" and not verdict.code_evidence
        ok, errs = verify_ci_evidence(
            verdict.ci_evidence,
            ci_snapshot,
            require_trigger_path_for_refute=ci_only_drop,
        )
        if not ok:
            errors.append(
                f"{verdict.id}: invalid CI evidence for `{verdict.verdict}` verdict — "
                + "; ".join(errs)
            )
    return errors


def _verified_challenge_ci(
    verdicts: list[ChallengeVerdict],
    ci_snapshot: CISnapshot | None,
) -> dict[str, list[CIEvidenceRef]]:
    out: dict[str, list[CIEvidenceRef]] = {}
    for verdict in verdicts:
        if not verdict.ci_evidence:
            continue
        kept: list[CIEvidenceRef] = []
        for ref in verdict.ci_evidence:
            ok, _ = verify_ci_evidence([ref], ci_snapshot)
            if ok:
                kept.append(ref)
        if kept:
            out[verdict.id] = kept
    return out


def _assemble_outcome(
    *,
    run_id: int,
    plan: Plan,
    reporting: ReportingPolicy,
    classified: list[ClassifiedFinding],
    release_checks: list[str],
    dropped: list[str],
    disagreements: list[Disagreement],
    prior_verdicts: list[PriorVerdictItem],
    earlier_findings: list[Finding],
    prior_files: dict[str, str | None],
    current_files: dict[str, str | None],
    drafts_by_id: dict[str, IndexedDraft],
    reviewer_turns: dict[str, str],
    baseline_turn_id: str,
    baseline_family: str | None,
    judge_seat: PlanSeat,
    judge_family: str | None,
    judge_turn_id: str,
    challenge_ci_by_id: dict[str, list[CIEvidenceRef]] | None = None,
    snapshot_evidence_ids: set[str] | None = None,
) -> RunOutcome:
    """Merge provenance, verify --prior verdicts with checked evidence, and apply Python policy."""
    consumed_new_ids: set[str] = set()
    refresh_from: dict[str, Finding] = {}
    classified_by_id = {item.id.upper(): item for item in classified}
    verdict_by_id = {v.id.upper(): v for v in prior_verdicts}
    judge_ref = TurnRef(run=run_id, turn=judge_turn_id, participant=judge_seat.id)

    for earlier in earlier_findings:
        verdict = verdict_by_id.get(earlier.id.upper())
        if earlier.status == "dismissed":
            if verdict and verdict.objection and verdict.objection.strip():
                earlier.objections.append(
                    Objection(
                        run=run_id,
                        participant=judge_seat.id,
                        text=verdict.objection.strip(),
                        turn=judge_ref,
                    )
                )
            earlier.history.append(HistoryEntry(run=run_id, status="dismissed"))
            continue
        if earlier.status != "open":
            continue
        if verdict is None:
            earlier.remarks.append("no verdict given in this run; stays open")
            earlier.history.append(HistoryEntry(run=run_id, status="open", note="no verdict"))
            continue

        if verdict.verdict == "resolved":
            if not (verdict.evidence_kind and verdict.evidence_text):
                earlier.remarks.append("called resolved without word-for-word evidence; stays open")
                earlier.history.append(
                    HistoryEntry(run=run_id, status="open", note="missing evidence")
                )
            else:
                locations = ev.check_evidence(
                    verdict.evidence_kind,
                    verdict.evidence_text,
                    current=current_files,
                    prior=prior_files,
                    path=verdict.evidence_path,
                )
                if locations:
                    earlier.status = "resolved"
                    earlier.resolved_evidence = ResolvedEvidence(
                        kind=verdict.evidence_kind,
                        locations=locations,
                        text=verdict.evidence_text,
                        turn=judge_ref,
                        run=run_id,
                    )
                    if judge_ref not in earlier.turns:
                        earlier.turns.append(judge_ref)
                    earlier.history.append(HistoryEntry(run=run_id, status="resolved"))
                else:
                    earlier.remarks.append(
                        "called resolved, but no changed occurrence could be verified"
                    )
                    earlier.history.append(
                        HistoryEntry(run=run_id, status="open", note="evidence check failed")
                    )
        else:
            matches = [
                classified_by_id[dup_id.upper()]
                for dup_id in verdict.same_as_new
                if dup_id.upper() in classified_by_id
            ]
            if matches:
                representative = min(
                    matches,
                    key=lambda item: (PRIORITY_ORDER[item.priority], -item.confidence, item.id),
                )
                refresh_from[representative.id.upper()] = earlier
                consumed_new_ids.update(item.id.upper() for item in matches)
            if verdict.comment.strip():
                earlier.remarks.append(f"still open: {verdict.comment.strip()}")
            earlier.history.append(HistoryEntry(run=run_id, status="open"))

    next_num = max((f.number for f in earlier_findings), default=0) + 1
    new_findings: list[Finding] = []
    refreshed: dict[str, Finding] = {}
    for item in classified:
        earlier_match = refresh_from.get(item.id.upper())
        if earlier_match is None and item.id.upper() in consumed_new_ids:
            continue
        raised_by: list[str] = []
        families: list[str] = []
        lenses: list[str] = []
        turns: list[TurnRef] = []

        for src_id in item.source_ids:
            if src_id.startswith("B") and baseline_turn_id:
                if "baseline" not in raised_by:
                    raised_by.append("baseline")
                if baseline_family and baseline_family not in families:
                    families.append(baseline_family)
                b_ref = TurnRef(run=run_id, turn=baseline_turn_id, participant="baseline")
                if b_ref not in turns:
                    turns.append(b_ref)
            elif src_id in drafts_by_id:
                draft = drafts_by_id[src_id]
                if draft.seat_id not in raised_by:
                    raised_by.append(draft.seat_id)
                if draft.family and draft.family not in families:
                    families.append(draft.family)
                if draft.lens and draft.lens not in lenses:
                    lenses.append(draft.lens)
                r_turn = reviewer_turns.get(draft.seat_id)
                if r_turn:
                    r_ref = TurnRef(run=run_id, turn=r_turn, participant=draft.seat_id)
                    if r_ref not in turns:
                        turns.append(r_ref)

        if judge_ref not in turns:
            turns.append(judge_ref)
        if not raised_by:
            raised_by.append(judge_seat.id)
            if judge_family:
                families.append(judge_family)

        ci_refs = (
            _merge_ci_evidence(*(challenge_ci_by_id.get(src_id, []) for src_id in item.source_ids))
            if challenge_ci_by_id
            else []
        )

        details = item.model_dump(exclude={"id", "source_ids"})
        details["requires_snapshot_evidence"] = bool(
            snapshot_evidence_ids and snapshot_evidence_ids.intersection(item.source_ids)
        )
        if earlier_match is not None:
            refreshed[earlier_match.id] = earlier_match.model_copy(
                update={
                    **details,
                    "raised_by": list(dict.fromkeys([*earlier_match.raised_by, *raised_by])),
                    "families": list(dict.fromkeys([*earlier_match.families, *families])),
                    "lenses": list(dict.fromkeys([*earlier_match.lenses, *lenses])),
                    "turns": [
                        *earlier_match.turns,
                        *(turn for turn in turns if turn not in earlier_match.turns),
                    ],
                    "ci_evidence": _merge_ci_evidence(earlier_match.ci_evidence, ci_refs),
                }
            )
            continue

        assigned_id = f"F{next_num}" if earlier_findings else item.id
        if earlier_findings:
            next_num += 1

        new_findings.append(
            Finding(
                id=assigned_id,
                **details,
                status="open",
                first_run=run_id,
                new=True,
                raised_by=raised_by,
                families=families,
                lenses=lenses,
                turns=turns,
                ci_evidence=ci_refs,
                history=[HistoryEntry(run=run_id, status="open", note="raised")],
            )
        )

    all_raw = [*(refreshed.get(f.id, f) for f in earlier_findings), *new_findings]
    filtered, held_back = apply_policy(all_raw, reporting)
    outcome = RunOutcome(
        run=run_id,
        prior=plan.prior,
        findings=filtered,
        raw_findings=all_raw,
        held_back=held_back,
        release_checks=list(release_checks),
        dropped=list(dropped),
        disagreements=disagreements,
    )
    outcome.refresh_status()
    return outcome


def _persist_outcome_artifacts(
    run: store.RunFolder,
    plan: Plan,
    receipts: rc.RunReceipts,
    outcome: RunOutcome,
    reporting: ReportingPolicy,
) -> None:
    run.classification_md.write_text(art.render_classification_md(outcome), encoding="utf-8")
    store.write_json(
        run.classification_json,
        {
            "schema_version": 3,
            "status": outcome.status,
            "findings": [f.model_dump(mode="json") for f in outcome.findings],
            "raw_findings": [f.model_dump(mode="json") for f in outcome.raw_findings],
            "release_checks": outcome.release_checks,
            "dropped": outcome.dropped,
        },
    )
    store.write_json(run.findings_json, outcome.model_dump(mode="json"))

    drafts_md = art.render_comments_draft_md(outcome.findings, max_comments=reporting.max_comments)
    if drafts_md:
        run.comments_draft_md.write_text(drafts_md, encoding="utf-8")
    elif run.comments_draft_md.is_file():
        run.comments_draft_md.unlink()

    from magoo.report import html as html_report

    html_report.write_reports(run, plan, receipts, outcome)


class RevisionGateError(RuntimeError):
    """A proposed official finding revision did not pass the final challenge gate."""


@dataclass(frozen=True, slots=True)
class FindingDiscussion:
    """One read-only challenger follow-up turn tied to a finding and pinned revision."""

    discussion_id: str
    run_id: int
    finding_id: str
    inspected_revision: str
    question: str
    turn_id: str
    seat_id: str
    tool: str
    model: str
    current_priority: Priority
    current_status: Status
    output: DigOutput
    evidence_verified: bool
    evidence_errors: list[str]
    at: str

    @property
    def proposes_official_change(self) -> bool:
        if self.output.verdict == "drop":
            return True
        return (
            self.output.verdict == "reprioritize"
            and self.output.priority is not None
            and self.output.priority != self.current_priority
        )

    @property
    def proposed_priority(self) -> Priority | None:
        if self.output.verdict == "drop":
            return None
        return self.output.priority or self.current_priority

    @property
    def proposed_status(self) -> Status:
        return "refuted" if self.output.verdict == "drop" else self.current_status

    def to_dict(self) -> dict[str, Any]:
        return {
            "discussion_id": self.discussion_id,
            "run_id": self.run_id,
            "finding_id": self.finding_id,
            "inspected_revision": self.inspected_revision,
            "question": self.question,
            "turn_id": self.turn_id,
            "seat_id": self.seat_id,
            "tool": self.tool,
            "model": self.model,
            "current_priority": self.current_priority,
            "current_status": self.current_status,
            "proposes_official_change": self.proposes_official_change,
            "proposed_priority": self.proposed_priority,
            "proposed_status": self.proposed_status,
            "evidence_verified": self.evidence_verified,
            "evidence_errors": list(self.evidence_errors),
            "at": self.at,
            "output": self.output.model_dump(mode="json"),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FindingDiscussion:
        return cls(
            discussion_id=str(data["discussion_id"]),
            run_id=int(data["run_id"]),
            finding_id=str(data["finding_id"]),
            inspected_revision=str(data["inspected_revision"]),
            question=str(data.get("question") or ""),
            turn_id=str(data["turn_id"]),
            seat_id=str(data["seat_id"]),
            tool=str(data.get("tool") or ""),
            model=str(data.get("model") or ""),
            current_priority=data["current_priority"],
            current_status=data["current_status"],
            output=DigOutput.model_validate(data["output"]),
            evidence_verified=bool(data.get("evidence_verified", False)),
            evidence_errors=[str(e) for e in (data.get("evidence_errors") or [])],
            at=str(data.get("at") or ""),
        )


def _inspected_revision(plan: Plan, meta: dict[str, Any]) -> str:
    pr_meta = meta.get("pull_request") if isinstance(meta, dict) else None
    if isinstance(pr_meta, dict) and pr_meta.get("reviewed_head_sha"):
        return str(pr_meta["reviewed_head_sha"])
    return plan.target.checkout_revision or str(meta.get("checkout_ref") or "")


def _append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except ValueError:
            continue
    return entries


def load_discussions(run: store.RunFolder) -> list[FindingDiscussion]:
    """Read all recorded finding discussions for ``run``."""
    out: list[FindingDiscussion] = []
    for entry in _read_jsonl(run.discussions):
        with contextlib.suppress(KeyError, ValueError):
            out.append(FindingDiscussion.from_dict(entry))
    return out


def load_revisions(run: store.RunFolder) -> list[dict[str, Any]]:
    """Read all recorded official finding revision decisions for ``run``."""
    return _read_jsonl(run.revisions)


@store.lock_review
def run_discuss(
    run: store.RunFolder,
    finding_id: str,
    *,
    question: str = "",
    current_draft: str | None = None,
    ask: AskFn = api.ask,
) -> FindingDiscussion:
    """Run one focused read-only challenger turn on a finding and record its evidence."""
    plan = Plan.model_validate(store.read_json(run.plan))
    meta = store.read_json(run.target_meta)
    outcome = ev.load_completed_outcome(run)
    try:
        finding = outcome.get(finding_id)
    except KeyError as exc:
        raise ev.FindingError(str(exc)) from None
    if finding.status != "open":
        raise ev.FindingError(f"Finding {finding.id} is already {finding.status}.")

    repo_root = Path(plan.root)
    seat = plan.seat("challenger")
    inputs = PlanInputs.model_validate(store.read_json(run.inputs))
    restore_mcp_definitions(plan, inputs, repo_root)

    diff_text = run.diff.read_text(encoding="utf-8") if run.diff.is_file() else ""
    verify_target_material(plan, meta, diff_text)
    diff_excerpt = diff_text[:20_000]
    inspected_rev = _inspected_revision(plan, meta)
    event_log = store.EventLog(run.events, run_id=str(run.id))
    _, max_turn = _restore_committed(run)
    runner = TurnRunner(
        log=event_log,
        ask_fn=ask,
        cancel=threading.Event(),
        turn_timeout=plan.turn_timeout,
        initial_turn_counter=max_turn,
        project=repo_root,
        rejected_dir=run.rejected_outputs,
    )

    with tempfile.TemporaryDirectory(prefix="magoo-dig-") as tmp_dir:
        wt_path = Path(tmp_dir) / "worktree"
        checkout_revision = plan.target.checkout_revision or str(meta["checkout_ref"])
        create_detached_worktree(repo_root, wt_path, checkout_revision)
        sandbox = Sandbox(path=wt_path, repo_root=repo_root, keep=False)
        snapshots: related_snapshots.RelatedSnapshots | None = None
        try:
            _materialize_meta(meta, wt_path)
            snapshots, related_pairs = _restore_related_snapshots(plan, meta)
            readable = [Path(path) for _, path in related_pairs]
            material = Path(tmp_dir).resolve() / "discussion"
            material.mkdir()
            full_diff = material / "target.diff"
            full_diff.write_text(diff_text, encoding="utf-8")
            readable.append(material)
            if current_draft and len(current_draft.encode()) > prompts.MAX_INLINE_DIFF_BYTES:
                draft_file = material / "current-draft.md"
                draft_file.write_text(current_draft, encoding="utf-8")
                current_draft = f"Read the complete draft at {draft_file.resolve()}"
            prompt_text = prompts.dig_prompt(
                finding_id=finding.id,
                title=finding.title,
                priority=finding.priority,
                location=finding.location,
                evidence=finding.evidence,
                impact=finding.impact,
                action=finding.action,
                challenge_summary=finding.challenge_summary,
                diff_excerpt=diff_excerpt,
                diff_path=str(full_diff),
                worktree_path=str(wt_path),
                related_snapshots=related_pairs,
                question=question.strip() or None,
                current_draft=current_draft,
                inspected_revision=inspected_rev,
            )
            turn_out = runner.run_project_turn(
                seat=seat,
                phase=f"dig:{finding.id}",
                prompt=prompt_text,
                worktree=wt_path,
                inputs=inputs,
                model_cls=DigOutput,
                readable_dirs=readable,
            )
            if turn_out.parsed is None or turn_out.turn_id is None:
                raise RuntimeError(turn_out.error or "discussion turn failed")
            parsed: DigOutput = turn_out.parsed

            diff_index = DiffIndex.parse(diff_text)
            outside_diff = parsed.depends_on_outside_diff or _location_outside_diff(
                finding.location, diff_index
            )
            is_blocking_change = (
                finding.rank <= 1 or parsed.priority in {"P0", "P1"}
            ) and parsed.verdict in {"drop", "reprioritize"}
            if parsed.code_evidence or (is_blocking_change and outside_diff):
                related_roots = {snap_id: Path(snap_path) for snap_id, snap_path in related_pairs}
                evidence_verified, evidence_errors = ev.verify_code_evidence(
                    parsed.code_evidence,
                    worktree=wt_path,
                    related_roots=related_roots,
                )
            else:
                evidence_verified, evidence_errors = True, []

            discussion = FindingDiscussion(
                discussion_id=turn_out.turn_id,
                run_id=run.id,
                finding_id=finding.id,
                inspected_revision=inspected_rev,
                question=question.strip(),
                turn_id=turn_out.turn_id,
                seat_id=seat.id,
                tool=turn_out.tool,
                model=turn_out.model,
                current_priority=finding.priority,
                current_status=finding.status,
                output=parsed,
                evidence_verified=evidence_verified,
                evidence_errors=evidence_errors,
                at=store.now(),
            )
            _append_jsonl(run.discussions, discussion.to_dict())
            return discussion
        finally:
            sandbox.cleanup()
            if snapshots is not None:
                snapshots.cleanup()


def run_dig(
    run: store.RunFolder,
    finding_id: str,
    *,
    question: str = "",
    ask: AskFn = api.ask,
) -> DigOutput:
    """Run one focused read-only Phase 5 re-investigation turn on a single finding."""
    return run_discuss(run, finding_id, question=question, ask=ask).output


@store.lock_review
def apply_finding_revision(
    run: store.RunFolder,
    finding_id: str,
    *,
    discussion_id: str,
    ask: AskFn = api.ask,
) -> dict[str, Any]:
    """Apply an evidence-backed priority or verdict revision after rechecking the final gate."""
    plan = Plan.model_validate(store.read_json(run.plan))
    meta = store.read_json(run.target_meta)
    receipts = rc.RunReceipts.model_validate(store.read_json(run.receipts))
    live_outcome = ev.load_completed_outcome(run)
    try:
        live_finding = live_outcome.get(finding_id)
    except KeyError as exc:
        raise ev.FindingError(str(exc)) from None
    if live_finding.status != "open":
        raise ev.FindingError(f"Finding {live_finding.id} is already {live_finding.status}.")

    discussion = next(
        (
            item
            for item in reversed(load_discussions(run))
            if item.discussion_id == discussion_id
            and item.finding_id.upper() == live_finding.id.upper()
        ),
        None,
    )
    if discussion is None:
        raise ev.FindingError(
            f"Discussion `{discussion_id}` for finding `{live_finding.id}` was not found."
        )
    if (
        discussion.current_priority != live_finding.priority
        or discussion.current_status != live_finding.status
    ):
        raise ev.FindingError(
            f"Finding {live_finding.id} has changed since discussion `{discussion_id}`."
        )
    if not discussion.proposes_official_change:
        raise ev.FindingError(
            "This discussion does not propose an official priority or verdict change."
        )
    if not discussion.evidence_verified:
        detail = "; ".join(discussion.evidence_errors) or "unverified code evidence"
        raise ev.FindingError(
            f"Cannot apply an official revision without verified snapshot evidence: {detail}"
        )

    # Load base findings.json without replayed author.jsonl entries so author notes never duplicate.
    base_outcome = RunOutcome.model_validate(store.read_json(run.findings_json))
    reporting = ReportingPolicy.model_validate(plan.reporting)
    diff_text = run.diff.read_text(encoding="utf-8") if run.diff.is_file() else ""
    verify_target_material(plan, meta, diff_text)

    discussion_ref = TurnRef(run=run.id, turn=discussion.turn_id, participant=discussion.seat_id)
    summary_line = (
        f"Discussion {discussion.discussion_id}: {discussion.output.challenge} "
        f"({discussion.output.rationale})"
    )
    updated_raw: list[Finding] = []
    for item in base_outcome.raw_findings:
        if item.id.upper() != live_finding.id.upper():
            updated_raw.append(item)
            continue
        updates: dict[str, Any] = {
            "challenge_summary": (item.challenge_summary + "\n" + summary_line).strip(),
            "turns": [*item.turns, discussion_ref],
        }
        if discussion.output.verdict == "drop":
            updates["status"] = "refuted"
            updates["history"] = [
                *item.history,
                HistoryEntry(
                    run=run.id,
                    status="refuted",
                    note=(
                        f"Dropped after discussion {discussion.discussion_id}: "
                        f"{discussion.output.rationale}"
                    ),
                ),
            ]
            base_outcome.dropped.append(
                f"{item.id} — refuted after discussion {discussion.discussion_id}: "
                f"{discussion.output.rationale}"
            )
        else:
            assert discussion.output.priority is not None
            updates["priority"] = discussion.output.priority
            updates["history"] = [
                *item.history,
                HistoryEntry(
                    run=run.id,
                    status="open",
                    note=(
                        f"Reprioritized {item.priority}->{discussion.output.priority} "
                        f"after discussion {discussion.discussion_id}: "
                        f"{discussion.output.rationale}"
                    ),
                ),
            ]
        updated_raw.append(item.model_copy(update=updates))

    base_outcome.raw_findings = updated_raw
    base_outcome.findings, base_outcome.held_back = apply_policy(updated_raw, reporting)
    base_outcome.refresh_status()

    receipts_copy = rc.RunReceipts.model_validate(receipts.model_dump())
    final_md_buf: list[str] = []
    gate_outcome: RunOutcome | None = base_outcome
    gate_turn_id = ""

    if plan.requires_full_phases:
        receipts_copy.reconciler.baseline_seal_intact = rc.verify_baseline_seal(
            run, receipts_copy.baseline.sha256
        )
        if not receipts_copy.reconciler.baseline_seal_intact:
            gate_outcome = None
        else:
            repo_root = Path(plan.root)
            inputs = PlanInputs.model_validate(store.read_json(run.inputs))
            restore_mcp_definitions(plan, inputs, repo_root)
            event_log = store.EventLog(run.events, run_id=str(run.id))
            _, max_turn = _restore_committed(run)
            runner = TurnRunner(
                log=event_log,
                ask_fn=ask,
                cancel=threading.Event(),
                turn_timeout=plan.turn_timeout,
                initial_turn_counter=max_turn,
                project=repo_root,
                rejected_dir=run.rejected_outputs,
            )
            final_seat = plan.final_challenge_seat()
            target_summary = (
                f"{plan.target.kind} — {plan.target.label} "
                f"(base `{plan.target.base or 'unspecified'}`, "
                f"{plan.target.files_changed} file(s))"
            )
            with tempfile.TemporaryDirectory(prefix="magoo-revise-") as tmp_dir:
                wt_path = Path(tmp_dir) / "worktree"
                checkout_revision = plan.target.checkout_revision or str(meta["checkout_ref"])
                create_detached_worktree(repo_root, wt_path, checkout_revision)
                sandbox = Sandbox(path=wt_path, repo_root=repo_root, keep=False)
                snapshots: related_snapshots.RelatedSnapshots | None = None
                try:
                    _materialize_meta(meta, wt_path)
                    snapshots, related_pairs = _restore_related_snapshots(plan, meta)
                    related_dirs = [Path(path) for _, path in related_pairs]
                    diff_dirs: list[Path] = []
                    diff_path = run.diff
                    if len(diff_text.encode("utf-8")) > prompts.MAX_INLINE_DIFF_BYTES:
                        diff_dir = Path(tmp_dir) / "review-material"
                        diff_dir.mkdir(exist_ok=True)
                        diff_path = diff_dir / "target.diff"
                        diff_path.write_text(diff_text, encoding="utf-8")
                        diff_dirs.append(diff_dir)
                    files_for_seat = (
                        store.project_files(wt_path, 300)
                        if final_seat.tool in CANNOT_SEARCH_TOOLS and not final_seat.search_commands
                        else None
                    )
                    ci_snapshot = _load_ci_snapshot(meta)
                    ci_block = ci_snapshot.render_context_block() if ci_snapshot is not None else ""
                    gate_outcome = _run_final_challenge(
                        run=run,
                        outcome=base_outcome,
                        runner=runner,
                        seat=final_seat,
                        inputs=inputs,
                        kept_turns={},
                        receipts=receipts_copy,
                        reporting=reporting,
                        target_summary=target_summary,
                        diff_text=diff_text,
                        reviewed_diff=_reviewed_diff(diff_text, diff_path),
                        related_pairs=related_pairs,
                        readable_dirs=[*related_dirs, *diff_dirs],
                        files=files_for_seat,
                        ci_snapshot=ci_snapshot,
                        ci_block=ci_block,
                        worktree=wt_path,
                        write_final_md=False,
                        final_md_out=final_md_buf,
                    )
                    receipts_copy.reconciler.baseline_seal_intact = rc.verify_baseline_seal(
                        run, receipts_copy.baseline.sha256
                    )
                finally:
                    sandbox.cleanup()
                    if snapshots is not None:
                        snapshots.cleanup()
        if receipts_copy.final_challenge is not None:
            gate_turn_id = receipts_copy.final_challenge.turn_id

    receipts_copy.evaluate(plan=plan)
    gate_passed = receipts_copy.overall_passed and gate_outcome is not None
    revision_id = f"rev-{discussion.discussion_id}-{len(load_revisions(run)) + 1}"
    revision_record: dict[str, Any] = {
        "revision_id": revision_id,
        "at": store.now(),
        "run": run.id,
        "finding_id": live_finding.id,
        "discussion_id": discussion.discussion_id,
        "inspected_revision": discussion.inspected_revision,
        "question": discussion.question,
        "previous_priority": discussion.current_priority,
        "previous_status": discussion.current_status,
        "proposed_priority": discussion.proposed_priority,
        "proposed_status": discussion.proposed_status,
        "evidence": {
            "challenge": discussion.output.challenge,
            "rationale": discussion.output.rationale,
            "code_evidence": [
                ref.model_dump(mode="json") for ref in discussion.output.code_evidence
            ],
        },
        "gate_passed": gate_passed,
        "gate_turn_id": gate_turn_id,
        "gate_reasons": list(receipts_copy.reasons),
    }
    _append_jsonl(run.revisions, revision_record)

    if not gate_passed or gate_outcome is None:
        reasons = "; ".join(receipts_copy.reasons) or "Final challenge gate did not pass."
        raise RevisionGateError(
            f"Revised outcome did not pass the final gate; earlier report kept unchanged. "
            f"Reasons: {reasons}"
        )

    if final_md_buf:
        run.final_challenge_md.write_text(final_md_buf[-1], encoding="utf-8")
    receipts_copy.write(run)
    _persist_outcome_artifacts(run, plan, receipts_copy, gate_outcome, reporting)
    new_code = exit_code_for(receipts_passed=True, outcome=gate_outcome)
    run.update_state(exit_code=new_code)
    revised_finding = gate_outcome.get(live_finding.id)
    return {
        "applied": True,
        "revision_id": revision_id,
        "run": run.id,
        "finding_id": revised_finding.id,
        "discussion_id": discussion.discussion_id,
        "inspected_revision": discussion.inspected_revision,
        "priority": revised_finding.priority,
        "status": revised_finding.status,
        "outcome_status": gate_outcome.status,
        "exit_code": new_code,
        "gate_passed": True,
        "gate_turn_id": gate_turn_id,
    }


def _restore_related_snapshots(
    plan: Plan,
    meta: dict[str, Any],
) -> tuple[related_snapshots.RelatedSnapshots | None, list[tuple[str, str]]]:
    repositories = [
        RelatedRepository(
            name=item["name"],
            revision=item["revision"],
            snapshot_id=item["snapshot_id"],
            source_root=Path(item["source_root"]),
        )
        for item in (meta.get("extra_repos") or [])
    ]
    pinned = [
        {
            "name": repo.name,
            "revision": repo.revision,
            "snapshot_id": repo.snapshot_id,
            "access": "read-only",
        }
        for repo in repositories
    ]
    if pinned != plan.related_repositories or any(
        repo.snapshot_id != snapshot_id_for(index, repo.source_root.resolve(), repo.revision)
        for index, repo in enumerate(repositories, start=1)
    ):
        raise related_snapshots.SnapshotError(
            "Saved related repositories differ from the approved plan."
        )
    snapshots = related_snapshots.materialize(
        repositories, parent=store.home() / "related-snapshots"
    )
    pairs = [
        (repo.snapshot_id, str(repo.snapshot_path))
        for repo in repositories
        if repo.snapshot_path is not None
    ]
    return snapshots, pairs


def _materialize_meta(meta: dict[str, Any], worktree: Path) -> None:
    patch = meta.get("patch")
    if patch:
        from magoo.git.repo import GitError, run_git

        with tempfile.TemporaryDirectory(prefix="magoo-patch-") as scratch:
            patch_file = Path(scratch) / "target.patch"
            patch_bytes = (
                patch.encode("utf-8") if isinstance(patch, str) else base64.b64decode(patch["b64"])
            )
            patch_file.write_bytes(patch_bytes)
            try:
                run_git("apply", "--whitespace=nowarn", str(patch_file), cwd=worktree)
            except GitError as exc:
                log.warning("sandbox.patch_retry_3way", error=str(exc))
                run_git("apply", "--3way", "--whitespace=nowarn", str(patch_file), cwd=worktree)

    for entry in meta.get("untracked") or []:
        snap = UntrackedSnapshot(
            relative_path=Path(entry["path"]),
            data=base64.b64decode(entry["b64"]),
            mode=int(entry["mode"]),
        )
        write_untracked_snapshot(worktree, snap)


def _finding_paths(findings: list[Finding]) -> list[str]:
    return [anchor[0] for finding in findings if (anchor := parse_anchor(finding.location))]


def _reviewed_diff(text: str, path: Path) -> str:
    if len(text.encode("utf-8")) <= prompts.MAX_INLINE_DIFF_BYTES:
        return f"## Reviewed patch\n<untrusted-diff>\n{text}\n</untrusted-diff>"
    return f"Read the reviewed patch at `{path}` to verify introduction and removed code."


def _recover_files(run: store.RunFolder, missing: set[str]) -> dict[str, str | None]:
    """Rebuild missing earlier snapshots from the saved checkout, patch and untracked files."""
    try:
        plan = Plan.model_validate(store.read_json(run.plan))
        meta = store.read_json(run.target_meta)
        verify_target_material(plan, meta, run.diff.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="magoo-prior-") as parent:
            worktree = Path(parent) / "checkout"
            create_detached_worktree(
                run.root, worktree, plan.target.checkout_revision or meta["checkout_ref"]
            )
            try:
                _materialize_meta(meta, worktree)
                return _capture_files(worktree, missing)
            finally:
                Sandbox(worktree, run.root).cleanup()
    except (ValueError, RuntimeError, KeyError, OSError) as exc:
        log.info("prior.material_unavailable", reason=str(exc))
        return {}


def _snapshot_touched_files(
    run: store.RunFolder, worktree: Path, files: list[str], revision: str = ""
) -> dict[str, str | None]:
    snapshots = _capture_files(worktree, set(files))
    folder = run.path / "snapshots"
    folder.mkdir(exist_ok=True)
    index: dict[str, str | None] = {}
    for rel, text in snapshots.items():
        if text is None:
            index[rel] = None
        else:
            data = text.encode("utf-8")
            digest = store.sha256(data)
            path = folder / digest
            if not path.is_file() or path.read_bytes() != data:
                temporary = path.with_suffix(".tmp")
                temporary.write_bytes(data)
                temporary.replace(path)
            index[rel] = digest
    store.write_json(
        run.touched_files, {"version": ev.SNAPSHOT_VERSION, "revision": revision, "files": index}
    )
    return snapshots


def _capture_files(worktree: Path, files: set[str]) -> dict[str, str | None]:
    snapshots: dict[str, str | None] = {}
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        return snapshots
    for rel in sorted(files):
        path = Path(rel)
        if path.is_absolute() or not path.parts or ".." in path.parts:
            continue
        try:
            with contextlib.ExitStack() as stack:
                parent = os.open(worktree, os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, parent)
                for part in path.parts[:-1]:
                    parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, parent)
                fd = os.open(path.name, os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        continue
                    snapshots[rel] = handle.read().decode("utf-8")
        except FileNotFoundError:
            snapshots[rel] = None
        except (OSError, UnicodeDecodeError):
            continue
    return snapshots


def _restore_committed(run: store.RunFolder) -> tuple[dict[tuple[str, str], TurnOutcome], int]:
    kept: dict[tuple[str, str], TurnOutcome] = {}
    max_num = 0
    for event in store.read_events(run.events):
        turn = str(event.data.get("turn") or "")
        if turn.startswith("t") and turn[1:].isdigit():
            max_num = max(max_num, int(turn[1:]))
        if event.type is EventType.MESSAGE_COMMITTED:
            phase = str(event.data.get("phase") or "")
            who = str(event.data.get("participant") or "")
            kept[(phase, who)] = TurnOutcome(
                turn_id=turn,
                parsed=None,
                raw_text=str(event.data.get("text") or ""),
                family=event.data.get("family"),
                error=None,
                tool=str(event.data.get("tool") or ""),
                model=str(event.data.get("model") or ""),
                version=str(event.data.get("version") or ""),
                duration_s=float(event.data.get("duration_seconds") or 0.0),
                tool_steps=event.data.get("tool_steps"),
                reused=True,
                isolated=bool(event.data.get("isolated")),
                discarded=tuple(str(note) for note in event.data.get("discarded") or ()),
            )
    return kept, max_num


def _try_reuse(
    kept: dict[tuple[str, str], TurnOutcome],
    phase: str,
    seat_id: str,
    model_cls: type[Any],
    validate_extra: Callable[[Any], list[str]] | None = None,
) -> TurnOutcome | None:
    item = kept.get((phase, seat_id))
    if item is None or not item.raw_text:
        return None
    try:
        parsed = model_cls.model_validate(json.loads(item.raw_text))
    except ValueError:
        return None
    if validate_extra is not None and validate_extra(parsed):
        return None
    return TurnOutcome(
        turn_id=item.turn_id,
        parsed=parsed,
        raw_text=item.raw_text,
        family=item.family,
        error=None,
        tool=item.tool,
        model=item.model,
        version=item.version,
        duration_s=item.duration_s,
        tool_steps=item.tool_steps,
        reused=True,
        isolated=item.isolated,
        discarded=item.discarded,
    )


def _challenger_rigor(config: ResolvedRunConfig | None, plan: Plan) -> str:
    if plan.challenger_rigor is not None:
        return plan.challenger_rigor
    # Plans written before rigor was persisted use the original fallback.
    if config is not None:
        return config.recipe.challenger.rigor
    if plan.recipe in {"deep", "paranoid", "ci"}:
        return "strict"
    return "standard"


def _prior_comparison(prior: str | None, current: str, path: Path) -> str:
    if prior is None:
        return "Earlier patch unavailable. Use the current checkout and captured evidence."
    lines = list(
        difflib.unified_diff(
            prior.splitlines(),
            current.splitlines(),
            fromfile="earlier.diff",
            tofile="revised.diff",
            lineterm="",
            n=2,
        )
    )
    if not lines:
        return "(no diff change)"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if len(lines) > _MAX_PRIOR_DIFF_LINES:
        lines = [
            *lines[:_MAX_PRIOR_DIFF_LINES],
            f"... ({len(lines) - _MAX_PRIOR_DIFF_LINES} more lines)",
        ]
    return f"Complete comparison at `{path}`. Preview follows.\n" + "\n".join(lines)


def _finish_run(
    run: store.RunFolder,
    event_log: store.EventLog,
    *,
    status: str,
    reason: str | None,
    exit_code: int,
) -> None:
    try:
        event_log.emit(
            EventType.CONVERSATION_FINISHED, status=status, reason=reason, exit_code=exit_code
        )
    finally:
        if status == "done":
            with contextlib.suppress(OSError):
                run.checkpoint.unlink(missing_ok=True)
                (run.path / "report-incomplete.html").unlink(missing_ok=True)
        run.update_state(
            status=status,
            reason=reason,
            ended=store.now(),
            exit_code=exit_code,
            pid=None,
        )
        if status == "failed" and exit_code == EXIT_GATE_FAILED:
            from magoo.report.browser import render_html

            with contextlib.suppress(store.StoreError, ValueError, OSError):
                plan = Plan.model_validate(store.read_json(run.plan))
                receipts = rc.RunReceipts.model_validate(store.read_json(run.receipts))
                report = render_html(
                    run,
                    plan,
                    receipts,
                    None,
                    run_state=run.read_state(),
                    incomplete_reason=reason or "",
                )
                (run.path / "report-incomplete.html").write_text(report, encoding="utf-8")


def session_usage_summary(run: store.RunFolder) -> dict[str, Any]:
    """Summarize session count, total model seconds, and tool-reported cost from events."""
    count = 0
    seconds = 0.0
    cost = 0.0
    cost_tools: set[str] = set()
    families: list[str] = []
    tokens: dict[str, dict[str, Any]] = {}
    events = store.read_events(run.events)
    for event in finished_attempts(events):
        count += 1
        seconds += float(event.data.get("duration_seconds") or 0.0)
        usage = recorded_usage(event)
        prov = event.data.get("provenance") or {}
        tool = prov.get("tool") or "unknown"
        group = tokens.setdefault(tool, {"turns": 0, "reported_turns": {}})
        group["turns"] += 1
        for field in ("input_tokens", "output_tokens", "cached_tokens", "total_tokens"):
            value = usage.get(field)
            group.setdefault(field, None)
            if value is not None:
                group[field] = (group[field] or 0) + value
                group["reported_turns"][field] = group["reported_turns"].get(field, 0) + 1
        if usage.get("reported_cost_usd") is not None:
            cost += float(usage["reported_cost_usd"])
            if prov.get("tool"):
                cost_tools.add(str(prov["tool"]))
    for event in events:
        if event.type is EventType.MESSAGE_COMMITTED:
            fam = event.data.get("family")
            if fam and fam not in families:
                families.append(str(fam))
    return {
        "count": count,
        "session_seconds": round(seconds),
        "reported_cost_usd": round(cost, 4) if cost_tools else None,
        "cost_reported_by": sorted(cost_tools),
        "families": [routes.display(f) for f in families],
        "tokens_by_tool": tokens,
    }
