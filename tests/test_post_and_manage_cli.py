"""CLI tests for runs, report, note, dismiss, post, recipe, setup, and explain."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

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
from tests.conftest import git
from typer.testing import CliRunner

from magoo import store
from magoo.cli.main import app
from magoo.engine import pipeline
from magoo.engine.plan import Plan, build_plan
from magoo.engine.receipts import RunReceipts
from magoo.findings.evidence import load_outcome
from magoo.findings.models import Finding
from magoo.method.artifacts import render_comments_draft_md
from magoo.method.lenses import LENSES
from magoo.recipes.loader import resolve_run_config
from magoo.report import walk as walk_mod
from magoo.review_events import EventType
from magoo.targets import branch as branch_target
from magoo.targets.base import PullRequestIdentity
from magoo.ui.workspace import Workspace


def _preflight(request: AskRequest, **_kwargs: object) -> api.PreflightReport:
    return api.PreflightReport(
        provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
        restrictions=(
            Restriction(channel=RestrictionChannel.FILE_EDITS, state=RestrictionState.ENFORCED),
            Restriction(channel=RestrictionChannel.SHELL_WRITES, state=RestrictionState.ENFORCED),
        ),
        unmet=(),
    )


def _seed_pr_run(
    repo_with_branch: Path,
    tmp_path: Path,
    *,
    priority: str = "P1",
    confidence: int = 95,
    comparison_base_sha: str | None = None,
) -> store.RunFolder:
    target = branch_target.resolve(repo_with_branch, "feature")
    target.kind = "pr"
    target.label = "#42 Add div"
    target.pull_request = PullRequestIdentity(
        number=42,
        base_nwo="acme/demo",
        reviewed_head_sha="head-sha-1",
        reviewed_base_sha="base-sha-1",
        comparison_base_sha=comparison_base_sha,
    )
    cfg = resolve_run_config(
        repo_root=repo_with_branch,
        trusted_source=target.trusted_source,
        recipe_ref="quick",
        overrides={"tool": "claude"},
    )
    plan, inputs = build_plan(
        repo_root=repo_with_branch,
        target=target,
        config=cfg,
        preflight=_preflight,
        env={},
        home=tmp_path,
    )
    folder = pipeline.prepare_run(
        repo_root=repo_with_branch, target=target, config=cfg, plan=plan, inputs=inputs
    )

    def fake_ask(request: AskRequest, **_kwargs: object) -> AskResult:
        payload: dict[str, object]
        if "Do not invoke skills" in request.prompt:
            payload = {"concerns": [], "no_concerns_reason": "No baseline findings."}
        elif "Final Challenge (Phase 9)" in request.prompt:
            payload = {
                "verdicts": [
                    {
                        "id": "F1",
                        "verdict": "confirmed",
                        "priority": priority,
                        "evidence": "app.py:6 executes division with no zero check.",
                    }
                ],
                "review_complete": True,
                "summary": "Found one reachable issue.",
            }
        elif "Phases 2-4" in request.prompt:
            payload = {
                "comprehension": {
                    "purpose": "Add div()",
                    "files": [{"path": "app.py", "role": "math"}],
                    "flow": "div returns a/b",
                },
                "lens_notes": [{"lens": s, "notes": "Checked."} for s in LENSES],
                "findings": [
                    {
                        "title": "Division by zero",
                        "lens": "correctness",
                        "location": "app.py:6",
                        "evidence": "b may be 0",
                        "quote": "return a / b",
                        "why": "crashes",
                    }
                ],
            }
        elif "Phase 5 (Adversarial Challenge)" in request.prompt:
            payload = {
                "verdicts": [
                    {
                        "id": "F1",
                        "verdict": "confirmed",
                        "challenge": "No guard.",
                        "plausibility": "Reachable.",
                        "dominance": "Distinct.",
                        "specificity": "Introduced.",
                        "evidence": "app.py:6",
                    }
                ],
            }
        else:
            assert "Phases 7-8" in request.prompt
            payload = {
                "reconciliation": {
                    "in_both": [],
                    "baseline_only": [],
                    "method_only": [
                        {"finding_id": "F1", "kept": True, "reason": "Confirmed in code."}
                    ],
                },
                "status": "findings",
                "findings": [
                    {
                        "id": "F1",
                        "source_ids": ["F1"],
                        "title": "Division by zero",
                        "priority": priority,
                        "severity": "Major",
                        "introduced": "introduced",
                        "confidence": confidence,
                        "location": "app.py:6",
                        "side": "RIGHT",
                        "quote": "return a / b",
                        "evidence": "b can be 0",
                        "impact": "ZeroDivisionError",
                        "action": "Check b == 0",
                        "suggestion": (
                            "    if b == 0:\n        raise ValueError('zero')\n    return a / b"
                        ),
                        "challenge_summary": "Confirmed.",
                    }
                ],
                "release_checks": [],
                "dropped": [],
                "disagreements": [],
                "prior_verdicts": [],
            }
        return AskResult(
            status=AskStatus.SUCCEEDED,
            output=JsonOutput(value=payload),
            duration_seconds=0.5,
            usage=UsageReport(tool_steps=2, source="test"),
            provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
            delivery="prompt",
            restrictions=tuple(
                Restriction(channel=channel, state=RestrictionState.ENFORCED)
                for channel in request.require_blocked
            ),
        )

    res = pipeline.execute_run(folder, ask=fake_ask, target=target, config=cfg)
    assert res.trustworthy, res.receipts.reasons
    return folder


@pytest.mark.parametrize(("priority", "exit_code"), [("P1", 1), ("P0", 2)])
def test_resume_completed_review_keeps_saved_blocking_exit_code(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, priority: str, exit_code: int
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path, priority=priority)
    events = folder.events.read_bytes()
    result = CliRunner().invoke(
        app, ["resume", str(folder.id), "-C", str(repo_with_branch), "--json"]
    )

    assert result.exit_code == exit_code
    payload = json.loads(result.stdout)
    assert payload["exit_code"] == exit_code
    assert payload["counts"][priority] == 1
    assert folder.events.read_bytes() == events


@pytest.mark.parametrize(("priority", "code"), [("P0", 2), ("P1", 1), ("P3", 0)])
def test_held_findings_remain_selectable_and_blockers_count(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, priority: str, code: int
) -> None:
    from magoo.findings.evidence import dismiss_finding
    from magoo.report import post

    run = _seed_pr_run(repo_with_branch, tmp_path, priority=priority, confidence=60)
    report = store.read_json(run.report_json)
    assert report["findings"] == [] and report["held_count"] == 1
    assert report["held_blockers"] == int(code != 0)
    assert report["counts"][priority] == int(code != 0)
    assert run.read_state()["exit_code"] == code
    assert post._select_findings(load_outcome(run), None) == []
    runner = CliRunner()
    args = ["post", "last", "-C", str(repo_with_branch), "--finding", "F1", "--markdown"]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Division by zero" in preview.output
    assert not run.posts.exists()
    dismiss_finding(run, "F1", "handled separately")
    assert runner.invoke(app, args).exit_code != 0
    resumed = runner.invoke(app, ["resume", str(run.id), "-C", str(repo_with_branch), "--json"])
    assert resumed.exit_code == 0 and json.loads(resumed.stdout)["held_blockers"] == 0


def test_resolve_persists_author_decision(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    run = _seed_pr_run(repo_with_branch, tmp_path)
    result = CliRunner().invoke(
        app, ["resolve", "F1", "-C", str(repo_with_branch), "--note", "Fixed elsewhere"]
    )
    assert result.exit_code == 0, result.output
    outcome = load_outcome(run)
    for finding in [outcome.get("F1"), *[f for f in outcome.raw_findings if f.id == "F1"]]:
        assert finding.status == "resolved" and finding.resolved_evidence is None
        assert finding.author_resolution and finding.author_resolution.text == "Fixed elsewhere"


def test_commit_summary_and_optional_dismissal(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _seed_pr_run(repo_with_branch, tmp_path)
    current = "new-head"
    posted = []
    monkeypatch.setattr(
        walk_mod,
        "fetch_delivery_snapshot",
        lambda *_: walk_mod.DeliverySnapshot(current, "base-sha-1", []),
    )
    monkeypatch.setattr(
        walk_mod, "post_review", lambda _root, _identity, payload: posted.append(payload)
    )
    runner = CliRunner()
    args = ["post", "last", "-C", str(repo_with_branch), "--summary-only", "--json"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    preview = json.loads(result.stdout)
    assert "head-sha-1" in preview["markdown"] and "new-head" in preview["markdown"]
    assert "--summary-only" in preview["confirm_command"]
    current = "latest-head"
    assert runner.invoke(app, [*args, "--confirm", preview["digest"]]).exit_code != 0
    assert runner.invoke(app, [*args, "--event", "approve"]).exit_code != 0
    assert not posted
    preview = json.loads(runner.invoke(app, args).stdout)
    assert runner.invoke(app, [*args, "--confirm", preview["digest"]]).exit_code == 0
    (payload,) = posted
    assert payload["event"] == "COMMENT" and not payload["comments"]
    assert payload["commit_id"] == current and "head-sha-1" in payload["body"]
    assert runner.invoke(app, ["dismiss", "F1", "-C", str(repo_with_branch)]).exit_code == 0
    assert load_outcome(run).get("F1").status == "dismissed"


def test_reports_show_findings_held_back_by_policy(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P2")
    classification = store.read_json(folder.classification_json)
    report = store.read_json(folder.report_json)
    assert classification["schema_version"] == 3
    assert classification["status"] == report["status"] == "clean"
    assert classification["findings"] == report["findings"] == []
    held_back = report["held_back"]
    assert len(held_back) == 1
    assert classification["raw_findings"] == [held_back[0]["finding"]]
    assert held_back[0]["finding"]["priority"] == "P2"
    reason = "priority P2 is below P1"
    assert reason in held_back[0]["reason"]
    assert not any(report["counts"].values())
    assert folder.read_state()["exit_code"] == 0

    html = folder.report_html.read_text(encoding="utf-8")
    markdown = folder.report_md.read_text(encoding="utf-8")
    assert "<h1>No open findings met the reporting policy</h1>" in html
    assert "href='#held-back'>1 less serious finding</a> is listed separately" in html
    assert "id='held-back'" in html
    assert "Nothing to change to merge." not in markdown
    assert "**Held back by reporting policy:** 1" in markdown
    assert reason in html and reason in markdown


def test_a_held_blocker_is_shown_with_the_findings_to_fix(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P1", confidence=60)
    html = folder.report_html.read_text(encoding="utf-8")
    opening = html.split("id='open-findings'", 1)[1].split("id='history'", 1)[0]
    assert "<h1>1 finding to fix before merge</h1>" in html
    assert "aria-pressed='true'>Open 1</button>" in html
    assert "Counted despite the reporting policy: F1 (confidence 60 is below 80)." in html
    # The count and the cards agree, and the card says why the policy held it back.
    assert opening.count("<article class='finding'") == 1
    assert "Held back by the reporting policy: confidence 60 is below 80." in opening
    assert "P0 and P1 findings still count toward the result." in opening
    assert "id='held-back'" not in html
    markdown = folder.report_md.read_text(encoding="utf-8")
    assert "still counted: confidence 60 is below 80" in markdown
    assert "## Held back by reporting policy" not in markdown


def test_recipe_list_exposes_a_new_project_recipe_by_path(repo: Path, magoo_home: Path) -> None:
    runner = CliRunner()
    created = runner.invoke(app, ["recipe", "new", "triage", "--from", "ci", "-C", str(repo)])
    assert created.exit_code == 0, created.output

    recipe_path = ".magoo/recipes/triage.yml"
    listed = runner.invoke(app, ["recipe", "list", "-C", str(repo), "--json"])
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.stdout)["drafts"] == [recipe_path]

    human = runner.invoke(app, ["recipe", "list", "-C", str(repo)])
    assert human.exit_code == 0, human.output
    assert "project recipe drafts" in human.stdout and recipe_path in human.stdout

    shown = runner.invoke(app, ["recipe", "show", recipe_path, "-C", str(repo)])
    assert shown.exit_code == 0, shown.output
    assert "name: ci" in shown.stdout


def test_recipe_catalog_uses_current_named_settings_without_instructions(
    repo: Path, magoo_home: Path
) -> None:
    runner = CliRunner()
    folder = repo / ".magoo/recipes"
    folder.mkdir(parents=True, exist_ok=True)
    recipe = folder / "standard.yml"
    recipe.write_text(
        "name: standard\ndescription: Committed\n"
        "reviewers:\n  - id: careful\n    lenses: all\n    instructions: private checklist\n"
    )
    git("add", str(recipe), cwd=repo)
    git("commit", "-m", "Project recipe", cwd=repo)
    recipe.write_text(recipe.read_text().replace("Committed", "Uncommitted"))
    (folder / "draft.yml").write_text("name: draft\n")
    listed = runner.invoke(app, ["recipe", "list", "-C", str(repo), "--details", "--json"])
    assert listed.exit_code == 0, listed.output
    parsed = json.loads(listed.stdout)
    assert parsed["schema_version"] == 1
    entries = {item["name"]: item for item in parsed["recipes"]}
    assert "draft" in entries and "quick" in entries
    assert len(entries) == len(parsed["recipes"])
    assert entries["standard"]["source"] == "project"
    assert entries["standard"]["description"] == "Uncommitted"
    assert [seat["id"] for seat in entries["standard"]["seats"]] == [
        "baseline",
        "careful",
        "challenger",
        "synthesizer",
        "final-challenge",
    ]
    assert "private checklist" not in listed.stdout
    assert str(repo) not in listed.stdout


def test_run_listings_detect_a_worker_exit(
    repo: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = store.create_run(repo)
    store.write_json(run.plan, {})
    store.EventLog(run.events, str(run.id)).emit(EventType.CONVERSATION_STARTED)
    saved_journal = run.events.read_bytes()
    ready = tmp_path / "worker-ready"
    worker_code = """
