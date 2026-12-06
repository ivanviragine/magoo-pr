"""Regression coverage for the deterministic release-version helper."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from subprocess import CalledProcessError

import pytest
from tests.conftest import git

_SCRIPT = Path(__file__).parents[1] / "scripts" / "auto_version.py"
sys.path.insert(0, str(_SCRIPT.parent))
_SPEC = importlib.util.spec_from_file_location("magoo_auto_version", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
versioning = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(versioning)


@pytest.fixture(autouse=True)
def unmanaged_legacy_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise legacy standalone helpers outside the managed repository."""
    monkeypatch.setattr(versioning, "ROOT", tmp_path)


@pytest.mark.parametrize(
    ("bump", "expected"),
    [("patch", "1.2.4"), ("minor", "1.3.0"), ("major", "2.0.0")],
)
def test_bump_version_is_semver_deterministic(bump: str, expected: str) -> None:
    assert versioning.bump_version("1.2.3", bump) == expected


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (["fix: correct a regression"], "patch"),
        (["fix: correct a regression", "feat: add a target"], "minor"),
        (["feat: add a target", "fix!: change the output schema"], "major"),
        (["feat: add a target\n\nBREAKING CHANGE: old config is removed"], "major"),
        (["ordinary maintenance commit"], None),
    ],
)
def test_bump_from_messages_uses_the_highest_conventional_commit(
    messages: list[str], expected: str | None
) -> None:
    assert versioning.bump_from_messages(messages) == expected


def test_bump_since_last_tag_uses_every_commit_after_the_latest_tag(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(versioning, "ROOT", repo)
    git("tag", "v0.2.0", cwd=repo)
    git("commit", "--allow-empty", "-qm", "feat: add a target", cwd=repo)
    git("commit", "--allow-empty", "-qm", "fix: correct a regression", cwd=repo)

    assert versioning.bump_since_last_tag() == "minor"


def test_bump_since_last_tag_skips_automation_without_a_release_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(versioning, "_git_output", lambda *_: "")

    assert versioning.bump_since_last_tag() is None


def test_bump_from_merged_pr_titles_uses_only_prs_in_the_release_ancestry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(versioning, "latest_release_tag", lambda: "v0.1.0")
    monkeypatch.setattr(versioning, "_git_output", lambda *_: "tagged\n")
    payload = [
        {"title": "feat: already released", "mergeCommit": {"oid": "before-tag"}},
        {"title": "fix: corrected regression", "mergeCommit": {"oid": "patch"}},
        {"title": "feat: add a target", "mergeCommit": {"oid": "feature"}},
        {"title": "fix!: later breaking change", "mergeCommit": {"oid": "later"}},
    ]
    calls: list[tuple[str, ...]] = []

    def command_output(command: str, *args: str) -> str:
        calls.append((command, *args))
        return json.dumps(payload)

    monkeypatch.setattr(versioning, "_command_output", command_output)
    ancestry = {
        ("tagged", "before-tag"): False,
        ("tagged", "patch"): True,
        ("patch", "HEAD"): True,
        ("tagged", "feature"): True,
        ("feature", "HEAD"): True,
        ("tagged", "later"): True,
        ("later", "HEAD"): False,
    }
    monkeypatch.setattr(versioning, "is_ancestor", lambda *args: ancestry[args])

    assert versioning.bump_from_merged_pr_titles("main") == "minor"
    assert calls == [
        (
            "gh",
            "pr",
            "list",
            "--base",
            "main",
            "--state",
            "merged",
            "--limit",
            "1000",
            "--json",
            "title,mergeCommit",
        )
    ]


@pytest.mark.parametrize("annotated", [False, True])
def test_pr_title_bump_excludes_the_tagged_merge_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, annotated: bool
) -> None:
    released = git("rev-parse", "HEAD", cwd=repo).strip()
    if annotated:
        git("tag", "-a", "v0.1.0", "-m", "Initial release", cwd=repo)
    else:
        git("tag", "v0.1.0", cwd=repo)
    git("commit", "--allow-empty", "-qm", "fix: patch", cwd=repo)
    patch = git("rev-parse", "HEAD", cwd=repo).strip()
    payload = [
        {"title": "feat!: first version", "mergeCommit": {"oid": released}},
        {"title": "fix: patch", "mergeCommit": {"oid": patch}},
    ]
    monkeypatch.setattr(versioning, "ROOT", repo)
    monkeypatch.setattr(versioning, "_command_output", lambda *_: json.dumps(payload))

    assert versioning.bump_from_merged_pr_titles("main") == "patch"


