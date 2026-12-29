"""Ask Magoo uses real target snapshots, the run store and simulated Crossby tools."""

from pathlib import Path
from threading import Event, Thread
from typing import Any
from uuid import uuid4

import pytest
from crossby import api
from tests import test_browser_workspace as browser
from tests.conftest import git
from tests.test_pipeline_and_receipts import _ok_result
from typer.testing import CliRunner

from magoo import store
from magoo.ask import Exchange, Turn, answer
from magoo.cli.main import app
from magoo.targets import discussion
from magoo.ui.server import ReviewServer

services = browser.services
server = browser.server


@pytest.fixture
def calls(services: object, monkeypatch: pytest.MonkeyPatch) -> list[api.AskRequest]:
    seen: list[api.AskRequest] = []

    def respond(request: api.AskRequest, *, cancel: Event) -> api.AskResult:
        assert not cancel.is_set()
        assert not list(request.workspace.path.iterdir())
        seen.append(request)
        return _ok_result(request, {}).model_copy(
            update={"output": api.TextOutput(text="Check F1.")}
        )

    monkeypatch.setattr(api, "ask", respond)
    return seen


def review(server: ReviewServer) -> int:
    web = server.workspace
    tab = web.new_tab()["tab"]
    web.preview(tab=tab, target="123", tool="claude", model="", effort="", recipe="")
    browser._wait_for_worker(server, tab)
    web.start(tab, web.tabs[tab].job["preview"])
    browser._wait_for_worker(server, tab)
    assert web.tabs[tab].job["status"] == "done"
    return int(web.tabs[tab].job["run"])


def test_discuss_compare_and_recheck_receipts(
    server: ReviewServer, calls: list[api.AskRequest]
) -> None:
    root = server.workspace.root
    a, b = review(server), review(server)
    run = store.find_run(root, a)
    before = run.events.read_bytes()
    turn = Turn(tool="claude", runs=[a, b], question="Which findings changed?")
    first = answer(root, turn, Event())
    assert first.label == f"Run {a} · Run {b}"
    assert calls[0].prompt.count('"id": "F1"') == 2
    assert "challenge_summary" in calls[0].prompt and "app.py" in calls[0].prompt
    assert "diff --git" not in calls[0].prompt
    assert run.events.read_bytes() == before
    run.receipts.write_text("{}")
    answer(root, Turn(tool="claude", runs=[a], question="Summary?"), Event())
    assert "No verified report" in calls[-1].prompt and "F1" not in calls[-1].prompt
    with pytest.raises(ValueError, match="changed"):
        answer(root, turn.model_copy(update={"scope": first.scope, "runs": [b]}), Event())
    assert len(calls) == 2


def test_skill_is_single_read_only_turn_and_scoped_followups(
    repo_with_branch: Path, calls: list[api.AskRequest]
) -> None:
    root = repo_with_branch
    (root / "new.py").write_text("staged_example")
    git("add", "new.py", cwd=root)
    (root / "untracked").write_text("not_in_staged")
    before = git("status", "--porcelain", cwd=root)
    turn = Turn(
        tool="claude", model="claude-sonnet-4", effort="high", mode="staged", question="Review"
    )
    reply = answer(root, turn, Event())
    (request,) = calls
    assert "magoo-light" in request.prompt and "staged_example" in request.prompt
    assert "not_in_staged" not in request.prompt and "concurrency" in request.prompt
    assert request.backend.effort == api.EffortLevel("high")
    assert {
        api.RestrictionChannel.FILE_EDITS,
        api.RestrictionChannel.SHELL_WRITES,
    } <= request.require_blocked
    assert not request.readable_dirs and not request.workspace.path.exists()
    follow = turn.model_copy(
        update={
            "scope": reply.scope,
            "history": [Exchange(question="Review", answer=reply.answer)],
            "question": "Why?",
        }
    )
    answer(root, follow, Event())
    assert "Check F1." in calls[-1].prompt and "Why?" in calls[-1].prompt
    assert store.run_ids(root) == [] and git("status", "--porcelain", cwd=root) == before
    git("add", "untracked", cwd=root)
    with pytest.raises(ValueError, match="changed"):
        answer(root, follow, Event())
    assert len(calls) == 2


