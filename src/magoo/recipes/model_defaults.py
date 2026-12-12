"""Magoo-owned model defaults for review profiles."""

from __future__ import annotations

_DEFAULT_MODELS = {
    "claude": "claude-sonnet-5.5",
    "codex": "gpt-6.2-sol",
    "antigravity-cli": "gemini-4-carbon",
    "cursor": "composer-2.5",
    "copilot": "gpt-6.2-sol",
}

_PROFILE_MODELS = {
    "deep": {"claude": "claude-opus-5.5"},
    "paranoid": {"claude": "claude-opus-5.5", "codex": "gpt-6.3-astra"},
}


def default_model(recipe: str, tool: str) -> str | None:
    """Return a concrete catalog ID; custom recipes use the standard defaults."""
    from crossby.ai_tools import AbstractAITool
    from crossby.data import get_models_for_tool

    if tool == "grok":
        models = [entry.id for entry in AbstractAITool.get(tool).get_models()]
        return "grok-4.7" if "grok-4.7" in models else next(iter(models), None)
    model = _PROFILE_MODELS.get(recipe, {}).get(tool) or _DEFAULT_MODELS.get(tool)
    return model if model and model in get_models_for_tool(tool) else None


def default_model_effort(tool: str, model: str, effort: str | None) -> str | None:
    """Retain an inherited effort if the selected model and tool can use it."""
    if not effort:
        return None

    from crossby.api import AIToolID

    from magoo.engine.catalog import model_efforts

    try:
        tool_id = AIToolID(tool)
    except ValueError:
        # Preflight reports unknown tools with the seat ID.
        return effort
    return effort if effort in model_efforts(tool_id.value, model) else None
