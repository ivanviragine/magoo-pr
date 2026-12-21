"""The review, check, and explain entry points share a CLI option contract."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import typer
from typer.main import get_command
from typer.testing import CliRunner

from magoo.cli.main import app
from magoo.recipes import loader
from magoo.targets import branch, local, pr, stash


@pytest.mark.parametrize(
    ("entry", "target", "module", "target_options"),
    [
        (entry, target, module, options)
        for entry in ("review", "check")
        for target, module, options in (
            ("pr", pr, ("42", "-b", "main")),
            ("branch", branch, ("feature", "-b", "main")),
            ("local", local, ("--staged",)),
            ("stash", stash, ("stash@{1}",)),
        )
    ]
    + [("explain", "explain", None, ("--stage", "reviewer"))],
)
def test_review_option_contract(
    entry: str,
    target: str,
    module: ModuleType | None,
    target_options: tuple[str, ...],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = ["check", target] if entry == "check" else [target]
    if module is not None:
        monkeypatch.setattr(
            module,
            "resolve",
            lambda *_a, **_kw: SimpleNamespace(trusted_source=None, cross_repository=False),
        )

    captured: list[dict[str, Any]] = []

    def capture(**kwargs: Any) -> None:
        captured.append(kwargs)
        raise typer.Exit(0)

    monkeypatch.setattr(loader, "resolve_run_config", capture)
    runner = CliRunner()
    args = [*words, *target_options, "-C", str(repo)]
    options = [
        (("-t", "codex"), "tool", "codex"),
        (("-m", "model-name"), "model", "model-name"),
        (("-e", "high"), "effort", "high"),
        (("--no-baseline",), "no_baseline", True),
        (("--reviewer", "security:claude"), "reviewer", ["security:claude"]),
        (("--seat-options", "reviewer={}"), "seat_options", ["reviewer={}"]),
        (
            ("--providers", "openai", "--providers", "anthropic"),
            "providers",
            ["openai", "anthropic"],
        ),
        (("--no-require-baseline-isolation",), "require_baseline_isolation", False),
        (("--rigor", "strict"), "rigor", "strict"),
        (("--lens", "security"), "lens", ["security"]),
        (("-w", "correctness"), "weight", ["correctness"]),
        (("-i", "Check edges"), "instruction", ["Check edges"]),
        (("--context", "project context"), "context", ["project context"]),
        (("--no-auto-context",), "no_auto_context", True),
        (("--repo", "."), "extra_repos", [Path(".")]),
        (("--release-context", "routine"), "release_context", "routine"),
        (("--min-priority", "P2"), "min_priority", "P2"),
        (("--confidence", "0"), "confidence", 0),
        (("--max-findings", "0"), "max_findings", 0),
        (("--verbosity", "detailed"), "verbosity", "detailed"),
        (("--post", "walk"), "post", "walk"),
        (("--max-comments", "3"), "max_comments", 3),
        (("--timeout", "45"), "timeout", 45),
        (("--keep-worktree",), "keep_worktree", True),
    ]
    for stage in ("baseline", "claim-challenger", "reconciler", "final-challenger"):
        for key, value in (("tool", "claude"), ("model", "staged-model"), ("effort", "medium")):
            options.append(((f"--{stage}-{key}", value), f"{stage.replace('-', '_')}_{key}", value))

    flags = [token for tokens, _, _ in options for token in tokens]
    result = runner.invoke(app, [*args, "-p", "deep", *flags])
    assert result.exit_code == 0, result.output
    assert captured[-1]["recipe_ref"] == "deep"
    assert captured[-1].get("include_launch_snapshot", False) is (entry == "check")
    assert captured[-1]["overrides"] == {key: value for _, key, value in options}

    # Existing CLI spellings still resolve to exactly the same overrides.
    legacy_flags = [
        item.replace("--claim-challenger-", "--challenge-")
        .replace("--reconciler-", "--synthesizer-")
        .replace("--final-challenger-", "--final-challenge-")
        .replace("--reviewer", "--seat")
        for item in flags
    ]
    result = runner.invoke(app, [*args, "--preset", "deep", *legacy_flags])
    assert result.exit_code == 0, result.output
    assert captured[-1] == captured[-2]

    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert captured[-1]["recipe_ref"] is None
    defaults = {"no_auto_context": False}
    if entry != "review":
        defaults["keep_worktree"] = False
    assert captured[-1]["overrides"] == defaults

    command = get_command(app)
    for word in words:
        command = command.commands[word]
    exposed = {flag for param in command.params for flag in param.opts}
    assert {"--recipe", "--preset", "-r", "-p", "--seat", "--reviewer"} <= exposed
    assert ("--plan" in exposed) == (entry == "review")
    assert ("--prior" in exposed) == (entry != "explain")
    assert ("--json" in exposed) == (entry != "explain")
    assert ("--base" in exposed) == (target in {"pr", "branch"})
    assert ("--staged" in exposed) == (target == "local")
    assert ("--stage" in exposed) == (entry == "explain")
