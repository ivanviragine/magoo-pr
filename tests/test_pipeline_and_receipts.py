"""End-to-end pipeline & receipt tests using a fake ``crossby.api.ask`` (zero live models)."""

from __future__ import annotations

import base64
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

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
    TextOutput,
    UsageReport,
)
from tests.conftest import git

from magoo import store
from magoo.cli.review import _as_json
from magoo.engine import pipeline
from magoo.engine.plan import ATTEMPTS_PER_TURN, build_plan
from magoo.findings.evidence import (
    FindingError,
    add_note,
    dismiss_finding,
    load_completed_outcome,
    load_outcome,
)
from magoo.findings.policy import EXIT_CLEAN, EXIT_GATE_FAILED, EXIT_HARNESS_ERROR, EXIT_P1
from magoo.git.repo import GitError
from magoo.method.lenses import LENSES
from magoo.recipes.loader import resolve_run_config
from magoo.review_events import EventType
from magoo.targets import branch as branch_target
from magoo.targets import local as local_target


def _preflight(request: AskRequest, **_kwargs: object) -> api.PreflightReport:
    return api.PreflightReport(
        provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
        restrictions=(
            Restriction(channel=RestrictionChannel.FILE_EDITS, state=RestrictionState.ENFORCED),
            Restriction(channel=RestrictionChannel.SHELL_WRITES, state=RestrictionState.ENFORCED),
        ),
        unmet=(),
    )


def test_token_summary_covers_failed_attempts_and_partial_fields(
    repo_with_branch: Path, magoo_home: Path
) -> None:
    from magoo.report.browser import token_usage_lines

    run = store.create_run(repo_with_branch)
    log = store.EventLog(run.events, "test")
    log.emit(
        EventType.TURN_FINISHED,
        turn="retry",
        status="failed",
        provenance={"tool": "codex"},
        usage={"input_tokens": 100, "cached_tokens": 90},
    )
    log.emit(
        EventType.TURN_FINISHED,
        turn="retry",
        status="succeeded",
        provenance={"tool": "codex"},
        usage={"input_tokens": 200, "output_tokens": 0},
    )
    log.emit(EventType.MESSAGE_COMMITTED, turn="retry", usage={"input_tokens": 200})
    log.emit(EventType.TURN_FINISHED, turn="legacy", status="failed", provenance={"tool": "codex"})
    usage = pipeline.session_usage_summary(run)
    group = usage["tokens_by_tool"]["codex"]
    assert group == {
        "turns": 3,
        "input_tokens": 300,
        "output_tokens": 0,
        "cached_tokens": 90,
        "total_tokens": None,
        "reported_turns": {"input_tokens": 2, "output_tokens": 1, "cached_tokens": 1},
    }
    assert token_usage_lines(usage) == [
        "Reported tokens · codex · input 300 (2/3 turns), output 0 (1/3 turns), "
        "cached 90 (1/3 turns), total unavailable"
    ]


def _ok_result(
    request: AskRequest,
    payload: dict[str, Any],
    *,
    as_json_output: bool = True,
    tool_steps: int = 3,
) -> AskResult:
    output = JsonOutput(value=payload) if as_json_output else TextOutput(text=json.dumps(payload))
    return AskResult(
        status=AskStatus.SUCCEEDED,
        output=output,
        duration_seconds=1.2,
        usage=UsageReport(
            input_tokens=1000,
            output_tokens=0,
            cached_tokens=900,
            tool_steps=tool_steps,
            reported_cost_usd=0.05,
            source="test",
        ),
        provenance=CliProvenance(
            tool=request.backend.tool,
            installed_version="1.0.0",
            requested_model=request.backend.model,
            observed_model=request.backend.model or f"{request.backend.tool.value}-default",
        ),
        delivery="prompt",
        restrictions=tuple(
            Restriction(channel=channel, state=RestrictionState.ENFORCED)
            for channel in request.require_blocked
        ),
    )


def _final_challenge_payload(prompt: str) -> dict[str, Any]:
    block = prompt.split("<untrusted-proposed-findings>\n", 1)[1]
    candidates = json.loads(block.split("\n</untrusted-proposed-findings>", 1)[0])
    return {
        "verdicts": [
            {
                "id": item["id"],
                "verdict": "confirmed",
                "evidence": f"Rechecked the triggering path at {item['location']}.",
                "priority": item["priority"],
            }
            for item in candidates
        ],
        "review_complete": True,
        "summary": "Checked the final report against both witnesses.",
    }


def _baseline_payload() -> dict[str, Any]:
    return {
        "concerns": [
            {
                "id": "B1",
                "summary": "Zero division in div()",
                "location": "app.py:6",
                "details": "div(a, b) divides by b without checking b == 0.",
            }
        ],
        "no_concerns_reason": None,
    }


def _reviewer_payload(lenses: list[str], *, with_finding: bool = True) -> dict[str, Any]:
    return {
        "comprehension": {
            "purpose": "Adds div() helper and util.noop().",
            "files": [{"path": "app.py", "role": "Adds division helper."}],
            "flow": "div(a, b) directly returns a / b.",
        },
        "lens_notes": [{"lens": slug, "notes": f"Checked {slug} in app.py."} for slug in lenses],
        "findings": (
            [
                {
                    "title": "Division by zero in div()",
                    "lens": lenses[0],
                    "location": "app.py:6",
                    "evidence": "div(a, 0) raises ZeroDivisionError.",
                    "quote": "return a / b",
                    "why": "No guard on b == 0.",
                }
            ]
            if with_finding
            else []
        ),
    }


def _challenge_payload(ids: list[str]) -> dict[str, Any]:
    return {
        "verdicts": [
            {
                "id": fid,
                "verdict": "confirmed",
                "challenge": "Checked callers; b can be 0.",
                "plausibility": "Public helper accepts arbitrary numbers.",
                "dominance": "Standalone failure.",
                "specificity": "Introduced by this branch.",
                "evidence": "app.py:6 executes a / b unconditionally.",
            }
            for fid in ids
        ]
    }


def _reconcile_payload(
    *,
    finding_ids: list[str],
    baseline_id: str | None = "B1",
    prior_verdicts: list[dict[str, Any]] | None = None,
    include_finding: bool = True,
) -> dict[str, Any]:
    in_both = (
        [{"baseline_id": baseline_id, "finding_ids": finding_ids, "note": "Same zero-div bug."}]
        if baseline_id and finding_ids
        else []
    )
    baseline_only = (
        [
            {
                "baseline_id": baseline_id,
                "promoted": False,
                "investigation": "Checked code.",
                "reason": "Already fixed.",
            }
        ]
        if baseline_id and not finding_ids
        else []
    )
    findings = (
        [
            {
                "id": "F1",
                "source_ids": ([baseline_id, *finding_ids] if baseline_id else finding_ids),
                "title": "Division by zero in div()",
                "priority": "P1",
                "severity": "Major",
                "introduced": "introduced",
                "confidence": 92,
                "location": "app.py:6",
                "side": "RIGHT",
                "quote": "return a / b",
                "evidence": "div(1, 0) raises ZeroDivisionError at app.py:6.",
                "impact": "Crashes callers passing zero denominator.",
                "action": "Raise ValueError or guard b == 0.",
                "suggestion": (
                    "    if b == 0:\n"
                    "        raise ValueError('b must be non-zero')\n"
                    "    return a / b"
                ),
                "challenge_summary": "Verified no upstream guard exists.",
            }
        ]
        if include_finding and finding_ids
        else []
    )
    return {
        "reconciliation": {
            "in_both": in_both,
            "baseline_only": baseline_only,
            "method_only": [],
        },
        "status": "findings" if findings else "clean",
        "findings": findings,
        "release_checks": [],
        "dropped": [],
        "disagreements": [],
        "prior_verdicts": prior_verdicts or [],
    }


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_standard_pipeline_reviews_the_project_and_verifies_receipts(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, tool: str
) -> None:
    from threading import Barrier

    together = Barrier(2, timeout=6)
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": tool},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run_folder = pipeline.prepare_run(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        plan=plan,
        inputs=inputs,
    )

    seen_baseline_workspace: list[Path] = []

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Final Challenge (Phase 9)" in p:
            return _ok_result(request, _final_challenge_payload(p))
        if "Do not invoke skills" in p:
            together.wait()
            seen_baseline_workspace.append(request.workspace.path)
            assert request.inspection_root == run_folder.worktree
            assert request.workspace.path == run_folder.worktree
            assert (request.workspace.path / "app.py").is_file()
            assert not request.allow_skills
            assert RestrictionChannel.READS_OUTSIDE_WORKSPACE not in request.require_blocked
            assert (request.readable_dirs[0] / "target.diff").is_file()
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            together.wait()
            assert not run_folder.baseline_md.exists()
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            return _ok_result(request, _challenge_payload(["F1"]))
        if "Phases 7-8" in p:
            return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))
        raise AssertionError(f"Unexpected prompt: {p[:120]}")

    progress_lines: list[str] = []
    result = pipeline.execute_run(
        run_folder,
        ask=fake_ask,
        target=target,
        config=config,
        on_progress=progress_lines.append,
    )

    assert result.trustworthy
    assert any("Stage 1:" in line for line in progress_lines)
    assert any("[baseline] baseline done" in line for line in progress_lines)
    assert any("[challenger] challenger done" in line for line in progress_lines)
    assert result.exit_code == EXIT_P1
    assert len(seen_baseline_workspace) == 1
    assert result.receipts.overall_passed is True
    assert result.receipts.firewall_status == "confirmed"
    json_output = json.loads(_as_json(result, previous_plan_id="abcdef"))
    assert json_output["previous_plan_id"] == "abcdef"
    assert json_output["effective_preview"] == plan.dump()
    assert json_output["gate_passed"] is True
    assert json_output["classification_status"] == "findings"
    assert {seat["model"] for seat in json_output["seats"]} == {s.model for s in plan.seats}
    for event in store.read_events(run_folder.events):
        if event.type is EventType.TURN_FINISHED:
            provenance = event.data["provenance"]
            assert provenance["requested_model"] == provenance["observed_model"]
    assert "Evidence/trigger" in json_output["findings"][0]["body"]
    assert result.receipts.reconciler.baseline_seal_intact is True
    assert result.receipts.baseline.sha256 != ""
    assert (run_folder.path / "baseline-review.md").is_file()
    assert (run_folder.path / "challenge.md").is_file()
    assert (run_folder.path / "reconciliation.md").is_file()
    assert (run_folder.path / "classification.json").is_file()
    assert (run_folder.path / "comments-draft.md").is_file()
    assert (run_folder.path / "report.html").is_file()
    assert "Division by zero" in (run_folder.path / "report.html").read_text(encoding="utf-8")
    result.receipts.reconciler.baseline_seal_intact = False
    result.receipts.evaluate(plan=plan)
    assert not result.receipts.overall_passed
    assert result.receipts.firewall_status == "failed"


@pytest.mark.parametrize("explicit_final_seat", [True, False])
def test_quick_recipe_runs_every_phase_even_with_no_findings(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, explicit_final_seat: bool
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={
            "tool": "claude",
            "final_challenge_tool": "codex",
            "final_challenge_model": "gpt-6.2-sol",
            "final_challenge_effort": "high",
            "seat_options": ['final-challenge={"instructions":"Check release assumptions."}'],
        },
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    if not explicit_final_seat:
        # Old version-3 plans used the existing challenger seat for this turn.
        plan = plan.model_copy(
            update={"seats": [s for s in plan.seats if s.stage != "final-challenge"]}
        )
    run_folder = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    calls: list[str] = []

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        prompt = request.prompt
        if "Do not invoke skills" in prompt:
            calls.append("baseline")
            return _ok_result(request, {"concerns": [], "no_concerns_reason": "No issues found."})
        if "Phases 2-4" in prompt:
            calls.append("reviewer")
            return _ok_result(request, _reviewer_payload(list(LENSES), with_finding=False))
        if "Phase 5 (Adversarial Challenge)" in prompt:
            calls.append("challenger")
            return _ok_result(request, _challenge_payload([]))
        if "Phases 7-8" in prompt:
            calls.append("synthesizer")
            return _ok_result(request, _reconcile_payload(finding_ids=[], baseline_id=None))
        assert "Final Challenge (Phase 9)" in prompt
        calls.append("final challenge")
        assert request.backend.tool.value == ("codex" if explicit_final_seat else "claude")
        if explicit_final_seat:
            assert request.backend.model == "gpt-6.2-sol"
            assert request.backend.effort is not None and request.backend.effort.value == "high"
            assert isinstance(request.workspace, api.OwnedWorkspace)
            assert (
                request.workspace.path / request.workspace.layout.instructions
            ).read_text().strip() == ("Check release assumptions.")
        return _ok_result(request, _final_challenge_payload(prompt))

    result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)
    assert set(calls[:2]) == {"baseline", "reviewer"}
    assert calls[2:] == ["challenger", "synthesizer", "final challenge"]
    assert result.trustworthy
    assert result.receipts.firewall_status == "confirmed"
    assert result.receipts.context_sha256
    assert result.receipts.challenger.turn_id
    assert result.receipts.reconciler.turn_id
    assert result.receipts.final_challenge is not None
    assert result.receipts.final_challenge.turn_id
    assert result.receipts.final_challenge.verdicts == []
    assert result.exit_code == EXIT_CLEAN
    report = run_folder.report_html.read_text(encoding="utf-8")
    assert "<h1>No open findings reported</h1>" in report
    assert "<div class='markdown'><h1>Baseline Review (Blind)</h1>" in report
    assert "<h2>No concerns</h2>\n<p>No issues found.</p>" in report
    assert "Reported tokens · claude" in report
    assert "total unavailable" in report
    assert "Reported tokens · claude" in run_folder.report_md.read_text()
    summary = json.loads(run_folder.report_json.read_text())["usage"]["tokens_by_tool"]
    assert summary["claude"]["output_tokens"] == 0
    assert summary["claude"]["total_tokens"] is None


