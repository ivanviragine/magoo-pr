"""Git primitives.

Every function here is **read-only with respect to the user's working tree**.
That is the core safety property of magoo: reviewing someone's changes must
never move their HEAD, stash their work, or touch their index. Anything that
writes belongs in :mod:`magoo.sandbox.worktree`, and writes only inside a
throwaway worktree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Literal, overload

import structlog

log = structlog.get_logger(__name__)


class GitError(RuntimeError):
    """A git command failed. Carries the command and stderr for the caller."""


@overload
def run_git(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
    text: Literal[True] = True,
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_git(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
    text: Literal[False],
) -> subprocess.CompletedProcess[bytes]: ...


def run_git(
    *args: str, cwd: Path, env: dict[str, str] | None = None, check: bool = True, text: bool = True
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run a git command in *cwd* and return the completed process.

    Raises:
        GitError: when ``check`` and the command exits non-zero. The message
            names the exact command and its stderr — a caller should never have
            to guess which git invocation failed.
    """
    log.debug("git.run", args=args, cwd=str(cwd))
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=text,
        check=False,
    )
    if check and proc.returncode != 0:
        cmd = " ".join(["git", *args])
        stderr = (
            proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        )
        raise GitError(f"{cmd} failed (exit {proc.returncode}): {stderr.strip()}")
    return proc


def get_repo_root(path: Path) -> Path:
    """Resolve the repository root containing *path*."""
    proc = run_git("rev-parse", "--show-toplevel", cwd=path)
    return Path(proc.stdout.strip()).resolve()


def rev_parse(repo_root: Path, ref: str) -> str:
    """Resolve *ref* to a full sha."""
    return run_git("rev-parse", ref, cwd=repo_root).stdout.strip()


def find_commit(repo_root: Path, ref: str) -> str | None:
    """Resolve *ref* to a local commit object, if present."""
    proc = run_git(
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{ref}^{{commit}}",
        cwd=repo_root,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def ref_exists(repo_root: Path, ref: str) -> bool:
    """True when *ref* resolves to a real commit object in the local repository."""
    return find_commit(repo_root, ref) is not None


def current_branch(repo_root: Path) -> str:
    """Short name of the checked-out branch, or ``HEAD`` when detached."""
    return run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo_root).stdout.strip()


def detect_main_branch(repo_root: Path) -> str:
    """Best-effort default branch: origin's HEAD, else main, else master.

    Getting the base wrong produces a diff full of unrelated commits, which is
    the fastest way to make a review worthless — so this is conservative and the
    caller can always override it with ``--base``.
    """
    proc = run_git(
        "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", cwd=repo_root, check=False
    )
    remote_ref = proc.stdout.strip()
    if (
        proc.returncode == 0
        and remote_ref.startswith("refs/remotes/origin/")
        and ref_exists(repo_root, remote_ref)
    ):
        return remote_ref
    for candidate in ("main", "master"):
        if ref_exists(repo_root, candidate):
            return candidate
    return "main"


def merge_base(repo_root: Path, base: str, head: str) -> str:
    """Commit where *head* diverged from *base*."""
    return run_git("merge-base", base, head, cwd=repo_root).stdout.strip()


def diff_range(repo_root: Path, base: str, head: str) -> str:
    """Three-dot diff — changes on *head* since it forked from *base*.

    Three dots, not two: ``base..head`` would also show commits that landed on
    base after the fork, attributing other people's work to this review.
    """
    # Repository/user config may set `diff.noprefix=true`. Review anchors and
    # GitHub payload paths rely on Git's standard a/ and b/ markers, so pin the
    # output shape instead of letting ambient config rewrite review identity.
    return run_git("diff", "--binary", "--default-prefix", f"{base}...{head}", cwd=repo_root).stdout


def changed_files(repo_root: Path, base: str, head: str) -> list[str]:
    """Paths touched between *base* and *head* (three-dot)."""
    out = run_git("diff", "--name-only", f"{base}...{head}", cwd=repo_root).stdout
    return [line for line in out.splitlines() if line.strip()]


def log_between(repo_root: Path, base: str, head: str, limit: int = 50) -> str:
    """One-line commit log for the range — the author's claimed intent."""
    return run_git(
        "log", f"--max-count={limit}", "--format=%h %s", f"{base}..{head}", cwd=repo_root
    ).stdout
