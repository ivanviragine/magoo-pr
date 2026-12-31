"""Read-only browser projections of the approved plan, live turns and local usage."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from statistics import median
from time import monotonic
from typing import Any

from magoo import store
from magoo.engine.plan import Plan, PlanSeat
from magoo.engine.receipts import RunReceipts
from magoo.engine.runner import SeatUpdate
from magoo.report.badges import reviewer_tone
from magoo.review_events import ConversationEvent, EventType
from magoo.usage import finished_attempts, recorded_usage


def plan_seats(plan: Plan) -> list[PlanSeat]:
    seats = list(plan.seats)
    if plan.requires_full_phases and not any(s.stage == "final-challenge" for s in seats):
        challenger = next((s for s in seats if s.id == "challenger"), None)
        if challenger:
            seats.append(challenger.model_copy(update={"stage": "final-challenge"}))
    return seats


def _method(plan: Plan) -> tuple[Any, ...]:
    return (
        plan.target.kind,
        plan.prior is not None,
        plan.challenger_rigor,
        [(s.stage, s.tool, s.model, s.effort, s.lenses) for s in plan_seats(plan)],
    )


def _sample(run: store.RunFolder, plan: Plan) -> tuple[float, float | None] | None:
    if run.read_state().get("status") != "done":
        return None
    old = Plan.model_validate(store.read_json(run.plan))
    small, large = sorted((old.target.files_changed, plan.target.files_changed))
    if large > max(1, 2 * small) or _method(old) != _method(plan):
        return None
    # Never count later discussions, or time spent waiting for a user to resume.
    events = []
    for event in store.read_events(run.events):
        if event.type == EventType.CONVERSATION_CONTINUED:
            return None
        events.append(event)
        if event.type == EventType.CONVERSATION_FINISHED:
            break
    if (
        not events
        or events[0].type != EventType.CONVERSATION_STARTED
        or events[-1].type != EventType.CONVERSATION_FINISHED
        or events[-1].data.get("status") != "done"
    ):
        return None
    elapsed = (events[-1].ts - events[0].ts).total_seconds()
    if elapsed <= 0:
        return None

    def identity(event: ConversationEvent) -> str:
        return str(event.data.get("attempt_id") or event.data.get("turn") or "")

    starts = Counter(identity(e) for e in events if e.type == EventType.TURN_STARTED)
    finished = list(finished_attempts(events))
    # An unreported or incomplete charge is never a zero-dollar observation.
    if (
        len(finished) < len(plan_seats(plan))
        or "" in starts
        or starts != Counter(map(identity, finished))
    ):
        return elapsed, None
    total = 0.0
    for event in finished:
        charge = recorded_usage(event).get("reported_cost_usd")
        if charge is None:
            return elapsed, None
        total += charge
    return elapsed, total if isfinite(total) else None


def estimate(root: Path, plan: Plan) -> dict[str, Any]:
    """Medians of comparable completed reviews. Never used in a gate or plan hash."""
    times: list[float] = []
    costs: list[float] = []
    try:
        ids = store.run_ids(root)
    except (ValueError, OSError, store.StoreError):
        ids = []
    for number in reversed(ids[-40:]):
        try:
            sample = _sample(store.RunFolder(root, number), plan)
        except (ValueError, TypeError, OSError, OverflowError, store.StoreError):
            continue
        if sample:
            elapsed, cost = sample
            times.append(elapsed)
            if cost is not None:
                costs.append(cost)
        if len(times) == 10:
            break
    return {
        "seconds": median(times) if times else None,
        "samples": len(times),
        "usd": median(costs) if costs else None,
        "cost_samples": len(costs),
        "sessions": len(plan_seats(plan)),
        "max_sessions": plan.max_sessions,
        "timeout": plan.turn_timeout,
    }


@dataclass
class Step:
    phase: str
    seat: PlanSeat | None = None
    state: str = "waiting"
    attempt: int = 0
    detail: str = ""
    started: float | None = None
    ended: float | None = None

    def mark(self, state: str, detail: str = "") -> None:
        self.state = state
        self.detail = detail
        if state in {"running", "retrying"}:
            if self.started is None:
                self.started = monotonic()
        elif self.ended is None:
            self.ended = monotonic()

    def view(self, now: float) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "id": self.seat.id if self.seat else self.phase,
            "tone": reviewer_tone(self.seat.id) if self.seat else None,
            "state": self.state,
            "attempt": self.attempt,
            "detail": self.detail,
            "seconds": int((self.ended or now) - self.started)
            if self.started is not None
            else None,
            "tool": self.seat.tool if self.seat else None,
            "model": self.seat.model if self.seat else None,
            "effort": self.seat.effort if self.seat else None,
            "lenses": self.seat.lenses if self.seat else [],
        }


class Execution:
    """One tab's planned stages and live progress, serialized by the workspace lock."""

    def __init__(self, plan: Plan):
        self.started: float | None = None
        self.ended: float | None = None
        self.recipe = plan.recipe
        self.setup = Step("snapshot")
        self.seats = {(s.stage, s.id): Step(s.stage, s) for s in plan_seats(plan)}
        self.report = Step("reporting")

    def start(self) -> None:
        self.started = monotonic()
        self.setup.mark("running")

    def update(self, event: SeatUpdate) -> None:
        phase = "challenger" if event.phase == "quick_challenge" else event.phase
        step = self.seats.get((phase, event.seat))
        if not step:
            return
        if self.setup.state == "running":
            self.setup.mark("passed")
        step.attempt = event.attempt
        step.mark(event.state, event.detail)
        if all(s.state in {"passed", "reused"} for s in self.seats.values()):
            self.report.mark("running")

    def finish(self, status: str, message: str, receipts: RunReceipts | None) -> None:
        terminal = "stopped" if status == "stopped" else "failed"
        if receipts and status != "stopped":
            checks = {
                "baseline": receipts.baseline,
                "challenger": receipts.challenger,
                "synthesizer": receipts.reconciler,
                "final-challenge": receipts.final_challenge,
            }
            reviewers = {r.seat_id: r for r in receipts.reviewers}
            for (phase, name), step in self.seats.items():
                receipt = reviewers.get(name) if phase == "reviewer" else checks.get(phase)
                if receipt and receipt.status == "failed" and step.state != "waiting":
                    step.mark("failed", receipt.error or step.detail or message)
        for step in [self.setup, *self.seats.values()]:
            if step.state in {"running", "retrying"}:
                step.mark("passed" if status == "done" else terminal, message)
            elif step.state == "waiting":
                step.mark("skipped")
        if status == "done":
            self.report.mark("passed")
        elif self.setup.state == "passed" and not any(
            s.state in {"failed", "stopped"} for s in self.seats.values()
        ):
            self.report.mark(terminal, message)
        else:
            self.report.mark("skipped")
        self.ended = monotonic()

    def view(self) -> dict[str, Any]:
        now = self.ended or monotonic()
        return {
            "recipe": self.recipe,
            "seconds": int(now - self.started) if self.started is not None else None,
            "steps": [s.view(now) for s in [self.setup, *self.seats.values(), self.report]],
        }
