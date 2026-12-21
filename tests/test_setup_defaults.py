"""Exercise discovery, editing, and review preflight with saved starter choices."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from crossby import api
from crossby.ui import prompts
from tests.conftest import git
from typer.testing import CliRunner

from magoo.cli import setup_defaults
from magoo.cli.main import app
from magoo.engine import catalog, plan
from magoo.recipes import loader, starter_defaults
from magoo.targets import branch, local


@pytest.fixture
def cursor_only(monkeypatch: pytest.MonkeyPatch) -> list[api.AskRequest]:
    monkeypatch.setattr(
        catalog,
        "installed_tools",
        lambda: [
            {
                "id": "cursor",
                "name": "Cursor",
                "takes_model": True,
                "efforts": ["medium", "high"],
                "models": [{"id": "claude-opus-5.5"}],
            }
        ],
    )

    def models(
        command: tuple[str, ...], *, cwd: Path, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert command == ("/legacy/cursor-agent", "--list-models")
        assert cwd.is_dir() and not any(cwd.iterdir())
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="Available models\n\ncomposer-2.5 - Composer 2.5\ncomposer-2.5-fast - Fast\n",
        )

    monkeypatch.setattr(
        setup_defaults,
        "AbstractAITool",
        SimpleNamespace(
            get=lambda _tool: SimpleNamespace(
                capabilities=lambda: SimpleNamespace(binary="/legacy/cursor-agent")
            )
        ),
    )
    # Avoid patching the subprocess module shared by the Git fixtures.
    monkeypatch.setattr(
        setup_defaults,
        "subprocess",
        SimpleNamespace(
            run=models, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired
        ),
    )
    monkeypatch.setattr(prompts, "is_tty", lambda: True)
    requests: list[api.AskRequest] = []

    def preflight(request: api.AskRequest) -> api.PreflightReport:
        assert request.backend.tool is api.AIToolID.CURSOR
        assert request.backend.model in {"composer-2.5", "composer-2.5-fast"}
        assert request.backend.effort is None
        assert request.prompt == "preflight"
        assert request.require_blocked == plan.READ_ONLY
        requests.append(request)
        return api.PreflightReport(
            provenance=api.CliProvenance(tool=request.backend.tool), restrictions=(), unmet=()
        )

    monkeypatch.setattr(api, "preflight", preflight)
    return requests


def test_setup_discovers_both_agent_products_and_their_own_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    cursor = binaries / "cursor-agent"
    cursor.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --version) echo '2026.11.05-86047df' ;;\n"
        "  --list-models) echo 'composer-2.5-fast - Cursor Composer' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    grok = binaries / "grok"
    grok.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --version) echo 'Grok 2.0.9' ;;\n"
        "  models) printf 'Available models:\\n* grok-4.7 Default\\n"
        "- composer-2.5 Composer\\n' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    cursor.chmod(0o755)
    grok.chmod(0o755)
    (binaries / "agent").symlink_to(grok)
    monkeypatch.setenv("PATH", f"{binaries}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / ".grok"))

    entries = {item["id"]: item for item in setup_defaults._available_tools(tmp_path)}
    assert entries["cursor"]["model_ids"] == ["composer-2.5-fast"]
    assert entries["grok"]["model_ids"] == ["grok-4.7", "composer-2.5"]
    assert entries["cursor"]["discovered"] and entries["grok"]["discovered"]
    assert entries["cursor"]["name"] != entries["grok"]["name"]
    grok_models = {model["id"]: model for model in entries["grok"]["models"]}
    assert grok_models["composer-2.5"]["family"] == "xai"
    assert "high" in grok_models["grok-4.7"]["efforts"]
    assert not catalog.model_supports_effort("grok", None)

    result = CliRunner().invoke(
        app, ["setup", "--skills-only", "--tool", "grok", "-C", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / ".grok" / "skills" / "magoo" / "SKILL.md").is_file()
    assert not (tmp_path / ".cursor").exists()


def test_setup_saves_all_built_in_recipes_from_detected_models(
    repo_with_branch: Path,
    magoo_home: Path,
    cursor_only: list[api.AskRequest],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prompts, "select", lambda _title, _options: 0)
    result = CliRunner().invoke(app, ["setup", "--tool", "cursor", "-C", str(repo_with_branch)])
    assert result.exit_code == 0, result.output
    assert "Saved review defaults" in result.output
    assert "providers Cursor" in result.output
    assert (repo_with_branch / ".cursor" / "skills" / "magoo" / "SKILL.md").is_file()
    assert list(starter_defaults.read(magoo_home)) == loader.starter_names()

    target = branch.resolve(repo_with_branch, "feature")
    config = loader.resolve_run_config(
        repo_root=repo_with_branch, trusted_source=target.trusted_source, recipe_ref="deep"
    )
    built, _ = plan.build_plan(repo_root=repo_with_branch, target=target, config=config)
    assert built.recipe_source == "built-in recipe with personal defaults"
    assert not built.refusals
    assert built.companies == ["cursor"]
    assert all(seat.model == "composer-2.5" and seat.effort is None for seat in built.seats)
    assert len(config.recipe.reviewers) == 4
    assert config.recipe.claim_challenger.rigor == "strict"
    assert cursor_only


def test_setup_assigns_one_backend_to_a_recipe_with_multiple_tools(
    repo_with_branch: Path,
    magoo_home: Path,
    cursor_only: list[api.AskRequest],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = catalog.installed_tools()
    installed.append(
        {
            "id": "codex",
            "name": "Codex",
            "takes_model": True,
            "efforts": ["medium", "high", "xhigh"],
            "models": [{"id": "gpt-6.2-sol"}],
        }
    )
    monkeypatch.setattr(catalog, "installed_tools", lambda: installed)
    cursor_preflight = api.preflight

    def preflight(request: api.AskRequest) -> api.PreflightReport:
        if request.backend.tool is api.AIToolID.CURSOR:
            return cursor_preflight(request)
        assert request.backend.tool is api.AIToolID.CODEX
        assert request.backend.model in {"gpt-6.2-sol", "gpt-6.3-astra"}
        return api.PreflightReport(
            provenance=api.CliProvenance(tool=request.backend.tool), restrictions=(), unmet=()
        )

    monkeypatch.setattr(api, "preflight", preflight)
    edited = False

    def select(title: str, options: list[str], default: int = 0) -> int:
        nonlocal edited
        if title == "Configure built-in review recipes":
            action = "Save review defaults" if edited else "Use one tool for a recipe"
            return options.index(action)
        if title == "Recipe to edit":
            return options.index("deep")
        if title == "AI tool for deep / all seats":
            return options.index("Codex")
        if title == "Model for deep / all seats":
            return options.index("gpt-6.2-sol")
        if title == "Effort for deep / all seats":
            edited = True
            return options.index("xhigh")
        return default

    monkeypatch.setattr(prompts, "select", select)
    result = CliRunner().invoke(app, ["setup", "--review-defaults"])
    assert result.exit_code == 0, result.output
    saved = starter_defaults.read(magoo_home)
    assert {choice["tool"] for choice in saved["quick"]["seats"].values()} == {"cursor"}
    assert saved["deep"]["providers"] == ["openai"]
    all_deep_seats = saved["deep"]["seats"].values()
    assert {(choice["tool"], choice["model"], choice["effort"]) for choice in all_deep_seats} == {
        ("codex", "gpt-6.2-sol", "xhigh")
    }

    config = loader.resolve_run_config(repo_root=repo_with_branch, recipe_ref="deep")
    assert [r.resolved_lenses() for r in config.recipe.reviewers] == [
        r.resolved_lenses() for r in loader.load_recipe(repo_with_branch, "deep").recipe.reviewers
    ]
    assert cursor_only


def test_setup_explains_when_no_tools_are_installed(
    magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog, "installed_tools", lambda: [])
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--review-defaults"])
    assert result.exit_code == 0, result.output
    assert "Install a supported AI CLI" in result.output
    preview = runner.invoke(app, ["setup", "--preview"])
    assert preview.exit_code == 0, preview.output
    data = json.loads(preview.stdout)
    assert data["tools"] == []
    assert "install a supported AI CLI" in data["errors"]["deep/baseline"]
    assert not starter_defaults.path(magoo_home).exists()


def test_reconfigure_edits_one_seat_and_preserves_existing_project_policy(
    repo: Path,
    magoo_home: Path,
    cursor_only: list[api.AskRequest],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def select(title: str, options: list[str], default: int = 0) -> int:
        if title == "Configure built-in review recipes" and not changed:
            return options.index("Edit a recipe seat")
        if title == "Recipe to edit":
            return options.index("paranoid")
        if title == "Role to edit":
            return options.index("Final challenger")
        if title == "Model for paranoid / Final challenger":
            changed.append(title)
            return options.index("composer-2.5-fast")
        return default

    runner = CliRunner()
    monkeypatch.setattr(prompts, "select", lambda _title, _options: 0)
    first = runner.invoke(app, ["setup", "--review-defaults"])
    assert first.exit_code == 0, first.output
    previous = starter_defaults.read(magoo_home)
    changed: list[str] = []
    monkeypatch.setattr(prompts, "select", select)
    second = runner.invoke(app, ["setup", "--tool", "cursor", "-C", str(repo)])
    assert second.exit_code == 0, second.output
    current = starter_defaults.read(magoo_home)
    previous["paranoid"]["seats"]["final-challenge"]["model"] = "composer-2.5-fast"
    assert current == previous
    assert cursor_only[-1].backend.model == "composer-2.5-fast"

    (repo / ".magoo.yml").write_text("providers: [openai]\n", encoding="utf-8")
    git("add", ".magoo.yml", cwd=repo)
    git("commit", "-qm", "Restrict providers", cwd=repo)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    target = local.resolve(repo)
    configuration = loader.resolve_run_config(repo_root=repo, recipe_ref="paranoid")
    built, _ = plan.build_plan(repo_root=repo, target=target, config=configuration)
    assert configuration.recipe.providers == ()
    assert built.final_challenge_seat().model == "composer-2.5-fast"
    assert any("does not allow" in refusal for refusal in built.refusals)

    explicit = repo / "paranoid.yml"
    explicit.write_text("challenger: {tool: claude, effort: high}\n", encoding="utf-8")
    custom = loader.resolve_run_config(repo_root=repo, recipe_ref=str(explicit))
    assert custom.recipe.claim_challenger.tool == "claude"


def test_per_seat_override_keeps_other_saved_routes_and_configured_limits(
    repo_with_branch: Path,
    magoo_home: Path,
    tmp_path: Path,
) -> None:
    from magoo import store

    recipe = loader.parse_recipe(loader.starters()["quick"], name="quick")
    choice = starter_defaults.BackendChoice(tool=api.AIToolID.CURSOR, model="composer-2.5")
    defaults = starter_defaults.StarterDefaults(
        seats=dict.fromkeys(starter_defaults.seats_for(recipe), choice),
        providers=("cursor",),
    )
    store.write_json(starter_defaults.path(magoo_home), {"quick": defaults.model_dump(mode="json")})
    (magoo_home / "config.yml").write_text("providers: [cursor, openai]\n", encoding="utf-8")
    overrides = {"baseline_tool": "codex"}
    target = branch.resolve(repo_with_branch, "feature")

    def preflight(request: api.AskRequest) -> api.PreflightReport:
        return api.PreflightReport(
            provenance=api.CliProvenance(tool=request.backend.tool), restrictions=(), unmet=()
        )

    def preview() -> plan.Plan:
        config = loader.resolve_run_config(
            repo_root=repo_with_branch,
            recipe_ref="quick",
            trusted_source=target.trusted_source,
            overrides=overrides,
        )
        built, _ = plan.build_plan(
            repo_root=repo_with_branch,
            config=config,
            target=target,
            preflight=preflight,
            env={},
            home=tmp_path,
        )
        return built

    available = preview()
    assert available.providers == ["cursor"]
    assert available.provider_overrides == {"baseline": ["cursor", "openai"]}
    assert available.seat("baseline").companies == ["openai"]
    assert available.seat("reviewer").companies == ["cursor"]
    assert not available.refusals

    config_file = repo_with_branch / ".magoo.yml"
    config_file.write_text("providers: [cursor, anthropic]\n", encoding="utf-8")
    git("add", ".magoo.yml", cwd=repo_with_branch)
    git("commit", "-qm", "Limit providers", cwd=repo_with_branch)
    target = branch.resolve(repo_with_branch, "feature")
    restricted = preview()
    assert restricted.provider_overrides == {"baseline": ["cursor"]}
    assert restricted.refusals == [
        "Blind baseline: would send code to OpenAI, which configured `providers` "
        "(cursor) does not allow."
    ]


def test_preflight_explains_when_a_saved_tool_disappears(
    repo_with_branch: Path, magoo_home: Path
) -> None:
    from magoo import store

    recipe = loader.parse_recipe(loader.starters()["quick"], name="quick")
    choice = starter_defaults.BackendChoice(tool=api.AIToolID.CURSOR, model="composer-2.5")
    defaults = starter_defaults.StarterDefaults(
        seats=dict.fromkeys(starter_defaults.seats_for(recipe), choice),
        providers=("cursor",),
    )
    store.write_json(starter_defaults.path(magoo_home), {"quick": defaults.model_dump(mode="json")})
    config = loader.resolve_run_config(repo_root=repo_with_branch, recipe_ref="quick")

    def preflight(request: api.AskRequest) -> api.PreflightReport:
        assert request.backend.tool is api.AIToolID.CURSOR
        assert request.backend.model == "composer-2.5"
        raise api.AskUnsupportedError("Cursor CLI is not installed.")

    built, _ = plan.build_plan(
        repo_root=repo_with_branch,
        config=config,
        target=branch.resolve(repo_with_branch, "feature"),
        preflight=preflight,
    )
    assert len(built.refusals) == len(built.seats)
    assert all("Cursor CLI is not installed" in refusal for refusal in built.refusals)


def test_legacy_setup_default_resolves_to_a_concrete_model(
    repo: Path, magoo_home: Path, cursor_only: list[api.AskRequest]
) -> None:
    runner = CliRunner()
    preview = runner.invoke(app, ["setup", "--preview"])
    assert preview.exit_code == 0, preview.output
    saved = json.loads(preview.stdout)["defaults"]
    saved["quick"]["seats"]["baseline"]["model"] = None
    magoo_home.mkdir(exist_ok=True)
    starter_defaults.path(magoo_home).write_text(json.dumps(saved), encoding="utf-8")

    config = loader.resolve_run_config(repo_root=repo, recipe_ref="quick")
    assert config.recipe.baseline is not None
    assert config.recipe.baseline.model == "composer-2.5"
    assert config.audit.model_sources["baseline"] == "Magoo profile default"
    assert config.audit.model_sources["reviewer"] == "saved setup"

    preview = runner.invoke(app, ["setup", "--preview"])
    assert preview.exit_code == 0, preview.output
    proposed = json.loads(preview.stdout)
    assert proposed["errors"] == {}
    assert proposed["defaults"]["quick"]["seats"]["baseline"]["model"] == "composer-2.5"
    assert starter_defaults.read(magoo_home)["quick"]["seats"]["baseline"]["model"] is None


def test_agent_can_preview_edit_and_save_defaults_without_an_interactive_terminal(
    repo: Path,
    magoo_home: Path,
    cursor_only: list[api.AskRequest],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prompts, "is_tty", lambda: False)
    runner = CliRunner()
    plain = runner.invoke(app, ["setup", "--tool", "cursor", "-C", str(repo)])
    assert plain.exit_code == 0, plain.output
    assert "providers Cursor" in plain.output
    assert not starter_defaults.path(magoo_home).exists()

    proposed = runner.invoke(app, ["setup", "--preview"])
    assert proposed.exit_code == 0, proposed.output
    data = json.loads(proposed.stdout)
    assert data["configured_recipes"] == []
    assert {"claim_challenger", "reconciler", "final_challenger"} <= data["defaults"]["quick"][
        "seats"
    ].keys()
    assert data["errors"] == {}
    assert data["tools"][0]["model_ids"] == ["composer-2.5", "composer-2.5-fast"]
    assert not starter_defaults.path(magoo_home).exists()

    edited = repo / "proposed-defaults.json"
    data["defaults"]["quick"]["seats"]["baseline"]["model"] = "composer-2.5-fast"
    data["defaults"]["quick"]["providers"] = ["openai"]
    edited.write_text(json.dumps(data["defaults"]), encoding="utf-8")
    args = ["setup", "--defaults-file", str(edited)]

    blocked = runner.invoke(app, args)
    assert blocked.exit_code == 1
    assert "Provider routes differ" in blocked.output
    assert not starter_defaults.path(magoo_home).exists()

    verified = runner.invoke(app, [*args, "--preview"])
    assert verified.exit_code == 0, verified.output
    data = json.loads(verified.stdout)
    assert data["errors"] == {}
    assert data["defaults"]["quick"]["providers"] == ["cursor"]
    assert not starter_defaults.path(magoo_home).exists()

    edited.write_text(json.dumps(data["defaults"]), encoding="utf-8")
    applied = runner.invoke(app, args)
    assert applied.exit_code == 0, applied.output
    effective = loader.resolve_run_config(repo_root=repo, recipe_ref="quick").recipe
    assert effective.baseline is not None and effective.baseline.model == "composer-2.5-fast"
    assert effective.providers == ("cursor",)
    assert any(request.backend.model == "composer-2.5-fast" for request in cursor_only)
