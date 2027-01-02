"""Optional Chromium journeys for the recipe editor using simulated PRs and tools."""

import re
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from crossby.api import AskRequest, AskResult
from playwright.sync_api import Page, Route, expect, sync_playwright
from tests import test_browser_workspace
from tests.test_pipeline_and_receipts import _ok_result, _reviewer_payload

from magoo.engine import pipeline
from magoo.method.lenses import LENSES
from magoo.recipes.loader import parse_recipe
from magoo.ui import review_requests, workspace
from magoo.ui.server import ReviewServer

services = test_browser_workspace.services
server = test_browser_workspace.server


@pytest.fixture
def page(server: ReviewServer) -> Iterator[Page]:
    errors = []
    with sync_playwright() as driver, driver.chromium.launch() as browser:
        web = browser.new_page(viewport={"width": 1440, "height": 960})
        web.set_default_timeout(5000)
        web.on("pageerror", lambda error: errors.append(str(error)))
        web.route(
            "**/api/review-requests",
            lambda route: route.fulfill(json={"login": "reviewer", "requests": [], "warnings": []}),
        )
        web.route(
            "**/api/run-pull-requests*", lambda route: route.fulfill(json={"pull_requests": {}})
        )
        web.goto(server.url)
        web.get_by_role("button", name="Recipes", exact=True).click()
        expect(web.locator(".recipe-row")).to_have_count(5)
        yield web
        assert not errors


def test_build_review_and_check_draft(page: Page, repo_with_branch: Path) -> None:
    deep = page.locator(".recipe-row").filter(has=page.get_by_role("heading", name="deep"))
    deep.get_by_text("Open", exact=True).click()
    seat = page.locator(".seat-card:visible")
    expect(seat.get_by_label("Seat name")).to_be_disabled()
    page.locator("#copy-recipe").click()
    page.locator("#recipe-name").fill("team-deep")
    page.locator(".stage-button").filter(has_text="Operations").click()
    seat.get_by_role("checkbox", name="Tests", exact=True).uncheck()
    expect(page.locator("#lens-coverage")).to_contain_text("Unassigned · Tests")
    page.locator("#add-reviewer").click()
    expect(seat.get_by_role("checkbox", name="Tests", exact=True)).to_be_checked()
    seat.get_by_label("Seat name").fill("qa")
    expect(page.locator("#lens-coverage")).to_contain_text("9 of 9")
    page.get_by_text("Coverage", exact=True).click()
    shared = page.get_by_label("Security · Tests", exact=True)
    shared.check()
    expect(page.locator("#coverage-status")).to_contain_text("Multiple reviewers · Tests")
    shared.uncheck()
    page.get_by_text("YAML", exact=True).click()
    yaml = page.locator("#recipe-yaml")
    expect(yaml).to_be_visible()
    text = yaml.input_value()
    assert "id: qa" in text
    yaml.fill("broken: [")
    page.get_by_text("Flow", exact=True).click()
    expect(page.locator("#recipe-form-error")).to_be_visible()
    expect(yaml).to_have_value("broken: [")
    yaml.fill("# Keep this comment\n" + text)
    page.get_by_text("Flow", exact=True).click()
    page.locator("#review-changes").click()
    expect(page.locator("#recipe-diff")).to_contain_text("+# Keep this comment")
    draft = repo_with_branch / ".magoo/recipes/team-deep.yml"
    page.locator("#cancel-recipe").click()
    assert not draft.exists()
    page.locator("#check-recipe").click()
    expect(page.locator("#recipe-check-outcome")).to_contain_text("Recipe valid")
    expect(page.locator("#recipe-state")).to_have_text("Unsaved changes")
    expect(page.locator("#check-target")).to_be_hidden()
    page.locator("#toggle-recipe-pr").click()
    page.locator("#check-target").fill("123")
    page.locator("#check-pr").click()
    expect(page.locator("#recipe-check-outcome")).to_contain_text("Plan ready", timeout=12000)
    page.locator("#recipe-check-plan summary").click()
    expect(page.locator("#recipe-check-text")).to_contain_text("qa [reviewer]")
    expect(page.locator("#recipe-editor")).to_be_visible()
    expect(page.locator("#review-workspace")).to_be_hidden()
    expect(page.locator(".review-tab")).to_have_count(0)
    assert not draft.exists()
    page.locator("#review-changes").click()
    page.locator("#save-recipe").click()
    expect(page.locator("#recipe-state")).to_have_text("Saved draft")
    page.locator("#use-recipe").click()
    page.locator("#launch [name=target]").fill("123")
    page.locator("#preview").click()
    expect(page.locator("#plan-outcome")).to_contain_text("Ready to start", timeout=12000)
    expect(page.locator("#start")).to_be_enabled()
    expect(page.locator("#review-recipe")).to_have_value(".magoo/recipes/team-deep.yml")
    assert draft.read_text() == "# Keep this comment\n" + text
    saved = parse_recipe(draft.read_text(), name=draft.stem)
    assert saved.reviewers[-1].lenses == ("tests",)
    page.get_by_role("button", name="Recipes", exact=True).click()
    page.locator("#recipe-description").fill("Changed after preview")
    page.locator("#review-changes").click()
    page.locator("#save-recipe").click()
    expect(page.locator("#recipe-state")).to_have_text("Saved draft")
    page.locator(".review-tab").last.locator(".review-select").click()
    expect(page.locator("#plan-outcome")).to_contain_text("Settings changed")
    expect(page.locator("#start")).to_be_disabled()
    expect(page.locator("#brief")).to_be_hidden()
    expect(page.locator("#execution")).to_be_hidden()


