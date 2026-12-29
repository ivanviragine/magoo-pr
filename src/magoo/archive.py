"""Read-only discovery of numbered reports from this Git repository's worktrees."""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Iterator
from pathlib import Path

from crossby import api

from magoo import store


def _project(root: Path) -> str | None:
    if not (root / ".git").exists():
        return None
    try:
        common = api.resolve_usage_project(root)
        # Bind a directory reused by a different clone to its new Git metadata.
        metadata = common / ".git" if (common / ".git").is_dir() else common
        identity = metadata.stat()
        material = f"{metadata.resolve()}:{identity.st_dev}:{identity.st_ino}"
        return hashlib.sha256(material.encode()).hexdigest()
    except (api.UsageHistoryError, OSError, RuntimeError, ValueError):
        return None


def remember(folder: store.RunFolder) -> None:
    """A failed index write must never prevent a run or change its number."""
    if key := _project(folder.root):
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            store.write_json(
                folder.path / "project.json",
                {"project": key, "root": str(folder.root.resolve()), "run": folder.id},
            )


def key_for(folder: store.RunFolder) -> str:
    return folder.path.parents[1].name.rsplit("-", 1)[-1]


def associated(root: Path) -> Iterator[store.RunFolder]:
    """Never infer historical membership from today's checkout at a saved path."""
    project = _project(root)
    if not project:
        return
    projects = store.home() / "projects"
    for marker in sorted(projects.glob("*/runs/*/project.json")):
        try:
            if marker.is_symlink() or not marker.resolve().is_relative_to(projects.resolve()):
                continue
            data = store.read_json(marker)
            if not isinstance(data, dict) or data.get("project") != project:
                continue
            path = Path(data["root"])
            number = int(marker.parent.name)
            if not path.is_absolute() or number < 1 or data.get("run") != number:
                continue
            folder = store.RunFolder(path, number)
            if folder.path != marker.parent or folder.plan.is_symlink():
                continue
            plan = store.read_json(folder.plan)
            if not isinstance(plan, dict) or plan.get("root") != str(path):
                continue
            yield folder
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, store.StoreError):
            continue


def find(root: Path, key: str, reference: str) -> store.RunFolder:
    """No latest alias, fallback to the current checkout or ambiguous store."""
    matches = [run for run in associated(root) if key_for(run) == key and str(run.id) == reference]
    if len(matches) != 1:
        raise store.StoreError("Choose an exact store and run number from runs --worktrees.")
    return matches[0]
