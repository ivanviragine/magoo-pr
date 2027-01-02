"""Terminal reporting for Magoo v2 runs, receipts, and findings."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.markup import escape as rich_escape

from magoo.engine import routes
from magoo.engine.plan import Plan
from magoo.engine.receipts import RunReceipts
from magoo.findings.models import Finding, RunOutcome
from magoo.recipes.models import ResolvedRunConfig
from magoo.targets.base import ReviewTarget
from magoo.ui.console import console

if TYPE_CHECKING:
    from magoo.engine.pipeline import SessionResult

_PRIORITY_STYLE = {"P0": "p0", "P1": "p1", "P2": "p2", "P3": "p3"}


def render_run_header(plan: Plan, target: ReviewTarget, config: ResolvedRunConfig) -> None:
    """Display target, resolved recipe seats, routes, and firewall posture before launch."""
    console.rule(f"magoo · {target.label}")
    console.kv("target", f"{target.kind} · base {target.base or '—'}")
    console.kv("files changed", str(len(target.files)))
    for key, value in config.summary_rows():
        if key not in {"baseline", "reviewers", "challenger"}:
            console.kv(key, value)
    for repo in plan.related_repositories:
        console.kv("related (read-only)", f"{repo['name']}@{repo['revision'][:12]}")
    for seat in plan.seats:
        console.kv(seat.id, f"{seat.tool} / {seat.model}")
    console.kv("companies", ", ".join(plan.company_labels))
    if plan.prior is not None:
        console.kv("prior run", f"#{plan.prior}")
    if config.recipe.baseline is None:
        console.warn(
            "Single-witness recipe (blind baseline disabled) — "
            "findings rest on one review pass + challenge."
        )
    console.empty()


def render_result(result: SessionResult) -> None:
    """Print receipt summary, bottom line, findings, disagreements, and artifact paths."""
    console.empty()
    render_receipt_summary(result.receipts)

    if not result.trustworthy:
        console.empty()
        console.error("Review receipts did not pass — result is not trustworthy.")
        for reason in result.receipts.reasons:
            console.detail(reason)
        final = result.receipts.final_challenge
        if final and final.objection:
            console.info("The final challenge rejected Magoo's report, not your code.")
            console.detail("A resume corrects the report and challenges it again.")
        console.empty()
        if checkpoint := result.checkpoint:
            console.warn(f"Incomplete review. Saved through {checkpoint.phase}.")
            for item in checkpoint.unclassified:
                console.untrusted(f"{item.id} (unclassified) {item.title} · {item.location}")
                console.untrusted(item.evidence)
            if checkpoint.outcome:
                render_outcome(
                    checkpoint.outcome,
                    run_id=result.run_id,
                    run_dir=str(result.run_dir),
                    incomplete=True,
                )
        console.kv("run", f"#{result.run_id}")
        console.kv("artifacts", str(result.run_dir))
        console.hint(f"Resume from completed stages: magoo resume {result.run_id}")
        return

    outcome = result.outcome
    assert outcome is not None
    render_outcome(outcome, run_id=result.run_id, run_dir=str(result.run_dir))


def render_receipt_summary(receipts: RunReceipts) -> None:
    """Render concise verifiable receipt status line and any warnings."""
    seats_done = sum(1 for r in receipts.reviewers if r.status == "confirmed")
    total_seats = len(receipts.reviewers)
    status_label = "Receipts verified" if receipts.overall_passed else "Receipts FAILED"
    seal = "intact" if receipts.reconciler.baseline_seal_intact else "broken"
    if receipts.baseline.status != "confirmed":
        seal = "missing"
    badge = (
        f"{status_label} · first-pass seal={seal} · "
        f"reviewers={seats_done}/{total_seats} · challenger={receipts.challenger.status}"
    )
    if receipts.final_challenge is not None:
        badge += f" · final challenge={receipts.final_challenge.status}"
    if receipts.overall_passed:
        console.success(badge)
    else:
        console.error(badge)
    for warn in receipts.warnings:
        console.warn(warn)


def render_outcome(
    outcome: RunOutcome, *, run_id: int, run_dir: str, incomplete: bool = False
) -> None:
    """Render bottom line, findings (split into earlier/new on --prior), and footer."""
    counts = outcome.counts()
    blocking = counts["P0"] + counts["P1"]
    total_open = sum(counts.values())

    console.rule(f"Review · Run #{run_id}")
    if incomplete:
        console.warn("The review is incomplete. No final verdict is available.")
    elif total_open == 0 and outcome.is_clean:
        console.success("Nothing to change to merge.")
    elif total_open == 0:
        console.warn("No open findings met the configured reporting policy.")
    elif blocking:
        noun = "finding" if blocking == 1 else "findings"
        console.warn(f"{blocking} {noun} to fix before merge.")
    else:
        console.warn(f"{total_open} non-blocking finding(s).")

    summary = " · ".join(
        f"[{_PRIORITY_STYLE[p]}]{p}: {counts[p]}[/]" for p in ("P0", "P1", "P2", "P3") if counts[p]
    )
    if summary:
        console.empty()
        console.out.print(f"    {summary}")

    if outcome.prior is not None:
        earlier = [f for f in outcome.findings if not f.new]
        new_items = [f for f in outcome.findings if f.new]
        if earlier:
            console.empty()
            console.rule(f"Earlier findings (from Run #{outcome.prior})")
            for f in earlier:
                _render_finding(f)
        if new_items:
            console.empty()
            console.rule("New findings")
            for f in new_items:
                _render_finding(f)
    else:
        open_items = [f for f in outcome.findings if f.status == "open"]
        if open_items:
            console.empty()
            for f in open_items:
                _render_finding(f)

    for hb in outcome.held_back:
        if hb.finding.open_blocker:
            _render_finding(hb.finding)
            console.untrusted(f"    Held back ({hb.reason}), but P0 and P1 findings still count.")
    quiet = [hb for hb in outcome.held_back if not hb.finding.open_blocker]
    if quiet:
        console.empty()
        console.info(f"{len(quiet)} valid finding(s) held back by reporting policy.")
        for hb in quiet:
            console.untrusted(
                f"  · {hb.finding.id} {hb.finding.priority} — {hb.finding.title}: {hb.reason}"
            )

    if outcome.release_checks:
        console.empty()
        console.rule("Release checks")
        for check in outcome.release_checks:
            console.untrusted(f"  · {check}")

    if outcome.disagreements:
        console.empty()
        console.rule("Open disagreements")
        for item in outcome.disagreements:
            console.untrusted(f"  · {item.topic}")
            for pos in item.positions:
                console.untrusted(f"      {pos.participant}: {pos.position}")

    console.empty()
    console.kv("run", f"#{run_id}")
    console.kv("artifacts", run_dir)
    console.kv("html report", f"{run_dir}/report.html")


def _render_finding(finding: Finding) -> None:
    style = _PRIORITY_STYLE.get(finding.priority, "p3")
    status_tag = "" if finding.status == "open" else f" [{finding.status.upper()}]"
    who = ", ".join(finding.raised_by)
    fams = ", ".join(routes.display(f) for f in finding.families)
    lenses = f"lens {', '.join(finding.lenses)}" if finding.lenses else ""
    prov = " · ".join(p for p in (who, fams, lenses) if p)
    console.out.print(
        f"  [{style}]{finding.priority}[/] {rich_escape(finding.id)}{rich_escape(status_tag)} "
        f"{rich_escape(finding.title)} "
        f"[dim]{rich_escape(finding.location)} ({finding.confidence}) [{rich_escape(prov)}][/]"
    )
    if finding.author_resolution:
        console.untrusted(f"      Resolved by author: {finding.author_resolution.text}")
    elif finding.status == "resolved" and finding.resolved_evidence:
        console.untrusted(
            f"      Resolved ({finding.resolved_evidence.kind}): {finding.resolved_evidence.text} "
            + ", ".join(finding.resolved_evidence.locations)
        )
    elif finding.status == "dismissed" and finding.dismissal:
        console.untrusted(f"      Dismissed: {finding.dismissal.note}")
    else:
        console.untrusted(_indent(finding.body))
    for note in finding.notes:
        console.untrusted(f"      Author note: {note.text}")
    for remark in finding.remarks:
        console.untrusted(f"      Note: {remark}")
    console.empty()


def _indent(text: str, width: int = 6) -> str:
    pad = " " * width
    return "\n".join(f"{pad}{line}" if line.strip() else line for line in text.splitlines())