def test_plan_outcome_keeps_refusals_and_errors_next_to_start(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    page.locator("#new-tab").click()
    outcome = page.locator("#plan-outcome")
    target = page.locator("#launch [name=target]")
    preview = page.locator("#preview")
    target.fill("invalid")
    preview.click()
    expect(outcome).to_contain_text("Check failed")
    expect(outcome).to_contain_text("HTTPS GitHub PR link")
    expect(page.locator("#start")).to_be_hidden()

    resolve = workspace.pr.resolve

    def unavailable(root: Path, ref: str) -> Any:
        raise workspace.pr.GhError(f"Could not read PR #{ref}. Check GitHub access.")

    monkeypatch.setattr(workspace.pr, "resolve", unavailable)
    target.fill("123")
    preview.click()
    expect(outcome).to_contain_text("Check failed")
    expect(outcome).to_contain_text("Could not read PR #123. Check GitHub access.")
    expect(page.locator("#start")).to_be_hidden()
    monkeypatch.setattr(workspace.pr, "resolve", resolve)

    build = workspace.build_plan
    checking = Event()
    release = Event()

    def refuse(**kwargs: Any) -> tuple[Any, Any]:
        checking.set()
        assert release.wait(20)
        plan, inputs = build(**kwargs)
        return plan.model_copy(update={"refusals": ["Reviewer is unavailable."]}), inputs

    monkeypatch.setattr(workspace, "build_plan", refuse)
    preview.click()
    try:
        assert checking.wait(10)
        expect(outcome).to_contain_text("Checking")
    finally:
        release.set()
    expect(outcome).to_contain_text("Plan refused")
    expect(outcome).to_contain_text("Reviewer is unavailable.")
    expect(page.locator("#start")).to_be_hidden()
    monkeypatch.setattr(workspace, "build_plan", build)
    preview.click()
    expect(outcome).to_contain_text("Ready to start")
    expect(page.locator("#start")).to_be_enabled()


def test_project_lens_updates_open_matrix_and_stale_save_keeps_edits(
    page: Page, repo_with_branch: Path
) -> None:
    page.locator("#new-recipe").click()
    page.get_by_text("Coverage", exact=True).click()
    page.get_by_role("button", name="Lenses", exact=True).click()
    page.locator("#new-lens").click()
    page.locator("#lens-id").fill("billing")
    page.locator("#lens-title").fill("Billing")
    page.locator("#lens-checklist").fill("Verify rounding.")
    page.locator("#save-lens").click()
    expect(page.locator("#notice-text")).to_contain_text("Lens saved")
    page.get_by_role("button", name="Recipes", exact=True).click()
    lens = page.get_by_label("Reviewer · Billing · Project", exact=True)
    expect(lens).not_to_be_checked()
    lens.check()
    # Only the built-in lenses have an icon, here and among the seat's choices.
    expect(page.locator("#coverage-grid tr .participant-icon")).to_have_count(len(LENSES))
    page.get_by_text("Flow", exact=True).click()
    expect(page.locator(".lens-grid").first.locator(".participant-icon")).to_have_count(len(LENSES))
    page.get_by_role("checkbox", name="Billing").uncheck()
    page.get_by_role("checkbox", name="Billing").check()
    page.get_by_text("Lens checklists", exact=True).click()
    page.get_by_role("textbox", name="Billing", exact=True).fill("Check the receipt.")
    page.locator("#review-changes").click()
    page.locator("#save-recipe").click()
    expect(page.locator("#recipe-state")).to_have_text("Saved draft")
    draft = repo_with_branch / ".magoo/recipes/team-standard.yml"
    saved = parse_recipe(draft.read_text(), name=draft.stem)
    assert saved.reviewers[0].lens_instructions == {"billing": "Check the receipt."}
    page.locator("#recipe-description").fill("Keep my pending edits")
    page.locator("#review-changes").click()
    draft.write_text("# edited elsewhere\nname: team-standard\n")
    page.locator("#save-recipe").click()
    expect(page.locator("#recipe-save-error")).to_contain_text("changed on disk")
    page.locator("#cancel-recipe").click()
    expect(page.locator("#recipe-description")).to_have_value("Keep my pending edits")
    assert draft.read_text().startswith("# edited elsewhere")


def test_start_review_directly(page: Page, server: ReviewServer) -> None:
    page.locator("#new-tab").click()
    page.locator("#target-kind").select_option("branch")
    page.locator("#launch [name=target]").fill("feature")
    page.locator("#launch [name=base]").fill("main")
    page.locator("#review-recipe").select_option("quick")
    page.locator("#start-direct").click()
    expect(page.locator("#report")).to_be_visible(timeout=15000)
    assert server.workspace.tabs[1].snapshot()["run"] == 1


def test_branch_review_and_missing_run_link(page: Page, server: ReviewServer) -> None:
    page.locator("#new-tab").click()
    page.locator("#target-kind").select_option("branch")
    page.locator("#launch [name=target]").fill("feature")
    page.locator("#launch [name=base]").fill("main")
    page.locator("#review-recipe").select_option("quick")
    page.locator("#preview").click()
    expect(page.locator("#start")).to_be_enabled(timeout=15000)
    expect(page.locator(".review-tab")).to_contain_text("Branch feature")
    page.goto(server.url + "&run=9999")
    page.reload()
    expect(page.locator("#startup")).to_be_hidden()
    expect(page.locator("#refresh-review-requests")).to_be_enabled()
    page.locator(".review-tab").locator(".review-select").click()
    expect(page.locator("#target-kind")).to_have_value("branch")


def test_new_review_reuses_the_one_that_is_still_empty(page: Page, server: ReviewServer) -> None:
    new = page.get_by_role("button", name="New review", exact=True)
    reviews = page.get_by_role("group", name="Reviews", exact=True)
    target = page.locator("#launch [name=target]")
    for _ in range(2):
        new.click()
        expect(target).to_be_focused()
        expect(new).to_have_attribute("aria-current", "page")
    assert len(server.workspace.tabs) == 1
    expect(reviews).to_be_hidden()
    target.fill("123")
    expect(page.locator("#review-tab-1")).to_have_attribute("aria-pressed", "true")
    expect(new).not_to_have_attribute("aria-current", "page")
    new.click()
    expect(target).to_have_value("")
    expect(reviews.locator(".review-tab")).to_have_count(1)
    page.locator("#review-tab-1").click()
    expect(target).to_have_value("123")
    page.get_by_role("button", name="Close PR #123, tab 1", exact=True).click()
    expect(reviews).to_be_hidden()
    expect(new).to_be_focused()


def test_use_recipe_keeps_the_pr_in_an_idle_review(page: Page) -> None:
    page.locator("#new-tab").click()
    target = page.locator("#launch [name=target]")
    target.fill("123")
    page.get_by_role("button", name="Recipes", exact=True).click()
    row = page.locator(".recipe-row").filter(has=page.get_by_role("heading", name="ci", exact=True))
    row.get_by_text("Open", exact=True).click()
    page.locator("#use-recipe").click()
    expect(page.locator(".review-tab")).to_have_count(1)
    expect(target).to_have_value("123")
    expect(page.locator("#review-recipe")).to_have_value("ci")


def test_reset_final_effort_preserves_explicit_empty_overrides(page: Page) -> None:
    page.locator("#new-recipe").click()
    page.locator("[data-mode=yaml]").click()
    yaml = page.locator("#recipe-yaml")
    yaml.fill(
        "name: team-standard\nchallenger: {effort: high}\n"
        "final_challenge: {effort: low, model: null, skills: [], search_commands: false}\n"
    )
    page.locator("[data-mode=flow]").click()
    page.locator("[data-stage=final]").click()
    page.locator("#final-seat select[data-seat=effort]").select_option(label="Inherit")
    page.locator("[data-mode=yaml]").click()
    expect(yaml).to_be_visible()
    recipe = parse_recipe(yaml.input_value(), name="team-standard")
    assert recipe.effective_final_challenge().effort == "high"
    assert recipe.final_challenge
    assert recipe.final_challenge.model_fields_set == {"model", "skills", "search_commands"}


@pytest.mark.parametrize("width", [1440, 1080, 390, 320])
def test_flow_layout_and_inheritance(page: Page, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(color_scheme="dark" if width == 390 else "light")
    page.locator("#new-recipe").click()
    page.locator("[data-stage=baseline]").click()
    page.locator("#baseline-seat select[data-seat=tool]").select_option("claude")
    expect(page.locator("#recipe-reviewers [data-stage=baseline]")).to_be_visible()
    page.locator("[data-stage=final]").click()
    expect(page.locator("#final-same")).to_be_checked()
    page.locator("#final-same").uncheck()
    page.locator("#final-seat select[data-seat=tool]").select_option("claude")
    for mode in ("flow", "coverage", "yaml"):
        page.locator(f"[data-mode={mode}]").click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".content").evaluate("node => node.scrollWidth <= node.clientWidth")
    expect(page.locator("#recipe-yaml")).to_be_visible()
    assert "final_challenge:\n  tool: claude" in page.locator("#recipe-yaml").input_value()


@pytest.mark.parametrize("width", [1440, 390])
def test_compare_recipes(page: Page, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.locator("#compare-recipes").click()
    table = page.locator("#comparison-result table")
    expect(table).to_contain_text("gpt-6.2-sol")
    expect(table).to_contain_text("Lens · Correctness")
    expect(table.locator(".different").first).to_contain_text("Reviewer count")
    assert page.locator(".content").evaluate("node => node.scrollWidth <= node.clientWidth")
    page.locator("#compare-differences").check()
    expect(table.locator(".same").first).to_be_hidden()
    page.locator("#compare-right").select_option("quick")
    expect(table).to_contain_text("P1 and higher")
    expect(table.locator(".different")).not_to_have_count(0)
    page.locator("#compare-left").select_option("quick")
    expect(page.locator("#comparison-result")).to_contain_text("No differences")
    page.locator("#close-comparison").click()
    expect(page.locator(".recipe-row")).to_have_count(5)


def test_compare_drafts_preserves_explicit_clears_and_project_lenses(
    page: Page, server: ReviewServer
) -> None:
    for lens in ("billing", "billing-eu"):
        saved, _ = test_browser_workspace._request(
            server,
            "/api/lens",
            {"id": lens, "heading": "Billing", "instructions": "Check invoices.", "revision": ""},
        )
        assert saved == 200
    for name, target in (("first", "billing"), ("second", "billing-eu")):
        text = (
            "reviewers:\n  - id: auditor\n    lenses: [" + target + "]\n"
            "challenger: {search_commands: true}\nfinal_challenge:\n  effort: high\n"
        )
        if name == "second":
            text += "  search_commands: false\n  skills: []\n"
        saved, _ = test_browser_workspace._request(
            server, "/api/recipe", {"name": name, "text": text}
        )
        assert saved == 200
    page.reload()
    page.get_by_role("button", name="Recipes", exact=True).click()
    expect(page.locator(".recipe-row")).to_have_count(7)
    page.locator("#compare-recipes").click()
    page.locator("#compare-left").select_option(".magoo/recipes/first.yml")
    page.locator("#compare-right").select_option(".magoo/recipes/second.yml")
    page.locator("#compare-differences").check()
    changes = page.locator("#comparison-result .different")
    expect(changes.filter(has_text="Lens · Billing")).to_have_count(2)
    expect(changes.filter(has_text="Final challenge search")).to_contain_text("Off")
    expect(changes.filter(has_text="Final challenge skills")).to_contain_text("None")


def test_follow_retry_to_finding(page: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    release = Event()
    attempts = 0

    def retry(request: AskRequest, **kwargs: Any) -> AskResult:
        nonlocal attempts
        if "Phases 2-4" in request.prompt:
            attempts += 1
            if attempts == 1:
                return _ok_result(request, {})
            assert release.wait(25)
        return test_browser_workspace._ask(request, **kwargs)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=retry))
    page.locator("#new-tab").click()
    page.locator("#launch [name=target]").fill("123")
    page.locator("#review-recipe").select_option("standard")
    page.locator("#customize summary").click()
    page.locator("#tool").select_option("claude")
    page.locator("#preview").click()
    expect(page.locator("#estimate")).to_contain_text("No history", timeout=12000)
    expect(page.locator("#estimate")).to_contain_text("Unavailable")
    expect(page.locator("#execution-title")).to_have_text("Review plan")
    expected_steps = page.locator(".step-node").evaluate_all(
        "nodes => nodes.map(n => n.dataset.step)"
    )
    marks = page.locator(".step-node small > .ai-tool-icon")
    assert set(marks.evaluate_all("all => all.map(mark => mark.dataset.tool)")) == {"claude"}
    graph = page.locator("#execution-map")
    preview_width = graph.evaluate("node => node.getBoundingClientRect().width")
    assert preview_width < 450
    try:
        page.locator("#start").click()
        reviewer = page.locator(".step-node[data-state=retrying]")
        expect(reviewer).to_contain_text("Attempt 2", timeout=12000)
        expect(page.locator(".review-tab-phase")).to_have_text("Lens review")
        expect(page.locator("#execution-title")).to_have_text("Execution map")
        assert (
            page.locator(".step-node").evaluate_all("nodes => nodes.map(n => n.dataset.step)")
            == expected_steps
        )
        assert graph.evaluate("node => node.getBoundingClientRect().width") == preview_width
        reviewer.click()
        detail = page.locator("#execution-detail")
        expect(detail).to_contain_text("Previous attempt")
        expect(detail).to_contain_text("Assigned lenses")
        # Each built-in lens has its own icon.
        icons = detail.locator(".step-lenses .participant-icon")
        names = icons.evaluate_all("all => all.map(icon => icon.dataset.icon)")
        assert len(set(names)) == len(names) == len(LENSES)
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 960})
            assert page.locator(".content").evaluate("node => node.scrollWidth <= node.clientWidth")
        detail.get_by_text("Follow active stage").click()
    finally:
        release.set()
    expect(page.locator("#execution-summary")).to_contain_text("7/7 complete", timeout=12000)
    trace = page.locator("#report-host .finding-path").first
    expect(trace).to_be_visible()
    expect(trace).to_contain_text("Reported status")
    trace.get_by_text("Source turns").click()
    expect(trace.locator("details[data-turn]").first).to_be_visible()
    assert attempts == 2
    page.locator("#rail-findings").evaluate("() => selectReportTab('findings')")
    host = page.locator("#report-host")
    page.locator("#report-tab-artifacts").click()
    artifact = host.locator("#artifact-classification")
    artifact.locator("summary").click()
    expect(artifact.locator(".chip.phase")).to_have_text("Phase 8")
    expect(artifact.locator(".document .chip").first).to_be_visible()
    expect(
        artifact.get_by_role("button", name="Copy Markdown for classification.md")
    ).to_be_visible()
    page.locator("#report-tab-findings").click()
    host.locator("#search").fill("absent path")
    expect(host.locator("#result-count")).to_contain_text("No findings match")
    host.locator("#clear-filters").click()
    expect(host.locator("#priority")).to_be_hidden()
    host.locator("#filter-toggle").click()
    host.locator("#priority").select_option("P3")
    host.locator("#filter-toggle").click()
    host.locator("#clear-filters").click()
    host.get_by_text("Mark resolved").first.click()
    expect(host.locator(".manual")).to_be_visible()
    host.get_by_role("button", name="Undo").click()
    expect(host.locator("#open-findings .finding").first).to_be_visible()
    host.get_by_text("Mark resolved").first.click()
    expect(host.locator(".manual")).to_be_visible()
    host.locator("#view-history").click()
    expect(host).to_contain_text("Resolved by author")
    host.get_by_role("button", name="Reopen", exact=True).first.click()
    expect(host.locator("#open-findings .finding").first).to_be_visible()
    # All six provider attempts (including the first, rejected answer) cost $0.05 each.
    page.set_viewport_size({"width": 1440, "height": 960})
    page.locator("#new-tab").click()
    page.locator("#launch [name=target]").fill("123")
    page.locator("#review-recipe").select_option("standard")
    if not page.locator("#tool").is_visible():
        page.locator("#customize summary").click()
    page.locator("#tool").select_option("claude")
    page.locator("#customize summary").click()
    page.locator("#preview").click()
    expect(page.locator("#estimate")).to_contain_text("$0.30", timeout=12000)
    expect(page.locator("#estimate")).to_contain_text(
        "1 review with full costs [Calculated · history]"
    )
    expect(page.locator("#execution-title")).to_have_text("Review plan")


