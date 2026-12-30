"""The capacity pilot uses existing provider and plan approval boundaries."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from crossby import api
from tests.test_routes_and_plan import fake_preflight
from typer.testing import CliRunner

from magoo import store
from magoo.cli.main import app
from magoo.engine.capacity import CAPACITY_MODEL_SOURCE
from magoo.engine.plan import PlanSeat
from magoo.engine.runner import TurnRunner
from magoo.method.schemas import ReviewerOutput


def _preview(target: api.CapacityTarget, remaining: float) -> api.CapacityPreview:
    window = api.CapacityWindow(
        reading=api.QuotaWindow(name="Included", period="weekly"),
        pool_key="test",
        window_id="weekly",
        remaining_percent=remaining,
        account_verified=True,
        stable_pool=True,
        can_measure_account_delta=True,
    )
    return api.CapacityPreview(
        target=target,
        status="available",
        source="fixture quota",
        observed_at=datetime.now(UTC),
        windows=(window,),
        limiting_window=window,
    )


def test_check_selects_the_reviewer_again_at_launch(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = tmp_path / "quick.yml"
    recipe.write_text(
        """
providers: [xai]
baseline: {tool: grok, model: composer-2.5}
reviewers: [{id: reviewer, tool: grok, model: composer-2.5}]
challenger: {tool: grok, model: composer-2.5}
""".lstrip(),
        encoding="utf-8",
    )
    calls: list[str] = []
    remaining = {"composer-2.5": 70.0, "grok-4.7": 50.0, "gemini-4-neon": 10.0}

    def read(targets: tuple[api.CapacityTarget, ...]) -> list[api.CapacityPreview]:
        (target,) = targets
        assert target.working_dir != repo_with_branch
        calls.append(target.model)
        return [_preview(target, remaining[target.model])]

    def inference(*_args: object, **_kwargs: object) -> None:
        pytest.fail("A preview or invalidated approval must not start inference")

    monkeypatch.setattr(api, "preview_capacity", read)
    monkeypatch.setattr(api, "preflight", fake_preflight)
    monkeypatch.setattr(api, "ask", inference)
    runner = CliRunner()
    args = [
        "branch",
        "feature",
        "-C",
        str(repo_with_branch),
        "-r",
        str(recipe),
        "--capacity-candidate",
        "grok:composer-2.5",
        "--capacity-candidate",
        "antigravity-cli:gemini-4-neon",
        "--capacity-candidate",
        "grok:grok-4.7",
        "--post",
        "never",
        "--json",
    ]
    first = runner.invoke(app, ["check", *args])
    assert first.exit_code == 0, first.output
    plan = json.loads(first.stdout)
    assert calls == ["composer-2.5", "gemini-4-neon", "grok-4.7"]
    assert plan["capacity_options"][1]["eligible"] is True
    seats = {seat["id"]: seat for seat in plan["seats"]}
    assert seats["reviewer"]["model_source"] == CAPACITY_MODEL_SOURCE
    assert seats["baseline"]["model_source"] != CAPACITY_MODEL_SOURCE
    assert "--capacity-candidate" in plan["run_command"]
    assert store.previous_preview(repo_with_branch, plan["plan_id"])["seats"] == plan["seats"]

    remaining["composer-2.5"] = 65
    second = runner.invoke(app, ["check", *args])
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["plan_id"] == plan["plan_id"]

    selected = []

    def capture(*, plan, **_kwargs):
        selected.append(plan.seat("reviewer").model)
        raise RuntimeError("reached launch")

    monkeypatch.setattr("magoo.engine.pipeline.prepare_run", capture)
    direct = runner.invoke(app, args)
    assert "reached launch" in direct.output
    assert selected == ["composer-2.5"]
    selected.clear()
    remaining["composer-2.5"] = 0
    refreshed = runner.invoke(app, [*args, "--plan", plan["plan_id"]])
    assert "reached launch" in refreshed.output
    assert "Refreshed plan" in refreshed.output
    assert selected == ["grok-4.7"]


@pytest.mark.parametrize("known", [False, True])
def test_missing_capacity_uses_working_reviewer(
    repo_with_branch: Path, magoo_home: Path, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    def read(targets: tuple[api.CapacityTarget, ...]) -> list[api.CapacityPreview]:
        (target,) = targets
        if target.model == "gpt-6.2-sol":
            return [_preview(target, 0)]
        if target.model == "private/model":
            raise OSError("offline")
        return [_preview(target, 50)] if known else []

    monkeypatch.setattr(api, "preview_capacity", read)
    monkeypatch.setattr(api, "preflight", fake_preflight)
    monkeypatch.setattr("magoo.engine.catalog.default_tool", lambda: "claude")
    args = [
        "check",
        "branch",
        "feature",
        "-C",
        str(repo_with_branch),
        "-r",
        "quick",
        "--capacity-candidate",
        "invalid:missing",
        "--json",
    ]
    runner = CliRunner()
    failure = runner.invoke(app, args)
    assert failure.exit_code == 2, failure.output
    assert "No configured reviewer passed preflight" in failure.output
    result = runner.invoke(
        app,
        [
            *args,
            "--capacity-candidate",
            "codex:gpt-6.2-sol",
            "--capacity-candidate",
            "opencode:private/model",
            "--capacity-candidate",
            "claude:opus",
        ],
    )
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    assert not plan["capacity_options"][0]["eligible"]
    assert plan["capacity_options"][2]["reason"] == "No quota reading (OSError)."
    assert plan["capacity_options"][2].get("fallback", False) is not known
    reviewer = next(seat for seat in plan["seats"] if seat["id"] == "reviewer")
    assert reviewer["model"] == ("opus" if known else "private/model")


def test_stale_reviewer_capacity_still_runs_after_route_change(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_pipeline_and_receipts import _ok_result, _reviewer_payload

    from magoo.engine import routes
    from magoo.method.lenses import LENSES
    from magoo.review_events import EventType

    event_log = store.EventLog(tmp_path / "events.jsonl", "1")
    monkeypatch.setattr(
        api,
        "preview_capacity",
        lambda targets: [api.CapacityPreview(target=targets[0], status="stale")],
    )

    route = iter(
        [
            routes.Route("openai", ("openai",), "first"),
            routes.Route("openai", ("microsoft", "openai"), "second"),
        ]
    )
    monkeypatch.setattr(routes, "detect", lambda *a, **kw: next(route))
    attempts = []
    progress: list[str] = []
    updates = []

    def inference(request: api.AskRequest, **_kwargs: object) -> api.AskResult:
        attempts.append(request.backend)
        payload = {} if len(attempts) == 1 else _reviewer_payload(list(LENSES))
        return _ok_result(request, payload)

    runner = TurnRunner(
        log=event_log,
        ask_fn=inference,
        cancel=threading.Event(),
        turn_timeout=30,
        on_progress=progress.append,
        on_seat=updates.append,
    )
    seat = PlanSeat(
        id="reviewer",
        stage="reviewer",
        tool="codex",
        model="gpt-6.2-sol",
        companies=["openai"],
        model_source=CAPACITY_MODEL_SOURCE,
    )
    result = runner.run_turn(
        seat=seat,
        phase="reviewer",
        prompt="Review",
        workspace=api.ProjectWorkspace(path=repo),
        model_cls=ReviewerOutput,
    )
    assert result.parsed is not None
    assert result.family == "openai"
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert any("quota uncertain" in line for line in progress)
    assert any("changed from openai to microsoft, openai" in line for line in progress)
    assert updates[-1].state == "passed"
    assert "microsoft, openai" in updates[-1].detail
    assert seat.companies == ["openai"]
    starts = [e for e in store.read_events(event_log.path) if e.type == EventType.TURN_STARTED]
    assert [e.data["companies"] for e in starts] == [["openai"], ["microsoft", "openai"]]