@pytest.mark.parametrize(
    ("tool", "model"),
    [
        ("claude", "claude-sonnet-5.6"),
        ("codex", "gpt-6.2-sol"),
        ("cursor", "composer-2.5"),
        ("grok", "grok-4.7"),
        ("copilot", "gpt-6.2-sol"),
        ("opencode", "anthropic/claude-opus-5.5"),
        ("antigravity-cli", "gemini-4-neon"),
    ],
)
def test_all_review_backends_use_owned_workspaces_and_the_pinned_tree(
    tool: str, model: str, repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    repo = repo_with_branch
    hook_paths = (".cursor/hooks.json", ".agents/hooks.json")
    git("switch", "feature", cwd=repo)
    for hook_path in hook_paths:
        hook = repo / hook_path
        hook.parent.mkdir()
        hook.write_text('{"hooks": {"preToolUse": [{"command": "true"}]}}', encoding="utf-8")
    git("add", "--", *hook_paths, cwd=repo)
    git("commit", "-qm", "Add checkout hook fixtures", cwd=repo)
    git("switch", "main", cwd=repo)
    target = branch_target.resolve(repo, "feature")
    config = resolve_run_config(
        repo_root=repo,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": tool, "model": model, "effort": None},
    )
    preview_workspaces: list[Path] = []

    def preflight(request: AskRequest) -> api.PreflightReport:
        checkout = request.inspection_root
        assert checkout and checkout != repo and (checkout / "app.py").is_file()
        assert all((checkout / path).is_file() for path in hook_paths)
        if request.allow_skills:
            assert isinstance(request.workspace, api.OwnedWorkspace)
            assert checkout.resolve() in request.readable_dirs
            assert (request.readable_dirs[-1] / "target.diff").read_text() == target.diff
            assert all(not (request.workspace.path / item).exists() for item in hook_paths)
            preview_workspaces.append(request.workspace.path)
        elif isinstance(request.workspace, api.ProjectWorkspace):
            assert request.workspace.path == checkout
        else:
            assert checkout.resolve() in request.readable_dirs
            assert (request.readable_dirs[-1] / "target.diff").read_text() == target.diff
        return _preflight(request)

    plan, inputs = build_plan(
        repo_root=repo, target=target, config=config, preflight=preflight, env={}, home=tmp_path
    )
    assert plan.repo_workspace == "owned"
    assert not plan.refusals
    assert len(preview_workspaces) == 4
    assert all(not path.exists() for path in preview_workspaces)
    run = pipeline.prepare_run(
        repo_root=repo, target=target, config=config, plan=plan, inputs=inputs
    )
    assert store.read_json(run.plan)["repo_workspace"] == "owned"
    worktree = run.worktree.resolve()
    launch_paths: list[Path] = []

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        prompt = request.prompt
        assert request.inspection_root == worktree
        assert not request.allow_search_commands
        if "Do not invoke skills" in prompt:
            assert not request.allow_skills
            if tool in {"antigravity-cli", "cursor"}:
                assert isinstance(request.workspace, api.OwnedWorkspace)
                assert worktree in request.readable_dirs
            return _ok_result(request, {"concerns": [], "no_concerns_reason": "None."})
        assert isinstance(request.workspace, api.OwnedWorkspace)
        launch = request.workspace.path
        launch_paths.append(launch)
        assert worktree in request.readable_dirs
        assert str(worktree) in prompt
        assert not launch.is_relative_to(worktree)
        assert RestrictionChannel.FILE_EDITS in request.require_blocked
        assert RestrictionChannel.SHELL_WRITES in request.require_blocked
        assert not request.allow_project_hooks
        assert all((worktree / item).is_file() for item in hook_paths)
        assert all(not (launch / item).exists() for item in hook_paths)
        if "Phases 2-4" in prompt:
            return _ok_result(request, _reviewer_payload(list(LENSES), with_finding=False))
        if "Phase 5 (Adversarial Challenge)" in prompt:
            return _ok_result(request, _challenge_payload([]))
        if "Phases 7-8" in prompt:
            return _ok_result(request, _reconcile_payload(finding_ids=[], baseline_id=None))
        assert "Final Challenge (Phase 9)" in prompt
        return _ok_result(request, _final_challenge_payload(prompt))

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    assert result.trustworthy, run.read_state()
    assert len(set(launch_paths)) == 4
    assert all(not path.exists() for path in launch_paths)


def test_selected_tests_use_the_pinned_staged_tree_in_independent_copies(
    repo: Path, magoo_home: Path, tmp_path: Path
) -> None:
    from crossby.services.inspection import git_read, search

    for i in range(305):
        (repo / f"file{i}").touch()
    (repo / "zz-last").write_text("SYMBOL_BEYOND_300")
    git("add", "-A", cwd=repo)
    (repo / "zz-last").write_text("UNSTAGED")
    target = local_target.resolve(repo, staged_only=True)
    git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo)
    recipe = tmp_path / "selected.yml"
    recipe.write_text(
        "name: selected\nreviewers:\n"
        + "".join(
            f"  - id: {seat}\n    tests:\n      - test ! -f marker && touch marker"
            " && git branch private-test-ref && git rev-parse --verify origin/main > /dev/null"
            ' && test -z "$(git remote)"'
            f" && echo {seat} && cat zz-last && pwd > '{tmp_path}/{seat}'\n"
            for seat in ("one", "two")
        )
    )
    config = resolve_run_config(
        repo_root=repo,
        trusted_source=target.trusted_source,
        recipe_ref=str(recipe),
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo, target=target, config=config, preflight=_preflight, env={}, home=tmp_path
    )
    assert [s.id for s in plan.seats if s.tests] == ["one", "two"]
    run = pipeline.prepare_run(
        repo_root=repo, target=target, config=config, plan=plan, inputs=inputs
    )

    def ask(request: AskRequest, **_: object) -> AskResult:
        p = request.prompt
        assert request.inspection_root == run.worktree
        assert not (run.worktree / "marker").exists()
        if "Phases 2-4" in p:
            seat = "one" if "reviewer `one`" in p else "two"
            assert git_read(run.worktree, "git_status")
            assert "SYMBOL_BEYOND_300" in git_read(run.worktree, "git_diff", staged=True)
            assert "zz-last" in "".join(search(run.worktree, "SYMBOL_BEYOND_300"))
            with pytest.raises(ValueError):
                git_read(run.worktree, "git_reset")
            log = run.path / "test-results" / seat / "test-1.log"
            assert log.parent in request.readable_dirs and str(log) in p
            assert "exit 0" in p and log.read_text() == f"{seat}\nSYMBOL_BEYOND_300"
            assert not Path((tmp_path / seat).read_text().strip()).exists()
            return _ok_result(request, _reviewer_payload(list(LENSES), with_finding=False))
        assert "test-results" not in p
        if "Do not invoke skills" in p:
            return _ok_result(request, {"concerns": [], "no_concerns_reason": "No issues."})
        if "Phase 5 (Adversarial Challenge)" in p:
            return _ok_result(request, _challenge_payload([]))
        if "Phases 7-8" in p:
            return _ok_result(request, _reconcile_payload(finding_ids=[], baseline_id=None))
        return _ok_result(request, _final_challenge_payload(p))

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    assert result.trustworthy, run.read_state()
    assert not git("branch", "--list", "private-test-ref", cwd=repo).strip()
    assert not (repo / "marker").exists() and (repo / "zz-last").read_text() == "UNSTAGED"


def test_resume_rejects_a_legacy_workspace_plan_before_an_ask(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )
    legacy = plan.dump()
    del legacy["repo_workspace"]
    store.write_json(run.plan, legacy)

    def unexpected_ask(_request: AskRequest, **_kwargs: object) -> AskResult:
        pytest.fail("A legacy workspace plan reached a model turn")

    with pytest.raises(RuntimeError, match="Preview and start a new review"):
        pipeline.execute_run(run, ask=unexpected_ask, resume=True)
    assert not run.events.exists()
    assert not run.worktree.exists()


def test_deep_recipe_parallel_lenses_and_resume_after_partial_failure(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="deep",
        overrides={"rigor": "standard"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    assert plan.auto_turn_timeout and plan.turn_timeout > 1200
    run_folder = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    # First run: design lens fails with rate limit; all other Stage 1 seats succeed.
    seat_calls_first: list[str] = []

    def ask_with_rate_limit(request: AskRequest, **_kwargs: object) -> AskResult:
        assert request.timeout_seconds == plan.turn_timeout
        p = request.prompt
        if "Do not invoke skills" in p:
            seat_calls_first.append("baseline")
            return _ok_result(request, _baseline_payload())
        if "reviewer `design`" in p:
            seat_calls_first.append("design")
            return AskResult(
                status=AskStatus.FAILED,
                error="quota exceeded",
                duration_seconds=0.5,
                provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
                failure_reason=api.FailureReason.RATE_LIMITED,
                delivery="prompt",
            )
        for seat in config.recipe.reviewers:
            if f"reviewer `{seat.id}`" in p:
                seat_calls_first.append(seat.id)
                return _ok_result(
                    request,
                    _reviewer_payload(
                        list(seat.resolved_lenses()),
                        with_finding=(seat.id == "correctness"),
                    ),
                )
        raise AssertionError("Should not reach Stage 2 when Stage 1 failed a lens")

    first = pipeline.execute_run(run_folder, ask=ask_with_rate_limit, target=target, config=config)
    assert not first.trustworthy
    assert first.exit_code == EXIT_GATE_FAILED
    partial = run_folder.read_state()
    assert partial["status"] == "partial"
    assert partial["exit_code"] == EXIT_GATE_FAILED
    assert partial["ended"]
    assert partial["reason"]
    assert store.read_events(run_folder.events)[-1].data["exit_code"] == EXIT_GATE_FAILED
    with (
        store.run_lock(run_folder, "review"),
        pytest.raises(store.StoreError, match="already has an active review"),
    ):
        pipeline.execute_run(run_folder, ask=ask_with_rate_limit, resume=True)

    original = run_folder.baseline_md.read_bytes()
    run_folder.baseline_md.write_text("different first answer")
    changed = pipeline.execute_run(
        run_folder,
        ask=lambda req, **_: _ok_result(
            req, _reviewer_payload(["data-contracts", "interfaces"], with_finding=False)
        ),
        resume=True,
    )
    assert not changed.trustworthy
    assert not changed.receipts.reconciler.baseline_seal_intact
    run_folder.baseline_md.write_bytes(original)

    # Changing the recipe during a partial run must not change the saved budget.
    personal_recipes = magoo_home / "recipes"
    personal_recipes.mkdir(exist_ok=True)
    (personal_recipes / "deep.yml").write_text("turn_timeout: 45s\n", encoding="utf-8")
    assert store.read_json(run_folder.plan)["turn_timeout"] == plan.turn_timeout

    # Resume: only `design` runs in Stage 1; completed seats are reused from events.jsonl!
    seat_calls_resume: list[str] = []

    def ask_on_resume(request: AskRequest, **_kwargs: object) -> AskResult:
        assert request.timeout_seconds == plan.turn_timeout
        p = request.prompt
        if "Final Challenge (Phase 9)" in p:
            seat_calls_resume.append("final challenge")
            return _ok_result(request, _final_challenge_payload(p))
        if "reviewer `design`" in p:
            state = run_folder.read_state()
            assert state["status"] == "running"
            assert state["ended"] is None
            assert state["reason"] is None
            assert state["exit_code"] is None
            seat_calls_resume.append("design")
            return _ok_result(
                request,
                _reviewer_payload(["data-contracts", "interfaces"], with_finding=False),
            )
        if "Phase 5 (Adversarial Challenge)" in p:
            seat_calls_resume.append("challenger")
            assert "STRICT REFUTATION MODE" not in p
            return _ok_result(request, _challenge_payload(["F1"]))
        if "Phases 7-8" in p:
            seat_calls_resume.append("synthesizer")
            return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))
        raise AssertionError(f"Unexpected re-run on resume: {p[:120]}")

    resumed = pipeline.execute_run(run_folder, ask=ask_on_resume, resume=True)
    assert resumed.trustworthy
    assert seat_calls_resume == ["challenger", "synthesizer", "final challenge"]
    assert run_folder.read_state()["exit_code"] == resumed.exit_code
    assert resumed.outcome is not None
    assert resumed.outcome.findings[0].raised_by == ["baseline", "correctness"]
    assert "openai" in resumed.outcome.findings[0].families
    assert resumed.receipts.firewall_status == "confirmed"


