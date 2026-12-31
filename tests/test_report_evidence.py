"""The Review evidence section: the gate and checks first, then stages, then artifacts."""

from __future__ import annotations

from pathlib import Path

import pytest

from magoo import store
from magoo.engine.receipts import (
    BaselineReceipt,
    ChallengerReceipt,
    FinalChallengeReceipt,
    ReconcilerReceipt,
    ReviewerReceipt,
    RunReceipts,
)
from magoo.report import browser


@pytest.fixture
def run(repo: Path, magoo_home: Path) -> store.RunFolder:
    folder = store.RunFolder(repo, 1)
    folder.path.mkdir(parents=True)
    return folder


def _stage(**changes: object) -> dict[str, object]:
    return {"status": "confirmed", "tool": "claude", "model": "claude-sonnet-5-5", **changes}


def _receipts(**changes: object) -> RunReceipts:
    base: dict[str, object] = {
        "recipe": "standard",
        "firewall_status": "confirmed",
        "ci_status": "passing",
        "ci_commit_sha": "0123456789abcdef",
        "ci_counts": {"passing": 3, "failing": 0, "stale": 1},
        "baseline": BaselineReceipt.model_validate(_stage(duration_s=1.25, isolated=True)),
        "reviewers": [_reviewer(["correctness", "security"], ["correctness", "security"])],
        "challenger": ChallengerReceipt.model_validate(_stage()),
        "reconciler": ReconcilerReceipt.model_validate(_stage()),
        "final_challenge": FinalChallengeReceipt.model_validate(
            _stage(summary="All verdicts recorded.")
        ),
        "overall_passed": True,
    }
    return RunReceipts.model_validate(base | changes)


def _reviewer(assigned: list[str], covered: list[str]) -> ReviewerReceipt:
    return ReviewerReceipt.model_validate(
        _stage(seat_id="main", lenses_assigned=assigned, lenses_covered=covered)
    )


def test_evidence_opens_with_the_gate_seal_and_ci_rows(run: store.RunFolder) -> None:
    html = browser._review_evidence(run, _receipts(), None, gate="Review gates passed")

    facts = html[html.index("<dl class='facts'>") : html.index("</dl>")]
    assert "<dt>Review gate</dt><dd><span class='chip ok'>Review gates passed</span>" in facts
    assert "<span class='chip ok'>confirmed</span>" in facts
    assert "First-pass answer" in facts and "seal intact" in facts and "isolation" not in facts
    assert "commit 0123456789 · 3 passing · 0 failing · 1 stale" in facts
    # The facts come before the pipeline, so the verdict is the first thing read.
    assert html.index("Review gate") < html.index("Review pipeline")


def test_a_failed_gate_names_its_reasons_and_warns_about_legacy_receipts(
    run: store.RunFolder,
) -> None:
    receipts = _receipts(
        overall_passed=False,
        firewall_status="unverified",
        reasons=["Reviewer `main` missed assigned lenses: billing"],
        warnings=["Baseline read isolation could not be verified."],
    )
    html = browser._review_evidence(run, receipts, None)

    assert "<span class='chip bad'>Review gates not passed</span>" in html
    assert "<section class='callout bad'><h3>Gate reasons</h3>" in html
    assert "<section class='callout warn'><h3>Warnings</h3>" in html
    assert "seal intact" in html
    # Backticked seat names read as code, and nothing else is let through as markup.
    assert "Reviewer <code>main</code> missed assigned lenses: billing" in html
    risky = _receipts(overall_passed=False, reasons=["<img src=x onerror=alert(1)> `<b>`"])
    escaped = browser._review_evidence(run, risky, None)
    assert "<img" not in escaped and "<code>&lt;b&gt;</code>" in escaped


def test_model_usage_is_a_workspace_only_row(run: store.RunFolder) -> None:
    usage = {
        "count": 5,
        "session_seconds": 6,
        "reported_cost_usd": 0.25,
        "tokens_by_tool": {},
    }
    shown = browser._review_evidence(run, _receipts(), None, usage=usage)
    assert "<div class='fact tab-only'><dt>Model usage</dt>" in shown
    assert "5 sessions · 6s model time · $0.25 reported [Provider]" in shown
    # An incomplete run keeps its own summary, which already carries the usage.
    assert "Model usage" not in browser._review_evidence(run, _receipts(), None)


def test_stage_rows_show_status_tool_model_and_time_before_expanding(
    run: store.RunFolder,
) -> None:
    html = browser._review_evidence(run, _receipts(), None)

    baseline = html[html.index("<summary class='row-line'><span class='row-name'>Baseline") :]
    summary = baseline[: baseline.index("</summary>")]
    assert "<span class='chip ok'>confirmed</span>" in summary
    assert "claude / claude-sonnet-5-5" in summary
    assert "<span class='row-time'>1.2s</span>" in summary
    assert "<details class='stage'><summary" in html  # a finished stage starts collapsed