def test_lightweight_cli(repo_with_branch: Path, calls: list[api.AskRequest]) -> None:
    result = CliRunner().invoke(
        app, ["ask", "-C", str(repo_with_branch), "--pr", "123", "-i"], input="Why?\n/exit\n"
    )
    assert result.exit_code == 0, result.output
    assert "Check F1." in result.output and len(calls) == 2
    assert "return a / b" in calls[0].prompt and "Why?" in calls[-1].prompt
    result = CliRunner().invoke(app, ["ask", "--pr", "123", "--staged"])
    assert result.exit_code == 2


def test_no_dispatch_for_invalid_inputs(
    repo_with_branch: Path, calls: list[api.AskRequest]
) -> None:
    root = repo_with_branch
    for options in [
        {"mode": "staged"},
        {"mode": "pr", "target": "--help"},
        {"runs": [1, 1]},
        {"mode": "local", "runs": [1]},
        {"mode": "runs", "runs": []},
        {"mode": "staged", "model": "invalid"},
    ]:
        with pytest.raises((ValueError, RuntimeError)):
            answer(
                root, Turn.model_validate(dict(tool="claude", question="test", **options)), Event()
            )
    (root / "too_big").write_text("x" * 81_000)
    with pytest.raises(ValueError, match="80 KB"):
        answer(root, Turn(tool="claude", mode="local", question="review"), Event())
    assert not calls


def test_provider_limits_and_run_paths(
    server: ReviewServer, calls: list[api.AskRequest], tmp_path: Path
) -> None:
    root = server.workspace.root
    run = store.find_run(root, review(server))
    plan = store.read_json(run.plan)
    store.write_json(run.plan, {**plan, "providers": ["openai"]})
    turn = Turn(tool="claude", runs=[run.id], question="Explain")
    with pytest.raises(ValueError, match="Provider policy"):
        answer(root, turn, Event())
    path = run.plan.rename(tmp_path / "outside.json")
    run.plan.symlink_to(path)
    with pytest.raises(ValueError, match="run folder"):
        answer(root, turn, Event())
    assert not calls


def test_ask_transport_cancellation(server: ReviewServer, monkeypatch: pytest.MonkeyPatch) -> None:
    started = Event()

    def respond(request: api.AskRequest, *, cancel: Event) -> api.AskResult:
        started.set()
        assert cancel.wait(4)
        return _ok_result(request, {})

    monkeypatch.setattr(api, "ask", respond)
    key = {"request_id": str(uuid4())}
    body = {**key, "turn": {"tool": "claude", "mode": "pr", "target": "123", "question": "Review"}}
    assert browser._request(server, "/api/ask", body, token=False)[0] == 401
    assert browser._request(server, "/api/ask", {**body, "path": "/tmp"})[0] == 400
    result: list[Any] = []
    thread = Thread(target=lambda: result.append(browser._request(server, "/api/ask", body)))
    thread.start()
    assert started.wait(3)
    assert browser._request(server, "/api/ask-stop", key)[0] == 200
    thread.join(5)
    assert result == [(400, {"error": "Stopped."})]
    assert not server.workspace.answers


def test_lightweight_rechecks_trusted_policy(
    repo_with_branch: Path, calls: list[api.AskRequest]
) -> None:
    root = repo_with_branch
    config = root / ".magoo.yml"
    config.write_text("providers: [openai]\n")
    git("add", ".magoo.yml", cwd=root)
    git("commit", "-qm", "provider restriction", cwd=root)
    config.write_text("providers: [anthropic]\n")
    with pytest.raises(ValueError, match="Provider policy"):
        answer(root, Turn(tool="claude", mode="local", question="Check the change"), Event())
    assert not calls


def test_ask_cli_latest_and_incomplete_run(
    server: ReviewServer, calls: list[api.AskRequest]
) -> None:
    root = server.workspace.root
    number = review(server)
    run = store.find_run(root, number)
    run.update_state(status="stopped")
    result = CliRunner().invoke(app, ["ask", "-C", str(root)], input="How did it end?\n/exit\n")
    assert result.exit_code == 0 and "Check F1." in result.output
    assert '"status": "stopped"' in calls[0].prompt
    assert "challenge_summary" not in calls[0].prompt
    assert "Live GitHub discussion" in calls[0].prompt
    offline = CliRunner().invoke(app, ["ask", "-C", str(root), "--no-github", "How did it end?"])
    assert offline.exit_code == 0 and "Live GitHub discussion" not in calls[-1].prompt


