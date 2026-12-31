"""Pull-request target — review a GitHub PR.

Uses ``gh`` for one metadata snapshot, then derives the diff locally from its
base and head OIDs. Fetching commits updates the source repository's object
database and ``FETCH_HEAD`` administration, but leaves its working tree, index,
current branch, and normal branch refs untouched.

Inline review comments are deliberately **not** fetched here. The method reads
them only at Phase 10, because seeing what other reviewers already said anchors
your own findings to theirs — you stop reviewing the code and start agreeing
with the room.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import structlog

from magoo.git import repo as git
from magoo.targets.base import PullRequestIdentity, ReviewTarget, TrustedSource
from magoo.targets.ci import CISnapshot, fetch_ci_snapshot

log = structlog.get_logger(__name__)

_HEX_OID = re.compile(r"[0-9a-fA-F]{7,40}")

_PR_LINK_PATH = re.compile(
    r"/(?P<repository>[A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/pull/(?P<number>[1-9][0-9]*)"
    r"(?:/(?:files|commits|checks|changes)(?:/[^/]+)?)?/?"
)


class GhError(RuntimeError):
    """The GitHub CLI is unavailable or a call failed."""


@dataclass(slots=True)
class PullRequest:
    """The PR metadata magoo needs."""

    number: int
    title: str
    body: str
    base_ref: str
    head_ref: str
    head_sha: str
    base_nwo: str
    hostname: str = "github.com"
    base_sha: str = ""
    is_draft: bool = False
    labels: list[str] | None = None
    ci_snapshot: CISnapshot | None = None
    head_nwo: str | None = None
    viewer_is_author: bool = False
    state: str = ""


def require_gh() -> str:
    """Path to the ``gh`` binary.

    Raises:
        GhError: When it is missing or unauthenticated — both surfaced before a
            worktree is created, so a setup problem never leaves debris behind.
    """
    binary = shutil.which("gh")
    if binary is None:
        raise GhError(
            "The GitHub CLI (`gh`) is required to review a PR but was not found. "
            "Install it from https://cli.github.com, or review a branch instead."
        )
    status = subprocess.run([binary, "auth", "status"], capture_output=True, text=True, check=False)
    if status.returncode != 0:
        raise GhError("`gh` is installed but not authenticated. Run: gh auth login")
    return binary


def _gh_json(binary: str, args: list[str], cwd: Path) -> dict[str, Any]:
    """Run a ``gh`` command expecting JSON on stdout."""
    proc = subprocess.run([binary, *args], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise GhError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    try:
        data: object = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GhError(f"gh {' '.join(args)} returned unparseable JSON") from exc
    if not isinstance(data, dict):
        raise GhError(f"gh {' '.join(args)} returned {type(data).__name__}, expected an object")
    return data


def normalize_pr_reference(reference: int | str) -> str:
    """Accept a positive PR number or an HTTPS GitHub pull request link."""
    value = str(reference).strip()
    if re.fullmatch(r"#?[0-9]+", value) and (number := value.removeprefix("#").lstrip("0")):
        return number

    try:
        parsed = urlsplit(value)
    except ValueError:
        parsed = None
    if (
        parsed is not None
        and parsed.scheme == "https"
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", parsed.netloc)
        and (match := _PR_LINK_PATH.fullmatch(parsed.path))
    ):
        return f"https://{parsed.hostname}/{match['repository']}/pull/{match['number']}"
    raise GhError(
        "Enter a positive PR number or an HTTPS GitHub PR link "
        "(https://github.com/OWNER/REPO/pull/123)."
    )


def fetch_metadata(repo_root: Path, number: int | str) -> PullRequest:
    """Read the PR's metadata via ``gh``."""
    reference = normalize_pr_reference(number)
    binary = require_gh()
    fields = ",".join(
        (
            "number",
            "author",
            "title",
            "body",
            "baseRefName",
            "baseRefOid",
            "headRefName",
            "headRefOid",
            "headRepository",
            "headRepositoryOwner",
            "isDraft",
            "state",
            "labels",
            "url",
        )
    )
    data = _gh_json(binary, ["pr", "view", reference, "--json", fields], repo_root)

    pr_number = int(data["number"])
    hostname, base_nwo = _base_identity_from_url(data.get("url", ""), pr_number)
    author = (data.get("author") or {}).get("login")
    viewer_is_author = False
    if author:
        try:
            viewer = _gh_json(binary, ["api", "--hostname", hostname, "user"], repo_root)
            viewer_is_author = author.casefold() == str(viewer.get("login") or "").casefold()
        except GhError:
            log.info("pr.viewer_unknown", configuration="PR base")
    head_sha = str(data.get("headRefOid") or "")
    head_owner = (data.get("headRepositoryOwner") or {}).get("login")
    head_name = (data.get("headRepository") or {}).get("name")
    ci_snapshot: CISnapshot | None = None
    if _HEX_OID.fullmatch(head_sha):
        try:
            ci_snapshot = fetch_ci_snapshot(
                binary,
                repo_root,
                base_nwo=base_nwo,
                commit_sha=head_sha,
                hostname=hostname,
            )
        except Exception as exc:
            log.warning("pr.ci_snapshot_failed", error=str(exc))
            ci_snapshot = CISnapshot(
                reviewed_commit_sha=head_sha, status="missing", source_error=str(exc)
            )
    return PullRequest(
        number=pr_number,
        state=data.get("state") or "",
        viewer_is_author=viewer_is_author,
        title=data.get("title", ""),
        body=data.get("body") or "",
        base_ref=data.get("baseRefName", ""),
        base_sha=data.get("baseRefOid", ""),
        head_ref=data.get("headRefName", ""),
        head_sha=head_sha,
        base_nwo=base_nwo,
        hostname=hostname,
        is_draft=bool(data.get("isDraft")),
        labels=[label.get("name", "") for label in (data.get("labels") or [])],
        ci_snapshot=ci_snapshot,
        head_nwo=f"{head_owner}/{head_name}" if head_owner and head_name else None,
    )