def test_worktree_snapshots_keep_complete_files_and_absence_distinct(
    repo: Path, magoo_home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    (repo / "subdir").symlink_to(outside, target_is_directory=True)
    (repo / "linked.txt").symlink_to(outside / "secret.txt")
    (repo / "oversized.txt").write_bytes(b"x" * 1_100_000)
    (repo / "safe.txt").write_text("review material", encoding="utf-8")
    run = store.create_run(repo)

    snapshots = pipeline._snapshot_touched_files(
        run, repo, ["subdir/secret.txt", "linked.txt", "oversized.txt", "safe.txt", "missing.txt"]
    )

    from magoo.findings.evidence import material_files

    assert snapshots == {
        "safe.txt": "review material",
        "missing.txt": None,
        "oversized.txt": "x" * 1_100_000,
    }
    assert material_files(run) == snapshots
    assert run.touched_files.stat().st_size < 1024
    store.write_json(run.touched_files, {"version": 1, "files": {"a": "old", "b": None}})
    assert material_files(run) == {"a": "old", "b": None}


@pytest.mark.parametrize("tail", [b'{"incomplete":', b'{"text":"\xe2'])
def test_run_journal_can_resume_after_a_torn_record(
    repo: Path, magoo_home: Path, tail: bytes
) -> None:
    run = store.create_run(repo)
    store.EventLog(run.events, str(run.id)).emit(EventType.CONVERSATION_STARTED)
    with run.events.open("ab") as handle:
        handle.write(tail)

    store.EventLog(run.events, str(run.id)).emit(EventType.CONVERSATION_CONTINUED)

    assert [event.seq for event in store.read_events(run.events)] == [1, 2]


def test_second_resume_with_replaced_first_answer(repo: Path, magoo_home: Path) -> None:
    run = store.create_run(repo)
    log = store.EventLog(run.events, str(run.id))
    for i, phase in enumerate(("baseline", "reviewer", "challenger", "synthesizer", "baseline"), 1):
        log.emit(
            EventType.MESSAGE_COMMITTED, phase=phase, participant=phase, turn=f"t{i}", text="{}"
        )
    turns, _ = pipeline._restore_committed(run)
    assert {t.turn_id for t in turns.values()} == {"t2", "t5"}


def test_legacy_journal_renders_and_resumes(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    from magoo.report.browser import render_html

    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )
    fixture = Path(__file__).parent / "fixtures" / "magoo-0.12.5-interrupted-events.jsonl"
    original = fixture.read_bytes()
    run.events.write_bytes(original)

    events = store.read_events(run.events)
    assert b"".join(event.model_dump_json().encode() + b"\n" for event in events) == original
    assert set(store.turns(run)) == {"t1", "t2"}
    report = render_html(run, plan, None, None, run_state={"status": "interrupted"})
    assert "<h1>Review interrupted</h1>" in report
    assert "Last recorded stage · Draft challenge" in report

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        if "Phase 5 (Adversarial Challenge)" in request.prompt:
            return _ok_result(request, _challenge_payload([]))
        if "Phases 7-8" in request.prompt:
            return _ok_result(request, _reconcile_payload(finding_ids=[], baseline_id=None))
        assert "Final Challenge (Phase 9)" in request.prompt
        return _ok_result(request, _final_challenge_payload(request.prompt))

    result = pipeline.execute_run(run, ask=ask, resume=True)
    assert result.trustworthy, result.receipts.reasons
    assert result.receipts.baseline.turn_id == "t2"
    assert result.receipts.reviewers[0].turn_id == "t1"
    assert result.receipts.challenger.turn_id == "t4"
    assert run.events.read_bytes().startswith(original)
    resumed = store.read_events(run.events)[len(events) :]
    assert resumed[0].type is EventType.CONVERSATION_CONTINUED
    assert [event.seq for event in resumed] == list(range(9, 9 + len(resumed)))


def test_unexpected_run_failure_records_receipts_and_terminal_state(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    def fail_materialization(_meta: dict[str, Any], _worktree: Path) -> None:
        raise OSError("could not materialize target")

    monkeypatch.setattr(pipeline, "_materialize_meta", fail_materialization)
    with pytest.raises(OSError, match="could not materialize target"):
        pipeline.execute_run(run, target=target, config=config)

    state = run.read_state()
    assert state["status"] == "failed"
    assert state["pid"] is None
    assert state["exit_code"] == EXIT_HARNESS_ERROR
    receipts = store.read_json(run.receipts)
    assert not receipts["overall_passed"]
    assert state["reason"] in receipts["reasons"]
    finished = store.read_events(run.events)[-1]
    assert finished.type is EventType.CONVERSATION_FINISHED
    assert finished.data["reason"] == state["reason"]
    assert not run.worktree.exists()


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_antigravity_denial_retries_with_direct_reads(tmp_path: Path, retry_succeeds: bool) -> None:
    import threading

    from magoo.engine.plan import PlanSeat
    from magoo.engine.runner import TurnRunner
    from magoo.method.schemas import ReviewerOutput

    requests = []

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        requests.append(request)
        if len(requests) == 2 and retry_succeeds:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        return AskResult(
            status=AskStatus.FAILED,
            error="denied",
            failure_reason=api.FailureReason.ACTION_DENIED,
            duration_seconds=0.2,
            provenance=CliProvenance(tool=request.backend.tool),
            delivery="prompt",
        )

    log = store.EventLog(tmp_path / "turns.jsonl", "1")
    runner = TurnRunner(log=log, ask_fn=ask, cancel=threading.Event(), turn_timeout=30)
    result = runner.run_turn(
        seat=PlanSeat(
            id="reviewer",
            stage="reviewer",
            tool="antigravity-cli",
            model="gemini-helium",
            companies=["google"],
        ),
        phase="reviewer",
        prompt="Review this change",
        workspace=api.ProjectWorkspace(path=tmp_path),
        model_cls=ReviewerOutput,
        readable_dirs=(tmp_path,),
    )
    first, retry = requests
    assert retry.prompt.startswith(first.prompt)
    assert "Do not run commands" in retry.prompt and str(tmp_path.resolve()) in retry.prompt
    assert (result.parsed is not None) == retry_succeeds
    assert retry_succeeds or "action_denied" in (result.error or "")
    events = [event.type for event in store.read_events(log.path)]
    assert events.count(EventType.TURN_FINISHED) == 2
    assert events.count(EventType.MESSAGE_COMMITTED) == int(retry_succeeds)


@pytest.mark.parametrize("invalid_output", [False, True])
def test_repair_retry_catches_invalid_challenge_output(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, invalid_output: bool
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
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

    challenge_attempts = 0
    retries: list[Path] = []

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        nonlocal challenge_attempts
        p = request.prompt
        if "Final Challenge (Phase 9)" in p:
            return _ok_result(request, _final_challenge_payload(p))
        if "Do not invoke skills" in p:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            challenge_attempts += 1
            if challenge_attempts == 1:
                if invalid_output:
                    return AskResult(
                        status=AskStatus.INVALID_OUTPUT,
                        output=TextOutput(text="{" + "x" * 80000 + "END"),
                        error="Malformed native output.",
                        duration_seconds=0.1,
                        provenance=CliProvenance(tool=request.backend.tool),
                        delivery="prompt",
                    )
                return _ok_result(request, {"verdicts": []})
            assert "CORRECTION REQUIRED" in p
            path = request.readable_dirs[-1] / "previous-output.txt"
            assert str(path) in p and path.is_file()
            if invalid_output:
                assert path.read_text().endswith("END") and "xxxEND" not in p
            retries.append(path)
            return _ok_result(request, _challenge_payload(["F1"]))
        if "Phases 7-8" in p:
            return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))
        raise AssertionError("Unexpected prompt")

    result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)
    assert challenge_attempts == 2
    assert retries and not retries[0].exists()
    assert result.trustworthy


def test_complete_comparison_is_readable_after_preview(tmp_path: Path) -> None:
    path = tmp_path / "comparison.diff"
    preview = pipeline._prior_comparison("old", "new\n" * 1000 + "tail", path)
    assert str(path) in preview and "tail" not in preview
    assert "+tail" in path.read_text()
    assert "unavailable" in pipeline._prior_comparison(None, "current", path)


def test_evidence_tracks_changed_occurrences_in_known_pairs() -> None:
    from magoo.findings.evidence import check_evidence

    before = {"other": "x=1", "a": "x=2", "b": None, "gone": "x=2", "same": "x=2\ndone"}
    after = {"other": "x=2", "a": "x=2\nx=2", "b": "x=2", "gone": None, "same": "x=2\nchanged"}
    assert check_evidence("quote", "2", current=after, prior=before) == ["a:2", "b:1", "other:1"]
    assert check_evidence("quote", "x=2", current=after, prior=before, path="a") == ["a:2"]
    assert check_evidence("deletion", "2", current=after, prior=before) == ["gone:1"]
    assert check_evidence("deletion", "2", current={}, prior=before) == []
    assert check_evidence("quote", "x", current=after, prior=before, path="other") == []
    assert check_evidence(
        "quote", "beta", prior={"test": "alpha\n\nbeta"}, current={"test": "beta\n\nbeta"}
    ) == ["test:1"]
    assert (
        check_evidence(
            "quote",
            "start() finish()",
            prior={"test": "start()\nfinish() # old"},
            current={"test": "start()\nfinish() # new"},
        )
        == []
    )
    assert check_evidence(
        "quote",
        "foo bar",
        prior={"test": "foo bar original\nquux\nbar tail"},
        current={"test": "foo bar revised\nfoo\nbar tail"},
    ) == ["test:2"]
    repeated = {"test": "x = 1\n" * 201}
    updated = {"test": "y = 2\n" + "x = 1\n" * 200}
    assert check_evidence("quote", "x = 1", current=updated, prior=repeated) == []
    assert check_evidence(
        "quote", "one two", current={"test": "\none\n\ntwo"}, prior={"test": None}
    ) == ["test:2"]


