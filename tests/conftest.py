"""Shared fixtures — real git repositories, not mocks.

Every safety property magoo claims is a property of *actual git behavior*
(worktrees don't move HEAD, `--detach` leaves no branch, the index is untouched).
Mocking git would test our beliefs about git rather than git, which is exactly
the class of bug these tests exist to catch.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def shared_usage_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = str(tmp_path / "shared-usage")
    monkeypatch.setenv("XDG_STATE_HOME", state)
    monkeypatch.setenv("LOCALAPPDATA", state)


def git(*args: str, cwd: Path) -> str:
    """Run git in *cwd* and return stdout, raising on failure."""
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout


def configure_git_identity(root: Path) -> None:
    """Make commits from an isolated test repository portable across hosts."""
    git("config", "user.email", "test@example.com", cwd=root)
    git("config", "user.name", "Test", cwd=root)
    git("config", "commit.gpgsign", "false", cwd=root)


@pytest.fixture(scope="session")
def _main_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build each history once per worker, then copy all Git state per test."""
    root = tmp_path_factory.mktemp("main")
    git("init", "-q", "-b", "main", cwd=root)
    configure_git_identity(root)

    (root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-qm", "initial", cwd=root)
    return root


@pytest.fixture(scope="session")
def _branch_seed(tmp_path_factory: pytest.TempPathFactory, _main_seed: Path) -> Path:
    repo = shutil.copytree(_main_seed, tmp_path_factory.mktemp("branch") / "repo", symlinks=True)
    git("checkout", "-q", "-b", "feature", cwd=repo)
    (repo / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n",
        encoding="utf-8",
    )
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "add div", cwd=repo)

    (repo / "util.py").write_text("def noop():\n    pass\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "add util", cwd=repo)

    git("checkout", "-q", "main", cwd=repo)
    return repo


@pytest.fixture
def repo(tmp_path: Path, _main_seed: Path) -> Path:
    return shutil.copytree(_main_seed, tmp_path / "repo", symlinks=True)


@pytest.fixture
def repo_with_branch(tmp_path: Path, _branch_seed: Path) -> Path:
    return shutil.copytree(_branch_seed, tmp_path / "repo", symlinks=True)


@pytest.fixture
def magoo_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect run artifacts away from the real ~/.magoo."""
    home = tmp_path / "magoo-home"
    monkeypatch.setenv("MAGOO_HOME", str(home))
    return home
