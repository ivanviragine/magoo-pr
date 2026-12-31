"""PR target resolution, including immutable base/head snapshots.

`gh pr diff` is a live query and has no base-override flag. The target instead
uses the base/head OIDs returned in one metadata response and derives every
review-facing field locally. An explicit ``--base`` resolves and pins that ref
before comparison.

``gh`` itself is never invoked: ``require_gh`` and ``fetch_metadata`` are
monkeypatched so these tests need no real GitHub PR, only a local git remote.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import configure_git_identity, git

from magoo.git.repo import ref_exists
from magoo.targets import pr as pr_target
from magoo.targets.pr import PullRequest


@pytest.mark.parametrize(
    ("url", "head_owner", "head_repo", "expected_host", "expected_base"),
    [
        ("https://github.com/acme/demo/pull/7", "acme", "demo", "github.com", "acme/demo"),
        (
            "https://git.acme.test/acme/demo/pull/7",
            "contributor",
            "fork",
            "git.acme.test",
            "acme/demo",
        ),
    ],
)
def test_metadata_uses_the_repository_that_owns_the_pr_number(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    head_owner: str,
    head_repo: str,
    expected_host: str,
    expected_base: str,
) -> None:
    monkeypatch.setattr(pr_target, "require_gh", lambda: "gh")
    monkeypatch.setattr(
        pr_target,
        "_gh_json",
        lambda *a, **k: {
            "number": 7,
            "title": "From a fork",
            "url": url,
            "headRepositoryOwner": {"login": head_owner},
            "headRepository": {"name": head_repo},
            "headRefOid": "head-sha",
            "baseRefOid": "base-sha",
        },
    )

    metadata = pr_target.fetch_metadata(repo, 7)

    assert metadata.base_nwo == expected_base
    assert metadata.hostname == expected_host
    assert metadata.head_nwo == f"{head_owner}/{head_repo}"


@pytest.mark.parametrize("viewer,own", [("Andy", True), ("other", False), (None, False)])
def test_only_the_authenticated_author_uses_the_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch, viewer: str | None, own: bool
) -> None:
    monkeypatch.setattr(pr_target, "require_gh", lambda: "gh")
    head = git("rev-parse", "HEAD", cwd=repo).strip()

    def gh(_binary: str, args: list[str], _root: Path) -> dict[str, object]:
        if args[0] == "pr":
            return {
                "number": 7,
                "url": "https://git.example.com/owner/repo/pull/7",
                "author": {"login": "andy"},
                "headRefOid": head,
                "baseRefOid": head,
                "baseRefName": "main",
            }
        assert args == ["api", "--hostname", "git.example.com", "user"]
        if viewer is None:
            raise pr_target.GhError("no user")
        return {"login": viewer}

    monkeypatch.setattr(pr_target, "_gh_json", gh)
    monkeypatch.setattr(pr_target, "fetch_ci_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(pr_target, "_fetch_transport", lambda *args: ("origin", False))
    target = pr_target.resolve(repo, 7)
    assert target.trusted_source.local is own
    assert target.trusted_source.revision == head


def test_fetch_metadata_passes_the_pr_link_to_gh(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical_url = "https://git.acme.test/acme/demo/pull/7"
    monkeypatch.setattr(pr_target, "require_gh", lambda: "gh")

    def fake_gh(binary: str, args: list[str], cwd: Path) -> dict[str, object]:
        assert binary == "gh" and cwd == repo
        assert args[:4] == ["pr", "view", canonical_url, "--json"]
        return {"number": 7, "url": canonical_url}

    monkeypatch.setattr(pr_target, "_gh_json", fake_gh)
    metadata = pr_target.fetch_metadata(repo, f"{canonical_url}/files?diff=unified#diff-abc")
    assert (metadata.hostname, metadata.base_nwo, metadata.number) == (
        "git.acme.test",
        "acme/demo",
        7,
    )


@pytest.mark.parametrize(
    ("launch", "cross_repository"),
    [
        ("acme/flow-manager", True),
        ("acme/demo", False),
        ("contributor/fork", False),
    ],
)
def test_pr_detects_a_different_launch_repository(
    repo_with_branch: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch: str,
    cross_repository: bool,
) -> None:
    root = repo_with_branch
    git("remote", "add", "origin", f"git@github.com:{launch}.git", cwd=root)
    _stub_pr(
        monkeypatch,
        head_sha=git("rev-parse", "feature", cwd=root).strip(),
        base_sha=git("rev-parse", "main", cwd=root).strip(),
        head_nwo="contributor/fork",
    )

    assert pr_target.resolve(root, 7).cross_repository is cross_repository


@pytest.mark.parametrize(
    "reference",
    [
        "0",
        "#0",
        "##12",
        "#12abc",
        "main",
        "http://github.com/acme/demo/pull/7",
        "https://github.com/acme/demo/issues/7",
        "https://name@github.com/acme/demo/pull/7",
    ],
)
def test_invalid_pr_references_are_rejected(reference: str) -> None:
    with pytest.raises(pr_target.GhError, match="positive PR number or an HTTPS GitHub PR link"):
        pr_target.normalize_pr_reference(reference)


@pytest.fixture
def repo_with_remote_develop(repo: Path, tmp_path: Path) -> Path:
    """`repo`, with an `origin` remote carrying a `develop` branch not yet fetched.

    `develop` adds a file that must NOT leak into a diff computed against it —
    the signal that the override actually ran a local three-dot comparison
    rather than silently falling back to something else.
    """
    bare = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(repo), str(bare), cwd=tmp_path)
    canonical = "https://github.com/acme/demo.git"
    git("config", f"url.{bare}.insteadOf", canonical, cwd=repo)
    git("remote", "add", "origin", canonical, cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)

    other = tmp_path / "other-checkout"
    git("clone", "-q", str(bare), str(other), cwd=tmp_path)
    configure_git_identity(other)
    git("checkout", "-q", "-b", "develop", cwd=other)
    (other / "unrelated.py").write_text("UNRELATED = 1\n", encoding="utf-8")
    git("add", "-A", cwd=other)
    git("commit", "-qm", "seed develop with unrelated work", cwd=other)
    git("push", "-q", "origin", "develop", cwd=other)

    return repo


@pytest.fixture
def fake_pr_head(repo_with_remote_develop: Path) -> str:
    """A commit on its own branch, standing in for a fetched PR head."""
    repo = repo_with_remote_develop
    git("checkout", "-q", "-b", "pr-head", cwd=repo)
    (repo / "feature.py").write_text("FEATURE = True\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "add feature", cwd=repo)
    sha = git("rev-parse", "HEAD", cwd=repo).strip()
    git("checkout", "-q", "main", cwd=repo)
    return sha


@pytest.fixture
def develop_tip_sha(repo_with_remote_develop: Path, tmp_path: Path) -> str:
    """The commit `develop` points to on the bare `origin`, for fetch verification.

    Depends on ``repo_with_remote_develop`` explicitly (not just the shared
    ``tmp_path``) so it runs after the bare remote and its `develop` branch
    actually exist.

    `git fetch origin develop` (a one-off ref on the command line, not the
    configured refspec) updates ``FETCH_HEAD`` only — it does not create a
    local `develop` branch. So "the fetch happened" is verified by resolving
    ``FETCH_HEAD``, not by ``develop`` becoming a resolvable name.
    """
    return git("rev-parse", "refs/heads/develop", cwd=tmp_path / "origin.git").strip()


def _stub_pr(
    monkeypatch: pytest.MonkeyPatch,
    *,
    head_sha: str,
    base_ref: str = "main",
    base_sha: str = "",
    head_nwo: str | None = None,
) -> None:
    monkeypatch.setattr(pr_target, "require_gh", lambda: "gh")
    monkeypatch.setattr(
        pr_target,
        "fetch_metadata",
        lambda repo_root, number: PullRequest(
            number=number,
            title="Add feature",
            body="",
            base_ref=base_ref,
            head_ref="pr-head",
            head_sha=head_sha,
            base_nwo="acme/demo",
            base_sha=base_sha,
            head_nwo=head_nwo,
        ),
    )


def test_base_override_computes_a_local_diff(
    repo_with_remote_develop: Path,
    fake_pr_head: str,
    develop_tip_sha: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The head's own change is present; the override base's unrelated file is not."""
    main_sha = git("rev-parse", "main", cwd=repo_with_remote_develop).strip()
    _stub_pr(monkeypatch, head_sha=fake_pr_head, base_sha=main_sha)

    target = pr_target.resolve(repo_with_remote_develop, number=7, base="develop")

    assert target.base == "develop", "the human-readable name should be shown, not a raw sha"
    assert "feature.py" in target.files
    assert "unrelated.py" not in target.files, "develop's own history must not leak into the diff"
    assert "FEATURE = True" in target.diff
    assert target.trusted_source.revision == develop_tip_sha
    assert target.metadata["comparison_base_sha"] == develop_tip_sha
    assert target.pull_request is not None
    assert target.pull_request.base_nwo == "acme/demo"
    assert target.pull_request.number == 7
    assert target.pull_request.reviewed_head_sha == fake_pr_head
    assert target.pull_request.reviewed_base_sha == main_sha
    assert target.pull_request.comparison_base_sha == develop_tip_sha
    assert target.pull_request.hostname == "github.com"


