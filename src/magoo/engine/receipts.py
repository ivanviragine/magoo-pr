"""Phase receipts and method-integrity validation.

Every stage Magoo spawns records a verifiable receipt in ``receipts.json``:
- Baseline: SHA-256 seal of ``baseline-review.md`` captured right after Phase 0
  and re-verified before & after Stage 3.
- Reviewers: every assigned lens slug addressed + ``tool_steps`` + model provenance.
- Challenger: 100% ID coverage across all drafted ``F*`` candidates.
- Reconciler/Classifier: 100% ID coverage across all ``B*`` and confirmed ``F*`` IDs.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from magoo import store
from magoo.findings.models import Finding
from magoo.method.lenses import resolve_lens
from magoo.method.schemas import (
    ChallengeOutput,
    ClassifiedFinding,
    FinalChallengeOutput,
    FinalChallengeVerdict,
    Priority,
    PriorVerdictItem,
    QuickChallengeClassifyOutput,
    ReconcileClassifyOutput,
    ReviewerOutput,
)
from magoo.targets.ci import CIStatus

if TYPE_CHECKING:
    from magoo.engine.plan import Plan

StageStatus = Literal["confirmed", "skipped", "failed", "pending"]
FirewallStatus = Literal["confirmed", "unverified", "skipped", "failed"]
UNRESOLVED_BLOCKERS_PREFIX = "Unresolved blocking findings: "


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BaselineReceipt(_Model):
    status: StageStatus = "pending"
    sha256: str = ""
    concern_ids: list[str] = Field(default_factory=list)
    tool: str = ""
    model: str = ""
    version: str = ""
    duration_s: float = 0.0
    tool_steps: int | None = None
    turn_id: str = ""
    error: str | None = None
    isolated: bool = False


class ReviewerReceipt(_Model):
    seat_id: str
    status: StageStatus = "pending"
    lenses_assigned: list[str] = Field(default_factory=list)
    lenses_covered: list[str] = Field(default_factory=list)
    lenses_missing: list[str] = Field(default_factory=list)
    draft_ids: list[str] = Field(default_factory=list)
    tool: str = ""
    model: str = ""
    version: str = ""
    duration_s: float = 0.0
    tool_steps: int | None = None
    turn_id: str = ""
    error: str | None = None


class ChallengerReceipt(_Model):
    status: StageStatus = "pending"
    input_ids: list[str] = Field(default_factory=list)
    verdicted_ids: list[str] = Field(default_factory=list)
    confirmed_ids: list[str] = Field(default_factory=list)
    unconfirmed_ids: list[str] = Field(default_factory=list)
    evidence_pending_ids: list[str] = Field(default_factory=list)
    dropped_ids: list[str] = Field(default_factory=list)
    missing_ids: list[str] = Field(default_factory=list)
    discarded_evidence: list[str] = Field(default_factory=list)
    tool: str = ""
    model: str = ""
    version: str = ""
    duration_s: float = 0.0
    tool_steps: int | None = None
    turn_id: str = ""
    error: str | None = None


class ReconcilerReceipt(_Model):
    status: StageStatus = "pending"
    baseline_seal_intact: bool = True
    baseline_ids_expected: list[str] = Field(default_factory=list)
    baseline_ids_accounted: list[str] = Field(default_factory=list)
    confirmed_ids_expected: list[str] = Field(default_factory=list)
    confirmed_ids_accounted: list[str] = Field(default_factory=list)
    promoted_ids: list[str] = Field(default_factory=list)
    missing_ids: list[str] = Field(default_factory=list)
    deferred_evidence_ids: list[str] = Field(default_factory=list)
    tool: str = ""
    model: str = ""
    version: str = ""
    duration_s: float = 0.0
    tool_steps: int | None = None
    turn_id: str = ""
    error: str | None = None


class FinalChallengeBlocker(_Model):
    id: str
    priority: Priority | None
    title: str
    evidence: str
    evidence_failed: bool


class FinalChallengeReceipt(_Model):
    status: StageStatus = "pending"
    input_ids: list[str] = Field(default_factory=list)
    verdicts: list[FinalChallengeVerdict] = Field(default_factory=list)
    review_complete: bool | None = None
    blockers: list[FinalChallengeBlocker] = Field(default_factory=list)
    summary: str = ""
    input_sha256: str = ""
    tool: str = ""
    model: str = ""
    version: str = ""
    duration_s: float = 0.0
    tool_steps: int | None = None
    turn_id: str = ""
    error: str | None = None


class RunReceipts(_Model):
    """Top-level receipt document persisted at ``receipts.json``."""

    recipe: str
    method_version: str = "1.15"
    firewall_status: FirewallStatus = "skipped"
    require_baseline_isolation: bool = False
    scoped_lenses: list[str] = Field(default_factory=list)
    context_sha256: str = ""
    ci_status: CIStatus = "missing"
    ci_commit_sha: str = ""
    ci_counts: dict[str, int] = Field(default_factory=dict)
    baseline: BaselineReceipt = Field(default_factory=BaselineReceipt)
    reviewers: list[ReviewerReceipt] = Field(default_factory=list)
    challenger: ChallengerReceipt = Field(default_factory=ChallengerReceipt)
    reconciler: ReconcilerReceipt = Field(default_factory=ReconcilerReceipt)
    final_challenge: FinalChallengeReceipt | None = None
    overall_passed: bool = False
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def write(self, run: store.RunFolder) -> None:
        store.write_json(run.receipts, self.model_dump(mode="json"))

    @property
    def failed_phase(self) -> str | None:
        if self.overall_passed:
            return None
        if self.baseline.status not in {"confirmed", "skipped"}:
            return "baseline"
        if not self.reviewers or any(
            seat.status != "confirmed" or seat.lenses_missing for seat in self.reviewers
        ):
            return "reviewer"
        if self.challenger.status not in {"confirmed", "skipped"} or self.challenger.missing_ids:
            return "challenger"
        if self.reconciler.status not in {"confirmed", "skipped"} or self.reconciler.missing_ids:
            return "synthesizer"
        if not self.final_challenge or self.final_challenge.status != "confirmed":
            return "final-challenge"
        return "verification"

    def evaluate(self, *, plan: Plan | None = None) -> None:
        """Compute ``overall_passed``, ``firewall_status``, ``reasons``, and ``warnings``."""
        reasons: list[str] = []
        warnings: list[str] = []

        require_isolation = self.require_baseline_isolation or (
            plan is not None and plan.require_baseline_isolation
        )
        if self.baseline.status == "confirmed":
            if not self.reconciler.baseline_seal_intact:
                self.firewall_status = "failed"
                reasons.append(
                    "baseline-review.md SHA-256 seal changed after Phase 0 "
                    "— baseline integrity broken"
                )
            elif self.baseline.isolated:
                self.firewall_status = "confirmed"
            elif require_isolation:
                self.firewall_status = "failed"
                reasons.append(
                    "Baseline seal matched, but outside-workspace read isolation was not "
                    "verified (required by policy)."
                )
            else:
                self.firewall_status = "unverified"
                warnings.append(
                    "The baseline seal matched, but the backend did not verify "
                    "outside-workspace read isolation."
                )
        elif self.baseline.status == "skipped":
            self.firewall_status = "skipped"
        else:
            self.firewall_status = "failed"
            reasons.append(f"Baseline stage failed: {self.baseline.error or self.baseline.status}")

        if not self.reviewers:
            reasons.append("No reviewer seats ran.")
        for rev in self.reviewers:
            if rev.status != "confirmed":
                reasons.append(
                    f"Reviewer `{rev.seat_id}` did not complete: {rev.error or rev.status}"
                )
            elif rev.lenses_missing:
                missing_lenses = ", ".join(rev.lenses_missing)
                reasons.append(f"Reviewer `{rev.seat_id}` missed assigned lenses: {missing_lenses}")
            if rev.status == "confirmed" and rev.tool_steps == 0:
                warnings.append(
                    f"Reviewer `{rev.seat_id}` answered with 0 tool steps "
                    "(did not open repository files)."
                )

        if self.challenger.status not in {"confirmed", "skipped"}:
            ch_err = self.challenger.error or self.challenger.status
            reasons.append(f"Challenger stage did not complete: {ch_err}")
        elif self.challenger.missing_ids:
            reasons.append(
                f"Challenger skipped candidate ID(s): {', '.join(self.challenger.missing_ids)}"
            )
        if (
            self.challenger.status == "confirmed"
            and self.challenger.input_ids
            and self.challenger.tool_steps == 0
        ):
            warnings.append(
                "Challenger answered with 0 tool steps "
                "(did not open repository files to verify findings)."
            )
        if self.challenger.status == "confirmed" and self.challenger.discarded_evidence:
            warnings.append(
                "Challenger evidence was malformed after retries and was discarded: "
                + "; ".join(self.challenger.discarded_evidence)
            )

        if self.reconciler.status not in {"confirmed", "skipped"}:
            reasons.append(
                f"Reconciler/classifier stage did not complete: "
                f"{self.reconciler.error or self.reconciler.status}"
            )
        elif self.reconciler.missing_ids:
            reasons.append(
                f"Reconciler/classifier dropped ID(s) without accounting: "
                f"{', '.join(self.reconciler.missing_ids)}"
            )
        if self.reconciler.deferred_evidence_ids:
            warnings.append(
                "Magoo carried candidates without a reconciliation finding into Phase 9: "
                + ", ".join(self.reconciler.deferred_evidence_ids)
            )

        if (
            self.final_challenge is not None
            and self.final_challenge.status == "confirmed"
            and self.final_challenge.input_ids
            and self.final_challenge.tool_steps == 0
        ):
            warnings.append(
                "Final challenge answered with 0 tool steps "
                "(did not open repository files to verify proposed findings)."
            )

        if plan is not None and plan.requires_full_phases:
            expected_seats = Counter(seat.id for seat in plan.seats if seat.stage == "reviewer")
            if Counter(receipt.seat_id for receipt in self.reviewers) != expected_seats:
                reasons.append("Reviewer receipts do not match the approved seats.")
            if not self.context_sha256:
                reasons.append("Phase 1 did not prepare the review context.")
            if self.baseline.status == "confirmed" and not self.baseline.sha256:
                reasons.append("The blind baseline is missing its seal.")
            stages: tuple[
                tuple[
                    str, BaselineReceipt | ReviewerReceipt | ChallengerReceipt | ReconcilerReceipt
                ],
                ...,
            ] = (
                ("Baseline", self.baseline),
                *((f"Reviewer {reviewer.seat_id}", reviewer) for reviewer in self.reviewers),
                ("Challenger", self.challenger),
                ("Reconciler", self.reconciler),
            )
            for name, receipt in stages:
                if receipt.status == "skipped" or (
                    receipt.status == "confirmed" and not receipt.turn_id
                ):
                    reasons.append(f"{name} has no completed review turn.")

            final = self.final_challenge
            if final is None or final.status != "confirmed" or not final.turn_id:
                detail = (final.error or final.status) if final is not None else "missing"
                reasons.append(f"Final challenge did not pass: {detail}")
            elif Counter(final.input_ids) != Counter(item.id for item in final.verdicts):
                reasons.append("Final challenge receipt does not cover its candidate IDs.")

        self.reasons = reasons
        self.warnings = warnings
        self.overall_passed = not reasons


def verify_baseline_seal(run: store.RunFolder, expected_sha: str) -> bool:
    """Confirm ``baseline-review.md`` still matches its Phase 0 SHA-256 seal."""
    if not expected_sha:
        return True
    if not run.baseline_md.is_file():
        return False
    actual = store.sha256(run.baseline_md.read_bytes())
    return actual == expected_sha


def validate_reviewer_output(
    output: ReviewerOutput,
    assigned_lenses: Sequence[str],
    *,
    require_checked: bool = True,
    extra: Mapping[str, str] | None = None,
) -> list[str]:
    """Return missing-lens errors if a reviewer skipped any assigned lens."""
    assigned = {lens.lower(): lens for lens in assigned_lenses}
    covered = set()
    for note in output.lens_notes:
        slug = resolve_lens(note.lens, extra=extra) or assigned.get(note.lens.strip().lower())
        if slug is None or len(note.notes.strip()) < 3:
            continue
        detail = note.notes.casefold().strip(" .-\u2013\u2014")
        if require_checked and (
            len(detail) < 3
            or detail in {"n/a", "not applicable", "not checked", "not reviewed", "skipped", "todo"}
        ):
            continue
        covered.add(slug)
    missing = [lens for lens in assigned_lenses if lens not in covered]
    if missing:
        return [
            f"Missing lens_notes entries for assigned lens(es): {', '.join(missing)}. "
            "Emit one entry per assigned lens (use 'N/A — <reason>' if not applicable)."
        ]
    return []


def validate_challenge_output(
    output: ChallengeOutput | QuickChallengeClassifyOutput,
    expected_ids: Sequence[str],
) -> list[str]:
    """Return coverage/consistency errors for Stage 2 challenge verdicts."""
    errors: list[str] = []
    expected = list(expected_ids)
    seen = [v.id for v in output.verdicts]
    if len(seen) != len(set(seen)):
        errors.append("Duplicate finding IDs in verdicts.")
    missing = [fid for fid in expected if fid not in seen]
    extra = [fid for fid in seen if fid not in expected]
    if missing:
        errors.append(f"Missing challenge verdicts for candidate ID(s): {', '.join(missing)}")
    if extra:
        errors.append(f"Verdicts contain unknown candidate ID(s): {', '.join(extra)}")

    if isinstance(output, QuickChallengeClassifyOutput):
        confirmed = {v.id for v in output.verdicts if v.verdict == "confirmed"}
        errors.extend(_validate_classification_sources(output.findings, confirmed))
        reported_sources = {sid for f in output.findings for sid in f.source_ids}
        dropped_ids = {d.id for d in output.dropped}
        duplicates = reported_sources & dropped_ids
        if duplicates:
            errors.append(f"Classified and dropped ID(s): {', '.join(sorted(duplicates))}")
        unaccounted = sorted(confirmed - reported_sources - dropped_ids)
        if unaccounted:
            errors.append(
                f"Confirmed ID(s) neither in findings nor in dropped: {', '.join(unaccounted)}"
            )
    return errors


def validate_final_challenge(
    output: FinalChallengeOutput, expected_ids: Sequence[str]
) -> list[str]:
    counts = Counter(item.id for item in output.verdicts)
    missing = set(expected_ids) - counts.keys()
    unknown = counts.keys() - set(expected_ids)
    repeated = [key for key, count in counts.items() if count > 1]
    errors: list[str] = []
    if missing:
        errors.append(f"Missing final challenge verdicts: {', '.join(sorted(missing))}")
    if unknown:
        errors.append(f"Unknown final challenge IDs: {', '.join(sorted(unknown))}")
    if repeated:
        errors.append(f"Duplicate final challenge IDs: {', '.join(sorted(repeated))}")
    return errors


def validate_reconcile_output(
    output: ReconcileClassifyOutput,
    *,
    baseline_ids: Sequence[str],
    confirmed_ids: Sequence[str],
    evidence_pending_ids: Collection[str] = (),
) -> list[str]:
    """Return accounting errors if any B* or confirmed F* ID was omitted."""
    errors: list[str] = []
    rec = output.reconciliation

    accounted_b = {item.baseline_id for item in rec.in_both} | {
        item.baseline_id for item in rec.baseline_only
    }
    missing_b = [bid for bid in baseline_ids if bid not in accounted_b]
    if missing_b:
        errors.append(f"Baseline ID(s) not addressed in reconciliation: {', '.join(missing_b)}")

    accounted_f = {fid for item in rec.in_both for fid in item.finding_ids} | {
        item.finding_id for item in rec.method_only
    }
    missing_f = [fid for fid in confirmed_ids if fid not in accounted_f]
    if missing_f:
        errors.append(
            f"Confirmed method ID(s) not addressed in reconciliation: {', '.join(missing_f)}"
        )

    kept_f = {fid for item in rec.in_both for fid in item.finding_ids} | {
        item.finding_id for item in rec.method_only if item.kept
    }
    promoted_b = {item.baseline_id for item in rec.baseline_only if item.promoted}
    must_classify = kept_f | promoted_b
    overlapping_b = [item.baseline_id for item in rec.in_both]
    method_only = [item.finding_id for item in rec.method_only]
    overlapping_f = {fid for item in rec.in_both for fid in item.finding_ids}
    repeated = {
        key
        for key, count in Counter(
            [
                *overlapping_b,
                *(item.baseline_id for item in rec.baseline_only),
                *method_only,
            ]
        ).items()
        if count > 1
    } | (overlapping_f & set(method_only))
    if repeated:
        errors.append(
            f"Conflicting or duplicate reconciliation decisions: {', '.join(sorted(repeated))}"
        )
    pending = set(evidence_pending_ids)
    unknown = (accounted_b - set(baseline_ids)) | (accounted_f - set(confirmed_ids) - pending)
    if unknown:
        errors.append(f"Reconciliation contains unknown ID(s): {', '.join(sorted(unknown))}")
    errors.extend(
        _validate_classification_sources(
            output.findings, must_classify | set(overlapping_b) | pending
        )
    )

    classified_sources = {sid for f in output.findings for sid in f.source_ids}
    dropped_ids = {d.id for d in output.dropped}
    duplicates = classified_sources & dropped_ids
    if duplicates:
        errors.append(f"Classified and dropped ID(s): {', '.join(sorted(duplicates))}")
    unclassified = sorted(must_classify - classified_sources - dropped_ids - pending)
    if unclassified:
        errors.append(
            f"Kept/promoted ID(s) missing from findings[*].source_ids and dropped: "
            f"{', '.join(unclassified)}"
        )
    return errors


def _validate_classification_sources(
    findings: Sequence[ClassifiedFinding], eligible: set[str]
) -> list[str]:
    errors = [
        f"Finding {f.id} needs at least one eligible source ID."
        for f in findings
        if not f.source_ids
    ]
    unknown = {sid for f in findings for sid in f.source_ids} - eligible
    if unknown:
        errors.append(
            f"findings reference non-confirmed or ineligible ID(s): {', '.join(sorted(unknown))}"
        )
    return errors


def validate_prior_verdicts(
    verdicts: Sequence[PriorVerdictItem],
    findings: Sequence[ClassifiedFinding],
    earlier: Sequence[Finding],
) -> list[str]:
    earlier_by_id = {f.id.upper(): f for f in earlier}
    current_ids = {f.id.upper() for f in findings}
    seen: set[str] = set()
    linked: set[str] = set()
    errors: list[str] = []
    for verdict in verdicts:
        key = verdict.id.upper()
        old = earlier_by_id.get(key)
        duplicates = {fid.upper() for fid in verdict.same_as_new}
        if old is None or key in seen:
            errors.append(f"Unknown or duplicate earlier finding ID: {verdict.id}.")
        elif duplicates and (
            old.status != "open" or verdict.verdict != "still_open" or not duplicates <= current_ids
        ):
            errors.append(
                f"{verdict.id}: only an open earlier finding can represent current finding IDs."
            )
        elif duplicates & linked:
            errors.append(f"{verdict.id}: a current finding must link to only one earlier finding.")
        seen.add(key)
        linked.update(duplicates)
    return errors