def test_a_stage_that_did_not_finish_opens_with_its_error(run: store.RunFolder) -> None:
    receipts = _receipts(
        challenger=ChallengerReceipt.model_validate(
            _stage(status="failed", error="Tool timed out.")
        )
    )
    html = browser._review_evidence(run, receipts, None)

    opened = html[html.index("<details class='stage' open>") :]
    assert "Draft challenge" in opened[: opened.index("</summary>")]
    assert "<span class='chip bad'>failed</span>" in opened
    assert "<p class='stage-error'>Tool timed out.</p>" in opened


def test_reviewer_lens_coverage_flags_a_missed_lens(run: store.RunFolder) -> None:
    receipts = _receipts(
        reviewers=[_reviewer(["correctness", "security", "billing"], ["correctness", "security"])]
    )
    html = browser._review_evidence(run, receipts, None)

    assert "<h4>2 of 3 assigned lenses covered</h4>" in html
    assert "<span class='chip ok'>correctness</span>" in html
    assert (
        "<span class='chip bad' title='Assigned but not covered'>billing · not covered</span>"
        in html
    )


def test_an_older_run_without_a_final_challenge_keeps_a_row_for_it(run: store.RunFolder) -> None:
    html = browser._review_evidence(run, _receipts(final_challenge=None), None)

    unavailable = html[html.index("<div class='stage unavailable'>") :]
    assert "Final challenge" in unavailable
    assert "No receipt was recorded for this run" in unavailable
    assert (
        "<details class='stage'><summary class='row-line'><span class='row-name'>Final" not in html
    )


def test_phase_artifacts_are_labelled_rows_and_the_group_appears_only_with_artifacts(
    run: store.RunFolder,
) -> None:
    assert not browser._artifacts(run)

    run.baseline_md.write_text("# Baseline\n\nNothing urgent.\n", encoding="utf-8")
    run.challenge_md.write_text("# Challenge\n", encoding="utf-8")
    html = browser._artifacts(run)

    assert "Phase artifacts<span class='count'>2</span>" in html
    assert (
        "<details id='artifact-baseline-review' class='artifact'><summary class='row-line'>"
        "<span class='chip phase analysis'>Phase 0</span>"
        "<span class='row-name'>Blind baseline</span>"
        "<code class='file'>baseline-review.md</code></summary>"
    ) in html
    assert "<span class='row-name'>Draft challenge</span><code class='file'>challenge.md" in html
    # The stage's "View" link still lands on the artifact row.
    assert "href='#artifact-baseline-review'" in browser._review_evidence(run, _receipts(), None)


def test_missing_receipts_say_so_without_the_stage_layout(run: store.RunFolder) -> None:
    html = browser._review_evidence(run, None, None)

    assert "Stage receipts have not been saved (<code>receipts.json</code>)." in html
    assert "Review pipeline" not in html and "class='facts'" not in html


def test_artifact_badges_preserve_source_and_escape_untrusted_fields(run: store.RunFolder) -> None:
    source = (
        "# Decisions\n\nPriority: P1\nEvidence: <script>bad()</script>\n"
        "Action: `Priority: P0`\n\n- F1 — confirmed (P1): unsafe <img src=x>\n"
    )
    run.final_challenge_md.write_text(source)
    html = browser._artifacts(run)
    assert "Phase 9" in html
    assert html.count("class='chip p1'") == 2
    assert "class='chip decision'>confirmed" in html
    assert "<code>Priority: P0</code>" in html
    assert "<script>" not in html and "<img" not in html
    assert "class='chip" not in browser.render_markdown(source)
    assert run.final_challenge_md.read_text() == source


def test_local_editor_links_require_an_existing_reviewed_file(tmp_path: Path) -> None:
    from magoo.findings.models import Finding
    from magoo.report.diff import DiffIndex

    root = tmp_path / "project #1"
    root.mkdir()
    file = root / "example.py"
    file.write_text("new\n")
    finding = Finding(
        id="F1",
        title="Review",
        location="example.py:1",
        priority="P1",
        side="RIGHT",
        evidence="new",
        impact="unexpected",
        action="fix",
        confidence=85,
    )
    diff = DiffIndex.parse(
        "diff --git a/example.py b/example.py\n"
        "--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-old\n+new\n",
        include_text=True,
    )
    links = browser._editor_links(root, finding, diff)
    assert "vscode://file" in links and "cursor://file" in links
    assert "project%20%231/example.py:1" in links
    assert not browser._editor_links(None, finding, diff)
    assert not browser._editor_links(root, finding.model_copy(update={"side": "LEFT"}), diff)
    outside = tmp_path / "other.py"
    file.rename(outside)
    assert not browser._editor_links(root, finding, diff)
    file.symlink_to(outside)
    assert not browser._editor_links(root, finding, diff)


