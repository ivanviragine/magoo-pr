"""Disposable worktree lifecycle.

This is the only module in magoo permitted to create or remove linked-worktree
Git state. ``git worktree add --detach`` necessarily records administrative data
under the source repository's ``.git`` directory, but it creates a second
checkout without moving the user's HEAD, touching their index, or stashing their
work.

Ported from wade's ``git/worktree.py``, trimmed to the operations a review needs
(no branch creation — a review never wants a branch of its own).
"""

from __future__ import annotations

import base64
import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from magoo.git.repo import GitError, run_git
from magoo.targets.base import UntrackedSnapshot

log = structlog.get_logger(__name__)


@dataclass(slots=True)
class Sandbox:
    """A throwaway checkout plus the knowledge of how to dispose of it."""

    path: Path
    repo_root: Path
    keep: bool = False

    def cleanup(self) -> None:
        """Remove the worktree unless the caller asked to keep it.

        Best-effort by design: a failed cleanup must never mask the review's own
        result, and a leaked worktree is recoverable with ``git worktree prune``.
        The path is reported so the user can find it either way.
        """
        if self.keep:
            log.info("sandbox.kept", path=str(self.path))
            return
        try:
            remove_worktree(self.repo_root, self.path)
        except GitError as exc:
            log.warning("sandbox.cleanup_failed", path=str(self.path), error=str(exc))
            if self.path.exists():
                shutil.rmtree(self.path, ignore_errors=True)


def create_detached_worktree(repo_root: Path, worktree_dir: Path, ref: str = "HEAD") -> Path:
    """Create a detached-HEAD worktree at *ref*.

    Detached on purpose: a named branch would show up in the user's
    ``git branch`` output and could be pushed by accident. A review leaves no
    trace in the ref namespace.
    """
    worktree_path = worktree_dir.resolve()
    log.info("worktree.create_detached", worktree=str(worktree_path), ref=ref)
    run_git("worktree", "add", "--detach", str(worktree_path), ref, cwd=repo_root)
    return worktree_path


def write_untracked_snapshot(worktree: Path, snapshot: UntrackedSnapshot) -> None:
    """Create one captured file without following links or overwriting checkout files."""
    path = snapshot.relative_path
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise GitError(f"Untracked snapshot path must be relative to the worktree: {path}")
    if not hasattr(os, "O_NOFOLLOW") or not {os.open, os.mkdir} <= os.supports_dir_fd:
        raise GitError("Secure untracked snapshot creation is unavailable on this platform")

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with contextlib.ExitStack() as stack:
            parent = os.open(worktree, directory_flags)
            stack.callback(os.close, parent)
            for part in path.parts[:-1]:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=parent)
                parent = os.open(part, directory_flags, dir_fd=parent)
                stack.callback(os.close, parent)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(path.name, flags, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as handle:
                handle.write(snapshot.data)
                handle.flush()
                os.fchmod(handle.fileno(), snapshot.mode)
    except OSError as exc:
        raise GitError(f"Could not safely materialize untracked snapshot {path!s}: {exc}") from exc


def remove_worktree(repo_root: Path, worktree_path: Path, force: bool = True) -> None:
    """Remove a linked worktree and prune its administrative files."""
    log.info("worktree.remove", worktree=str(worktree_path), force=force)
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(worktree_path))
    run_git(*args, cwd=repo_root)


def prune_worktrees(repo_root: Path) -> None:
    """Drop admin data for worktrees whose directory is gone."""
    run_git("worktree", "prune", cwd=repo_root)


def checkout_environment() -> dict[str, str]:
    """Use the disposable checkout even when invoked from a Git hook."""
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
    ):
        env.pop(name, None)
    return env


def materialize_meta(meta: dict[str, Any], worktree: Path) -> None:
    patch = meta.get("patch")
    if patch:
        with tempfile.TemporaryDirectory(prefix="magoo-patch-") as scratch:
            patch_file = Path(scratch) / "target.patch"
            patch_bytes = (
                patch.encode("utf-8") if isinstance(patch, str) else base64.b64decode(patch["b64"])
            )
            patch_file.write_bytes(patch_bytes)
            try:
                run_git(
                    "apply",
                    *(["--index"] if meta.get("staged") else []),
                    "--whitespace=nowarn",
                    str(patch_file),
                    cwd=worktree,
                    env=checkout_environment(),
                )
            except GitError as exc:
                log.warning("sandbox.patch_retry_3way", error=str(exc))
                run_git(
                    "apply",
                    "--3way",
                    "--whitespace=nowarn",
                    str(patch_file),
                    cwd=worktree,
                    env=checkout_environment(),
                )

    for entry in meta.get("untracked") or []:
        snap = UntrackedSnapshot(
            relative_path=Path(entry["path"]),
            data=base64.b64decode(entry["b64"]),
            mode=int(entry["mode"]),
        )
        write_untracked_snapshot(worktree, snap)


@contextlib.contextmanager
def test_checkout(root: Path, revision: str, material: dict[str, Any]) -> Iterator[Path]:
    """Share existing Git objects while keeping each test seat's refs and index private."""
    with tempfile.TemporaryDirectory(prefix="magoo-tests-") as parent:
        checkout = Path(parent) / "checkout"
        # Preserve local and remote-tracking refs without making the user's checkout origin.
        env = checkout_environment()
        run_git(
            "clone",
            "--shared",
            "--mirror",
            "--origin",
            "origin",
            str(root),
            str(checkout / ".git"),
            cwd=root,
            env=env,
        )
        run_git("config", "--local", "core.bare", "false", cwd=checkout, env=env)
        run_git("config", "--local", "--remove-section", "remote.origin", cwd=checkout, env=env)
        run_git("checkout", "--detach", revision, cwd=checkout, env=env)
        materialize_meta(material, checkout)
        yield checkout


@contextlib.contextmanager
def temporary_checkout(root: Path, revision: str, material: dict[str, Any]) -> Iterator[Path]:
    """Create a private copy of exactly the target used by a review."""
    with tempfile.TemporaryDirectory(prefix="magoo-checkout-") as parent:
        checkout = Path(parent).resolve() / "checkout"
        create_detached_worktree(root, checkout, revision)
        try:
            materialize_meta(material, checkout)
            yield checkout
        finally:
            Sandbox(checkout, root).cleanup()
