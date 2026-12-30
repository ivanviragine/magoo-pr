"""Tests for provider route resolution, preflight planning, and ``magoo check``."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest
from crossby import api
from crossby.api import (
    AIToolID,
    CliProvenance,
    PreflightReport,
    Restriction,
    RestrictionChannel,
    RestrictionState,
)
from tests.conftest import git
from typer.main import get_command
from typer.testing import CliRunner

from magoo import store
from magoo.cli.main import app
from magoo.engine import pipeline, routes
from magoo.engine import plan as plan_mod
from magoo.engine.workspaces import owned_seat_workspace
from magoo.recipes.loader import resolve_run_config
from magoo.targets import branch as branch_target
from magoo.targets import local as local_target
from magoo.targets import pr as pr_target


def fake_preflight(request: api.AskRequest, **_kwargs: object) -> PreflightReport:
    return PreflightReport(
        provenance=CliProvenance(tool=request.backend.tool, installed_version="9.9.9"),
        restrictions=(
            Restriction(channel=RestrictionChannel.FILE_EDITS, state=RestrictionState.ENFORCED),
            Restriction(channel=RestrictionChannel.SHELL_WRITES, state=RestrictionState.ENFORCED),
        ),
        unmet=(),
    )


@pytest.mark.parametrize(
    ("diff", "override", "recipe_file", "expected"),
    [
        ("", None, False, 900),
        ("a", None, False, 901),
        ("é" * 512, None, False, 912),
        ("a" * (100 * 1024), None, False, 2100),
        ("a" * (1024 * 1024), None, False, 5400),
        ("a" * (1024 * 1024), 7200, False, 7200),
        ("a" * (1024 * 1024), None, True, 1200),
    ],
    ids=["empty", "round-up", "utf8", "large", "ceiling", "explicit", "recipe-file"],
)
def test_diff_sized_timeout_uses_resolved_bytes_and_preserves_fixed_settings(
    repo_with_branch: Path,
    magoo_home: Path,
    tmp_path: Path,
    diff: str,
    override: int | None,
    recipe_file: bool,
    expected: int,
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    target.diff = diff
    recipe_ref = "standard"
    if recipe_file:
        custom = tmp_path / "standard.yml"
        custom.write_text("turn_timeout: 20m\n", encoding="utf-8")
        recipe_ref = str(custom)
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref=recipe_ref,
        overrides={"tool": "codex", "timeout": override},
    )
    timeouts: list[float] = []

    def preflight(request: api.AskRequest) -> PreflightReport:
        timeouts.append(request.timeout_seconds)
        return fake_preflight(request)

    plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=preflight,
        env={},
        home=tmp_path,
    )
    assert not plan.refusals
    assert timeouts == [expected] * len(plan.seats)
    assert plan.turn_timeout == expected
    automatic = override is None and not recipe_file
    assert plan.auto_turn_timeout is automatic
    assert f"turn timeout {expected}s{' automatic' if automatic else ''})" in (
        plan_mod.render_plan(plan)
    )


def test_routes_detect_native_and_gateway_companies(tmp_path: Path) -> None:
    r_claude = routes.route(
        AIToolID.CLAUDE, "claude-opus-5.6", project=tmp_path, env={}, home=tmp_path
    )
    assert r_claude.family == "anthropic"
    assert r_claude.companies == ("anthropic",)

    r_bedrock = routes.route(
        AIToolID.CLAUDE,
        "claude-opus-5.6",
        project=tmp_path,
        env={"CLAUDE_CODE_USE_BEDROCK": "1"},
        home=tmp_path,
    )
    assert r_bedrock.companies == ("amazon", "anthropic")

    r_agy = routes.route(
        AIToolID.ANTIGRAVITY_CLI, "gemini-4-neon", project=tmp_path, env={}, home=tmp_path
    )
    assert r_agy.companies == ("google",)

    r_codex = routes.route(AIToolID.CODEX, "gpt-6.2-sol", project=tmp_path, env={}, home=tmp_path)
    assert r_codex.companies == ("openai",)

    r_muse = routes.route(
        AIToolID.OPENCODE, "opencode/muse-ember-1.1", project=tmp_path, env={}, home=tmp_path
    )
    assert r_muse.companies == ("opencode", "meta")
    assert routes.family_of("muse-emberly") is None

    with pytest.raises(routes.RouteError, match="explicit provider/model"):
        routes.route(AIToolID.OPENCODE, None, project=tmp_path, env={}, home=tmp_path)
    with pytest.raises(routes.RouteError, match="cannot tell which company's model"):
        routes.route(AIToolID.CURSOR, "unknown-model", project=tmp_path, env={}, home=tmp_path)


def test_plan_keeps_cursor_and_grok_seats_on_distinct_routes(
    repo_with_branch: Path, tmp_path: Path
) -> None:
    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    config = resolve_run_config(
        repo_root=root,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={
            "tool": "cursor",
            "model": "composer-2.5",
            "synthesizer_tool": "grok",
            "synthesizer_model": "grok-4.7",
            "synthesizer_effort": "high",
            "providers": ["cursor", "xai"],
        },
    )
    plan, _ = plan_mod.build_plan(
        repo_root=root,
        target=target,
        config=config,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    assert not plan.refusals
    assert set(plan.companies) == {"cursor", "xai"}
    assert plan.seat("reviewer").companies == ["cursor"]
    synthesizer = plan.seat("synthesizer")
    assert (synthesizer.tool, synthesizer.model, synthesizer.effort) == ("grok", "grok-4.7", "high")
    assert synthesizer.companies == ["xai"]
    assert (
        routes.route(AIToolID.GROK, "composer-2.5", project=None, env={}, home=tmp_path).family
        == "xai"
    )
    with pytest.raises(routes.RouteError, match=r"outside x\.ai"):
        routes.route(
            AIToolID.GROK,
            "grok-4.7",
            project=None,
            env={"GROK_MODELS_BASE_URL": "https://proxy.example.org"},
            home=tmp_path,
        )


@pytest.mark.parametrize(
    ("tool", "hook_file"),
    [(AIToolID.CURSOR, ".cursor/hooks.json"), (AIToolID.GROK, ".grok/hooks/project.json")],
)
def test_review_requires_hook_block_for_projects_with_hooks(
    tool: AIToolID, hook_file: str, tmp_path: Path
) -> None:
    hooks = tmp_path / hook_file
    hooks.parent.mkdir(parents=True)
    assert (
        plan_mod.review_restrictions(tool, baseline=False, project=tmp_path) == plan_mod.READ_ONLY
    )
    hooks.write_text('{"hooks":{"preToolUse":[{"command":"true"}]}}', encoding="utf-8")
    required = plan_mod.review_restrictions(tool, baseline=False, project=tmp_path)
    assert required == plan_mod.READ_ONLY | {RestrictionChannel.HOOKS}


@pytest.mark.parametrize("model", ["composer-2.5", "composer-2.5-fast"])
def test_cursor_composer_plan_uses_cursor_and_model_default_effort(
    repo_with_branch: Path, tmp_path: Path, model: str
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "cursor", "model": model, "providers": ["cursor"]},
    )

    def preflight(request: api.AskRequest) -> PreflightReport:
        assert request.backend.tool == AIToolID.CURSOR
        assert request.backend.model == model
        assert request.backend.effort is None
        return fake_preflight(request)

    plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=preflight,
        env={},
        home=tmp_path,
    )
    assert not plan.refusals
    assert plan.companies == ["cursor"]
    assert all(seat.family == "cursor" and seat.effort is None for seat in plan.seats)
    assert f"{model} (model default effort)" in plan_mod.render_plan(plan)

    disallowed = config.model_copy(
        update={"recipe": config.recipe.model_copy(update={"providers": ("openai",)})}
    )
    refused, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=disallowed,
        preflight=preflight,
        env={},
        home=tmp_path,
    )
    assert not refused.refusals
    assert refused.companies == ["cursor"]


@pytest.mark.parametrize(
    ("tool", "model", "expected_effort"),
    [
        ("cursor", "private/unknown", None),
        ("cursor", "auto", None),
        ("cursor", "gemini-3.1-pro", None),
        ("cursor", "gpt-5.3-codex", "medium"),
        ("antigravity-cli", "gemini-4-neon-low", None),
        ("antigravity-cli", "gemini-4-neon", "medium"),
        ("copilot", "gpt-6.2-sol", None),
    ],
)
def test_quick_plan_resolves_inherited_effort(
    repo_with_branch: Path, tmp_path: Path, tool: str, model: str, expected_effort: str | None
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": tool, "model": model},
    )

    def preflight(request: api.AskRequest) -> PreflightReport:
        assert request.backend.effort == expected_effort
        return fake_preflight(request)

    plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=preflight,
        env={},
        home=tmp_path,
    )
    assert all(seat.effort == expected_effort for seat in plan.seats)
    assert not plan.refusals
    if model == "auto":
        assert all(seat.family is None and not seat.companies for seat in plan.seats)
        assert "Companies on route: unknown" in plan_mod.render_plan(plan)


@pytest.mark.parametrize(
    ("tool", "model", "available_levels"),
    [
        ("cursor", "composer-2.5", ""),
        ("cursor", "composer-2.5-fast", ""),
        ("antigravity-cli", "gemini-4-neon-low", "Available levels: low."),
        ("copilot", "gpt-6.2-sol", ""),
    ],
)
def test_plan_explains_unsupported_explicit_effort(
    repo_with_branch: Path, tmp_path: Path, tool: str, model: str, available_levels: str
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": tool, "model": model, "effort": "high"},
    )
    plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    assert all(seat.effort == "high" for seat in plan.seats)
    assert len(plan.refusals) == len(plan.seats)
    assert all(model in reason and "Omit the effort override" in reason for reason in plan.refusals)
    if available_levels:
        assert all(available_levels in reason for reason in plan.refusals)


@pytest.mark.parametrize(("tool", "model"), [("claude", "opus"), ("opencode", "company/alias")])
def test_unlisted_alias_reaches_preflight_and_launch(
    repo_with_branch: Path, tmp_path: Path, tool: str, model: str
) -> None:
    from threading import Event

    from tests.test_pipeline_and_receipts import _ok_result, _reviewer_payload

    from magoo.engine.runner import TurnRunner
    from magoo.method.lenses import LENSES
    from magoo.method.schemas import ReviewerOutput

    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": tool, "model": model, "effort": "high"},
    )

    def check(request: api.AskRequest) -> PreflightReport:
        assert request.backend.model == model
        assert request.backend.effort == api.EffortLevel.HIGH
        return fake_preflight(request)

    plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=check,
        env={},
        home=tmp_path,
    )
    assert not plan.refusals
    if tool == "opencode":
        assert not plan.companies and all(s.family is None for s in plan.seats)

    def ask(request: api.AskRequest, **_kwargs: object) -> api.AskResult:
        check(request)
        return _ok_result(request, _reviewer_payload(list(LENSES)))

    runner = TurnRunner(
        log=store.EventLog(tmp_path / "events", "1"), ask_fn=ask, cancel=Event(), turn_timeout=30
    )
    result = runner.run_turn(
        seat=plan.seat("reviewer"),
        phase="reviewer",
        prompt="Review",
        workspace=api.ProjectWorkspace(path=tmp_path),
        model_cls=ReviewerOutput,
    )
    assert result.parsed is not None


def test_cursor_catalog_lists_only_exact_model_efforts() -> None:
    from magoo.engine import catalog

    cursor = next(tool for tool in catalog.tools() if tool["id"] == "cursor")
    models = {model["id"]: model for model in cursor["models"]}
    assert models["composer-2.5"]["efforts"] == []
    assert models["composer-2.5-fast"]["efforts"] == []
    assert "high" in models["gpt-5.3-codex"]["efforts"]
    assert "max" not in models["gpt-5.3-codex"]["efforts"]
    assert "max" in cursor["efforts"]


def test_quick_plan_and_explain_show_pinned_models(
    repo_with_branch: Path,
    magoo_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def check_backend(request: api.AskRequest, **kwargs: object) -> PreflightReport:
        assert request.backend.model in {"gpt-6.2-sol", "claude-sonnet-5.6"}
        return fake_preflight(request, **kwargs)

    def build_with_fake_preflight(**kwargs: object) -> tuple[plan_mod.Plan, plan_mod.PlanInputs]:
        return real_build_plan(preflight=check_backend, env={}, home=tmp_path, **kwargs)

    real_build_plan = plan_mod.build_plan
    monkeypatch.setattr(plan_mod, "build_plan", build_with_fake_preflight)
    root = ["-C", str(repo_with_branch), "-r", "quick", "--tool", "codex"]
    runner = CliRunner()
    check = runner.invoke(app, ["check", "branch", "feature", *root, "--json"])
    assert check.exit_code == 0, check.output
    seats = json.loads(check.stdout)["seats"]
    assert len(seats) == 5
    assert {seat["model"] for seat in seats} == {"gpt-6.2-sol"}
    assert {seat["model_source"] for seat in seats} == {"Magoo profile default"}

    explain = runner.invoke(app, ["explain", *root, "--baseline-model", "gpt-6.2-astra"])
    assert explain.exit_code == 0, explain.output
    assert "gpt-6.2-astra [per-run override]" in explain.output
    assert "gpt-6.2-sol [Magoo profile default]" in explain.output

    incompatible = runner.invoke(
        app, ["check", "branch", "feature", *root, "--model", "claude-sonnet-5.6", "--json"]
    )
    assert incompatible.exit_code == 0, incompatible.output
    for seat in json.loads(incompatible.stdout)["seats"]:
        assert seat["model"] == "claude-sonnet-5.6"
        assert not seat["companies"] and "unknown" in seat["route_notice"]

    missing = runner.invoke(app, ["explain", *root[:-1], "opencode"])
    assert missing.exit_code != 0
    assert "Choose an explicit model for this seat or another tool" in missing.output


def test_build_plan_computes_deterministic_id_and_ignores_legacy_providers(
    repo_with_branch: Path, tmp_path: Path
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    cfg = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="deep",
        default_tool_fn=lambda: "claude",
    )
    p1, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=cfg,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    p2, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=cfg,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    assert not p1.refusals
    assert p1.plan_id == p2.plan_id
    assert len(p1.seats) == 8  # baseline + 4 reviewers + draft/final challengers + synthesizer
    assert p1.max_sessions == len(p1.seats) * plan_mod.ATTEMPTS_PER_TURN
    final_seat = p1.final_challenge_seat()
    assert final_seat.id == "final-challenge"
    assert final_seat.model == p1.seat("challenger").model
    assert set(p1.companies) == {"anthropic", "google", "openai"}

    # Old company lists do not change the selected seats.
    restricted_cfg = cfg.model_copy(
        update={"recipe": cfg.recipe.model_copy(update={"providers": ("anthropic",)})}
    )
    p3, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=restricted_cfg,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    assert not p3.refusals
    assert p3.provider_overrides == {}
    assert p3.companies == p1.companies

    legacy = {**p1.dump(), "providers": ["google"], "provider_overrides": {"baseline": []}}
    restored = plan_mod.Plan.model_validate(legacy)
    assert restored.dump() == legacy
    assert plan_mod._hash_plan(restored) != p1.plan_id


def test_plan_binds_prompt_inputs_and_mcp_without_persisting_credentials(
    repo_with_branch: Path, tmp_path: Path
) -> None:
    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    recipe = tmp_path / "custom.yml"
    recipe.write_text("challenger: {tool: claude, mcp: [docs]}\n", encoding="utf-8")
    catalog = root / ".mcp.json"
    catalog.write_text(
        '{"mcpServers":{"docs":{"command":"docs-helper","env":{"TOKEN":"local-secret"}}}}',
        encoding="utf-8",
    )
    config = resolve_run_config(
        repo_root=root, recipe_ref=str(recipe), default_tool_fn=lambda: "claude"
    )
    opts = {
        "repo_root": root,
        "target": target,
        "preflight": fake_preflight,
        "env": {},
        "home": tmp_path,
    }
    plan, inputs = plan_mod.build_plan(config=config, **opts)
    changed, _ = plan_mod.build_plan(config=config.model_copy(update={"context": ["more"]}), **opts)
    assert plan.plan_id != changed.plan_id
    assert "local-secret" not in json.dumps(plan.dump()) + inputs.model_dump_json()

    saved = plan_mod.PlanInputs.model_validate_json(inputs.model_dump_json())
    plan_mod.restore_mcp_definitions(plan, saved, root)
    assert saved.mcp_defs["challenger"]["docs"]["env"]["TOKEN"] == "local-secret"

    catalog.write_text('{"mcpServers":{"docs":{"command":"other-helper"}}}', encoding="utf-8")
    with pytest.raises(plan_mod.PlanError, match="changed or was not pinned"):
        plan_mod.restore_mcp_definitions(plan, saved, root)


def test_identical_branch_patch_needs_new_approval_after_revision_changes(
    repo_with_branch: Path, tmp_path: Path
) -> None:
    root = repo_with_branch

    def preview() -> plan_mod.Plan:
        target = branch_target.resolve(root, "feature")
        config = resolve_run_config(
            repo_root=root,
            trusted_source=target.trusted_source,
            recipe_ref="quick",
            overrides={"tool": "claude"},
        )
        plan, _ = plan_mod.build_plan(
            repo_root=root,
            target=target,
            config=config,
            preflight=fake_preflight,
            env={},
            home=tmp_path,
        )
        return plan

    original = preview()
    (root / "callers.py").write_text("# New surrounding code\n", encoding="utf-8")
    git("add", "callers.py", cwd=root)
    git("commit", "-qm", "Extend the base", cwd=root)
    advanced_base = preview()
    git("rebase", "main", "feature", cwd=root)
    rebased = preview()

    assert (
        original.target.diff_sha256
        == advanced_base.target.diff_sha256
        == rebased.target.diff_sha256
    )
    assert original.target.checkout_revision == advanced_base.target.checkout_revision
    assert original.target.base_revision != advanced_base.target.base_revision
    assert advanced_base.target.base_revision == rebased.target.base_revision
    assert advanced_base.target.checkout_revision != rebased.target.checkout_revision
    assert len({original.plan_id, advanced_base.plan_id, rebased.plan_id}) == 3


def test_plan_approval_includes_untracked_binary_contents_and_mode(
    repo: Path, tmp_path: Path
) -> None:
    binary = repo / "diagram.png"
    binary.write_bytes(b"\xff original")

    def preview() -> tuple[plan_mod.Plan, dict[str, object], str]:
        target = local_target.resolve(repo)
        config = resolve_run_config(
            repo_root=repo,
            trusted_source=target.trusted_source,
            recipe_ref="quick",
            overrides={"tool": "claude"},
        )
        plan, _ = plan_mod.build_plan(
            repo_root=repo,
            target=target,
            config=config,
            preflight=fake_preflight,
            env={},
            home=tmp_path,
        )
        return plan, plan_mod.capture_target_material(target), target.diff

    original, original_material, original_diff = preview()
    binary.write_bytes(b"\xfe modified")
    changed, changed_material, changed_diff = preview()
    binary.chmod(0o755)
    mode_changed, _, mode_changed_diff = preview()

    assert original_diff == changed_diff == mode_changed_diff
    assert len({original.plan_id, changed.plan_id, mode_changed.plan_id}) == 3
    plan_mod.verify_target_material(original, original_material, original_diff)
    with pytest.raises(plan_mod.PlanError, match="differs from the approved plan"):
        plan_mod.verify_target_material(original, changed_material, changed_diff)


@pytest.mark.parametrize("trusted", [False, True])
def test_skill_resources_preserve_bytes_and_execute_bits_in_the_provisioned_workspace(
    repo: Path, tmp_path: Path, trusted: bool
) -> None:
    folder = repo / "focus"
    (folder / "assets").mkdir(parents=True)
    (folder / "SKILL.md").write_text("# Focus\n", encoding="utf-8")
    original = b"\x89PNG\r\n\x1a\n\x00\xff"
    resource = folder / "assets/diagram.png"
    resource.write_bytes(original)
    script = folder / "check.sh"
    script.write_bytes(b"#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    recipe = repo / ".magoo/recipes/team.yml"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(
        "baseline: null\nchallenger: {tool: claude, skills: [focus]}\n", encoding="utf-8"
    )
    if trusted:
        git("add", "--", ".magoo", "focus", cwd=repo)
        git("update-index", "--chmod=+x", "focus/check.sh", cwd=repo)
        git("commit", "-qm", "Pin review skill", cwd=repo)
        resource.write_bytes(b"different working copy")
        script.chmod(0o644)

    target = local_target.resolve(repo)
    config = resolve_run_config(
        repo_root=repo,
        trusted_source=target.trusted_source,
        recipe_ref="team" if trusted else str(recipe),
        default_tool_fn=lambda: "claude",
    )
    plan, inputs = plan_mod.build_plan(
        repo_root=repo,
        target=target,
        config=config,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    saved = plan_mod.PlanInputs.model_validate_json(inputs.model_dump_json())
    assert not plan.refusals
    with owned_seat_workspace(
        seat_id="challenger", checkout=repo, tool=AIToolID.CLAUDE, inputs=saved
    ) as workspace:
        installed = workspace.path / workspace.layout.skills / "focus"
        assert (installed / "assets/diagram.png").read_bytes() == original
        assert (installed / "check.sh").stat().st_mode & 0o111 == 0o111
        assert (installed / "assets/diagram.png").stat().st_mode & 0o111 == 0
    assert not workspace.path.exists()


def test_owned_workspace_plan_reports_project_route_change(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    project = repo_with_branch / ".claude"
    project.mkdir()
    (project / "settings.json").write_text(
        '{"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}', encoding="utf-8"
    )
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        overrides={"tool": "claude"},
    )
    plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=fake_preflight,
        env={},
        home=tmp_path,
    )
    assert not plan.refusals
    assert plan.companies == ["anthropic"]
    assert "Local project settings would route through Amazon, Anthropic" in plan_mod.render_plan(
        plan
    )


def test_cli_check_records_shown_plan_and_outputs_json(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "preflight", fake_preflight)
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "check",
            "branch",
            "feature",
            "-C",
            str(repo_with_branch),
            "-r",
            "standard",
            "--tool",
            "claude",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["recipe"] == "standard"
    assert store.was_shown(repo_with_branch, data["plan_id"])
    assert "--plan" in data["run_command"]
    assert "--tool claude" in data["run_command"]


def test_cli_check_run_command_preserves_all_flags_and_matches_plan_id(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "preflight", fake_preflight)
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "check",
            "branch",
            "feature",
            "-C",
            str(repo_with_branch),
            "-r",
            "standard",
            "--baseline-tool",
            "codex",
            "--baseline-model",
            "gpt-6.2-sol",
            "--seat",
            "security:claude:claude-opus-5.6:high",
            "--seat",
            "correctness,concurrency:codex:gpt-6.2-sol:xhigh",
            "--challenge-tool",
            "claude",
            "--synthesizer-tool",
            "claude",
            "--final-challenge-tool",
            "codex",
            "--final-challenge-model",
            "gpt-6.2-sol",
            "--final-challenge-effort",
            "high",
            "--seat-options",
            'final-challenge={"instructions":"Check quoted cases."}',
            "--no-auto-context",
            "--rigor",
            "strict",
            "--providers",
            "openai,anthropic",
            "--min-priority",
            "P1",
            "--confidence",
            "80",
            "--instruction",
            "check error paths",
            "--post",
            "never",
            "--max-comments",
            "3",
            "--keep-worktree",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["post"] == "never"
    assert data["keep_worktree"] is True
    assert data["reporting"]["max_comments"] == 3
    final = next(seat for seat in data["seats"] if seat["id"] == "final-challenge")
    assert (final["tool"], final["model"], final["effort"]) == ("codex", "gpt-6.2-sol", "high")
    assert final["companies"] == ["openai"]
    assert data["provider_overrides"] == {}
    assert res.stderr.count("Legacy providers setting ignored") == 1
    assert "--providers" not in data["run_command"]
    run_cmd = data["run_command"]
    tokens = shlex.split(run_cmd)
    assert tokens[0] == "magoo"
    assert "--plan" in tokens and "--no-auto-context" in tokens
    opts_idx = tokens.index("--seat-options")
    assert json.loads(tokens[opts_idx + 1].split("=", 1)[1]) == {
        "instructions": "Check quoted cases."
    }
    plan_idx = tokens.index("--plan")
    assert tokens[plan_idx + 1] == data["plan_id"]

    # Re-running `magoo check` with the exact emitted tokens (minus --plan) must produce
    # the identical plan_id!
    recheck_args = ["check", *tokens[1:plan_idx], "--json"]
    res2 = runner.invoke(app, recheck_args)
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(res2.stdout)
    assert data2["plan_id"] == data["plan_id"]


def test_check_and_review_share_the_canonical_pr_link(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = repo_with_branch
    canonical_url = "https://github.com/acme/demo/pull/42"
    seen: list[str | int] = []

    def fetch_metadata(repo_root: Path, number: str | int) -> pr_target.PullRequest:
        assert repo_root == root
        seen.append(number)
        return pr_target.PullRequest(
            number=42,
            title="Add div",
            body="",
            base_ref="main",
            head_ref="feature",
            head_sha=git("rev-parse", "feature", cwd=root).strip(),
            base_sha=git("rev-parse", "main", cwd=root).strip(),
            base_nwo="acme/demo",
        )

    monkeypatch.setattr(api, "preflight", fake_preflight)
    monkeypatch.setattr(pr_target, "fetch_metadata", fetch_metadata)
    runner = CliRunner()
    preview = runner.invoke(
        app,
        [
            "check",
            "pr",
            f"{canonical_url}/files#diff-abc",
            "-C",
            str(root),
            "--tool",
            "claude",
            "--json",
        ],
    )
    assert preview.exit_code == 0, preview.output
    planned = json.loads(preview.stdout)
    assert planned["target"]["pull_request"]["number"] == 42
    command = shlex.split(planned["run_command"])[1:]
    assert command[:2] == ["pr", canonical_url]

    def stop_before_model(*, plan: plan_mod.Plan, **_kwargs: object) -> None:
        assert plan.plan_id == planned["plan_id"]
        raise plan_mod.PlanError("Approved PR link reached execution.")

    monkeypatch.setattr(pipeline, "prepare_run", stop_before_model)
    run = runner.invoke(app, command)
    assert run.exit_code == 3
    assert "Approved PR link reached execution." in run.output
    assert seen == [canonical_url, canonical_url]


def test_check_pr_and_pr_plan_ignore_ci_fetched_at_but_reject_ci_changes(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.targets.ci import CICheckRecord, CISnapshot

    root = repo_with_branch
    head_sha = git("rev-parse", "feature", cwd=root).strip()
    base_sha = git("rev-parse", "main", cwd=root).strip()
    snapshots = iter(
        [
            CISnapshot(
                reviewed_commit_sha=head_sha,
                status="passing",
                fetched_at="2026-12-02T10:00:00Z",
                checks=[
                    CICheckRecord(
                        name="CI/test",
                        source="check_run",
                        commit_sha=head_sha,
                        status="passing",
                        raw_status="completed",
                        conclusion="success",
                    )
                ],
            ),
            CISnapshot(
                reviewed_commit_sha=head_sha,
                status="passing",
                fetched_at="2026-12-02T10:05:30Z",
                checks=[
                    CICheckRecord(
                        name="CI/test",
                        source="check_run",
                        commit_sha=head_sha,
                        status="passing",
                        raw_status="completed",
                        conclusion="success",
                    )
                ],
            ),
            CISnapshot(
                reviewed_commit_sha=head_sha,
                status="failing",
                fetched_at="2026-12-02T10:06:00Z",
                checks=[
                    CICheckRecord(
                        name="CI/test",
                        source="check_run",
                        commit_sha=head_sha,
                        status="failing",
                        raw_status="completed",
                        conclusion="failure",
                    )
                ],
            ),
        ]
    )

    def fetch_metadata(repo_root: Path, number: str | int) -> pr_target.PullRequest:
        assert repo_root == root
        return pr_target.PullRequest(
            number=42,
            title="Add div",
            body="",
            base_ref="main",
            head_ref="feature",
            head_sha=head_sha,
            base_sha=base_sha,
            base_nwo="acme/demo",
            ci_snapshot=next(snapshots),
        )

    monkeypatch.setattr(api, "preflight", fake_preflight)
    monkeypatch.setattr(pr_target, "fetch_metadata", fetch_metadata)
    runner = CliRunner()
    preview = runner.invoke(
        app,
        ["check", "pr", "42", "-C", str(root), "--tool", "claude", "--json"],
    )
    assert preview.exit_code == 0, preview.output
    planned = json.loads(preview.stdout)
    command = shlex.split(planned["run_command"])[1:]

    def stop_before_model(*, plan: plan_mod.Plan, target: object, **_kwargs: object) -> None:
        assert plan.plan_id == planned["plan_id"]
        material = plan_mod.capture_target_material(target)  # type: ignore[arg-type]
        assert material["ci_snapshot"]["fetched_at"] == "2026-12-02T10:05:30Z"
        raise plan_mod.PlanError("Approved PR reached execution despite newer fetched_at.")

    monkeypatch.setattr(pipeline, "prepare_run", stop_before_model)
    run_same_ci = runner.invoke(app, command)
    assert run_same_ci.exit_code == 3, run_same_ci.output
    assert "Approved PR reached execution despite newer fetched_at." in run_same_ci.output

    run_changed_ci = runner.invoke(app, command)
    assert run_changed_ci.exit_code == 2, run_changed_ci.output
    assert "Plan changed since `magoo check`" in run_changed_ci.output


@pytest.mark.parametrize("target", ["branch", "local", "pr", "stash"])
def test_check_and_review_accept_the_same_options(target: str) -> None:
    group = get_command(app)
    review = group.commands[target]
    check = group.commands["check"].commands[target]
    review_options = {option for param in review.params for option in param.opts}
    check_options = {option for param in check.params for option in param.opts}

    assert review_options - {"--plan"} == check_options


def test_approved_plan_allows_json_and_rejects_delivery_or_retention_changes(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "preflight", fake_preflight)
    runner = CliRunner()
    args = ["branch", "feature", "-C", str(repo_with_branch), "--tool", "claude", "-r", "quick"]
    preview = runner.invoke(app, ["check", *args, "--json"])
    assert preview.exit_code == 0, preview.output
    plan = json.loads(preview.stdout)
    command = shlex.split(plan["run_command"])[1:]
    calls: list[plan_mod.Plan] = []

    def stop_before_model(*, plan: plan_mod.Plan, **_kwargs: object) -> None:
        calls.append(plan)
        raise plan_mod.PlanError("approved plan reached execution")

    monkeypatch.setattr(pipeline, "prepare_run", stop_before_model)
    for extra in (["--post", "auto"], ["--keep-worktree"], ["--max-comments", "2"]):
        altered = runner.invoke(app, [*command, *extra, "--json"])
        assert altered.exit_code == 2, altered.output
        assert "Plan changed since" in altered.output
    assert not calls

    approved = runner.invoke(app, [*command, "--json"])
    assert approved.exit_code == 3
    assert "approved plan reached execution" in approved.output
    assert len(calls) == 1
    assert calls[0].plan_id == plan["plan_id"]


def test_require_baseline_isolation_preflight_allows_enforced_and_refuses_unverified(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")

    def preflight_with_capability(
        request: api.AskRequest, *, enforces_outside_reads: bool
    ) -> api.PreflightReport:
        restrictions = [
            Restriction(channel=RestrictionChannel.FILE_EDITS, state=RestrictionState.ENFORCED),
            Restriction(channel=RestrictionChannel.SHELL_WRITES, state=RestrictionState.ENFORCED),
        ]
        unmet: list[Restriction] = []
        if RestrictionChannel.READS_OUTSIDE_WORKSPACE in request.require_blocked:
            if enforces_outside_reads:
                restrictions.append(
                    Restriction(
                        channel=RestrictionChannel.READS_OUTSIDE_WORKSPACE,
                        state=RestrictionState.ENFORCED,
                    )
                )
            else:
                unmet.append(
                    Restriction(
                        channel=RestrictionChannel.READS_OUTSIDE_WORKSPACE,
                        state=RestrictionState.NOT_ENFORCED,
                        mechanism="sandbox does not restrict reads",
                    )
                )
        return api.PreflightReport(
            provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
            restrictions=tuple(restrictions),
            unmet=tuple(unmet),
        )

    # Default policy allows unverified Codex baseline and renders its effective restriction.
    default_cfg = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "codex"},
    )
    default_plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=default_cfg,
        preflight=lambda req: preflight_with_capability(req, enforces_outside_reads=False),
        env={},
        home=tmp_path,
    )
    assert default_plan.refusals == []
    assert default_plan.require_baseline_isolation is False
    rendered_default = plan_mod.render_plan(default_plan)
    assert "reads_outside_workspace: unverified" in rendered_default

    # Strict baseline isolation policy refuses an unverified backend at preflight.
    strict_cfg = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "codex", "require_baseline_isolation": True},
    )
    refused_plan, _ = plan_mod.build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=strict_cfg,
        preflight=lambda req: preflight_with_capability(req, enforces_outside_reads=False),
        env={},
        home=tmp_path,
    )
    assert refused_plan.require_baseline_isolation is True
    assert any("cannot verify outside-workspace read isolation" in r for r in refused_plan.refusals)

    # Enforced backend passes preflight and `magoo check` reproduces `--require-baseline-isolation`.
    monkeypatch.setattr(
        api,
        "preflight",
        lambda req: preflight_with_capability(req, enforces_outside_reads=True),
    )
    cli = CliRunner().invoke(
        app,
        [
            "check",
            "branch",
            "feature",
            "-C",
            str(repo_with_branch),
            "--tool",
            "codex",
            "--require-baseline-isolation",
            "--json",
        ],
    )
    assert cli.exit_code == 0, cli.output
    planned = json.loads(cli.stdout)
    assert planned["require_baseline_isolation"] is True
    assert "--require-baseline-isolation" in planned["run_command"]
    baseline_seat = next(s for s in planned["seats"] if s["stage"] == "baseline")
    assert baseline_seat["restrictions"]["reads_outside_workspace"] == "enforced"
