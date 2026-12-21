"""Recipe and resolved run-configuration models."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from magoo.method.lenses import LENSES
from magoo.recipes.related import RelatedRepository

Priority = Literal["P0", "P1", "P2", "P3"]
Rigor = Literal["standard", "strict"]
Verbosity = Literal["concise", "standard", "detailed"]
ReleaseContext = Literal["hotfix", "routine", "low-stakes"]
PostMode = Literal["never", "draft", "walk", "auto"]

PRIORITY_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
DEFAULT_RECIPE = "standard"
DEFAULT_TURN_TIMEOUT = 15 * 60.0

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|m|h)?$")
# Run plans, approved routes and resume records use stable seat IDs.
# Only recipe keys, command-line options and presentation use the role names.
ROLE_BY_SEAT = {
    "baseline": "baseline",
    "challenger": "claim_challenger",
    "synthesizer": "reconciler",
    "final-challenge": "final_challenger",
}
SEAT_BY_ROLE = {
    spelling: seat_id
    for seat_id, role in ROLE_BY_SEAT.items()
    for spelling in {role, role.replace("_", "-")}
}
_RESERVED_SEAT_IDS = frozenset(ROLE_BY_SEAT) | frozenset(SEAT_BY_ROLE)


def role_label(seat_id: str) -> str:
    if seat_id == "baseline":
        return "Blind baseline"
    if seat_id in ROLE_BY_SEAT:
        return ROLE_BY_SEAT[seat_id].replace("_", " ").capitalize()
    return seat_id


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentConfig(_Frozen):
    """Execution config for one model in the review pipeline."""

    tool: str | None = None
    model: str | None = None
    effort: str | None = None
    instructions: str | None = None
    skills: tuple[str, ...] = ()
    mcp: tuple[str, ...] = ()
    search_commands: bool = False

    @field_validator("skills", "mcp", mode="before")
    @classmethod
    def _coerce_tuple(cls, value: Any) -> Any:
        if isinstance(value, list):
            return tuple(value)
        return value

    @field_validator("skills")
    @classmethod
    def _unique_skills(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip().rstrip("/") for item in value)
        if any(not item for item in cleaned) or len(set(cleaned)) != len(cleaned):
            raise ValueError("name each skill folder once")
        return cleaned

    @field_validator("mcp")
    @classmethod
    def _unique_mcp(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in value)
        if any(not item for item in cleaned) or len(set(cleaned)) != len(cleaned):
            raise ValueError("name each MCP server once")
        return cleaned


def _lens_slug(value: str) -> str:
    """Return a lens id. Built-in and custom lenses share this shape."""
    slug = value.strip().lower()
    if slug == "all" or not _ID_RE.fullmatch(slug):
        raise ValueError(f"lens {value!r} must be a short slug such as billing")
    return slug


class CustomLens(_Frozen):
    """A checklist in the project library, alongside the nine built-in lenses."""

    id: str
    heading: str
    instructions: str

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        slug = _lens_slug(value)
        if slug in LENSES:
            raise ValueError(
                f"lens {slug!r} is built in. Choose another name, "
                "or replace its checklist on a reviewer."
            )
        return slug

    @field_validator("heading")
    @classmethod
    def _heading(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        if len(text) > 80:
            raise ValueError("must be at most 80 characters")
        return text

    @field_validator("instructions")
    @classmethod
    def _instructions(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        if len(text) > 4000:
            raise ValueError("must be at most 4000 characters")
        return text


class Reviewer(AgentConfig):
    """One parallel reviewer with its assigned review lenses."""

    id: str = "reviewer"
    lenses: tuple[str, ...] | Literal["all"] = "all"
    lens_instructions: dict[str, str] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value) or value in _RESERVED_SEAT_IDS:
            raise ValueError(
                f"reviewer id {value!r} must match [a-z0-9][a-z0-9_-]{{0,31}} and not be reserved"
            )
        return value

    @field_validator("lenses", mode="before")
    @classmethod
    def _validate_lenses(cls, value: Any) -> Any:
        if value == "all":
            return "all"
        if isinstance(value, list | tuple):
            items = tuple(dict.fromkeys(_lens_slug(str(item)) for item in value))
            if not items:
                raise ValueError("lenses must be 'all' or a non-empty list of lens slugs")
            return items
        raise ValueError("lenses must be 'all' or a list of lens slugs")

    @field_validator("lens_instructions", mode="before")
    @classmethod
    def _validate_lens_instructions(cls, value: Any) -> Any:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("lens_instructions must map a lens slug to its checklist")
        cleaned: dict[str, str] = {}
        for key, text in value.items():
            slug = _lens_slug(str(key))
            body = str(text).strip()
            if body:
                cleaned[slug] = body
        return cleaned

    @model_validator(mode="after")
    def _instructions_match_assignment(self) -> Reviewer:
        assigned = set(self.resolved_lenses())
        extra = [slug for slug in self.lens_instructions if slug not in assigned]
        if extra:
            raise ValueError(
                "lens instructions cover " + ", ".join(extra) + ", which this seat is not assigned"
            )
        return self

    def resolved_lenses(self) -> tuple[str, ...]:
        return LENSES if self.lenses == "all" else self.lenses


class ClaimChallenger(AgentConfig):
    """Stage 2 claim challenger."""

    rigor: Rigor = "standard"


class ReportingPolicy(_Frozen):
    """Post-validation reporting filters applied deterministically in Python."""

    min_priority: Priority = "P2"
    confidence: int = Field(default=70, ge=0, le=100)
    max_findings: int = Field(default=0, ge=0)
    verbosity: Verbosity = "standard"
    max_comments: int = Field(default=10, ge=1)

    @property
    def reported_priorities(self) -> list[str]:
        cutoff = PRIORITY_ORDER[self.min_priority]
        return [p for p, rank in PRIORITY_ORDER.items() if rank <= cutoff]


class Recipe(_Frozen):
    """A reusable review recipe: seats, lenses, providers, timeout, and reporting policy."""

    name: str = "custom"
    description: str = ""
    baseline: AgentConfig | None = Field(default_factory=AgentConfig)
    reviewers: tuple[Reviewer, ...] = Field(
        default_factory=lambda: (Reviewer(id="reviewer", lenses="all"),),
        min_length=1,
    )
    claim_challenger: ClaimChallenger = Field(
        default_factory=ClaimChallenger,
        validation_alias=AliasChoices("claim_challenger", "challenger"),
    )
    reconciler: AgentConfig | None = Field(
        default=None, validation_alias=AliasChoices("reconciler", "synthesizer")
    )
    final_challenger: AgentConfig | None = Field(
        default=None, validation_alias=AliasChoices("final_challenger", "final_challenge")
    )
    combine_challenge_and_classify: bool = False
    providers: tuple[str, ...] | None = None
    require_baseline_isolation: bool = False
    turn_timeout: float = DEFAULT_TURN_TIMEOUT
    reporting: ReportingPolicy = Field(default_factory=ReportingPolicy)

    @field_validator("providers", mode="before")
    @classmethod
    def _lowercase_providers(cls, value: Any) -> Any:
        if isinstance(value, list | tuple):
            return tuple(str(item).strip().lower() for item in value)
        return value

    @field_validator("turn_timeout", mode="before")
    @classmethod
    def _parse_duration(cls, value: Any) -> Any:
        if isinstance(value, str):
            match = _DURATION_RE.fullmatch(value.strip())
            if not match:
                raise ValueError("turn_timeout must look like 90s, 15m, or 1h")
            scale = {"s": 1.0, "m": 60.0, "h": 3600.0}[match[2] or "s"]
            return float(match[1]) * scale
        return value

    @field_validator("turn_timeout")
    @classmethod
    def _bounded_timeout(cls, value: float) -> float:
        if not 0 < value <= 6 * 3600:
            raise ValueError("turn_timeout must be between 1s and 6h")
        return value

    @model_validator(mode="after")
    def _coherent(self) -> Recipe:
        ids = [reviewer.id for reviewer in self.reviewers]
        if len(set(ids)) != len(ids):
            raise ValueError("reviewer ids must be unique")
        if self.combine_challenge_and_classify and self.baseline is not None:
            raise ValueError(
                "combine_challenge_and_classify requires baseline: null "
                "(reconciliation needs Stage 3)"
            )
        return self

    def effective_reconciler(self) -> AgentConfig:
        """Who runs Stage 3 Reconcile & Classify when not combined with Stage 2."""
        if self.reconciler is not None:
            return self.reconciler
        return AgentConfig(
            tool=self.claim_challenger.tool,
            model=self.claim_challenger.model,
            effort=self.claim_challenger.effort,
            search_commands=self.claim_challenger.search_commands,
        )

    def effective_final_challenger(self) -> AgentConfig:
        """Resolve a dedicated Phase 9 seat or inherit claim challenge settings."""
        inherited = self.claim_challenger.model_dump(exclude={"rigor"})
        if self.final_challenger is not None:
            overrides = self.final_challenger.model_dump(exclude_unset=True)
            if overrides.get("tool") and overrides["tool"] != self.claim_challenger.tool:
                inherited["model"] = None
            inherited.update(overrides)
        return AgentConfig.model_validate(inherited)


class LoadedRecipe(_Frozen):
    """A loaded recipe plus provenance of where it came from."""

    name: str
    source: str
    path: Path | None
    text: str
    recipe: Recipe


class ResolutionAudit(BaseModel):
    """Inspectable trust and provenance record for one resolved configuration."""

    trusted_revision: str = ""
    trusted_source: str = ""
    project_config: str | None = None
    selected_recipe: str = DEFAULT_RECIPE
    recipe_source: str = "built-in recipe"
    settings: dict[str, str] = Field(default_factory=dict)
    model_sources: dict[str, str] = Field(default_factory=dict)
    provider_overrides: dict[str, tuple[str, ...] | None] = Field(default_factory=dict)
    context_sources: list[str] = Field(default_factory=list)


class ResolvedRunConfig(BaseModel):
    """Everything resolved and authorized for a single review run."""

    model_config = ConfigDict(extra="forbid")

    recipe: Recipe
    library: tuple[CustomLens, ...] = ()
    recipe_name: str = DEFAULT_RECIPE
    recipe_source: str = "built-in recipe"
    auto_turn_timeout: bool = False
    instruction: list[str] = Field(default_factory=list)
    weight: list[str] = Field(default_factory=list)
    scoped_lenses: list[str] = Field(default_factory=list)
    capacity_candidates: tuple[str, ...] = ()
    context: list[str] = Field(default_factory=list)
    extra_repos: list[RelatedRepository] = Field(default_factory=list)
    release_context: ReleaseContext | None = None
    require_baseline_isolation: bool = False
    post: PostMode = "draft"
    keep_worktree: bool = False
    audit: ResolutionAudit = Field(default_factory=ResolutionAudit, exclude=True)

    @model_validator(mode="after")
    def _known_lenses(self) -> ResolvedRunConfig:
        known = set(LENSES) | {lens.id for lens in self.library}
        weight = list(dict.fromkeys(self.weight))
        scoped = list(dict.fromkeys(self.scoped_lenses))
        for values in (weight, scoped):
            unknown = [value for value in values if value not in known]
            if unknown:
                choices = ", ".join([*LENSES, *(lens.id for lens in self.library)])
                raise ValueError(f"Unknown lens(es): {', '.join(unknown)}. Choose from: {choices}")
        if weight != self.weight or scoped != self.scoped_lenses:
            return self.model_copy(update={"weight": weight, "scoped_lenses": scoped})
        return self

    def summary_rows(self) -> list[tuple[str, str]]:
        """Compact key/value summary for headers and explain."""
        rep = self.recipe.reporting
        rows = [
            ("recipe", f"{self.recipe_name} · {self.recipe_source}"),
            (
                "blind baseline",
                (
                    f"{self.recipe.baseline.tool or 'auto'}"
                    + (f" ({self.recipe.baseline.model})" if self.recipe.baseline.model else "")
                )
                if self.recipe.baseline is not None
                else "off (single witness)",
            ),
            (
                "reviewers",
                ", ".join(f"{r.id}:{r.tool or 'auto'}" for r in self.recipe.reviewers),
            ),
            (
                "claim challenger",
                f"{self.recipe.claim_challenger.tool or 'auto'} "
                f"· rigor {self.recipe.claim_challenger.rigor}",
            ),
            ("report", f"≥{rep.min_priority} · confidence ≥{rep.confidence}"),
        ]
        if rep.max_findings:
            rows.append(("max findings", str(rep.max_findings)))
        if self.scoped_lenses:
            rows.append(("scoped lenses", ", ".join(self.scoped_lenses)))
        if self.weight:
            rows.append(("weighted", ", ".join(self.weight)))
        if self.recipe.providers is not None:
            rows.append(("providers", ", ".join(self.recipe.providers)))
        if self.require_baseline_isolation:
            rows.append(("baseline isolation", "required"))
        return rows
