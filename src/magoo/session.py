"""Native interactive sessions for Ask Magoo."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from contextlib import ExitStack, suppress
from importlib import resources
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Any

from crossby import api
from crossby.ai_tools import AbstractAITool
from pydantic import BaseModel, ConfigDict

from magoo import store
from magoo.git.repo import run_git
from magoo.targets.pr import GhError, _remote_identity, normalize_pr_reference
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
        if folder.resolve().is_relative_to((store.home() / "projects").resolve()):
            # Magoo can replace an unfinished review's checkout on resume.
            try:
                if store.read_json(folder.parent / "state.json").get("status") != "done":
                    continue
            except store.StoreError:
                continue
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


def can_load_pull_requests(root: Path) -> bool:
    """Whether gh has an account for the host of a remote. That covers GitHub Enterprise."""
    gh = shutil.which("gh")
    if gh is None:
        return False
    remotes = run_git("remote", "-v", cwd=root).stdout.splitlines()
    hosts = {repo[0] for line in remotes if (repo := _remote_identity(line.split()[1]))}
    # This reads local settings only. The output is the token, so keep only the exit code.
    return any(
        subprocess.run(
            [gh, "auth", "token", f"--hostname={host}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
        for host in sorted(hosts)
    )


def page_context(root: Path, page: Page, live: dict[str, LivePullRequest]) -> dict[str, Any]:
    folders = checkouts(root)
    pr = page.pr
    branch = page.branch
    reviewed_pr = ""
    if page.runs:
        run = store.find_run(root, page.runs[0])
        target = store.read_json(run.plan).get("target", {})
        if pull := target.get("pull_request"):
            host = pull.get("hostname", "github.com")
            reviewed_pr = f"https://{host}/{pull['base_nwo']}/pull/{pull['number']}"
            if not branch and not page.changes:
                pr = pr or reviewed_pr
        elif target.get("kind") == "branch" and not pr:
            branch = branch or target["label"]
    status = None
    if pr:
        candidates = []
        for line in run_git("remote", "-v", cwd=root).stdout.splitlines():
            if line.endswith("(fetch)") and (repo := _remote_identity(line.split()[1])):
                candidates.append(f"https://{repo[0]}/{repo[1]}/pull/")
        with suppress(GhError):
            pr = normalize_pr_reference(pr.removeprefix("#"))
        if pr.isdecimal() and len(set(candidates)) == 1:
            pr = candidates[0] + pr
        key = pr.lower().rstrip("/")
        status = live.get(key)
        local = any(key.startswith(prefix) for prefix in candidates)
        branch = status.get("own_branch", "") if local and status else ""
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
    if page.branch:
        fields["target branch"] = page.branch
    if reviewed_pr and reviewed_pr.lower() == pr.lower():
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
        fields[label] = store.listed_run_state(run).get("status", "unknown")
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


class Terminal:
    """One session per workspace, independent of which review tab is open."""

    def __init__(self) -> None:
        self.lock = RLock()
        self.stack = ExitStack()
        self.child: api.TerminalSession | None = None
        self.cwd: Path | None = None
        self.page_file: Path | None = None

    def close(self) -> None:
        with self.lock:
            self.child = self.cwd = self.page_file = None
            self.stack.close()

    def view(self, data: dict[str, Any], *, update: bool = False) -> dict[str, Any]:
        with self.lock:
            data["supported"] = sys.platform in ("darwin", "linux")
            if self.child is not None and self.child.poll() is not None:
                self.close()
            if self.child and self.cwd and self.page_file:
                if update:
                    store.write_json(self.page_file, data["fields"])
                data["cwd"] = str(self.cwd)
                data["url"] = api.terminal_url(self.child.ticket, pid=self.child.pid, cwd=self.cwd)
            return data

    def start(self, data: dict[str, Any], **options: str) -> dict[str, Any]:
        with self.lock:
            if self.child and self.child.poll() is None:
                raise ValueError("Ask is already running. Reopen or end the current session.")
            self.close()
            with ExitStack() as stack:
                page = (
                    Path(stack.enter_context(TemporaryDirectory(prefix="magoo-ask-"))) / "page.json"
                )
                store.write_json(page, data["fields"])
                fields = {
                    **data["fields"],
                    "current-page command": shlex.join(["magoo", "ask", "--page", str(page)]),
                }
                argv = command(fields, **options)
                cwd = Path(data["folder"])
                child = stack.enter_context(api.open_terminal(argv, cwd=cwd, mirror=False))
                self.stack = stack.pop_all()
                self.child, self.cwd, self.page_file = child, cwd, page
            return self.view(data)