def test_stop_parallel_review(page: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    release = Event()

    def slow_review(request: AskRequest, **kwargs: Any) -> AskResult:
        if "reviewer `security`" in request.prompt:
            return _ok_result(request, _reviewer_payload(["security"]))
        if "Phases 2-4" in request.prompt:
            assert release.wait(25)
        return test_browser_workspace._ask(request, **kwargs)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=slow_review))
    page.locator("#new-tab").click()
    page.locator("#launch [name=target]").fill("123")
    page.locator("#review-recipe").select_option("deep")
    page.locator("#preview").click()
    expect(page.locator("#start")).to_be_enabled(timeout=12000)
    try:
        page.locator("#start").click()
        group = page.locator(".step-group")
        expect(group.locator("[data-state=running]")).to_have_count(3, timeout=12000)
        expect(page.locator(".review-tab-phase")).to_have_text("Parallel review")
        expect(group.locator("[data-state=passed]")).to_have_count(2)
        expect(group.locator('[data-step="reviewer/security"]')).to_contain_text("Security")
        group.locator('[data-step="reviewer/operations"]').click()
        expect(page.locator("#execution-detail")).to_contain_text("Tests")
        page.locator("#stop").click()
    finally:
        release.set()
    expect(group.locator("[data-state=stopped]")).to_have_count(3, timeout=12000)
    expect(page.locator(".review-tab-phase")).to_have_count(0)
    expect(page.locator(".step-node[data-state=skipped]")).to_have_count(4)


