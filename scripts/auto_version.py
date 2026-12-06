#!/usr/bin/env python3
"""Bump Magoo's version, update the lockfile, then commit and tag the release.

Usage: ``uv run python scripts/auto_version.py <bootstrap|patch|minor|major>``.
Use ``bootstrap`` once to tag the synchronized initial ``0.1.0`` release
without incrementing it. Use ``--bump-since-tag`` to emit the highest
Conventional Commit bump since the last ``v*`` tag. ``--push`` is only for an
intentional operator action; CI uses an App token and pushes after this script
exits.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterable
from json import loads
from pathlib import Path

from release_preflight import check_versions

ROOT = Path(__file__).resolve().parent.parent
INIT_FILE = ROOT / "src" / "magoo" / "__init__.py"
PYPROJECT_FILE = ROOT / "pyproject.toml"
LOCK_FILE = ROOT / "uv.lock"
_VERSION_RE = re.compile(r'__version__\s*=\s*"(\d+\.\d+\.\d+)"')
_BREAKING_RE = re.compile(r"(?m)^BREAKING[ -]CHANGE:")
_MAJOR_SUBJECT_RE = re.compile(r"^[a-z]+(?:\(.+\))?!:")
_MINOR_SUBJECT_RE = re.compile(r"^(?:feat|update)(?:\(.+\))?:")
_PATCH_SUBJECT_RE = re.compile(
    r"^(?:fix|docs|refactor|chore|style|perf|test|ci|build|revert)(?:\(.+\))?:"
)
INITIAL_VERSION = "0.1.0"


def read_version() -> str:
    """Return the version declared by the package, or stop on malformed input."""
    match = _VERSION_RE.search(INIT_FILE.read_text(encoding="utf-8"))
    if match is None:
        raise RuntimeError(f"Could not read __version__ from {INIT_FILE}")
    return match.group(1)


def bump_version(current: str, bump: str) -> str:
    """Return the next semantic version for *bump*."""
    major, minor, patch = (int(part) for part in current.split("."))
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unknown version bump: {bump}")


def bump_from_messages(messages: Iterable[str]) -> str | None:
    """Return the highest semver bump encoded in complete commit messages."""
    highest: str | None = None
    for message in messages:
        subject = message.splitlines()[0] if message.strip() else ""
        if _BREAKING_RE.search(message) or _MAJOR_SUBJECT_RE.match(subject):
            return "major"
        if _MINOR_SUBJECT_RE.match(subject):
            highest = "minor"
        elif _PATCH_SUBJECT_RE.match(subject) and highest is None:
            highest = "patch"
    return highest


def _git_output(*args: str) -> str:
    """Return stdout from a checked Git command in this repository."""
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def _command_output(command: str, *args: str) -> str:
    """Return stdout from a checked command in this repository."""
    return subprocess.run(
        [command, *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def _git_config(name: str) -> str:
    """Return an optional local Git configuration value."""
    return subprocess.run(
        ["git", "config", "--get", name],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()


def push_remote() -> str:
    """Resolve the remote Git itself would use when pushing the current branch."""
    branch = _git_output("branch", "--show-current").strip()
    for key in (f"branch.{branch}.pushRemote", "remote.pushDefault", f"branch.{branch}.remote"):
        if remote := _git_config(key):
            return remote
    remotes = _git_output("remote").splitlines()
    if "origin" in remotes:
        return "origin"
    if len(remotes) == 1:
        return remotes[0]
    raise RuntimeError("Could not determine a push remote for the release tag")


def release_push_target() -> tuple[str, str]:
    """Find the current branch's configured destination without updating remote refs."""
    branch = _git_output("branch", "--show-current").strip()
    if not branch:
        raise RuntimeError("Pushing a release requires a checked-out branch")
    source = f"refs/heads/{branch}"
    remote = push_remote()
    push_urls = _git_output("remote", "get-url", "--push", "--all", remote).splitlines()
    if len(push_urls) != 1:
        raise RuntimeError("An atomic release push requires one push URL on the selected remote")

    # Porcelain exposes the destination selected by Git's upstream and refspec
    # configuration. The real push below runs the normal pre-push hook once.
    preview = _git_output(
        "push", "--atomic", "--dry-run", "--porcelain", "--no-verify", "--no-follow-tags", remote
    )
    destinations = []
    for line in preview.splitlines():
        fields = line.split("\t")
        if len(fields) == 3:
            local, _, destination = fields[1].partition(":")
            if local == source and destination.startswith("refs/heads/"):
                destinations.append(destination)
    if len(destinations) != 1:
        raise RuntimeError("Configure a single push destination for the current release branch")
    return remote, destinations[0]


