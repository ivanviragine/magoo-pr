"""Personal tool, model and effort selections for the bundled recipes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

from crossby.api import AIToolID, EffortLevel
from pydantic import BaseModel, ConfigDict, Field

from magoo import store
from magoo.recipes.models import Recipe, Seat

SeatType = TypeVar("SeatType", bound=Seat)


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
    providers: tuple[str, ...] | None = Field(default=None, exclude=True)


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


def seats_for(recipe: Recipe) -> dict[str, Seat]:
    return {
        "baseline": recipe.baseline or Seat(),
        **{reviewer.id: reviewer for reviewer in recipe.reviewers},
        "challenger": recipe.challenger,
        "synthesizer": recipe.effective_synthesizer(),
        "final-challenge": recipe.effective_final_challenge(),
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
            "baseline": configured("baseline", recipe.baseline or Seat()),
            "reviewers": tuple(configured(seat.id, seat) for seat in recipe.reviewers),
            "challenger": configured("challenger", recipe.challenger),
            "synthesizer": configured("synthesizer", recipe.effective_synthesizer()),
            "final_challenge": configured("final-challenge", recipe.effective_final_challenge()),
        }
    )
