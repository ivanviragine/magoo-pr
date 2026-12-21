"""Form view of a recipe, and the YAML that view saves."""

from __future__ import annotations

from typing import Any, Literal

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from magoo.method.lenses import LENS_DEFINITIONS, LENSES
from magoo.recipes.loader import RecipeError, parse_recipe
from magoo.recipes.models import AgentConfig, Recipe

COMPANIES: tuple[tuple[str, str], ...] = (
    ("anthropic", "Anthropic"),
    ("openai", "OpenAI"),
    ("google", "Google"),
    ("amazon", "Amazon"),
    ("microsoft", "Microsoft"),
    ("github", "GitHub"),
    ("cursor", "Cursor"),
    ("xai", "xAI"),
)

LENS_LABELS: dict[str, str] = {
    "correctness": "Correctness",
    "error-handling": "Error handling",
    "concurrency": "Concurrency",
    "security": "Security",
    "data-contracts": "Data and contracts",
    "interfaces": "Interfaces",
    "performance": "Performance",
    "tests": "Tests",
    "config-rollout": "Config and rollout",
}


def lens_choices() -> list[dict[str, str]]:
    """Lens ids, short labels, and built-in checklists for the recipe form."""
    return [
        {
            "id": slug,
            "label": LENS_LABELS[slug],
            "instructions": LENS_DEFINITIONS[slug][1].strip(),
        }
        for slug in LENSES
    ]


def company_choices() -> list[dict[str, str]]:
    """Provider companies the recipe form can allow."""
    return [{"id": slug, "label": label} for slug, label in COMPANIES]


class _FormModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentForm(_FormModel):
    """One seat as the form edits it. Blank strings mean "leave unset"."""

    tool: str = ""
    model: str = ""
    effort: str = ""
    instructions: str = ""
    skills: list[str] = Field(default_factory=list)
    mcp: list[str] = Field(default_factory=list)
    search_commands: bool = False


class ReviewerForm(AgentForm):
    id: str = "reviewer"
    lenses: Literal["all"] | list[str] = "all"
    lens_instructions: dict[str, str] = Field(default_factory=dict)


class ClaimChallengerForm(AgentForm):
    rigor: Literal["standard", "strict"] = "standard"


class ReportingForm(_FormModel):
    min_priority: Literal["P0", "P1", "P2", "P3"] = "P2"
    confidence: int = Field(default=70, ge=0, le=100)
    max_findings: int = Field(default=0, ge=0)
    verbosity: Literal["concise", "standard", "detailed"] = "standard"
    max_comments: int = Field(default=10, ge=1)


class RecipeForm(_FormModel):
    description: str = ""
    providers: list[str] | None = None
    baseline: AgentForm | None = None
    reviewers: list[ReviewerForm] = Field(min_length=1)
    claim_challenger: ClaimChallengerForm = Field(
        default_factory=ClaimChallengerForm,
        validation_alias=AliasChoices("claim_challenger", "challenger"),
    )
    reconciler: AgentForm | None = Field(
        default=None, validation_alias=AliasChoices("reconciler", "synthesizer")
    )
    final_challenger: AgentForm | None = Field(
        default=None, validation_alias=AliasChoices("final_challenger", "final_challenge")
    )
    combine_challenge_and_classify: bool = False
    require_baseline_isolation: bool = False
    turn_timeout: str = "15m"
    reporting: ReportingForm = Field(default_factory=ReportingForm)


def format_timeout(seconds: float) -> str:
    """Render a timeout the way recipe files usually write it."""
    whole = int(seconds)
    if seconds == whole and whole % 3600 == 0 and whole:
        return f"{whole // 3600}h"
    if seconds == whole and whole % 60 == 0 and whole:
        return f"{whole // 60}m"
    if seconds == whole:
        return f"{whole}s"
    return f"{seconds:g}s"


def recipe_form(recipe: Recipe) -> dict[str, Any]:
    """JSON the recipe form fills in from a validated recipe."""
    return {
        "description": recipe.description,
        "providers": None if recipe.providers is None else list(recipe.providers),
        "baseline": None if recipe.baseline is None else _seat_form(recipe.baseline),
        "reviewers": [_reviewer_form(reviewer) for reviewer in recipe.reviewers],
        "claim_challenger": {
            **_seat_form(recipe.claim_challenger),
            "rigor": recipe.claim_challenger.rigor,
        },
        "reconciler": None if recipe.reconciler is None else _seat_form(recipe.reconciler),
        "final_challenger": (
            None
            if recipe.final_challenger is None
            else _seat_form(recipe.final_challenger, inherit=True)
        ),
        "combine_challenge_and_classify": recipe.combine_challenge_and_classify,
        "require_baseline_isolation": recipe.require_baseline_isolation,
        "turn_timeout": format_timeout(recipe.turn_timeout),
        "reporting": {
            "min_priority": recipe.reporting.min_priority,
            "confidence": recipe.reporting.confidence,
            "max_findings": recipe.reporting.max_findings,
            "verbosity": recipe.reporting.verbosity,
            "max_comments": recipe.reporting.max_comments,
        },
    }


