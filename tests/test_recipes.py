"""Tests for unified recipes, built-in starters, trusted base-tree config, and CLI overrides."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import git

from magoo.engine import catalog
from magoo.git.trusted import TrustedTree
from magoo.recipes import model_defaults
from magoo.recipes.loader import (
    ConfigError,
    RecipeError,
    list_recipes,
    load_recipe,
    new_recipe,
    parse_recipe,
    parse_seat_spec,
    resolve_run_config,
    starter_names,
    starters,
)
from magoo.targets.base import TrustedSource


def test_claude_profile_models_and_efforts(repo: Path) -> None:
    claude = next(tool for tool in catalog.tools() if tool["id"] == "claude")
    models = {model["id"]: model for model in claude["models"]}
    assert len(models) == len(claude["models"])
    sonnet, opus = "claude-sonnet-5.6", "claude-opus-5.6"
    assert models[sonnet]["tier"] == "balanced" and "high" in models[sonnet]["efforts"]
    assert models[opus]["tier"] == "powerful" and "max" in models[opus]["efforts"]
    for name in ("quick", "standard", "ci", "custom"):
        assert model_defaults.default_model(name, "claude") == sonnet
    for name in ("deep", "paranoid"):
        assert model_defaults.default_model(name, "claude") == opus
        recipe = load_recipe(repo, name).recipe
        reviewers = {seat.id: seat.model for seat in recipe.reviewers}
        assert reviewers["security"] == recipe.challenger.model == opus
        assert recipe.effective_synthesizer().model == opus
        assert reviewers["operations"] == sonnet


def test_all_five_builtin_starters_validate_cleanly(repo: Path) -> None:
    names = starter_names()
    assert names == ["quick", "standard", "deep", "paranoid", "ci"]
    known_models = {
        tool["id"]: {model["id"] for model in tool["models"]} for tool in catalog.tools()
    }
    for name in names:
        loaded = load_recipe(repo, name)
        assert loaded.name == name
        assert loaded.source == "built-in starter"
        recipe = loaded.recipe
        seats = (
            recipe.baseline,
            *recipe.reviewers,
            recipe.challenger,
            recipe.effective_synthesizer(),
            recipe.effective_final_challenge(),
        )
        for seat in seats:
            if seat is not None and seat.model is not None:
                assert seat.model in known_models[seat.tool], (name, seat.tool, seat.model)
    deep = load_recipe(repo, "deep").recipe
    assert deep.baseline is not None and deep.baseline.tool == "codex"
    assert len(deep.reviewers) == 4
    quick = load_recipe(repo, "quick").recipe
    assert quick.baseline is not None
    assert quick.combine_challenge_and_classify is False


def test_cli_overrides_replace_tools_clear_mismatched_models_and_scope_lenses(repo: Path) -> None:
    cfg = resolve_run_config(
        repo_root=repo,
        recipe_ref="deep",
        overrides={
            "tool": "claude",
            "baseline_tool": "codex",
            "baseline_model": "gpt-6.2-sol",
            "lens": ["security"],
            "effort": "medium",
        },
        default_tool_fn=lambda: "claude",
    )
    assert cfg.recipe.baseline is not None
    assert cfg.recipe.baseline.tool == "codex"
    assert cfg.recipe.baseline.model == "gpt-6.2-sol"
    assert len(cfg.recipe.reviewers) == 1
    assert cfg.recipe.reviewers[0].id == "security"
    assert cfg.recipe.reviewers[0].tool == "claude"
    assert cfg.recipe.reviewers[0].resolved_lenses() == ("security",)
    assert cfg.recipe.challenger.tool == "claude"
    assert cfg.recipe.challenger.effort == "medium"
    assert cfg.recipe.providers is None


@pytest.mark.parametrize(
    ("lens", "instructions"),
    [("security", {"security": "Check permissions."}), ("correctness", {})],
)
def test_lens_scope_keeps_only_assigned_checklist_overrides(
    repo: Path, lens: str, instructions: dict[str, str]
) -> None:
    recipe = repo / "scoped.yml"
    recipe.write_text(
        "reviewers:\n"
        "  - id: scoped\n"
        "    lenses: [security, tests]\n"
        "    lens_instructions:\n"
        "      security: Check permissions.\n"
        "      tests: Check coverage.\n",
        encoding="utf-8",
    )
    config = resolve_run_config(
        repo_root=repo,
        recipe_ref=str(recipe),
        overrides={"lens": [lens], "seat_options": ['scoped={"instructions":"Check the change."}']},
        default_tool_fn=lambda: "claude",
    )
    reviewer = config.recipe.reviewers[0]
    assert reviewer.resolved_lenses() == (lens,)
    assert reviewer.lens_instructions == instructions
    assert reviewer.instructions == "Check the change."


def test_tool_override_ignores_provider_policy_and_drops_other_tools_user_model(
    repo: Path, magoo_home: Path
) -> None:
    magoo_home.mkdir()
    (magoo_home / "config.yml").write_text(
        "tool: claude\nmodel: claude-opus-5.5\nproviders: [anthropic]\n", encoding="utf-8"
    )
    defaults = resolve_run_config(repo_root=repo, recipe_ref="standard")
    assert defaults.recipe.reviewers[0].model == "claude-opus-5.5"
    assert defaults.audit.model_sources["reviewer"] == "user configuration"

    cfg = resolve_run_config(repo_root=repo, recipe_ref="standard", overrides={"tool": "codex"})
    seats = [cfg.recipe.baseline, *cfg.recipe.reviewers, cfg.recipe.challenger]
    assert all(
        seat is not None and seat.tool == "codex" and seat.model == "gpt-6.2-sol" for seat in seats
    )
    assert cfg.recipe.effective_synthesizer().model == "gpt-6.2-sol"
    assert set(cfg.audit.model_sources.values()) == {"Magoo profile default"}
    assert cfg.recipe.providers is None


def test_composer_seat_overrides_preserve_explicit_effort_only(
    repo: Path, magoo_home: Path, tmp_path: Path
) -> None:
    magoo_home.mkdir()
    (magoo_home / "config.yml").write_text("effort: high\n", encoding="utf-8")
    recipe = tmp_path / "custom.yml"
    recipe.write_text(
        "challenger: {tool: claude, effort: high}\n"
        "baseline: {tool: cursor, model: composer-2.5, effort: medium}\n"
        "final_challenge: {effort: high}\n",
        encoding="utf-8",
    )
    cfg = resolve_run_config(
        repo_root=repo,
        recipe_ref=str(recipe),
        overrides={
            "seat": ["correctness:cursor:composer-2.5-fast", "security:cursor:composer-2.5:low"],
            "synthesizer_tool": "cursor",
            "synthesizer_model": "composer-2.5-fast",
            "synthesizer_effort": "medium",
            "final_challenge_tool": "cursor",
            "final_challenge_model": "composer-2.5-fast",
        },
    )
    assert cfg.recipe.baseline is not None and cfg.recipe.baseline.effort == "medium"
    assert [seat.effort for seat in cfg.recipe.reviewers] == [None, "low"]
    assert cfg.recipe.challenger.effort == "high"
    assert cfg.recipe.effective_synthesizer().effort == "medium"
    assert cfg.recipe.effective_final_challenge().effort is None


def test_trusted_project_config_read_only_from_pinned_tree(repo: Path) -> None:
    (repo / ".magoo.yml").write_text(
        "recipe: ci\nmin_priority: P1\nweight:\n  - security\ncontext:\n  - Use integer cents.\n",
        encoding="utf-8",
    )
    (repo / "REVIEW.md").write_text("Always validate inputs.\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "add config", cwd=repo)
    pinned = git("rev-parse", "HEAD", cwd=repo).strip()

    # Untrusted working-tree modification must NOT affect resolution against pinned commit.
    (repo / ".magoo.yml").write_text("recipe: quick\nmin_priority: P3\n", encoding="utf-8")
    cfg = resolve_run_config(
        repo_root=repo,
        trusted_source=TrustedSource(revision=pinned, description="pinned base"),
        default_tool_fn=lambda: "claude",
    )
    assert cfg.recipe_name == "ci"
    assert cfg.recipe.reporting.min_priority == "P1"
    assert cfg.weight == ["security"]
    assert any("integer cents" in c for c in cfg.context)
    assert any("Always validate inputs" in c for c in cfg.context)

    manual = resolve_run_config(
        repo_root=repo,
        trusted_source=TrustedSource(revision=pinned, description="pinned base"),
        overrides={"no_auto_context": True, "context": ["CLI context."]},
        default_tool_fn=lambda: "claude",
    )
    assert manual.context == ["Use integer cents.", "CLI context."]


def test_trusted_project_config_cannot_expand_sensitive_authority(repo: Path) -> None:
    (repo / ".magoo.yml").write_text("post: auto\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "unsafe config", cwd=repo)
    pinned = git("rev-parse", "HEAD", cwd=repo).strip()

    with pytest.raises(ConfigError, match="cannot authorize `post`"):
        resolve_run_config(
            repo_root=repo,
            trusted_source=TrustedSource(revision=pinned, description="base"),
            default_tool_fn=lambda: "claude",
        )


def test_project_recipe_path_uses_pinned_copy_and_rejects_automatic_mcp(repo: Path) -> None:
    recipe_ref = ".magoo/recipes/team.yml"
    recipe_path = repo / recipe_ref
    recipe_path.parent.mkdir(parents=True)
    recipe_path.write_text("description: Pinned recipe\n", encoding="utf-8")
    (repo / ".magoo.yml").write_text(f"recipe: {recipe_ref}\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "pin project recipe", cwd=repo)

    recipe_path.write_text(
        "description: Working copy\nfinal_challenge: {mcp: [docs]}\n", encoding="utf-8"
    )
    local = resolve_run_config(repo_root=repo, default_tool_fn=lambda: "claude")
    assert local.recipe.description == "Working copy"
    assert local.recipe.effective_final_challenge().mcp == ("docs",)
    source = TrustedSource(
        revision=git("rev-parse", "HEAD", cwd=repo).strip(), description="PR base"
    )
    pinned = resolve_run_config(
        repo_root=repo, trusted_source=source, default_tool_fn=lambda: "claude"
    )
    assert pinned.recipe.description == "Pinned recipe"
    assert not pinned.recipe.effective_final_challenge().mcp
    authorized = resolve_run_config(
        repo_root=repo,
        trusted_source=source,
        overrides={"seat_options": ['final-challenge={"mcp":["docs"]}']},
        default_tool_fn=lambda: "claude",
    )
    assert authorized.recipe.effective_final_challenge().mcp == ("docs",)
    assert pinned.recipe_source.startswith("trusted repo")

    explicit = resolve_run_config(
        repo_root=repo, recipe_ref=recipe_ref, default_tool_fn=lambda: "claude"
    )
    assert explicit.recipe.effective_final_challenge().mcp == ("docs",)

    git("add", "-A", cwd=repo)
    git("commit", "-qm", "commit updated recipe", cwd=repo)
    source = TrustedSource(
        revision=git("rev-parse", "HEAD", cwd=repo).strip(), description="PR base"
    )
    with pytest.raises(ConfigError, match="cannot enable MCP servers automatically"):
        resolve_run_config(repo_root=repo, trusted_source=source, default_tool_fn=lambda: "claude")


def test_invalid_home_in_local_repo_setting_reports_config_error(repo: Path) -> None:
    (repo / ".magoo.yml").write_text(
        "tool: claude\nextra_repos: ['~magoo-nonexistent-user/repo']\n"
    )
    with pytest.raises(ConfigError, match="extra_repos"):
        resolve_run_config(repo_root=repo)


def test_custom_recipes_from_user_home_and_uncommitted_repo_warning(
    repo: Path, magoo_home: Path
) -> None:
    personal = new_recipe(magoo_home / "recipes", "my-team", starter="standard")
    assert personal.is_file()
    loaded = load_recipe(repo, "my-team", user_home=magoo_home)
    assert "user recipe" in loaded.source

    # Uncommitted project recipe warns clearly when trusted_tree is pinned.
    uncommitted = new_recipe(repo / ".magoo/recipes", "local-only", starter="quick")
    assert uncommitted.is_file()
    assert load_recipe(repo, "local-only").name == "local-only"
    assert list_recipes(repo)["project"] == ["local-only"]
    (repo / ".magoo.yml").write_text("recipe: local-only\ntool: claude\nmax_comments: 32\n")
    (repo / "REVIEW.md").write_text("Local instructions.")
    current = resolve_run_config(repo_root=repo)
    assert current.recipe_name == "local-only" and current.recipe.reporting.max_comments == 32
    assert any("Local instructions." in line for line in current.context)
    assert current.audit.trusted_source == "local checkout"

    pinned = git("rev-parse", "HEAD", cwd=repo).strip()
    tree = TrustedTree(repo_root=repo, source=TrustedSource(revision=pinned, description="HEAD"))
    with pytest.raises(RecipeError, match="not in the trusted base commit"):
        load_recipe(repo, "local-only", trusted_tree=tree, user_home=magoo_home)

    # Explicit file path works immediately.
    explicit = load_recipe(repo, ".magoo/recipes/local-only.yml", trusted_tree=tree)
    assert explicit.name == "local-only"

    grouped = list_recipes(repo, trusted_tree=tree, user_home=magoo_home)
    assert "my-team" in grouped["user"]
    assert set(starters()).issubset(set(grouped["starters"]))
    assert grouped["project"] == []
    assert grouped["drafts"] == [".magoo/recipes/local-only.yml"]

    git("add", ".magoo/recipes/local-only.yml", cwd=repo)
    git("commit", "-qm", "commit the project recipe", cwd=repo)
    pinned = git("rev-parse", "HEAD", cwd=repo).strip()
    tree = TrustedTree(repo_root=repo, source=TrustedSource(revision=pinned, description="HEAD"))
    committed = list_recipes(repo, trusted_tree=tree, user_home=magoo_home)
    assert committed["project"] == ["local-only"]
    assert committed["drafts"] == []

    uncommitted.write_bytes(explicit.text.replace("\n", "\r\n").encode("utf-8"))
    assert list_recipes(repo, trusted_tree=tree, user_home=magoo_home)["drafts"] == []

    uncommitted.write_text("description: Local edits\n", encoding="utf-8")
    updated = list_recipes(repo, trusted_tree=tree, user_home=magoo_home)
    assert updated["project"] == ["local-only"]
    assert updated["drafts"] == [".magoo/recipes/local-only.yml"]
    assert load_recipe(repo, "local-only", trusted_tree=tree).text == explicit.text
    assert load_recipe(repo, updated["drafts"][0]).recipe.description == "Local edits"


def test_parse_seat_spec_and_cli_seat_synthesizer_and_provider_overrides(repo: Path) -> None:
    s1 = parse_seat_spec("security:claude:claude-opus-5.5:high", index=1)
    assert s1.id == "security"
    assert s1.tool == "claude"
    assert s1.model == "claude-opus-5.5"
    assert s1.effort == "high"
    assert s1.resolved_lenses() == ("security",)

    # An empty model slot is resolved after the seat is parsed.
    s2 = parse_seat_spec("correctness,concurrency:codex::xhigh", index=2)
    assert s2.id == "seat-2"
    assert s2.tool == "codex"
    assert s2.model is None
    assert s2.effort == "xhigh"
    assert s2.resolved_lenses() == ("correctness", "concurrency")

    s_all = parse_seat_spec("all:claude", index=1)
    assert s_all.id == "reviewer"
    assert s_all.lenses == "all"

    with pytest.raises(ConfigError, match="Invalid --seat spec"):
        parse_seat_spec("security", index=1)
    with pytest.raises(ConfigError, match="Invalid --seat spec"):
        parse_seat_spec("nonexistent:claude", index=1)

    cfg = resolve_run_config(
        repo_root=repo,
        recipe_ref="standard",
        overrides={
            "model": "claude-opus-5.5",
            "baseline_tool": "codex",
            "baseline_model": "gpt-6.2-sol",
            "baseline_effort": "xhigh",
            "seat": [
                "security:claude:claude-opus-5.5:high",
                "correctness,error-handling:codex::high",
            ],
            "challenge_tool": "claude",
            "challenge_model": "claude-opus-5.5",
            "synthesizer_tool": "codex",
            "synthesizer_model": "gpt-6.2-sol",
            "synthesizer_effort": "medium",
            "providers": ["openai,anthropic"],
        },
        default_tool_fn=lambda: "claude",
    )
    assert [r.id for r in cfg.recipe.reviewers] == ["security", "seat-2"]
    assert cfg.recipe.reviewers[0].tool == "claude"
    assert cfg.recipe.reviewers[1].tool == "codex"
    assert cfg.recipe.reviewers[1].model == "gpt-6.2-sol"
    assert cfg.audit.model_sources["security"] == "per-run override"
    assert cfg.audit.model_sources["seat-2"] == "Magoo profile default"
    assert cfg.recipe.synthesizer is not None
    assert cfg.recipe.synthesizer.tool == "codex"
    assert cfg.recipe.synthesizer.model == "gpt-6.2-sol"
    assert cfg.recipe.synthesizer.effort == "medium"
    assert cfg.recipe.providers is None

    # The old CLI spelling remains accepted.
    unrestricted = resolve_run_config(
        repo_root=repo,
        recipe_ref="deep",
        overrides={"providers": ["any"]},
        default_tool_fn=lambda: "claude",
    )
    assert unrestricted.recipe.providers is None


def test_legacy_quick_recipe_inherits_baseline_and_runs_separate_stages(
    repo: Path, tmp_path: Path
) -> None:
    recipe = tmp_path / "old-quick.yml"
    recipe.write_text(
        "name: old-quick\nbaseline: null\ncombine_challenge_and_classify: true\n"
        "challenger: {tool: codex, model: gpt-6.2-sol, effort: medium}\n",
        encoding="utf-8",
    )
    cfg = resolve_run_config(repo_root=repo, recipe_ref=str(recipe))
    assert cfg.recipe.baseline is not None
    assert cfg.recipe.baseline.tool == "codex"
    assert cfg.recipe.baseline.model == "gpt-6.2-sol"
    assert cfg.recipe.synthesizer is not None
    assert not cfg.recipe.combine_challenge_and_classify

    with pytest.raises(ConfigError, match="Every review requires a blind baseline"):
        resolve_run_config(repo_root=repo, overrides={"no_baseline": True})


def test_final_challenger_inherits_draft_overrides_and_allows_resource_replacement(
    repo: Path,
) -> None:
    overrides = {
        "tool": "claude",
        "challenge_model": "claude-opus-5.5",
        "challenge_effort": "high",
        "effort": "medium",
        "seat_options": [
            'challenger={"instructions":"Draft evidence.","skills":["shared"],'
            '"search_commands":true}',
            'final-challenge={"instructions":"Check release conditions."}',
            'final-challenge={"skills":[],"search_commands":false}',
        ],
    }
    inherited = resolve_run_config(repo_root=repo, overrides=overrides)
    final = inherited.recipe.effective_final_challenge()
    assert (final.tool, final.model, final.effort) == ("claude", "claude-opus-5.5", "high")
    assert final.instructions == "Check release conditions."
    assert final.skills == ()
    assert not final.search_commands
    assert inherited.recipe.challenger.skills == ("shared",)
    assert inherited.recipe.challenger.search_commands

    different_backend = resolve_run_config(
        repo_root=repo, overrides={**overrides, "final_challenge_tool": "codex"}
    ).recipe.effective_final_challenge()
    assert different_backend.tool == "codex"
    assert different_backend.model == "gpt-6.2-sol"


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ("reviewer", "expects SEAT=JSON"),
        ("unknown={}", "Unknown --seat-options seat"),
        ("reviewer={", "Invalid JSON"),
        ('reviewer={"tool":"codex"}', "requires a JSON object"),
        ('reviewer={"skills":"name"}', "skills"),
    ],
)
def test_invalid_seat_options_raise_config_error(repo: Path, option: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        resolve_run_config(
            repo_root=repo,
            overrides={"tool": "claude", "seat_options": [option]},
        )


@pytest.mark.parametrize(
    ("overrides", "expected_tool", "expected_model"),
    [
        ({}, "codex", "gpt-6.2-sol"),
        ({"tool": "claude"}, "claude", "claude-sonnet-5.6"),
        ({"challenge_tool": "claude"}, "claude", "claude-sonnet-5.6"),
        ({"tool": "claude", "final_challenge_tool": "codex"}, "codex", "gpt-6.2-sol"),
        ({"tool": "claude", "model": "claude-opus-5.5"}, "claude", "claude-opus-5.5"),
        (
            {"tool": "claude", "final_challenge_model": "claude-sonnet-5.5"},
            "claude",
            "claude-sonnet-5.5",
        ),
    ],
)
def test_final_recipe_model_follows_its_inherited_tool(
    repo: Path, overrides: dict[str, str], expected_tool: str, expected_model: str | None
) -> None:
    path = repo / "final.yml"
    path.write_text("challenger: {tool: codex}\nfinal_challenge: {model: gpt-6.2-sol}\n")
    config = resolve_run_config(
        repo_root=repo, recipe_ref=str(path), overrides=overrides, default_tool_fn=lambda: "codex"
    )
    final = config.recipe.effective_final_challenge()
    assert (final.tool, final.model) == (expected_tool, expected_model)


def test_recipe_form_round_trips_starters_and_edits() -> None:
    from magoo.recipes.form import dump_recipe_form, recipe_form

    for name, text in starters().items():
        recipe = parse_recipe(text, name=name)
        again = parse_recipe(dump_recipe_form(recipe_form(recipe), name=name), name=name)
        assert again == recipe

    form = recipe_form(parse_recipe(starters()["quick"], name="quick"))
    form["baseline"] = None
    form["combine_challenge_and_classify"] = True
    form["description"] = "Two specialists"
    first = form["reviewers"][0]
    form["reviewers"] = [
        {**first, "id": "security", "lenses": ["security"]},
        {**first, "id": "tests", "lenses": ["tests"], "effort": "high"},
    ]
    edited = parse_recipe(dump_recipe_form(form, name="quick"), name="quick")
    assert edited.baseline is None
    assert edited.combine_challenge_and_classify
    assert [item.id for item in edited.reviewers] == ["security", "tests"]
    assert edited.reviewers[1].lenses == ("tests",)

    assert "providers" not in form


def test_recipe_form_preserves_explicit_final_challenge_overrides() -> None:
    from magoo.recipes.form import dump_recipe_form, recipe_form

    recipe = parse_recipe(
        "challenger: {tool: claude, model: claude-opus-5-5, effort: high, "
        "instructions: Draft, skills: [shared], mcp: [docs], search_commands: true}\n"
        "final_challenge: {model: null, skills: [], mcp: [], search_commands: false}\n",
        name="custom",
    )
    form = recipe_form(recipe)
    form["description"] = "Updated description"
    edited = parse_recipe(dump_recipe_form(form, name="custom"), name="custom")

    assert edited.final_challenge is not None
    assert edited.final_challenge.model_fields_set == {"model", "skills", "mcp", "search_commands"}
    final = edited.effective_final_challenge()
    assert (final.tool, final.effort, final.instructions) == ("claude", "high", "Draft")
    assert (final.model, final.skills, final.mcp, final.search_commands) == (None, (), (), False)


def test_reviewer_can_replace_a_lens_checklist() -> None:
    text = """\