@pytest.mark.parametrize(
    "scenario", ["resolved", "distinct", "relocated", "cursor_retry", "other_file", "manual"]
)
def test_prior_rerun_verifies_resolution_and_preserves_new_findings(
    repo: Path, magoo_home: Path, tmp_path: Path, scenario: str
) -> None:
    relocated = scenario == "relocated"
    with_new_finding = scenario in {"distinct", "relocated"}
    cursor_retry = scenario == "cursor_retry"
    filename = "Makefile" if scenario == "distinct" else "app.py"
    # Run 1: uncommitted change introduces div() without zero guard.
    original = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n"
    (repo / filename).write_text(original, encoding="utf-8")
    t1 = local_target.resolve(repo)
    cfg1 = resolve_run_config(
        repo_root=repo,
        trusted_source=t1.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
    p1, i1 = build_plan(
        repo_root=repo, target=t1, config=cfg1, preflight=_preflight, env={}, home=tmp_path
    )
    r1_folder = pipeline.prepare_run(repo_root=repo, target=t1, config=cfg1, plan=p1, inputs=i1)

    def ask_run1(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Final Challenge (Phase 9)" in p:
            return _ok_result(request, _final_challenge_payload(p))
        if "Do not invoke skills" in p:
            payload = _baseline_payload()
            payload["concerns"][0]["location"] = f"{filename}:6"
            return _ok_result(request, payload)
        if "Phases 2-4" in p:
            payload = _reviewer_payload(list(LENSES))
            payload["findings"][0]["location"] = f"{filename}:6"
            return _ok_result(request, payload)
        if "Phase 5 (Adversarial Challenge)" in p:
            return _ok_result(request, _challenge_payload(["F1"]))
        payload = _reconcile_payload(finding_ids=["F1"])
        payload["findings"][0]["location"] = f"{filename}:6"
        return _ok_result(request, payload)

    res1 = pipeline.execute_run(r1_folder, ask=ask_run1, target=t1, config=cfg1)
    assert res1.trustworthy
    add_note(r1_folder, "F1", "Added zero check in div()")
    if scenario == "manual":
        from magoo.findings.evidence import close_finding

        close_finding(r1_folder, "F1", "resolve", "handled manually")
    if scenario == "other_file":
        (repo / "helper.py").write_text("if b == 0: return 0")
        # Earlier runs can lack this newly introduced path.
        store.write_json(r1_folder.touched_files, {"version": 1, "files": {filename: original}})

    # Run 2: fix the original finding. A new finding can reuse its draft ID.
    revised = (
        "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n"
        "    if b == 0:\n        raise ValueError('zero denominator')\n    return a / b\n"
    )
    if relocated:
        revised = "# Module overview\n" * 6 + original
    elif with_new_finding:
        revised += "\n\ndef invert(n):\n    return 1 / n\n"
    (repo / filename).write_text(revised, encoding="utf-8")
    t2 = local_target.resolve(repo)
    overrides = {"tool": "claude"}
    if cursor_retry:
        overrides.update(synthesizer_tool="cursor", synthesizer_model="composer-2.5")
    cfg2 = resolve_run_config(
        repo_root=repo,
        trusted_source=t2.trusted_source,
        recipe_ref="standard",
        overrides=overrides,
    )
    p2, i2 = build_plan(
        repo_root=repo,
        target=t2,
        config=cfg2,
        prior="last",
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    assert p2.prior == 1
    r2_folder = pipeline.prepare_run(repo_root=repo, target=t2, config=cfg2, plan=p2, inputs=i2)
    fail_reconcile = cursor_retry
    synthesis_attempts = 0
    stages_called: list[str] = []

    def ask_run2(request: AskRequest, **_kwargs: object) -> AskResult:
        nonlocal synthesis_attempts
        p = request.prompt
        if "Final Challenge (Phase 9)" in p:
            stages_called.append("final challenge")
            return _ok_result(request, _final_challenge_payload(p))
        if "Do not invoke skills" in p:
            stages_called.append("baseline")
            return _ok_result(request, {"concerns": [], "no_concerns_reason": "Looks safe now."})
        if "Phases 2-4" in p:
            stages_called.append("reviewer")
            payload = _reviewer_payload(list(LENSES), with_finding=with_new_finding or cursor_retry)
            if with_new_finding:
                payload["findings"][0].update(
                    title="Division by zero in invert()",
                    location=f"{filename}:12",
                    evidence="invert(0) raises ZeroDivisionError.",
                    quote="return 1 / n",
                    why="No guard on n == 0.",
                )
                if relocated:
                    payload["findings"][0].update(
                        title="Division by zero in relocated div()",
                        evidence="div(1, 0) still raises after the line moved.",
                        quote="return a / b",
                        why="The guard is still missing.",
                    )
            return _ok_result(request, payload)
        if "Phase 5 (Adversarial Challenge)" in p:
            stages_called.append("challenger")
            challenge = _challenge_payload(["F1"] if with_new_finding or cursor_retry else [])
            if cursor_retry:
                challenge["verdicts"][0].update(
                    verdict="dropped", challenge="Denominator is guarded."
                )
            return _ok_result(request, challenge)
        assert f"<untrusted-diff>\n{t2.diff}\n</untrusted-diff>" in p
        stages_called.append("reconciler")
        synthesis_attempts += 1
        payload = _reconcile_payload(
            finding_ids=["F1"] if with_new_finding else [],
            baseline_id=None,
            prior_verdicts=[
                {
                    "id": "F1",
                    "verdict": "still_open" if relocated else "resolved",
                    "evidence_kind": None if relocated else "quote",
                    "evidence_text": None if relocated else "raise ValueError('zero denominator')",
                    "comment": "Still open at the new location."
                    if relocated
                    else "Zero guard added.",
                    "same_as_new": ["F1"] if relocated else [],
                    "objection": None,
                }
            ],
        )
        if scenario == "manual":
            payload["prior_verdicts"] = []
        if scenario == "other_file":
            payload["prior_verdicts"][0].update(evidence_path="helper.py", evidence_text="0")
        if with_new_finding:
            payload["reconciliation"]["method_only"] = [
                {"finding_id": "F1", "kept": True, "reason": "Verified division by zero."}
            ]
            payload["findings"][0].update(
                title="Division by zero in invert()",
                location=f"{filename}:12",
                evidence=f"invert(0) raises ZeroDivisionError at {filename}:12.",
                quote="return 1 / n",
                action="Raise ValueError when n == 0.",
                suggestion=None,
            )
            if relocated:
                payload["findings"][0].update(
                    title="Division by zero in relocated div()",
                    evidence="div(1, 0) still raises after the line moved.",
                    quote="return a / b",
                    action="Raise ZeroDivisionError at the current division site.",
                    suggestion=(
                        "    if not b:\n        raise ZeroDivisionError('empty denominator')"
                    ),
                )
        if cursor_retry:
            assert request.backend.tool is api.AIToolID.CURSOR
            assert request.response_schema is None
            assert "F1 (dropped)" in p and "Open findings from Run 1" in p
            example = p.split("## Output format (strict JSON)", 1)[1].split("```json\n", 1)[1]
            verdict_example = json.loads(example.split("\n```", 1)[0])["prior_verdicts"][0]
            assert set(verdict_example) == set(payload["prior_verdicts"][0]) | {"evidence_path"}
            assert verdict_example["id"] == "F1" and verdict_example["verdict"] == "still_open"
            if fail_reconcile:
                if synthesis_attempts == 2:
                    correction = p.split("## CORRECTION REQUIRED", 1)[1]
                    assert (
                        "prior_verdicts.0.verdict: Input should be 'resolved' or 'still_open'"
                        in correction
                    )
                    assert "prior_verdicts.0.reason: Extra inputs are not permitted" in correction
                payload["prior_verdicts"] = [
                    {"id": "F1", "verdict": "eliminated", "reason": "Phase 5 rejected the draft."}
                ]
            return _ok_result(request, payload, as_json_output=False)
        return _ok_result(request, payload)

    res2 = pipeline.execute_run(r2_folder, ask=ask_run2, target=t2, config=cfg2)
    if cursor_retry:
        assert not res2.trustworthy and res2.exit_code == EXIT_GATE_FAILED
        assert synthesis_attempts == 2
        assert "final challenge" not in stages_called
        assert "prior_verdicts.0.verdict" in (res2.receipts.reconciler.error or "")
        fail_reconcile = False
        stages_called.clear()
        res2 = pipeline.execute_run(r2_folder, ask=ask_run2, resume=True)
        assert stages_called == ["reconciler", "final challenge"]
    assert res2.trustworthy
    assert res2.exit_code == (EXIT_P1 if with_new_finding else EXIT_CLEAN)
    loaded2 = load_outcome(r2_folder)
    f1 = loaded2.get("F1")
    if scenario == "manual":
        assert f1.status == "resolved" and f1.author_resolution is not None
        assert f1.resolved_evidence is None
        assert loaded2.manual_resolutions == 1
        assert not f1.can_reopen(loaded2.run)
        return
    if scenario == "other_file":
        assert f1.resolved_evidence and f1.resolved_evidence.locations == ["helper.py:1"]
    if relocated:
        assert [finding.id for finding in loaded2.findings] == ["F1"]
        assert f1.status == "open"
        assert f1.location == f"{filename}:12"
        assert f1.evidence == "div(1, 0) still raises after the line moved."
        assert f1.suggestion and "empty denominator" in f1.suggestion
        assert f1.notes[0].text == "Added zero check in div()"
        assert f1.first_run == 1 and not f1.new
        assert {ref.run for ref in f1.turns} == {1, 2}
        assert [entry.run for entry in f1.history] == [1, 2]
        assert f"**Anchor:** `{filename}:12`" in r2_folder.comments_draft_md.read_text()
    else:
        assert f1.status == "resolved"
        assert f1.resolved_evidence is not None
        assert f1.resolved_evidence.kind == "quote"
    if scenario == "distinct":
        f2 = loaded2.get("F2")
        assert f2.status == "open"
        assert f2.title == "Division by zero in invert()"

    # Also verify dismissal persists on a finding.
    dismiss_finding(r1_folder, "F1", "accepted risk")
    assert load_outcome(r1_folder).get("F1").status == "dismissed"
    assert store.run_ids(repo) == [1, 2]


@pytest.mark.parametrize("unsafe_path", ["leaf", "ancestor", "collision", "traversal"])
def test_untracked_snapshot_cannot_redirect_a_worktree_write(
    tmp_path: Path, unsafe_path: str
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"original")
    sentinel.chmod(0o640)
    if unsafe_path == "leaf":
        (worktree / "sentinel").symlink_to(sentinel)
        destination = "sentinel"
    elif unsafe_path == "ancestor":
        (worktree / "ancestor").symlink_to(tmp_path, target_is_directory=True)
        destination = "ancestor/sentinel"
    elif unsafe_path == "collision":
        (worktree / "sentinel").write_bytes(b"tracked")
        destination = "sentinel"
    else:
        destination = "../sentinel"
    meta = {
        "untracked": [{"path": destination, "b64": base64.b64encode(b"unexpected"), "mode": 0o755}]
    }

    with pytest.raises(GitError, match=destination):
        pipeline._materialize_meta(meta, worktree)

    assert sentinel.read_bytes() == b"original"
    assert sentinel.stat().st_mode & 0o777 == 0o640
    if unsafe_path == "collision":
        assert (worktree / "sentinel").read_bytes() == b"tracked"


@pytest.mark.parametrize("phase", ["synthesizer", "final-challenge"])
def test_checkpoint_survives_an_exception_and_reopens(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, phase: str
) -> None:
    from typer.testing import CliRunner

    from magoo.cli.main import app

    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    config = resolve_run_config(
        repo_root=root,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=root, target=target, config=config, preflight=_preflight, env={}, home=tmp_path
    )
    run = pipeline.prepare_run(
        repo_root=root, target=target, config=config, plan=plan, inputs=inputs
    )

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Do not invoke skills" in p:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            return _ok_result(request, _challenge_payload(["F1"]))
        if "Phases 7-8" in p and phase != "synthesizer":
            return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))
        raise RuntimeError("provider stopped")

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    assert result.exit_code == EXIT_GATE_FAILED and not result.trustworthy
    partial = json.loads(_as_json(result, previous_plan_id="abcdef"))
    assert partial["previous_plan_id"] == "abcdef"
    assert partial["effective_preview"] == result.plan.dump()
    assert partial["failed_phase"] == phase
    assert "provider stopped" in str(partial["gate_reasons"])
    expected = "unclassified" if phase == "synthesizer" else "findings"
    (entry,) = partial[expected]
    assert entry["id"] == "F1" and entry["evidence"]
    assert ("priority" in entry) == (phase != "synthesizer")
    report = Path(partial["html"]).read_text()
    assert entry["title"] in report and " data-posting-available>" not in report
    assert not run.findings_json.exists()
    with pytest.raises(FindingError):
        load_completed_outcome(run)
    reopened = CliRunner().invoke(app, ["report", "last", "-C", str(root), "--json"])
    assert reopened.exit_code == EXIT_GATE_FAILED, reopened.output
    assert json.loads(reopened.stdout)[expected] == [entry]
    run.update_state(status="stopped", exit_code=3)
    stopped = CliRunner().invoke(app, ["report", "last", "-C", str(root), "--json"])
    assert stopped.exit_code == 3
    assert json.loads(stopped.stdout)[expected] == [entry]


@pytest.mark.parametrize("verdict", ["refuted", "missing", "unconfirmed", "incomplete"])
def test_final_challenge_reviews_baseline_promotions_and_gates_publication(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, verdict: str
) -> None:
    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    config = resolve_run_config(
        repo_root=root,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=root,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=root, target=target, config=config, plan=plan, inputs=inputs
    )
    calls = 0

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        nonlocal calls
        prompt = request.prompt
        if "Final Challenge (Phase 9)" in prompt:
            calls += 1
            assert "<untrusted-diff>\n" in prompt
            assert "Division by zero in div()" in prompt
            assert "baseline" in prompt
            answer = _final_challenge_payload(prompt)
            if verdict == "missing":
                answer["verdicts"] = []
            elif verdict == "incomplete":
                answer["review_complete"] = False
                answer["summary"] = "A material contradiction remains."
            else:
                answer["verdicts"][0].update(
                    verdict=verdict,
                    priority=None,
                    evidence="Inspected the actual caller at app.py:6.",
                )
            return _ok_result(request, answer)
        if "Do not invoke skills" in prompt:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in prompt:
            return _ok_result(request, _reviewer_payload(list(LENSES), with_finding=False))
        if "Phase 5 (Adversarial Challenge)" in prompt:
            return _ok_result(request, {"verdicts": []})
        assert "Phases 7-8" in prompt
        synthesis = _reconcile_payload(finding_ids=["F1"])
        synthesis["reconciliation"] = {
            "in_both": [],
            "method_only": [],
            "baseline_only": [
                {
                    "baseline_id": "B1",
                    "promoted": True,
                    "investigation": "Checked div().",
                    "reason": "Missing zero guard.",
                }
            ],
        }
        synthesis["findings"][0]["source_ids"] = ["B1"]
        return _ok_result(request, synthesis)

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    receipt = result.receipts.final_challenge
    assert receipt is not None
    assert receipt.input_ids == ["F1"]
    assert result.receipts.challenger.turn_id
    assert result.receipts.reconciler.promoted_ids == ["B1"]

    if verdict == "refuted":
        assert calls == 1 and result.trustworthy
        assert result.exit_code == EXIT_CLEAN
        outcome = load_completed_outcome(run)
        assert not outcome.findings
        assert outcome.raw_findings[0].status == "refuted"
        assert outcome.raw_findings[0].history[-1].status == "refuted"
        assert "refuted in Phase 9" in outcome.dropped[0]
        assert not run.comments_draft_md.exists()
        return

    assert calls == (2 if verdict == "missing" else 1)
    assert result.exit_code == EXIT_GATE_FAILED
    assert not result.trustworthy
    assert not result.receipts.overall_passed
    assert not run.findings_json.exists()
    assert not run.report_html.exists()
    assert not run.comments_draft_md.exists()
    with pytest.raises(FindingError, match="passing receipts"):
        load_completed_outcome(run)
    partial = json.loads(_as_json(result))
    assert not partial["trustworthy"] and partial["status"] == "incomplete"
    assert partial["failed_phase"] == "final-challenge"
    assert partial["unclassified"] == []
    assert Path(partial["html"]).is_file()
    if verdict in {"incomplete", "missing"}:
        assert [item["id"] for item in partial["findings"]] == ["F1"]
        assert "Division by zero" in Path(partial["html"]).read_text()
    if verdict == "unconfirmed":
        assert not partial["findings"]
        assert receipt.review_complete
        assert [(b.id, b.priority, b.evidence_failed) for b in receipt.blockers] == [
            ("F1", "P1", False)
        ]
        assert "Unresolved blocking findings: F1 (P1)" in result.receipts.reasons[-1]
    else:
        assert not receipt.review_complete and not receipt.blockers

    seats: list[str] = []

    def ask_on_resume(request: AskRequest, **_kwargs: object) -> AskResult:
        if "Phases 7-8" in request.prompt:
            # Only a new reconciliation can answer an objection to the report itself.
            seats.append("reconciler")
            assert "Correct the rejected report" in request.prompt
            assert "A material contradiction remains." in request.prompt
            assert "<untrusted-previous-report>" in request.prompt
            return ask(request)
        seats.append("final challenge")
        assert "Final Challenge (Phase 9)" in request.prompt
        return _ok_result(request, _final_challenge_payload(request.prompt))

    resumed = pipeline.execute_run(run, ask=ask_on_resume, resume=True)
    assert seats == ["reconciler"] * (verdict == "incomplete") + ["final challenge"]
    assert resumed.trustworthy
    assert resumed.exit_code == EXIT_P1
    assert not run.checkpoint.exists()
    assert not Path(partial["html"]).exists()
    assert load_completed_outcome(run).findings[0].raised_by == ["baseline"]
    assert run.final_challenge_md.is_file()

    # Saved results from the current plan still require Phase 9 at delivery time.
    saved_receipts = store.read_json(run.receipts)
    saved_receipts.pop("final_challenge")
    store.write_json(run.receipts, saved_receipts)
    with pytest.raises(FindingError, match="passing receipts"):
        load_completed_outcome(run)
    # A review completed before this requirement keeps its existing result.
    store.write_json(run.plan, {**store.read_json(run.plan), "version": 2})
    assert load_completed_outcome(run).findings[0].id == "F1"


@pytest.mark.parametrize("baseline_has_concern", [False, True])
def test_resuming_version_two_preserves_approved_empty_stage_shortcuts(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, baseline_has_concern: bool
) -> None:
    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    config = resolve_run_config(
        repo_root=root, trusted_source=target.trusted_source, overrides={"tool": "claude"}
    )
    plan, inputs = build_plan(
        repo_root=root, target=target, config=config, preflight=_preflight, env={}, home=tmp_path
    )
    legacy_plan = plan.model_copy(
        update={
            "version": 2,
            "max_sessions": 8,
            "seats": [
                seat.model_copy(update={"model": None, "model_source": None}) for seat in plan.seats
            ],
        }
    )
    run = pipeline.prepare_run(
        repo_root=root, target=target, config=config, plan=legacy_plan, inputs=inputs
    )
    calls: list[str] = []

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        assert request.backend.model is None, "Resume uses the approved legacy backend settings."
        prompt = request.prompt
        if "Do not invoke skills" in prompt:
            calls.append("baseline")
            baseline = (
                _baseline_payload()
                if baseline_has_concern
                else {"concerns": [], "no_concerns_reason": "No concerns."}
            )
            return _ok_result(request, baseline)
        if "Phases 2-4" in prompt:
            calls.append("reviewer")
            payload = _reviewer_payload(list(LENSES), with_finding=False)
            # Older plans used a length check for lens coverage.
            payload["lens_notes"][0]["notes"] = "Not checked"
            return _ok_result(request, payload)
        assert baseline_has_concern and "Phases 7-8" in prompt
        calls.append("synthesizer")
        return _ok_result(request, _reconcile_payload(finding_ids=[]))

    result = pipeline.execute_run(run, ask=ask, resume=True)
    assert result.trustworthy
    assert set(calls[:2]) == {"baseline", "reviewer"}
    assert calls[2:] == (["synthesizer"] if baseline_has_concern else [])
    assert result.receipts.final_challenge is None
    assert result.exit_code == EXIT_CLEAN


def test_phase9_zero_tool_steps_warning_distinguishes_zero_from_unavailable() -> None:
    from magoo.engine.receipts import (
        BaselineReceipt,
        ChallengerReceipt,
        FinalChallengeReceipt,
        ReconcilerReceipt,
        ReviewerReceipt,
        RunReceipts,
    )

    def _receipts(tool_steps: int | None, input_ids: list[str]) -> RunReceipts:
        r = RunReceipts(
            recipe="standard",
            baseline=BaselineReceipt(status="confirmed", sha256="abc", isolated=True, turn_id="t0"),
            reviewers=[
                ReviewerReceipt(seat_id="rev", status="confirmed", tool_steps=2, turn_id="t1")
            ],
            challenger=ChallengerReceipt(
                status="confirmed", input_ids=["F1"], tool_steps=2, turn_id="t2"
            ),
            reconciler=ReconcilerReceipt(
                status="confirmed", baseline_seal_intact=True, turn_id="t3"
            ),
            final_challenge=FinalChallengeReceipt(
                status="confirmed",
                input_ids=input_ids,
                tool_steps=tool_steps,
                turn_id="t4",
            ),
        )
        r.evaluate()
        return r

    r_zero = _receipts(tool_steps=0, input_ids=["F1"])
    assert r_zero.overall_passed
    assert any("Final challenge answered with 0 tool steps" in w for w in r_zero.warnings)

    r_none = _receipts(tool_steps=None, input_ids=["F1"])
    assert r_none.overall_passed
    assert not any("Final challenge answered with 0 tool steps" in w for w in r_none.warnings)

    r_empty = _receipts(tool_steps=0, input_ids=[])
    assert r_empty.overall_passed
    assert not any("Final challenge answered with 0 tool steps" in w for w in r_empty.warnings)


@pytest.mark.parametrize("case", ["repair", "blocking", "nonblocking", "missing_snapshot"])
def test_full_review_checks_challenge_citations_before_synthesis(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, case: str
) -> None:
    repair = case == "repair"
    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    config = resolve_run_config(
        repo_root=root,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=root,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=root, target=target, config=config, plan=plan, inputs=inputs
    )
    stage_two = 0
    phase_nine = 0
    unknown = {
        "path": "snapshot:flow-manager/client.py",
        "start_line": 1,
        "end_line": 1,
        "excerpt": "Caller requests a division.",
    }
    valid = {"path": "app.py", "start_line": 6, "end_line": 6, "excerpt": "return a / b"}

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        nonlocal stage_two, phase_nine
        prompt = request.prompt
        if "Do not invoke skills" in prompt:
            assert request.inspection_root and (request.inspection_root / "app.py").is_file()
            return _ok_result(request, _baseline_payload())
        assert "registered read-only snapshots" in prompt
        if "Phases 2-4" in prompt:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in prompt:
            stage_two += 1
            if stage_two == 2:
                assert "Snapshot `flow-manager` is unregistered" in prompt
            output = _challenge_payload(["F1"])
            if case == "missing_snapshot":
                output["verdicts"][0].update(
                    verdict="unconfirmed",
                    depends_on_outside_diff=True,
                    missing_snapshot="flow-manager",
                )
            else:
                output["verdicts"][0].update(
                    depends_on_outside_diff=True,
                    code_evidence=[valid if repair and stage_two == 2 else unknown],
                )
            return _ok_result(request, output)
        if "Phases 7-8" in prompt:
            assert stage_two == (1 if case == "missing_snapshot" else 2)
            if not repair:
                assert "## Candidates with unresolved evidence" in prompt
                expected = (
                    "Missing snapshot: flow-manager"
                    if case == "missing_snapshot"
                    else "Snapshot `flow-manager` is unregistered"
                )
                assert expected in prompt
            output = _reconcile_payload(finding_ids=["F1"])
            if case == "nonblocking":
                output["findings"][0]["priority"] = "P2"
            return _ok_result(request, output)
        assert "Final Challenge (Phase 9)" in prompt
        phase_nine += 1
        output = _final_challenge_payload(prompt)
        if repair:
            output["verdicts"][0].update(code_evidence=[valid])
        elif phase_nine == 1:
            output["verdicts"][0].update(code_evidence=[unknown])
        else:
            correction = prompt.split("## CORRECTION REQUIRED", 1)[1]
            assert "Snapshot `flow-manager` is unregistered" in correction
            assert "Quote contiguous verbatim excerpts" not in correction
            output["verdicts"][0].update(verdict="unconfirmed", priority=None)
        return _ok_result(request, output)

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    assert result.trustworthy is (case in {"repair", "nonblocking"})
    assert result.receipts.challenger.evidence_pending_ids == ([] if repair else ["F1"])
    if case == "nonblocking":
        assert phase_nine == 1 and result.exit_code == EXIT_CLEAN
        outcome = load_completed_outcome(run)
        assert outcome.raw_findings[0].status == "unconfirmed"
        assert not any(outcome.counts().values())
    if case in {"blocking", "missing_snapshot"}:
        assert result.exit_code == EXIT_GATE_FAILED
        assert not run.findings_json.exists()
        final = result.receipts.final_challenge
        assert final is not None and final.blockers[0].evidence_failed
        assert "Snapshot `flow-manager` is unregistered" in final.blockers[0].evidence

        def ask_on_resume(request: AskRequest, **_kwargs: object) -> AskResult:
            assert "Final Challenge (Phase 9)" in request.prompt
            output = _final_challenge_payload(request.prompt)
            # A blocking candidate carried from Stage 2 still needs a verifiable citation.
            output["verdicts"][0].update(code_evidence=[valid])
            return _ok_result(request, output)

        resumed = pipeline.execute_run(run, ask=ask_on_resume, resume=True)
        assert resumed.trustworthy and resumed.exit_code == EXIT_P1
        assert resumed.receipts.challenger.evidence_pending_ids == ["F1"]


@pytest.mark.parametrize(
    ("tool", "model", "fail_first"),
    [("cursor", "composer-2.5-fast", False), ("grok", "grok-4.7", True)],
)
def test_reconciliation_hands_omitted_evidence_to_final_challenge(
    repo_with_branch: Path,
    magoo_home: Path,
    tmp_path: Path,
    tool: str,
    model: str,
    fail_first: bool,
) -> None:
    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": tool, "model": model, "effort": None},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )
    valid = {"path": "app.py", "start_line": 6, "end_line": 6, "excerpt": "return a / b"}
    invalid = {**valid, "excerpt": "return a / 1"}
    phase_nine_attempts = 0
    deferred_id = ""
    refuted_id = ""
    resuming = False

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        nonlocal phase_nine_attempts, deferred_id, refuted_id
        prompt = request.prompt
        assert request.backend.tool.value == tool
        if "Final Challenge (Phase 9)" in prompt:
            phase_nine_attempts += 1
            body = prompt.split("<untrusted-proposed-findings>\n", 1)[1]
            rows = json.loads(body.split("\n</untrusted-proposed-findings>", 1)[0])
            assert len({item["id"] for item in rows}) == 3
            by_source = {row.get("source_id"): row for row in rows}
            carried, refuted = by_source["F1"], by_source["F2"]
            assert carried["id"] != "F1" and carried["priority"] is None
            assert "Evidence verification failed" in carried["challenge_summary"]
            assert "Baseline overlap: B1: Same zero-div bug." in carried["challenge_summary"]
            assert carried["quote"] == "return a / b"
            assert "Reconciler: Omitted pending evidence." in refuted["challenge_summary"]
            deferred_id, refuted_id = carried["id"], refuted["id"]
            evidence = [invalid if fail_first and not resuming else valid]
            payload = _final_challenge_payload(prompt)
            verdicts = {entry["id"]: entry for entry in payload["verdicts"]}
            verdicts[deferred_id].update(
                priority="P2",
                code_evidence=evidence,
                assessment={
                    "confidence": 91,
                    "introduced": "introduced",
                    "impact": "A zero denominator causes an exception.",
                    "action": "Reject zero before dividing.",
                },
            )
            if resuming and phase_nine_attempts == ATTEMPTS_PER_TURN + 1:
                # Verified citations alone cannot turn an unclassified draft into a finding.
                del verdicts[deferred_id]["assessment"]
            elif resuming:
                assert f"{deferred_id}: a confirmed draft with no provisional priority" in prompt
            if fail_first:
                verdicts[refuted_id].update(
                    verdict="unconfirmed",
                    priority=None,
                    code_evidence=evidence,
                    max_unconfirmed_priority="P2",
                )
            else:
                verdicts[refuted_id].update(verdict="refuted", priority=None, code_evidence=[valid])
            return _ok_result(request, payload)
        assert not resuming, "Resume should reuse all stages before the final challenge."
        if "Do not invoke skills" in prompt:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in prompt:
            payload = _reviewer_payload(list(LENSES))
            first = payload["findings"][0]
            first["title"] = "Draft carried to final challenge"
            payload["findings"].extend(
                [
                    {**first, "title": "Draft to refute"},
                    {**first, "title": "Ordinary classified finding"},
                ]
            )
            return _ok_result(request, payload)
        if "Phase 5 (Adversarial Challenge)" in prompt:
            payload = _challenge_payload(["F1", "F2", "F3"])
            for entry in payload["verdicts"][:2]:
                entry.update(depends_on_outside_diff=True, code_evidence=[invalid])
            return _ok_result(request, payload)
        assert "Phases 7-8" in prompt and "Candidates with unresolved evidence" in prompt
        assert "CORRECTION REQUIRED" not in prompt
        payload = _reconcile_payload(finding_ids=["F3"])
        payload["reconciliation"]["in_both"][0]["finding_ids"].append("F1")
        payload["dropped"] = [{"id": "F2", "reason": "Omitted pending evidence."}]
        return _ok_result(request, payload)

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    assert result.receipts.challenger.evidence_pending_ids == ["F1", "F2"]
    assert result.receipts.reconciler.deferred_evidence_ids == ["F1", "F2"]
    assert result.receipts.reconciler.status == "confirmed"
    if fail_first:
        assert result.exit_code == EXIT_GATE_FAILED and not run.findings_json.exists()
        final = result.receipts.final_challenge
        assert final is not None
        assert [(b.id, b.priority, b.evidence_failed) for b in final.blockers] == [
            (deferred_id, None, True),
            (refuted_id, None, True),
        ]
        assert phase_nine_attempts == ATTEMPTS_PER_TURN
        resuming = True
        result = pipeline.execute_run(run, ask=ask, resume=True)
    assert result.trustworthy
    outcome = load_completed_outcome(run)
    assert set(finding.id for finding in outcome.findings) == {"F1", deferred_id}
    carried_finding = outcome.get(deferred_id)
    assert carried_finding.title == "Draft carried to final challenge"
    assert carried_finding.priority == "P2" and carried_finding.confidence == 91
    assert carried_finding.requires_snapshot_evidence
    assert carried_finding.raised_by == ["baseline", "reviewer"]
    assert {turn.participant for turn in carried_finding.turns} == {
        "baseline",
        "reviewer",
        "final-challenge",
    }
    assert carried_finding.quote == "return a / b"
    disposition = "unconfirmed" if fail_first else "refuted"
    assert outcome.dropped == [
        f"{refuted_id} — {disposition} in Phase 9: Rechecked the triggering path at app.py:6."
    ]


@pytest.mark.parametrize("case", ["valid", "repaired", "stale_receipt"])
def test_verified_context_without_a_trigger_stays_an_observation(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, case: str
) -> None:
    root = repo_with_branch
    target = branch_target.resolve(root, "feature")
    config = resolve_run_config(
        repo_root=root,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude", "confidence": 80},
    )
    plan, inputs = build_plan(
        repo_root=root,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    run = pipeline.prepare_run(
        repo_root=root, target=target, config=config, plan=plan, inputs=inputs
    )
    challenge_calls = 0
    synthesis_calls = 0
    resuming = False
    observation = "Check whether production callers can pass an unchecked divisor to div()."

    def ask(request: AskRequest, **_kwargs: object) -> AskResult:
        nonlocal challenge_calls, synthesis_calls
        prompt = request.prompt
        if "Do not invoke skills" in prompt:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in prompt:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in prompt:
            challenge_calls += 1
            if challenge_calls == 2:
                assert "out of bounds" in prompt
            ref = {
                "path": "app.py",
                "start_line": 6,
                "end_line": 6,
                "excerpt": "return a / b",
            }
            if case == "repaired" and challenge_calls == 1:
                ref["end_line"] = 99
                ref["excerpt"] = "missing from the checkout"
            output = _challenge_payload(["F1"])
            output["verdicts"][0].update(
                verdict="unconfirmed",
                depends_on_outside_diff=True,
                code_evidence=[ref],
                challenge="Verified the division. Caller code does not establish reachability.",
            )
            return _ok_result(request, output)
        if "Phases 7-8" in prompt:
            synthesis_calls += 1
            assert "## Candidates with unresolved evidence" not in prompt
            if synthesis_calls == 1 and case == "valid":
                output = _reconcile_payload(finding_ids=["F1"])
                output["findings"][0]["confidence"] = 60
                return _ok_result(request, output)
            if case == "valid":
                assert "Reconciliation contains unknown ID(s): F1" in prompt
            output = _reconcile_payload(finding_ids=[])
            output["dropped"] = [{"id": "F1", "reason": "Trigger is speculative."}]
            output["release_checks"] = [observation]
            return _ok_result(request, output)
        assert "Final Challenge (Phase 9)" in prompt
        output = _final_challenge_payload(prompt)
        assert not output["verdicts"]
        if case == "stale_receipt" and not resuming:
            output["review_complete"] = False
        return _ok_result(request, output)

    result = pipeline.execute_run(run, ask=ask, target=target, config=config)
    if case == "stale_receipt":
        assert result.exit_code == EXIT_GATE_FAILED
        result.receipts.challenger.evidence_pending_ids = ["F1"]
        result.receipts.write(run)
        resuming = True
        result = pipeline.execute_run(run, ask=ask, resume=True)

    assert challenge_calls == (2 if case == "repaired" else 1)
    assert synthesis_calls == (1 if case == "repaired" else 2)
    assert result.trustworthy and result.exit_code == EXIT_CLEAN
    assert result.receipts.challenger.unconfirmed_ids == ["F1"]
    assert not result.receipts.challenger.evidence_pending_ids
    outcome = load_completed_outcome(run)
    assert not outcome.raw_findings
    assert outcome.release_checks == [observation]
    assert "F1 — Trigger is speculative." in outcome.dropped


def test_verify_code_evidence_checks_worktree_related_and_safety(tmp_path: Path) -> None:
    from magoo.findings.evidence import verify_code_evidence
    from magoo.method.schemas import CodeEvidenceRef

    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "src").mkdir()
    (wt / "src" / "auth.py").write_text(
        "def guard(user):\n    if user is None:\n        return False\n    return True\n",
        encoding="utf-8",
    )
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret-token\n", encoding="utf-8")
    (wt / "src" / "link.py").symlink_to(outside)

    related = tmp_path / "related-api"
    related.mkdir()
    (related / "client.py").write_text("TIMEOUT = 30\n", encoding="utf-8")

    ok, errs = verify_code_evidence(
        [
            CodeEvidenceRef(
                path="src/auth.py",
                start_line=2,
                end_line=3,
                excerpt="if user is None: return False",
            )
        ],
        worktree=wt,
    )
    assert ok and errs == []

    ok_rel, errs_rel = verify_code_evidence(
        [
            CodeEvidenceRef(
                path="api@abc/client.py", start_line=1, end_line=1, excerpt="TIMEOUT = 30"
            )
        ],
        worktree=wt,
        related_roots={"api@abc": related},
    )
    assert ok_rel and errs_rel == []

    explicit = CodeEvidenceRef(
        path="snapshot:api@abc/client.py", start_line=1, end_line=1, excerpt="TIMEOUT = 30"
    )
    assert verify_code_evidence([explicit], worktree=wt, related_roots={"api@abc": related}) == (
        True,
        [],
    )
    ordinary = explicit.model_copy(update={"path": "api@abc/client.py"})
    assert "unregistered" in verify_code_evidence([explicit], worktree=wt)[1][0]
    assert "not found in the pinned snapshot" in verify_code_evidence([ordinary], worktree=wt)[1][0]

    ok_empty, errs_empty = verify_code_evidence([], worktree=wt)
    assert not ok_empty and "no code_evidence" in errs_empty[0]

    ok_mismatch, errs_mismatch = verify_code_evidence(
        [CodeEvidenceRef(path="src/auth.py", start_line=1, end_line=2, excerpt="return Missing")],
        worktree=wt,
    )
    assert not ok_mismatch and "did not match" in errs_mismatch[0]

    ok_oob, errs_oob = verify_code_evidence(
        [CodeEvidenceRef(path="src/auth.py", start_line=1, end_line=99, excerpt="def bad")],
        worktree=wt,
    )
    assert not ok_oob and "out of bounds" in errs_oob[0]

    (wt / "big.txt").write_text("a" * 1_100_000 + "\n" + "again\n" * 104 + "try   here\n\n  done\n")
    moved = CodeEvidenceRef(path="big.txt", start_line=500, end_line=500, excerpt="try here done")
    repeated = moved.model_copy(update={"excerpt": "again"})
    exact = repeated.model_copy(update={"start_line": 2, "end_line": 105})
    assert verify_code_evidence([moved, exact], worktree=wt) == (True, [])
    assert (moved.start_line, moved.end_line) == (106, 108)
    assert (exact.start_line, exact.end_line) == (2, 105)
    assert not verify_code_evidence([repeated], worktree=wt)[0]

    ok_traversal, _ = verify_code_evidence(
        [CodeEvidenceRef(path="../secret.txt", start_line=1, end_line=1, excerpt="top-secret")],
        worktree=wt,
    )
    assert not ok_traversal

    ok_abs, _ = verify_code_evidence(
        [CodeEvidenceRef(path=str(outside), start_line=1, end_line=1, excerpt="top-secret")],
        worktree=wt,
    )
    assert not ok_abs

    ok_symlink, _ = verify_code_evidence(
        [CodeEvidenceRef(path="src/link.py", start_line=1, end_line=1, excerpt="top-secret")],
        worktree=wt,
    )
    assert not ok_symlink

    from magoo.report.diff import DiffIndex

    split_diff = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-old1\n"
        "+new1\n"
        "@@ -300,1 +300,1 @@\n"
        "-old300\n"
        "+new300\n"
    )
    idx = DiffIndex.parse(split_diff)
    assert idx.contains("a.py", 1)
    assert idx.contains("a.py", 300)
    assert not idx.contains_range("a.py", 1, 300)
    assert pipeline._location_outside_diff("a.py:1-300", idx)
    assert not pipeline._location_outside_diff("a.py:1", idx)