def dump_recipe_form(data: dict[str, Any], *, name: str) -> str:
    """Validate a form document and return the recipe YAML it saves."""
    try:
        form = RecipeForm.model_validate(data)
    except ValidationError as exc:
        raise RecipeError(_validation_message(exc)) from exc
    text = yaml.safe_dump(_document(form, name=name), sort_keys=False, allow_unicode=True)
    parse_recipe(text, name=name)
    return text if text.endswith("\n") else f"{text}\n"


def _seat_form(seat: AgentConfig, *, inherit: bool = False) -> dict[str, Any]:
    values = {
        "tool": seat.tool or "",
        "model": seat.model or "",
        "effort": seat.effort or "",
        "instructions": seat.instructions or "",
        "skills": list(seat.skills),
        "mcp": list(seat.mcp),
        "search_commands": seat.search_commands,
    }
    if inherit:
        return {key: value for key, value in values.items() if key in seat.model_fields_set}
    return values


def _reviewer_form(seat: Any) -> dict[str, Any]:
    lenses: str | list[str] = "all" if seat.lenses == "all" else list(seat.lenses)
    return {
        **_seat_form(seat),
        "id": seat.id,
        "lenses": lenses,
        "lens_instructions": dict(seat.lens_instructions),
    }


def _document(form: RecipeForm, *, name: str) -> dict[str, Any]:
    document: dict[str, Any] = {"name": name, "description": form.description.strip()}
    if form.providers is not None:
        providers = [item.strip().lower() for item in form.providers if item.strip()]
        if not providers:
            raise RecipeError("Choose at least one company, or allow any company.")
        document["providers"] = providers
    document["baseline"] = None if form.baseline is None else _seat_document(form.baseline)
    document["reviewers"] = [_reviewer_document(reviewer) for reviewer in form.reviewers]
    claim_challenger = _seat_document(form.claim_challenger)
    claim_challenger["rigor"] = form.claim_challenger.rigor
    document["claim_challenger"] = claim_challenger
    if form.reconciler is not None:
        document["reconciler"] = _seat_document(form.reconciler)
    if form.final_challenger is not None:
        document["final_challenger"] = _seat_document(form.final_challenger, inherit=True)
    if form.combine_challenge_and_classify:
        document["combine_challenge_and_classify"] = True
    if form.require_baseline_isolation:
        document["require_baseline_isolation"] = True
    document["turn_timeout"] = form.turn_timeout.strip() or "15m"
    reporting: dict[str, Any] = {
        "min_priority": form.reporting.min_priority,
        "confidence": form.reporting.confidence,
        "max_findings": form.reporting.max_findings,
        "verbosity": form.reporting.verbosity,
    }
    if form.reporting.max_comments != 10:
        reporting["max_comments"] = form.reporting.max_comments
    document["reporting"] = reporting
    return document


def _seat_document(seat: AgentForm, *, inherit: bool = False) -> dict[str, Any]:
    values = {
        "tool": seat.tool.strip() or None,
        "model": seat.model.strip() or None,
        "effort": seat.effort.strip() or None,
        "instructions": seat.instructions.strip() or None,
        "skills": _names(seat.skills),
        "mcp": _names(seat.mcp),
        "search_commands": seat.search_commands,
    }
    if inherit:
        # Omitted fields inherit. Explicit empty resources, false and null clear a setting.
        return {key: value for key, value in values.items() if key in seat.model_fields_set}
    return {key: value for key, value in values.items() if value}


def _reviewer_document(seat: ReviewerForm) -> dict[str, Any]:
    lenses = seat.lenses
    if isinstance(lenses, list) and not [item for item in lenses if item.strip()]:
        raise RecipeError(f"Choose at least one lens for reviewer `{seat.id}`, or use all nine.")
    data = {"id": seat.id.strip(), **_seat_document(seat)}
    chosen = "all" if lenses == "all" else [item.strip() for item in lenses if item.strip()]
    data["lenses"] = chosen
    assigned = set(LENSES) if chosen == "all" else set(chosen)
    custom = {
        slug: text.strip()
        for slug, text in seat.lens_instructions.items()
        if slug in assigned and text.strip()
    }
    if custom:
        data["lens_instructions"] = custom
    return data


def _names(values: list[str]) -> list[str]:
    return [item.strip() for item in values if item.strip()]


def _validation_message(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"]) or "recipe"
        lines.append(f"{field}: {error['msg']}")
    return "; ".join(lines)
