"""The capacity pilot uses existing provider and plan approval boundaries."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from crossby import api
from tests.test_routes_and_plan import fake_preflight
from typer.testing import CliRunner

from magoo import store
from magoo.cli.main import app
from magoo.engine.capacity import CAPACITY_MODEL_SOURCE
from magoo.engine.plan import PlanError, PlanSeat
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


def test_check_pins_only_the_reviewer_and_rejects_a_changed_choice(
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
    assert store.was_shown(repo_with_branch, plan["plan_id"])

    remaining["composer-2.5"] = 65
    second = runner.invoke(app, ["check", *args])
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["plan_id"] == plan["plan_id"]

    rejected = runner.invoke(app, args)
    assert rejected.exit_code == 2, rejected.output
    assert "magoo check" in rejected.output
    remaining["composer-2.5"] = 0
    invalidated = runner.invoke(app, [*args, "--plan", plan["plan_id"]])
    assert invalidated.exit_code == 2, invalidated.output
    assert "Plan changed" in invalidated.output


def test_stale_reviewer_capacity_stops_before_any_turn(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event_log = store.EventLog(tmp_path / "events.jsonl", "1")
    monkeypatch.setattr(
        api,
        "preview_capacity",
        lambda targets: [api.CapacityPreview(target=targets[0], status="stale")],
    )

    def inference(*_args: object, **_kwargs: object) -> None:
        pytest.fail("An invalidated reviewer must not contact the provider")

    runner = TurnRunner(log=event_log, ask_fn=inference, cancel=threading.Event(), turn_timeout=30)
    seat = PlanSeat(
        id="reviewer",
        stage="reviewer",
        tool="grok",
        model="composer-2.5",
        companies=["xai"],
        model_source=CAPACITY_MODEL_SOURCE,
    )
    with pytest.raises(PlanError, match="capacity changed"):
        runner.run_turn(
            seat=seat,
            phase="reviewer",
            prompt="Review",
            workspace=SimpleNamespace(path=repo),
            model_cls=ReviewerOutput,
        )
    assert store.read_events(event_log.path) == []
