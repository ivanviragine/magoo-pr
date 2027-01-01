"""Interactive and agent-assisted setup for the built-in review recipes."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypeAlias

from crossby import api
from crossby.ai_tools import AbstractAITool
from crossby.api import AIToolID, EffortLevel
from crossby.ui import prompts
from pydantic import BaseModel, ConfigDict, TypeAdapter

from magoo import store
from magoo.engine import catalog, routes
from magoo.engine.plan import READ_ONLY
from magoo.recipes import loader, model_defaults, starter_defaults
from magoo.recipes.models import Recipe, Seat
from magoo.recipes.starter_defaults import BackendChoice, StarterDefaults
from magoo.ui.console import console

_MODEL_LISTS = {
    "cursor": (("--list-models",), re.compile(r"^([\w.-]+)\s+-\s+", re.M)),
    "opencode": (("models", "--pure"), re.compile(r"^([\w.-]+/[\w./:-]+)$", re.M)),
}
_EFFORT_LEVELS = tuple(EffortLevel)

Selections: TypeAlias = dict[str, dict[str, BackendChoice | None]]


class RecipeProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seats: dict[str, BackendChoice | None]
    providers: tuple[str, ...] = ()


_PROPOSALS = TypeAdapter(dict[str, RecipeProposal])


def _available_tools(scratch: Path) -> list[dict[str, Any]]:
    available = []
    for tool in catalog.installed_tools():
        ids = [model["id"] for model in tool["models"]]
        # Crossby already supplies Grok Build's account model list.
        discovered = tool["id"] == "grok" and bool(ids)
        if tool["id"] in _MODEL_LISTS:
            args, pattern = _MODEL_LISTS[tool["id"]]
            binary = AbstractAITool.get(tool["id"]).capabilities().binary
            try:
                result = subprocess.run(
                    (binary, *args),
                    cwd=scratch,
                    env={**os.environ, "NO_COLOR": "1"},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=8,
                    check=False,
                )
                live = pattern.findall(result.stdout) if result.returncode == 0 else []
                if live:
                    ids = live
                    discovered = True
            except (OSError, subprocess.TimeoutExpired):
                pass
        available.append({**tool, "model_ids": list(dict.fromkeys(ids)), "discovered": discovered})
    return available


class _Setup:
    def __init__(self, scratch: Path, user: dict[str, Any], tools: list[dict[str, Any]]) -> None:
        self.scratch = scratch
        self.user = user
        self.tools = {tool["id"]: tool for tool in tools}
        self.checked: dict[tuple[BackendChoice, bool], tuple[routes.Route | None, str]] = {}

    def check(self, choice: BackendChoice, baseline: bool) -> tuple[routes.Route | None, str]:
        key = (choice, baseline and choice.tool is AIToolID.CLAUDE)
        if key not in self.checked:
            self.checked[key] = self._probe(*key)
        return self.checked[key]

    def _probe(self, choice: BackendChoice, baseline: bool) -> tuple[routes.Route | None, str]:
        if choice.tool.value not in self.tools:
            return None, f"{choice.tool.value} is not installed."
        if not self.tools[choice.tool.value]["takes_model"] or not choice.model:
            return None, f"Choose a tool and an explicit model for {choice.tool.value}."
        try:
            route = routes.detect(choice.tool, choice.model, project=None)
            report = api.preflight(
                api.AskRequest(
                    backend=api.CliBackend(
                        tool=choice.tool, model=choice.model, effort=choice.effort
                    ),
                    prompt="preflight",
                    workspace=api.ProjectWorkspace(path=self.scratch),
                    require_blocked=READ_ONLY,
                    allow_skills=not baseline,
                    timeout_seconds=30,
                )
            )
        except (api.AskError, ValueError) as exc:
            return None, str(exc)
        if report.unmet:
            names = ", ".join(item.channel.value for item in report.unmet)
            return None, f"{choice.tool.value} cannot enforce required restrictions: {names}."
        return route, ""

    def efforts(self, tool: AIToolID, model: str | None, baseline: bool) -> list[EffortLevel]:
        if not catalog.model_supports_effort(tool.value, model):
            return []
        supported = self.tools[tool.value]["efforts"]
        return [
            effort
            for effort in _EFFORT_LEVELS
            if effort.value in supported
            and self.check(BackendChoice(tool=tool, model=model, effort=effort), baseline)[0]
        ]

    def recommend(self, name: str, recipe: Recipe) -> dict[str, BackendChoice | None]:
        proposed: dict[str, BackendChoice | None] = {}
        families: set[str] = set()
        for seat_id, original in starter_defaults.seats_for(recipe).items():
            preferred_tool = original.tool or self.user.get("tool")
            preferred_model = original.model or self.user.get("model")
            ordered = sorted(self.tools, key=lambda tool: tool != preferred_tool)
            fallback = None
            for tool in ordered:
                candidate = self._recommend_tool(
                    name,
                    original,
                    tool,
                    preferred_model if tool == preferred_tool else None,
                    baseline=seat_id == "baseline",
                )
                if candidate is None:
                    continue
                route, _ = self.check(candidate, seat_id == "baseline")
                assert route is not None
                if (
                    tool == preferred_tool
                    or name not in {"deep", "paranoid"}
                    or len(families) >= 3
                    or route.family not in families
                ):
                    fallback = candidate
                    if route.family:
                        families.add(route.family)
                    break
                if fallback is None:
                    fallback = candidate
            proposed[seat_id] = fallback
        return proposed

    def _recommend_tool(
        self, name: str, original: Seat, tool: str, preferred_model: str | None, *, baseline: bool
    ) -> BackendChoice | None:
        info = self.tools[tool]
        if not info["takes_model"]:
            return None
        model_ids = info["model_ids"]
        candidates: list[str] = []
        user_model = self.user.get("model") if self.user.get("tool") == tool else None
        if isinstance(user_model, str) and user_model:
            candidates.append(user_model)
        if preferred_model and (original.tool == tool or preferred_model in model_ids):
            candidates.append(preferred_model)
        default = model_defaults.default_model(name, tool)
        if default and (not info["discovered"] or default in model_ids):
            candidates.append(default)
        known = [model for model in model_ids if routes.family_of(model)]
        candidates.extend(known or model_ids)
        for model in dict.fromkeys(candidates):
            allowed_efforts: list[EffortLevel | None] = []
            desired = original.effort or self.user.get("effort")
            if (
                isinstance(desired, str)
                and desired in info["efforts"]
                and catalog.model_supports_effort(tool, model)
            ):
                allowed_efforts.append(EffortLevel(desired))
            allowed_efforts.append(None)
            for effort in allowed_efforts:
                candidate = BackendChoice(tool=AIToolID(tool), model=model, effort=effort)
                if self.check(candidate, baseline)[0] is not None:
                    return candidate
        return None

    def edit(
        self, name: str, seat: str, current: BackendChoice | None, *, baseline: bool
    ) -> BackendChoice | None:
        tools = list(self.tools)
        selected = current.tool.value if current else ""
        label = f"{name} / {seat}"
        index = prompts.select(
            f"AI tool for {label}",
            [self.tools[tool]["name"] for tool in tools],
            default=tools.index(selected) if selected in tools else 0,
        )
        tool = AIToolID(tools[index])
        info = self.tools[tool.value]
        model = None
        if info["takes_model"]:
            ids = info["model_ids"]
            existing_id = current.model if current and current.tool == tool else None
            suggested = existing_id or model_defaults.default_model(name, tool.value)
            if existing_id and existing_id not in ids:
                ids = [existing_id, *ids]
            model_options = [*ids, "Enter a model ID"]
            index = prompts.select(
                f"Model for {label}",
                model_options,
                default=model_options.index(suggested) if suggested in model_options else 0,
            )
            if index == len(model_options) - 1:
                model = prompts.input_prompt("Model ID", default=suggested or "").strip() or None
            else:
                model = model_options[index]
        effort = None
        available = self.efforts(tool, model, baseline)
        if available:
            existing_effort = (
                current.effort
                if current and current.tool == tool and current.model == model
                else None
            )
            efforts = [None, *available]
            index = prompts.select(
                f"Effort for {label}",
                ["Model default effort", *[level.value for level in available]],
                default=efforts.index(existing_effort) if existing_effort in efforts else 0,
            )
            effort = efforts[index]
        choice = BackendChoice(tool=tool, model=model, effort=effort)
        route, error = self.check(choice, baseline)
        if route is None:
            console.warn(error)
            return None
        return choice

    def assess(self, recipes: Selections) -> tuple[dict[str, RecipeProposal], dict[str, str]]:
        proposed = {}
        errors = {}
        for name, choices in recipes.items():
            companies: set[str] = set()
            resolved = choices.copy()
            for seat, choice in choices.items():
                if choice is None:
                    errors[f"{name}/{seat}"] = (
                        "Choose a compatible tool and model, or install a supported AI CLI."
                    )
                    continue
                if choice.model is None:
                    model = model_defaults.default_model(name, choice.tool.value)
                    if model:
                        effort = model_defaults.default_model_effort(
                            choice.tool.value, model, choice.effort
                        )
                        choice = BackendChoice(
                            tool=choice.tool,
                            model=model,
                            effort=EffortLevel(effort) if effort else None,
                        )
                        resolved[seat] = choice
                route, error = self.check(choice, seat == "baseline")
                if route is None:
                    errors[f"{name}/{seat}"] = error
                    continue
                companies.update(route.companies or ("unknown",))
            proposed[name] = RecipeProposal(seats=resolved, providers=tuple(sorted(companies)))
        return proposed, errors


def _render_proposal(proposals: dict[str, RecipeProposal], errors: dict[str, str]) -> None:
    console.rule("Built-in review defaults")
    for name, proposal in proposals.items():
        providers = ", ".join(routes.display(company) for company in proposal.providers)
        console.info(f"{name} · providers {providers or 'unresolved'}")
        labels: dict[str, list[str]] = {}
        for seat, choice in proposal.seats.items():
            if error := errors.get(f"{name}/{seat}"):
                console.warn(f"{seat} · {error}")
            elif choice is not None:
                labels.setdefault(choice.label(), []).append(seat)
        for label, group in labels.items():
            console.detail(f"{', '.join(group)} · {label}")


def _read_proposal(path: Path, recipes: dict[str, Recipe]) -> dict[str, RecipeProposal]:
    provided = _PROPOSALS.validate_python(store.read_json(path))
    if provided.keys() != recipes.keys():
        names = ", ".join(recipes)
        raise ValueError(f"Include all bundled recipes in the defaults file ({names}).")
    for name, recipe in recipes.items():
        if provided[name].seats.keys() != starter_defaults.seats_for(recipe).keys():
            raise ValueError(f"Seats in `{name}` must match the built-in recipe.")
    return provided


def _save(home: Path, proposals: dict[str, RecipeProposal]) -> Path:
    defaults = {
        name: StarterDefaults.model_validate(proposal.model_dump()).model_dump(mode="json")
        for name, proposal in proposals.items()
    }
    output = starter_defaults.path(home)
    store.write_json(output, defaults)
    return output


def configure(
    *,
    preview: bool = False,
    defaults_file: Path | None = None,
    interactive: bool = True,
    prerequisites: dict[str, Any] | None = None,
) -> Path | None:
    home = loader.magoo_home()
    saved = starter_defaults.read(home)
    user = loader.load_user_config(user_home=home)
    with TemporaryDirectory(prefix="magoo-setup-") as scratch_name:
        scratch = Path(scratch_name)
        tools = _available_tools(scratch)
        if not tools and not preview and defaults_file is None:
            console.warn("Install a supported AI CLI, then run magoo setup --review-defaults.")
            return None
        setup = _Setup(scratch, user, tools)
        starters = loader.starters()
        recipes = {
            name: loader.parse_recipe(starters[name], name=name) for name in loader.starter_names()
        }
        if defaults_file is not None:
            supplied = _read_proposal(defaults_file, recipes)
            proposals, errors = setup.assess({name: data.seats for name, data in supplied.items()})
            if preview:
                _print_json(tools, proposals, errors, saved, prerequisites)
                return None
            if errors:
                _render_proposal(proposals, errors)
                raise ValueError("Resolve the incompatible seats before saving review defaults.")
            _render_proposal(proposals, errors)
            return _save(home, proposals)

        recommended = {name: setup.recommend(name, recipe) for name, recipe in recipes.items()}
        selected = {name: seats.copy() for name, seats in recommended.items()}
        for name, value in saved.items():
            if name in selected:
                known = StarterDefaults.model_validate(value)
                selected[name].update(
                    {sid: known.seats[sid] for sid in selected[name] if sid in known.seats}
                )
        if preview:
            proposals, errors = setup.assess(selected)
            _print_json(tools, proposals, errors, saved, prerequisites)
            return None

        console.info("Installed AI tools · " + ", ".join(tool["name"] for tool in tools))
        console.detail("Model choices come from the CLI's model list or the Crossby catalog.")
        while True:
            proposals, errors = setup.assess(selected)
            _render_proposal(proposals, errors)
            if not interactive:
                console.hint("Use magoo setup in a terminal or magoo setup --preview for JSON.")
                return None
            actions = [
                "Edit a recipe seat",
                "Use one tool for a recipe",
                "Use detected recommendations",
                "Skip saving",
            ]
            if not errors:
                actions.insert(0, "Save review defaults")
            action = actions[prompts.select("Configure built-in review recipes", actions)]
            if action == "Save review defaults":
                return _save(home, proposals)
            if action == "Skip saving":
                return None
            if action == "Use detected recommendations":
                selected = {name: seats.copy() for name, seats in recommended.items()}
                continue
            names = list(selected)
            name = names[prompts.select("Recipe to edit", names)]
            seats = selected[name]
            if action == "Use one tool for a recipe":
                choice = setup.edit(name, "all seats", seats.get("baseline"), baseline=True)
                if choice is not None:
                    selected[name] = dict.fromkeys(seats, choice)
                continue
            seat_ids = list(seats)
            seat = seat_ids[prompts.select("Seat to edit", seat_ids)]
            choice = setup.edit(name, seat, seats[seat], baseline=seat == "baseline")
            if choice is not None:
                seats[seat] = choice


def _print_json(
    tools: list[dict[str, Any]],
    proposals: dict[str, RecipeProposal],
    errors: dict[str, str],
    saved: dict[str, Any],
    prerequisites: dict[str, Any] | None,
) -> None:
    result = {
        "prerequisites": prerequisites,
        "configured_recipes": [name for name in proposals if name in saved],
        "tools": [
            {key: tool[key] for key in ("id", "name", "model_ids", "efforts", "discovered")}
            for tool in tools
        ],
        "defaults": {
            name: proposal.model_dump(mode="json") for name, proposal in proposals.items()
        },
        "errors": errors,
    }
    console.raw(json.dumps(result, ensure_ascii=False, indent=2))
