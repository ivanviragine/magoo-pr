"""The safety property: reviewing never touches the user's repository.

This is magoo's central promise, and the one whose violation is unrecoverable —
a review that stashes your work and then crashes has cost you the work. So the
assertion is deliberately blunt: capture the complete observable state of the
source repo before and after, and require byte equality.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import git

from magoo.sandbox.worktree import Sandbox, create_detached_worktree


def repo_state(root: Path) -> dict[str, str]:
    """Everything about the repo a review must not disturb."""
    return {
        "head": git("rev-parse", "HEAD", cwd=root).strip(),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD", cwd=root).strip(),
        "status": git("status", "--porcelain", "--untracked-files=all", cwd=root),
        "stash": git("stash", "list", cwd=root),
        "branches": git("branch", "--list", cwd=root),
        "index": git("diff", "--cached", cwd=root),
        "worktree_diff": git("diff", cwd=root),
    }


def test_review_sandbox_leaves_clean_repo_untouched(repo_with_branch: Path, tmp_path: Path) -> None:
    before = repo_state(repo_with_branch)

    sandbox_path = tmp_path / "sandbox"
    create_detached_worktree(repo_with_branch, sandbox_path, "feature")
    sandbox = Sandbox(path=sandbox_path, repo_root=repo_with_branch)
    try:
        assert (sandbox_path / "util.py").is_file(), "sandbox should carry the branch's files"
        assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=sandbox_path).strip() == "HEAD"
        assert git("branch", "--list", cwd=repo_with_branch) == before["branches"]
        (sandbox_path / "app.py").write_text("# review edit\n", encoding="utf-8")
        (sandbox_path / "scratch.txt").write_text("notes\n", encoding="utf-8")
    finally:
        sandbox.cleanup()

    assert not sandbox_path.exists()
    assert repo_state(repo_with_branch) == before


def test_review_sandbox_leaves_dirty_repo_untouched(repo_with_branch: Path, tmp_path: Path) -> None:
    """The case that matters: uncommitted work must survive verbatim.

    Staged, unstaged and untracked changes are all present, because each is lost
    by a different mistake (a stash, a checkout, a clean).
    """
    (repo_with_branch / "app.py").write_text("# unstaged edit\n", encoding="utf-8")
    (repo_with_branch / "staged.py").write_text("# staged\n", encoding="utf-8")
    git("add", "staged.py", cwd=repo_with_branch)
    (repo_with_branch / "untracked.py").write_text("# untracked\n", encoding="utf-8")

    before = repo_state(repo_with_branch)
    unstaged_content = (repo_with_branch / "app.py").read_text(encoding="utf-8")

    sandbox_path = tmp_path / "sandbox"
    create_detached_worktree(repo_with_branch, sandbox_path, "feature")
    Sandbox(path=sandbox_path, repo_root=repo_with_branch).cleanup()

    assert repo_state(repo_with_branch) == before
    assert (repo_with_branch / "app.py").read_text(encoding="utf-8") == unstaged_content
    assert (repo_with_branch / "untracked.py").is_file()
    assert git("stash", "list", cwd=repo_with_branch) == "", "no stash may ever be created"


def test_keep_worktree_preserves_the_sandbox(repo_with_branch: Path, tmp_path: Path) -> None:
    sandbox_path = tmp_path / "sandbox"
    create_detached_worktree(repo_with_branch, sandbox_path, "feature")
    Sandbox(path=sandbox_path, repo_root=repo_with_branch, keep=True).cleanup()

    assert sandbox_path.is_dir(), "--keep-worktree must leave the sandbox in place"
    # Clean up for real so the test doesn't leak a registered worktree.
    Sandbox(path=sandbox_path, repo_root=repo_with_branch).cleanup()


@pytest.mark.parametrize("bad_ref", ["does-not-exist", "refs/heads/nope"])
def test_unknown_ref_fails_before_touching_anything(
    repo_with_branch: Path, tmp_path: Path, bad_ref: str
) -> None:
    from magoo.git.repo import GitError

    before = repo_state(repo_with_branch)
    with pytest.raises(GitError):
        create_detached_worktree(repo_with_branch, tmp_path / "sandbox", bad_ref)
    assert repo_state(repo_with_branch) == before