def test_phase9_verifies_outside_diff_evidence_for_blocking_findings(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    import subprocess

    # Add an unchanged caller file on main and merge into feature so it lives outside the diff.
    def _git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=repo_with_branch, check=True, capture_output=True, text=True
        )

    _git("checkout", "main")
    (repo_with_branch / "caller.py").write_text(
        "from app import div\n\ndef run(x):\n"
        "    # Keep the caller's default.\n    return div(x, 0)\n",
        encoding="utf-8",
    )
    _git("add", "caller.py")
    _git("commit", "-m", "add unchanged caller")
    _git("checkout", "feature")
    _git("rebase", "main")

    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )

    def _run_with_phase9(
        *final_payloads: dict[str, Any],
        reconcile_location: str = "app.py:6",
        reconcile_priority: str = "P1",
    ) -> tuple[pipeline.SessionResult, list[str]]:
        run_folder = pipeline.prepare_run(
            repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
        )
        final_prompts: list[str] = []
        responses = iter(final_payloads)

        def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
            p = request.prompt
            if "Do not invoke skills" in p:
                return _ok_result(request, _baseline_payload())
            if "Phases 2-4" in p:
                return _ok_result(request, _reviewer_payload(list(LENSES)))
            if "Phase 5 (Adversarial Challenge)" in p:
                return _ok_result(request, _challenge_payload(["F1"]))
            if "Final Challenge (Phase 9)" in p:
                final_prompts.append(p)
                return _ok_result(request, next(responses, final_payloads[-1]))
            rec = _reconcile_payload(finding_ids=["F1"])
            rec["findings"][0]["location"] = reconcile_location
            rec["findings"][0]["priority"] = reconcile_priority
            return _ok_result(request, rec)

        result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)
        return result, final_prompts

    # 1) Outside-diff P1 confirmation WITHOUT code_evidence is downgraded to unconfirmed & fails.
    res_missing, missing_prompts = _run_with_phase9(
        {
            "verdicts": [
                {
                    "id": "F1",
                    "verdict": "confirmed",
                    "priority": "P1",
                    "evidence": "caller.py passes 0 into div().",
                    "depends_on_outside_diff": True,
                    "code_evidence": [],
                }
            ],
            "review_complete": True,
            "summary": "Checked caller.",
        }
    )
    assert not res_missing.trustworthy
    assert res_missing.exit_code == EXIT_GATE_FAILED
    assert res_missing.receipts.final_challenge is not None
    assert res_missing.receipts.final_challenge.verdicts[0].verdict == "unconfirmed"
    assert not res_missing.receipts.final_challenge.review_complete
    assert res_missing.receipts.final_challenge.blockers[0].evidence_failed
    assert "Evidence verification failed" in (res_missing.receipts.final_challenge.error or "")
    assert len(missing_prompts) == ATTEMPTS_PER_TURN
    assert "F1 code_evidence: no code_evidence references were provided" in missing_prompts[1]

    valid_excerpt = "def run(x):\n    # Keep the caller's default.\n    return div(x, 0)"
    valid_payload = {
        "verdicts": [
            {
                "id": "F1",
                "verdict": "confirmed",
                "priority": "P1",
                "evidence": "caller.py passes 0 into div().",
                "depends_on_outside_diff": True,
                "code_evidence": [
                    {"path": "caller.py", "start_line": 3, "end_line": 5, "excerpt": valid_excerpt}
                ],
            }
        ],
        "review_complete": True,
        "summary": "Verified unchanged caller against snapshot.",
    }
    res_verified, valid_prompts = _run_with_phase9(valid_payload)
    assert res_verified.trustworthy, res_verified.receipts.reasons
    assert len(valid_prompts) == 1
    final_md = (res_verified.run_dir / "final-challenge.md").read_text(encoding="utf-8")
    assert "`caller.py:3-5`" in final_md

    abbreviated_payload = deepcopy(valid_payload)
    abbreviated_payload["verdicts"][0]["code_evidence"][0]["excerpt"] = (
        "def run(x):\n    return div(x, 0)"
    )
    res_repaired, repair_prompts = _run_with_phase9(abbreviated_payload, valid_payload)
    assert res_repaired.trustworthy, res_repaired.receipts.reasons
    assert len(repair_prompts) == 2
    feedback = repair_prompts[1].split("## CORRECTION REQUIRED", 1)[1]
    assert "F1 code_evidence: `caller.py:3-5` excerpt did not match" in feedback
    assert "Reread the pinned snapshot" in feedback
    assert "contiguous verbatim excerpts, including intervening comments" in feedback
    assert "separate references for disjoint excerpts" in feedback
    repaired_final = res_repaired.receipts.final_challenge
    assert repaired_final is not None
    assert repaired_final.verdicts[0].code_evidence[0].excerpt == valid_excerpt

    # A saved final verdict is checked again before reuse after an interrupted run.
    saved_final = res_verified.receipts.final_challenge
    assert saved_final is not None
    saved_run = store.RunFolder(repo_with_branch, res_verified.run_id)
    saved_message = store.turns(saved_run)[saved_final.turn_id]
    saved_message["text"] = json.dumps(abbreviated_payload)
    store.EventLog(saved_run.events, str(saved_run.id)).emit(
        EventType.MESSAGE_COMMITTED, **saved_message
    )
    saved_run.update_state(status="stopped")
    resume_prompts: list[str] = []

    def ask_on_resume(request: AskRequest, **_kwargs: object) -> AskResult:
        assert "Final Challenge (Phase 9)" in request.prompt
        resume_prompts.append(request.prompt)
        return _ok_result(request, valid_payload)

    resumed = pipeline.execute_run(saved_run, ask=ask_on_resume, resume=True)
    assert resumed.trustworthy, resumed.receipts.reasons
    assert len(resume_prompts) == 1
    assert resumed.receipts.final_challenge is not None
    assert resumed.receipts.final_challenge.turn_id != saved_final.turn_id

    # 3) Finding anchored outside the diff fails even if depends_on_outside_diff is False.
    res_out_loc, _ = _run_with_phase9(
        {
            "verdicts": [
                {
                    "id": "F1",
                    "verdict": "refuted",
                    "priority": None,
                    "evidence": "caller.py guards zero.",
                    "depends_on_outside_diff": False,
                    "code_evidence": [],
                }
            ],
            "review_complete": True,
            "summary": "Refuted.",
        },
        reconcile_location="caller.py:5",
    )
    assert not res_out_loc.trustworthy
    assert res_out_loc.exit_code == EXIT_GATE_FAILED

    # 4) Upgrading P2 -> P1 on an unverified outside-diff claim also blocks publication.
    ellipsis_excerpt = "def run(x): ... return div(x, 0)"
    abbreviated_payload["verdicts"][0]["code_evidence"][0]["excerpt"] = ellipsis_excerpt
    res_upgrade, invalid_prompts = _run_with_phase9(abbreviated_payload, reconcile_priority="P2")
    assert not res_upgrade.trustworthy
    assert res_upgrade.exit_code == EXIT_GATE_FAILED
    assert len(invalid_prompts) == ATTEMPTS_PER_TURN
    assert res_upgrade.receipts.final_challenge is not None
    assert "F1 (P1)" in (res_upgrade.receipts.final_challenge.error or "")
    rejected = res_upgrade.receipts.final_challenge.verdicts[0]
    assert rejected.verdict == "unconfirmed"
    assert rejected.code_evidence[0].excerpt == ellipsis_excerpt
    assert ellipsis_excerpt in (res_upgrade.run_dir / "final-challenge.md").read_text(
        encoding="utf-8"
    )


