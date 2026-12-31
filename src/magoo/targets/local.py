"""Local target — review uncommitted work.

The one place where a naive implementation costs the user data.

The tempting approach is to stash, build a worktree, apply the stash there, and
pop. It is also wrong: stashing *removes the changes from the user's live working
tree*. A crash, a Ctrl-C, or a conflicting apply leaves their work in a dangling
stash entry they did not create and will not think to look for. Reviewing is
read-only work; it has no business mutating the thing under review.

So: capture a patch read-only, create a worktree from HEAD, apply the patch
*there*. `git diff` cannot fail destructively, and the source working tree,
index, current branch, and stash are never written to.

Untracked files need separate handling — a diff does not contain them. Skipping
them would silently review a subset of the change, and brand-new files are
usually the riskiest part of it. In particular, never follow an untracked
symlink while capturing it: its target may be outside the repository.
"""

from __future__ import annotations

import stat
from pathlib import Path

import structlog

from magoo.git import repo as git
from magoo.targets.base import ReviewTarget, TargetOmission, TrustedSource, UntrackedSnapshot

log = structlog.get_logger(__name__)

# Never carry these into the sandbox even when untracked. They are either
# enormous, machine-specific, or actively harmful to duplicate.
_UNTRACKED_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", ".mypy_cache"}
)
_MAX_UNTRACKED_BYTES = 2 * 1024 * 1024


def resolve(repo_root: Path, *, staged_only: bool = False) -> ReviewTarget:
    """Capture the working tree's uncommitted changes as a reviewable target.

    Args:
        repo_root: Repository to read. Never written to.
        staged_only: Review only what is staged (``git diff --cached``).

    Raises:
        GitError: If the diff could not be read.
    """
    head = git.rev_parse(repo_root, "HEAD")
    branch = git.current_branch(repo_root)

    # HEAD captures staged and unstaged changes together.
    scope = "--cached" if staged_only else head
    patch = git.run_git(
        "diff",
        "--binary",
        "--default-prefix",
        "--no-ext-diff",
        "--no-color",
        "--no-textconv",
        scope,
        "--",
        cwd=repo_root,
        text=False,
    ).stdout
    names = git.run_git("diff", "--name-only", scope, "--", cwd=repo_root).stdout
    untracked, omissions = ([], []) if staged_only else _collect_untracked(repo_root)

    files = [line for line in names.splitlines() if line.strip()]
    files.extend(str(item.relative_path) for item in untracked)
    files.extend(str(item.relative_path) for item in omissions)

    label = f"local changes on {branch}" if not staged_only else f"staged changes on {branch}"
    return ReviewTarget(
        kind="local",
        label=label,
        slug=f"local-{_slug(branch)}",
        diff=_describe(patch.decode("utf-8", errors="replace"), untracked, omissions),
        checkout_ref=head,
        patch=patch or None,
        metadata={"staged": "true"} if staged_only else {},
        untracked=untracked,
        omissions=omissions,
        base=f"{branch}@{head[:8]}",
        intent=(
            "Uncommitted work in progress — there is no commit message or PR "
            "description. Infer the intent from the change itself, and treat a "
            "mismatch between what the code does and what it appears to be for as "
            "a finding worth raising."
        ),
        files=files,
        trusted_source=TrustedSource(
            local=True, revision=head, description=f"local HEAD on {branch}"
        ),
    )


def _collect_untracked(
    repo_root: Path,
) -> tuple[list[UntrackedSnapshot], list[TargetOmission]]:
    """Capture untracked regular files and disclose skipped entries listed by Git."""
    out = git.run_git("ls-files", "--others", "--exclude-standard", "-z", cwd=repo_root).stdout
    collected: list[UntrackedSnapshot] = []
    omissions: list[TargetOmission] = []
    for rel in out.split("\0"):
        if not rel:
            continue
        relative_path = Path(rel)
        skipped_dir = next(
            (part for part in relative_path.parts[:-1] if part in _UNTRACKED_SKIP_DIRS), None
        )
        if skipped_dir:
            omissions.append(
                TargetOmission(relative_path, f"directory {skipped_dir!r} is excluded from capture")
            )
            continue
        path = repo_root / relative_path
        try:
            info = path.lstat()
        except OSError as exc:
            reason = f"could not inspect file during capture: {exc.strerror or type(exc).__name__}"
            log.warning("local.untracked_unreadable", path=rel, error=reason)
            omissions.append(TargetOmission(relative_path=Path(rel), reason=reason))
            continue
        if stat.S_ISLNK(info.st_mode):
            reason = "symbolic links are not captured because their target may leave the repository"
            log.warning("local.untracked_symlink", path=rel)
            omissions.append(TargetOmission(relative_path=Path(rel), reason=reason))
            continue
        if not stat.S_ISREG(info.st_mode):
            omissions.append(TargetOmission(relative_path, "not a regular file"))
            continue
        if info.st_size > _MAX_UNTRACKED_BYTES:
            limit_mib = _MAX_UNTRACKED_BYTES // 1024 // 1024
            reason = f"{info.st_size:,} bytes exceeds the {limit_mib} MiB capture limit"
            log.warning("local.untracked_too_large", path=rel, size=info.st_size)
            omissions.append(TargetOmission(relative_path=Path(rel), reason=reason))
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            reason = f"could not read file during capture: {exc.strerror or type(exc).__name__}"
            log.warning("local.untracked_unreadable", path=rel, error=reason)
            omissions.append(TargetOmission(relative_path=Path(rel), reason=reason))
            continue
        collected.append(
            UntrackedSnapshot(
                relative_path=Path(rel),
                data=data,
                mode=stat.S_IMODE(info.st_mode),
            )
        )
    return collected, omissions


def _describe(
    patch: str,
    untracked: list[UntrackedSnapshot],
    omissions: list[TargetOmission],
) -> str:
    """The diff the reviewer reads, with new files spelled out.

    An untracked file is invisible in `git diff`, so it is appended as an
    explicit added-file hunk. Without this the baseline pass would review the
    change with its newest — and usually least-reviewed — code missing.
    """
    parts = [patch] if patch.strip() else []
    for snapshot in untracked:
        rel = snapshot.relative_path
        try:
            body = snapshot.data.decode("utf-8")
        except UnicodeDecodeError:
            parts.append(f"\n--- /dev/null\n+++ b/{rel}\n(binary or unreadable new file)\n")
            continue
        added = "\n".join(f"+{line}" for line in body.splitlines())
        parts.append(
            f"\ndiff --git a/{rel} b/{rel}\nnew file mode {snapshot.mode:06o}\n"
            f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(body.splitlines())} @@\n{added}\n"
        )
    if omissions:
        parts.append("\n# MAGOO REVIEW INPUT OMITTED\n")
        parts.append(
            "# The following untracked inputs were not copied into the sandbox. "
            "This review cannot assess their contents:\n"
        )
        parts.extend(f"# - {item.relative_path}: {item.reason}\n" for item in omissions)
    return "".join(parts)


def _slug(branch: str) -> str:
    slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in branch)
    return slug.strip("-")[:40] or "head"