def _base_identity_from_url(url: object, number: int) -> tuple[str, str]:
    """Return the hostname and repository owning *number* from its PR URL."""
    if not isinstance(url, str):
        raise GhError(f"PR #{number} metadata did not include a canonical URL")
    parsed = urlsplit(url)
    hostname = parsed.hostname
    parts = [part for part in parsed.path.split("/") if part]
    if not hostname:
        raise GhError(f"PR #{number} metadata included a canonical URL without a hostname")
    if len(parts) < 4 or parts[-2:] != ["pull", str(number)]:
        raise GhError(f"PR #{number} metadata included an invalid canonical URL")
    owner, repo = parts[-4], parts[-3]
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", f"{owner}/{repo}"):
        raise GhError(f"PR #{number} metadata did not identify its base repository")
    return hostname, f"{owner}/{repo}"


def resolve(repo_root: Path, number: int | str, base: str | None = None) -> ReviewTarget:
    """Resolve a PR into a reviewable target.

    Args:
        number: A PR number or its full GitHub URL.
        base: Override the comparison base. The target's diff always comes
            from immutable, locally-resolved commits (``git diff
            <base>...<head>``), never from a second live GitHub query. That
            keeps the displayed diff, file list and sandbox checkout aligned
            even when a PR is updated while it is being resolved.

    Raises:
        GhError: If ``gh`` is unavailable or the PR cannot be read.
        GitError: If the head commit, or an overriding base ref, cannot be
            resolved locally.
    """
    meta = fetch_metadata(repo_root, number)
    if not meta.head_sha:
        raise GhError(f"PR #{meta.number} metadata did not include an immutable head OID")
    if base is None and not meta.base_sha:
        raise GhError(f"PR #{meta.number} metadata did not include an immutable base OID")
    transport, cross_repository = _fetch_transport(repo_root, meta)
    checkout_ref = _ensure_commit_local(
        repo_root,
        transport=transport,
        sha=meta.head_sha,
        fallback_ref=f"refs/pull/{meta.number}/head",
        description=f"head commit for PR #{meta.number}",
    )

    # Keep a human-facing ref name in the report while using only the resolved
    # commit below. A raw SHA is reproducible but a poor review summary.
    resolved_base = base or meta.base_ref or git.detect_main_branch(repo_root)

    # `baseRefOid` and `headRefOid` arrive in the same GitHub metadata
    # response. Fetch those exact objects, then derive every review-facing
    # field from them. A later `gh pr diff` query would be a separate mutable
    # snapshot and could describe a newly-pushed head while the worktree still
    # checks out the earlier `headRefOid`.
    # An explicit --base is a new comparison chosen by the user, not the PR's
    # recorded base. It deliberately has no metadata OID, so resolve the named
    # ref once and pin the result below.
    comparison_base_sha = "" if base else meta.base_sha
    resolved_ref = _ensure_commit_local(
        repo_root,
        transport=transport,
        sha=comparison_base_sha,
        fallback_ref=resolved_base,
        description=f"base commit for PR #{meta.number}",
    )
    fork_point = git.merge_base(repo_root, resolved_ref, checkout_ref)
    diff = git.diff_range(repo_root, fork_point, checkout_ref)
    files = git.changed_files(repo_root, fork_point, checkout_ref)

    return ReviewTarget(
        kind="pr",
        label=f"#{meta.number} {meta.title}".strip(),
        slug=f"pr-{meta.number}",
        diff=diff,
        checkout_ref=checkout_ref,
        base=resolved_base,
        intent=_format_intent(meta),
        files=files,
        cross_repository=cross_repository,
        pull_request=PullRequestIdentity(
            number=meta.number,
            base_nwo=meta.base_nwo,
            reviewed_head_sha=meta.head_sha,
            reviewed_base_sha=meta.base_sha,
            hostname=meta.hostname,
            comparison_base_sha=resolved_ref if base and resolved_ref != meta.base_sha else None,
        ),
        ci_snapshot=meta.ci_snapshot,
        metadata={
            "base_ref": meta.base_ref,
            "base_sha": meta.base_sha,
            "comparison_base_sha": resolved_ref,
            "fork_point": fork_point,
            "is_draft": str(meta.is_draft),
            "pr_state": meta.state,
        },
        trusted_source=TrustedSource(
            local=meta.viewer_is_author,
            revision=resolved_ref,
            description=(
                f"explicit comparison base {resolved_base}" if base else f"PR base {resolved_base}"
            ),
        ),
    )