def test_discuss_and_apply_official_revision_verifies_evidence_and_rechecks_final_gate(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    import subprocess

    from magoo.findings.evidence import (
        FindingError,
        add_note,
        load_completed_outcome,
        record_decision,
    )

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=repo_with_branch, check=True, capture_output=True, text=True
        )

    _git("checkout", "main")
    (repo_with_branch / "caller.py").write_text(
        "from app import div\n\ndef safe_run(x, y):\n"
        "    if y == 0:\n        return 0\n    return div(x, y)\n",
        encoding="utf-8",
    )
    _git("add", "caller.py")
    _git("commit", "-m", "add guarded caller")
    _git("checkout", "feature")
    _git("rebase", "main")

    target = branch_target.resolve(repo_with_branch, "feature")
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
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

    def initial_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Do not invoke skills" in p:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            return _ok_result(request, _challenge_payload(["F1"]))
        if "Final Challenge (Phase 9)" in p:
            return _ok_result(request, _final_challenge_payload(p))
        return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))

    res = pipeline.execute_run(run_folder, ask=initial_ask, target=target, config=config)
    assert res.trustworthy, res.receipts.reasons
    # Add an author note to ensure applying an official revision never duplicates author notes.
    add_note(run_folder, "F1", "Check safe_run caller")

    # 1) Outside-diff drop proposal with unverified code_evidence cannot be applied.
    long_draft = "The triggering case. " * 30000 + "End of draft."

    def unverified_discuss(request: AskRequest, **_kwargs: object) -> AskResult:
        assert "Does caller.py already guard y == 0?" in request.prompt
        full_diff = request.readable_dirs[-1] / "target.diff"
        assert (
            str(full_diff) in request.prompt
            and full_diff.read_text() == run_folder.diff.read_text()
        )
        assert request.timeout_seconds == plan.turn_timeout
        draft_path = request.readable_dirs[-1] / "current-draft.md"
        assert str(draft_path) in request.prompt and draft_path.read_text() == long_draft
        return _ok_result(
            request,
            {
                "verdict": "drop",
                "priority": None,
                "challenge": "Checked caller.py.",
                "plausibility": "Unreachable.",
                "dominance": "None.",
                "specificity": "Not reachable.",
                "rationale": "Caller guards zero.",
                "depends_on_outside_diff": True,
                "code_evidence": [],
                "proposed_draft": None,
            },
        )

    bad_disc = pipeline.run_discuss(
        run_folder,
        "F1",
        question="Does caller.py already guard y == 0?",
        current_draft=long_draft,
        ask=unverified_discuss,
    )
    assert bad_disc.inspected_revision == target.checkout_ref
    assert bad_disc.proposes_official_change is True
    assert bad_disc.evidence_verified is False
    with pytest.raises(FindingError, match="without verified snapshot evidence"):
        pipeline.apply_finding_revision(
            run_folder, "F1", discussion_id=bad_disc.discussion_id, ask=initial_ask
        )

    # 2) Verified reprioritization P1 -> P2 preserves author notes without duplication.
    def reprioritize_discuss(request: AskRequest, **_kwargs: object) -> AskResult:
        return _ok_result(
            request,
            {
                "verdict": "reprioritize",
                "priority": "P2",
                "challenge": "safe_run guards y == 0 at caller.py:4-5, though div() is public.",
                "plausibility": "Only direct callers can pass 0.",
                "dominance": "Distinct defensive guard.",
                "specificity": "Introduced by branch.",
                "rationale": "Downgrade to P2 since primary caller already guards y == 0.",
                "depends_on_outside_diff": True,
                "code_evidence": [
                    {
                        "path": "caller.py",
                        "start_line": 4,
                        "end_line": 5,
                        "excerpt": "if y == 0: return 0",
                    }
                ],
                "proposed_draft": "Consider guarding `b == 0` in `div()` defensively.",
            },
        )

    rep_disc = pipeline.run_discuss(
        run_folder,
        "F1",
        question="Does caller.py already guard y == 0?",
        ask=reprioritize_discuss,
    )
    assert rep_disc.evidence_verified is True
    assert rep_disc.proposes_official_change is True
    assert rep_disc.proposed_priority == "P2"

    # 3) If final gate recheck fails (review_complete=False), earlier report stays intact.
    def failing_gate_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        assert "Final Challenge (Phase 9)" in request.prompt
        return _ok_result(
            request,
            {
                "verdicts": [
                    {
                        "id": "F1",
                        "verdict": "confirmed",
                        "priority": "P2",
                        "evidence": "Downgraded.",
                        "depends_on_outside_diff": False,
                        "code_evidence": [],
                    }
                ],
                "review_complete": False,
                "summary": "Gate rejected incomplete revision.",
            },
        )

    with pytest.raises(pipeline.RevisionGateError, match="earlier report kept unchanged"):
        pipeline.apply_finding_revision(
            run_folder, "F1", discussion_id=rep_disc.discussion_id, ask=failing_gate_ask
        )
    assert load_completed_outcome(run_folder).get("F1").priority == "P1"
    assert pipeline.load_revisions(run_folder)[-1]["gate_passed"] is False

    # 4) When final gate recheck passes, official finding, report, and exit code update cleanly.
    def passing_reprioritize_gate(request: AskRequest, **_kwargs: object) -> AskResult:
        assert "Final Challenge (Phase 9)" in request.prompt
        return _ok_result(
            request,
            {
                "verdicts": [
                    {
                        "id": "F1",
                        "verdict": "confirmed",
                        "priority": "P2",
                        "evidence": "Verified downgrade to P2.",
                        "depends_on_outside_diff": False,
                        "code_evidence": [],
                    }
                ],
                "review_complete": True,
                "summary": "Revised report verified.",
            },
        )

    applied = pipeline.apply_finding_revision(
        run_folder, "F1", discussion_id=rep_disc.discussion_id, ask=passing_reprioritize_gate
    )
    assert applied["applied"] is True
    assert applied["priority"] == "P2"
    assert applied["status"] == "open"
    assert applied["gate_passed"] is True
    updated_outcome = load_completed_outcome(run_folder)
    assert updated_outcome.get("F1").priority == "P2"
    assert len(updated_outcome.get("F1").notes) == 1
    assert "Official finding revisions" in run_folder.report_html.read_text(encoding="utf-8")
    assert not run_folder.comments_draft_md.exists()

    # Double-applying the same discussion is refused because F1 already changed.
    with pytest.raises(FindingError, match="has changed since discussion"):
        pipeline.apply_finding_revision(
            run_folder, "F1", discussion_id=rep_disc.discussion_id, ask=passing_reprioritize_gate
        )

    # 5) Dropping F1 completely after verified discussion + clean Phase 9 gate makes outcome clean.
    def drop_discuss(request: AskRequest, **_kwargs: object) -> AskResult:
        return _ok_result(
            request,
            {
                "verdict": "drop",
                "priority": None,
                "challenge": "All callers guard y == 0.",
                "plausibility": "Unreachable.",
                "dominance": "N/A",
                "specificity": "N/A",
                "rationale": "Refuted by caller guard.",
                "depends_on_outside_diff": True,
                "code_evidence": [
                    {
                        "path": "caller.py",
                        "start_line": 4,
                        "end_line": 5,
                        "excerpt": "if y == 0: return 0",
                    }
                ],
                "proposed_draft": None,
            },
        )

    record_decision(run_folder, "F1", "resolve")
    record_decision(run_folder, "F1", "reopen")
    drop_disc = pipeline.run_discuss(
        run_folder, "F1", question="Is it reachable?", ask=drop_discuss
    )
    assert drop_disc.evidence_verified is True

    def passing_clean_gate(request: AskRequest, **_kwargs: object) -> AskResult:
        assert "Final Challenge (Phase 9)" in request.prompt
        return _ok_result(
            request,
            {
                "verdicts": [],
                "review_complete": True,
                "summary": "No open findings remain; drop verified.",
            },
        )

    dropped = pipeline.apply_finding_revision(
        run_folder, "F1", discussion_id=drop_disc.discussion_id, ask=passing_clean_gate
    )
    assert dropped["status"] == "refuted"
    assert dropped["outcome_status"] == "clean"
    assert dropped["exit_code"] == 0
    assert run_folder.read_state()["exit_code"] == 0
    reloaded = load_completed_outcome(run_folder)
    assert reloaded.is_clean
    raw = next(item for item in reloaded.raw_findings if item.id == "F1")
    assert raw.status == raw.history[-1].status == "refuted"
    assert len(raw.notes) == 1