def test_base_override_fetches_a_remote_only_ref(
    repo_with_remote_develop: Path,
    fake_pr_head: str,
    develop_tip_sha: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`develop` exists only on origin at fixture setup; resolving --base must fetch it.

    A one-off `git fetch origin develop` updates FETCH_HEAD, not a local
    `develop` branch — so "the fetch happened" is checked via FETCH_HEAD
    matching the remote's actual tip, not via `develop` resolving by name.
    """
    assert not ref_exists(repo_with_remote_develop, "develop"), "fixture precondition"
    _stub_pr(monkeypatch, head_sha=fake_pr_head)

    target = pr_target.resolve(repo_with_remote_develop, number=7, base="develop")

    fetch_head = git("rev-parse", "FETCH_HEAD", cwd=repo_with_remote_develop).strip()
    assert fetch_head == develop_tip_sha, "override base should have been fetched from origin"
    assert target.trusted_source.revision == develop_tip_sha


def test_unknown_base_override_raises(
    repo_with_remote_develop: Path, fake_pr_head: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.git.repo import GitError

    _stub_pr(monkeypatch, head_sha=fake_pr_head)

    with pytest.raises(GitError, match="Could not fetch base commit"):
        pr_target.resolve(repo_with_remote_develop, number=7, base="no-such-branch")


def test_no_override_uses_the_prs_pinned_base_and_never_queries_a_live_diff(
    repo_with_remote_develop: Path, fake_pr_head: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default must not race a later `gh pr diff` response against its checkout."""
    main_sha = git("rev-parse", "main", cwd=repo_with_remote_develop).strip()
    _stub_pr(monkeypatch, head_sha=fake_pr_head, base_ref="main", base_sha=main_sha)
    monkeypatch.setattr(
        pr_target,
        "_gh_json",
        lambda *args, **kwargs: pytest.fail("PR resolution must not make another gh query"),
    )

    target = pr_target.resolve(repo_with_remote_develop, number=7, base=None)

    assert target.base == "main"
    assert target.checkout_ref == fake_pr_head
    assert target.metadata["base_sha"] == main_sha
    assert target.trusted_source.revision == main_sha
    assert target.pull_request is not None
    assert target.pull_request.reviewed_base_sha == main_sha
    assert target.files == ["feature.py"]
    assert "FEATURE = True" in target.diff


def test_no_override_refuses_metadata_without_a_pinned_base(
    repo_with_remote_develop: Path, fake_pr_head: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mutable base-ref fallback would recreate the default PR snapshot race."""
    _stub_pr(monkeypatch, head_sha=fake_pr_head, base_ref="main", base_sha="")

    with pytest.raises(pr_target.GhError, match="immutable base OID"):
        pr_target.resolve(repo_with_remote_develop, number=7)


def test_refuses_metadata_without_a_pinned_head(
    repo_with_remote_develop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pr(monkeypatch, head_sha="", base_ref="main")

    with pytest.raises(pr_target.GhError, match="immutable head OID"):
        pr_target.resolve(repo_with_remote_develop, number=7, base="main")


def test_ref_exists_rejects_missing_full_sha_and_fetches_remote_base_oid(
    repo_with_remote_develop: Path, fake_pr_head: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing 40-char SHAs must not short-circuit `_ensure_commit_local` before `git fetch`."""
    assert not ref_exists(repo_with_remote_develop, "0" * 40)

    # `develop` exists only on the bare `origin` remote in this fixture.
    remote_dir = repo_with_remote_develop.parent / "origin.git"
    remote_develop_sha = git("rev-parse", "refs/heads/develop", cwd=remote_dir).strip()
    assert not ref_exists(repo_with_remote_develop, remote_develop_sha)

    _stub_pr(
        monkeypatch,
        head_sha=fake_pr_head,
        base_ref="develop",
        base_sha=remote_develop_sha,
    )
    target = pr_target.resolve(repo_with_remote_develop, number=7, base=None)
    assert target.metadata["base_sha"] == remote_develop_sha
    assert ref_exists(repo_with_remote_develop, remote_develop_sha)


@pytest.mark.parametrize("base", ["develop", "develop~1", "main"])
def test_explicit_base_is_resolved_locally_before_any_fetch(
    repo_with_remote_develop: Path, fake_pr_head: str, monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    repo = repo_with_remote_develop
    git("branch", "develop", fake_pr_head, cwd=repo)
    git("remote", "remove", "origin", cwd=repo)
    main_sha = git("rev-parse", "main", cwd=repo).strip()
    _stub_pr(monkeypatch, head_sha=fake_pr_head, base_sha=main_sha)
    expected = git("rev-parse", base, cwd=repo).strip()

    resolved = pr_target.resolve(repo, number=7, base=base)

    assert resolved.trusted_source.revision == expected
    assert resolved.pull_request is not None
    assert resolved.pull_request.reviewed_base_sha == main_sha
    assert resolved.pull_request.comparison_base_sha == (expected if expected != main_sha else None)


def test_fetches_missing_pr_objects_from_non_origin_base_repository(
    repo_with_remote_develop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = repo_with_remote_develop
    upstream_checkout = tmp_path / "other-checkout"
    git("checkout", "-q", "-b", "pr-head", cwd=upstream_checkout)
    (upstream_checkout / "feature.py").write_text("FEATURE = True\n", encoding="utf-8")
    git("add", "feature.py", cwd=upstream_checkout)
    git("commit", "-qm", "PR change", cwd=upstream_checkout)
    git("push", "-q", "origin", "HEAD:refs/pull/7/head", cwd=upstream_checkout)
    head = git("rev-parse", "HEAD", cwd=upstream_checkout).strip()
    base = git("rev-parse", "develop", cwd=upstream_checkout).strip()
    git("remote", "rename", "origin", "base-project", cwd=repo)
    fork = tmp_path / "fork.git"
    git("clone", "-q", "--bare", str(repo), str(fork), cwd=tmp_path)
    git("remote", "add", "origin", str(fork), cwd=repo)
    _stub_pr(monkeypatch, head_sha=head, base_ref="develop", base_sha=base)
    assert not ref_exists(repo, head)
    assert not ref_exists(repo, base)

    target = pr_target.resolve(repo, number=7)

    assert target.checkout_ref == head
    assert target.trusted_source.revision == base
    assert target.files == ["feature.py"]
    assert git("branch", "--show-current", cwd=repo).strip() == "main"


def test_fetch_ci_snapshot_distinguishes_passing_failing_stale_and_missing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    from magoo.targets import ci as ci_mod

    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    other_sha = "0000000000000000000000000000000000000001"
    check_runs_pages = [
        {
            "total_count": 4,
            "check_runs": [
                {
                    "name": "CI/test (3.13)",
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": "https://github.com/acme/demo/runs/1",
                    "output": {"title": "301 passed", "summary": "All unit tests passed."},
                    "completed_at": "2026-12-02T10:00:00Z",
                },
                {
                    "name": "CI/typecheck",
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "failure",
                    "html_url": "https://github.com/acme/demo/runs/2",
                    "output": {"title": "mypy failed", "summary": "app.py:6 incompatible types"},
                    "completed_at": "2026-12-02T10:00:05Z",
                },
            ],
        },
        {
            "total_count": 4,
            "check_runs": [
                {
                    "name": "CI/lint",
                    "head_sha": sha,
                    "status": "in_progress",
                    "conclusion": None,
                    "html_url": "https://github.com/acme/demo/runs/3",
                    "completed_at": "",
                },
                {
                    "name": "CI/old-run",
                    "head_sha": other_sha,
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": "https://github.com/acme/demo/runs/4",
                    "completed_at": "2026-12-01T10:00:00Z",
                },
            ],
        },
    ]
    commit_status = [
        {
            "sha": sha,
            "statuses": [
                {
                    "context": "buildkite/e2e",
                    "state": "success",
                    "target_url": "javascript:alert(1)",
                    "description": "E2E passed",
                    "updated_at": "2026-12-02T10:01:00Z",
                },
            ],
        },
        {
            "sha": sha,
            "statuses": [
                {
                    "context": "deploy/preview",
                    "state": "pending",
                    "target_url": "https://ci.example.test/1",
                    "description": "Deploying",
                    "updated_at": "2026-12-02T10:01:05Z",
                },
            ],
        },
    ]

    responses = iter(
        [
            SimpleNamespace(returncode=0, stdout=json.dumps(check_runs_pages), stderr=""),
            SimpleNamespace(returncode=0, stdout=json.dumps(commit_status), stderr=""),
        ]
    )
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: object) -> SimpleNamespace:
        seen_cmds.append(cmd)
        return next(responses)

    monkeypatch.setattr(ci_mod.subprocess, "run", fake_run)
    snap = ci_mod.fetch_ci_snapshot("gh", repo, base_nwo="acme/demo", commit_sha=sha)
    assert snap.reviewed_commit_sha == sha
    assert snap.status == "failing"
    assert snap.counts() == {"passing": 2, "failing": 1, "stale": 3, "missing": 0}
    assert f"repos/acme/demo/commits/{sha}/check-runs?per_page=100" in seen_cmds[0]
    assert f"repos/acme/demo/commits/{sha}/status?per_page=100" in seen_cmds[1]
    assert "--paginate" in seen_cmds[1] and "--slurp" in seen_cmds[1]
    e2e = snap.find_check("buildkite/e2e")
    assert e2e is not None and e2e.status == "passing" and e2e.url == ""
    old_run = snap.find_check("CI/old-run")
    assert old_run is not None and old_run.status == "stale"

    # Distinct check suites sharing the same display name do not overwrite each other.
    from magoo.method.schemas import CIEvidenceRef

    ambiguous = ci_mod.parse_ci_responses(
        reviewed_commit_sha=sha,
        check_runs_pages={
            "check_runs": [
                {
                    "id": 10,
                    "name": "test",
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "failure",
                    "completed_at": "2026-12-02T10:00:00Z",
                    "check_suite": {"id": 1001},
                    "app": {"slug": "github-actions"},
                },
                {
                    "id": 11,
                    "name": "test",
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                    "completed_at": "2026-12-02T10:05:00Z",
                    "check_suite": {"id": 1002},
                    "app": {"slug": "github-actions"},
                },
            ]
        },
        status_payload=None,
    )
    assert ambiguous.status == "failing"
    assert len(ambiguous.find_checks("test")) == 2
    ok, errs = ci_mod.verify_ci_evidence(
        [
            CIEvidenceRef(
                check_name="test",
                status="passing",
                commit_sha=sha,
                addresses_trigger_path=True,
                relevance="Second workflow passed.",
            )
        ],
        ambiguous,
    )
    assert not ok and "failing or stale" in errs[0]

    # When gh api fails completely, snapshot stays read-only with status="missing".
    monkeypatch.setattr(
        ci_mod.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="HTTP 403"),
    )
    missing = ci_mod.fetch_ci_snapshot("gh", repo, base_nwo="acme/demo", commit_sha=sha)
    assert missing.status == "missing"
    assert missing.checks == []
    assert "403" in (missing.source_error or "")

    # fetch_metadata attaches commit-pinned CI snapshot when headRefOid is a hex SHA.
    monkeypatch.setattr(pr_target, "require_gh", lambda: "gh")
    monkeypatch.setattr(
        pr_target,
        "_gh_json",
        lambda *_a, **_kw: {
            "number": 7,
            "title": "With CI",
            "url": "https://github.com/acme/demo/pull/7",
            "headRefOid": sha,
            "baseRefOid": other_sha,
        },
    )
    monkeypatch.setattr(pr_target, "fetch_ci_snapshot", lambda *_a, **_kw: snap)
    meta = pr_target.fetch_metadata(repo, 7)
    assert meta.ci_snapshot is snap
