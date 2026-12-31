"""Main GitHub review comment summarizing a verified Magoo review."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

from magoo import store
from magoo.engine.plan import Plan
from magoo.engine.receipts import RunReceipts
from magoo.findings.models import RunOutcome
from magoo.method.lenses import lens_label, lens_sort_key, normalize_lens
from magoo.report import walk


@dataclass(frozen=True, slots=True)
class EarlierFindings:
    """How a follow-up run judged the open findings it carried forward."""

    resolved: int
    still_open: int
    dismissed: int

    @property
    def checked(self) -> int:
        return self.resolved + self.still_open


def earlier_findings(outcome: RunOutcome) -> EarlierFindings | None:
    """Count earlier findings resolved or still open in this run; None without a prior run."""
    if outcome.prior is None:
        return None
    earlier = [item for item in outcome.raw_findings if item.first_run < outcome.run]
    return EarlierFindings(
        resolved=sum(
            1
            for item in earlier
            if item.resolved_evidence is not None and item.resolved_evidence.run == outcome.run
        ),
        still_open=sum(1 for item in earlier if item.status == "open"),
        dismissed=sum(1 for item in earlier if item.status == "dismissed"),
    )


def _plural(count: int, noun: str, plural: str = "") -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {plural or noun + 's'}"


def _held_back(outcome: RunOutcome) -> int:
    """Count open findings the reporting policy kept out of the report."""
    return sum(1 for item in outcome.held_back if item.finding.status == "open")


def _bottom_line(outcome: RunOutcome) -> str:
    counts = outcome.counts()
    blocking = counts["P0"] + counts["P1"]
    open_count = sum(counts.values())
    if blocking:
        bottom = f"{_plural(blocking, 'finding')} to fix before merge."
    elif outcome.manual_resolutions:
        bottom = (
            f"{_plural(outcome.manual_resolutions, 'finding')} manually resolved. Fixes unverified."
        )
        if open_count:
            bottom += f" {_plural(open_count, 'non-blocking finding')} still open."
    elif open_count:
        bottom = f"Nothing blocks merge; {_plural(open_count, 'non-blocking finding')}."
    elif _held_back(outcome):
        bottom = "No open findings met the reporting policy."
    else:
        bottom = "Nothing to change to merge."
    shown = ["P0", "P1", "P2", *(["P3"] if counts["P3"] else [])]
    return f"{bottom} " + " · ".join(f"{priority}: {counts[priority]}" for priority in shown)


def _found(outcome: RunOutcome) -> str:
    counts = outcome.counts()
    blocking = counts["P0"] + counts["P1"]
    open_count = sum(counts.values())
    if blocking:
        return f"found {_plural(blocking, 'finding')} to fix before merge"
    if open_count:
        return f"found {_plural(open_count, 'non-blocking finding')}"
    if _held_back(outcome):
        return "found no open findings that met the reporting policy"
    if outcome.manual_resolutions:
        return "has no remaining open findings after manual resolution"
    return "found no open issues"


def _review_steps(plan: Plan, receipts: RunReceipts | None) -> list[str]:
    steps = [f"Recipe `{plan.recipe}`"]
    if receipts is None:
        return steps
    if receipts.baseline.status == "confirmed":
        steps.append("Blind baseline review")
    reviewers = [item for item in receipts.reviewers if item.status == "confirmed"]
    if reviewers:
        lenses: list[str] = []
        for reviewer in reviewers:
            for value in reviewer.lenses_covered or reviewer.lenses_assigned:
                slug = normalize_lens(value) or value.strip()
                if slug and slug not in lenses:
                    lenses.append(slug)
        seats = _plural(len(reviewers), "reviewer")
        if lenses:
            # Some lens headings contain commas, so separate them with middle dots.
            covered = " · ".join(lens_label(slug) for slug in sorted(lenses, key=lens_sort_key))
            seats += f" covering {_plural(len(lenses), 'lens', 'lenses')}: {covered}"
        steps.append(seats)
    if receipts.challenger.status == "confirmed" and receipts.challenger.input_ids:
        drafts = _plural(len(receipts.challenger.input_ids), "draft finding")
        steps.append(f"Adversarial challenge of {drafts}")
    if receipts.reconciler.status == "confirmed":
        steps.append("Reconciliation of the baseline and reviewer results")
    final = receipts.final_challenge
    if final is not None and final.status == "confirmed":
        steps.append("Final challenge against the reviewed code")
    ci = [
        f"{receipts.ci_counts[key]} {key}"
        for key in ("passing", "failing", "stale")
        if receipts.ci_counts.get(key)
    ]
    if ci:
        steps.append("CI at review time: " + " · ".join(ci))
    return steps


def render_review_summary(
    run: store.RunFolder,
    plan: Plan,
    outcome: RunOutcome,
    *,
    event: walk.ReviewEvent,
    reviewed_commit: str,
) -> str:
    """Render the review-skill style verdict, bottom line, and review coverage as Markdown."""
    receipts = None
    with contextlib.suppress(store.StoreError, ValueError):
        receipts = RunReceipts.model_validate(store.read_json(run.receipts))
    files = _plural(plan.target.files_changed, "file")
    commit = f"commit `{reviewed_commit[:10]}`" if reviewed_commit else "this change"
    summary = f"Magoo reviewed {commit} ({files} changed) and {_found(outcome)}."
    if outcome.manual_resolutions:
        summary += (
            f" The author manually resolved {_plural(outcome.manual_resolutions, 'finding')}."
            " Magoo has not verified the changes."
        )
    held_back = _held_back(outcome)
    if held_back:
        summary += f" The reporting policy held back {_plural(held_back, 'finding')}."
    earlier = earlier_findings(outcome)
    if earlier is not None and earlier.checked:
        summary += (
            f" It rechecked {_plural(earlier.checked, 'finding')} from the previous review: "
            f"{earlier.resolved} resolved, {earlier.still_open} still open."
        )
    lines = [
        f"**Verdict:** {walk.review_event_label(event)}",
        f"**Bottom line:** {_bottom_line(outcome)}",
        f"**Summary:** {summary}",
    ]
    sections = ["\n".join(lines)]
    if outcome.release_checks:
        sections.append(
            "**Release checks**\n" + "\n".join(f"- {check}" for check in outcome.release_checks)
        )
    sections.append(
        "**How Magoo reviewed this**\n"
        + "\n".join(f"- {step}" for step in _review_steps(plan, receipts))
    )
    return "\n\n".join(sections)


def with_review_summary(review_body: str, summary: str) -> str:
    """Append the summary after the user's own main review comment."""
    body = review_body.strip()
    return f"{body}\n\n---\n\n{summary}" if body else summary
