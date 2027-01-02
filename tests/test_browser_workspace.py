"""Exercise the connected workflow with real run artifacts and simulated providers."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from http.client import HTTPConnection
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from threading import Condition, Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from crossby import api
from crossby.api import AskRequest, AskResult, AskStatus, CliProvenance
from tests.conftest import git
from tests.test_pipeline_and_receipts import (
    _baseline_payload,
    _challenge_payload,
    _final_challenge_payload,
    _ok_result,
    _preflight,
    _reconcile_payload,
    _reviewer_payload,
)

from magoo import store
from magoo.engine import pipeline
from magoo.engine.receipts import RunReceipts
from magoo.findings.evidence import load_outcome
from magoo.method.lenses import LENSES
from magoo.recipes import loader, starter_defaults
from magoo.report import walk
from magoo.review_events import ConversationEvent, EventType
from magoo.targets import branch, pr
from magoo.targets.base import PullRequestIdentity
from magoo.ui import pull_requests, review_requests, workspace
from magoo.ui.execution import estimate
from magoo.ui.server import ReviewServer


def _ask(request: AskRequest, **kwargs: Any) -> AskResult:
    prompt = request.prompt
    if not request.allow_skills:
        payload = _baseline_payload()
    elif "Final Challenge (Phase 9)" in prompt:
        payload = _final_challenge_payload(prompt)
    elif "Phases 2-4" in prompt:
        payload = _reviewer_payload(list(LENSES))
    elif "Phase 5 (Adversarial Challenge)" in prompt:
        payload = _challenge_payload(["F1"])
    else:
        assert "Phases 7-8" in prompt
        payload = _reconcile_payload(finding_ids=["F1"])
    return _ok_result(request, payload)


@pytest.fixture
def services(
    repo_with_branch: Path, magoo_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, str], list[dict[str, object]]]:
    target = branch.resolve(repo_with_branch, "feature")
    target.kind = "pr"
    target.label = "#123 Add div"
    target.pull_request = PullRequestIdentity(
        123, "acme/demo", target.checkout_ref, target.trusted_source.revision
    )
    monkeypatch.setattr(workspace.pr, "resolve", lambda root, ref: target)
    monkeypatch.setattr(
        workspace,
        "build_plan",
        partial(workspace.build_plan, preflight=_preflight, env={}, home=tmp_path),
    )
    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=_ask))
    monkeypatch.setattr(
        workspace.catalog,
        "tools",
        lambda: [
            {
                "id": "claude",
                "name": "Claude Code",
                "installed": True,
                "takes_model": True,
                "models": [{"id": "claude-sonnet-4"}],
                "efforts": ["high"],
            }
        ],
    )
    current = {"head": target.checkout_ref, "base": target.trusted_source.revision}
    posted: list[dict[str, object]] = []
    monkeypatch.setattr(
        walk,
        "fetch_delivery_snapshot",
        lambda root, identity: walk.DeliverySnapshot(current["head"], current["base"], []),
    )
    monkeypatch.setattr(
        walk, "fetch_current_commits", lambda root, identity: (current["head"], current["base"])
    )
    monkeypatch.setattr(walk, "post_review", lambda root, identity, payload: posted.append(payload))
    return current, posted


@pytest.fixture
def server(repo_with_branch: Path, services: object) -> Iterator[ReviewServer]:
    with ReviewServer(repo_with_branch) as web:
        thread = Thread(target=web.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield web
        finally:
            web.shutdown()
            thread.join()
            web.workspace.close()


def _request(
    server: ReviewServer,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    token: bool = True,
    origin: str | None = None,
    host: str | None = None,
    response_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    headers = {"Host": host or server.host}
    if token:
        headers["X-Magoo-Token"] = server.token
    if body is not None:
        headers.update({"Content-Type": "application/json", "Origin": origin or server.origin})
    try:
        connection.request(
            "POST" if body is not None else "GET",
            path,
            body=json.dumps(body) if body is not None else None,
            headers=headers,
        )
        response = connection.getresponse()
        if response_headers is not None:
            response_headers.update(response.getheaders())
        payload = response.read().decode()
        if response.getheader("Content-Type", "").startswith("application/json"):
            return response.status, json.loads(payload)
        return response.status, payload
    finally:
        connection.close()


def _wait_for_worker(server: ReviewServer, tab: int = 1) -> None:
    worker = server.workspace.tabs[tab].worker
    assert worker is not None
    worker.join(timeout=10)
    assert not worker.is_alive()


@pytest.mark.parametrize("team_access", [True, False])
def test_review_requests_match_current_viewer_and_their_teams(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch, team_access: bool
) -> None:
    def pull(repository: str, number: int, *reviewers: dict[str, Any]) -> dict[str, Any]:
        return {
            "repository": {"nameWithOwner": repository},
            "number": number,
            "headRefOid": "a" * 40,
            "title": f"PR {number}",
            "author": {"login": "writer"},
            "createdAt": "2026-09-01T01:23:45Z",
            "updatedAt": "2026-09-02T01:23:45Z",
            "isDraft": True,
            "reviewDecision": "REVIEW_REQUIRED",
            "labels": {"nodes": [{"name": "bugs"}]},
            "comments": {
                "pageInfo": {"hasPreviousPage": False},
                "nodes": [
                    {
                        "viewerDidAuthor": repository == "Acme/demo",
                        "createdAt": "2026-08-01T03:00:00Z",
                        "url": f"https://github.example.com/{repository}/pull/{number}#issuecomment-12",
                    }
                ],
            },
            "reviews": {
                "pageInfo": {"hasPreviousPage": False},
                "nodes": [
                    {"viewerDidAuthor": True, "state": "PENDING", "submittedAt": None},
                    {
                        "viewerDidAuthor": number == 34,
                        "state": "APPROVED",
                        "submittedAt": "2026-09-02T00:00:00Z",
                        "url": f"https://github.example.com/{repository}/pull/{number}#pullrequestreview-14",
                    },
                ],
            },
            "state": "OPEN",
            "reviewRequests": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"requestedReviewer": reviewer} for reviewer in reviewers],
            },
        }

    def page(*nodes: dict[str, Any]) -> dict[str, Any]:
        return {
            "data": {"viewer": {"login": "Reviewer"}, "search": {"issueCount": 5, "nodes": nodes}}
        }

    def team(slug: str) -> dict[str, Any]:
        return {"slug": slug, "organization": {"login": "Acme"}}

    calls = []

    def api_pages(host: str, endpoint: str, *args: str) -> list[Any]:
        calls.append(endpoint)
        assert host == "github.example.com"
        if endpoint == "graphql":
            assert "review-requested:@me" in args[1]
            return [
                page(
                    pull("Acme/demo", 12, {"login": "reviewer"}, team("platform")),
                    pull("Acme/demo", 34, team("data")),
                ),
                page(
                    pull("Acme/other", 12, {"login": "REVIEWER"}),
                    pull("Acme/other", 56, team("unrelated")),
                    {**pull("Acme/demo", 78, {"login": "Reviewer"}), "state": "CLOSED"},
                ),
            ]
        if not team_access:
            raise pr.GhError("Team memberships are unavailable")
        return [[team("platform")], [team("data")]]

    monkeypatch.setenv("GH_HOST", "github.example.com")
    monkeypatch.setattr(review_requests, "_api_pages", api_pages)
    assert _request(server, "/api/review-requests", token=False)[0] == 401
    assert calls == []

    status, payload = _request(server, "/api/review-requests")
    assert status == 200
    assert calls == ["graphql", "user/teams"]
    assert payload["login"] == "Reviewer"
    expected = [("Acme/demo", 12, True, []), ("Acme/other", 12, True, [])]
    if team_access:
        expected[:1] = [
            ("Acme/demo", 12, True, ["acme/platform"]),
            ("Acme/demo", 34, False, ["acme/data"]),
        ]
    assert [
        (row["repository"], row["number"], row["direct"], row["teams"])
        for row in payload["requests"]
    ] == expected
    assert payload["requests"][0]["url"] == "https://github.example.com/Acme/demo/pull/12"
    assert bool(payload["warnings"]) == (not team_access)
    row = payload["requests"][0]
    assert row["author"] == "writer" and row["draft"]
    assert row["head"] == "a" * 40
    assert row["prior_activity"]["action"] == "commented"
    assert row["prior_activity"]["url"] == row["url"] + "#issuecomment-12"
    assert payload["requests"][-1]["prior_activity"] is None
    if team_access:
        assert payload["requests"][1]["prior_activity"]["action"] == "reviewed"
    assert row["created"].startswith("2026-09-01") and row["updated"].startswith("2026-09-02")
    assert row["decision"] == "REVIEW_REQUIRED" and row["labels"] == ["bugs"]
    edit = {"login": payload["login"], "url": row["url"], "tags": [" Follow  up ", "follow UP"]}
    endpoint = "/api/review-tags"
    assert _request(server, endpoint, edit, token=False)[0] == 401
    for invalid in (
        {"login": "other"},
        {"url": row["url"] + "0"},
        {"tags": ["a"] * 13},
        {"tags": ["a" * 33]},
    ):
        assert _request(server, endpoint, {**edit, **invalid})[0] == 400
    assert _request(server, endpoint, edit) == (200, {"tags": ["Follow up"]})
    rows = _request(server, "/api/review-requests")[1]["requests"]
    assert rows[0]["tags"] == ["Follow up"] and rows[-1]["tags"] == []
    assert _request(server, endpoint, {**edit, "tags": []}) == (200, {"tags": []})


def test_run_pull_request_statuses_are_batched_and_independent_of_local_polling(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    for repository, number, host, head in (
        ("Acme/demo", 123, "github.com", "a" * 40),
        ("acme/Demo", 123, "github.com", "b" * 40),
        ("acme/private", 456, "github.com", "c" * 40),
        ("acme/demo", 123, "github.example.com", "d" * 40),
    ):
        run = store.create_run(server.workspace.root)
        store.write_json(run.plan, {})
        store.write_json(
            run.target_meta,
            {
                "pull_request": {
                    "number": number,
                    "base_nwo": repository,
                    "hostname": host,
                    "reviewed_head_sha": head,
                    "reviewed_base_sha": "e" * 40,
                }
            },
        )
        run.update_state(status="failed", target=f"pr: #{number}")
    legacy = store.create_run(server.workspace.root)
    store.write_json(legacy.plan, {})
    legacy.update_state(status="failed", target="pr: #789")

    hosts = []

    def gh(args: list[str], *, input: str, **kwargs: Any) -> CompletedProcess[str]:
        host = args[args.index("--hostname") + 1]
        hosts.append(host)
        if host == "github.example.com":
            raise TimeoutExpired(args, kwargs["timeout"])
        query = json.loads(input)["query"]
        assert query.count("pullRequest(number: 123)") == 1
        assert query.count("pullRequest(number: 456)") == 1
        data = {
            "pr0": {"pullRequest": {"state": "MERGED", "headRefOid": "b" * 40}},
            "pr1": None,
        }
        return CompletedProcess(args, 1, json.dumps({"data": data, "errors": [{}]}))

    monkeypatch.setattr(
        pull_requests, "subprocess", SimpleNamespace(run=gh, TimeoutExpired=TimeoutExpired)
    )
    endpoint = "/api/run-pull-requests"
    assert _request(server, endpoint, token=False)[0] == 401
    status, payload = _request(server, "/api/status")
    assert status == 200 and hosts == []
    assert payload["runs"][0]["pull_request"] is None
    assert payload["runs"][3]["pull_request"] == {
        "url": "https://github.com/acme/Demo/pull/123",
        "reviewed_head": "b" * 40,
    }
    expected = (
        200,
        {
            "pull_requests": {
                "https://github.com/acme/demo/pull/123": {"state": "MERGED", "head": "b" * 40},
            },
            "unavailable_hosts": ["github.example.com"],
        },
    )
    assert _request(server, endpoint) == expected
    assert sorted(hosts) == ["github.com", "github.example.com"]
    assert _request(server, endpoint) == expected
    assert len(hosts) == 2
    assert _request(server, endpoint + "?refresh=1") == expected
    assert len(hosts) == 4


def test_recipe_library_and_repair_preserve_draft_revision(
    server: ReviewServer, repo_with_branch: Path
) -> None:
    folder = repo_with_branch / ".magoo/recipes"
    folder.mkdir(parents=True)
    invalid = folder / "broken.yaml"
    invalid.write_text("reviewers: [")
    ref = ".magoo/recipes/broken.yaml"
    assert _request(server, "/api/recipes", token=False)[0] == 401
    status, catalog = _request(server, "/api/recipes")
    assert status == 200
    assert catalog["summaries"]["deep"]["reviewers"] == 4
    assert catalog["summaries"]["ci"]["priority"] == "P1"
    assert "error" in catalog["summaries"][ref]
    status, draft = _request(server, "/api/recipe?ref=" + ref)
    assert status == 200 and draft["text"] == invalid.read_text()
    fix = {"name": "broken", "text": "name: broken\n# repaired\n"}
    change = {**fix, "original": draft["text"]}
    status, result = _request(server, "/api/recipe-changes", change)
    assert status == 200 and "+# repaired" in result["diff"]
    assert result["revision"] == store.sha256(fix["text"].encode())
    assert invalid.read_text() == draft["text"]
    assert _request(server, "/api/recipe-changes", {**change, "text": "[["})[0] == 400
    save = {**fix, "revision": draft["revision"], "draft": ref}
    invalid.write_text("# Another edit\nname: broken\n")
    assert _request(server, "/api/recipe", save)[0] == 400
    assert invalid.read_text().startswith("# Another edit")
    latest = _request(server, "/api/recipe?ref=" + ref)[1]
    save["revision"] = latest["revision"]
    assert _request(server, "/api/recipe", save)[0] == 200
    assert invalid.read_text() == fix["text"]


def test_recipe_library_keeps_named_recipes_separate_from_paths(
    server: ReviewServer, magoo_home: Path, repo_with_branch: Path
) -> None:
    folder = magoo_home / "recipes"
    folder.mkdir(parents=True)
    (folder / "team.yml.yml").write_text("name: team\n")
    (repo_with_branch / "team.yml").write_text("description: unrelated\n")
    status, catalog = _request(server, "/api/recipes")
    assert status == 200 and "error" in catalog["summaries"]["team.yml"]
    assert _request(server, "/api/recipe?ref=team.yml")[0] == 400
    preview = {"tab": 1, "target": "123", "recipe": "team.yml"}
    assert _request(server, "/api/preview", preview)[0] == 400


def test_save_and_check_previews_only_the_reviewed_yaml(
    server: ReviewServer, repo_with_branch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "name: team\nbaseline: null\ncombine_challenge_and_classify: true\n"
    proposal = {"name": "team", "text": text}
    status, changes = _request(server, "/api/recipe-changes", {**proposal, "original": ""})
    assert status == 200 and changes["legacy"]
    status, saved = _request(server, "/api/recipe", proposal)
    assert status == 200
    options = {
        "tab": 1,
        "target": "123",
        "recipe": saved["reference"],
        "expected_recipe_revision": changes["revision"],
    }
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server)
    tab = server.workspace.tabs[1]
    assert tab.prepared
    assert not tab.prepared.plan.combine_challenge_and_classify
    assert len(tab.job["brief"]["seats"]) == 5
    assert tab.job["brief"]["estimate"]["max_sessions"] == 10
    assert not store.run_ids(repo_with_branch)

    resolve = workspace.pr.resolve

    def change_during_fetch(root: Path, ref: str) -> Any:
        (root / saved["reference"]).write_text(text + "# changed during preview\n")
        return resolve(root, ref)

    monkeypatch.setattr(workspace.pr, "resolve", change_during_fetch)
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server)
    assert tab.prepared is None
    assert "changed since saving" in tab.job["message"]
    assert not store.run_ids(repo_with_branch)


def test_recipe_check_uses_unsaved_yaml_without_opening_a_review(
    server: ReviewServer, repo_with_branch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve = workspace.pr.resolve
    targets = []

    def track_target(root: Path, ref: str) -> Any:
        targets.append(ref)
        return resolve(root, ref)

    monkeypatch.setattr(workspace.pr, "resolve", track_target)
    recipe = {
        "name": "unsaved",
        "text": "name: unsaved\nreviewers: [{id: draft-reviewer, lenses: [tests]}]\n",
    }
    assert _request(server, "/api/recipe-check", recipe) == (200, {"status": "valid"})
    bad = {**recipe, "text": recipe["text"].replace("[tests]", "[missing-lens]")}
    status, failure = _request(server, "/api/recipe-check", bad)
    assert status == 400 and "Unknown lens(es): missing-lens" in failure["error"]
    assert targets == []

    status, result = _request(server, "/api/recipe-check", {**recipe, "target": "123"})
    assert status == 200 and result["status"] == "ready"
    assert "draft-reviewer [reviewer]" in result["plan"]
    assert targets == ["123"]
    assert server.workspace.review_tabs() == [{"tab": 1, "status": "idle"}]
    assert not store.run_ids(repo_with_branch)
    assert not (repo_with_branch / ".magoo/recipes/unsaved.yml").exists()


def test_browser_preview_can_change_a_saved_backend(server: ReviewServer, magoo_home: Path) -> None:
    quick = loader.parse_recipe(loader.starters()["quick"], name="quick")
    choice = starter_defaults.BackendChoice(tool=api.AIToolID.CURSOR, model="composer-2.5")
    defaults = starter_defaults.StarterDefaults(
        seats=dict.fromkeys(starter_defaults.seats_for(quick), choice),
        providers=("cursor",),
    )
    store.write_json(starter_defaults.path(magoo_home), {"quick": defaults.model_dump(mode="json")})

    status, _ = _request(
        server,
        "/api/preview",
        {"tab": 1, "target": "123", "recipe": "quick", "tool": "claude"},
    )
    assert status == 202
    _wait_for_worker(server)
    job = server.workspace.tabs[1].snapshot()
    assert job["status"] == "ready", job
    assert "Companies on route: Anthropic" in job["plan"]
    saved = starter_defaults.read(magoo_home)["quick"]
    assert "providers" not in saved
    assert saved["seats"]["baseline"]["tool"] == "cursor"


def test_browser_recipe_review_and_exact_post_workflow(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
) -> None:
    current, posted = services
    assert _request(server, "/api/status", token=False)[0] == 401
    assert _request(server, "/api/status", host="untrusted.example")[0] == 403
    assert _request(server, "/api/stop", {}, origin="https://untrusted.example")[0] == 403
    assert _request(server, "/report/unknown", token=False)[0] == 404
    assert _request(server, "/", token=False)[0] == 200
    status, styles = _request(server, "/markdown.css", token=False)
    assert status == 200 and ".markdown table" in styles

    status, starter = _request(server, "/api/recipe?ref=standard")
    assert status == 200
    assert starter["form"]["reviewers"][0]["lenses"] == "all"
    status, rendered = _request(
        server, "/api/recipe-yaml", {"name": "standard", "form": starter["form"]}
    )
    assert status == 200, rendered
    assert "lenses: all" in rendered["text"]
    status, parsed = _request(
        server, "/api/recipe-form", {"name": "standard", "text": rendered["text"]}
    )
    assert status == 200, parsed
    assert parsed["form"]["reporting"]["verbosity"] == "standard"
    status, editor = _request(server, "/api/config")
    assert status == 200
    assert editor["lenses"][0]["id"] == "correctness"
    assert editor["project_lenses"] == []
    assert "companies" not in editor
    status, saved_lens = _request(
        server,
        "/api/lens",
        {
            "id": "billing",
            "heading": "Billing",
            "instructions": "- Charges match the invoice.",
            "revision": "",
        },
    )
    assert status == 200, saved_lens
    assert saved_lens["lenses"][0]["id"] == "billing"
    assert _request(server, "/api/config")[1]["project_lenses"][0]["heading"] == "Billing"
    save_recipe = {"name": "browser-review", "text": starter["text"]}
    status, saved = _request(server, "/api/recipe", save_recipe)
    assert status == 200, saved
    ref = saved["reference"]
    assert ref == ".magoo/recipes/browser-review.yml"
    assert ref in saved["recipes"]["drafts"]
    assert _request(server, "/api/recipe", save_recipe)[0] == 400
    assert _request(server, "/api/recipe", {**save_recipe, "name": "../outside"})[0] == 400

    options = {
        "tab": 1,
        "target": "https://github.com/acme/demo/pull/123",
        "recipe": ref,
        "tool": "claude",
    }
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server)
    job = _request(server, "/api/status")[1]["tabs"][0]
    assert job["status"] == "ready", job
    assert "GitHub delivery: draft" in job["plan"]
    assert job["brief"]["estimate"]["sessions"] == 5
    assert job["brief"]["estimate"]["usd"] is None
    assert any(seat["stage"] == "reviewer" for seat in job["brief"]["seats"])
    assert any(line.startswith("Companies on route:") for line in job["brief"]["access"])
    planned = job["execution"]
    assert planned["seconds"] is None
    assert {step["state"] for step in planned["steps"]} == {"waiting"}
    assert server.workspace.runs() == []
    assert _request(server, "/api/start", {"tab": 1, "preview": "outdated"})[0] == 400
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 400
    _wait_for_worker(server)
    job = _request(server, "/api/status")[1]["tabs"][0]
    assert job["status"] == "done", job
    assert job["exit_code"] == 1
    steps = job["execution"]["steps"]
    assert len(steps) == 7
    assert [(step["phase"], step["id"]) for step in steps] == [
        (step["phase"], step["id"]) for step in planned["steps"]
    ]
    assert {s["state"] for s in steps} == {"passed"}

    ticket = _request(server, "/api/open-report", {"run": job["run"]})[1]["url"]
    status, report = _request(server, ticket, token=False)
    assert status == 200
    assert "Final challenge <span>Confirmed</span>" in report
    assert "class='finding-path'" in report and "Source turns" in report
    assert "Copy walk command" in report
    embedded_headers: dict[str, str] = {}
    embedded = _request(server, "/api/open-report", {"run": job["run"], "embedded": True})[1]
    status, report = _request(
        server, embedded["url"], token=False, response_headers=embedded_headers
    )
    assert status == 200
    assert "Post an individual draft here" in report
    assert "Copy walk command" not in report
    assert "<details id='findings' class='report-section' open>" in report
    status, fragment = _request(server, f"/api/report-fragment?run={job['run']}")
    assert status == 200, fragment
    assert "id='findings'" in fragment
    # The workspace's report tabs show a section by id, so each must sit directly
    # under the mount and the standalone report's section menu must stay out.
    assert fragment.startswith("<div class='report-mount embedded'")
    assert "<details id='review-evidence'" in fragment
    # The run summary is shown on Findings only, and the evidence carries the cost.
    assert "<div class='overview complete'>" in fragment
    assert "<div class='fact tab-only'><dt>Model usage</dt>" in fragment
    assert "<nav" not in fragment
    assert "<header class='topbar'>" not in fragment
    assert "<details id='review-evidence' class='report-section'>" in report
    assert "<details id='draft-comments' class='report-section'>" in report
    assert "<summary>Markdown source</summary>" in report
    assert "data-post-finding='F1'" in report
    assert "Review complete" in report
    assert " data-posting-available>" in report
    assert embedded_headers["X-Frame-Options"] == "SAMEORIGIN"
    assert (
        embedded_headers["Content-Security-Policy"]
        == "frame-ancestors 'self'; sandbox allow-scripts"
    )
    status, drafts = _request(server, f"/api/drafts?run={job['run']}")
    assert status == 200, drafts
    assert drafts["comments"][0]["placement"] == "app.py:6"
    assert drafts["destination"] == "acme/demo#123"
    assert drafts["url"] == "https://github.com/acme/demo/pull/123"
    assert drafts["posted_at"] is None

    edit = (
        "Please **guard** division by zero.\n\n"
        "```suggestion\n    return 0\n```\n\n"
        "| Condition | Return |\n| --- | ---: |\n| `y == 0` | 0 |\n\n"
        '<img src="https://example.com/raw.png">\n\n'
        "![Diagram](https://example.com/diagram.png)\n\n"
        "[Unsafe](javascript:alert(1)) [Relative](/workspace.js) "
        "[Docs](https://example.com/guide)"
    )
    main_comment = "**Thanks for the update.** I found one issue to address."
    selection = {"run": job["run"], "bodies": {"F1": edit}, "review_body": main_comment}
    status, draft_preview = _request(server, "/api/render-markdown", {"source": edit})
    assert status == 200, draft_preview
    assert "Please <strong>guard</strong> division by zero." in draft_preview["html"]
    assert "<img" not in draft_preview["html"]

    status, preview = _request(server, "/api/preview-post", selection)
    assert status == 200, preview
    assert main_comment in preview["markdown"]
    assert edit in preview["markdown"]
    rendered = preview["html"]
    assert "<strong>Thanks for the update.</strong>" in rendered
    assert "Please <strong>guard</strong> division by zero." in rendered
    assert 'data-language="Suggestion · Python"' in rendered
    assert (
        '<code class="language-suggestion">    <span class="syn-keyword">return</span>' in rendered
    )
    assert '<span class="syn-literal">0</span>\n</code></pre>' in rendered
    assert '<th class="align-right">Return</th>' in rendered
    assert "<img" not in rendered and "&lt;img" in rendered
    assert "<p>Diagram</p>" in rendered
    assert 'href="javascript:' not in rendered and 'href="/workspace.js"' not in rendered
    assert 'href="https://example.com/guide" target="_blank" rel="noopener noreferrer"' in rendered
    assert posted == []
    assert (
        _request(server, "/api/cancel-post", {"run": job["run"], "approval": preview["approval"]})[
            0
        ]
        == 200
    )
    assert (
        _request(server, "/api/post", {"run": job["run"], "approval": preview["approval"]})[0]
        == 400
    )
    assert posted == []

    status, preview = _request(server, "/api/preview-post", selection)
    assert status == 200, preview
    head = current["head"]
    current["head"] = "changed"
    assert (
        _request(server, "/api/post", {"run": job["run"], "approval": preview["approval"]})[0]
        == 400
    )
    assert posted == []
    current["head"] = head

    status, preview = _request(server, "/api/preview-post", selection)
    assert status == 200, preview
    status, delivered = _request(
        server, "/api/post", {"run": job["run"], "approval": preview["approval"]}
    )
    assert status == 200 and delivered["posted"] is True
    assert len(posted) == 1
    status, drafts = _request(server, f"/api/drafts?run={job['run']}")
    assert status == 200
    assert drafts["posted_at"] == delivered["posted_at"]
    delivery = _request(server, "/api/status")[1]["runs"][0]["delivery"]
    assert delivery["state"] == "posted"
    assert delivery["action"] == "Comment"
    assert delivery["at"] == delivered["posted_at"]

    assert posted[0]["event"] == "COMMENT"
    assert posted[0]["commit_id"] == head
    assert posted[0]["body"] == main_comment
    assert posted[0]["comments"] == [{"path": "app.py", "line": 6, "side": "RIGHT", "body": edit}]
    assert (
        _request(server, "/api/post", {"run": job["run"], "approval": preview["approval"]})[0]
        == 400
    )
    assert len(posted) == 1


@pytest.mark.parametrize("fail", [False, True])
def test_stop_during_direct_start_skips_the_review(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    entered = Event()
    release = Event()
    original = workspace.pr.resolve

    def paused(*args):
        entered.set()
        assert release.wait(5)
        if fail:
            raise RuntimeError("PR lookup failed")
        return original(*args)

    monkeypatch.setattr(workspace.pr, "resolve", paused)
    try:
        assert (
            _request(server, "/api/start", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
        )
        assert entered.wait(5)
        assert _request(server, "/api/stop", {"tab": 1})[0] == 200
        tab = server.workspace.tabs[1]
        assert tab.job["status"] == "stopped"
        worker = tab.worker
        assert worker is not None
        if fail:
            options = {"tab": 1, "kind": "branch", "target": "feature", "tool": "claude"}
            assert _request(server, "/api/preview", options)[0] == 202
            assert worker in server.workspace._workers
    finally:
        release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    _wait_for_worker(server)
    assert tab.job["status"] == ("ready" if fail else "stopped")
    assert store.run_ids(server.workspace.root) == []


def test_direct_start_runs_once_without_a_preview(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(run_id: int) -> None:
        raise OSError("Run list unavailable")

    monkeypatch.setattr(server.workspace, "_run", unavailable)
    options = {"tab": 1, "target": "123", "tool": "claude"}
    assert _request(server, "/api/start", options)[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert job["status"] == "done", job
    assert store.run_ids(server.workspace.root) == [job["run"]]


def test_cross_repository_preview_refreshes_launch_snapshot_before_start(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = server.workspace.root
    target = workspace.pr.resolve(root, "123")
    target.cross_repository = True
    monkeypatch.setattr(workspace.pr, "resolve", lambda *_args: target)
    launch_file = root / "launch-only.txt"
    launch_file.write_text("reviewed launch context\n", encoding="utf-8")
    git("add", launch_file.name, cwd=root)
    git("commit", "-qm", "Record launch context", cwd=root)
    launch_revision = git("rev-parse", "HEAD", cwd=root).strip()
    options = {"tab": 1, "target": "123", "tool": "claude"}
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server)
    tab = server.workspace.tabs[1]
    assert tab.job["status"] == "ready" and tab.prepared is not None
    (snapshot,) = tab.prepared.config.extra_repos
    assert snapshot.source_root == root and snapshot.revision == launch_revision
    assert f"Read-only context: {root.name}@{launch_revision[:12]}" in tab.job["brief"]["access"]

    launch_file.write_text("new launch context\n", encoding="utf-8")
    git("add", launch_file.name, cwd=root)
    git("commit", "-qm", "Advance launch context after preview", cwd=root)

    def ask(request: AskRequest, **kwargs: Any) -> AskResult:
        if request.allow_skills:
            (source,) = (
                path for path in request.readable_dirs if (path / launch_file.name).is_file()
            )
            assert (source / launch_file.name).read_text(encoding="utf-8") == "new launch context\n"
        return _ask(request, **kwargs)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=ask))
    assert _request(server, "/api/start", {"tab": 1, "preview": tab.job["preview"]})[0] == 202
    _wait_for_worker(server)
    assert tab.job["status"] == "done", tab.job
    assert "related repositories" in tab.job["refresh"]


def test_browser_report_distinguishes_incomplete_and_unverified_runs(server: ReviewServer) -> None:
    status, _ = _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})
    assert status == 202
    _wait_for_worker(server)
    prepared = server.workspace.tabs[1].prepared
    assert prepared is not None
    run = pipeline.prepare_run(
        repo_root=server.workspace.root,
        target=prepared.target,
        config=prepared.config,
        plan=prepared.plan,
        inputs=prepared.inputs,
    )
    resume_command = f"magoo resume {run.id}"

    def inspect(*, embedded: bool = True) -> str:
        status, opened = _request(server, "/api/open-report", {"run": run.id, "embedded": embedded})
        assert status == 200, opened
        status, report = _request(server, opened["url"], token=False)
        assert status == 200, report
        assert "id='findings'" not in report
        assert "id='draft-comments'" not in report
        assert " data-posting-available>" not in report
        return str(report)

    assert "<h1>Review starting</h1>" in inspect()
    journal = store.EventLog(run.events, run_id=str(run.id))
    journal.emit(EventType.CONVERSATION_STARTED)
    journal.emit(EventType.TURN_STARTED, phase="reviewer", participant="reviewer", turn="t1")
    with store.run_lock(run, "review"):
        run.update_state(status="running")
        active = inspect()
        assert "<h1>Review in progress</h1>" in active
        assert "Last recorded stage · Reviewer" in active
        assert resume_command not in active
        assert _request(server, "/api/status")[1]["runs"][0]["status"] == "running"

    # The process lock disappeared while the worker's saved state stayed running.
    state_before = run.state.read_bytes()
    events_before = run.events.read_bytes()
    for embedded in (True, False):
        interrupted = inspect(embedded=embedded)
        assert "<h1>Review interrupted</h1>" in interrupted
        assert "exited before recording a final result" in interrupted
        assert "Last recorded stage · Reviewer" in interrupted
        assert "Stage receipts have not been saved (<code>receipts.json</code>)" in interrupted
        assert f"<code>{resume_command}</code>" in interrupted
        assert f"data-copy='&quot;{resume_command}&quot;'" in interrupted
    row = _request(server, "/api/status")[1]["runs"][0]
    assert row["status"] == "interrupted" and row["resume_command"] == resume_command
    assert run.state.read_bytes() == state_before
    assert run.events.read_bytes() == events_before

    run.update_state(status="stopped", reason="Stopped by <operator>")
    stopped = inspect()
    assert "<h1>Review stopped</h1>" in stopped
    assert "Stopped by &lt;operator&gt;" in stopped
    assert resume_command not in stopped

    gate_reason = "Required reviewer receipt did not record a result."
    RunReceipts(recipe=prepared.plan.recipe, reasons=[gate_reason]).write(run)
    run.update_state(status="failed", reason="The reviewer tool exited early.")
    failed = inspect()
    assert "<h1>Review failed</h1>" in failed
    # With no Findings tab, the summary is the only place that explains why.
    assert "class='overview'" in failed and "overview complete" not in failed
    assert "The reviewer tool exited early." in failed
    assert gate_reason in failed

    run.update_state(exit_code=4)
    assert "<h1>Review gate failed</h1>" in inspect()
    assert _request(server, "/api/status")[1]["runs"][0]["gate_heading"] == "Review gate failed"

    run.update_state(status="done", reason=None)
    unverified = inspect()
    assert "<h1>Review could not be verified</h1>" in unverified
    assert gate_reason in unverified
    assert _request(server, f"/api/drafts?run={run.id}")[0] == 400

    run.receipts.write_text("invalid JSON", encoding="utf-8")
    assert "Stage receipts could not be read (<code>receipts.json</code>)" in inspect()
    run.receipts.unlink()
    assert "Stage receipts have not been saved (<code>receipts.json</code>)" in inspect()


@pytest.mark.parametrize(
    ("outcome", "heading", "evidence"),
    [
        (
            "unconfirmed",
            "Review finished · posting blocked",
            "Could not establish the &lt;caller&gt;.",
        ),
        (
            "bad evidence",
            "Final challenge evidence could not be verified",
            "Evidence verification failed",
        ),
        (
            "incomplete",
            "Final challenge left blocking findings unconfirmed",
            "Could not establish the &lt;caller&gt;.",
        ),
    ],
)
def test_browser_surfaces_final_challenge_blockers(
    server: ReviewServer,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    heading: str,
    evidence: str,
) -> None:
    def ask(request: AskRequest, **kwargs: Any) -> AskResult:
        if "Final Challenge (Phase 9)" not in request.prompt:
            return _ask(request, **kwargs)
        payload = _final_challenge_payload(request.prompt)
        verdict = payload["verdicts"][0]
        if outcome == "bad evidence":
            verdict["depends_on_outside_diff"] = True
        else:
            verdict.update(
                verdict="unconfirmed", priority=None, evidence="Could not establish the <caller>."
            )
            payload["review_complete"] = outcome != "incomplete"
        return _ok_result(request, payload)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=ask))
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)

    status = _request(server, "/api/status")[1]
    job = status["tabs"][0]
    assert job["status"] == "failed" and job["exit_code"] == 4 and job["resumable"]
    assert job["gate_heading"] == status["runs"][0]["gate_heading"] == heading
    run_id = job["run"]
    opened = _request(server, "/api/open-report", {"run": run_id, "embedded": True})[1]
    report = _request(server, opened["url"], token=False)[1]
    overview = report.split("<div class='overview'>", 1)[1].split("<details id='", 1)[0]
    assert f"<h1>{heading}</h1>" in overview
    assert "F1 (P1) · Division by zero in div()" in overview
    assert evidence in overview
    assert "href='#artifact-final-challenge'" in overview
    assert " data-posting-available>" not in report
    assert "id='draft-comments'" not in report
    status_code, fragment = _request(server, f"/api/report-fragment?run={run_id}")
    assert status_code == 200 and overview in fragment
    assert " data-posting-available>" not in fragment
    assert _request(server, f"/api/drafts?run={run_id}")[0] == 400
    assert (
        _request(server, "/api/preview-post", {"run": run_id, "bodies": {"F1": "Draft"}})[0] == 400
    )

    if outcome == "unconfirmed":
        run = store.find_run(server.workspace.root, run_id)
        receipts = store.read_json(run.receipts)
        receipts["final_challenge"].pop("review_complete")
        receipts["final_challenge"].pop("blockers")
        store.write_json(run.receipts, receipts)
        saved_heading = "Final challenge left blocking findings unconfirmed"
        assert _request(server, "/api/status")[1]["runs"][0]["gate_heading"] == saved_heading
        assert f"<h1>{saved_heading}</h1>" in _request(server, opened["url"], token=False)[1]


def test_a_rejected_report_explains_itself_and_offers_the_correction(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ask(request: AskRequest, **kwargs: Any) -> AskResult:
        if "Final Challenge (Phase 9)" not in request.prompt:
            return _ask(request, **kwargs)
        payload = _final_challenge_payload(request.prompt)
        payload["review_complete"] = False
        payload["summary"] = "**F2** was confirmed but the report leaves it out."
        return _ok_result(request, payload)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=ask))
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)

    job = _request(server, "/api/status")[1]["tabs"][0]
    assert job["gate_heading"] == "Final challenge rejected this report"
    assert job["report_rejected"] and job["resumable"]
    opened = _request(server, "/api/open-report", {"run": job["run"], "embedded": True})[1]
    report = _request(server, opened["url"], token=False)[1]
    overview = report.split("<div class='overview'>", 1)[1].split("<details id='", 1)[0]
    assert "This is not a decision about your code." in overview
    assert "<strong>F2</strong> was confirmed" in overview
    assert "Final challenge did not pass" not in overview


def test_preview_estimates_only_comparable_uninterrupted_runs(server: ReviewServer) -> None:
    options = {"tab": 1, "target": "123", "tool": "claude"}
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server)
    review = server.workspace.tabs[1].prepared
    assert review is not None
    plan = review.plan
    root = server.workspace.root

    def history(
        seconds: int,
        *,
        partial_cost: bool = False,
        resumed: bool = False,
        different: bool = False,
        unmatched: bool = False,
    ) -> None:
        folder = store.create_run(root)
        saved = plan.dump()
        if different:
            saved["seats"][0]["model"] = "another-model"
        store.write_json(folder.plan, saved)
        folder.update_state(status="done")
        lines = []

        def emit(event: EventType, offset: int = 0, **data: Any) -> None:
            ts = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset)
            lines.append(
                ConversationEvent(
                    run_id=str(folder.id), seq=len(lines) + 1, ts=ts, type=event, data=data
                ).model_dump_json()
            )

        emit(EventType.CONVERSATION_STARTED)
        if resumed:
            emit(EventType.CONVERSATION_CONTINUED)
        for i in range(len(plan.seats) + 1):
            emit(EventType.TURN_STARTED, attempt_id=str(i))
            emit(
                EventType.TURN_FINISHED,
                attempt_id="other" if unmatched and not i else str(i),
                status="failed" if not i else "ok",
                usage={} if partial_cost and not i else {"reported_cost_usd": 0.25},
            )
        emit(EventType.CONVERSATION_FINISHED, seconds, status="done")
        emit(
            EventType.TURN_FINISHED,
            seconds + 1,
            attempt_id="discussion",
            usage={"reported_cost_usd": 99},
        )
        folder.events.write_text("\n".join(lines) + "\n")

    history(15)
    history(25, partial_cost=True)
    history(35, unmatched=True)
    history(75, different=True)
    history(100, resumed=True)
    expected = estimate(root, plan)
    assert expected["samples"] == 3 and expected["seconds"] == 25
    assert expected["cost_samples"] == 1 and expected["usd"] == 1.5
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server)
    assert server.workspace.review_tabs()[0]["brief"]["estimate"] == expected


def test_browser_resumes_an_incomplete_run_from_its_completed_stages(
    server: ReviewServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    stages: list[str] = []
    challenger_down = Event()
    challenger_down.set()

    def flaky_ask(request: AskRequest, **kwargs: Any) -> AskResult:
        prompt = request.prompt
        if "Phase 5 (Adversarial Challenge)" in prompt:
            stages.append("challenger")
            if challenger_down.is_set():
                return AskResult(
                    status=AskStatus.FAILED,
                    error="quota exceeded",
                    duration_seconds=0.5,
                    provenance=CliProvenance(tool=request.backend.tool, installed_version="1.0.0"),
                    failure_reason=api.FailureReason.RATE_LIMITED,
                    delivery="prompt",
                )
        elif not request.allow_skills or "Phases 2-4" in prompt:
            stages.append("stage 1")
        return _ask(request, **kwargs)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=flaky_ask))
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert job["status"] == "failed" and job["resumable"] is True, job
    steps = {s["phase"]: s for s in job["execution"]["steps"]}
    assert steps["challenger"]["state"] == "failed"
    assert "quota exceeded" in steps["challenger"]["detail"]
    assert steps["reviewer"]["state"] == "passed"
    assert steps["final-challenge"]["state"] == "skipped"
    run_id = job["run"]
    assert "stage 1" in stages and "challenger" in stages
    row = _request(server, "/api/status")[1]["runs"][0]
    assert row["id"] == run_id and row["resumable"] is True
    assert _request(server, "/api/open-report", {"run": run_id})[1]["resumable"] is True

    # Plans saved before owned workspaces cannot resume, so the browser does not offer it.
    run = store.find_run(server.workspace.root, run_id)
    plan = store.read_json(run.plan)
    store.write_json(run.plan, {**plan, "repo_workspace": None})
    assert _request(server, "/api/status")[1]["runs"][0]["resumable"] is False
    assert _request(server, "/api/open-report", {"run": run_id})[1]["resumable"] is False
    status, refused = _request(server, "/api/resume", {"run": run_id})
    assert status == 400 and "can resume" in refused["error"]
    store.write_json(run.plan, plan)
    assert _request(server, "/api/resume", {"run": 999})[0] == 400

    # A run that is already executing in another tab cannot start twice.
    with server.workspace.lock:
        server.workspace.tabs[1].job["status"] = "running"
    status, busy = _request(server, "/api/resume", {"run": run_id})
    assert status == 400 and "already running" in busy["error"]
    with server.workspace.lock:
        server.workspace.tabs[1].job["status"] = "failed"
    assert list(server.workspace.tabs) == [1]

    # Resuming from Runs opens a tab labelled with the run's pull request.
    stages.clear()
    status, resumed = _request(server, "/api/resume", {"run": run_id})
    assert status == 202, resumed
    assert resumed["tab"] == 2 and resumed["run"] == run_id
    assert resumed["status"] == "starting"
    assert resumed["options"]["target"] == "123"
    _wait_for_worker(server, 2)
    job = server.workspace.tabs[2].snapshot()
    assert job["status"] == "failed" and job["resumable"] is True, job
    assert "stage 1" not in stages

    # Resuming in place continues in the same tab and completes the review.
    challenger_down.clear()
    stages.clear()
    status, resumed = _request(server, "/api/resume", {"run": run_id, "tab": 2})
    assert status == 202 and resumed["tab"] == 2, resumed
    _wait_for_worker(server, 2)
    job = server.workspace.tabs[2].snapshot()
    assert job["status"] == "done" and job["resumable"] is False, job
    steps = {s["phase"]: s["state"] for s in job["execution"]["steps"]}
    assert steps["baseline"] == steps["reviewer"] == "reused"
    assert steps["challenger"] == steps["final-challenge"] == "passed"
    assert stages == ["challenger"]
    events = store.read_events(run.events)
    assert sum(event.type == EventType.CONVERSATION_CONTINUED for event in events) == 2
    assert _request(server, "/api/status")[1]["runs"][0]["resumable"] is False
    assert _request(server, "/api/resume", {"run": run_id})[0] == 400


def test_browser_follow_up_rechecks_findings_after_the_pr_moves(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
    repo_with_branch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current, _ = services
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)
    first = server.workspace.review_tabs()[0]["run"]
    status, unchanged = _request(server, f"/api/pr-status?run={first}")
    assert status == 200 and unchanged["moved"] is False, unchanged
    assert _request(server, "/api/open-report", {"run": first})[1]["follow_up"] == "pr"

    # The author pushes a fix, so the reviewed head is no longer the PR's head.
    git("checkout", "-q", "feature", cwd=repo_with_branch)
    (repo_with_branch / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n"
        "    if b == 0:\n        raise ValueError('zero denominator')\n    return a / b\n",
        encoding="utf-8",
    )
    git("commit", "-qam", "guard div", cwd=repo_with_branch)
    git("checkout", "-q", "main", cwd=repo_with_branch)
    moved = branch.resolve(repo_with_branch, "feature")
    moved.kind = "pr"
    moved.label = "#123 Add div"

    def identity(number: int) -> PullRequestIdentity:
        return PullRequestIdentity(
            number, "acme/demo", moved.checkout_ref, moved.trusted_source.revision
        )

    moved.pull_request = identity(123)
    monkeypatch.setattr(workspace.pr, "resolve", lambda root, ref: moved)
    current["head"] = moved.checkout_ref
    status, moved_status = _request(server, f"/api/pr-status?run={first}")
    assert status == 200, moved_status
    assert moved_status["moved"] is True and moved_status["head_moved"] is True
    assert moved_status["current_head"] == moved.checkout_ref
    status, stale = _request(server, "/api/preview-post", {"run": first, "bodies": {"F1": "Fix"}})
    assert status == 400 and "follow-up review of the new commits" in stale["error"]

    status, summary = _request(
        server, "/api/preview-post", {"run": first, "event": "COMMENT", "summary": True}
    )
    assert status == 200, summary
    assert moved_status["reviewed_head"] in summary["markdown"]
    assert moved_status["current_head"] in summary["markdown"]
    assert summary["items"] == 0 and summary["event"] == "COMMENT"
    # A follow-up must point at a completed review of the same pull request.
    assert _request(server, "/api/follow-up", {"tab": 1, "run": 999})[0] == 400
    options = {"tab": 1, "target": "123", "tool": "claude", "prior": 999}
    assert _request(server, "/api/preview", options)[0] == 400
    status, created = _request(server, "/api/new-tab", {})
    other = created["tab"]
    moved.pull_request = identity(124)
    options = {"tab": other, "target": "124", "tool": "claude", "prior": first}
    assert _request(server, "/api/preview", options)[0] == 202
    _wait_for_worker(server, other)
    wrong = server.workspace.tabs[other].snapshot()
    assert wrong["status"] == "failed"
    assert f"Run {first} reviewed acme/demo#123" in wrong["message"]
    moved.pull_request = identity(123)

    # From a tab without the run's settings, the follow-up uses the PR link and saved recipe.
    status, fresh = _request(server, "/api/follow-up", {"tab": other, "run": first})
    assert status == 202, fresh
    assert fresh["options"]["target"] == "https://github.com/acme/demo/pull/123"
    assert fresh["options"]["prior"] == first
    _wait_for_worker(server, other)

    def follow_up_ask(request: AskRequest, **kwargs: Any) -> AskResult:
        prompt = request.prompt
        if "Final Challenge (Phase 9)" in prompt:
            payload = _final_challenge_payload(prompt)
        elif not request.allow_skills:
            payload = {"concerns": [], "no_concerns_reason": "The guard handles zero."}
        elif "Phases 2-4" in prompt:
            payload = _reviewer_payload(list(LENSES), with_finding=False)
        elif "Phase 5 (Adversarial Challenge)" in prompt:
            payload = _challenge_payload([])
        else:
            assert f"Open findings from Run {first}" in prompt
            payload = _reconcile_payload(
                finding_ids=[],
                baseline_id=None,
                prior_verdicts=[
                    {
                        "id": "F1",
                        "verdict": "resolved",
                        "evidence_kind": "quote",
                        "evidence_text": "raise ValueError('zero denominator')",
                        "comment": "Zero guard added.",
                        "same_as_new": [],
                        "objection": None,
                    }
                ],
            )
        return _ok_result(request, payload)

    monkeypatch.setattr(pipeline, "execute_run", partial(pipeline.execute_run, ask=follow_up_ask))

    # In the reviewed run's tab, the follow-up keeps that review's PR reference and settings.
    status, follow = _request(server, "/api/follow-up", {"tab": 1, "run": first})
    assert status == 202, follow
    assert follow["options"] == {
        "target": "123",
        "recipe": "",
        "tool": "claude",
        "model": "",
        "effort": "",
        "prior": first,
    }
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert job["status"] == "ready", job
    assert f"Checking against earlier run: #{first}" in job["plan"]
    assert f"checks whether run {first}'s findings" in job["message"]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert job["status"] == "done", job
    second = job["run"]
    outcome = load_outcome(store.find_run(server.workspace.root, second))
    assert outcome.prior == first
    assert outcome.get("F1").status == "resolved"
    assert _request(server, "/api/reopen", {"run": second, "finding_id": "F1"})[0] == 400
    assert "Verified fix" in server.workspace.report(second)
    assert f"Compare runs {first} → {second}" in server.workspace.report(second)
    assert _request(server, f"/api/pr-status?run={second}")[1]["moved"] is False

    def report(run_id: int) -> str:
        ticket = _request(server, "/api/open-report", {"run": run_id})[1]["url"]
        return str(_request(server, ticket, token=False)[1])

    assert f"Earlier findings from run {first} · 1 resolved · 0 still open" in report(second)
    assert "Earlier findings from run" not in report(first)

    # The approval summary for the follow-up reports the rechecked findings.
    status, drafts = _request(server, f"/api/drafts?run={second}")
    assert status == 200, drafts
    summary = drafts["approval_summary"]["markdown"]
    assert "**Bottom line:** Nothing to change to merge." in summary
    assert "It rechecked 1 finding from the previous review: 1 resolved, 0 still open." in summary
    status, drafts = _request(server, f"/api/drafts?run={first}")
    assert "rechecked" not in drafts["approval_summary"]["markdown"]


def test_browser_offers_inline_drafts_for_findings_beyond_the_saved_cap(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
) -> None:
    _, posted = services
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)
    run_id = server.workspace.review_tabs()[0]["run"]
    run = store.find_run(server.workspace.root, run_id)
    plan = store.read_json(run.plan)
    plan["reporting"]["max_comments"] = 1
    store.write_json(run.plan, plan)
    outcome = load_outcome(run)
    later = outcome.findings[0].model_copy(
        update={"id": "F2", "location": "util.py:2", "suggestion": "    return None"}
    )
    outcome.findings.append(later)
    store.write_json(run.findings_json, outcome.model_dump(mode="json"))
    assert "F2" not in run.comments_draft_md.read_text(encoding="utf-8")

    status, drafts = _request(server, f"/api/drafts?run={run_id}")
    assert status == 200, drafts
    assert drafts["cap"] == 1
    draft = drafts["comments"][1]
    assert draft["placement"] == "util.py:2"
    assert "    return None" in draft["body"]
    status, preview = _request(
        server, "/api/preview-post", {"run": run_id, "bodies": {"F2": draft["body"]}}
    )
    assert status == 200, preview
    assert "#### `util.py:2` (RIGHT)" in preview["markdown"]
    assert "    return None" in preview["markdown"]
    assert "#### `app.py:6`" not in preview["markdown"]
    assert "See the inline review comments." in preview["markdown"]
    assert not posted
    assert _request(server, "/api/post", {"run": run_id, "approval": preview["approval"]})[1][
        "posted"
    ]

    status, preview = _request(
        server,
        "/api/preview-post",
        {"run": run_id, "bodies": {"F1": drafts["comments"][0]["body"]}},
    )
    assert status == 200, preview
    assert "#### `app.py:6` (RIGHT)" in preview["markdown"]
    assert "#### `util.py:2`" not in preview["markdown"]
    assert _request(server, "/api/post", {"run": run_id, "approval": preview["approval"]})[1][
        "posted"
    ]
    assert len(posted) == 2
    assert [review["body"] for review in posted] == ["See the inline review comments."] * 2


def test_review_tabs_run_concurrently_with_separate_cancellation_and_previews(
    server: ReviewServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = pipeline.execute_run
    entered = Condition()
    reviews: dict[int, store.RunFolder] = {}
    release = Event()

    def gated_review(run: store.RunFolder, **kwargs: Any) -> pipeline.SessionResult:
        # Several seats can reach the provider together for a single review.
        def ask(request: AskRequest, **options: Any) -> AskResult:
            if not request.allow_skills:
                with entered:
                    reviews[run.id] = run
                    entered.notify()
                assert release.wait(15)
            return _ask(request, **options)

        return execute(run, ask=ask, **kwargs)

    monkeypatch.setattr(pipeline, "execute_run", gated_review)
    status, second = _request(server, "/api/new-tab", {})
    assert status == 201
    second_tab = second["tab"]
    try:
        for tab, ref in ((1, "123"), (second_tab, "https://github.com/acme/demo/pull/123")):
            assert (
                _request(server, "/api/preview", {"tab": tab, "target": ref, "tool": "claude"})[0]
                == 202
            )
            _wait_for_worker(server, tab)
        first, second = server.workspace.review_tabs()
        assert first["preview"] != second["preview"]
        assert (
            _request(server, "/api/start", {"tab": second_tab, "preview": first["preview"]})[0]
            == 400
        )
        for job in (first, second):
            assert (
                _request(server, "/api/start", {"tab": job["tab"], "preview": job["preview"]})[0]
                == 202
            )

        with entered:
            ready = entered.wait_for(lambda: len(reviews) == 2, timeout=10)
            runs = list(reviews.values())
        if not ready:
            states = [
                (tab["tab"], tab["status"], tab.get("message"))
                for tab in server.workspace.review_tabs()
            ]
            pytest.fail(f"Both reviews must reach the provider together, got {states}")
        assert all(run.worktree.is_dir() for run in runs)
        assert _request(server, "/api/close-tab", {"tab": 1})[0] == 400
        assert _request(server, "/api/stop", {"tab": 1})[0] == 200
        first, second = server.workspace.review_tabs()
        assert first["status"] == "stopping"
        assert second["status"] == "running"
    finally:
        release.set()

    for tab in (1, second_tab):
        _wait_for_worker(server, tab)
    first, second = server.workspace.review_tabs()
    assert [first["status"], second["status"]] == ["stopped", "done"]
    assert "interrupted by user" in first["message"]
    assert all(not run.worktree.exists() for run in runs)
    assert _request(server, "/api/close-tab", {"tab": 1})[1]["tabs"] == [second]
    assert {run["id"] for run in server.workspace.runs()} == {first["run"], second["run"]}

    assert (
        _request(server, "/api/preview", {"tab": second_tab, "target": "123", "tool": "claude"})[0]
        == 202
    )
    _wait_for_worker(server, second_tab)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": second_tab, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server, second_tab)
    latest = server.workspace.review_tabs()[0]
    assert latest["status"] == "done"

    approvals = []
    for review in (second, latest):
        status, preview = _request(
            server, "/api/preview-post", {"run": review["run"], "bodies": {"F1": "Edited"}}
        )
        assert status == 200, preview
        approvals.append({"run": review["run"], "approval": preview["approval"]})
    assert _request(server, "/api/cancel-post", approvals[0])[0] == 200
    assert _request(server, "/api/post", approvals[0])[0] == 400
    assert _request(server, "/api/post", approvals[1])[1]["posted"]


def test_browser_preselects_only_p0_and_p1_while_allowing_explicit_p2_delivery(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
) -> None:
    _, posted = services
    assert (
        _request(
            server,
            "/api/preview",
            {"tab": 1, "target": "123", "recipe": "standard", "tool": "claude"},
        )[0]
        == 202
    )
    _wait_for_worker(server)
    job = _request(server, "/api/status")[1]["tabs"][0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)
    run_id = _request(server, "/api/status")[1]["tabs"][0]["run"]

    run = store.find_run(server.workspace.root, run_id)
    outcome = store.read_json(run.findings_json)
    p1 = outcome["findings"][0]
    p2_inline = {**p1, "id": "F2", "priority": "P2", "title": "P2 cleanup", "location": "util.py:2"}
    p2_body = {
        **p1,
        "id": "F3",
        "priority": "P2",
        "title": "P2 body note",
        "location": "app.py:200",
    }
    outcome["findings"] = outcome["raw_findings"] = [p1, p2_inline, p2_body]
    store.write_json(run.findings_json, outcome)

    status, drafts = _request(server, f"/api/drafts?run={run_id}")
    assert status == 200, drafts
    by_id = {item["id"]: item for item in drafts["comments"]}
    assert by_id["F1"]["preselected"] is True
    assert by_id["F2"]["preselected"] is False
    assert by_id["F2"]["placement"] == "util.py:2"
    assert by_id["F3"]["preselected"] is False
    assert by_id["F3"]["placement"] == "Review body note"

    # Explicitly selecting a P2 posts it cleanly.
    status, preview = _request(
        server, "/api/preview-post", {"run": run_id, "bodies": {"F2": by_id["F2"]["body"]}}
    )
    assert status == 200, preview
    status, delivered = _request(
        server, "/api/post", {"run": run_id, "approval": preview["approval"]}
    )
    assert status == 200 and delivered["posted"] is True
    assert len(posted) == 1
    assert posted[0]["comments"] == [
        {"path": "util.py", "line": 2, "side": "RIGHT", "body": by_id["F2"]["body"]}
    ]


def test_browser_comment_only_still_requires_content_and_confirmed_preview(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
) -> None:
    _, posted = services
    assert _request(server, "/api/start", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    run_id = server.workspace.review_tabs()[0]["run"]
    request = {"run": run_id, "event": "COMMENT", "bodies": {}, "review_body": "   "}
    assert _request(server, "/api/preview-post", request)[0] == 400
    request["review_body"] = "Thanks for covering this!"
    status, preview = _request(server, "/api/preview-post", request)
    assert status == 200 and preview["items"] == 0
    assert "Thanks for covering this!" in preview["markdown"]
    assert not posted
    confirmation = {"run": run_id, "approval": preview["approval"]}
    assert _request(server, "/api/post", confirmation)[1]["posted"] is True
    assert _request(server, "/api/post", confirmation)[0] == 400
    assert len(posted) == 1
    assert posted[0]["event"] == "COMMENT" and posted[0]["comments"] == []
    assert posted[0]["body"] == request["review_body"]


def test_browser_explicit_approve_clean_run_and_request_changes_confirmation(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
) -> None:
    _, posted = services
    assert (
        _request(
            server,
            "/api/preview",
            {"tab": 1, "target": "123", "recipe": "standard", "tool": "claude"},
        )[0]
        == 202
    )
    _wait_for_worker(server)
    job = _request(server, "/api/status")[1]["tabs"][0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server)
    run_id = _request(server, "/api/status")[1]["tabs"][0]["run"]

    # The comment editor gets a preview of the approval summary, with the run's open finding.
    status, drafts = _request(server, f"/api/drafts?run={run_id}")
    assert status == 200, drafts
    summary = drafts["approval_summary"]
    assert summary["markdown"].startswith(
        "**Verdict:** Approve\n**Bottom line:** 1 finding to fix before merge. "
        "P0: 0 · P1: 1 · P2: 0\n**Summary:** Magoo reviewed commit `"
    )
    assert "**How Magoo reviewed this**\n- Recipe `standard`\n" in summary["markdown"]
    assert "<strong>Verdict:</strong> Approve" in summary["html"]

    # Previewing a different action invalidates the earlier approval token and changes the digest.
    status, comment_preview = _request(
        server,
        "/api/preview-post",
        {"run": run_id, "bodies": {"F1": "Please fix."}, "event": "COMMENT"},
    )
    assert status == 200 and comment_preview["event"] == "COMMENT"
    status, rc_preview = _request(
        server,
        "/api/preview-post",
        {"run": run_id, "bodies": {"F1": "Please fix."}, "event": "REQUEST_CHANGES"},
    )
    assert status == 200 and rc_preview["event"] == "REQUEST_CHANGES"
    assert rc_preview["digest"] != comment_preview["digest"]
    assert (
        _request(server, "/api/post", {"run": run_id, "approval": comment_preview["approval"]})[0]
        == 400
    )
    status, delivered = _request(
        server, "/api/post", {"run": run_id, "approval": rc_preview["approval"]}
    )
    assert status == 200 and delivered["posted"] is True
    assert posted[-1]["event"] == "REQUEST_CHANGES"

    # Clean run (zero open findings) can be explicitly approved with zero inline comments.
    run = store.find_run(server.workspace.root, run_id)
    outcome = store.read_json(run.findings_json)
    held = outcome["findings"][0]
    outcome["findings"] = outcome["raw_findings"] = []
    outcome["status"] = "clean"
    store.write_json(run.findings_json, outcome)

    status, approve_preview = _request(
        server,
        "/api/preview-post",
        {"run": run_id, "bodies": {}, "review_body": "Clean review.", "event": "APPROVE"},
    )
    assert status == 200, approve_preview
    assert approve_preview["event"] == "APPROVE"
    assert approve_preview["items"] == 0
    status, approved = _request(
        server, "/api/post", {"run": run_id, "approval": approve_preview["approval"]}
    )
    assert status == 200 and approved["posted"] is True
    assert posted[-1]["event"] == "APPROVE"
    assert posted[-1]["comments"] == []
    assert posted[-1]["body"] == "Clean review."

    # With the summary option, the main comment comes first and the summary follows.
    status, drafts = _request(server, f"/api/drafts?run={run_id}")
    clean_summary = drafts["approval_summary"]["markdown"]
    assert "**Bottom line:** Nothing to change to merge. P0: 0 · P1: 0 · P2: 0" in clean_summary
    assert "and found no open issues." in clean_summary
    status, summary_preview = _request(
        server,
        "/api/preview-post",
        {"run": run_id, "review_body": "Clean review.", "event": "APPROVE", "summary": True},
    )
    assert status == 200, summary_preview
    assert summary_preview["digest"] != approve_preview["digest"]
    assert "**Verdict:** Approve" in summary_preview["markdown"]
    status, approved = _request(
        server, "/api/post", {"run": run_id, "approval": summary_preview["approval"]}
    )
    assert status == 200 and approved["posted"] is True
    assert posted[-1]["body"] == f"Clean review.\n\n---\n\n{clean_summary}"
    status, summary_only = _request(
        server, "/api/preview-post", {"run": run_id, "event": "APPROVE", "summary": True}
    )
    assert status == 200, summary_only
    assert _request(server, "/api/post", {"run": run_id, "approval": summary_only["approval"]})[1][
        "posted"
    ]
    assert posted[-1]["body"] == clean_summary

    # Without the summary option, the clean-run approval sends no findings and no main comment.
    status, bare_preview = _request(
        server, "/api/preview-post", {"run": run_id, "event": "APPROVE"}
    )
    assert status == 200, bare_preview
    assert bare_preview["event"] == "APPROVE" and bare_preview["items"] == 0
    status, approved = _request(
        server, "/api/post", {"run": run_id, "approval": bare_preview["approval"]}
    )
    assert status == 200 and approved["posted"] is True
    assert posted[-1] == {
        "event": "APPROVE",
        "commit_id": posted[-2]["commit_id"],
        "body": "",
        "comments": [],
    }

    # A finding held back by reporting policy keeps the summary from reading as clean.
    outcome["raw_findings"] = [held]
    outcome["held_back"] = [{"finding": held, "reason": "confidence 0.5 is below 0.8"}]
    store.write_json(run.findings_json, outcome)
    status, drafts = _request(server, f"/api/drafts?run={run_id}")
    assert status == 200, drafts
    held_summary = drafts["approval_summary"]["markdown"]
    assert "**Bottom line:** 1 finding to fix before merge. P0: 0 · P1: 1" in held_summary
    assert "The reporting policy held back 1 finding." in held_summary
    (draft,) = drafts["comments"]
    assert draft["id"] == held["id"] and not draft["preselected"]
    assert draft["held_reason"] == "confidence 0.5 is below 0.8"
    assert "Nothing to change to merge." not in held_summary


def test_browser_thread_overlaps_and_explicit_thread_reply_confirmation(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from magoo.report.threads import ReviewThread, ThreadReply

    current, posted = services
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server, 1)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server, 1)
    run_id = server.workspace.review_tabs()[0]["run"]

    thread = ReviewThread(
        thread_id="PRRT_ui_1",
        url="https://github.com/acme/demo/pull/123#discussion_r99",
        path="app.py",
        line=6,
        original_line=6,
        is_resolved=True,
        is_outdated=False,
        author="reviewer",
        excerpt="Division by zero in div() when denominator b is 0.",
    )
    monkeypatch.setattr(
        walk,
        "fetch_delivery_snapshot",
        lambda _root, _identity: walk.DeliverySnapshot(
            current["head"], current["base"], [], [], [thread]
        ),
    )
    replies_sent: list[list[ThreadReply]] = []
    monkeypatch.setattr(
        walk,
        "post_thread_replies",
        lambda _root, _identity, replies, **_kw: replies_sent.append(list(replies)),
    )
    # Disable semantic network call in workspace test by falling back to heuristic overlap.
    from magoo.report import threads as threads_mod

    orig_detect = threads_mod.detect_thread_overlaps
    monkeypatch.setattr(
        threads_mod,
        "detect_thread_overlaps",
        lambda drafts, threads, **kw: orig_detect(drafts, threads, **{**kw, "semantic": False}),
    )

    status, overlap_resp = _request(server, f"/api/overlaps?run={run_id}")
    assert status == 200, overlap_resp
    f1_overlaps = overlap_resp["overlaps"]["F1"]
    assert len(f1_overlaps) == 1
    assert f1_overlaps[0]["thread_id"] == "PRRT_ui_1"
    assert f1_overlaps[0]["state"] == "resolved"
    assert "Historical thread" in f1_overlaps[0]["context_note"]

    # Rejects putting F1 in both new bodies and replies.
    conflict_status, _ = _request(
        server,
        "/api/preview-post",
        {
            "run": run_id,
            "bodies": {"F1": "New draft"},
            "replies": {"F1": {"thread_id": "PRRT_ui_1", "body": "Reply text"}},
        },
    )
    assert conflict_status == 400

    # Preview and confirm explicit reply on existing thread.
    status, preview = _request(
        server,
        "/api/preview-post",
        {
            "run": run_id,
            "bodies": {},
            "replies": {"F1": {"thread_id": "PRRT_ui_1", "body": "Still reproduces on this head."}},
        },
    )
    assert status == 200, preview
    assert preview["replies"] == 1
    assert "Reply on existing thread (resolved)" in preview["markdown"]

    status, delivered = _request(
        server, "/api/post", {"run": run_id, "approval": preview["approval"]}
    )
    assert status == 200 and delivered["posted"] is True
    assert posted == []
    assert len(replies_sent) == 1
    assert replies_sent[0][0].thread_id == "PRRT_ui_1"
    assert replies_sent[0][0].body == "Still reproduces on this head."


def test_browser_discuss_and_apply_official_revision_rechecks_gate_and_invalidates_preview(
    server: ReviewServer,
    services: tuple[dict[str, str], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current, _posted = services
    assert _request(server, "/api/preview", {"tab": 1, "target": "123", "tool": "claude"})[0] == 202
    _wait_for_worker(server, 1)
    job = server.workspace.review_tabs()[0]
    assert _request(server, "/api/start", {"tab": 1, "preview": job["preview"]})[0] == 202
    _wait_for_worker(server, 1)
    run_id = server.workspace.review_tabs()[0]["run"]

    # Create a pending post preview before revising the finding.
    status, drafts_before = _request(server, f"/api/drafts?run={run_id}")
    assert status == 200 and drafts_before["comments"][0]["priority"] == "P1"
    status, preview_before = _request(
        server,
        "/api/preview-post",
        {"run": run_id, "bodies": {"F1": drafts_before["comments"][0]["body"]}},
    )
    assert status == 200 and preview_before["approval"]

    def fake_discuss_and_gate(request: AskRequest, **_kwargs: object) -> AskResult:
        if "Final Challenge (Phase 9)" in request.prompt:
            return _ok_result(
                request,
                {
                    "verdicts": [
                        {
                            "id": "F1",
                            "verdict": "confirmed",
                            "priority": "P2",
                            "evidence": "Verified downgrade to P2.",
                            "depends_on_outside_diff": False,
                            "code_evidence": [],
                        }
                    ],
                    "review_complete": True,
                    "summary": "Gate passed after downgrade.",
                },
            )
        assert "Is b guaranteed non-zero?" in request.prompt
        assert "Reviewer asked for an explicit guard" in request.prompt
        return _ok_result(
            request,
            {
                "verdict": "reprioritize",
                "priority": "P2",
                "challenge": "Low impact because helper is internal.",
                "plausibility": "Possible.",
                "dominance": "Standalone.",
                "specificity": "Introduced.",
                "rationale": "Downgrade to P2.",
                "depends_on_outside_diff": False,
                "code_evidence": [],
                "proposed_draft": "Optional guard for `b == 0`.",
            },
        )

    orig_discuss = pipeline.run_discuss
    orig_apply = pipeline.apply_finding_revision
    monkeypatch.setattr(
        pipeline,
        "run_discuss",
        lambda run, fid, **kw: orig_discuss(run, fid, **{**kw, "ask": fake_discuss_and_gate}),
    )
    monkeypatch.setattr(
        pipeline,
        "apply_finding_revision",
        lambda run, fid, **kw: orig_apply(run, fid, **{**kw, "ask": fake_discuss_and_gate}),
    )

    status, disc = _request(
        server,
        "/api/discuss",
        {
            "thread_context": "Reviewer asked for an explicit guard",
            "run": run_id,
            "finding_id": "F1",
            "question": "Is b guaranteed non-zero?",
            "current_draft": drafts_before["comments"][0]["body"],
        },
    )
    assert status == 200, disc
    assert disc["inspected_revision"] == current["head"]
    assert disc["proposes_official_change"] is True
    assert disc["evidence_verified"] is True
    assert disc["output"]["proposed_draft"] == "Optional guard for `b == 0`."
    assert "<code>b == 0</code>" in disc["suggestion_html"]

    status, rev = _request(
        server,
        "/api/apply-revision",
        {"run": run_id, "finding_id": "F1", "discussion_id": disc["discussion_id"]},
    )
    assert status == 200, rev
    assert rev["applied"] is True
    assert rev["priority"] == "P2"
    assert rev["gate_passed"] is True

    # Earlier post preview approval token was invalidated when the official finding changed.
    stale_post_status, _ = _request(
        server, "/api/post", {"run": run_id, "approval": preview_before["approval"]}
    )
    assert stale_post_status == 400

    # Reloaded drafts show updated P2 priority (not preselected) and applied discussion badge.
    status, drafts_after = _request(server, f"/api/drafts?run={run_id}")
    assert status == 200
    assert drafts_after["comments"][0]["priority"] == "P2"
    assert drafts_after["comments"][0]["preselected"] is False
    assert drafts_after["discussions"]["F1"][-1]["applied"] is True


def test_logo_asset_served_and_permitted_by_csp(server: ReviewServer) -> None:
    headers: dict[str, str] = {}
    status, html = _request(server, "/", token=False, response_headers=headers)
    assert status == 200
    assert "/magoo-logo.png" in html
    assert "img-src 'self'" in headers.get("Content-Security-Policy", "")

    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        connection.request("GET", "/magoo-logo.png", headers={"Host": server.host})
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200
        assert response.getheader("Content-Type") == "image/png"
        assert body.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        connection.close()


def test_lens_library_api_validates_edits_and_deletes(
    server: ReviewServer, repo_with_branch: Path
) -> None:
    lens = {
        "id": "billing",
        "heading": "Billing",
        "instructions": "- Charges match the invoice.",
        "revision": "",
    }
    status, catalog = _request(server, "/api/lens", lens)
    assert status == 200, catalog
    assert catalog["errors"] == []
    saved = catalog["lenses"][0]
    assert (saved["id"], saved["source"]) == ("billing", "draft")
    assert (repo_with_branch / ".magoo" / "lenses" / "billing.yml").is_file()

    status, duplicate = _request(server, "/api/lens", lens)
    assert status == 400
    assert "already exists" in duplicate["error"]
    for bad_id in ("security", "all", "Not A Slug!"):
        status, rejected = _request(server, "/api/lens", {**lens, "id": bad_id})
        assert status == 400, bad_id
        assert rejected["error"]
    status, empty = _request(server, "/api/lens", {**lens, "id": "empty", "instructions": " "})
    assert status == 400
    assert "instructions" in empty["error"]
    assert not (repo_with_branch / ".magoo" / "lenses" / "empty.yml").exists()

    edit = {**lens, "instructions": "- Charges match the contract.", "revision": saved["revision"]}
    status, stale = _request(server, "/api/lens", {**edit, "revision": "stale"})
    assert status == 400
    assert "changed on disk" in stale["error"]
    status, updated = _request(server, "/api/lens", edit)
    assert status == 200, updated
    assert updated["lenses"][0]["instructions"] == "- Charges match the contract."
    assert updated["lenses"][0]["revision"] != saved["revision"]

    status, stale_delete = _request(
        server, "/api/delete-lens", {"id": "billing", "revision": saved["revision"]}
    )
    assert status == 400
    assert "changed on disk" in stale_delete["error"]
    status, missing = _request(server, "/api/delete-lens", {"id": "ghost", "revision": "x"})
    assert status == 400
    assert "not in this checkout" in missing["error"]
    status, removed = _request(
        server,
        "/api/delete-lens",
        {"id": "billing", "revision": updated["lenses"][0]["revision"]},
    )
    assert status == 200, removed
    assert removed["lenses"] == []
    assert _request(server, "/api/lenses", token=False)[0] == 401
    assert _request(server, "/api/lens", lens, token=False)[0] == 401


@pytest.mark.parametrize("kind", ["branch", "local", "staged", "stash"])
def test_managed_target_preview(server: ReviewServer, repo_with_branch: Path, kind: str) -> None:
    ref = "feature"
    if kind != "branch":
        (repo_with_branch / "proposal.md").write_text("New content")
        git("add", "proposal.md", cwd=repo_with_branch)
        if kind == "stash":
            git("stash", "push", cwd=repo_with_branch)
            ref = "stash@{0}"
        else:
            ref = kind
    body = {"tab": 1, "target": ref, "kind": kind, "recipe": "quick", "tool": "claude"}
    if kind == "branch":
        body["base"] = "main"
    status, _ = _request(server, "/api/preview", body)
    assert status == 202
    _wait_for_worker(server)
    review = server.workspace.tabs[1]
    assert review.prepared, review.snapshot()
    scope = review.job["scope"]
    assert scope["files"] == review.prepared.target.files
    if kind in ("local", "staged"):
        assert (scope["staged"], scope["unstaged"], scope["untracked"]) == (1, 0, 0)
    assert review.prepared.plan.post == "never"
    assert review.prepared.target.kind == ("local" if kind == "staged" else kind)
    assert not store.run_ids(repo_with_branch)


def test_a_new_review_starts_with_local_changes_when_no_pull_request_can_load(
    server: ReviewServer, repo_with_branch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def default() -> str:
        return str(_request(server, "/api/config")[1]["default_kind"])

    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
case "$*" in
    "auth token --hostname=github.com" | "auth token --hostname=git.acme.com") echo secret ;;
    *) exit 1 ;;
esac
""")
    gh.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda name: str(gh))
    assert default() == "pr"
    (repo_with_branch / "app.py").write_text("changed = True\n")
    assert default() == "local"
    # A remote that is only a folder has no pull requests.
    git("remote", "add", "origin", str(repo_with_branch), cwd=repo_with_branch)
    assert default() == "local"
    for url, kind in (
        ("https://github.com/acme/demo.git", "pr"),
        ("git@git.acme.com:acme/demo.git", "pr"),
        ("https://gitlab.com/acme/demo.git", "local"),
        ("git@bitbucket.org:acme/demo.git", "local"),
    ):
        git("remote", "set-url", "origin", url, cwd=repo_with_branch)
        assert default() == kind, url
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert default() == "local"