def test_push_remote_prefers_the_current_branch_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(versioning, "_git_output", lambda *_: "main\n")
    monkeypatch.setattr(
        versioning,
        "_git_config",
        lambda key: "releases" if key == "branch.main.pushRemote" else "",
    )

    assert versioning.push_remote() == "releases"


def test_push_remote_falls_back_to_origin_with_multiple_remotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def git_output(*args: str) -> str:
        if args == ("branch", "--show-current"):
            return "release\n"
        assert args == ("remote",)
        return "backup\norigin\n"

    monkeypatch.setattr(versioning, "_git_output", git_output)
    monkeypatch.setattr(versioning, "_git_config", lambda _: "")

    assert versioning.push_remote() == "origin"


def test_main_commits_only_version_files_and_pushes_branch_and_new_tag_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    init_file = tmp_path / "__init__.py"
    project_file = tmp_path / "pyproject.toml"
    lock_file = tmp_path / "uv.lock"
    lock_file.touch()
    monkeypatch.setattr(versioning, "INIT_FILE", init_file)
    monkeypatch.setattr(versioning, "PYPROJECT_FILE", project_file)
    monkeypatch.setattr(versioning, "LOCK_FILE", lock_file)
    monkeypatch.setattr(versioning, "read_version", lambda: "1.2.3")
    monkeypatch.setattr(versioning, "replace_once", lambda *_: None)
    monkeypatch.setattr(versioning, "update_lockfile", lambda: None)
    monkeypatch.setattr(versioning, "release_push_target", lambda: ("origin", "refs/heads/main"))
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "patch", "--push"])
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(versioning, "run", lambda *args: commands.append(args))

    assert versioning.main() == 0
    staged = (str(init_file), str(project_file), str(lock_file))
    assert commands == [
        ("add", *staged),
        ("commit", "--only", "-m", "chore: bump version to v1.2.4", "--", *staged),
        ("tag", "-a", "v1.2.4", "-m", "Release v1.2.4"),
        (
            "push",
            "--atomic",
            "--no-follow-tags",
            "origin",
            "refs/tags/v1.2.4^{commit}:refs/heads/main",
            "refs/tags/v1.2.4",
        ),
    ]


@pytest.mark.parametrize("tag_conflict", [False, True])
def test_local_release_push_is_atomic_and_uses_the_configured_branch(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag_conflict: bool
) -> None:
    remote = tmp_path / "release.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "add", "origin", str(remote), cwd=repo)
    git("config", "push.default", "upstream", cwd=repo)
    git("config", "push.followTags", "true", cwd=repo)
    git("config", "tag.gpgSign", "false", cwd=repo)
    init_file = repo / "__init__.py"
    init_file.write_text('__version__ = "1.2.3"\n')
    project_file = repo / "pyproject.toml"
    project_file.write_text('[project]\nversion = "1.2.3"\n')
    git("add", str(init_file), str(project_file), cwd=repo)
    git("commit", "-qm", "Set up release", cwd=repo)
    git("push", "-u", "origin", "main:stable", cwd=repo)
    old_head = git("rev-parse", "refs/heads/stable", cwd=remote)
    if tag_conflict:
        git("tag", "v1.2.4", old_head.strip(), cwd=remote)
    git("tag", "-a", "unrelated", "-m", "Unrelated tag", cwd=repo)

    monkeypatch.setattr(versioning, "ROOT", repo)
    monkeypatch.setattr(versioning, "INIT_FILE", init_file)
    monkeypatch.setattr(versioning, "PYPROJECT_FILE", project_file)
    monkeypatch.setattr(versioning, "LOCK_FILE", repo / "uv.lock")
    monkeypatch.setattr(versioning, "update_lockfile", lambda: None)
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "patch", "--push"])

    if tag_conflict:
        with pytest.raises(CalledProcessError):
            versioning.main()
        expected_head = old_head
    else:
        assert versioning.main() == 0
        expected_head = git("rev-parse", "HEAD", cwd=repo)
    assert git("rev-parse", "refs/heads/stable", cwd=remote) == expected_head
    assert git("tag", "--list", "unrelated", cwd=remote) == ""
    if tag_conflict:
        assert git("rev-parse", "refs/tags/v1.2.4", cwd=remote) == old_head
    else:
        assert git("tag", "--list", cwd=remote).strip() == "v1.2.4"
        assert git("rev-parse", "v1.2.4^{commit}", cwd=remote) == expected_head


def test_replace_once_refuses_ambiguous_version_declarations(tmp_path: Path) -> None:
    target = tmp_path / "version.txt"
    target.write_text('version = "1.2.3"\nversion = "1.2.3"\n', encoding="utf-8")

    with pytest.raises(RuntimeError, match="Expected one occurrence"):
        versioning.replace_once(target, 'version = "1.2.3"', 'version = "1.2.4"')