def latest_release_tag() -> str | None:
    """Return the latest release tag reachable from HEAD, if a baseline exists."""
    tags = _git_output("tag", "--merged", "HEAD", "--list", "v[0-9]*", "--sort=-version:refname")
    return tags.splitlines()[0] if tags.strip() else None


def bump_since_last_tag() -> str | None:
    """Derive a release bump from every commit after the latest reachable tag.

    No tag means no release baseline, so automation deliberately does nothing
    until the first manually controlled version tag exists.
    """
    latest = latest_release_tag()
    if latest is None:
        return None
    messages = _git_output("log", "-z", "--format=%B", f"{latest}..HEAD").split("\0")
    return bump_from_messages(messages)


def is_ancestor(ancestor: str, descendant: str) -> bool:
    """Return whether *ancestor* is reachable from *descendant*."""
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=ROOT,
        check=False,
    )
    if result.returncode in {0, 1}:
        return result.returncode == 0
    result.check_returncode()
    raise AssertionError("unreachable")


def bump_from_merged_pr_titles(base: str) -> str | None:
    """Return the highest bump from PR titles merged after the latest release.

    Merge and rebase strategies do not reliably preserve a PR title as a Git
    commit subject. The title lint is the repository's Conventional Commit
    contract, so automation queries those titles directly. Each PR's merge
    commit must be between the latest tag and the immutable event checkout,
    which excludes later merges without relying on timestamp granularity.
    """
    latest = latest_release_tag()
    if latest is None:
        return None
    released_commit = _git_output("rev-parse", "--verify", f"refs/tags/{latest}^{{commit}}").strip()
    payload = loads(
        _command_output(
            "gh",
            "pr",
            "list",
            "--base",
            base,
            "--state",
            "merged",
            "--limit",
            "1000",
            "--json",
            "title,mergeCommit",
        )
    )
    if not isinstance(payload, list):
        raise RuntimeError("GitHub returned malformed merged pull request data")

    titles: list[str] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        merge_commit = item.get("mergeCommit")
        if not isinstance(title, str) or not isinstance(merge_commit, dict):
            continue
        merge_oid = merge_commit.get("oid")
        if not isinstance(merge_oid, str) or merge_oid == released_commit:
            continue
        if is_ancestor(released_commit, merge_oid) and is_ancestor(merge_oid, "HEAD"):
            titles.append(title)
    return bump_from_messages(titles)


def replace_once(path: Path, old: str, new: str) -> None:
    """Replace exactly one expected version declaration, failing rather than guessing."""
    content = path.read_text(encoding="utf-8")
    if content.count(old) != 1:
        raise RuntimeError(f"Expected one occurrence of {old!r} in {path}")
    path.write_text(content.replace(old, new, 1), encoding="utf-8")


def update_lockfile() -> None:
    """Refresh the uv lockfile so its project version cannot go stale."""
    if LOCK_FILE.exists():
        subprocess.run(["uv", "lock"], cwd=ROOT, check=True)


def run(*args: str) -> None:
    """Run a git command from the repository root."""
    subprocess.run(["git", *args], cwd=ROOT, check=True)


def tag_exists(tag: str) -> bool:
    """Return whether a local tag already occupies *tag* after fetching remotes."""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode in {0, 1}:
        return result.returncode == 0
    result.check_returncode()
    raise AssertionError("unreachable")