@pytest.mark.parametrize("kind", ["staged", "branch"])
def test_a_local_review_can_be_rechecked_after_fixes(
    server: ReviewServer, repo_with_branch: Path, kind: str
) -> None:
    source = git("show", "feature:app.py", cwd=repo_with_branch)
    if kind == "staged":
        (repo_with_branch / "app.py").write_text(source)
        git("add", "app.py", cwd=repo_with_branch)
    body = {"tab": 1, "target": "feature", "kind": kind, "recipe": "quick", "tool": "claude"}
    assert _request(server, "/api/start", body)[0] == 202
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert job["status"] == "done", job
    run_id = job["run"]
    assert job["follow_up"] == "local"
    assert _request(server, "/api/open-report", {"run": run_id})[1]["follow_up"] == "local"

    status, follow = _request(server, "/api/follow-up", {"tab": 1, "run": run_id})
    assert status == 202, follow
    # Staged changes are often fixed in the working tree before they are staged again.
    assert follow["options"]["kind"] == ("local" if kind == "staged" else kind)
    assert follow["options"]["prior"] == run_id and follow["options"]["tool"] == "claude"
    _wait_for_worker(server)
    job = server.workspace.review_tabs()[0]
    assert job["status"] == "ready", job
    assert f"The changes are the same as in run {run_id}." in job["message"]
    assert f"Checking against earlier run: #{run_id}" in job["plan"]

    if kind == "staged":
        (repo_with_branch / "app.py").write_text(source.replace("a / b", "a / (b or 1)"))
        assert _request(server, "/api/follow-up", {"tab": 1, "run": run_id})[0] == 202
        _wait_for_worker(server)
        message = server.workspace.review_tabs()[0]["message"]
        assert "every uncommitted change" in message
    # An earlier local run cannot anchor a pull request review.
    options = {"tab": 1, "target": "123", "tool": "claude", "prior": run_id}
    assert _request(server, "/api/preview", options)[0] == 400


