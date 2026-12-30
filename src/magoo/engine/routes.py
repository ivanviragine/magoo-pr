"""Provider route resolution — which companies a seat's prompts reach.

Detect companies where possible while leaving custom models and routes usable.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from crossby import api
from crossby.api import AIToolID

from magoo.engine.catalog import CURSOR_COMPOSER_MODELS


class RouteError(RuntimeError):
    """The companies on a seat's route cannot be determined."""


@dataclass(frozen=True, slots=True)
class Route:
    family: str | None
    companies: tuple[str, ...]
    source: str


_FAMILIES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"claude|^(opus|sonnet|haiku|fable|mythos)\b"), "anthropic"),
    (re.compile(r"gpt|codex|^o\d|chatgpt"), "openai"),
    (re.compile(r"gemini|gemma"), "google"),
    (re.compile(r"grok"), "xai"),
    (re.compile(r"deepseek"), "deepseek"),
    (re.compile(r"mistral|codestral|devstral"), "mistral"),
    (re.compile(r"llama|^muse-(?:ember|spark|wonder)\b"), "meta"),
    (re.compile(r"qwen"), "alibaba"),
    (re.compile(r"kimi|moonshot"), "moonshot"),
    (re.compile(r"glm"), "zhipu"),
)

_GATEWAY_COMPANY = {
    AIToolID.CURSOR: "cursor",
    AIToolID.COPILOT: "github",
    AIToolID.OPENCODE: "opencode",
}

_OPENCODE_PROVIDERS = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "google",
    "xai": "xai",
    "opencode": "opencode",
    "github-copilot": "github",
    "openrouter": "openrouter",
    "amazon-bedrock": "amazon",
    "azure": "microsoft",
    "google-vertex": "google",
    "google-vertex-anthropic": "google",
    "mistral": "mistral",
    "deepseek": "deepseek",
    "groq": "groq",
}

COMPANY_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "google": "Google",
    "xai": "xAI",
    "github": "GitHub",
    "cursor": "Cursor",
    "opencode": "OpenCode",
    "amazon": "Amazon",
    "microsoft": "Microsoft",
    "openrouter": "OpenRouter",
}


def display(company: str) -> str:
    return COMPANY_NAMES.get(company, company.capitalize())


def family_of(model: str | None) -> str | None:
    """Return the company behind a model name, or ``None`` if unrecognized."""
    if not model:
        return None
    name = model.strip().lower().rsplit("/", 1)[-1]
    if name in CURSOR_COMPOSER_MODELS:
        return "cursor"
    for pattern, family in _FAMILIES:
        if pattern.search(name):
            return family
    return None


def _ordered(*companies: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(companies))


def _json_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RouteError(f"cannot read {path} to determine the route: {exc}") from None
    block = data.get("env") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in block.items()} if isinstance(block, dict) else {}


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() not in {"0", "false", "no", ""}


def _claude(model: str | None, env: Mapping[str, str], home: Path, project: Path | None) -> Route:
    settings: dict[str, str] = {}
    paths = [home / ".claude" / "settings.json"]
    if project is not None:
        folder = project / ".claude"
        paths.extend([folder / "settings.json", folder / "settings.local.json"])
        if folder.is_symlink() or any(path.is_symlink() for path in paths[1:]):
            raise RouteError("Claude workspace settings cannot be verified through a symlink")
    for path in paths:
        settings.update(_json_env(path))
    merged = {**settings, **env}
    source = "Claude Code settings and environment"
    family = family_of(model)
    if model is not None and family not in {None, "anthropic"}:
        raise RouteError(f"Claude Code serves Claude models; `{model}` looks like another family")
    clouds = [
        cloud
        for variable, cloud in (
            ("CLAUDE_CODE_USE_BEDROCK", "amazon"),
            ("CLAUDE_CODE_USE_VERTEX", "google"),
            ("CLAUDE_CODE_USE_FOUNDRY", "microsoft"),
        )
        if _truthy(merged.get(variable))
    ]
    base = merged.get("ANTHROPIC_BASE_URL", "").strip()
    if base:
        host = urlparse(base).hostname or ""
        if host != "api.anthropic.com" and not host.endswith(".anthropic.com"):
            raise RouteError(
                f"ANTHROPIC_BASE_URL sends Claude Code through {host or base}, "
                "a gateway whose company is not known"
            )
    return Route("anthropic", _ordered(*clouds, "anthropic"), source)


