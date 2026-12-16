"""Render structured stage outputs into review-skill v1.15 Markdown artifacts."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING

from magoo.method.lenses import lens_label, resolve_lens
from magoo.method.prompts import ConfirmedDraft, IndexedDraft
from magoo.method.schemas import (
    BaselineOutput,
    ChallengeVerdict,
    ReconciliationSection,
    ReviewerOutput,
)

if TYPE_CHECKING:
    from magoo.findings.models import Finding, RunOutcome
    from magoo.targets.base import ReviewTarget


def render_context_md(
    *,
    target: ReviewTarget,
    worktree_path: str,
    release_context: str | None,
    recipe_name: str,
) -> str:
    """Phase 1 artifact — deterministic context snapshot."""
    tier = release_context or "inferred (not explicitly pinned)"
    omissions = (
        "\n".join(f"- `{item.relative_path}` — {item.reason}" for item in target.omissions)
        if target.omissions
        else "None."
    )
    return f"""\
# Context

## Intent
- **Target:** {target.kind} — {target.label}
- **Base:** `{target.base or "(unspecified)"}`
- **Files changed:** {len(target.files)}
- **Recipe:** `{recipe_name}`

{target.intent.strip() or "_(none stated)_"}

## Source
`{worktree_path}`

## Release tier
{tier}

