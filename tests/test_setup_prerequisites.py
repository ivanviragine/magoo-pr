"""Magoo delegates setup policy to Crossby and keeps skill installation independent."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from magoo.cli import setup_defaults
from magoo.cli.main import app

_REPORT = {
    "product": "magoo",
    "platform": "Windows",
    "features": {
        "browser Ask": {"state": "blocked", "detail": "Needs a PTY."},
        "skills": {"state": "available", "detail": "No AI login needed."},
    },
    "tools": {},
}


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, bool]]:
    calls: list[tuple[Path, bool]] = []

    def inspect_setup(
        project: Path, *, product: str, accounts: bool, versions: bool
    ) -> dict[str, object]:
        assert product == "magoo"
        calls.append((project, accounts))
        return _REPORT

    module = SimpleNamespace(
        inspect_setup=inspect_setup, format_setup=lambda report: report["platform"] + " check"
    )
    monkeypatch.setitem(sys.modules, "crossby.prerequisites", module)
    return calls


@pytest.mark.parametrize("accounts", [False, True])
def test_check_is_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    checks: list[tuple[Path, bool]],
    accounts: bool,
) -> None:
    monkeypatch.setattr(setup_defaults, "configure", lambda **kwargs: pytest.fail())
    args = ["setup", "--check", "--json", "-C", str(tmp_path)]
    if accounts:
        args.append("--accounts")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == _REPORT
    assert checks == [(tmp_path.resolve(), accounts)]
    assert not list(tmp_path.iterdir())


def test_setup_installs_skills_without_git_or_ai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checks: list[tuple[Path, bool]]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    args = ["setup", "--skills-only", "--tool", "codex", "-C", str(tmp_path)]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Windows check" in result.stdout
    assert "Git unavailable" in result.stderr
    skill = tmp_path / ".agents/skills/magoo/SKILL.md"
    assert skill.is_file()
    skill.write_text("personal")
    result = runner.invoke(app, [*args, "--skip-checks"])
    assert result.exit_code == 0, result.output
    assert checks == [(tmp_path.resolve(), False)]
    assert skill.read_text() == "personal"


def test_preview_stays_a_single_json_document(
    magoo_home: Path, monkeypatch: pytest.MonkeyPatch, checks: list[tuple[Path, bool]]
) -> None:
    monkeypatch.setattr(setup_defaults, "_available_tools", lambda _: [])
    result = CliRunner().invoke(app, ["setup", "--preview", "--accounts"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["prerequisites"] == _REPORT
    assert data["tools"] == []
    assert data["defaults"]
    assert checks == [(Path.cwd(), True)]


def test_missing_crossby_checks_dont_break_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "crossby.prerequisites", None)
    runner = CliRunner()
    args = ["setup", "-C", str(tmp_path)]
    result = runner.invoke(app, [*args, "--check", "--json"])
    assert result.exit_code == 1
    assert "Upgrade Crossby" in json.loads(result.stdout)["error"]
    assert not list(tmp_path.iterdir())
    result = runner.invoke(app, [*args, "--skills-only", "--tool", "codex"])
    assert result.exit_code == 0, result.output
    assert "Upgrade Crossby" in result.stderr
    assert (tmp_path / ".agents/skills/magoo/SKILL.md").is_file()


@pytest.mark.parametrize(
    "options",
    [
        ["--check", "--force"],
        ["--check", "--preview"],
        ["--check", "--skip-checks"],
        ["--json"],
        ["--skip-checks", "--skills-only", "--accounts"],
    ],
)
def test_conflicting_modes_do_not_write(
    tmp_path: Path, checks: list[tuple[Path, bool]], options: list[str]
) -> None:
    result = CliRunner().invoke(app, ["setup", "-C", str(tmp_path), *options])
    assert result.exit_code == 2, result.output
    assert not checks
    assert not list(tmp_path.iterdir())


def test_preflight_all_skill_targets_before_writing(
    tmp_path: Path, checks: list[tuple[Path, bool]]
) -> None:
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / ".github").symlink_to(outside, target_is_directory=True)
    result = CliRunner().invoke(app, ["setup", "-C", str(project), "--skills-only"])
    assert result.exit_code == 1, result.output
    assert "Refusing" in result.stderr
    assert not list(outside.iterdir())
    assert not (project / ".claude").exists()


def test_probe_failure_is_redacted_and_local_setup_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checks: list[tuple[Path, bool]]
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("private provider diagnostic")

    monkeypatch.setattr(sys.modules["crossby.prerequisites"], "inspect_setup", fail)
    args = ["setup", "-C", str(tmp_path)]
    runner = CliRunner()
    result = runner.invoke(app, [*args, "--check", "--accounts", "--json"])
    assert result.exit_code == 1, result.output
    assert "could not inspect" in json.loads(result.stdout)["error"]
    assert "private" not in result.output
    result = runner.invoke(app, [*args, "--skills-only", "--tool", "codex"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / ".agents/skills/magoo/SKILL.md").is_file()
    assert "private provider diagnostic" not in result.output
