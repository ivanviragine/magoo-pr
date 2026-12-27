"""Optional Chromium journeys for the recipe editor using simulated PRs and tools."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright
from tests import test_browser_workspace

from magoo.recipes.loader import parse_recipe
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
    page.locator("#review-changes").click()
    page.locator("#check-target").fill("123")
    page.locator("#save-check").click()
    expect(page.locator("#brief")).to_contain_text("qa · tests", timeout=12000)
    expect(page.locator("#start")).to_be_enabled()
    expect(page.locator("#review-recipe")).to_have_value(".magoo/recipes/team-deep.yml")
    expect(page.locator(".review-tab")).to_have_count(2)
    assert draft.read_text() == "# Keep this comment\n" + text
    saved = parse_recipe(draft.read_text(), name=draft.stem)
    assert saved.reviewers[-1].lenses == ("tests",)
    page.get_by_role("button", name="Recipes", exact=True).click()
    page.locator("#recipe-description").fill("Changed after preview")
    page.locator("#review-changes").click()
    page.locator("#save-recipe").click()
    expect(page.locator("#recipe-state")).to_have_text("Saved draft")
    page.locator(".review-tab").last.get_by_role("tab").click()
    expect(page.locator("#start")).to_be_disabled()
    expect(page.locator("#brief")).to_be_hidden()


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
    page.get_by_text("Flow", exact=True).click()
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


def test_use_recipe_keeps_the_pr_in_an_idle_review(page: Page) -> None:
    page.locator(".review-tab").get_by_role("tab").click()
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