import os
import sys
from pathlib import Path
from magoo import store

run = store.RunFolder(Path(sys.argv[1]), int(sys.argv[2]))
with store.run_lock(run, "review"):
    run.update_state(status="running", pid=os.getpid())
    Path(sys.argv[3]).touch()
    sys.stdin.readline()
    os._exit(7)
"""
    monkeypatch.setattr("magoo.ui.workspace.catalog.tools", lambda: [])
    workspace = Workspace(repo)
    cli = CliRunner()
    command = ["runs", "-C", str(repo)]
    source = Path(__file__).resolve().parents[1] / "src"
    with subprocess.Popen(
        [sys.executable, "-c", worker_code, str(repo), str(run.id), str(ready)],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(source)},
    ) as worker:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists(), "The review worker did not acquire its lock."
            active = cli.invoke(app, [*command, "--json"])
            assert active.exit_code == 0, active.output
            active_row = json.loads(active.stdout)["runs"][0]
            assert active_row["status"] == "running"
            assert "resume_command" not in active_row
            assert workspace.runs()[0]["status"] == "running"
            report = cli.invoke(app, ["report", str(run.id), "-C", str(repo)])
            assert report.exit_code == 1
            assert f"Run {run.id} is still running." in report.output
            assert "Error" not in report.output
            _, stderr = worker.communicate(input="exit\n", timeout=10)
            assert worker.returncode == 7, stderr
        finally:
            if worker.poll() is None:
                worker.kill()

    interrupted = cli.invoke(app, [*command, "--json"])
    assert interrupted.exit_code == 0, interrupted.output
    interrupted_row = json.loads(interrupted.stdout)["runs"][0]
    assert interrupted_row["status"] == "interrupted"
    resume_command = f"magoo resume {run.id}"
    assert interrupted_row["resume_command"] == resume_command
    assert resume_command in cli.invoke(app, command).output
    browser_run = workspace.runs()[0]
    assert browser_run["status"] == "interrupted"
    assert browser_run["resume_command"] == resume_command
    assert run.read_state()["status"] == "running"
    assert run.events.read_bytes() == saved_journal


def test_review_start_retries_while_a_status_probe_holds_the_lock(
    repo: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = store.create_run(repo)
    probing = Event()
    release_probe = Event()
    probe_released = Event()

    def probe() -> None:
        with store.run_lock(run, "review"):
            probing.set()
            assert release_probe.wait(timeout=5)
        probe_released.set()

    def release_on_retry(_seconds: float) -> None:
        release_probe.set()
        assert probe_released.wait(timeout=5)

    monkeypatch.setattr(store, "sleep", release_on_retry)

    @store.lock_review
    def resume(folder: store.RunFolder) -> int:
        return folder.id

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending_probe = pool.submit(probe)
        try:
            assert probing.wait(timeout=5)
            assert resume(run) == run.id
        finally:
            release_probe.set()
        pending_probe.result(timeout=5)


def test_runs_report_note_dismiss_explain_recipe_and_setup(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path)
    runner = CliRunner()

    runs_res = runner.invoke(app, ["runs", "-C", str(repo_with_branch), "--json"])
    assert runs_res.exit_code == 0
    assert json.loads(runs_res.stdout)["runs"][0]["run"] == folder.id

    linked = runner.invoke(app, ["runs", "--worktrees", "-C", str(repo_with_branch), "--json"])
    assert linked.exit_code == 0, linked.output
    [row] = json.loads(linked.stdout)["runs"]
    assert row["run"] == folder.id
    args = ["report", str(folder.id), "--store", row["store"], "-C", str(repo_with_branch)]
    original = folder.report_html.stat().st_mtime_ns if folder.report_html.exists() else None
    linked_report = runner.invoke(app, [*args, "--json"])
    assert linked_report.exit_code == 0, linked_report.output
    assert json.loads(linked_report.stdout)["counts"]["P1"] == 1
    current = folder.report_html.stat().st_mtime_ns if folder.report_html.exists() else None
    assert current == original
    assert runner.invoke(app, [*args, "--open"]).exit_code == 1
    rep_res = runner.invoke(app, ["report", "last", "-C", str(repo_with_branch), "--json"])
    assert rep_res.exit_code == 0
    assert json.loads(rep_res.stdout)["counts"]["P1"] == 1
    report = folder.report_html.read_text(encoding="utf-8")
    assert report.index("1 finding to fix before merge") < report.index("id='review-evidence'")
    assert "<details open><summary>" in report
    assert "Reviewed hunk · new 6" in report
    assert "Final challenge <span>Confirmed</span>" in report
    assert "app.py:6 executes division with no zero check." in report
    assert "Inline candidate · app.py:6" in report
    assert "Copy suggestion for F1" in report
    assert "magoo post 1 --walk --finding=F1" in report

    note_res = runner.invoke(
        app, ["note", "F1", "--text", "fixed locally", "-C", str(repo_with_branch)]
    )
    assert note_res.exit_code == 0

    dis_res = runner.invoke(
        app, ["dismiss", "F1", "--note", "intentional", "-C", str(repo_with_branch)]
    )
    assert dis_res.exit_code == 0

    exp_res = runner.invoke(
        app, ["explain", "-r", "deep", "--stage", "baseline", "-C", str(repo_with_branch)]
    )
    assert exp_res.exit_code == 0
    assert "Do not invoke skills" in exp_res.stdout

    rec_list = runner.invoke(app, ["recipe", "list", "-C", str(repo_with_branch), "--json"])
    assert rec_list.exit_code == 0
    assert "deep" in json.loads(rec_list.stdout)["starters"]

    rec_new = runner.invoke(
        app,
        ["recipe", "new", "custom-sec", "--from", "deep", "--user", "-C", str(repo_with_branch)],
    )
    assert rec_new.exit_code == 0
    assert (magoo_home / "recipes" / "custom-sec.yml").is_file()

    setup_res = runner.invoke(
        app, ["setup", "--skills-only", "--tool", "claude", "-C", str(repo_with_branch)]
    )
    assert setup_res.exit_code == 0
    assert (repo_with_branch / ".claude" / "skills" / "magoo" / "SKILL.md").is_file()
    assert (repo_with_branch / ".claude" / "skills" / "magoo-recipe" / "SKILL.md").is_file()


def test_report_opens_failed_gate_diagnostics_without_replacing_findings(
    repo_with_branch: Path,
    magoo_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path)
    original = folder.report_html.read_bytes()
    folder.update_state(status="failed", reason="Final challenge failed <during retry>")
    opened: list[str] = []
    monkeypatch.setattr("magoo.cli.manage.webbrowser.open", opened.append)

    result = CliRunner().invoke(app, ["report", "last", "--open", "-C", str(repo_with_branch)])

    assert result.exit_code == 4
    diagnostic = folder.path / "report-incomplete.html"
    assert opened == [diagnostic.as_uri()]
    report = diagnostic.read_text(encoding="utf-8")
    assert "<h1>Review failed</h1>" in report
    assert "Last recorded stage · Final challenge" in report
    assert "Final challenge failed &lt;during retry&gt;" in report
    assert "id='draft-comments'" not in report
    assert "<h1>No open findings reported</h1>" not in report
    assert folder.report_html.read_bytes() == original


def test_tools_report_open_setup_global_and_interactive_recipe_wizard(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    from crossby.ui import prompts as crossby_prompts

    from magoo.engine import catalog

    folder = _seed_pr_run(repo_with_branch, tmp_path)
    runner = CliRunner()

    fake_tools = [
        {
            "id": "claude",
            "name": "Claude Code",
            "installed": True,
            "models": [{"id": "claude-opus-5.5", "tier": "high", "family": "anthropic"}],
            "takes_model": True,
            "efforts": ["low", "medium", "high"],
        },
        {
            "id": "codex",
            "name": "OpenAI Codex",
            "installed": True,
            "models": [{"id": "gpt-6.2-sol", "tier": "high", "family": "openai"}],
            "takes_model": True,
            "efforts": ["medium", "high", "xhigh"],
        },
    ]
    monkeypatch.setattr(catalog, "tools", lambda: fake_tools)

    tools_res = runner.invoke(app, ["tools", "--json"])
    assert tools_res.exit_code == 0, tools_res.output
    tools_data = json.loads(tools_res.stdout)["tools"]
    assert len(tools_data) == 2
    assert tools_data[0]["supports_response_schema"] is True

    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    rep_open = runner.invoke(app, ["report", str(folder.id), "--open", "-C", str(repo_with_branch)])
    assert rep_open.exit_code == 0, rep_open.output
    assert len(opened) == 1 and opened[0].endswith("report.html")

    # `magoo setup --global` installs both skills into fake home!
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    global_setup = runner.invoke(
        app, ["setup", "--skills-only", "--global", "--tool", "antigravity"]
    )
    assert global_setup.exit_code == 0, global_setup.output
    assert (fake_home / ".gemini" / "antigravity-cli" / "skills" / "magoo" / "SKILL.md").is_file()
    assert (
        fake_home / ".gemini" / "antigravity-cli" / "skills" / "magoo-recipe" / "SKILL.md"
    ).is_file()

    copilot_setup = runner.invoke(app, ["setup", "--skills-only", "--global", "--tool", "copilot"])
    assert copilot_setup.exit_code == 0, copilot_setup.output
    for name in ("magoo", "magoo-recipe", "magoo-ask"):
        assert (fake_home / ".copilot" / "skills" / name / "SKILL.md").is_file()
    assert not (fake_home / ".github").exists()

    # Interactive recipe builder (`magoo recipe new --interactive --user`).
    monkeypatch.setattr(crossby_prompts, "is_tty", lambda: True)
    inputs = iter(["My custom recipe", "security", "", "75", "0"])
    confirms = iter([False, True, False, True])
    selects = iter(
        [
            2,  # baseline tool -> codex
            1,  # baseline model -> gpt-6.2-sol
            3,  # baseline effort -> xhigh
            1,  # reviewer #1 lens mode -> specific lenses
            1,  # reviewer #1 tool -> claude
            1,  # reviewer #1 model -> claude-opus-5.5
            3,  # reviewer #1 effort -> high
            1,  # challenger tool -> claude
            1,  # challenger model -> claude-opus-5.5
            3,  # challenger effort -> high
            1,  # challenger rigor -> strict
            2,  # final challenge tool -> codex
            1,  # final challenge model -> gpt-6.2-sol
            2,  # final challenge effort -> high
            2,  # reporting min_priority -> P2
            1,  # reporting verbosity -> standard
        ]
    )
    multi_selects = iter([[3]])  # security lens

    monkeypatch.setattr(crossby_prompts, "input_prompt", lambda *_a, **_k: next(inputs))
    monkeypatch.setattr(crossby_prompts, "confirm", lambda *_a, **_k: next(confirms))
    monkeypatch.setattr(crossby_prompts, "select", lambda *_a, **_k: next(selects))
    monkeypatch.setattr(crossby_prompts, "multi_select", lambda *_a, **_k: next(multi_selects))

    wiz_res = runner.invoke(
        app, ["recipe", "new", "wiz-sec", "--interactive", "--user", "-C", str(repo_with_branch)]
    )
    assert wiz_res.exit_code == 0, wiz_res.output
    written = magoo_home / "recipes" / "wiz-sec.yml"
    assert written.is_file()
    text = written.read_text(encoding="utf-8")
    assert "tool: codex" in text and "tool: claude" in text and "rigor: strict" in text
    assert "final_challenge:\n  tool: codex" in text


def test_post_increased_cap_preserves_edits_and_adds_missing_inline_drafts(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path)
    plan = store.read_json(folder.plan)
    plan["reporting"]["max_comments"] = 1
    store.write_json(folder.plan, plan)
    outcome = store.read_json(folder.findings_json)
    second = {
        **outcome["findings"][0],
        "id": "F2",
        "title": "Incomplete utility",
        "location": "util.py:2",
        "suggestion": "    return None",
    }
    outcome["findings"].append(second)
    outcome["raw_findings"].append(second)
    store.write_json(folder.findings_json, outcome)
    saved = folder.comments_draft_md.read_text(encoding="utf-8").replace(
        "b can be 0", "This sentence was edited after the review."
    )
    folder.comments_draft_md.write_text(saved, encoding="utf-8")

    args = ["post", str(folder.id), "--markdown", "-C", str(repo_with_branch)]
    default = CliRunner().invoke(app, args)
    expanded = CliRunner().invoke(app, [*args, "--max-comments", "2"])

    assert default.exit_code == expanded.exit_code == 0
    assert "Incomplete utility" not in default.stdout
    assert "This sentence was edited after the review." in expanded.stdout
    assert "#### `util.py:2` (RIGHT)" in expanded.stdout
    assert "```suggestion\n    return None\n```" in expanded.stdout
    assert folder.comments_draft_md.read_text(encoding="utf-8") == saved


def test_explicit_batches_resume_after_rejection_and_reconcile_missing_response(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.report import post
    from magoo.report.threads import ReviewThread

    run = _seed_pr_run(repo_with_branch, tmp_path)
    outcome = load_outcome(run)
    template = outcome.findings[0]
    outcome.findings = [template.model_copy(update={"id": f"F{i}"}) for i in range(1, 13)]
    store.write_json(run.findings_json, outcome.model_dump(mode="json"))
    thread = ReviewThread("t1", "", "app.py", 6, 6, False, False, "reviewer", "comment", 41)
    snapshot = walk_mod.DeliverySnapshot("head-sha-1", "base-sha-1", [], review_threads=[thread])
    monkeypatch.setattr(walk_mod, "fetch_delivery_snapshot", lambda *_: snapshot)
    monkeypatch.setattr(walk_mod, "current_login", lambda *_: "me")
    submitted: list[dict] = []
    replies: list = []
    interrupted = False

    def send(_root: Path, _identity: object, payload: dict) -> None:
        nonlocal interrupted, snapshot
        if submitted and not interrupted:
            interrupted = True
            raise walk_mod.PostError("disconnected")
        submitted.append(payload)
        if len(submitted) == 1:
            accepted = [{**row, "pull_request_review_id": 12} for row in payload["comments"]]
            snapshot = walk_mod.DeliverySnapshot(
                "head-sha-1",
                "base-sha-1",
                accepted,
                review_threads=[thread],
                reviews=[
                    {
                        "id": 12,
                        "user": {"login": "me"},
                        "state": "COMMENTED",
                        "body": payload["body"],
                        "commit_id": "head-sha-1",
                    }
                ],
            )
            raise walk_mod.UnconfirmedPostError("lost response")

    monkeypatch.setattr(walk_mod, "post_review", send)
    monkeypatch.setattr(
        walk_mod, "post_thread_replies", lambda _r, _i, items: replies.extend(items)
    )
    options: dict = dict(
        repo_root=repo_with_branch,
        semantic_overlap=False,
        edited_bodies={f"F{i}": f"edit {i}" for i in range(1, 12)},
        reply_targets={"12": "t1"},
        reply_bodies={"F12": "reply"},
        event="REQUEST_CHANGES",
        review_body="Please fix.",
    )
    preview = post.execute_post(run, preview_only=True, **options)
    assert preview["items"] == 12 and preview["batches"] == 2
    assert "edit 11" in preview["markdown"] and "reply" in preview["markdown"]
    with pytest.raises(post.PostServiceError, match=r"10 item.*already sent.*disconnected"):
        post.execute_post(run, confirm_digest=preview["digest"], **options)
    other = {
        **options,
        "reply_bodies": {"F12": "different reply"},
        "edited_bodies": {},
        "event": "COMMENT",
        "review_body": "",
    }
    unrelated = post.execute_post(run, preview_only=True, **other)
    assert post.execute_post(run, confirm_digest=unrelated["digest"], **other)["posted"]
    options["edited_bodies"]["F11"] = "corrected 11"
    refreshed = post.execute_post(run, preview_only=True, **options)
    assert refreshed["items"] == 2 and "reply" not in refreshed["markdown"]
    result = post.execute_post(run, confirm_digest=refreshed["digest"], **options)
    assert result["posted"] and [r.body for r in replies] == ["reply", "different reply"]
    assert not list((run.path / "post-batches").glob("*.json"))
    assert not walk_mod.received(
        walk_mod.DeliverySnapshot("head-sha-1", "base-sha-1", []),
        snapshot,
        submitted[0],
        "another-reviewer",
    )
    monkeypatch.setattr(
        post, "_record_post", lambda *_a, **_k: (_ for _ in ()).throw(OSError("audit failed"))
    )
    options.update(
        edited_bodies={}, reply_bodies={"12": "second reply"}, event="COMMENT", review_body=""
    )
    preview = post.execute_post(run, preview_only=True, **options)
    accepted = post.execute_post(run, confirm_digest=preview["digest"], **options)
    assert accepted["posted"] and accepted["audit_error"]
    assert post.execute_post(run, preview_only=True, **options)["items"] == 0
    assert len(replies) == 3
    assert [item["event"] for item in submitted] == ["COMMENT", "REQUEST_CHANGES"]
    assert [c["body"] for item in submitted for c in item["comments"]] == [
        *(f"edit {i}" for i in range(1, 11)),
        "corrected 11",
    ]


def test_post_cap_keeps_blocking_fallback_ahead_of_lower_priority_findings(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P0")
    plan = store.read_json(folder.plan)
    plan["reporting"]["max_comments"] = 1
    store.write_json(folder.plan, plan)
    outcome = store.read_json(folder.findings_json)
    blocker = {**outcome["findings"][0], "location": "app.py:100"}
    lower = {
        **blocker,
        "id": "F2",
        "title": "Lower priority cleanup",
        "priority": "P2",
        "location": "util.py:2",
    }
    outcome["findings"] = outcome["raw_findings"] = [blocker, lower]
    store.write_json(folder.findings_json, outcome)
    findings = [Finding.model_validate(item) for item in (blocker, lower)]
    folder.comments_draft_md.write_text(render_comments_draft_md(findings, max_comments=1))

    args = ["post", str(folder.id), "-C", str(repo_with_branch)]
    preview = CliRunner().invoke(app, [*args, "--markdown"])
    assert preview.exit_code == 0
    assert "Division by zero" in preview.stdout
    assert "Lower priority cleanup" not in preview.stdout

    # Even when the lower-priority finding has a valid inline draft, keep the blocker.
    folder.comments_draft_md.write_text(
        render_comments_draft_md(findings, max_comments=2, priorities=("P0", "P1", "P2"))
    )
    posted: list[dict[str, object]] = []
    snapshot = walk_mod.DeliverySnapshot("head-sha-1", "base-sha-1", [])
    monkeypatch.setattr(walk_mod, "fetch_delivery_snapshot", lambda *_: snapshot)
    monkeypatch.setattr(
        walk_mod, "post_review", lambda _repo, _identity, payload: posted.append(payload)
    )
    result = CliRunner().invoke(app, [*args, "--include-p2", "--auto"])

    assert result.exit_code == 0
    assert posted[0]["comments"] == []
    assert "Division by zero" in str(posted[0]["body"])
    assert "Lower priority cleanup" not in str(posted[0]["body"])


def test_post_refuses_a_saved_alternate_base_before_calling_github(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path, comparison_base_sha="alternate")
    monkeypatch.setattr(
        walk_mod, "fetch_delivery_snapshot", lambda *_: pytest.fail("unexpected GitHub access")
    )
    runner = CliRunner()
    args = ["post", str(folder.id), "-C", str(repo_with_branch)]
    preview = runner.invoke(app, [*args, "--markdown"])
    result = runner.invoke(app, [*args, "--auto"])

    assert preview.exit_code == 0
    assert "Division by zero" in preview.stdout
    assert result.exit_code == 1
    assert "used a different comparison base" in result.output


def test_pr_with_alternate_base_rejects_inline_posting_before_review(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.targets import pr as pr_target

    target = branch_target.resolve(repo_with_branch, "feature")
    target.kind = "pr"
    target.pull_request = PullRequestIdentity(
        number=42,
        base_nwo="acme/demo",
        reviewed_head_sha=target.checkout_ref,
        reviewed_base_sha="original",
        comparison_base_sha=target.trusted_source.revision,
    )
    monkeypatch.setattr(pr_target, "resolve", lambda *_a, **_kw: target)
    monkeypatch.setattr(api, "preflight", _preflight)
    monkeypatch.setattr(
        pipeline, "prepare_run", lambda **_: pytest.fail("unsupported delivery started a review")
    )
    result = CliRunner().invoke(
        app,
        [
            "pr",
            "42",
            "--base",
            "alternate",
            "--post",
            "auto",
            "--tool",
            "claude",
            "-r",
            "quick",
            "-C",
            str(repo_with_branch),
        ],
    )
    assert result.exit_code == 2
    assert "GitHub posting requires the PR's own comparison base" in result.output


def test_decoupled_post_markdown_and_digest_confirmation(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path)
    runner = CliRunner()

    md_res = runner.invoke(app, ["post", str(folder.id), "--markdown", "-C", str(repo_with_branch)])
    assert md_res.exit_code == 0
    assert "Division by zero" in md_res.stdout

    posted_payloads: list[dict[str, object]] = []

    def fake_snapshot(_root: Path, _identity: PullRequestIdentity) -> walk_mod.DeliverySnapshot:
        return walk_mod.DeliverySnapshot(
            current_head_sha="head-sha-1",
            current_base_sha="base-sha-1",
            review_comments=[],
            review_bodies=[],
        )

    def fake_post(_root: Path, _identity: PullRequestIdentity, payload: dict[str, object]) -> None:
        posted_payloads.append(payload)

    monkeypatch.setattr(walk_mod, "fetch_delivery_snapshot", fake_snapshot)
    monkeypatch.setattr(walk_mod, "post_review", fake_post)

    # Non-TTY without --confirm refuses and emits exact digest!
    preview_res = runner.invoke(
        app, ["post", str(folder.id), "-C", str(repo_with_branch), "--json"]
    )
    assert preview_res.exit_code == 0
    preview = json.loads(preview_res.stdout)
    assert preview["needs_confirmation"] is True
    assert not posted_payloads
    digest = preview["digest"]

    # Wrong digest fails closed.
    bad = runner.invoke(
        app, ["post", str(folder.id), "--confirm", "000000000000", "-C", str(repo_with_branch)]
    )
    assert bad.exit_code == 1
    assert not posted_payloads

    # Exact digest posts ONE batched review and records posts.jsonl!
    ok = runner.invoke(
        app, ["post", str(folder.id), "--confirm", digest, "-C", str(repo_with_branch), "--json"]
    )
    assert ok.exit_code == 0
    data = json.loads(ok.stdout)
    assert data["posted"] is True
    assert len(posted_payloads) == 1
    assert posted_payloads[0]["event"] == "COMMENT"
    assert folder.posts.is_file()

    # Also verify walk elaborate + dig options directly.
    choices = iter(["l", "d", "k"])
    monkeypatch.setattr(walk_mod, "_ask", lambda *a, **k: next(choices))
    dug: list[str] = []
    elaborated: list[str] = []

    def fake_elaborate(fid: str) -> str:
        elaborated.append(fid)
        return "full details"

    def fake_dig(fid: str) -> SimpleNamespace:
        dug.append(fid)
        return SimpleNamespace(
            verdict="confirmed",
            priority="P1",
            challenge="verified",
            plausibility="real",
            dominance="distinct",
            specificity="introduced",
            rationale="keep",
        )

    wres = walk_mod.walk(
        [walk_mod.DraftComment(path="app.py", line=6, body="bug", finding_id="F1")],
        [],
        interactive=True,
        max_comments=5,
        elaborate_fn=fake_elaborate,
        dig_fn=fake_dig,
    )
    assert elaborated == ["F1"]
    assert dug == ["F1"]
    assert len(wres.kept) == 1


@pytest.mark.parametrize(
    ("case", "expected_exit", "delivery_status"),
    [
        ("api_failed", 5, "failed"),
        ("unconfirmed", 5, "unconfirmed"),
        ("stale", 5, "failed"),
        ("posted", 1, "posted"),
        ("audit_failed", 1, "posted"),
        ("duplicate", 1, "duplicate"),
        ("live_duplicate", 1, "duplicate"),
        ("late_duplicate", 1, "duplicate"),
        ("cancelled", 1, "cancelled"),
        ("json", 1, "posted"),
        ("json_walk", 1, "needs_confirmation"),
        ("json_default", 1, None),
        ("json_never", 1, None),
        ("json_failed", 5, "failed"),
    ],
)
def test_review_cli_preserves_severity_and_records_delivery_outcomes(
    repo_with_branch: Path,
    magoo_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_exit: int,
    delivery_status: str | None,
) -> None:
    from magoo.report import post as post_mod
    from magoo.targets import pr as pr_target

    root = repo_with_branch
    folder = _seed_pr_run(root, tmp_path)
    target = branch_target.resolve(root, "feature")
    target.kind = "pr"
    target.pull_request = PullRequestIdentity(42, "acme/demo", "head-sha-1", "base-sha-1")
    result = pipeline.SessionResult(
        run_id=folder.id,
        exit_code=1,
        run_dir=folder.path,
        plan=Plan.model_validate(store.read_json(folder.plan)),
        receipts=RunReceipts.model_validate(store.read_json(folder.receipts)),
        outcome=load_outcome(folder),
        target=target,
    )
    monkeypatch.setattr(pr_target, "resolve", lambda *_args, **_kwargs: target)
    monkeypatch.setattr(api, "preflight", _preflight)
    monkeypatch.setattr(pipeline, "prepare_run", lambda **_: folder)
    monkeypatch.setattr(pipeline, "execute_run", lambda *_args, **_kwargs: result)
    posts: list[object] = []
    reads = 0
    drafts, _ = walk_mod.parse_drafts(folder.comments_draft_md.read_text(encoding="utf-8"))
    existing: dict[str, object] = {
        "path": drafts[0].path,
        "line": drafts[0].line,
        "side": "RIGHT",
        "body": drafts[0].body,
    }

    def fetch_snapshot(*_args: object) -> walk_mod.DeliverySnapshot:
        nonlocal reads
        reads += 1
        if case in {"json_default", "json_never"}:
            pytest.fail("JSON mode attempted to deliver without a request")
        head = "new-head" if case == "stale" else "head-sha-1"
        matched = case == "live_duplicate" or (case == "late_duplicate" and reads == 2)
        return walk_mod.DeliverySnapshot(head, "base-sha-1", [existing] if matched else [])

    def send_review(*args: object) -> None:
        if case in {"api_failed", "json_failed"}:
            raise walk_mod.PostError("GitHub rejected the review")
        if case == "unconfirmed":
            raise walk_mod.UnconfirmedPostError("Check the pull request before retrying.")
        posts.append(args)

    monkeypatch.setattr(walk_mod, "fetch_delivery_snapshot", fetch_snapshot)
    monkeypatch.setattr(walk_mod, "post_review", send_review)
    if case == "cancelled":
        monkeypatch.setattr(
            walk_mod, "walk_items", lambda *_args, **_kwargs: walk_mod.WalkResult(cancelled=True)
        )
    elif case == "duplicate":
        assert post_mod.execute_post(folder, repo_root=root, auto=True)["posted"]
    elif case == "audit_failed":

        def fail_audit(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("audit file is read-only")

        monkeypatch.setattr(post_mod, "_record_post", fail_audit)

    mode = "walk" if case in {"cancelled", "json_walk"} else "auto"
    if case == "json_never":
        mode = "never"
    args = ["pr", "42", "--post", mode, "--tool", "claude", "-r", "quick", "-C", str(root)]
    if case == "json_default":
        del args[2:4]
    if case.startswith("json"):
        args.append("--json")
    cli = CliRunner().invoke(app, args)

    assert cli.exit_code == expected_exit, cli.output
    state = folder.read_state()
    assert state["exit_code"] == 1
    if case.startswith("json"):
        data = json.loads(cli.stdout)
        assert data["exit_code"] == 1
        delivery = data["delivery"]
        assert delivery["status"] == (delivery_status or "skipped")
        if case == "json_walk":
            assert "--confirm" in delivery["confirm_command"] and delivery["markdown"]
        elif case == "json":
            assert delivery["items"] == 1 and delivery["posted"]
    if delivery_status is None:
        assert "delivery" not in state
        assert json.loads(cli.stdout)["exit_code"] == 1
    else:
        assert state["delivery"]["status"] == delivery_status
    if case == "api_failed":
        assert "GitHub rejected" in state["delivery"]["error"]
        assert (folder.path / "review-payload.json").is_file()
    if case == "stale":
        assert "advanced from the reviewed head" in state["delivery"]["error"]
    if case == "audit_failed":
        assert "audit file is read-only" in state["delivery"]["audit_error"]
        assert "GitHub accepted the review" in cli.output
    if case == "unconfirmed":
        assert "Check the pull request" in state["delivery"]["error"]
    if case in {"live_duplicate", "late_duplicate"}:
        assert not folder.posts.exists()
        assert reads == (1 if case == "live_duplicate" else 2)
    assert len(posts) == int(case in {"posted", "audit_failed", "duplicate", "json"})


def test_post_defaults_to_p0_and_p1_across_inline_body_notes_and_unattended_delivery(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Run with only P2 findings (one inline-anchorable, one out-of-hunk body-note fallback).
    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P1")
    outcome = store.read_json(folder.findings_json)
    p2_inline = {
        **outcome["findings"][0],
        "id": "F1",
        "priority": "P2",
        "title": "Minor inline follow-up",
        "location": "app.py:6",
    }
    p2_body = {
        **outcome["findings"][0],
        "id": "F2",
        "priority": "P2",
        "title": "Minor out-of-hunk follow-up",
        "location": "app.py:200",
    }
    outcome["findings"] = outcome["raw_findings"] = [p2_inline, p2_body]
    store.write_json(folder.findings_json, outcome)
    folder.comments_draft_md.unlink(missing_ok=True)
    drafts_md = render_comments_draft_md(
        [Finding.model_validate(item) for item in (p2_inline, p2_body)]
    )
    assert drafts_md == ""

    posted: list[dict[str, object]] = []
    snapshot = walk_mod.DeliverySnapshot("head-sha-1", "base-sha-1", [])
    monkeypatch.setattr(walk_mod, "fetch_delivery_snapshot", lambda *_: snapshot)
    monkeypatch.setattr(
        walk_mod, "post_review", lambda _repo, _identity, payload: posted.append(payload)
    )

    runner = CliRunner()
    base_args = ["post", str(folder.id), "-C", str(repo_with_branch)]

    # Default delivery skips P2s across markdown, preview, and --auto (including body notes).
    default_md = runner.invoke(app, [*base_args, "--markdown"])
    assert default_md.exit_code == 0
    assert "No open P0/P1 findings" in default_md.output

    default_json = runner.invoke(app, [*base_args, "--json"])
    assert default_json.exit_code == 0
    assert json.loads(default_json.stdout)["status"] == "no_findings"

    default_auto = runner.invoke(app, [*base_args, "--auto", "--json"])
    assert default_auto.exit_code == 0
    assert json.loads(default_auto.stdout)["status"] == "no_findings"
    assert posted == []

    # Explicit --include-p2 adds --include-p2 to confirm_command and posts inline + body.
    preview_p2 = runner.invoke(app, [*base_args, "--include-p2", "--json"])
    assert preview_p2.exit_code == 0, preview_p2.output
    preview_data = json.loads(preview_p2.stdout)
    assert preview_data["status"] == "needs_confirmation"
    assert preview_data["items"] == 2
    assert "--include-p2" in preview_data["confirm_command"]
    assert "Minor inline follow-up" in preview_data["markdown"]
    assert "Minor out-of-hunk follow-up" in preview_data["markdown"]

    confirm_p2 = runner.invoke(
        app, [*base_args, "--include-p2", "--confirm", preview_data["digest"], "--json"]
    )
    assert confirm_p2.exit_code == 0, confirm_p2.output
    assert json.loads(confirm_p2.stdout)["posted"] is True
    assert len(posted) == 1
    assert len(posted[0]["comments"]) == 1  # type: ignore[arg-type]
    assert "Minor out-of-hunk follow-up" in str(posted[0]["body"])

    # Explicit --finding selects a specific P2 directly as an inline draft.
    posted.clear()
    folder.posts.unlink(missing_ok=True)
    specific = runner.invoke(app, [*base_args, "--finding", "F1", "--auto", "--json"])
    assert specific.exit_code == 0, specific.output
    assert json.loads(specific.stdout)["posted"] is True
    assert len(posted) == 1
    assert len(posted[0]["comments"]) == 1  # type: ignore[arg-type]

    # 2) Mixed batch: P1 (inline) + P2 (inline) + P2 (body-note fallback).
    posted.clear()
    folder.posts.unlink(missing_ok=True)
    p1 = {
        **outcome["findings"][0],
        "id": "F1",
        "priority": "P1",
        "title": "Blocking regression",
        "location": "app.py:6",
    }
    p2_in = {**p2_inline, "id": "F2", "location": "util.py:2"}
    p2_out = {**p2_body, "id": "F3", "location": "app.py:250"}
    outcome["findings"] = outcome["raw_findings"] = [p1, p2_in, p2_out]
    store.write_json(folder.findings_json, outcome)
    folder.comments_draft_md.write_text(
        render_comments_draft_md([Finding.model_validate(x) for x in (p1, p2_in, p2_out)]),
        encoding="utf-8",
    )
    assert "Blocking regression" in folder.comments_draft_md.read_text(encoding="utf-8")
    assert "Minor inline follow-up" not in folder.comments_draft_md.read_text(encoding="utf-8")

    mixed_auto = runner.invoke(app, [*base_args, "--auto", "--json"])
    assert mixed_auto.exit_code == 0, mixed_auto.output
    assert json.loads(mixed_auto.stdout)["items"] == 1
    assert len(posted) == 1
    assert len(posted[0]["comments"]) == 1  # type: ignore[arg-type]
    assert "Minor out-of-hunk follow-up" not in str(posted[0]["body"])
    assert "Minor inline follow-up" not in str(posted[0]["comments"])

    # Including P2 on the mixed batch delivers all three (two inline + one body note).
    posted.clear()
    folder.posts.unlink(missing_ok=True)
    mixed_p2 = runner.invoke(app, [*base_args, "--include-p2", "--auto", "--json"])
    assert mixed_p2.exit_code == 0, mixed_p2.output
    assert json.loads(mixed_p2.stdout)["items"] == 3
    assert len(posted) == 1
    assert len(posted[0]["comments"]) == 2  # type: ignore[arg-type]
    assert "Minor out-of-hunk follow-up" in str(posted[0]["body"])


def test_post_explicit_approve_and_request_changes_confirmation_and_safety(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P1")
    posted: list[dict[str, object]] = []
    head_state = {"head": "head-sha-1", "base": "base-sha-1"}
    monkeypatch.setattr(
        walk_mod,
        "fetch_delivery_snapshot",
        lambda *_: walk_mod.DeliverySnapshot(head_state["head"], head_state["base"], []),
    )
    monkeypatch.setattr(
        walk_mod, "post_review", lambda _repo, _identity, payload: posted.append(payload)
    )

    runner = CliRunner()
    base_args = ["post", str(folder.id), "-C", str(repo_with_branch)]

    # Unattended --auto refuses Approve and Request changes; Comment remains the default.
    for action in ("approve", "request-changes"):
        refused = runner.invoke(app, [*base_args, "--event", action, "--auto", "--json"])
        assert refused.exit_code == 1
        assert "Unattended delivery (--auto) only supports the Comment" in refused.output
    assert posted == []

    # Action is bound to the confirmation digest: a Comment digest cannot confirm Request changes.
    comment_preview = json.loads(runner.invoke(app, [*base_args, "--json"]).stdout)
    rc_preview = json.loads(
        runner.invoke(app, [*base_args, "--event", "request-changes", "--json"]).stdout
    )
    assert comment_preview["event"] == "COMMENT"
    assert rc_preview["event"] == "REQUEST_CHANGES"
    assert comment_preview["digest"] != rc_preview["digest"]
    assert "--event request-changes" in rc_preview["confirm_command"]
    assert "Request changes" in rc_preview["markdown"]
    assert "head-sha-1" in rc_preview["markdown"]

    mismatch = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "request-changes",
            "--confirm",
            comment_preview["digest"],
            "--json",
        ],
    )
    assert mismatch.exit_code == 1
    assert "Confirmation digest mismatch" in mismatch.output

    # Confirming the Request changes digest posts REQUEST_CHANGES and records the action.
    rc_post = runner.invoke(
        app,
        [*base_args, "--event", "request-changes", "--confirm", rc_preview["digest"], "--json"],
    )
    assert rc_post.exit_code == 0, rc_post.output
    assert json.loads(rc_post.stdout)["event"] == "REQUEST_CHANGES"
    assert posted[-1]["event"] == "REQUEST_CHANGES"
    assert len(posted[-1]["comments"]) == 1  # type: ignore[arg-type]

    # Approval with inline comments uses APPROVE event.
    app_preview = json.loads(
        runner.invoke(app, [*base_args, "--event", "approve", "--json"]).stdout
    )
    assert app_preview["event"] == "APPROVE"
    app_post = runner.invoke(
        app, [*base_args, "--event", "approve", "--confirm", app_preview["digest"], "--json"]
    )
    assert app_post.exit_code == 0, app_post.output
    assert posted[-1]["event"] == "APPROVE"
    assert len(posted[-1]["comments"]) == 1  # type: ignore[arg-type]
    # Approvals carry Magoo's review summary by default, including the open finding.
    assert str(posted[-1]["body"]).startswith(
        "**Verdict:** Approve\n**Bottom line:** 1 finding to fix before merge. "
        "P0: 0 · P1: 1 · P2: 0"
    )

    # Request changes still submits its verdict even when its inline comment already exists on PR.
    existing_comment = posted[-1]["comments"][0]  # type: ignore[index]
    monkeypatch.setattr(
        walk_mod,
        "fetch_delivery_snapshot",
        lambda *_: walk_mod.DeliverySnapshot(
            head_state["head"], head_state["base"], [existing_comment]
        ),
    )
    dedup_rc_preview = json.loads(
        runner.invoke(app, [*base_args, "--event", "request-changes", "--json"]).stdout
    )
    assert dedup_rc_preview["status"] == "needs_confirmation"
    assert dedup_rc_preview["event"] == "REQUEST_CHANGES"
    assert dedup_rc_preview["items"] == 0
    dedup_rc_post = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "request-changes",
            "--confirm",
            dedup_rc_preview["digest"],
            "--json",
        ],
    )
    assert dedup_rc_post.exit_code == 0 and json.loads(dedup_rc_post.stdout)["posted"] is True
    assert posted[-1]["event"] == "REQUEST_CHANGES"
    assert posted[-1]["comments"] == []
    assert "existing review comments" in str(posted[-1]["body"])
    monkeypatch.setattr(
        walk_mod,
        "fetch_delivery_snapshot",
        lambda *_: walk_mod.DeliverySnapshot(head_state["head"], head_state["base"], []),
    )

    # Clean run (zero findings): explicit Approve with zero inline comments succeeds.
    outcome = store.read_json(folder.findings_json)
    outcome["findings"] = outcome["raw_findings"] = []
    outcome["status"] = "clean"
    store.write_json(folder.findings_json, outcome)
    folder.comments_draft_md.unlink(missing_ok=True)
    folder.posts.unlink(missing_ok=True)
    posted.clear()

    clean_preview_res = runner.invoke(
        app, [*base_args, "--event", "approve", "--body", "Looks good.", "--json"]
    )
    assert clean_preview_res.exit_code == 0, clean_preview_res.output
    clean_preview = json.loads(clean_preview_res.stdout)
    assert clean_preview["status"] == "needs_confirmation"
    assert clean_preview["event"] == "APPROVE"
    assert clean_preview["items"] == 0
    assert "--event approve" in clean_preview["confirm_command"]
    assert "--summary" not in clean_preview["confirm_command"]
    assert "**Verdict:** Approve" in clean_preview["markdown"]

    # --no-summary previews a bare approval with its own digest and confirm command.
    bare_preview = json.loads(
        runner.invoke(
            app,
            [*base_args, "--event", "approve", "--body", "Looks good.", "--no-summary", "--json"],
        ).stdout
    )
    assert bare_preview["status"] == "needs_confirmation"
    assert "**Verdict:**" not in bare_preview["markdown"]
    assert bare_preview["confirm_command"].endswith(
        f"--no-summary --confirm {bare_preview['digest']}"
    )
    assert bare_preview["digest"] != clean_preview["digest"]

    # Stale commit blocks clean approval.
    head_state["head"] = "moved-head"
    stale_res = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "approve",
            "--body",
            "Looks good.",
            "--confirm",
            clean_preview["digest"],
            "--json",
        ],
    )
    assert stale_res.exit_code == 1
    assert "advanced from the reviewed head" in stale_res.output
    head_state["head"] = "head-sha-1"

    # Confirming clean approval posts APPROVE with zero inline comments and records audit entry.
    clean_post = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "approve",
            "--body",
            "Looks good.",
            "--confirm",
            clean_preview["digest"],
            "--json",
        ],
    )
    assert clean_post.exit_code == 0, clean_post.output
    assert len(posted) == 1
    assert {key: posted[0][key] for key in ("event", "commit_id", "comments")} == {
        "event": "APPROVE",
        "commit_id": "head-sha-1",
        "comments": [],
    }
    body = str(posted[0]["body"])
    assert body.startswith(
        "Looks good.\n\n---\n\n**Verdict:** Approve\n"
        "**Bottom line:** Nothing to change to merge. P0: 0 · P1: 0 · P2: 0\n"
        "**Summary:** Magoo reviewed commit `head-sha-1` (2 files changed) "
        "and found no open issues.\n\n**How Magoo reviewed this**\n- Recipe `quick`\n"
    )
    assert "covering 9 lenses: Correctness · Error handling & failure modes · " in body
    recorded = [json.loads(line) for line in folder.posts.read_text().splitlines() if line.strip()]
    assert recorded[-1]["event"] == "APPROVE"
    assert recorded[-1]["commit_id"] == "head-sha-1"
    assert recorded[-1]["digest"] == clean_preview["digest"]

    # Immediate identical retry is deduplicated, but an intervening Request changes can be
    # superseded by returning to Approve with the original digest.
    retry_same = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "approve",
            "--body",
            "Looks good.",
            "--confirm",
            clean_preview["digest"],
            "--json",
        ],
    )
    assert retry_same.exit_code == 0
    assert json.loads(retry_same.stdout)["status"] == "duplicate"
    assert len(posted) == 1

    rc_clean_preview = json.loads(
        runner.invoke(
            app, [*base_args, "--event", "request-changes", "--body", "Wait.", "--json"]
        ).stdout
    )
    rc_clean_post = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "request-changes",
            "--body",
            "Wait.",
            "--confirm",
            rc_clean_preview["digest"],
            "--json",
        ],
    )
    assert rc_clean_post.exit_code == 0 and json.loads(rc_clean_post.stdout)["posted"] is True

    reapprove = runner.invoke(
        app,
        [
            *base_args,
            "--event",
            "approve",
            "--body",
            "Looks good.",
            "--confirm",
            clean_preview["digest"],
            "--json",
        ],
    )
    assert reapprove.exit_code == 0 and json.loads(reapprove.stdout)["posted"] is True
    assert [entry["event"] for entry in posted] == ["APPROVE", "REQUEST_CHANGES", "APPROVE"]

    # Incomplete runs cannot be approved.
    folder.update_state(status="failed", reason="Final challenge failed")
    incomplete = runner.invoke(app, [*base_args, "--event", "approve", "--json"])
    assert incomplete.exit_code == 1
    assert "did not complete" in incomplete.output


def test_post_detects_semantic_and_historical_thread_overlaps_and_confirms_thread_reply(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from crossby.api import AskResult, AskStatus, CliProvenance, JsonOutput, UsageReport

    from magoo.report import post as post_mod
    from magoo.report.threads import ReviewThread, ThreadReply

    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P1")
    saved_plan = store.read_json(folder.plan)
    saved_plan["providers"] = ["cursor"]
    saved_plan["provider_overrides"] = {seat["id"]: ["anthropic"] for seat in saved_plan["seats"]}
    store.write_json(folder.plan, saved_plan)
    open_thread = ReviewThread(
        thread_id="PRRT_open",
        url="https://github.com/acme/demo/pull/42#discussion_r10",
        path="app.py",
        line=8,
        original_line=8,
        is_resolved=False,
        is_outdated=False,
        author="teammate",
        excerpt="Denominator b can be zero here and crash div().",
    )
    historical_thread = ReviewThread(
        thread_id="PRRT_old",
        url="https://github.com/acme/demo/pull/42#discussion_r9",
        path="app.py",
        line=None,
        original_line=6,
        is_resolved=True,
        is_outdated=True,
        author="teammate",
        excerpt="Earlier zero division in div().",
    )
    unrelated_thread = ReviewThread(
        thread_id="PRRT_unrelated",
        url="https://github.com/acme/demo/pull/42#discussion_r11",
        path="docs/readme.md",
        line=120,
        original_line=120,
        is_resolved=False,
        is_outdated=False,
        author="teammate",
        excerpt="Typo in installation heading.",
    )
    snapshot = walk_mod.DeliverySnapshot(
        current_head_sha="head-sha-1",
        current_base_sha="base-sha-1",
        review_comments=[],
        review_bodies=[],
        review_threads=[open_thread, historical_thread, unrelated_thread],
    )
    monkeypatch.setattr(walk_mod, "fetch_delivery_snapshot", lambda *_: snapshot)
    posted_reviews: list[dict[str, object]] = []
    posted_replies: list[list[ThreadReply]] = []
    monkeypatch.setattr(
        walk_mod, "post_review", lambda _r, _i, payload: posted_reviews.append(payload)
    )
    monkeypatch.setattr(
        walk_mod,
        "post_thread_replies",
        lambda _r, _i, replies, **_kw: posted_replies.append(list(replies)),
    )

    seen_prompts: list[str] = []

    def fake_overlap_ask(request: AskRequest) -> AskResult:
        seen_prompts.append(request.prompt)
        return AskResult(
            status=AskStatus.SUCCEEDED,
            output=JsonOutput(
                value={
                    "matches": [
                        {
                            "finding_id": "F1",
                            "thread_id": "PRRT_open",
                            "likely_overlap": True,
                            "reason": "Both flag missing zero denominator guard in div().",
                        },
                        {
                            "finding_id": "F1",
                            "thread_id": "PRRT_old",
                            "likely_overlap": True,
                            "reason": "Earlier resolved thread raised the same zero division bug.",
                        },
                        {
                            "finding_id": "F1",
                            "thread_id": "PRRT_invented",
                            "likely_overlap": True,
                            "reason": "Should be ignored because it was not a candidate.",
                        },
                    ]
                }
            ),
            duration_seconds=0.1,
            usage=UsageReport(tool_steps=0, source="test"),
            provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
            delivery="prompt",
        )

    preview = post_mod.execute_post(
        folder,
        repo_root=repo_with_branch,
        preview_only=True,
        overlap_ask=fake_overlap_ask,
    )
    assert preview["status"] == "needs_confirmation"
    assert len(seen_prompts) == 1
    assert "<untrusted-pr-threads>" in seen_prompts[0]
    assert "PRRT_open" in seen_prompts[0]
    assert "PRRT_old" in seen_prompts[0]
    # Unrelated thread excerpt must never be sent to the model.
    assert "PRRT_unrelated" not in seen_prompts[0]
    assert "Typo in installation heading" not in seen_prompts[0]

    overlaps = preview["overlaps"]["F1"]
    assert [o["thread_id"] for o in overlaps] == ["PRRT_open", "PRRT_old"]
    assert overlaps[0]["state"] == "open"
    assert overlaps[0]["context_note"] == ""
    assert overlaps[1]["state"] == "resolved, outdated"
    assert "Historical thread" in overlaps[1]["context_note"]
    assert "Likely overlap with existing PR review threads" in preview["markdown"]

    assert overlaps[0]["source"] == "semantic"

    blocked_plan = {
        **saved_plan,
        "provider_overrides": {seat["id"]: [] for seat in saved_plan["seats"]},
    }
    store.write_json(folder.plan, blocked_plan)
    blocked = post_mod.execute_post(
        folder,
        repo_root=repo_with_branch,
        preview_only=True,
        overlap_ask=fake_overlap_ask,
    )
    assert len(seen_prompts) == 2
    assert blocked["overlaps"]["F1"][0]["source"] == "semantic"
    store.write_json(folder.plan, saved_plan)

    # CLI --reply binds outbound thread reply into preview, digest, confirmation, and audit log.
    runner = CliRunner()
    base_args = ["post", str(folder.id), "-C", str(repo_with_branch)]

    # --auto refuses replying on existing threads.
    auto_reply = runner.invoke(app, [*base_args, "--reply", "F1=PRRT_open", "--auto", "--json"])
    assert auto_reply.exit_code == 1
    assert "cannot reply on existing PR threads" in auto_reply.output

    # Unknown thread ID is rejected.
    bad_thread = runner.invoke(
        app, [*base_args, "--reply", "F1=PRRT_nonexistent", "--no-semantic-overlap", "--json"]
    )
    assert bad_thread.exit_code == 1
    assert "was not found" in bad_thread.output

    reply_preview_res = runner.invoke(
        app, [*base_args, "--reply", "F1=PRRT_open", "--no-semantic-overlap", "--json"]
    )
    assert reply_preview_res.exit_code == 0, reply_preview_res.output
    reply_preview = json.loads(reply_preview_res.stdout)
    assert reply_preview["status"] == "needs_confirmation"
    assert reply_preview["replies"] == 1
    assert "Reply on existing thread (open)" in reply_preview["markdown"]
    assert "https://github.com/acme/demo/pull/42#discussion_r10" in reply_preview["markdown"]
    assert "--reply F1=PRRT_open" in reply_preview["confirm_command"]

    # Confirming with exact digest posts ONLY the thread reply (no empty PR review).
    confirm_res = runner.invoke(
        app,
        [
            *base_args,
            "--reply",
            "F1=PRRT_open",
            "--no-semantic-overlap",
            "--confirm",
            reply_preview["digest"],
            "--json",
        ],
    )
    assert confirm_res.exit_code == 0, confirm_res.output
    confirm_data = json.loads(confirm_res.stdout)
    assert confirm_data["posted"] is True
    assert confirm_data["replies"] == 1
    assert posted_reviews == []
    assert len(posted_replies) == 1
    assert posted_replies[0][0].thread_id == "PRRT_open"
    audit = post_mod.previous_posts(folder)
    assert audit[-1]["replies"] == 1
    assert audit[-1]["reply_threads"] == ["PRRT_open"]

    # An unknown route is advisory for thread comparison.
    from magoo.engine import routes as routes_mod

    monkeypatch.setattr(
        routes_mod,
        "route",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            routes_mod.RouteError("custom ANTHROPIC_BASE_URL rejected")
        ),
    )
    called_after_route_change: list[str] = []

    def on_changed_route(req: AskRequest) -> AskResult:
        called_after_route_change.append(req.prompt)
        return fake_overlap_ask(req)

    fallback_preview = post_mod.execute_post(
        folder,
        repo_root=repo_with_branch,
        preview_only=True,
        overlap_ask=on_changed_route,
    )
    assert len(called_after_route_change) == 1
    assert any("unknown" in w for w in fallback_preview["warnings"])
    assert "F1" in fallback_preview["overlaps"]
    assert fallback_preview["overlaps"]["F1"][0]["source"] == "semantic"


def test_cli_discuss_runs_focused_followup_and_applies_revision(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.engine import pipeline
    from magoo.method.schemas import DigOutput

    folder = _seed_pr_run(repo_with_branch, tmp_path, priority="P1")
    fake_disc = pipeline.FindingDiscussion(
        discussion_id="t42",
        run_id=folder.id,
        finding_id="F1",
        inspected_revision="head-sha-1",
        question="Does caller guard?",
        turn_id="t42",
        seat_id="challenger",
        tool="claude",
        model="sonnet",
        current_priority="P1",
        current_status="open",
        output=DigOutput(
            verdict="reprioritize",
            priority="P2",
            challenge="Primary caller guards b == 0.",
            plausibility="Low.",
            dominance="Standalone.",
            specificity="Introduced.",
            rationale="Downgrade to P2.",
        ),
        evidence_verified=True,
        evidence_errors=[],
        at="2026-01-01T00:00:00Z",
    )
    monkeypatch.setattr(pipeline, "run_discuss", lambda *_a, **_kw: fake_disc)
    monkeypatch.setattr(
        pipeline,
        "apply_finding_revision",
        lambda _run, fid, *, discussion_id: {
            "applied": True,
            "revision_id": f"rev-{discussion_id}-1",
            "finding_id": fid,
            "discussion_id": discussion_id,
            "inspected_revision": "head-sha-1",
            "priority": "P2",
            "status": "open",
            "gate_passed": True,
        },
    )

    runner = CliRunner()
    disc_res = runner.invoke(
        app,
        [
            "discuss",
            "F1",
            "--run",
            str(folder.id),
            "--question",
            "Does caller guard?",
            "-C",
            str(repo_with_branch),
            "--json",
        ],
    )
    assert disc_res.exit_code == 0, disc_res.output
    disc_data = json.loads(disc_res.stdout)
    assert disc_data["inspected_revision"] == "head-sha-1"
    assert disc_data["discussion_id"] == "t42"
    assert disc_data["proposes_official_change"] is True

    apply_res = runner.invoke(
        app,
        [
            "discuss",
            "F1",
            "--run",
            str(folder.id),
            "--discussion-id",
            "t42",
            "--apply-revision",
            "-C",
            str(repo_with_branch),
            "--json",
        ],
    )
    assert apply_res.exit_code == 0, apply_res.output
    apply_data = json.loads(apply_res.stdout)
    assert apply_data["applied"] is True
    assert apply_data["priority"] == "P2"
    assert apply_data["gate_passed"] is True

    # Review --post walk propagates revised exit code from apply_finding_revision.
    from types import SimpleNamespace

    from magoo.cli.review import _handle_delivery
    from magoo.report import post as post_mod

    monkeypatch.setattr(
        pipeline,
        "apply_finding_revision",
        lambda _run, fid, *, discussion_id: {
            "applied": True,
            "revision_id": f"rev-{discussion_id}-1",
            "finding_id": fid,
            "priority": "P2",
            "status": "refuted",
            "exit_code": 0,
            "gate_passed": True,
        },
    )

    def fake_execute_post(_run: object, **kw: object) -> dict[str, str]:
        apply_fn = kw["apply_revision_fn"]
        assert callable(apply_fn)
        apply_fn("F1", "t42")
        return {"status": "no_comments", "message": "No comments kept."}

    monkeypatch.setattr(post_mod, "execute_post", fake_execute_post)
    fake_result = SimpleNamespace(
        run_id=folder.id,
        trustworthy=True,
        exit_code=1,
        outcome=SimpleNamespace(findings=[SimpleNamespace(id="F1", status="open", priority="P1")]),
    )
    assert (
        _handle_delivery(
            fake_result, repo_root=repo_with_branch, post_mode="walk", post_mod=post_mod
        )[0]
        == 0
    )
