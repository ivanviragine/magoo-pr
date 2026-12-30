"""Native interactive sessions for Ask Magoo."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path

from crossby import api
from crossby.ai_tools import AbstractAITool

from magoo import store
from magoo.git.repo import run_git

TOOLS = ("claude", "codex")


def context(
    root: Path, folder: Path, *, runs: list[str], pr: str = "", changes: str = ""
) -> dict[str, str]:
    """Pointers to the checkout and review artifacts, including interrupted runs."""
    branch = run_git(
        "symbolic-ref", "--short", "-q", "HEAD", cwd=folder, check=False
    ).stdout.strip()
    dirty = run_git("status", "--porcelain", cwd=folder).stdout
    fields = {
        "repository": str(root),
        "folder": str(folder),
        "branch": branch or "detached HEAD",
        "changes": "uncommitted" if dirty else "clean",
    }
    if changes:
        fields["scope"] = changes
    if pr:
        fields["PR"] = pr
    for ref in runs:
        run = store.find_run(root, ref)
        target = store.read_json(run.plan).get("target", {})
        label = f"run {run.id}"
        fields[label] = run.read_state().get("status", "unknown")
        fields[f"{label} artifacts"] = str(run.path)
        pull = target.get("pull_request") or {}
        if pull:
            fields[f"{label} PR"] = f"{pull['base_nwo']}#{pull['number']}"
        revision = pull.get("reviewed_head_sha") or target.get("checkout_revision")
        if revision:
            fields[f"{label} reviewed SHA"] = revision
    return fields


def command(
    fields: dict[str, str],
    *,
    tool: str,
    model: str = "",
    effort: str = "",
    question: str | None = None,
) -> list[str]:
    """Use native permissions and pass context independently of the first user message."""
    if tool not in TOOLS:
        raise ValueError("Ask Magoo opens Claude or Codex. Choose --tool claude or --tool codex.")
    adapter = AbstractAITool.get(api.AIToolID(tool))
    skill = (
        resources.files("magoo.skill").joinpath("magoo-ask/SKILL.md").read_text(encoding="utf-8")
    )
    return adapter.build_launch_command(
        # Set cwd on the process. Passing a linked checkout here overrides Codex sandbox defaults.
        model=model.strip() or None,
        effort=api.EffortLevel(effort) if effort else None,
        initial_message=question or None,
        instructions=skill + "\n\nCurrent context\n" + json.dumps(fields, ensure_ascii=False),
    )
