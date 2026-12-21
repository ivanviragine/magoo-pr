"""Personal tool, model and effort selections for the bundled recipes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

from crossby.api import AIToolID, EffortLevel
from pydantic import BaseModel, ConfigDict, Field, field_validator

from magoo import store
from magoo.recipes.models import SEAT_BY_ROLE, AgentConfig, Recipe

SeatType = TypeVar("SeatType", bound=AgentConfig)


class BackendChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: AIToolID
    model: str | None = None
    effort: EffortLevel | None = None

    def label(self) -> str:
        effort = self.effort.value if self.effort else "default effort"
        return f"{self.tool.value} / {self.model or 'Magoo profile default model'} / {effort}"


class StarterDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seats: dict[str, BackendChoice]
    providers: tuple[str, ...] = Field(min_length=1)

    @field_validator("seats")
    @classmethod
    def _stable_ids(cls, seats: dict[str, BackendChoice]) -> dict[str, BackendChoice]:
        return stable_seat_ids(seats)


Choice = TypeVar("Choice")


def stable_seat_ids(seats: dict[str, Choice]) -> dict[str, Choice]:
    """Accept recipe roles and legacy names without changing persisted setup IDs."""
    normalized: dict[str, Choice] = {}
    for name, choice in seats.items():
        seat_id = SEAT_BY_ROLE.get(name, name)
        if seat_id in normalized:
            raise ValueError(f"Duplicate settings for {name!r}")
        normalized[seat_id] = choice
    return normalized


def path(home: Path) -> Path:
    return home / "starter-defaults.json"


def read(home: Path) -> dict[str, Any]:
    settings = path(home)
    if not settings.is_file():
        return {}
    data = store.read_json(settings)
    if not isinstance(data, dict):
        raise ValueError(f"{settings} must contain an object keyed by recipe name.")
    return data


def seats_for(recipe: Recipe) -> dict[str, AgentConfig]:
    return {
        "baseline": recipe.baseline or AgentConfig(),
        **{reviewer.id: reviewer for reviewer in recipe.reviewers},
        "challenger": recipe.claim_challenger,
        "synthesizer": recipe.effective_reconciler(),
        "final-challenge": recipe.effective_final_challenger(),
    }


def apply(recipe: Recipe, defaults: StarterDefaults) -> Recipe:
    if defaults.seats.keys() != seats_for(recipe).keys():
        raise ValueError(
            "Saved seats differ from the built-in recipe. Run magoo setup --review-defaults."
        )

    def configured(seat_id: str, original: SeatType) -> SeatType:
        choice = defaults.seats[seat_id]
        return original.model_copy(update=choice.model_dump(mode="json"))

    return recipe.model_copy(
        update={
            "baseline": configured("baseline", recipe.baseline or AgentConfig()),
            "reviewers": tuple(configured(seat.id, seat) for seat in recipe.reviewers),
            "claim_challenger": configured("challenger", recipe.claim_challenger),
            "reconciler": configured("synthesizer", recipe.effective_reconciler()),
            "final_challenger": configured("final-challenge", recipe.effective_final_challenger()),
            "providers": defaults.providers,
        }
    )
