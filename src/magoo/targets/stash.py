"""Stash target — review shelved work without disturbing the stash.

``git stash show -p`` prints a stash as a patch and changes nothing: the entry
stays exactly where it was, at the same index. Applying or popping to read it
would reorder the stack under the user, and a failed re-stash would strand the
work — for a read-only operation that is an absurd risk to take.
"""

from __future__ import annotations

import re
from pathlib import Path

from magoo.git import repo as git
from magoo.targets.base import ReviewTarget, TrustedSource

_STASH_REF = re.compile(r"^stash@\{\d+\}$")


def resolve(repo_root: Path, ref: str = "stash@{0}") -> ReviewTarget:
    """Resolve a stash entry into a reviewable target.

    Args:
        repo_root: Repository to read. Never written to.
        ref: Stash reference, e.g. ``stash@{0}``.

    Raises:
        GitError: If the stash does not exist or cannot be read.
    """
    if not _STASH_REF.match(ref):
        # Accept a bare index as a convenience: `magoo stash 2`.
        if ref.isdigit():
            ref = f"stash@{{{ref}}}"
        else:
            raise git.GitError(f"Not a stash reference: {ref} (expected e.g. stash@{{0}})")

    try:
        stash_oid = git.rev_parse(repo_root, f"{ref}^{{commit}}")
    except git.GitError:
        available = git.run_git("stash", "list", cwd=repo_root, check=False).stdout.strip()
        detail = f"\nAvailable:\n{available}" if available else " (the stash list is empty)"
        raise git.GitError(f"Stash not found: {ref}{detail}") from None

    # --include-untracked: a stash made with `git stash push -u` carries
    # untracked files, and `git stash show` omits them by default. Without
    # this flag a stash of an untracked-only change would report as empty and
    # `magoo stash` would silently review nothing.
    patch = git.run_git(
        "stash",
        "show",
        "--binary",
        "--default-prefix",
        "--no-ext-diff",
        "--no-color",
        "--no-textconv",
        "--include-untracked",
        "-p",
        stash_oid,
        cwd=repo_root,
        text=False,
    ).stdout
    names = git.run_git(
        "stash", "show", "--name-only", "--include-untracked", stash_oid, cwd=repo_root
    ).stdout
    subject = git.run_git("log", "-1", "--format=%s", stash_oid, cwd=repo_root).stdout.strip()

    # A stash records the commit it was taken from; reviewing it on top of the
    # *current* HEAD would fold in unrelated drift and blame it on the stash.
    parent = git.rev_parse(repo_root, f"{stash_oid}^")

    index = ref[len("stash@{") : -1]
    return ReviewTarget(
        kind="stash",
        label=ref,
        slug=f"stash-{index}",
        diff=patch.decode("utf-8", errors="replace"),
        checkout_ref=parent,
        patch=patch or None,
        base=parent,
        intent=(
            f"Stash entry: {subject or '(no message)'}\n\n"
            "Shelved work in progress. There is no PR description — infer the "
            "intent from the change itself."
        ),
        files=[line for line in names.splitlines() if line.strip()],
        trusted_source=TrustedSource(
            local=True, revision=parent, description=f"stash parent for {ref}"
        ),
    )