def _fetch_transport(repo_root: Path, meta: PullRequest) -> tuple[str, bool]:
    """Resolve the PR remote and detect a different, identifiable launch repository."""
    expected = (meta.hostname.casefold(), meta.base_nwo.casefold())
    head = (meta.hostname.casefold(), meta.head_nwo.casefold()) if meta.head_nwo else None
    has_remote_identity = False
    matches_head = False
    for name in git.run_git("remote", cwd=repo_root).stdout.splitlines():
        configured = git.run_git(
            "config", "--get", f"remote.{name}.url", cwd=repo_root, check=False
        ).stdout.strip()
        effective = git.run_git("remote", "get-url", "--", name, cwd=repo_root, check=False)
        identities = (_remote_identity(configured), _remote_identity(effective.stdout.strip()))
        if expected in identities:
            return name, False
        matches_head |= head is not None and head in identities
        has_remote_identity |= any(identity is not None for identity in identities)
    return f"https://{meta.hostname}/{meta.base_nwo}.git", has_remote_identity and not matches_head


def _remote_identity(remote: str) -> tuple[str, str] | None:
    if "://" in remote:
        try:
            url = urlsplit(remote)
            host, path = url.hostname, url.path
        except ValueError:
            return None
    else:
        scp = re.fullmatch(r"(?:[^@:/]+@)?([^:/]+):(.+)", remote)
        if scp is None:
            return None
        host, path = scp.groups()
    if host is None:
        return None
    return host.casefold(), path.strip("/").removesuffix(".git").casefold()


def _ensure_commit_local(
    repo_root: Path, *, transport: str, sha: str, fallback_ref: str, description: str
) -> str:
    """Resolve a local commit first, fetching from the PR repository when needed."""
    oid = git.find_commit(repo_root, sha or fallback_ref)
    if oid is not None and (not sha or oid == sha):
        return oid

    fetch: tuple[str, ...] = ("fetch", "--quiet", "--no-tags", "--", transport)
    if transport.startswith("https://"):
        fetch = ("-c", f"credential.{transport}.helper=!gh auth git-credential", *fetch)

    if not sha:
        # Read the result of this fetch even if another process changes FETCH_HEAD.
        ref = f"refs/magoo/fetch/{uuid4().hex}"
        try:
            result = git.run_git(
                *fetch,
                f"{fallback_ref}:{ref}",
                cwd=repo_root,
                check=False,
            )
            if result.returncode == 0 and (oid := git.find_commit(repo_root, ref)):
                return oid
            detail = result.stderr.strip() or "ref did not identify a commit"
        finally:
            git.run_git("update-ref", "-d", ref, cwd=repo_root)
        raise git.GitError(f"Could not fetch {description}: {detail}")

    errors: list[str] = []
    for target in (sha, fallback_ref):
        result = git.run_git(*fetch, target, cwd=repo_root, check=False)
        if git.find_commit(repo_root, sha) == sha:
            return sha
        if result.stderr.strip():
            errors.append(result.stderr.strip())

    detail = errors[-1] if errors else "the expected commit was not fetched"
    raise git.GitError(f"Could not fetch {description}: {detail}")


def _format_intent(meta: PullRequest) -> str:
    """What the author claims the change does."""
    parts = [f"# {meta.title}"]
    if meta.is_draft:
        parts.append("_(draft PR)_")
    if meta.labels:
        parts.append(f"Labels: {', '.join(label for label in meta.labels if label)}")
    parts.append(f"Merging `{meta.head_ref}` → `{meta.base_ref}`")
    parts.append("")
    parts.append(meta.body.strip() or "_(no description)_")
    return "\n".join(parts)