def test_manual_resolution_revokes_approval_and_reopens(server: ReviewServer) -> None:
    assert _request(server, "/api/start", {"tab": 1, "target": "#123", "tool": "claude"})[0] == 202
    _wait_for_worker(server)
    run_id = server.workspace.review_tabs()[0]["run"]
    body = {"run": run_id, "finding_id": "F1"}
    request = {"run": run_id, "event": "COMMENT", "bodies": {"F1": "Please fix this."}}
    status, preview = _request(server, "/api/preview-post", request)
    assert status == 200
    assert _request(server, "/api/reopen", body)[0] == 400
    assert _request(server, "/api/resolve", body)[0] == 200
    assert server.workspace.review_tabs()[0]["counts"]["manual"] == 1
    _, drafts = _request(server, f"/api/drafts?run={run_id}")
    summary = drafts["approval_summary"]["markdown"]
    assert "manually resolved" in summary and "Nothing to change to merge" not in summary
    assert _request(server, "/api/reopen", body)[0] == 200
    assert _request(server, "/api/reopen", body)[0] == 400
    assert server.workspace.review_tabs()[0]["counts"]["manual"] == 0
    assert "reopened by author" in server.workspace.report(run_id)
    confirmation = {"run": run_id, "approval": preview["approval"]}
    assert _request(server, "/api/post", confirmation)[0] == 400


def test_edited_named_recipe_stays_valid_for_follow_up(
    server: ReviewServer, repo_with_branch: Path
) -> None:
    folder = repo_with_branch / ".magoo/recipes"
    folder.mkdir(parents=True)
    recipe = folder / "team.yml"
    recipe.write_text("name: team\n")
    git("add", ".magoo/recipes/team.yml", cwd=repo_with_branch)
    git("commit", "-m", "Add named recipe", cwd=repo_with_branch)
    recipe.write_text("name: team\n# local edit\n")
    groups = server.workspace.recipes()
    assert "team" not in groups["project"]
    assert ".magoo/recipes/team.yml" in groups["drafts"]
    body = {"tab": 1, "target": "123", "tool": "claude", "recipe": "team"}
    assert _request(server, "/api/preview", body)[0] == 202
    _wait_for_worker(server)
    assert server.workspace.review_tabs()[0]["options"]["recipe"] == "team"
