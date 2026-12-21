"""The Review evidence section: the gate and checks first, then stages, then artifacts."""

from __future__ import annotations

from pathlib import Path

import pytest

from magoo import store
from magoo.engine.receipts import (
    BaselineReceipt,
    ClaimChallengerReceipt,
    FinalChallengeReceipt,
    ReconcilerReceipt,
    ReviewerReceipt,
    RunReceipts,
)
from magoo.findings.models import TurnRef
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
        "challenger": ClaimChallengerReceipt.model_validate(_stage()),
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


def test_evidence_opens_with_the_gate_isolation_and_ci_rows(run: store.RunFolder) -> None:
    html = browser._review_evidence(run, _receipts(), None, gate="Review gates passed")

    facts = html[html.index("<dl class='facts'>") : html.index("</dl>")]
    assert "<dt>Review gate</dt><dd><span class='chip ok'>Review gates passed</span>" in facts
    assert "<span class='chip ok'>confirmed</span>" in facts
    assert "seal intact · read isolation verified" in facts
    assert "commit 0123456789 · 3 passing · 0 failing · 1 stale" in facts
    # The facts come before the pipeline, so the verdict is the first thing read.
    assert html.index("Review gate") < html.index("Review pipeline")


def test_a_failed_gate_names_its_reasons_and_isolation_warning_stands_alone(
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
    assert "<span class='chip warn'>unverified</span>" in html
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
    assert "5 sessions · 6s model time · $0.25 reported" in shown
    # An incomplete run keeps its own summary, which already carries the usage.
    assert "Model usage" not in browser._review_evidence(run, _receipts(), None)


def test_stage_rows_show_status_tool_model_and_time_before_expanding(
    run: store.RunFolder,
) -> None:
    html = browser._review_evidence(run, _receipts(), None)

    baseline = html[html.index("<summary class='row-line'><span class='row-name'>Blind baseline") :]
    summary = baseline[: baseline.index("</summary>")]
    assert "<span class='chip ok'>confirmed</span>" in summary
    assert "claude / claude-sonnet-5-5" in summary
    assert "<span class='row-time'>1.2s</span>" in summary
    assert "<details class='stage'><summary" in html  # a finished stage starts collapsed


def test_a_stage_that_did_not_finish_opens_with_its_error(run: store.RunFolder) -> None:
    receipts = _receipts(
        challenger=ClaimChallengerReceipt.model_validate(
            _stage(status="failed", error="Tool timed out.")
        )
    )
    html = browser._review_evidence(run, receipts, None)

    opened = html[html.index("<details class='stage' open>") :]
    assert "Claim challenge" in opened[: opened.index("</summary>")]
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
    assert "Phase artifacts" not in browser._review_evidence(run, _receipts(), None)

    run.baseline_md.write_text("# Baseline\n\nNothing urgent.\n", encoding="utf-8")
    run.challenge_md.write_text("# Challenge\n", encoding="utf-8")
    html = browser._review_evidence(run, _receipts(), None)

    assert "Phase artifacts<span class='count'>2</span>" in html
    assert (
        "<details id='artifact-baseline-review' class='artifact'><summary class='row-line'>"
        "<span class='row-name'>Blind baseline</span>"
        "<code class='file'>baseline-review.md</code></summary>"
    ) in html
    assert "<span class='row-name'>Claim challenge</span><code class='file'>challenge.md" in html
    # The stage's "View" link still lands on the artifact row.
    assert "href='#artifact-baseline-review'" in html


def test_missing_receipts_say_so_without_the_stage_layout(run: store.RunFolder) -> None:
    html = browser._review_evidence(run, None, None)

    assert "Stage receipts have not been saved (<code>receipts.json</code>)." in html
    assert "Review pipeline" not in html and "class='facts'" not in html


@pytest.mark.parametrize(
    ("seat_id", "label"),
    [
        ("baseline", "Blind baseline"),
        ("challenger", "Claim challenger"),
        ("synthesizer", "Reconciler"),
        ("final-challenge", "Final challenger"),
        ("contracts-and-ops", "contracts-and-ops"),
        ("<custom>", "&lt;custom&gt;"),
    ],
)
def test_evidence_displays_role_names_without_changing_saved_turns(
    seat_id: str, label: str
) -> None:
    current = TurnRef(run=2, turn="t4", participant=seat_id)
    prior = TurnRef(run=1, turn="t4", participant=seat_id)
    links = browser._turn_links([current, prior], 2, {"t4": ("turn-3", "answer")})
    assert f"<summary>{label} · turn t4 · run 2</summary>" in links
    assert f"{label} · turn t4 · run 1 · turn unavailable" in links
    assert links.count("data-turn='turn-3'") == 1
    assert current.participant == prior.participant == seat_id