def test_ci_evidence_flows_read_only_and_verifies_commit_and_trigger_path_provenance(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    from magoo.engine.plan import PlanError, verify_target_material
    from magoo.targets.ci import CICheckRecord, CISnapshot

    target = branch_target.resolve(repo_with_branch, "feature")
    head_sha = target.checkout_ref
    target.ci_snapshot = CISnapshot(
        reviewed_commit_sha=head_sha,
        status="failing",
        fetched_at="2026-12-02T10:00:00Z",
        checks=[
            CICheckRecord(
                name="CI/test (3.13)",
                source="check_run",
                commit_sha=head_sha,
                status="passing",
                raw_status="completed",
                conclusion="success",
                summary="301 unit tests passed",
            ),
            CICheckRecord(
                name="CI/typecheck",
                source="check_run",
                commit_sha=head_sha,
                status="failing",
                raw_status="completed",
                conclusion="failure",
                summary="app.py:6 division error",
            ),
            CICheckRecord(
                name="CI/old-smoke",
                source="check_run",
                commit_sha="0000000000000000000000000000000000000001",
                status="stale",
                raw_status="completed",
                conclusion="success",
                summary="Passed on an earlier commit",
            ),
        ],
    )
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=config,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    assert plan.target.ci_status == "failing"

    def _run_with_phase9(
        final_payload: dict[str, Any],
    ) -> tuple[pipeline.SessionResult, dict[str, str]]:
        run_folder = pipeline.prepare_run(
            repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
        )
        prompts_seen: dict[str, str] = {}

        def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
            p = request.prompt
            if "Do not invoke skills" in p:
                prompts_seen["baseline"] = p
                return _ok_result(request, _baseline_payload())
            if "Phases 2-4" in p:
                prompts_seen["reviewer"] = p
                return _ok_result(request, _reviewer_payload(list(LENSES)))
            if "Phase 5 (Adversarial Challenge)" in p:
                prompts_seen["challenger"] = p
                return _ok_result(request, _challenge_payload(["F1"]))
            if "Final Challenge (Phase 9)" in p:
                prompts_seen["final"] = p
                return _ok_result(request, final_payload)
            return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))

        return (
            pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config),
            prompts_seen,
        )

    # 1) Refuting a blocking P1 on a general passing CI check that does NOT cover the trigger path
    #    is rejected and downgraded to unconfirmed.
    res_general_refute, prompts_seen = _run_with_phase9(
        {
            "verdicts": [
                {
                    "id": "F1",
                    "verdict": "refuted",
                    "priority": None,
                    "evidence": "Tests passed in CI.",
                    "depends_on_outside_diff": False,
                    "code_evidence": [],
                    "ci_evidence": [
                        {
                            "check_name": "CI/test (3.13)",
                            "status": "passing",
                            "commit_sha": head_sha,
                            "addresses_trigger_path": False,
                            "relevance": "General unit suite passed.",
                        }
                    ],
                }
            ],
            "review_complete": True,
            "summary": "Refuted via general passing CI.",
        }
    )
    assert "<untrusted-ci-results>" not in prompts_seen["baseline"]
    assert "<untrusted-ci-results>" in prompts_seen["reviewer"]
    assert "<untrusted-ci-results>" in prompts_seen["challenger"]
    assert "<untrusted-ci-results>" in prompts_seen["final"]
    assert not res_general_refute.trustworthy
    assert res_general_refute.exit_code == EXIT_GATE_FAILED
    assert "exercises the triggering path" in (
        res_general_refute.receipts.final_challenge.error or ""
        if res_general_refute.receipts.final_challenge
        else ""
    )

    # 2) Refuting on a stale CI check (different commit SHA) is also rejected.
    res_stale, _ = _run_with_phase9(
        {
            "verdicts": [
                {
                    "id": "F1",
                    "verdict": "refuted",
                    "priority": None,
                    "evidence": "Smoke test passed.",
                    "depends_on_outside_diff": False,
                    "code_evidence": [],
                    "ci_evidence": [
                        {
                            "check_name": "CI/old-smoke",
                            "status": "stale",
                            "commit_sha": "0000000000000000000000000000000000000001",
                            "addresses_trigger_path": True,
                            "relevance": "Old smoke passed on previous commit.",
                        }
                    ],
                }
            ],
            "review_complete": True,
            "summary": "Refuted via stale CI.",
        }
    )
    assert not res_stale.trustworthy
    assert res_stale.exit_code == EXIT_GATE_FAILED

    # 3) Confirming with verified CI provenance records provenance in findings, receipts, and HTML.
    res_confirmed, _ = _run_with_phase9(
        {
            "verdicts": [
                {
                    "id": "F1",
                    "verdict": "confirmed",
                    "priority": "P1",
                    "evidence": "app.py:6 divides by b without guard; CI/typecheck failed.",
                    "depends_on_outside_diff": False,
                    "code_evidence": [],
                    "ci_evidence": [
                        {
                            "check_name": "CI/typecheck",
                            "status": "failing",
                            "commit_sha": head_sha[:10],
                            "addresses_trigger_path": True,
                            "relevance": "Typecheck failed directly at app.py:6.",
                        },
                        {
                            "check_name": "CI/test (3.13)",
                            "status": "passing",
                            "commit_sha": head_sha,
                            "addresses_trigger_path": False,
                            "relevance": "Unit suite passed but lacks a zero-denominator test.",
                        },
                    ],
                }
            ],
            "review_complete": True,
            "summary": "Confirmed with commit-pinned CI provenance.",
        }
    )
    assert res_confirmed.trustworthy, res_confirmed.receipts.reasons
    assert res_confirmed.receipts.ci_status == "failing"
    assert res_confirmed.receipts.ci_commit_sha == head_sha
    assert res_confirmed.receipts.ci_counts["failing"] == 1
    assert res_confirmed.outcome is not None
    f1 = res_confirmed.outcome.get("F1")
    assert len(f1.ci_evidence) == 2
    assert f1.ci_evidence[0].check_name == "CI/typecheck"
    final_md = (res_confirmed.run_dir / "final-challenge.md").read_text(encoding="utf-8")
    assert "CI evidence: `CI/typecheck` [failing @" in final_md
    report_html = (res_confirmed.run_dir / "report.html").read_text(encoding="utf-8")
    assert "<dt>Existing CI evidence</dt><dd><span class='chip bad'>failing</span>" in report_html
    assert "CI provenance" in report_html

    # 4) Refuting with a verified passing CI check on the exact reviewed commit covering the
    #    triggering path passes cleanly.
    res_refuted_ok, _ = _run_with_phase9(
        {
            "verdicts": [
                {
                    "id": "F1",
                    "verdict": "refuted",
                    "priority": None,
                    "evidence": "CI/test (3.13) explicitly tests div(1, 0) on this commit.",
                    "depends_on_outside_diff": False,
                    "code_evidence": [],
                    "ci_evidence": [
                        {
                            "check_name": "CI/test (3.13)",
                            "status": "passing",
                            "commit_sha": head_sha,
                            "addresses_trigger_path": True,
                            "relevance": "Dedicated test exercises zero-denominator handling.",
                        }
                    ],
                }
            ],
            "review_complete": True,
            "summary": "Refuted with trigger-path CI coverage.",
        }
    )
    assert res_refuted_ok.trustworthy, res_refuted_ok.receipts.reasons
    assert res_refuted_ok.outcome is not None and res_refuted_ok.outcome.is_clean

    # 5) Changing only fetched_at preserves plan_id and material_digest (keeps fetched_at saved),
    #    while any actual CI change invalidates both plan_id and saved material verification.
    orig_ci = target.ci_snapshot
    assert orig_ci is not None
    saved_diff = (res_confirmed.run_dir / "target.diff").read_text(encoding="utf-8")
    saved_meta = store.read_json(res_confirmed.run_dir / "target-meta.json")
    assert saved_meta["ci_snapshot"]["fetched_at"] == "2026-12-02T10:00:00Z"

    try:
        target.ci_snapshot = orig_ci.model_copy(update={"fetched_at": "2026-12-02T10:05:30Z"})
        plan_later_fetch, _ = build_plan(
            repo_root=repo_with_branch,
            target=target,
            config=config,
            preflight=_preflight,
            env={},
            home=tmp_path,
        )
        assert plan_later_fetch.plan_id == plan.plan_id
        assert plan_later_fetch.target.material_digest == plan.target.material_digest

        refetched_meta = store.read_json(res_confirmed.run_dir / "target-meta.json")
        refetched_meta["ci_snapshot"]["fetched_at"] = "2026-12-02T10:05:30Z"
        verify_target_material(plan, refetched_meta, saved_diff)

        target.ci_snapshot = orig_ci.model_copy(update={"status": "passing"})
        plan_changed_ci, _ = build_plan(
            repo_root=repo_with_branch,
            target=target,
            config=config,
            preflight=_preflight,
            env={},
            home=tmp_path,
        )
        assert plan_changed_ci.plan_id != plan.plan_id
        assert plan_changed_ci.target.material_digest != plan.target.material_digest

        changed_checks = [
            orig_ci.checks[0].model_copy(update={"status": "failing", "conclusion": "failure"}),
            *orig_ci.checks[1:],
        ]
        target.ci_snapshot = orig_ci.model_copy(update={"checks": changed_checks})
        plan_changed_check, _ = build_plan(
            repo_root=repo_with_branch,
            target=target,
            config=config,
            preflight=_preflight,
            env={},
            home=tmp_path,
        )
        assert plan_changed_check.plan_id != plan.plan_id
        assert plan_changed_check.target.material_digest != plan.target.material_digest
    finally:
        target.ci_snapshot = orig_ci

    tampered_meta = store.read_json(res_confirmed.run_dir / "target-meta.json")
    tampered_meta["ci_snapshot"]["status"] = "passing"
    with pytest.raises(PlanError, match="differs from the approved plan"):
        verify_target_material(plan, tampered_meta, saved_diff)

    # 6) Phase 5 CI provenance survives into findings.json, classification.json, and report.html
    #    even when Phase 9 does not repeat the citation (and in the quick recipe).
    phase5_ci_ref = {
        "check_name": "CI/typecheck",
        "status": "failing",
        "commit_sha": head_sha,
        "addresses_trigger_path": True,
        "relevance": "Typecheck failed in Phase 5 check.",
    }
    run_p5 = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    def ask_phase5_ci(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Do not invoke skills" in p:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            ch = _challenge_payload(["F1"])
            ch["verdicts"][0]["ci_evidence"] = [phase5_ci_ref]
            return _ok_result(request, ch)
        if "Final Challenge (Phase 9)" in p:
            return _ok_result(request, _final_challenge_payload(p))
        return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))

    res_p5 = pipeline.execute_run(run_p5, ask=ask_phase5_ci, target=target, config=config)
    assert res_p5.trustworthy and res_p5.outcome is not None
    assert [r.check_name for r in res_p5.outcome.get("F1").ci_evidence] == ["CI/typecheck"]
    assert "CI provenance" in (res_p5.run_dir / "report.html").read_text(encoding="utf-8")

    # Combined quick stage (version-2 plan without Phase 9) preserves verified Phase 5 CI too.
    q_plan = plan.model_copy(
        update={
            "version": 2,
            "combine_challenge_and_classify": True,
            "seats": [s for s in plan.seats if s.stage in {"reviewer", "challenger"}],
        }
    )
    q_run = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=q_plan, inputs=inputs
    )

    def ask_quick_ci(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Phases 2-4" in p:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        ch = _challenge_payload(["F1"])
        ch["verdicts"][0]["ci_evidence"] = [phase5_ci_ref]
        rec = _reconcile_payload(finding_ids=["F1"], baseline_id=None)
        return _ok_result(
            request,
            {
                "verdicts": ch["verdicts"],
                "status": "findings",
                "findings": rec["findings"],
                "release_checks": [],
                "dropped": [],
                "prior_verdicts": [],
            },
        )

    q_res = pipeline.execute_run(q_run, ask=ask_quick_ci, target=target, config=config)
    assert q_res.trustworthy, q_res.receipts.reasons
    assert q_res.outcome is not None
    assert [r.check_name for r in q_res.outcome.get("F1").ci_evidence] == ["CI/typecheck"]

    # 7) Phase 5 cannot silently drop a candidate based solely on general passing or stale CI.
    run_bad_drop = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=config, plan=plan, inputs=inputs
    )

    def ask_bad_phase5_drop(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Do not invoke skills" in p:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            ch = _challenge_payload(["F1"])
            ch["verdicts"][0]["verdict"] = "dropped"
            ch["verdicts"][0]["ci_evidence"] = [
                {
                    "check_name": "CI/test (3.13)",
                    "status": "passing",
                    "commit_sha": head_sha,
                    "addresses_trigger_path": False,
                    "relevance": "General unit suite passed.",
                }
            ]
            return _ok_result(request, ch)
        raise AssertionError(f"Should not reach downstream stage after rejected Phase 5 drop: {p}")

    res_bad_drop = pipeline.execute_run(
        run_bad_drop, ask=ask_bad_phase5_drop, target=target, config=config
    )
    assert not res_bad_drop.trustworthy
    assert res_bad_drop.receipts.challenger.status == "failed"
    assert "exercises the triggering path" in (res_bad_drop.receipts.challenger.error or "")


@pytest.mark.parametrize("verdict", ["confirmed", "dropped"])
def test_schemaless_challenger_recovers_from_malformed_evidence_without_hiding_findings(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, verdict: str
) -> None:
    from magoo.targets.ci import CICheckRecord, CISnapshot

    target = branch_target.resolve(repo_with_branch, "feature")
    head_sha = target.checkout_ref
    target.ci_snapshot = CISnapshot(
        reviewed_commit_sha=head_sha,
        status="failing",
        checks=[
            CICheckRecord(
                name="CI/typecheck",
                source="check_run",
                commit_sha=head_sha,
                status="failing",
                conclusion="failure",
                summary="app.py:6 division error",
            )
        ],
    )
    config = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="standard",
        overrides={"tool": "claude", "challenge_tool": "cursor", "challenge_model": "composer-2.5"},
    )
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
    # What Cursor returned in the field: guessed key names, then a repair missing `status`.
    attempts_ci = [
        {"check": "CI/typecheck", "commit": head_sha, "summary": "Typecheck failed."},
        {
            "check_name": "CI/typecheck",
            "commit_sha": head_sha,
            "addresses_trigger_path": True,
            "relevance": "Typecheck failed at app.py:6.",
        },
    ]
    challenger_prompts: list[str] = []
    prompts_seen: dict[str, str] = {}

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        p = request.prompt
        if "Final Challenge (Phase 9)" in p:
            prompts_seen["final"] = p
            return _ok_result(request, _final_challenge_payload(p))
        if "Do not invoke skills" in p:
            return _ok_result(request, _baseline_payload())
        if "Phases 2-4" in p:
            prompts_seen["reviewer"] = p
            return _ok_result(request, _reviewer_payload(list(LENSES)))
        if "Phase 5 (Adversarial Challenge)" in p:
            assert request.backend.tool is api.AIToolID.CURSOR
            assert request.response_schema is None
            challenger_prompts.append(p)
            challenge = _challenge_payload(["F1"])
            challenge["verdicts"][0].update(
                verdict=verdict,
                code_evidence=[
                    {"path": "app.py", "start_line": 6, "end_line": 5, "excerpt": "return a / b"}
                ],
                ci_evidence=[attempts_ci[len(challenger_prompts) - 1]],
            )
            return _ok_result(request, challenge, as_json_output=False)
        prompts_seen["reconciler"] = p
        return _ok_result(request, _reconcile_payload(finding_ids=["F1"]))

    result = pipeline.execute_run(run_folder, ask=fake_ask, target=target, config=config)

    assert len(challenger_prompts) == ATTEMPTS_PER_TURN
    first, retry = challenger_prompts
    example = first.split("## Output format (strict JSON)", 1)[1].split("```json\n", 1)[1]
    example_ci = json.loads(example.split("\n```", 1)[0])["verdicts"][0]["ci_evidence"]
    assert [set(entry) for entry in example_ci] == [
        {"check_name", "status", "commit_sha", "addresses_trigger_path", "relevance"}
    ]
    assert "Each entry is an object with exactly these keys" in first
    assert "Each entry is an object with exactly these keys" not in prompts_seen["reviewer"]
    correction = retry.split("## CORRECTION REQUIRED", 1)[1]
    assert "verdicts.0.ci_evidence.0.check_name: Field required" in correction
    assert (
        '"required":["check_name","status","commit_sha","addresses_trigger_path","relevance"]'
        in correction
    )

    rejected = sorted(run_folder.rejected_outputs.glob("*-challenger-challenger.json"))
    assert len(rejected) == ATTEMPTS_PER_TURN
    saved = [store.read_json(path) for path in rejected]
    assert [item["attempt"] for item in saved] == [1, 2]
    assert '"check": "CI/typecheck"' in saved[0]["output"]
    assert "verdicts.0.ci_evidence.0.status: Field required" in saved[1]["errors"]

    challenger = result.receipts.challenger
    if verdict == "dropped":
        # A drop resting on discarded CI evidence would hide the finding: fail closed.
        assert not result.trustworthy
        assert challenger.status == "failed"
        assert "ci_evidence.0.status: Field required" in (challenger.error or "")
        assert challenger.discarded_evidence == []
        assert "reconciler" not in prompts_seen
        return

    assert result.trustworthy, result.receipts.reasons
    assert challenger.status == "confirmed" and challenger.confirmed_ids == ["F1"]
    assert challenger.discarded_evidence == ["F1 ci_evidence[0] (status: Field required)"]
    assert any(
        "discarded: F1 ci_evidence[0] (status: Field required)" in warning
        for warning in result.receipts.warnings
    )
    committed = [
        event
        for event in store.read_events(run_folder.events)
        if event.type is EventType.MESSAGE_COMMITTED and event.data.get("phase") == "challenger"
    ]
    assert len(committed) == 1
    stored = json.loads(committed[0].data["text"])["verdicts"][0]
    assert stored["ci_evidence"] == []
    assert stored["code_evidence"][0]["start_line"] == 5
    assert stored["code_evidence"][0]["end_line"] == 6
    kept, _ = pipeline._restore_committed(run_folder)
    assert list(kept[("challenger", "challenger")].discarded) == challenger.discarded_evidence