def validate_bootstrap_release() -> tuple[str, str]:
    """Validate the deliberately narrow first-release state without changing Git."""
    branch = _git_output("branch", "--show-current").strip()
    if branch != "main":
        state = "a detached HEAD" if not branch else f"branch {branch!r}"
        raise RuntimeError(f"Initial release bootstrap requires main, found {state}")
    if _git_output("status", "--porcelain").strip():
        raise RuntimeError("Initial release bootstrap requires a clean checkout")

    # Read all three declarations before reaching for the remote. A local
    # version discrepancy must fail before any tag is considered.
    version = check_versions()
    if version != INITIAL_VERSION:
        raise RuntimeError(
            f"Initial release bootstrap is only for {INITIAL_VERSION}; found {version}. "
            "Use patch, minor, or major after a release baseline exists."
        )

    remote = push_remote()
    run("fetch", "--tags", remote, "main")
    head = _git_output("rev-parse", "HEAD").strip()
    remote_main = _git_output("rev-parse", f"{remote}/main").strip()
    if head != remote_main:
        raise RuntimeError(
            "Initial release bootstrap requires "
            f"HEAD ({head}) to match {remote}/main ({remote_main})"
        )

    tag = f"v{version}"
    if tag_exists(tag):
        raise RuntimeError(f"Initial release bootstrap refuses existing or conflicting tag {tag}")
    return remote, tag


def bootstrap_initial_release(*, dry_run: bool, push: bool) -> None:
    """Create the initial annotated tag, pushing it only with explicit operator consent."""
    remote, tag = validate_bootstrap_release()
    print(f"Initial release: {tag}")
    if dry_run:
        return
    run("tag", "-a", tag, "-m", f"Release {tag}")
    if push:
        run("push", remote, f"refs/tags/{tag}")


def main() -> int:
    """Bump, commit, tag, and optionally push a release."""
    if (ROOT / "release-please-config.json").exists():
        print(
            "Releases are prepared in reviewed PRs by Prepare Release. "
            "This legacy script no longer edits managed versions or tags; "
            "see docs/releases.md.",
            file=sys.stderr,
        )
        return 2
    args = sys.argv[1:]
    if args == ["--bump-since-tag"]:
        print(bump_since_last_tag() or "")
        return 0
    if len(args) == 3 and args[0] == "--bump-from-pr-titles" and args[1] == "--base":
        print(bump_from_merged_pr_titles(args[2]) or "")
        return 0
    dry_run = "--dry-run" in args
    push = "--push" in args
    choices = [arg for arg in args if arg not in {"--dry-run", "--push"}]
    if len(choices) != 1 or choices[0] not in {"bootstrap", "patch", "minor", "major"}:
        print(
            "Usage: auto_version.py <bootstrap|patch|minor|major> [--dry-run] [--push] | "
            "--bump-since-tag | --bump-from-pr-titles --base <branch>",
            file=sys.stderr,
        )
        return 2

    if choices[0] == "bootstrap":
        bootstrap_initial_release(dry_run=dry_run, push=push)
        return 0

    current = read_version()
    new = bump_version(current, choices[0])
    print(f"Version: {current} -> {new} ({choices[0]})")
    if dry_run:
        return 0

    push_target = release_push_target() if push else None
    replace_once(INIT_FILE, f'__version__ = "{current}"', f'__version__ = "{new}"')
    replace_once(PYPROJECT_FILE, f'version = "{current}"', f'version = "{new}"')
    update_lockfile()

    staged = [str(INIT_FILE), str(PYPROJECT_FILE)]
    if LOCK_FILE.exists():
        staged.append(str(LOCK_FILE))
    run("add", *staged)
    run("commit", "--only", "-m", f"chore: bump version to v{new}", "--", *staged)
    run("tag", "-a", f"v{new}", "-m", f"Release v{new}")
    if push_target is not None:
        remote, destination = push_target
        tag_ref = f"refs/tags/v{new}"
        run(
            "push",
            "--atomic",
            "--no-follow-tags",
            remote,
            f"{tag_ref}^{{commit}}:{destination}",
            tag_ref,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
