"""Branch target — review what a branch adds on top of its base.

The M0 target, and the simplest one: the changes are already committed, so the
sandbox just checks the branch out and there is no patch to apply.
"""

from __future__ import annotations

from pathlib import Path

from magoo.git import repo as git
from magoo.targets.base import ReviewTarget, TrustedSource


def resolve(repo_root: Path, branch: str, base: str | None = None) -> ReviewTarget:
    """Resolve *branch* against *base* into a reviewable target.

    Args:
        repo_root: Repository to read from. Never written to.
        branch: Branch (or any commit-ish) to review.
        base: Ref the branch is measured against. Auto-detected when omitted.

    Raises:
        GitError: If the branch or base does not resolve.
    """
    head_sha = git.find_commit(repo_root, branch)
    if head_sha is None:
        raise git.GitError(f"Branch not found: {branch}")

    resolved_base = base or git.detect_main_branch(repo_root)
    base_sha = git.find_commit(repo_root, resolved_base)
    if base_sha is None:
        raise git.GitError(f"Base ref not found: {resolved_base}")

    fork_point = git.merge_base(repo_root, base_sha, head_sha)

    return ReviewTarget(
        kind="branch",
        label=branch,
        slug=_slugify(branch),
        diff=git.diff_range(repo_root, fork_point, head_sha),
        checkout_ref=head_sha,
        base=resolved_base,
        intent=git.log_between(repo_root, fork_point, head_sha),
        files=git.changed_files(repo_root, fork_point, head_sha),
        metadata={"base_sha": base_sha, "head_sha": head_sha, "fork_point": fork_point},
        trusted_source=TrustedSource(
            local=True,
            revision=base_sha,
            description=f"comparison base {resolved_base}",
        ),
    )


def _slugify(branch: str) -> str:
    """Filesystem-safe run-directory name from a branch name."""
    slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in branch)
    return slug.strip("-")[:60] or "branch"
