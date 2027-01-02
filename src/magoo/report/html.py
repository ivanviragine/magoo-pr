"""Self-contained report.html, report.md, and report.json generation."""

from __future__ import annotations

from typing import Any

from magoo import store
from magoo.engine.plan import Plan
from magoo.engine.receipts import RunReceipts
from magoo.findings.models import RunOutcome
from magoo.report.browser import render_html, token_usage_lines


def build_report_data(
    run: store.RunFolder,
    plan: Plan,
    receipts: RunReceipts,
    outcome: RunOutcome,
) -> dict[str, Any]:
    """Build canonical report dictionary saved to ``report.json``."""
    from magoo.engine.pipeline import session_usage_summary

    usage = session_usage_summary(run)
    return {
        "run": run.id,
        "recipe": plan.recipe,
        "recipe_source": plan.recipe_source,
        "prior": plan.prior,
        "target": plan.target.model_dump(mode="json"),
        "companies": plan.company_labels,
        "usage": usage,
        "receipts": receipts.model_dump(mode="json"),
        "counts": outcome.counts(),
        "held_count": len(outcome.held_back),
        "held_blockers": outcome.held_blockers,
        "status": outcome.status,
        "findings": [f.model_dump(mode="json") for f in outcome.findings],
        "held_back": [h.model_dump(mode="json") for h in outcome.held_back],
        "release_checks": outcome.release_checks,
        "dropped": outcome.dropped,
        "disagreements": [d.model_dump(mode="json") for d in outcome.disagreements],
        "html": str(run.report_html),
        "run_dir": str(run.path),
    }


def render_markdown(data: dict[str, Any]) -> str:
    """Render concise Markdown report saved to ``report.md``."""
    target = data["target"]
    counts = data["counts"]
    blocking = counts.get("P0", 0) + counts.get("P1", 0)
    open_count = sum(counts.values())
    held_back = data.get("held_back", [])
    if blocking:
        bottom = f"{blocking} finding{'' if blocking == 1 else 's'} to fix before merge."
    elif open_count:
        bottom = f"{open_count} non-blocking finding(s)."
    elif held_back:
        bottom = "No open findings met the reporting policy."
    else:
        bottom = "Nothing to change to merge."
    count_str = " · ".join(f"{p}: {counts.get(p, 0)}" for p in ("P0", "P1", "P2", "P3"))
    lines = [
        f"# Magoo Run #{data['run']} — {target['kind']}: {target['label']}",
        "",
        f"- **Recipe:** `{data['recipe']}` ({data['recipe_source']})",
        f"- **Bottom line:** {bottom} ({count_str})",
    ]
    if held_back:
        lines.append(f"- **Held back by reporting policy:** {len(held_back)}")
        if data.get("held_blockers"):
            lines.append(f"- **Held blockers included in the verdict:** {data['held_blockers']}")
    seal = "intact" if data["receipts"]["reconciler"]["baseline_seal_intact"] else "broken"
    if data["receipts"]["baseline"]["status"] != "confirmed":
        seal = "missing"
    lines.extend(
        [
            f"- **Receipts:** {'PASSED' if data['receipts']['overall_passed'] else 'FAILED'} "
            f"(first-pass seal: {seal})",
            f"- **HTML report:** `{data['html']}`",
            "",
        ]
    )
    lines.extend(token_usage_lines(data.get("usage") or {}))
    lines.append("")
    # A held P0 or P1 still decides the result, so it gets the same detail.
    blockers = [
        item
        for item in held_back
        if item["finding"]["status"] == "open" and item["finding"]["priority"] in {"P0", "P1"}
    ]
    held_back = [item for item in held_back if item not in blockers]
    reasons = {item["finding"]["id"]: item["reason"] for item in blockers}
    for finding in [*data["findings"], *(item["finding"] for item in blockers)]:
        lines.append(
            f"## {finding['id']} [{finding['priority']}] ({finding['status']}) — {finding['title']}"
        )
        if reason := reasons.get(finding["id"]):
            lines.append(f"- Held back by reporting policy, still counted: {reason}")
        lens_text = f" · Lenses: {', '.join(finding['lenses'])}" if finding.get("lenses") else ""
        lines.append(
            f"- Location: `{finding['location']}` · Confidence: {finding['confidence']} "
            f"· Raised by: {', '.join(finding['raised_by'])}{lens_text}"
        )
        lines.append(f"- Evidence: {finding['evidence']}")
        lines.append(f"- Impact: {finding['impact']}")
        lines.append(f"- Action: {finding['action']}")
        lines.append("")
    if held_back:
        lines.append("## Held back by reporting policy")
        for item in held_back:
            finding = item["finding"]
            lines.append(
                f"- {finding['id']} [{finding['priority']}] {finding['title']} — {item['reason']}"
            )
        lines.append("")
    if data["release_checks"]:
        lines.append("## Release checks")
        lines.extend(f"- {c}" for c in data["release_checks"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_reports(
    run: store.RunFolder,
    plan: Plan,
    receipts: RunReceipts,
    outcome: RunOutcome,
) -> dict[str, Any]:
    """Write ``report.json``, ``report.md``, and ``report.html`` into ``run``."""
    data = build_report_data(run, plan, receipts, outcome)
    store.write_json(run.report_json, data)
    run.report_md.write_text(render_markdown(data), encoding="utf-8")
    run.report_html.write_text(
        render_html(run, plan, receipts, outcome, usage=data["usage"]), encoding="utf-8"
    )
    return data