@pytest.mark.parametrize("width", [390, 1440])
def test_ask_magoo(
    page: Page, server: ReviewServer, monkeypatch: pytest.MonkeyPatch, width: int, tmp_path: Path
) -> None:
    import sys
    import time

    from crossby import api

    calls = []
    original = api.open_terminal

    def record(argv, **kwargs):
        calls.append(argv)
        code = "import sys; open(sys.argv[1], 'w').write(input('Ready> ')); input()"
        return original([sys.executable, "-c", code, str(tmp_path / "follow-up")], **kwargs)

    monkeypatch.setattr(api, "open_terminal", record)
    server.workspace.tools["codex"] = {"id": "codex", "name": "Codex", "models": []}
    page.reload()
    page.set_viewport_size({"width": width, "height": 800})
    expect(page.locator('#tool option[value="codex"]')).to_have_count(1)
    page.keyboard.press("Control+k")
    panel = page.locator("#ask-panel")
    expect(panel).to_be_visible()
    tool = panel.get_by_label("AI tool")
    indicator = panel.locator("#ask-tool-icon")
    expect(indicator).to_have_attribute("aria-label", "Claude Code")
    tool.select_option("codex")
    expect(panel.get_by_role("img", name="Codex").locator("svg")).to_have_attribute(
        "data-tool", "codex"
    )
    tool.select_option("claude")
    expect(panel.locator("#ask-folder")).to_have_value(str(server.workspace.root))
    if width > 680:
        grip = panel.locator("#ask-resize")
        grip.press("Home")
        expect(grip).to_have_attribute("aria-valuenow", "410")
        grip.press("ArrowLeft")
        expect(grip).to_have_attribute("aria-valuenow", "442")
        panel.locator("#ask-expand").click()
        expect(grip).to_have_attribute("aria-valuenow", str(width))
        panel.locator("#ask-expand").click()
        expect(grip).to_have_attribute("aria-valuenow", "442")
    model = panel.locator("#ask-model").bounding_box()
    effort = panel.locator("#ask-effort").bounding_box()
    assert model is not None and effort is not None
    assert model["x"] + model["width"] <= effort["x"]
    assert model["y"] == pytest.approx(effort["y"], abs=1)
    panel.locator("#ask-chips button").filter(has_text="branch ·").click()
    expect(panel.locator("#ask-chips")).not_to_contain_text("branch ·")
    page.locator("#ask-effort").select_option("high")
    assert not calls
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.locator("#ask-send").click()
    terminal = panel.locator("#ask-terminal")
    expect(terminal).to_be_visible()
    assert len(calls) == 1 and '"branch"' not in str(calls[0])
    child = server.workspace.terminal.child
    assert child and child.poll() is None
    page.locator("#ask-close").click()
    page.locator("#ask-open").click()
    expect(terminal).to_be_visible()
    assert server.workspace.terminal.child is child
    prompt = page.frame_locator("#ask-terminal").locator(".xterm-helper-textarea")
    prompt.press_sequentially("next")
    prompt.press("Enter")
    for _ in range(50):
        if (tmp_path / "follow-up").is_file() and (tmp_path / "follow-up").read_text():
            break
        time.sleep(0.05)
    assert (tmp_path / "follow-up").read_text() == "next"
    page.locator("#ask-stop").click()
    expect(panel.locator("#ask-start")).to_be_visible()
    assert child.poll() is not None
    page.locator("#ask-close").click()

    def review(server):
        web = server.workspace
        tab = web.new_tab()["tab"]
        web.preview(tab=tab, target="123", tool="claude", model="", effort="", recipe="")
        test_browser_workspace._wait_for_worker(server, tab)
        web.start(tab, web.tabs[tab].job["preview"])
        test_browser_workspace._wait_for_worker(server, tab)
        return int(web.tabs[tab].job["run"])

    first, second = review(server), review(server)
    page.locator('[data-page="runs"]').click()
    tools = page.locator("#run-tools")
    expect(page.locator(".run-row .list-status").filter(has_text="Complete")).to_have_count(2)
    assert tools.evaluate("e => e.scrollWidth <= e.clientWidth")
    tools.get_by_role("button", name="Running").click()
    expect(page.locator(".run-row")).to_have_count(0)
    tools.get_by_text("Clear filters").click()
    tools.locator(".browse-expand").click()
    tools.get_by_label("Target", exact=True).select_option("pr")
    tools.get_by_label("Started", exact=True).select_option("1")
    tools.get_by_label("Sort by").select_option("old")
    expect(page.locator(".run-row").first).to_contain_text(f"Run {first} ·")
    tools.locator("input").fill(f"Run {first}")
    expect(page.locator(".run-row")).to_have_count(1)
    page.get_by_label(f"More actions for run {first}", exact=True).click()
    page.locator(".run-row").get_by_text("Ask Magoo").click(timeout=10000)
    expect(page.locator("#ask-chips")).to_contain_text(f"run {first}")
    page.locator("#ask-select").select_option(str(second))
    expect(page.locator("#ask-chips")).to_contain_text(f"run {second}")
    page.locator("#ask-question").fill("Which findings remain?")
    page.locator("#ask-send").click()
    expect(terminal).to_be_visible()
    assert len(calls) == 2 and calls[-1].count("Which findings remain?") == 1
    assert all(f"run {i} reviewed SHA" in str(calls[-1]) for i in [first, second])


def test_ask_inbox_to_live_review(page: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    release = Event()

    def slow(request: AskRequest, **kwargs: Any) -> AskResult:
        if "Phases 2-4" in request.prompt:
            assert release.wait(25)
        return test_browser_workspace._ask(request, **kwargs)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=slow))
    page.locator("#new-tab").click()
    url = "https://github.com/acme/demo/pull/123"
    pull = {
        "direct": True,
        "teams": [],
        "number": 123,
        "url": url,
        "title": "Division",
        "repository": "acme/demo",
    }
    page.route(
        "**/api/review-requests",
        lambda route: route.fulfill(json={"login": "reviewer", "requests": [pull], "warnings": []}),
    )
    page.locator("#refresh-review-requests").click()
    page.locator(".request-group").get_by_text("Ask Magoo").click()
    expect(page.locator("#ask-chips")).to_contain_text(url)
    page.locator("#ask-close").click()
    page.locator(".request-group").get_by_text("Set up review").click()
    page.locator("#preview").click()
    expect(page.locator("#start")).to_be_enabled(timeout=12000)
    try:
        page.locator("#start").click()
        expect(page.locator('[data-step="reviewer/reviewer"][data-state=running]')).to_be_visible(
            timeout=12000
        )
        page.locator("#ask-open").click()
        expect(page.locator("#ask-chips")).to_contain_text("run 1")
    finally:
        release.set()