def test_lightweight_binary_and_text(repo_with_branch: Path, calls: list[api.AskRequest]) -> None:
    path = repo_with_branch / "new"
    path.write_bytes(b"\0binary")
    turn = Turn(tool="claude", mode="local", question="Review this")
    with pytest.raises(ValueError, match="Binary changes"):
        answer(repo_with_branch, turn, Event())
    assert not calls
    path.write_text("example text")
    answer(repo_with_branch, turn, Event())
    assert "example text" in calls[0].prompt and "Reportability Gate" in calls[0].prompt


def test_lightweight_uses_explicit_model_without_managed_defaults(
    repo_with_branch: Path, calls: list[api.AskRequest], monkeypatch: pytest.MonkeyPatch
) -> None:
    from magoo.engine import catalog

    model = "opencode/muse-ember-1.1"
    monkeypatch.setattr(
        catalog,
        "tools",
        lambda: [{"id": "opencode", "installed": True, "models": [{"id": model}], "efforts": []}],
    )
    turn = Turn(tool="opencode", model=model, mode="pr", target="123", question="Review")
    answer(repo_with_branch, turn, Event())
    (request,) = calls
    assert request.backend.model == model
    assert request.backend.tool == api.AIToolID.OPENCODE


def test_lightweight_applies_provider_limits_after_switching_tools(
    repo_with_branch: Path, magoo_home: Path, calls: list[api.AskRequest]
) -> None:
    from magoo.recipes import loader, starter_defaults

    recipe = loader.parse_recipe(loader.starters()["standard"], name="standard")
    choice = starter_defaults.BackendChoice(tool=api.AIToolID.CURSOR, model="composer-2.5")
    defaults = starter_defaults.StarterDefaults(
        seats=dict.fromkeys(starter_defaults.seats_for(recipe), choice), providers=("cursor",)
    )
    store.write_json(
        starter_defaults.path(magoo_home), {"standard": defaults.model_dump(mode="json")}
    )
    (magoo_home / "config.yml").write_text("providers: [cursor, anthropic]\n")
    (repo_with_branch / "example.py").write_text("print(42)")
    turn = Turn(tool="claude", mode="local", question="Review")
    answer(repo_with_branch, turn, Event())
    assert len(calls) == 1

    (repo_with_branch / ".magoo.yml").write_text("providers: [cursor]\n")
    git("add", ".magoo.yml", cwd=repo_with_branch)
    git("commit", "-qm", "Restrict providers", cwd=repo_with_branch)
    with pytest.raises(ValueError, match="Provider policy"):
        answer(repo_with_branch, turn, Event())
    assert len(calls) == 1


def test_live_pr_discussion(
    server: ReviewServer, calls: list[api.AskRequest], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = server.workspace.root
    seen = []

    def read(url: str) -> dict[str, Any]:
        seen.append(url)

        def comment(text: str) -> dict[str, Any]:
            return {"author": {"login": "reader"}, "url": url + "#discussion_r42", "body": text}

        return {
            "state": "OPEN",
            "headRefOid": "new-head",
            "comments": {"nodes": [comment("Top level")], "totalCount": 2},
            "reviews": {
                "nodes": [{**comment("Review summary"), "state": "COMMENTED"}],
                "totalCount": 1,
            },
            "reviewThreads": {
                "nodes": [
                    {
                        "path": "app.py",
                        "line": None,
                        "originalLine": 34,
                        "isResolved": True,
                        "isOutdated": True,
                        "comments": {"nodes": [comment("Already discussed")], "totalCount": 1},
                    }
                ],
                "totalCount": 1,
            },
        }

    monkeypatch.setattr(discussion, "_read", read)
    turn = Turn(tool="claude", runs=[review(server), review(server)], question="Similar comments?")
    assert not answer(root, turn, Event()).sources and not seen
    online = turn.model_copy(update={"github": True})
    reply = answer(root, online, Event())
    assert seen == ["https://github.com/acme/demo/pull/123"]
    assert "(partial)" in reply.sources[0]
    for text in (
        "Already discussed",
        "Review summary",
        "Top level",
        "#discussion_r42",
        '"resolved": true',
        '"outdated": true',
        '"line": 34',
        '"coverage": "partial"',
    ):
        assert text in calls[-1].prompt
    assert '"threads": []' in discussion.discussion(seen[0], 1)[0]

    def denied(url: str) -> dict[str, Any]:
        raise OSError("private details")

    monkeypatch.setattr(discussion, "_read", denied)
    failed = answer(root, online, Event())
    assert "unavailable" in failed.sources[0]
    assert '"coverage": "unavailable"' in calls[-1].prompt
    assert "private details" not in calls[-1].prompt
