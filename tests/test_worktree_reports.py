from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from magoo import archive, store


def test_read_only_discovery_after_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    root = tmp_path / "main"
    task = tmp_path / "task"
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True)

    git("init", "-q")
    git(
        "-c",
        "user.email=test@example.org",
        "-c",
        "user.name=Test",
        "commit",
        "--allow-empty",
        "-qm",
        "root",
    )
    git("worktree", "add", "--detach", str(task))
    one, two = store.create_run(root), store.create_run(task)
    for run in (one, two):
        store.write_json(run.plan, {"root": str(run.root.resolve())})
    assert one.id == two.id == 1
    key = archive.key_for(two)
    git("worktree", "remove", str(task))
    assert not task.exists()
    assert archive.find(root, key, "1").path == two.path
    assert store.find_run(root, "1").path == one.path
    with pytest.raises(store.StoreError):
        archive.find(root, key, "last")
    subprocess.run(["git", "init", "-q", str(task)], check=True)
    assert not list(archive.associated(task))
    (two.path / "project.json").unlink()
    assert [f.path for f in archive.associated(root)] == [one.path]
