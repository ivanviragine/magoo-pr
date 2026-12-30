"""Interactive Ask Magoo opens the checkout using native adapter arguments."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.conftest import git
from typer.testing import CliRunner

from magoo import session
from magoo.cli.main import app


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_native_checkout_access(
    repo_with_branch: Path,
    tmp_path: Path,
    magoo_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
) -> None:
    folder = tmp_path / "dirty linked checkout"
    git("worktree", "add", str(folder), "feature", cwd=repo_with_branch)
    (folder / "app.py").write_text("uncommitted")
    (tmp_path / "brief.txt").write_text("outside the checkout")
    # A recording executable receives the actual Crossby command and works as the user.
    binary = tmp_path / tool
    binary.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
Path("argv.json").write_text(json.dumps(sys.argv[1:]))
if "Draft a task" in sys.argv:
    Path("draft.md").write_text(Path("app.py").read_text() + " " + Path("../brief.txt").read_text())
""")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.chdir(folder)
    for question in [[], ["Draft a task"]]:
        result = CliRunner().invoke(app, ["ask", "--tool", tool, "--local", *question])
        assert result.exit_code == 0, result.output
        argv = json.loads((folder / "argv.json").read_text())
        assert argv.count("Draft a task") == len(question)
        assert "magoo-ask" in str(argv)
        assert str(folder) in str(argv) and "uncommitted" in str(argv)
        assert not any("sandbox" in arg or "allowedTools" in arg for arg in argv)
        assert (folder / "draft.md").exists() == bool(question)
    assert (folder / "draft.md").read_text() == "uncommitted outside the checkout"


def test_multiple_runs(repo: Path, magoo_home: Path) -> None:
    from magoo import store

    for i in range(1, 6):
        run = store.RunFolder(repo, i)
        run.path.mkdir(parents=True)
        run.plan.write_text(json.dumps({"target": {"checkout_revision": str(i)}}))
        run.state.write_text('{"status":"partial"}')
    fields = session.context(repo, repo, runs=["1", "2", "3", "4", "last"])
    assert fields["run 5 reviewed SHA"] == "5"
    assert fields["run 1"] == "partial"
    assert fields["run 3 artifacts"] == str(store.RunFolder(repo, 3).path)


def test_page_checkout_and_removed_context(
    repo_with_branch: Path, tmp_path: Path, magoo_home: Path
) -> None:
    from magoo import store
    from magoo.ui.pull_requests import LivePullRequest

    root = repo_with_branch
    folder = tmp_path / "feature checkout"
    git("worktree", "add", str(folder), "feature", cwd=root)
    (folder / "new.txt").write_text("draft")
    url = "https://github.com/acme/demo/pull/1"
    run = store.RunFolder(root, 1)
    run.path.mkdir(parents=True)
    run.plan.write_text(
        json.dumps(
            {
                "target": {
                    "pull_request": {
                        "base_nwo": "acme/demo",
                        "number": 1,
                        "reviewed_head_sha": "before",
                    }
                }
            }
        )
    )
    page = session.Page(runs=["1"], page="report", tab="comments", selected="F2", omit=["tab"])
    for live in ({}, {url: LivePullRequest(state="OPEN", head="new", author="fork")}):
        assert session.page_context(root, page, live)["folder"] == str(root)
    live = {url: LivePullRequest(state="OPEN", head="new", author="me", own_branch="feature")}
    assert session.page_context(root, page, live)["folder"] == str(root)
    assert session.page_context(root, page, live)["fields"]["PR moved"] == "yes"
    git("remote", "add", "origin", "git@github.com:acme/demo.git", cwd=root)
    assert session.page_context(root, session.Page(pr="1"), live)["folder"] == str(folder)
    assert session.page_context(root, session.Page(pr="2", runs=["1"]), live)["fields"][
        "PR"
    ].endswith("/2")
    data = session.page_context(root, page, live)
    assert data["folder"] == str(folder)
    assert data["fields"]["PR moved"] == "yes"
    assert data["fields"]["run 1 reviewed SHA"] == "before"
    assert data["fields"]["selected"] == "F2"
    assert data["fields"]["changes"] == "uncommitted"
    assert "tab" not in data["fields"]
    page.folder = str(root)
    assert session.page_context(root, page, live)["folder"] == str(root)
    page = session.Page(branch="feature")
    assert session.page_context(root, page, {})["folder"] == str(folder)
    git("worktree", "add", "--force", str(tmp_path / "second"), "feature", cwd=root)
    assert session.page_context(root, page, {})["folder"] == str(root)


def test_terminal_reuse_page_and_teardown(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from crossby import api

    calls = []

    @contextmanager
    def fake(argv, *, cwd, mirror):
        calls.append((argv, cwd, mirror))
        try:
            yield SimpleNamespace(ticket="secret", pid=123, poll=lambda: None)
        finally:
            calls.append("closed")

    def lookup(ticket, *, pid, cwd):
        assert (ticket, pid, cwd) == ("secret", 123, repo)
        return "http://127.0.0.1:8800/terminal#token"

    monkeypatch.setattr(api, "open_terminal", fake)
    monkeypatch.setattr(api, "terminal_url", lookup)
    owner = session.Terminal()
    initial = session.page_context(repo, session.Page(page="home", omit=["branch"]), {})
    live = owner.start(initial, tool="codex", question="Draft")
    assert "secret" not in str(live)
    assert live["url"].endswith("#token")
    assert calls[0][0].count("Draft") == 1
    assert calls[0][1:] == (repo, False)
    assert "current-page command" in str(calls[0])
    page_file = owner.page_file
    assert page_file
    data = session.page_context(repo, session.Page(page="report", selected="F2"), {})
    owner.view(data, update=True)
    result = CliRunner().invoke(app, ["ask", "--page", str(page_file)])
    assert json.loads(result.stdout)["selected"] == "F2"
    with pytest.raises(ValueError, match="already running"):
        owner.start(data, tool="codex", question="Another question")
    assert owner.view(data)["url"] == live["url"]
    assert len(calls) == 1
    owner.close()
    assert calls[-1] == "closed" and not page_file.exists()
