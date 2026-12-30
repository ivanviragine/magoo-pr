"""Native interactive sessions for Ask Magoo."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Any

from crossby import api
from crossby.ai_tools import AbstractAITool
from pydantic import BaseModel, ConfigDict

from magoo import store
from magoo.git.repo import run_git
from magoo.ui.pull_requests import LivePullRequest

TOOLS = ("claude", "codex")


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    page: str = ""
    tab: str = ""
    selected: str = ""
    runs: list[str] = []
    pr: str = ""
    changes: str = ""
    branch: str = ""
    folder: str = ""
    omit: list[str] = []


def checkouts(root: Path) -> dict[Path, str]:
    """Git's NUL-terminated porcelain format preserves spaces and non-ASCII paths."""
    entries = run_git("worktree", "list", "--porcelain", "-z", cwd=root).stdout
    folders = {root: ""}
    for entry in entries.split("\0\0"):
        rows = entry.split("\0")
        folder = Path(rows[0].removeprefix("worktree "))
        if rows[0] and folder.is_dir() and "bare" not in rows:
            folders[folder.resolve()] = next(
                (
                    line.removeprefix("branch refs/heads/")
                    for line in rows
                    if line.startswith("branch refs/heads/")
                ),
                "",
            )
    return folders


def page_context(root: Path, page: Page, live: dict[str, LivePullRequest]) -> dict[str, Any]:
    folders = checkouts(root)
    pr = page.pr
    branch = page.branch
    if page.runs:
        run = store.find_run(root, page.runs[0])
        target = store.read_json(run.plan).get("target", {})
        if pull := target.get("pull_request"):
            host = pull.get("hostname", "github.com")
            pr = f"https://{host}/{pull['base_nwo']}/pull/{pull['number']}"
        elif target.get("kind") == "branch":
            branch = target["label"]
    status = live.get(pr.lower())
    if pr:
        branch = status.get("own_branch", "") if status else ""
    matches = [path for path, name in folders.items() if branch and branch == name]
    folder = root if page.changes or len(matches) != 1 else matches[0]
    if page.folder:
        folder = Path(page.folder).resolve()
        if folder not in folders:
            raise ValueError("That checkout is no longer available.")
    fields = context(root, folder, runs=page.runs, pr=pr, changes=page.changes)
    for key in ("page", "tab", "selected"):
        if value := getattr(page, key):
            fields[key] = value
    if page.runs and pr:
        sha = fields.get(f"run {run.id} reviewed SHA")
        head = status.get("head") if status else None
        fields["PR moved"] = ("yes" if head != sha else "no") if sha and head else "unknown"
    return {
        "folder": str(folder),
        "folders": list(map(str, folders)),
        "fields": {k: v for k, v in fields.items() if k not in page.omit},
    }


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