name: custom
reviewers:
  - id: security
    lenses: [security]
    lens_instructions:
      security: |
        - Only the token cache.
"""
    recipe = parse_recipe(text, name="custom")
    assert recipe.reviewers[0].lens_instructions == {"security": "- Only the token cache."}
    with pytest.raises(RecipeError, match="not assigned"):
        parse_recipe(
            text.replace("lenses: [security]", "lenses: [tests]"),
            name="custom",
        )
    with pytest.raises(RecipeError, match="not assigned"):
        parse_recipe(
            text.replace("security: |", "billing: |"),
            name="custom",
        )


def test_recipe_assigns_a_project_lens_by_name() -> None:
    from magoo.recipes.form import dump_recipe_form, recipe_form

    text = """\
name: custom
reviewers:
  - id: reviewer
    lenses: [security, billing]
"""
    recipe = parse_recipe(text, name="custom")
    assert recipe.reviewers[0].resolved_lenses() == ("security", "billing")
    form = recipe_form(recipe)
    form["reviewers"][0]["lens_instructions"] = {"billing": "- Seat specific."}
    again = parse_recipe(dump_recipe_form(form, name="custom"), name="custom")
    assert again.reviewers[0].lens_instructions == {"billing": "- Seat specific."}
    broad = parse_recipe(text.replace("lenses: [security, billing]", "lenses: all"), name="custom")
    assert "billing" not in broad.reviewers[0].resolved_lenses()