def test_compare_canonical_follow_up_findings(
    run: store.RunFolder, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.findings.models import Finding, HistoryEntry, RunOutcome

    previous = Finding(
        id="F1",
        title="Original",
        location="file:1",
        priority="P2",
        evidence="trigger",
        impact="bad",
        action="fix",
        confidence=90,
    )
    run.plan.touch()
    baseline = RunOutcome(run=1, raw_findings=[previous])
    monkeypatch.setattr(browser, "load_completed_outcome", lambda _: baseline)
    recurring = previous.model_copy(
        update={"history": [HistoryEntry(run=n, status="open") for n in [1, 2, 3]]}
    )
    new = previous.model_copy(update={"id": "F2", "first_run": 3, "title": "<new>"})
    current = RunOutcome(run=3, prior=1, findings=[recurring, new], raw_findings=[recurring, new])
    comparison = browser._comparison(run, current)
    assert "lifecycle tone-blue'>New" in comparison
    assert "lifecycle tone-pink'>Recurring" in comparison and "1 unchanged" in comparison
    assert "1 new" in comparison and "&lt;new&gt;" in comparison
    assert "href='#finding-F2'" in comparison
    recurring.priority = "P1"
    updated = browser._comparison(run, current)
    assert "1 updated" in updated and "Previously P2" in updated
    assert not browser._comparison(run, baseline)


@pytest.mark.parametrize(
    ("score", "label"),
    [(0, "Low"), (69, "Low"), (70, "Medium"), (84, "Medium"), (85, "High"), (100, "High")],
)
def test_confidence_levels_only_for_complete_generated_fields(score: int, label: str) -> None:
    source = f"Confidence: {score}\n**Confidence:** {score}%\n\n`Confidence: {score}`"
    html = browser.render_markdown(source, artifact=True)
    assert html.count(f">{score}% · {label}</span>") == 2
    assert "chip confidence" not in browser.render_markdown(source)
    invalid = "Confidence: 101\nConfidence: 13.5\n**Confidence:** 75 [details](#link)"
    assert "chip confidence" not in browser.render_markdown(invalid, artifact=True)


def test_reviewer_identity_and_evidence_types() -> None:
    from magoo.report.badges import reviewer_badge

    source = (
        "## Seat: `security`\nReviewer: `security` (lens `billing`)\n"
        "Quote: `amount`\nCI evidence: success\nMissing snapshot: none\n"
        "Reviewer: `<img src=x>`\n"
    )
    html = browser.render_markdown(source, artifact=True)
    assert html.count(reviewer_badge("security")) == 2
    assert "<img" not in html and "&lt;img src=x&gt;" in html
    assert "tone-gold'>Quote:" in html and "tone-violet'>CI evidence:" in html
    assert "tone-red'>Missing snapshot:" in html
    deep = browser.render_markdown("# Deep Review\n\n**security:** review", artifact=True)
    assert reviewer_badge("security") in deep
    assert reviewer_badge("security") not in browser.render_markdown("**security:** review")


def test_highlight_preserves_source_and_escapes_code() -> None:
    import re
    from html import unescape

    snippet = 'def compute():\n\treturn "</code><img src=x> &"  # F1\n'
    html = browser.render_markdown(f"```PY more\n{snippet}```\n")
    assert 'data-language="Python"' in html and 'class="syn-keyword"' in html
    assert "<img" not in html and "style=" not in html
    assert unescape(re.sub("<[^>]+>", "", html)).rstrip("\n") == snippet.rstrip("\n")
    for info in ("unknown", "", "suggestion", 'js"onclick=bad'):
        plain = browser.render_markdown(f"```{info}\n{snippet}```")
        assert "syntax" not in plain and "<img" not in plain
    assert "syntax" not in browser.render_markdown("```py\n" + "x" * 1025 + "\n```")
    assert 'class="syn-inserted"' in browser.render_markdown("```diff\n+hello\n-world\n```")


def test_code_evidence_preserves_multiline_refs_and_literal_markup() -> None:
    source = (
        "Evidence: branch skipped\nCode evidence: `lib.py:1-2` (`if safe:\n    return 0`); "
        "`other.xyz:1-1` (`<img src=x>`)\nCI evidence: green\n"
    )
    html = browser.render_markdown(source, artifact=True)
    assert 'data-language="Python"' in html and '\n    <span class="syn-keyword">return' in html
    assert "<pre><code>&lt;img src=x&gt;</code></pre>" in html
    assert "tone-violet'>CI evidence:" in html and "<img" not in html
    assert "syntax" not in browser.render_markdown(source)
    malformed = "Code evidence: `lib.py:1-2` (`abc`); missing"
    assert "missing" in browser.render_markdown(malformed, artifact=True)


def test_draft_anchors_apply_to_one_section_only() -> None:
    fence = "\n\n```suggestion\n    return 0\n```\n"
    html = browser.render_markdown(
        "## F1\n**Anchor:** `src/app.py:10-12`" + fence + "## F2" + fence, artifact=True
    )
    assert html.count('data-language="Suggestion · Python"') == 1
    assert '<pre><code class="language-suggestion">    return 0' in html