def _bootstrap_git_output(*args: str) -> str:
    values = {
        ("branch", "--show-current"): "main\n",
        ("status", "--porcelain"): "",
        ("rev-parse", "HEAD"): "abc123\n",
        ("rev-parse", "origin/main"): "abc123\n",
    }
    return values[args]


def test_bootstrap_tags_the_current_initial_version_without_bumping_or_pushing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(versioning, "_git_output", _bootstrap_git_output)
    monkeypatch.setattr(versioning, "check_versions", lambda: "0.1.0")
    monkeypatch.setattr(versioning, "push_remote", lambda: "origin")
    monkeypatch.setattr(versioning, "tag_exists", lambda _: False)
    monkeypatch.setattr(versioning, "run", lambda *args: commands.append(args))
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "bootstrap"])

    assert versioning.main() == 0
    assert commands == [
        ("fetch", "--tags", "origin", "main"),
        ("tag", "-a", "v0.1.0", "-m", "Release v0.1.0"),
    ]


def test_bootstrap_dry_run_validates_but_leaves_no_tag_or_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(versioning, "_git_output", _bootstrap_git_output)
    monkeypatch.setattr(versioning, "check_versions", lambda: "0.1.0")
    monkeypatch.setattr(versioning, "push_remote", lambda: "origin")
    monkeypatch.setattr(versioning, "tag_exists", lambda _: False)
    monkeypatch.setattr(versioning, "run", lambda *args: commands.append(args))
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "bootstrap", "--dry-run"])

    assert versioning.main() == 0
    assert commands == [("fetch", "--tags", "origin", "main")]


@pytest.mark.parametrize(
    ("git_output", "message"),
    [
        (
            lambda *_: "",
            "requires main, found a detached HEAD",
        ),
        (
            lambda *args: "main\n" if args == ("branch", "--show-current") else "M README.md\n",
            "requires a clean checkout",
        ),
    ],
)
def test_bootstrap_refuses_detached_or_dirty_checkout(
    monkeypatch: pytest.MonkeyPatch, git_output, message: str
) -> None:
    monkeypatch.setattr(versioning, "_git_output", git_output)
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "bootstrap"])

    with pytest.raises(RuntimeError, match=message):
        versioning.main()


def test_bootstrap_refuses_a_stale_remote_main(monkeypatch: pytest.MonkeyPatch) -> None:
    def git_output(*args: str) -> str:
        if args == ("rev-parse", "origin/main"):
            return "remote-sha\n"
        return _bootstrap_git_output(*args)

    monkeypatch.setattr(versioning, "_git_output", git_output)
    monkeypatch.setattr(versioning, "check_versions", lambda: "0.1.0")
    monkeypatch.setattr(versioning, "push_remote", lambda: "origin")
    monkeypatch.setattr(versioning, "run", lambda *_: None)
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "bootstrap"])

    with pytest.raises(RuntimeError, match="requires HEAD"):
        versioning.main()


def test_bootstrap_refuses_an_existing_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(versioning, "_git_output", _bootstrap_git_output)
    monkeypatch.setattr(versioning, "check_versions", lambda: "0.1.0")
    monkeypatch.setattr(versioning, "push_remote", lambda: "origin")
    monkeypatch.setattr(versioning, "run", lambda *_: None)
    monkeypatch.setattr(versioning, "tag_exists", lambda _: True)
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "bootstrap"])

    with pytest.raises(RuntimeError, match="refuses existing or conflicting tag"):
        versioning.main()


def test_bootstrap_pushes_only_the_new_tag_when_explicitly_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(versioning, "_git_output", _bootstrap_git_output)
    monkeypatch.setattr(versioning, "check_versions", lambda: "0.1.0")
    monkeypatch.setattr(versioning, "push_remote", lambda: "origin")
    monkeypatch.setattr(versioning, "tag_exists", lambda _: False)
    monkeypatch.setattr(versioning, "run", lambda *args: commands.append(args))
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", "bootstrap", "--push"])

    assert versioning.main() == 0
    assert commands[-1] == ("push", "origin", "refs/tags/v0.1.0")


@pytest.mark.parametrize("argument", ["patch", "bootstrap", "--bump-since-tag"])
def test_managed_repository_refuses_legacy_version_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argument: str
) -> None:
    (tmp_path / "release-please-config.json").write_text("{}")
    monkeypatch.setattr(versioning.sys, "argv", ["auto_version.py", argument])
    monkeypatch.setattr(
        versioning, "run", lambda *args: pytest.fail("Legacy release must not run Git")
    )
    assert versioning.main() == 2
