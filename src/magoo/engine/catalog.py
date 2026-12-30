"""Crossby tool/model catalog discovery (lazy-loaded to keep CLI startup fast)."""

from __future__ import annotations

import json
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Any

CURSOR_COMPOSER_MODELS = frozenset({"composer-2.5", "composer-2.5-fast"})

_DEFAULT_PREFERENCE: tuple[str, ...] = (
    "claude",
    "codex",
    "antigravity-cli",
    "cursor",
    "grok",
    "copilot",
    "opencode",
)


def model_supports_effort(tool: str | None, model: str | None) -> bool:
    """Whether the model can use the tool's ordinary effort setting."""
    if tool == "grok" and not model:
        return False
    return not tool or not model or bool(model_efforts(tool, model))


@lru_cache(maxsize=512)
def model_efforts(tool: str, model: str) -> tuple[str, ...]:
    """Prefer known model capabilities and let the tool check unlisted aliases."""
    from crossby import api
    from crossby.ai_tools import AbstractAITool
    from crossby.data import get_models_for_tool

    tool_id = api.AIToolID(tool)
    levels = api.model_efforts(tool_id, model)
    if levels or model in get_models_for_tool(tool):
        return tuple(e.value for e in levels)
    caps = AbstractAITool.for_metadata(tool_id).capabilities()
    return tuple(e.value for e in caps.supported_efforts) if caps.supports_effort else ()


def tools() -> list[dict[str, Any]]:
    """Every headless tool supported by Crossby, with install status, models, and efforts."""
    from crossby.ai_tools import AbstractAITool
    from crossby.api import AIToolID

    from magoo.engine import routes

    found: list[dict[str, Any]] = []
    for tool in AIToolID:
        try:
            adapter = AbstractAITool.get(tool)
            caps = adapter.capabilities()
            if not caps.supports_headless:
                continue
            efforts = [effort.value for effort in caps.supported_efforts]
            if not caps.supports_effort:
                efforts = []
            models = []
            if caps.supports_model_flag:
                for model in adapter.get_models():
                    choices = list(model_efforts(tool.value, model.id))
                    family = routes.family_of(model.id)
                    if tool is AIToolID.GROK:
                        try:
                            family = routes.route(tool, model.id, project=None).family
                        except routes.RouteError:
                            family = None
                    models.append(
                        {
                            "id": model.id,
                            "tier": model.tier.value if model.tier else None,
                            "family": family,
                            "takes_effort": bool(choices),
                            "efforts": choices,
                        }
                    )
            found.append(
                {
                    "id": tool.value,
                    "name": caps.display_name,
                    "installed": shutil.which(caps.binary) is not None,
                    "models": models,
                    "takes_model": bool(caps.supports_model_flag),
                    "effort_requires_model": tool is AIToolID.GROK,
                    "efforts": efforts,
                }
            )
        except Exception:
            continue
    return found


def default_tool() -> str:
    """Return the first installed headless Crossby tool in preference order, else ``claude``."""
    available = installed_tools()
    return str(available[0]["id"]) if available else "claude"


def installed_tools() -> list[dict[str, Any]]:
    preferred = {name: index for index, name in enumerate(_DEFAULT_PREFERENCE)}
    return sorted(
        (item for item in tools() if item["installed"]),
        key=lambda item: preferred.get(item["id"], len(preferred)),
    )


def skills(root: Path) -> list[str]:
    """Skill folders inside ``root`` containing a ``SKILL.md``."""
    found: set[str] = set()
    for pattern in ("skills/*", "*/skills/*", ".claude/skills/*", ".agents/skills/*"):
        for path in root.glob(f"{pattern}/SKILL.md"):
            found.add(path.parent.relative_to(root).as_posix())
    return sorted(found)


def mcp(root: Path) -> list[str]:
    """Names of MCP servers defined in the project's ``.mcp.json``."""
    try:
        declared = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return sorted(declared) if isinstance(declared, dict) else []