## Omissions
{omissions}
"""


def render_baseline_md(output: BaselineOutput) -> str:
    """Phase 0 artifact — blind baseline review (sealed with SHA-256 right after writing)."""
    if not output.concerns:
        reason = (output.no_concerns_reason or "No concerns raised.").strip()
        return f"# Baseline Review (Blind)\n\n## No concerns\n{reason}\n"
    lines = ["# Baseline Review (Blind)", ""]
    for item in output.concerns:
        loc = f" (`{item.location}`)" if item.location else ""
        lines.append(f"- **{item.id}**{loc} — {item.summary}: {item.details}")
    return "\n".join(lines) + "\n"


def render_comprehension_md(outputs: dict[str, ReviewerOutput]) -> str:
    """Phase 2 artifact — change purpose, changed files, and control/data flow."""
    parts = ["# Comprehension Pass", ""]
    for seat_id, out in outputs.items():
        comp = out.comprehension
        if len(outputs) > 1:
            parts.append(f"## Seat: `{seat_id}`\n")
        parts.append(f"## Purpose\n{comp.purpose}\n")
        file_lines = "\n".join(f"- `{f.path}` — {f.role}" for f in comp.files) or "- (none listed)"
        parts.append(f"## Files\n{file_lines}\n")
        parts.append(f"## Flow\n{comp.flow}\n")
    return "\n".join(parts).rstrip() + "\n"


def render_deep_review_md(
    outputs: dict[str, ReviewerOutput],
    *,
    headings: Mapping[str, str] | None = None,
) -> str:
    """Phase 3 artifact — lens-by-lens deep review notes."""
    titles = headings or {}
    by_lens: dict[str, list[tuple[str, str]]] = {}
    for seat_id, out in outputs.items():
        for note in out.lens_notes:
            slug = resolve_lens(note.lens, extra=titles) or note.lens
            by_lens.setdefault(slug, []).append((seat_id, note.notes))
    parts = ["# Deep Review", ""]
    for slug, entries in by_lens.items():
        heading = titles.get(slug) or lens_label(slug)
        parts.append(f"## {heading}")
        for seat_id, text in entries:
            prefix = f"**{seat_id}:** " if len(outputs) > 1 else ""
            parts.append(f"{prefix}{text}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def render_findings_draft_md(drafts: Sequence[IndexedDraft]) -> str:
    """Phase 4 artifact — all drafted candidate findings with canonical IDs."""
    if not drafts:
        return "# Draft Findings\n\n## No candidates\nDeep review produced no candidate findings.\n"
    parts = ["# Draft Findings", ""]
    for item in drafts:
        parts.append(f"### {item.id} — {item.title}")
        parts.append(f"File: `{item.location}`")
        parts.append(f"Reviewer: `{item.seat_id}` (lens `{item.lens}`)")
        parts.append(f"Evidence: {item.evidence}")
        if item.quote:
            parts.append(f"Quote: `{item.quote}`")
        parts.append(f"Why: {item.why}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def render_challenge_md(verdicts: Sequence[ChallengeVerdict]) -> str:
    """Phase 5 artifact — recorded adversarial challenge per drafted ID."""
    if not verdicts:
        return "# Adversarial Challenge\n\n## No candidates\nNo candidates to challenge.\n"
    parts = ["# Adversarial Challenge", ""]
    for v in verdicts:
        parts.append(f"### {v.id}")
        parts.append(f"Verdict: {v.verdict}")
        parts.append(f"Challenge: {v.challenge}")
        parts.append(f"Plausibility: {v.plausibility}")
        parts.append(f"Dominance: {v.dominance}")
        parts.append(f"Specificity: {v.specificity}")
        parts.append(f"Evidence: {v.evidence}")
        if v.missing_snapshot:
            parts.append(f"Missing snapshot: {v.missing_snapshot}")
        if v.code_evidence:
            refs = "; ".join(
                f"`{ref.path}:{ref.start_line}-{ref.end_line}` (`{ref.excerpt}`)"
                for ref in v.code_evidence
            )
            parts.append(f"Code evidence: {refs}")
        if v.ci_evidence:
            ci_refs = "; ".join(
                f"`{ref.check_name}` [{ref.status} @ `{ref.commit_sha[:10]}`, "
                f"trigger_path={'yes' if ref.addresses_trigger_path else 'no'}]: {ref.relevance}"
                for ref in v.ci_evidence
            )
            parts.append(f"CI evidence: {ci_refs}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def render_findings_final_md(confirmed: Sequence[ConfirmedDraft]) -> str:
    """Phase 6 artifact — confirmed survivors of adversarial challenge."""
    if not confirmed:
        return (
            "# Confirmed Findings\n\n## No confirmed findings\n"
            "No candidate findings survived Phase 5 challenge.\n"
        )
    parts = ["# Confirmed Findings", ""]
    for item in confirmed:
        parts.append(f"### {item.draft.id} — {item.draft.title}")
        parts.append(f"File: `{item.draft.location}`")
        parts.append(f"Evidence: {item.verdict.evidence}")
        parts.append(f"Challenge: {item.verdict.challenge}")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def render_reconciliation_md(reconciliation: ReconciliationSection) -> str:
    """Phase 7 artifact — baseline vs method witness comparison."""
    parts = ["# Reconciliation", ""]
    parts.append("## In both")
    if reconciliation.in_both:
        for overlap in reconciliation.in_both:
            joined = ", ".join(overlap.finding_ids)
            parts.append(f"- {overlap.baseline_id} ↔ {joined}: {overlap.note}")
    else:
        parts.append("None.")
    parts.append("")

    parts.append("## Baseline only")
    if reconciliation.baseline_only:
        for b_only in reconciliation.baseline_only:
            parts.append(f"- **{b_only.baseline_id}**: {b_only.investigation} ({b_only.reason})")
            if b_only.promoted:
                parts.append(f"PROMOTED: {b_only.baseline_id}")
    else:
        parts.append("None.")
    parts.append("")

    parts.append("## Method only")
    if reconciliation.method_only:
        for m_only in reconciliation.method_only:
            action = "keep" if m_only.kept else "drop"
            parts.append(f"- **{m_only.finding_id}** ({action}): {m_only.reason}")
    else:
        parts.append("None.")
    parts.append("")

    parts.append("## Verdicts")
    verdict_lines: list[str] = []
    for overlap in reconciliation.in_both:
        joined_ids = ", ".join(overlap.finding_ids)
        verdict_lines.append(f"- {overlap.baseline_id} / {joined_ids}: keep — {overlap.note}")
    for b_only in reconciliation.baseline_only:
        action = "promote" if b_only.promoted else "drop"
        verdict_lines.append(f"- {b_only.baseline_id}: {action} — {b_only.reason}")
    for m_only in reconciliation.method_only:
        action = "keep" if m_only.kept else "drop"
        verdict_lines.append(f"- {m_only.finding_id}: {action} — {m_only.reason}")
    parts.extend(verdict_lines or ["None."])
    return "\n".join(parts).rstrip() + "\n"


def render_classification_md(outcome: RunOutcome) -> str:
    """Phase 8 artifact — reported defects, release checks, and dropped candidates."""
    parts = ["# Classification", "", "## Reported defects"]
    open_findings = [f for f in outcome.findings if f.status == "open"]
    if open_findings:
        for f in open_findings:
            parts.append(f"### {f.id} — {f.title}")
            parts.append(f"Priority: {f.priority}")
            if f.severity:
                parts.append(f"Severity: {f.severity}")
            parts.append(f"Introduced: {f.introduced}")
            parts.append(f"Confidence: {f.confidence}")
            parts.append(f"Evidence: `{f.location}` — {f.evidence}")
            parts.append(f"Impact: {f.impact}")
            parts.append(f"Action: {f.action}")
            parts.append("")
    else:
        parts.append("None.")
        parts.append("")

    parts.append("## Release checks")
    if outcome.release_checks:
        parts.extend(f"- {check}" for check in outcome.release_checks)
    else:
        parts.append("None.")
    parts.append("")

    parts.append("## Dropped")
    if outcome.dropped:
        parts.extend(f"- {item}" for item in outcome.dropped)
    else:
        parts.append("None.")
    return "\n".join(parts).rstrip() + "\n"


DEFAULT_DRAFT_PRIORITIES: tuple[str, ...] = ("P0", "P1")


def render_comments_draft_md(
    findings: Sequence[Finding],
    *,
    max_comments: int = 10,
    priorities: Collection[str] = DEFAULT_DRAFT_PRIORITIES,
) -> str:
    """Phase 10 artifact — draft inline comments consumable by ``report/walk.py``."""
    allowed = set(priorities)
    qualifying = [f for f in findings if f.status == "open" and f.priority in allowed][
        :max_comments
    ]
    if not qualifying:
        return ""
    parts = ["# Drafted comments", ""]
    for f in qualifying:
        parts.append(f"## {f.id} — {f.title} ({f.priority})")
        parts.append("")
        parts.append(f"**Finding ID:** {f.id}")
        parts.append(f"**Anchor:** `{f.location}`")
        if f.side:
            parts.append(f"**Side:** {f.side}")
        parts.append(f"**Confidence:** {f.confidence}")
        parts.append("")
        parts.append(f"**{f.priority}:** {f.title}.")
        parts.append("")
        parts.append(f"{f.evidence} {f.impact}")
        parts.append("")
        parts.append(f"**Action:** {f.action}")
        if f.suggestion and f.suggestion.strip():
            parts.append("")
            parts.append("```suggestion")
            parts.append(f.suggestion.rstrip("\n"))
            parts.append("```")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"
