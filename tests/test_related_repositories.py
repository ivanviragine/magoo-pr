"""Validation, snapshot pinning, and read-only Crossby exposure for ``--repo``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from crossby import api
from crossby.api import (
    AskRequest,
    AskResult,
    AskStatus,
    CliProvenance,
    JsonOutput,
    Restriction,
    RestrictionChannel,
    RestrictionState,
    UsageReport,
)
from tests.conftest import configure_git_identity, git

from magoo import store
from magoo.engine import pipeline
from magoo.engine.plan import build_plan
from magoo.findings.models import Finding, RunOutcome
from magoo.method.lenses import LENSES
from magoo.recipes.loader import resolve_run_config
from magoo.recipes.related import RelatedRepositoryError, resolve_related_repositories
from magoo.sandbox import related as related_snapshots
from magoo.sandbox.related import materialize
from magoo.targets import branch as branch_target


def _sibling(root: Path, name: str = "sibling") -> Path:
    sibling = root / name
    sibling.mkdir()
    git("init", "-q", "-b", "main", cwd=sibling)
    configure_git_identity(sibling)
    (sibling / "contract.txt").write_text("version one\n", encoding="utf-8")
    git("add", "-A", cwd=sibling)
    git("commit", "-qm", "initial", cwd=sibling)
    return sibling


def _preflight(request: AskRequest, **_kwargs: object) -> api.PreflightReport:
    return api.PreflightReport(
        provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
        restrictions=(
            Restriction(channel=RestrictionChannel.FILE_EDITS, state=RestrictionState.ENFORCED),
            Restriction(channel=RestrictionChannel.SHELL_WRITES, state=RestrictionState.ENFORCED),
        ),
        unmet=(),
    )


def test_related_repository_is_exact_root_and_pinned(repo: Path, tmp_path: Path) -> None:
    sibling = _sibling(tmp_path)
    descriptor = resolve_related_repositories([sibling], primary_repo=repo)[0]
    pinned = descriptor.revision

    (sibling / "contract.txt").write_text("version two\n", encoding="utf-8")
    git("add", "-A", cwd=sibling)
    git("commit", "-qm", "advance", cwd=sibling)

    assert descriptor.source_root == sibling.resolve()
    assert descriptor.revision == pinned
    assert descriptor.revision != git("rev-parse", "HEAD", cwd=sibling).strip()


def test_nested_and_non_git_paths_are_rejected(repo: Path, tmp_path: Path) -> None:
    sibling = _sibling(tmp_path)
    nested = sibling / "nested"
    nested.mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(RelatedRepositoryError, match="exact Git top-level"):
        resolve_related_repositories([nested], primary_repo=repo)
    with pytest.raises(RelatedRepositoryError, match="exact Git repository root"):
        resolve_related_repositories([plain], primary_repo=repo)
    with pytest.raises(RelatedRepositoryError, match="~magoo-nonexistent-user"):
        resolve_related_repositories(["~magoo-nonexistent-user/repo"], primary_repo=repo)


@pytest.mark.parametrize("kind", ["primary", "ancestor", "descendant"])
def test_primary_repository_overlap_is_rejected(repo: Path, kind: str) -> None:
    if kind == "primary":
        candidate = repo
    elif kind == "ancestor":
        candidate = repo.parent
    else:
        candidate = repo / "nested"
        candidate.mkdir()
    with pytest.raises(RelatedRepositoryError, match="ancestor/descendant"):
        resolve_related_repositories([candidate], primary_repo=repo)


def test_broad_roots_are_rejected_before_git_lookup(repo: Path) -> None:
    with pytest.raises(RelatedRepositoryError, match="filesystem root"):
        resolve_related_repositories([Path(Path.cwd().anchor)], primary_repo=repo)
    with pytest.raises(RelatedRepositoryError, match="home directory"):
        resolve_related_repositories([Path.home()], primary_repo=repo)


def test_snapshot_contains_pinned_commit_and_is_not_a_worktree(repo: Path, tmp_path: Path) -> None:
    sibling = _sibling(tmp_path)
    descriptor = resolve_related_repositories([sibling], primary_repo=repo)[0]
    (sibling / "contract.txt").write_text("live drift\n", encoding="utf-8")

    snapshots = materialize([descriptor], parent=tmp_path / "snapshots")
    assert snapshots is not None
    try:
        assert descriptor.snapshot_path is not None
        assert (descriptor.snapshot_path / "contract.txt").read_text() == "version one\n"
        assert not (descriptor.snapshot_path / ".git").exists()
        with pytest.raises(OSError):
            (descriptor.snapshot_path / "contract.txt").write_text("mutated\n")
        assert (sibling / "contract.txt").read_text() == "live drift\n"
    finally:
        snapshots.cleanup()


def test_related_snapshot_reads_git_blobs_without_archive_attributes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = _sibling(tmp_path)
    (sibling / ".gitattributes").write_text(
        "contract.txt export-ignore\nbuild-id.txt export-subst\n", encoding="utf-8"
    )
    original = b"commit=$Format:%H$\n"
    (sibling / "build-id.txt").write_bytes(original)
    script = sibling / "configure"
    script.write_bytes(b"#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    (sibling / "local-link").symlink_to("build-id.txt")
    (sibling / "external-link").symlink_to("../repo/README.md")
    git("add", "-A", cwd=sibling)
    oid = git("rev-parse", "HEAD", cwd=sibling).strip()
    git("update-index", "--add", "--cacheinfo", f"160000,{oid},submodule", cwd=sibling)
    git("commit", "-qm", "pin source tree", cwd=sibling)
    (sibling / "build-id.txt").write_bytes(b"live working contents\n")
    descriptor = resolve_related_repositories([sibling], primary_repo=repo)[0]
    omissions: list[str] = []
    monkeypatch.setattr(
        related_snapshots.log, "warning", lambda _event, **data: omissions.append(data["path"])
    )

    snapshots = materialize([descriptor], parent=tmp_path / "snapshots")

    assert snapshots is not None
    try:
        snapshot = descriptor.snapshot_path
        assert snapshot is not None
        assert (snapshot / "contract.txt").read_text() == "version one\n"
        assert (snapshot / "build-id.txt").read_bytes() == original
        assert (snapshot / "configure").stat().st_mode & 0o777 == 0o555
        assert (snapshot / "local-link").is_symlink()
        assert (snapshot / "local-link").read_bytes() == original
        assert not (snapshot / "external-link").is_symlink()
        assert not (snapshot / "submodule").exists()
        assert omissions == ["external-link", "submodule"]
        assert (sibling / "build-id.txt").read_bytes() == b"live working contents\n"
    finally:
        snapshots.cleanup()


def test_pipeline_passes_related_snapshot_via_read_only_readable_dirs(
    repo_with_branch: Path, tmp_path: Path, magoo_home: Path
) -> None:
    sibling = _sibling(tmp_path)
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": "claude", "extra_repos": [sibling]},
    )
    descriptor = config.extra_repos[0]
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run_folder = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    redirected = store.read_json(run_folder.target_meta)
    redirected["extra_repos"][0]["source_root"] = str(repo_with_branch)
    with pytest.raises(related_snapshots.SnapshotError, match="differ from the approved plan"):
        pipeline._restore_related_snapshots(plan, redirected)

    captured: list[Path] = []

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        if "Do not invoke skills" in request.prompt:
            assert all(not (d / "contract.txt").is_file() for d in request.readable_dirs)
            return _reply(request, {"concerns": [], "no_concerns_reason": "Unchanged contract."})
        checkout, snap, *_ = request.readable_dirs
        assert (checkout / "app.py").is_file()
        captured.append(snap)
        assert snap != sibling.resolve()
        assert (snap / "contract.txt").read_text() == "version one\n"
        with pytest.raises(OSError):
            (snap / "contract.txt").write_text("mutated\n")
        if "Phases 2-4" in request.prompt:
            payload = {
                "comprehension": {
                    "purpose": "Add div",
                    "files": [{"path": "app.py", "role": "math"}],
                    "flow": "div",
                },
                "lens_notes": [{"lens": s, "notes": "Checked."} for s in LENSES],
                "findings": [],
            }
        elif "Phase 5 (Adversarial Challenge)" in request.prompt:
            payload = {"verdicts": []}
        elif "Phases 7-8" in request.prompt:
            payload = {
                "reconciliation": {"in_both": [], "baseline_only": [], "method_only": []},
                "status": "clean",
                "findings": [],
                "release_checks": [],
                "dropped": [],
                "disagreements": [],
                "prior_verdicts": [],
            }
        else:
            assert "Final Challenge (Phase 9)" in request.prompt
            payload = {
                "verdicts": [],
                "review_complete": True,
                "summary": "Checked both witnesses.",
            }
        return _reply(request, payload)

    def _reply(request: AskRequest, payload: dict[str, object]) -> AskResult:
        return AskResult(
            status=AskStatus.SUCCEEDED,
            output=JsonOutput(value=payload),
            duration_seconds=0.3,
            usage=UsageReport(tool_steps=1, source="test"),
            provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
            delivery="prompt",
        )

    result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)
    assert result.trustworthy
    assert captured and not captured[0].exists()
    plan_text = run_folder.plan.read_text(encoding="utf-8")
    assert str(sibling.resolve()) not in plan_text
    assert json.loads(plan_text)["related_repositories"] == [
        {
            "name": "sibling",
            "revision": descriptor.revision,
            "snapshot_id": descriptor.snapshot_id,
            "access": "read-only",
        }
    ]

    finding = Finding(
        id="F1",
        priority="P1",
        title="Related contract mismatch",
        location="app.py:6",
        confidence=90,
        evidence="Confirmed against the related contract.",
        impact="The two repositories disagree.",
        action="Keep the contract compatible.",
    )
    store.write_json(
        run_folder.findings_json,
        RunOutcome(run=run_folder.id, status="findings", findings=[finding]).model_dump(
            mode="json"
        ),
    )
    (sibling / "contract.txt").write_text("version two\n", encoding="utf-8")
    git("add", "contract.txt", cwd=sibling)
    git("commit", "-qm", "advance the live related repository", cwd=sibling)

    def fake_dig(request: AskRequest, **_kwargs: object) -> AskResult:
        checkout, snap, discussion = request.readable_dirs
        assert (discussion / "target.diff").read_text() == target.diff
        assert (checkout / "app.py").is_file()
        assert snap != captured[0] and snap != sibling.resolve()
        assert str(snap) in request.prompt
        assert (snap / "contract.txt").read_text() == "version one\n"
        captured.append(snap)
        return AskResult(
            status=AskStatus.SUCCEEDED,
            output=JsonOutput(
                value={
                    "verdict": "confirmed",
                    "priority": "P1",
                    "challenge": "Read the pinned contract.",
                    "plausibility": "Both repos use the contract.",
                    "dominance": "Independent.",
                    "specificity": "Introduced by the patch.",
                    "rationale": "Keep the finding.",
                }
            ),
            duration_seconds=0.2,
            provenance=CliProvenance(tool=request.backend.tool),
            delivery="prompt",
        )

    assert pipeline.run_dig(run_folder, "F1", ask=fake_dig).verdict == "confirmed"
    assert len(captured) == 5
    assert len(set(captured[:-1])) == 1
    assert not captured[-1].exists()
