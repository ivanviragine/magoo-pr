"""Tests for the upgraded interactive ``magoo start`` TUI wizard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from crossby import api
from crossby.api import (
    CliProvenance,
    PreflightReport,
    Restriction,
    RestrictionChannel,
    RestrictionState,
)
from crossby.services import confirm as crossby_confirm
from crossby.ui import prompts as crossby_prompts
from tests.conftest import git
from typer.testing import CliRunner

from magoo.cli import review as review_cli
from magoo.cli import start as start_cli
from magoo.cli.main import app
from magoo.engine import catalog
from magoo.targets import pr as pr_target


def _fake_preflight(request: api.AskRequest, **_kwargs: object) -> PreflightReport:
    return PreflightReport(
        provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
        restrictions=(
            Restriction(channel=RestrictionChannel.FILE_EDITS, state=RestrictionState.ENFORCED),
            Restriction(channel=RestrictionChannel.SHELL_WRITES, state=RestrictionState.ENFORCED),
        ),
        unmet=(),
    )


def _fake_tools() -> list[dict[str, Any]]:
    return [
        {
            "id": "claude",
            "name": "Claude Code",
            "installed": True,
            "models": [{"id": "claude-opus-5.5", "tier": "high", "family": "anthropic"}],
            "takes_model": True,
            "efforts": ["low", "medium", "high"],
        },
        {
            "id": "codex",
            "name": "OpenAI Codex",
            "installed": True,
            "models": [{"id": "gpt-6.2-sol", "tier": "high", "family": "openai"}],
            "takes_model": True,
            "efforts": ["medium", "high", "xhigh"],
        },
    ]


def test_start_tui_delegates_all_options_without_a_second_confirmation(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crossby_prompts, "is_tty", lambda: True)
    monkeypatch.setattr(catalog, "tools", _fake_tools)
    monkeypatch.setattr(api, "preflight", _fake_preflight)

    # Choose Branch, standard, and the recipe tool settings.
    selects = iter([2, 1, 0])
    inputs = iter(["feature", ""])
    monkeypatch.setattr(crossby_prompts, "select", lambda *_a, **_k: next(selects))
    monkeypatch.setattr(crossby_prompts, "input_prompt", lambda *_a, **_k: next(inputs))
    monkeypatch.setattr(
        crossby_prompts, "confirm", lambda *_a, **_k: pytest.fail("unexpected extra approval")
    )

    seen_field_names: list[str] = []

    def fake_confirm_defaults(fields: list[Any], *, title: str = "") -> dict[str, Any]:
        assert "Review configuration" in title
        seen_field_names.extend(f.name for f in fields)
        state = {f.name: f.current_value for f in fields}
        # Simulate user customizing seats, scope, reporting, and delivery.
        state["stage_seats"] = start_cli.StageOverrides(
            baseline_tool="codex",
            baseline_model="gpt-6.2-sol",
            seats=("security:claude:claude-opus-5.5:high",),
            challenge_tool="claude",
            rigor="strict",
            synthesizer_tool="claude",
            final_challenge_tool="codex",
            final_challenge_model="gpt-6.2-sol",
            final_challenge_effort="high",
            seat_options=('final-challenge={"instructions":"Verify the call path."}',),
        )
        state["scope"] = start_cli.ScopeOptions(
            weight=("security",),
            instruction=("check auth",),
            no_auto_context=True,
            release_context="hotfix",
        )
        state["reporting"] = start_cli.ReportingOptions(
            min_priority="P1", confidence=80, max_findings=5, verbosity="concise", timeout=600
        )
        state["delivery"] = start_cli.DeliveryOptions(
            post="walk", max_comments=7, keep_worktree=True
        )
        return state

    monkeypatch.setattr(crossby_confirm, "confirm_defaults", fake_confirm_defaults)

    delegated: dict[str, Any] = {}

    def fake_review_branch(**kwargs: Any) -> None:
        delegated.update(kwargs)

    monkeypatch.setattr(review_cli, "review_branch", fake_review_branch)

    runner = CliRunner()
    res = runner.invoke(app, ["start", "-C", str(repo_with_branch)])
    assert res.exit_code == 0, res.output
    assert set(seen_field_names) == {
        "target",
        "recipe",
        "global_override",
        "stage_seats",
        "scope",
        "prior",
        "reporting",
        "delivery",
    }
    assert delegated["branch"] == "feature"
    assert delegated["recipe"] == "standard"
    assert delegated["baseline_tool"] == "codex"
    assert delegated["seat"] == ["security:claude:claude-opus-5.5:high"]
    assert delegated["synthesizer_tool"] == "claude"
    assert delegated["final_challenge_tool"] == "codex"
    assert delegated["final_challenge_model"] == "gpt-6.2-sol"
    assert delegated["final_challenge_effort"] == "high"
    assert delegated["seat_options"] == ['final-challenge={"instructions":"Verify the call path."}']
    assert delegated["no_auto_context"] is True
    assert delegated["rigor"] == "strict"
    assert delegated["weight"] == ["security"]
    assert delegated["instruction"] == ["check auth"]
    assert delegated["release_context"] == "hotfix"
    assert delegated["min_priority"] == "P1"
    assert delegated["confidence"] == 80
    assert delegated["max_findings"] == 5
    assert delegated["verbosity"] == "concise"
    assert delegated["timeout"] == 600
    assert delegated["post"] == "walk"
    assert delegated["max_comments"] == 7
    assert delegated["keep_worktree"] is True


def test_start_tui_blocks_launch_when_preflight_refuses_plan(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crossby_prompts, "is_tty", lambda: True)
    monkeypatch.setattr(catalog, "tools", _fake_tools)

    def unavailable(request: api.AskRequest, **_kwargs: object) -> PreflightReport:
        raise ValueError("The tool cannot run read-only")

    monkeypatch.setattr(api, "preflight", unavailable)

    selects = iter([2, 1, 0])
    inputs = iter(["feature", ""])
    monkeypatch.setattr(crossby_prompts, "select", lambda *_a, **_k: next(selects))
    monkeypatch.setattr(crossby_prompts, "input_prompt", lambda *_a, **_k: next(inputs))

    def fake_confirm_defaults(fields: list[Any], *, title: str = "") -> dict[str, Any]:
        state = {f.name: f.current_value for f in fields}
        state["global_override"] = start_cli.GlobalToolOverride(tool="claude")
        return state

    monkeypatch.setattr(crossby_confirm, "confirm_defaults", fake_confirm_defaults)

    runner = CliRunner()
    res = runner.invoke(app, ["start", "-C", str(repo_with_branch)])
    assert res.exit_code == 2


@pytest.mark.parametrize("seed_with_flags", [False, True])
def test_start_accepts_a_pr_link_and_exposes_tool_model_and_effort(
    repo_with_branch: Path,
    magoo_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    seed_with_flags: bool,
) -> None:
    root = repo_with_branch
    url = "https://github.com/acme/demo/pull/42"
    arguments = ["start", "-C", str(root)]
    if seed_with_flags:
        arguments += ["--tool", "codex", "--model", "gpt-6.2-sol", "--effort", "high"]
    selects = iter([1, 1] if seed_with_flags else [1, 1, 2, 1, 2])
    inputs = iter(["https://github.com/acme/demo/issues/42", f"{url}/files#diff-abc", ""])
    monkeypatch.setattr(crossby_prompts, "is_tty", lambda: True)
    monkeypatch.setattr(crossby_prompts, "select", lambda *_a, **_k: next(selects))
    monkeypatch.setattr(crossby_prompts, "input_prompt", lambda *_a, **_k: next(inputs))
    monkeypatch.setattr(crossby_prompts, "confirm", lambda *_a, **_k: True)
    monkeypatch.setattr(catalog, "tools", _fake_tools)
    monkeypatch.setattr(api, "preflight", _fake_preflight)

    def fetch_metadata(repo_root: Path, number: str | int) -> pr_target.PullRequest:
        assert number == url and repo_root == root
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

    monkeypatch.setattr(pr_target, "fetch_metadata", fetch_metadata)

    def confirm_defaults(fields: list[Any], *, title: str = "") -> dict[str, Any]:
        global_field = next(f for f in fields if f.name == "global_override")
        assert global_field.label == "Global tool / model / effort"
        assert global_field.current_value == start_cli.GlobalToolOverride(
            tool="codex", model="gpt-6.2-sol", effort="high"
        )
        return {f.name: f.current_value for f in fields}

    monkeypatch.setattr(crossby_confirm, "confirm_defaults", confirm_defaults)
    delegated: dict[str, Any] = {}
    monkeypatch.setattr(review_cli, "_run", lambda **kwargs: delegated.update(kwargs))

    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert "positive PR number or an HTTPS GitHub PR link" in result.output
    assert delegated["resolve_target"](root).pull_request.number == 42
    assert delegated["include_launch_snapshot"]
    options = delegated["overrides"]
    assert (options["tool"], options["model"], options["effort"]) == (
        "codex",
        "gpt-6.2-sol",
        "high",
    )
    assert not delegated.get("plan_id")


def test_start_offers_project_draft_by_explicit_path(
    repo: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = ".magoo/recipes/local-only.yaml"
    draft = repo / path
    draft.parent.mkdir(parents=True)
    draft.write_text("description: Working tree recipe\n", encoding="utf-8")

    def select(_title: str, choices: list[str], *, default: int, hints: list[str]) -> int:
        index = choices.index(path)
        assert choices[default] == "standard"
        assert "Local draft" in hints[index]
        return index

    monkeypatch.setattr(crossby_prompts, "select", select)
    assert start_cli._prompt_recipe(repo) == path
