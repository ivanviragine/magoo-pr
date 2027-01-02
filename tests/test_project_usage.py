"""Review journal statistics and Crossby history integration."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from crossby import api
from tests.conftest import git
from typer.testing import CliRunner

from magoo import store
from magoo.cli.main import app
from magoo.review_events import EventType
from magoo.usage import record_provider_attempt


def _journal(project: Path) -> store.RunFolder:
    run = store.create_run(project)
    store.write_json(
        run.plan,
        {
            "root": str(project),
            "seats": [{"id": "reviewer", "tool": "grok", "model": "composer-2.5", "effort": None}],
        },
    )
    return run


def test_stats_group_worktrees_and_preserve_coverage(
    repo: Path, magoo_home: Path, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    other = tmp_path / "separate"
    git("worktree", "add", "--detach", str(linked), cwd=repo)
    git("clone", str(repo), str(other), cwd=tmp_path)
    first, second, third = (_journal(root) for root in (repo, linked, other))
    for run in (first, second, third):
        log = store.EventLog(run.events, str(run.id))
        log.emit(
            EventType.TURN_FINISHED,
            turn="retry",
            phase="reviewer",
            participant="reviewer",
            status="failed",
            duration_seconds=1.5,
            usage={"input_tokens": 0, "reported_cost_usd": 0},
        )
        log.emit(
            EventType.TURN_FINISHED,
            turn="retry",
            phase="reviewer",
            participant="reviewer",
            status="succeeded",
            duration_seconds=0.5,
            usage={"scope": "session", "input_tokens": 9989},
        )
    duplicate = store.read_events(first.events)[0]
    with first.events.open("a", encoding="utf-8") as handle:
        handle.write(duplicate.model_dump_json() + "\n")
    result = CliRunner().invoke(app, ["stats", "--project", str(linked), "--json"])
    assert result.exit_code == 0, result.output
    [group] = json.loads(result.stdout)["groups"]
    assert group["project"] == str(repo.resolve())
    assert group["attempts"] == 4
    assert group["seconds"] == 4
    assert group["totals"]["input_tokens"] == 0
    assert group["totals"]["output_tokens"] is None
    assert group["reported_attempts"]["input_tokens"] == 2
    assert group["reported_attempts"]["reported_cost_usd"] == 2


def test_stats_use_legacy_naive_start_time_as_utc(repo: Path, magoo_home: Path) -> None:
    run = _journal(repo)
    log = store.EventLog(run.events, str(run.id))
    started = log.emit(EventType.TURN_STARTED, turn="t1")
    finished = log.emit(
        EventType.TURN_FINISHED, turn="t1", participant="reviewer", status="succeeded"
    )
    run.events.write_text(
        started.model_copy(update={"ts": datetime(2026, 12, 1, 23, 59)}).model_dump_json()
        + "\n"
        + finished.model_copy(
            update={"ts": datetime(2026, 12, 2, 0, 1, tzinfo=UTC)}
        ).model_dump_json()
        + "\n"
    )
    result = CliRunner().invoke(
        app, ["stats", "--since", "2026-12-01", "--until", "2026-12-02", "--json"]
    )
    assert result.exit_code == 0, result.output
    [group] = json.loads(result.stdout)["groups"]
    assert group["attempts"] == 1


@pytest.mark.parametrize("quota_probe_fails", [False, True])
def test_recording_shares_attempt_identity_and_failed_usage(
    repo: Path, monkeypatch: pytest.MonkeyPatch, quota_probe_fails: bool
) -> None:
    now = datetime.now(UTC)
    result = api.AskResult(
        status=api.AskStatus.FAILED,
        duration_seconds=0.0,
        usage=api.UsageReport(
            input_tokens=0,
            source="fixture",
            details=api.UsageDetails(requested_model="composer-2.5"),
        ),
        provenance=api.CliProvenance(tool=api.AIToolID.GROK, requested_model="composer-2.5"),
        delivery="prompt",
    )
    target = api.CapacityTarget(tool=api.AIToolID.GROK, model="composer-2.5", working_dir=repo)
    before = api.CapacityPreview(target=target, status="available")

    def failed_probe(*args: object, **kwargs: object) -> None:
        raise OSError("quota probe failed")

    if quota_probe_fails:
        monkeypatch.setattr(api, "preview_capacity", failed_probe)
    for _ in range(2):
        record_provider_attempt(
            attempt_id="magoo:fixture",
            project=repo,
            working_dir=repo,
            phase="reviewer",
            effort=None,
            result=result,
            started_at=now,
            finished_at=now,
            target=target if quota_probe_fails else None,
            before=before if quota_probe_fails else None,
        )
    [row] = api.query_usage_attempts().attempts
    assert row.attempt_id == "magoo:fixture"
    assert row.workflow == "magoo.review.reviewer"
    assert row.outcome == "failed"
    assert row.usage is not None and row.usage.input_tokens == 0
    assert row.usage.details is None
    [enriched] = api.query_usage_attempts(include_details=True).attempts
    assert enriched.usage is not None and enriched.usage.details is not None
    assert enriched.usage.details.requested_model == "composer-2.5"


def test_review_usage_seals_original_and_prices_fields_independently(repo, magoo_home):
    from magoo.review_usage import impact, segments

    run = _journal(repo)
    log = store.EventLog(run.events, str(run.id))

    def turn(key, status, cost, phase="reviewer"):
        log.emit(EventType.TURN_STARTED, attempt_id=key, phase=phase)
        if status is not None:
            log.emit(
                EventType.TURN_FINISHED,
                attempt_id=key,
                status=status,
                phase=phase,
                provenance={"tool": "claude"},
                usage={"reported_cost_usd": cost, "input_tokens": 0},
            )

    turn("one", "failed", 0.38)
    turn("one", "failed", 0.38)
    log.emit(EventType.CONVERSATION_FINISHED, status="failed")
    log.emit(EventType.CONVERSATION_CONTINUED)
    turn("two", "succeeded", None)
    turn("three", "refused", 40)
    turn("four", None, None)
    log.emit(EventType.CONVERSATION_FINISHED, status="done")
    old = segments(run)["usage_summary_v1"]
    assert old["returned"] == 2 and old["uncertain"] == 1 and old["refused"] == 1
    assert old["metrics"]["reported_cost_usd"] == {"reported": 1, "amount": "0.38", "unit": "USD"}
    assert old["metrics"]["input_tokens"]["reported"] == 2
    assert "members" not in old
    turn("later", "succeeded", 0.25, "dig:F1")
    assert segments(run)["usage_summary_v1"] == old
    detail = segments(run, members=True)
    assert len(detail["usage_summary_v1"]["members"]) == 3
    assert detail["follow_up"]["metrics"]["reported_cost_usd"]["amount"] == "0.25"
    receipts = {"reviewers": [{"draft_ids": ["F1"]}, {"claim_ids": ["F1", "F2"]}]}
    assert impact(receipts, [], [], None)["claims"] == 2


def test_insights_reconcile_direct_parent_and_exclude_discussion(repo, magoo_home):
    from magoo.review_usage import evidence, insight_lines

    first = _journal(repo)
    target = dict(
        kind="diff",
        label="diff",
        slug="diff",
        base="main",
        files_changed=100,
        diff_sha256="old",
        material_digest="a",
    )
    store.write_json(first.plan, {"target": target})
    run = _journal(repo)
    log = store.EventLog(run.events, str(run.id))
    for key, status, cost in (("a", "failed", 2), ("b", "succeeded", 4)):
        log.emit(EventType.TURN_STARTED, attempt_id=key, attempt=1 if key == "a" else 2)
        log.emit(
            EventType.TURN_FINISHED,
            attempt_id=key,
            status=status,
            usage={"reported_cost_usd": cost},
        )
    log.emit(EventType.CONVERSATION_FINISHED, status="done")
    log.emit(
        EventType.TURN_FINISHED, attempt_id="c", status="failed", usage={"reported_cost_usd": 10}
    )
    rows = [
        dict(
            id=f"F{i}",
            first_run=1,
            status=status,
            history=[{"run": 1, "status": then}, {"run": 2, "status": status}],
        )
        for i, (then, status) in enumerate(
            [("open", "resolved"), ("resolved", "resolved"), ("open", "open")]
        )
    ]
    rows.extend([rows[0], dict(id="F9", first_run=2, status="open", history=[])])
    data = dict(
        target=dict(target, files_changed=5, material_digest="b"),
        prior=1,
        receipts={},
        held_back=[],
        findings=rows,
    )
    report = evidence(run, data)
    stats = report["insights_v1"]
    assert (
        stats["rechecked"] == 2
        and stats["resolved"] == stats["new_open"] == stats["still_open"] == 1
    )
    assert stats["unsuccessful"]["amount"] == "2" and stats["retries"]["amount"] == "4"
    assert "100 → 5" in insight_lines(stats)[1] and stats["material_changed"]
    assert "members" not in report["usage_summary_v1"]
    data["held_back"] = [{"finding": rows.pop(2)}]
    assert evidence(run, data)["insights_v1"] == stats
    first.plan.unlink()
    assert evidence(run, data)["insights_v1"]["material_changed"] is None


def test_automatic_price_coverage_is_scoped_and_private(tmp_path, monkeypatch):
    for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    start = datetime(2026, 12, 5, tzinfo=UTC)
    root = Path(tmp_path.anchor) / "usage-examples"
    for index, (owner, cost) in enumerate([("magoo", None), ("magoo", 0), ("other", 123)]):
        row = api.UsageAttempt(
            attempt_id=f"private-{index}",
            app=owner,
            workflow="private-workflow",
            tool="codex",
            model="gpt-6.2-sol",
            project=root,
            started_at=start,
            finished_at=start,
            outcome="succeeded",
            usage=api.RunUsage(
                scope="invocation",
                source="test",
                input_tokens=1000000,
                output_tokens=0,
                reported_cost_usd=cost,
            ),
        )
        assert api.record_usage_attempt(row)
    runner = CliRunner()
    args = ["stats", "--insights"]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert "private-" not in result.stdout and "price_url" not in result.stdout
    [group] = json.loads(result.stdout)["groups"]
    assert group["coverage"]["counts"] == dict(provider=1, calculated=1, unknown=0)
    assert group["coverage"]["percentages"]["calculated"] == 50
    assert float(group["cost_sources"]["calculated_api"]) == 2
    assert float(group["cost_sources"]["provider"]) == 0
    assert "API equivalent" in runner.invoke(app, args).output
    filtered = runner.invoke(app, [*args, "--since", "2027-01-01", "--json"])
    assert not json.loads(filtered.stdout)["groups"]
    assert runner.invoke(app, [*args, "--since", "bad"]).exit_code != 0
