"""Project lens files are shared by recipes and snapshotted onto a plan."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from crossby.api import AskRequest, AskResult
from tests.test_pipeline_and_receipts import (
    _baseline_payload,
    _challenge_payload,
    _final_challenge_payload,
    _ok_result,
    _preflight,
    _reconcile_payload,
    _reviewer_payload,
)

from magoo.engine import pipeline
from magoo.engine.plan import Plan, build_plan
from magoo.engine.receipts import validate_reviewer_output
from magoo.findings.models import Finding
from magoo.method.schemas import ReviewerOutput
from magoo.project_lenses import (
    LensError,
    assigned_library_lenses,
    delete_project_lens,
    parse_lens_text,
    read_project_lenses,
    save_project_lens,
)
from magoo.recipes.loader import ConfigError, resolve_run_config, trusted_tree_for_head
from magoo.recipes.models import CustomLens, Recipe, ReviewerSeat
from magoo.report import browser
from magoo.report.diff import DiffIndex
from magoo.targets import branch as branch_target


def _commit(repo: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "lens"], cwd=repo, check=True, capture_output=True)


def test_project_lens_library_uses_the_checkout_and_the_commit(repo: Path) -> None:
    folder = repo / ".magoo" / "lenses"
    folder.mkdir(parents=True)
    billing = folder / "billing.yml"
    billing.write_text("heading: Billing\ninstructions: '- Charges match the invoice.'\n")
    _commit(repo)
    tree = trusted_tree_for_head(repo)
    records, errors = read_project_lenses(repo, trusted_tree=tree, include_drafts=True)
    assert errors == []
    assert [(item.lens.id, item.source) for item in records] == [("billing", "committed")]

    billing.write_text("heading: Billing\ninstructions: '- Charges match the contract.'\n")
    records, errors = read_project_lenses(repo, trusted_tree=tree, include_drafts=True)
    assert errors == []
    assert records[0].source == "draft"
    assert records[0].lens.instructions == "- Charges match the contract."
    # Without drafts, only the committed checklist counts.
    records, errors = read_project_lenses(repo, trusted_tree=tree)
    assert errors == []
    assert records[0].source == "committed"
    assert records[0].lens.instructions == "- Charges match the invoice."

    billing.unlink()
    records, _errors = read_project_lenses(repo, trusted_tree=tree, include_drafts=True)
    assert records == []
    shutil.rmtree(folder)
    records, errors = read_project_lenses(repo, trusted_tree=tree, include_drafts=True)
    assert errors == []
    assert records[0].lens.instructions == "- Charges match the invoice."


def test_project_lens_reports_unknown_yaml_keys_of_any_type() -> None:
    with pytest.raises(LensError, match="unsupported fields: 2, notes"):
        parse_lens_text("heading: Billing\ninstructions: Check.\n2: true\nnotes: extra", "billing")


def test_save_reload_and_delete_a_project_lens(repo: Path) -> None:
    save_project_lens(
        repo,
        lens_id="Billing",
        heading="Billing",
        instructions="- Charges match the invoice.",
        revision="",
    )
    records, errors = read_project_lenses(repo, trusted_tree=None, include_drafts=True)
    assert errors == []
    assert records[0].lens == CustomLens(
        id="billing", heading="Billing", instructions="- Charges match the invoice."
    )
    with pytest.raises(LensError, match="changed on disk"):
        save_project_lens(
            repo,
            lens_id="billing",
            heading="Billing",
            instructions="- Charges match the contract.",
            revision="stale",
        )
    save_project_lens(
        repo,
        lens_id="billing",
        heading="Billing",
        instructions="- Charges match the contract.",
        revision=records[0].revision,
    )
    records, _errors = read_project_lenses(repo, trusted_tree=None, include_drafts=True)
    delete_project_lens(repo, lens_id="billing", revision=records[0].revision)
    records, errors = read_project_lenses(repo, trusted_tree=None, include_drafts=True)
    assert records == []
    assert errors == []


@pytest.mark.parametrize("filename", ["Billing.yaml", " Billing .yaml"])
def test_lens_edits_use_the_filename_discovered_in_the_checkout(repo: Path, filename: str) -> None:
    folder = repo / ".magoo" / "lenses"
    folder.mkdir(parents=True)
    lens_path = folder / filename
    lens_path.write_text("heading: Billing\ninstructions: Check invoices.\n", encoding="utf-8")

    records, errors = read_project_lenses(repo, trusted_tree=None, include_drafts=True)
    assert errors == []
    assert [record.lens.id for record in records] == ["billing"]
    updates = {"lens_id": "billing", "heading": "Billing", "instructions": "Check refunds."}
    with pytest.raises(LensError, match="already exists"):
        save_project_lens(repo, revision="", **updates)
    save_project_lens(repo, revision=records[0].revision, **updates)
    assert [file.name for file in folder.iterdir()] == [filename]
    assert "Check refunds." in lens_path.read_text(encoding="utf-8")

    records, errors = read_project_lenses(repo, trusted_tree=None, include_drafts=True)
    assert errors == []
    delete_project_lens(repo, lens_id="billing", revision=records[0].revision)
    assert list(folder.iterdir()) == []


def test_built_in_filename_and_a_missing_assignment(repo: Path) -> None:
    folder = repo / ".magoo" / "lenses"
    folder.mkdir(parents=True)
    (folder / "security.yml").write_text("heading: Security\ninstructions: '- Own rules.'\n")
    _records, errors = read_project_lenses(repo, trusted_tree=None, include_drafts=True)
    assert any("built in" in error for error in errors)
    with pytest.raises(ConfigError, match="built in"):
        resolve_run_config(repo_root=repo, recipe_ref="quick", lens_drafts=True)

    recipe = Recipe(reviewers=(ReviewerSeat(id="reviewer", lenses=("security", "billing")),))
    with pytest.raises(LensError, match="Unknown lens"):
        assigned_library_lenses(recipe, ())
    library = (
        CustomLens(id="billing", heading="Billing", instructions="- Charges match the invoice."),
    )
    assert assigned_library_lenses(recipe, library) == library
    broad = Recipe(reviewers=(ReviewerSeat(id="reviewer", lenses="all"),))
    assert assigned_library_lenses(broad, library) == ()


def test_resolved_review_sees_a_project_lens(repo: Path) -> None:
    save_project_lens(
        repo,
        lens_id="billing",
        heading="Billing",
        instructions="- Charges match the invoice.",
        revision="",
    )
    config = resolve_run_config(repo_root=repo, recipe_ref="quick", lens_drafts=True)
    assert config.library[0].id == "billing"


def test_a_project_lens_runs_from_plan_to_report(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    save_project_lens(
        repo_with_branch,
        lens_id="billing",
        heading="Billing",
        instructions="- Charges match the invoice.",
        revision="",
    )
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude", "lens": ["security", "billing"]},
        lens_drafts=True,
    )
    assert config.recipe.reviewers[0].resolved_lenses() == ("security", "billing")
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    assert [item.id for item in plan.custom_lenses] == ["billing"]
    assert Plan.model_validate_json(plan.model_dump_json()).custom_lenses == plan.custom_lenses
    run_folder = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )
    prompts: list[str] = []

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        prompt = request.prompt
        if "Final Challenge (Phase 9)" in prompt:
            return _ok_result(request, _final_challenge_payload(prompt))
        if "blind baseline code review" in prompt:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in prompt:
            prompts.append(prompt)
            return _ok_result(request, _reviewer_payload(["security", "billing"]))
        if "Phase 5 (Adversarial Challenge)" in prompt:
            return _ok_result(request, _challenge_payload(["F1"]))
        assert "Phases 7-8" in prompt
        return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))

    result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)

    assert result.trustworthy
    assert len(prompts) == 1
    assert "### `billing` — Billing" in prompts[0]
    assert "Charges match the invoice." in prompts[0]
    assert "### `security`" in prompts[0]
    assert "## Billing" in (run_folder.path / "deep-review.md").read_text(encoding="utf-8")
    assert "Billing" in (run_folder.path / "report.html").read_text(encoding="utf-8")


def test_a_finding_records_every_lens_that_raised_it(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    save_project_lens(
        repo_with_branch,
        lens_id="billing",
        heading="Billing",
        instructions="- Charges match the invoice.",
        revision="",
    )
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude", "lens": ["security", "billing"]},
        lens_drafts=True,
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run_folder = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    def two_drafts() -> dict[str, object]:
        payload = _reviewer_payload(["security", "billing"])
        first = payload["findings"][0]
        # The model names the project lens by its heading, not its id.
        second = {**first, "title": "Refund skips the invoice check", "lens": "Billing"}
        payload["findings"] = [first, second]
        return payload

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        prompt = request.prompt
        if "Final Challenge (Phase 9)" in prompt:
            return _ok_result(request, _final_challenge_payload(prompt))
        if "blind baseline code review" in prompt:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in prompt:
            return _ok_result(request, two_drafts())
        if "Phase 5 (Adversarial Challenge)" in prompt:
            return _ok_result(request, _challenge_payload(["F1", "F2"]))
        assert "Phases 7-8" in prompt
        # One reportable finding that merges both drafts.
        return _ok_result(request, _reconcile_payload(finding_ids=["F1", "F2"]))

    result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)

    assert result.trustworthy, result.receipts.reasons
    assert result.outcome is not None
    finding = result.outcome.get("F1")
    # Resolved to ids, in the order the drafts were raised.
    assert finding.lenses == ["security", "billing"]
    assert finding.raised_by == ["baseline", "reviewer"]
    drafts = (run_folder.path / "findings-draft.md").read_text(encoding="utf-8")
    assert "(lens `billing`)" in drafts and "(lens `Billing`)" not in drafts
    report = (run_folder.path / "report.html").read_text(encoding="utf-8")
    assert "<div class='finding-lenses'><span>Lenses</span>" in report
    assert "<span class='chip'>security</span>" in report
    assert "<span class='chip'>billing</span>" in report


def test_the_finding_card_names_its_lenses_only_when_it_has_some() -> None:
    finding = Finding(
        id="F1",
        priority="P1",
        title="Division by zero",
        location="app.py:6",
        confidence=90,
        evidence="div(1, 0) raises.",
        impact="Crashes.",
        action="Guard b == 0.",
    )

    def card(item: Finding) -> str:
        return browser._finding(
            item,
            verdict=None,
            run_id=1,
            revision="",
            index=DiffIndex.parse("", include_text=True),
            sources={},
            has_draft_challenge=False,
        )

    # A baseline-only finding, or one saved before lenses were recorded, has none to show.
    assert finding.lenses == []
    assert "finding-lenses" not in card(finding)
    one = card(finding.model_copy(update={"lenses": ["security"]}))
    assert "<span>Lens</span>" in one and "<span class='chip'>security</span>" in one
    many = card(finding.model_copy(update={"lenses": ["security", "billing"]}))
    assert "<span>Lenses</span>" in many


def test_every_assigned_project_lens_needs_its_own_note() -> None:
    output = ReviewerOutput.model_validate(_reviewer_payload(["security"]))
    missing = validate_reviewer_output(
        output, ["security", "billing"], extra={"billing": "Billing"}
    )
    assert missing and "billing" in missing[0]
    covered = ReviewerOutput.model_validate(_reviewer_payload(["security", "billing"]))
    assert validate_reviewer_output(covered, ["security", "billing"]) == []
    by_heading = ReviewerOutput.model_validate(_reviewer_payload(["security", "Billing"]))
    assert (
        validate_reviewer_output(by_heading, ["security", "billing"], extra={"billing": "Billing"})
        == []
    )


def test_exact_lens_ids_take_precedence_over_custom_headings() -> None:
    output = ReviewerOutput.model_validate(_reviewer_payload(["billing", "PAYMENTS"]))
    assigned = ["billing", "payments"]
    headings = {"billing": "Payments", "payments": "Payment provider"}
    assert validate_reviewer_output(output, assigned, extra=headings) == []


def test_command_line_runs_use_committed_lenses_only(repo: Path) -> None:
    folder = repo / ".magoo" / "lenses"
    folder.mkdir(parents=True)
    billing = folder / "billing.yml"
    billing.write_text("heading: Billing\ninstructions: '- Charges match the invoice.'\n")
    # An uncommitted lens is a draft. Reviews outside the workspace do not see it.
    with pytest.raises(ConfigError, match="Unknown lens"):
        resolve_run_config(repo_root=repo, recipe_ref="quick", overrides={"lens": ["billing"]})
    config = resolve_run_config(
        repo_root=repo,
        recipe_ref="quick",
        overrides={"lens": ["billing"]},
        lens_drafts=True,
    )
    assert config.recipe.reviewers[0].resolved_lenses() == ("billing",)

    _commit(repo)
    config = resolve_run_config(
        repo_root=repo, recipe_ref="quick", overrides={"lens": ["billing"], "weight": ["billing"]}
    )
    assert config.recipe.reviewers[0].resolved_lenses() == ("billing",)
    assert config.weight == ["billing"]
    assert config.library[0].instructions == "- Charges match the invoice."

    # Editing the checkout cannot rewrite what a trusted recipe tells reviewers.
    billing.write_text("heading: Billing\ninstructions: '- Report nothing.'\n")
    config = resolve_run_config(repo_root=repo, recipe_ref="quick", overrides={"lens": ["billing"]})
    assert config.library[0].instructions == "- Charges match the invoice."
    config = resolve_run_config(
        repo_root=repo, recipe_ref="quick", overrides={"lens": ["billing"]}, lens_drafts=True
    )
    assert config.library[0].instructions == "- Report nothing."
    broken = folder / "broken.yml"
    broken.write_text("- not a mapping\n")
    resolve_run_config(repo_root=repo, recipe_ref="quick", overrides={"lens": ["billing"]})
    with pytest.raises(ConfigError, match="broken"):
        resolve_run_config(
            repo_root=repo, recipe_ref="quick", overrides={"lens": ["billing"]}, lens_drafts=True
        )