def _codex(model: str | None, env: Mapping[str, str], home: Path) -> Route:
    config_home = Path(env.get("CODEX_HOME") or home / ".codex")
    path = config_home / "config.toml"
    config: dict[str, Any] = {}
    if path.is_file():
        try:
            config = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RouteError(f"cannot read {path} to determine the route: {exc}") from None
    provider = str(config.get("model_provider") or "openai")
    if provider != "openai":
        raise RouteError(f'{path} sets model_provider = "{provider}", whose company is not known')
    for where, base in (
        ("OPENAI_BASE_URL", (env.get("OPENAI_BASE_URL") or "").strip()),
        (f"openai_base_url in {path}", str(config.get("openai_base_url") or "").strip()),
    ):
        host = urlparse(base).hostname or ""
        if base and host != "api.openai.com" and not host.endswith(".openai.com"):
            raise RouteError(
                f"{where} sends Codex through {host or base}, a gateway whose company is not known"
            )
    family = family_of(model)
    if model is not None and family not in {None, "openai"}:
        raise RouteError(f"Codex serves OpenAI models; `{model}` looks like another family")
    return Route("openai", ("openai",), str(path) if path.is_file() else "Codex defaults")


def _antigravity(model: str | None) -> Route:
    family = family_of(model) if model else "google"
    if family is None:
        raise RouteError(f"cannot tell which company's model `{model}` is")
    return Route(family, _ordered("google", family), "Antigravity serves models through Google")


def _gateway(tool: AIToolID, model: str | None) -> Route:
    own = _GATEWAY_COMPANY[tool]
    if not model:
        if tool is AIToolID.OPENCODE:
            raise RouteError("OpenCode requires an explicit provider/model for route verification")
        return Route(own, (own,), f"{tool.value} default model")
    companies = [own]
    if tool is AIToolID.OPENCODE:
        provider, _, _name = model.partition("/")
        if not _name:
            raise RouteError(f"an OpenCode model is `provider/model`; got `{model}`")
        if provider not in _OPENCODE_PROVIDERS:
            raise RouteError(f"OpenCode provider `{provider}` is a company Magoo cannot name")
        companies.append(_OPENCODE_PROVIDERS[provider])
    family = family_of(model)
    if family is None:
        raise RouteError(f"cannot tell which company's model `{model}` is")
    return Route(family, _ordered(*companies, family), f"{tool.value} gateway and model name")


def detect(
    tool: AIToolID,
    model: str | None,
    *,
    project: Path | None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Route:
    """Route discovery informs the user without deciding which tool may run."""
    try:
        return route(tool, model, project=project, env=env, home=home)
    except (RouteError, ValueError):
        return Route(None, (), "unknown")


def route(
    tool: AIToolID,
    model: str | None,
    *,
    project: Path | None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Route:
    """Resolve every company ``tool`` sends prompts through, or raise :class:`RouteError`."""
    environment = os.environ if env is None else env
    user_home = home or Path.home()
    if tool is AIToolID.CLAUDE:
        return _claude(model, environment, user_home, project)
    if tool is AIToolID.CODEX:
        return _codex(model, environment, user_home)
    if tool is AIToolID.GROK:
        # A seat with its own workspace has no project configuration at planning time.
        try:
            resolved = api.route(
                tool,
                model,
                project=project if project is not None else Path(os.devnull).absolute(),
                env=environment,
                home=user_home,
            )
        except api.RouteError as exc:
            raise RouteError(str(exc)) from exc
        return Route(resolved.family, resolved.companies, resolved.source)
    if tool in {AIToolID.ANTIGRAVITY_CLI, AIToolID.ANTIGRAVITY}:
        return _antigravity(model)
    if tool in _GATEWAY_COMPANY:
        return _gateway(tool, model)
    raise RouteError(f"no known route for {tool.value}")