def test_request_filters_and_personal_tags(page: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    def pending() -> dict[str, Any]:
        def item(number: int, title: str, repository: str = "acme/demo") -> dict[str, Any]:
            return {
                "title": title,
                "url": f"https://github.com/{repository}/pull/{number}",
                "repository": repository,
                "number": number,
                "direct": number != 121,
                "prior_activity": {
                    "action": "commented",
                    "at": "2026-11-25T04:00:00Z",
                    "url": "https://github.com/acme/demo/pull/120#issuecomment-123",
                }
                if number == 120
                else None,
                "teams": ["acme/platform"] if number != 122 else [],
                "author": "sara",
                "labels": ["bug", "backend"] if number == 120 else [],
                "draft": number == 121,
                "decision": "CHANGES_REQUESTED" if number == 120 else "",
                "created": "2026-11-23T03:00:00Z",
                "updated": "2026-11-26T09:00:00Z",
            }

        return {
            "login": "reviewer",
            "warnings": [],
            "requests": [
                item(120, "Prevent duplicate events when a session is retried"),
                item(121, "Handle missing credentials on startup"),
                item(122, "Add workspace filters to the dashboard", "acme/web"),
            ],
        }

    monkeypatch.setattr(review_requests, "pending_review_requests", pending)
    page.unroute("**/api/review-requests")
    page.locator("#new-tab").click()
    page.locator("#refresh-review-requests").click()
    tools = page.locator("#request-tools")
    rows = page.locator(".request-group li")
    expect(rows).to_have_count(3)
    expect(page.locator(".request-group")).to_have_count(2)
    tools.get_by_role("button", name="Follow-ups").click()
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("Possible follow-up")
    expect(rows.get_by_text("You commented", exact=False)).to_have_attribute(
        "href", "https://github.com/acme/demo/pull/120#issuecomment-123"
    )
    tools.get_by_role("button", name="For me").click()
    expect(rows).to_have_count(2)
    tools.get_by_role("button", name="My teams").click()
    expect(rows).to_have_count(2)
    tools.locator(".browse-expand").click()
    tools.get_by_label("State", exact=True).select_option("draft")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("Draft")
    tools.get_by_text("Clear filters").click()
    rows.first.locator(".edit-tags").click()
    page.locator("#tag-suggestions").get_by_text("Urgent").click()
    page.locator("#tag-save").click()
    expect(rows.first.locator(".personal")).to_have_text("Urgent")
    tools.get_by_label("Label or tag").select_option("tag:Urgent")
    expect(rows).to_have_count(1)
    with page.expect_response("**/api/review-requests"):
        page.locator("#refresh-review-requests").click()
    expect(page.locator("#refresh-review-requests")).to_be_enabled()
    expect(rows.first.locator(".personal")).to_have_text("Urgent")
    expect(rows).to_have_count(1)
    tools.get_by_label("Label or tag").select_option("label:bug")
    expect(rows).to_have_count(1)
    tools.get_by_text("Clear filters").click()
    page.set_viewport_size({"width": 390, "height": 844})
    tools.scroll_into_view_if_needed()
    tools.get_by_label("Group by").select_option("flat")
    expect(page.locator(".request-group")).to_have_count(1)
    tools.locator("input").fill("acme/web")
    expect(rows).to_have_count(1)
    assert page.locator("#review-requests").evaluate("e => e.scrollWidth <= e.clientWidth")


def test_pull_request_statuses_in_home_and_runs(
    page: Page, services: tuple[dict[str, str], list[dict[str, object]]]
) -> None:
    current, _ = services
    url = "https://github.com/acme/demo/pull/123"
    live = {"state": "OPEN", "head": current["head"]}
    initially_open = live.copy()
    unavailable = False
    delay = False
    delayed: list[Route] = []
    requests = [
        {
            "url": url,
            "repository": "Acme/Demo",
            "number": 123,
            "title": "Review requested",
            "direct": True,
            "teams": [],
            "head": current["head"],
        }
    ]

    def pull_requests(route: Route) -> None:
        if delay:
            delayed.append(route)
        elif unavailable:
            route.fulfill(json={"pull_requests": {}, "unavailable_hosts": ["github.com"]})
        else:
            route.fulfill(json={"pull_requests": {url: live}, "unavailable_hosts": []})

    page.route("**/api/run-pull-requests*", pull_requests)
    page.route(
        "**/api/review-requests",
        lambda route: route.fulfill(
            json={
                "login": "reviewer",
                "requests": requests,
                "warnings": [],
            }
        ),
    )

    home = page.get_by_role("button", name="New review", exact=True)
    runs = page.get_by_role("button", name="Runs", exact=True)
    home.click()
    page.locator("#refresh-review-requests").click()
    pending = page.locator("#review-requests-list .pr-badges")
    expect(pending).to_have_text("Waiting")
    page.locator("#launch [name=target]").fill("123")
    page.locator("#review-recipe").select_option("quick")
    page.locator("#preview").click()
    expect(page.locator("#start")).to_be_enabled(timeout=12000)
    page.locator("#start").click()
    expect(page.locator("#report-host")).to_be_visible(timeout=12000)

    home.click()
    expect(home).to_have_attribute("aria-current", "page")
    expect(page.locator("#report")).to_be_hidden()
    expect(page.locator("#execution")).to_be_hidden()
    recent = page.locator("#recent-pr-list .pr-badges")
    expect(recent.get_by_text("Waiting", exact=True)).to_be_visible()
    expect(recent.get_by_text("Same commit ID", exact=True)).to_be_visible()
    expect(pending.get_by_text("Same commit ID", exact=True)).to_be_visible()

    runs.click()
    row = page.locator("#run-list .run-row")
    expect(row.get_by_text("Complete", exact=True)).to_be_visible()
    expect(row.get_by_text("Same commit ID", exact=True)).to_be_visible()
    refresh = page.get_by_role("button", name="Refresh PR statuses")
    unavailable = True
    refresh.click()
    expect(page.locator("#run-prs-warning")).to_contain_text("Showing previous statuses")
    expect(row.get_by_text("Same commit ID", exact=True)).to_be_visible()
    unavailable = False

    delay = True
    refresh.click()
    expect(refresh).to_be_disabled()
    home.click()
    live["head"] = "a" * 40
    page.locator("#refresh-review-requests").click()
    delay = False
    assert len(delayed) == 1
    delayed.pop().fulfill(json={"pull_requests": {url: initially_open}})
    expect(pending.get_by_text("Moved", exact=True)).to_be_visible()
    expect(page.locator("#recent-prs-warning")).to_be_hidden()

    live["state"] = "MERGED"
    requests.clear()
    runs.click()
    refresh.click()
    expect(row.get_by_text("Merged", exact=True)).to_be_visible()
    home.click()
    page.locator("#refresh-review-requests").click()
    expect(pending).to_have_count(0)
    expect(recent.get_by_text("Merged", exact=True)).to_be_visible()
    page.get_by_role("button", name="View run 1", exact=True).click()
    expect(page.locator("#report-host")).to_be_visible()
    home.click()
    expect(recent).to_be_visible()
    expect(page.locator(".review-tab")).to_have_count(1)


def _open_comments(page: Page) -> None:
    page.locator("#new-tab").click()
    page.locator("#launch [name=target]").fill("123")
    page.locator("#customize summary").click()
    page.locator("#tool").select_option("claude")
    page.locator("#start-direct").click()
    page.locator("#report-post").click(timeout=12000)
    expect(page.locator("#comments")).to_be_visible()


def test_ask_about_unsaved_draft(page: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []
    rewrite = (
        "Could we document the expected behavior for `b == 0`?\n\n```suggestion\n    return 0\n```"
    )

    def ask(request: AskRequest, **_kwargs: Any) -> AskResult:
        prompts.append(request.prompt)
        return _ok_result(
            request,
            {
                "verdict": "reprioritize",
                "priority": "P2",
                "challenge": "No callers found.",
                "plausibility": "A direct call can fail.",
                "dominance": "Independent.",
                "specificity": "New helper.",
                "rationale": "There is no checkout call in this revision.",
                "depends_on_outside_diff": False,
                "code_evidence": [
                    {
                        "path": "app.py",
                        "start_line": 6,
                        "end_line": 6,
                        "excerpt": "    return a / b",
                    }
                ],
                "proposed_draft": rewrite,
            },
        )

    monkeypatch.setattr(pipeline, "run_discuss", partial(pipeline.run_discuss, ask=ask))
    _open_comments(page)
    editor = page.get_by_label("Markdown draft F1")
    original = "This **crashes checkout**."
    editor.fill(original)
    page.get_by_text("Preview Markdown", exact=True).click()
    expect(page.locator(".draft-preview strong")).to_have_text("crashes checkout")
    page.get_by_role("button", name="Ask Magoo about F1").click()
    page.get_by_text("Soften tone", exact=True).click()
    question = page.get_by_label("Question about F1")
    assert "friendly" in question.input_value()
    question.fill("Does checkout call this?")
    question.press("End")
    question.press("Shift+Enter")
    question.press("Enter")
    expect(page.locator(".draft-response")).to_contain_text("no checkout call")
    expect(page.locator("#confirm-post")).to_be_hidden()
    assert original in prompts[0] and "Does checkout call this?" in prompts[0]
    expect(page.locator(".draft-suggestion p code")).to_have_text("b == 0")
    expect(page.locator(".draft-suggestion .syn-keyword")).to_have_text("return")
    expect(page.get_by_text("Answer ready.")).to_be_visible()
    page.get_by_text("Edit Markdown", exact=True).click()
    editor.fill("Updated while reading")
    warning = page.get_by_text("Your draft has changed.", exact=False)
    expect(warning).to_be_visible()
    editor.fill(original)
    expect(warning).to_be_hidden()
    expect(page.locator(".draft-evidence p").first).to_be_hidden()
    page.locator(".draft-evidence summary").click()
    expect(page.locator(".draft-evidence .syn-keyword")).to_have_text("return")
    page.locator(".draft-evidence summary").click()
    page.get_by_text("Use this wording", exact=True).click()
    expect(page.locator(".draft-preview")).to_be_hidden()
    expect(editor).to_be_visible()
    expect(editor).to_have_value(rewrite)
    expect(page.locator(".draft summary").first).to_contain_text("P1 F1")
    page.locator("#preview-post").click()
    expect(page.locator("#payload")).to_contain_text("Could we document")
    page.locator("#cancel-post").click()
    page.get_by_text("Undo rewrite", exact=True).click()
    expect(editor).to_have_value(original)
    question.fill("What about other callers?")
    question.press("Enter")
    expect(page.get_by_text("Previous questions", exact=True)).to_be_visible()
    assert "Does checkout call this?" in prompts[1]
    assert "There is no checkout call" in prompts[1]
    page.get_by_text("Keep my draft", exact=True).click()
    expect(editor).to_have_value(original)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.locator(".content").evaluate("node => node.scrollWidth <= node.clientWidth")

    def recheck(request: AskRequest, **_kwargs: Any) -> AskResult:
        assert "Final Challenge (Phase 9)" in request.prompt
        return _ok_result(
            request,
            {
                "verdicts": [
                    {
                        "id": "F1",
                        "verdict": "confirmed",
                        "priority": "P2",
                        "evidence": "Verified downgrade to P2.",
                        "depends_on_outside_diff": False,
                        "code_evidence": [],
                    }
                ],
                "review_complete": True,
                "summary": "Downgrade confirmed.",
            },
        )

    monkeypatch.setattr(
        pipeline, "apply_finding_revision", partial(pipeline.apply_finding_revision, ask=recheck)
    )
    page.locator(".draft-revision summary").click()
    expect(page.locator(".draft summary").first).to_contain_text("P1 F1")
    page.get_by_text("Recheck and update report", exact=True).click()
    expect(page.locator(".draft summary").first).to_contain_text("P2 F1")
    expect(editor).to_have_value(original)
    expect(page.locator("#comment-count")).to_contain_text("0 selected")


def test_main_comment_without_drafts(
    page: Page, services: tuple[dict[str, str], list[dict[str, object]]]
) -> None:
    _, posted = services
    _open_comments(page)
    page.get_by_role("button", name="Skip F1").click()
    preview = page.locator("#preview-post")
    expect(preview).to_be_disabled()
    page.locator("#review-body").fill("Could we add a regression test?")
    preview.click()
    expect(page.locator("#payload")).to_have_text("Could we add a regression test?")
    expect(page.locator("#confirm-event")).to_have_value("COMMENT")
    assert not posted
    page.locator("#send-review").click()
    expect(page.locator("#delivery-status")).to_be_visible()
    assert len(posted) == 1
    assert posted[0]["comments"] == [] and posted[0]["event"] == "COMMENT"
    assert posted[0]["body"] == "Could we add a regression test?"


def test_reply_preserves_selected_action(
    page: Page,
    services: tuple[dict[str, str], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from magoo.report import threads, walk

    current, posted = services
    thread = threads.ReviewThread(
        thread_id="thread-9",
        url="https://github.com/acme/demo/pull/123#discussion_r99",
        path="app.py",
        line=6,
        original_line=6,
        is_resolved=False,
        is_outdated=False,
        author="dev",
        excerpt="Division by zero in div() when denominator b is 0.",
    )
    snapshot = walk.DeliverySnapshot(current["head"], current["base"], [], review_threads=[thread])
    monkeypatch.setattr(walk, "fetch_delivery_snapshot", lambda *_args: snapshot)
    detect = threads.detect_thread_overlaps
    monkeypatch.setattr(
        threads,
        "detect_thread_overlaps",
        lambda a, b, **kw: detect(a, b, **{**kw, "semantic": False}),
    )
    _open_comments(page)
    page.get_by_text("Reply on this thread", exact=True).click()
    page.locator("#review-event").select_option("REQUEST_CHANGES")
    single = page.get_by_role("button", name="Preview reply for F1")
    expect(single).to_be_disabled()
    expect(page.locator("#preview-post")).to_be_disabled()
    expect(page.locator("#review-event")).to_have_value("REQUEST_CHANGES")
    page.locator("#review-body").fill("Please cover the zero case.")
    single.click()
    expect(page.locator("#confirm-event")).to_have_value("REQUEST_CHANGES")
    expect(page.locator("#payload")).to_contain_text("Reply on existing thread")
    page.locator("#cancel-post").click()
    assert not posted


def test_comment_reload_recovers_text_without_confirmation(
    page: Page, services: tuple[dict[str, str], list[dict[str, object]]]
) -> None:
    _, posted = services
    _open_comments(page)
    editor = page.get_by_label("Markdown draft F1")
    editor.fill("Could we add a guard?")
    page.locator("#review-body").fill("One blocking issue")
    page.locator("#review-event").select_option("REQUEST_CHANGES")
    page.locator("#preview-post").click()
    expect(page.locator("#confirm-post")).to_be_visible()
    page.reload()
    page.locator("#report-post").click()
    expect(page.locator("#confirm-post")).to_be_hidden()
    expect(page.locator("#review-event")).to_have_value("REQUEST_CHANGES")
    expect(page.locator("#review-body")).to_have_value("One blocking issue")
    expect(editor).to_have_value("Could we add a guard?")
    assert not posted


def test_switch_targets_and_recover_unsent_settings(page: Page) -> None:
    page.locator("#new-tab").click()
    target = page.locator("#launch input[name=target]")
    kind = page.locator("#target-kind")
    kind.select_option("branch")
    expect(page.locator("#branches option[value=feature]")).to_have_count(1)
    target.fill("feature")
    page.locator("#launch input[name=base]").fill("main")
    page.locator("#preview").click()
    expect(page.locator("#scope")).to_contain_text("app.py")
    kind.select_option("staged")
    expect(page.locator("#scope")).to_be_hidden()
    expect(page.locator("#rail-title")).to_have_text("Staged changes")
    kind.select_option("pr")
    target.fill("https://github.com/acme/demo/pull/123/files")
    expect(page.locator("#review-tab-1")).to_contain_text("PR #123")
    target.fill("#456")
    page.locator("#review-recipe").select_option("quick")
    page.locator("#customize summary").click()
    page.locator("#tool").select_option("claude")
    page.locator("#model").fill("claude-sonnet-4")
    page.locator("#effort").select_option("high")
    page.reload()
    expect(target).to_have_value("#456")
    expect(page.locator("#review-tab-1")).to_contain_text("PR #456")
    expect(page.locator("#rail-title")).to_have_text("PR #456")
    expect(page.locator("#review-recipe")).to_have_value("quick")
    expect(page.locator("#model")).to_have_value("claude-sonnet-4")
    expect(page.locator("#effort")).to_have_value("high")
    expect(page.locator("#start")).to_be_hidden()
    expect(page.locator("#request-tools")).to_be_hidden()


def test_reopening_keeps_drafts_and_requires_a_fresh_decision(page: Page) -> None:
    _open_comments(page)
    editor = page.get_by_label("Markdown draft F1")
    editor.fill("My edited inline draft")
    body = page.locator("#review-body")
    body.fill("My edited top-level comment")
    page.locator("#report-tab-findings").click()
    host = page.locator("#report-host")
    host.get_by_text("Mark resolved").first.click()
    expect(host.locator(".manual")).to_be_visible()
    page.locator("#report-post").click()
    expect(body).to_have_value("My edited top-level comment")
    expect(page.locator("#review-event")).to_have_value("COMMENT")
    page.locator("#review-event").select_option("APPROVE")
    page.reload()
    page.locator("#report-post").click()
    expect(body).to_have_value("My edited top-level comment")
    page.locator("#report-tab-findings").click()
    host.locator("#view-history").click()
    host.get_by_role("button", name="Reopen", exact=True).first.click()
    expect(host.locator("#open-findings .finding").first).to_be_visible()
    page.locator("#report-post").click()
    expect(editor).to_have_value("My edited inline draft")
    expect(page.locator("#review-event")).to_have_value("COMMENT")
    expect(body).to_have_value("My edited top-level comment")


@pytest.mark.parametrize("during_reload", [False, True])
def test_pending_draft_answer_survives_run_switch(
    page: Page, server: ReviewServer, monkeypatch: pytest.MonkeyPatch, during_reload: bool
) -> None:
    release = Event()
    captured, deliver = Event(), Event()
    drafts = server.workspace.drafts

    def delayed_drafts(run_id: int) -> dict[str, Any]:
        result = drafts(run_id)
        captured.set()
        assert deliver.wait(15)
        return result

    def discuss(run_id: int, finding_id: str, **kwargs: str) -> dict[str, Any]:
        assert release.wait(25)
        return {
            "discussion_id": "t1",
            "question": kwargs["question"],
            "answer_html": "<p>Reviewed original cart.</p>",
            "output": {"code_evidence": [], "rationale": "Reviewed original cart."},
            "inspected_revision": "abc123",
            "evidence_verified": True,
            "model": "test",
        }

    monkeypatch.setattr(server.workspace, "discuss", discuss)
    _open_comments(page)
    page.get_by_role("button", name="Ask Magoo about F1").click()
    field = page.get_by_label("Question about F1")
    field.fill("Which cart?")
    field.press("Enter")
    try:
        expect(field).to_have_attribute("readonly", "")
        page.locator("#new-tab").click()
        page.locator("#launch [name=target]").fill("123")
        page.locator("#start-direct").click()
        page.locator("#report-post").click(timeout=12000)
        expect(page.locator("#comment-target")).to_contain_text("Run 2")
        page.locator("#review-tab-1").click()
        if during_reload:
            monkeypatch.setattr(server.workspace, "drafts", delayed_drafts)
        page.locator("#report-post").click()
        if during_reload:
            assert captured.wait(5)
            with page.expect_response("**/api/discuss") as response:
                release.set()
            response.value.finished()
            deliver.set()
        expect(page.locator("#comment-target")).to_contain_text("Run 1")
        if not during_reload:
            expect(field).to_have_attribute("readonly", "")
    finally:
        deliver.set()
        release.set()
    expect(page.locator(".draft-response")).to_contain_text("Reviewed original cart.")
    expect(field).to_have_value("")


def test_report_reader_roundtrip(page: Page) -> None:
    _open_comments(page)
    page.locator("#report-tab-findings").click()
    host = page.locator("#report-host")
    finding = host.locator("#finding-F1")
    expect(finding.get_by_text("Copy fix instructions")).to_be_visible()
    expect(finding.get_by_text("VS Code")).to_have_attribute(
        "href", re.compile(r"^vscode://file/.*/app\.py:6$")
    )
    page.locator("#compact-reading").click()
    expect(page.locator(".sidebar")).to_be_hidden()
    page.locator("#compact-reading").click()
    host.locator("#search").fill("app.py")
    host.locator("#filter-toggle").click()
    host.locator("#file").select_option("app.py")
    finding.get_by_text("Mark resolved").click()
    expect(host.locator(".manual")).to_be_visible()
    expect(host.locator("#search")).to_have_value("app.py")
    expect(host.locator("#file")).to_have_value("app.py")
    host.get_by_role("button", name="Undo").click()
    expect(finding).to_be_visible()
    expect(host.locator("#search")).to_have_value("app.py")
    page.get_by_role("button", name="Runs", exact=True).click()
    page.get_by_role("button", name="Read report").first.click()
    page.locator("#report-tab-artifacts").click()
    doc = host.locator("#artifact-classification")
    search = host.locator("#artifact-search")
    search.fill("classification.md")
    search.press("Enter")
    expect(doc.locator(".markdown")).to_be_visible()
    expect(host.locator("#artifact-context")).to_be_hidden()
    doc.get_by_text("Source", exact=True).click()
    expect(doc.locator(".document-source")).to_contain_text("F1")
    page.reload()
    expect(doc.locator(".document-source")).to_be_visible()
    expect(search).to_have_value("classification.md")
    doc.get_by_text("Rendered", exact=True).click()
    search.fill("")
    doc.locator(".reader-tools select").select_option(index=1)
    heading = doc.locator(".markdown :is(h1,h2,h3)").first
    expect(heading).to_be_focused()
    heading.select_text()
    heading.dispatch_event("pointerup")
    doc.get_by_text("Ask about selection", exact=True).click()
    expect(page.locator("#ask-chips")).to_contain_text("selected · classification.md")
    expect(page.locator("#ask-question")).to_have_value(re.compile(r"> .*Classification", re.I))
    page.keyboard.press("Escape")
    doc.locator("[data-step='1']").click()
    last = host.locator("#artifact-final-challenge")
    expect(last.locator(".markdown")).to_be_visible()
    last.get_by_text("Ask Magoo", exact=True).click()
    expect(page.locator("#ask-chips")).to_contain_text("selected · final-challenge.md")
    expect(page.locator("#ask-question")).to_have_value("")
    page.keyboard.press("Escape")
    doc.locator('a[href="#finding-F1"]').first.click()
    expect(finding.locator("summary").first).to_be_focused()


def test_discussion_check_retry_and_delivery_receipt(
    page: Page, server: ReviewServer, services: tuple[dict[str, str], list[dict[str, object]]]
) -> None:
    _, posted = services
    answers = iter(
        [
            (503, {"error": "Unavailable"}),
            (200, {"warning": "Partial check", "overlaps": {}}),
            (200, {"overlaps": {}}),
        ]
    )

    def check(route: Route) -> None:
        status, body = next(answers, (200, {"overlaps": {}}))
        route.fulfill(status=status, json=body)

    page.route("**/api/overlaps?run=*", check)
    _open_comments(page)
    status = page.locator("#overlap-status")
    expect(status).to_contain_text("Unavailable")
    status.get_by_text("Retry check").click()
    expect(status).to_contain_text("Partial check")
    status.get_by_text("Retry check").click()
    expect(status).to_contain_text("No matching discussions")
    page.locator("#preview-post").click()
    page.locator("#send-review").click()
    expect(page.locator("#delivery-status")).to_contain_text("Review posted to GitHub")
    # A new browser tab has no saved selections.
    browser = page.context.browser
    assert browser is not None
    fresh = browser.new_page()
    fresh.goto(server.url)
    fresh.locator("#report-post").click()
    expect(fresh.locator("#delivery-status")).to_contain_text("1 item")
    expect(fresh.locator("#comment-count")).to_contain_text("0 selected")
    expect(fresh.locator("#preview-post")).to_be_disabled()
    expect(fresh.get_by_text("Start follow-up review")).to_be_visible()
    assert len(posted) == 1
    fresh.close()


def test_triage_moves_between_visible_findings(page: Page, server: ReviewServer) -> None:
    from magoo import store

    _open_comments(page)
    run = store.find_run(server.workspace.root, 1)
    outcome = store.read_json(run.findings_json)
    first = outcome["findings"][0]
    second = {**first, "id": "F2", "title": "Second finding", "location": "app.py:2"}
    outcome["findings"] = outcome["raw_findings"] = [first, second]
    store.write_json(run.findings_json, outcome)
    page.reload()
    host = page.locator("#report-host")
    f1 = host.locator("#finding-F1")
    f2 = host.locator("#finding-F2")
    f1.locator("summary").first.focus()
    page.keyboard.press("j")
    expect(f2.locator("summary").first).to_be_focused()
    page.keyboard.press("k")
    expect(f1.locator("summary").first).to_be_focused()
    host.locator("#search").press("j")
    expect(host.locator("#search")).to_have_value("j")
    host.locator("#search").fill("app.py")
    f1.get_by_text("Mark resolved").click()
    expect(f2.locator("summary").first).to_be_focused()
    expect(host.locator("#search")).to_have_value("app.py")
    host.get_by_role("button", name="Undo").click()
    expect(f1).to_be_visible()


def test_offline_phase_search_indexes_collapsed_titles(
    page: Page, server: ReviewServer, tmp_path: Path
) -> None:
    _open_comments(page)
    report = tmp_path / "offline.html"
    report.write_text(server.workspace.report(1), encoding="utf-8")
    page.goto(report.as_uri())
    expect(page.locator(".editor-links")).to_have_count(0)
    page.locator("#artifacts > summary").click()
    search = page.locator("#artifact-search")
    search.fill("classification.md")
    search.press("Enter")
    doc = page.locator("#artifact-classification")
    expect(doc.locator(".markdown")).to_be_visible()
    expect(doc.get_by_text("Ask Magoo")).to_have_count(0)
    doc.locator(".source-toggle").click()
    expect(doc.locator(".document-source")).to_contain_text("F1")
    doc.locator(".source-toggle").click()
    doc.locator("a[href='#finding-F1']").first.click()
    expect(page.locator("#finding-F1 summary").first).to_be_focused()


def test_review_code_is_highlighted_without_changing_the_draft(
    page: Page, server: ReviewServer, tmp_path: Path
) -> None:
    from magoo import store

    _open_comments(page)
    editor = page.get_by_label("Markdown draft F1")
    snippet = '    return "<img src=x>" if y == 0 else x / y\n'
    markdown = "Keep the input safe.\n\n```suggestion\n" + snippet + "```"
    editor.fill(markdown)
    page.get_by_text("Preview Markdown", exact=True).click()
    code = page.locator(".draft-preview pre.syntax code")
    expect(code.locator(".syn-keyword").first).to_have_text("return")
    assert code.text_content() == snippet
    expect(code.locator("img")).to_have_count(0)
    page.get_by_text("Edit Markdown", exact=True).click()
    expect(editor).to_have_value(markdown)
    page.locator("#preview-post").click()
    preview = page.locator('#payload pre[data-language="Suggestion · Python"] code')
    expect(preview).to_be_visible()
    assert preview.text_content() == snippet

    run = store.find_run(server.workspace.root, 1)
    sample = "export const count = 7;\n"
    source = (
        "# Classification\n\nConfidence: 77\nReviewer: `security`\n\n```ts\n" + sample + "```\n"
    )
    run.classification_md.write_text(source)
    report = tmp_path / "portable.html"
    report.write_text(server.workspace.report(1), encoding="utf-8")
    page.goto(report.as_uri())
    page.locator("#artifacts > summary").click()
    doc = page.locator("#artifact-classification")
    doc.locator("summary").first.click()
    expect(doc.locator(".confidence")).to_have_text("77% · Medium")
    expect(doc.locator(".reviewer")).to_have_text("security")
    code = doc.locator("pre.syntax code")
    assert code.text_content() == sample
    for theme in ("light", "dark"):
        page.emulate_media(color_scheme=theme)
        colors = doc.locator(".confidence, .reviewer, .syn-keyword, .syn-literal").evaluate_all(
            "els => els.map(el => getComputedStyle(el).color)"
        )
        assert len(set(colors)) == 4
    doc.locator(".source-toggle").click()
    assert doc.locator(".document-source").text_content() == source
