"""Loopback HTTP transport for the project review workspace."""

from __future__ import annotations

import json
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from crossby.api import icons_script
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from magoo.recipes.form import lens_choices
from magoo.report.markdown import render_markdown
from magoo.report.walk import ReviewEvent
from magoo.session import Page
from magoo.ui.review_requests import ReviewInbox
from magoo.ui.workspace import Workspace


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Tags(_Input):
    login: str = Field(min_length=1, max_length=256)
    url: str = Field(min_length=1, max_length=1024)
    tags: list[str] = Field(max_length=12)


class _Ask(_Input):
    page: Page
    tool: str
    model: str = ""
    effort: str = ""
    question: str = ""


class _Tab(_Input):
    tab: int = Field(gt=0)


class _Review(_Tab):
    target: str = Field(max_length=512)
    kind: Literal["pr", "local", "staged", "branch", "stash"] = "pr"
    base: str = Field(default="", max_length=512)
    recipe: str = ""
    expected_recipe_revision: str | None = None
    tool: str = ""
    model: str = Field(default="", max_length=256)
    effort: str = ""
    prior: int | None = Field(default=None, gt=0)


class _FollowUp(_Tab):
    run: int = Field(gt=0)


class _Start(_Tab):
    preview: str


class _Recipe(_Input):
    name: str
    text: str
    draft: str = ""
    revision: str = ""


class _RecipeYaml(_Input):
    name: str = ""
    form: dict[str, Any]


class _RecipeText(_Input):
    name: str = ""
    text: str


class _RecipeChanges(_RecipeText):
    original: str


class _RecipeCheck(_RecipeText):
    target: str = Field(default="", max_length=512)
    reference: str = ""


class _Lens(_Input):
    id: str
    heading: str
    instructions: str
    revision: str = ""


class _DeleteLens(_Input):
    id: str
    revision: str


class _ReplyTarget(_Input):
    thread_id: str = Field(min_length=1, max_length=256)
    body: str


class _PreviewPost(_Input):
    run: int = Field(gt=0)
    bodies: dict[str, str] = Field(default_factory=dict)
    replies: dict[str, _ReplyTarget] = Field(default_factory=dict)
    review_body: str = ""
    event: ReviewEvent = "COMMENT"
    summary: bool = False


class _Markdown(_Input):
    source: str
    location: str = ""


class _ConfirmPost(_Input):
    run: int = Field(gt=0)
    approval: str


class _Finding(_Input):
    run: int = Field(gt=0)
    finding_id: str


class _Discuss(_Finding):
    question: str = ""
    current_draft: str = ""
    thread_context: str = Field(default="", max_length=6000)


class _ApplyRevision(_Input):
    run: int = Field(gt=0)
    finding_id: str = Field(min_length=1, max_length=64)
    discussion_id: str = Field(min_length=1, max_length=128)


class _OpenReport(_Input):
    run: int = Field(gt=0)
    embedded: bool = False


class _Resume(_Input):
    run: int = Field(gt=0)
    tab: int | None = Field(default=None, gt=0)


_ASSETS = {
    "/": ("magoo.ui", "index.html", "text/html"),
    "/lists.js": ("magoo.ui", "lists.js", "text/javascript"),
    "/lists.css": ("magoo.ui", "lists.css", "text/css"),
    "/ask.css": ("magoo.ui", "ask.css", "text/css"),
    "/reader.js": ("magoo.ui", "reader.js", "text/javascript"),
    "/draft-ask.js": ("magoo.ui", "draft-ask.js", "text/javascript"),
    "/ask.js": ("magoo.ui", "ask.js", "text/javascript"),
    "/marks.js": ("magoo.ui", "marks.js", "text/javascript"),
    "/workspace.css": ("magoo.ui", "workspace.css", "text/css"),
    "/workspace.js": ("magoo.ui", "workspace.js", "text/javascript"),
    "/recipes.js": ("magoo.ui", "recipes.js", "text/javascript"),
    "/execution.js": ("magoo.ui", "execution.js", "text/javascript"),
    "/execution.css": ("magoo.ui", "execution.css", "text/css"),
    "/recipes.css": ("magoo.ui", "recipes.css", "text/css"),
    "/markdown.css": ("magoo.report", "markdown.css", "text/css"),
    "/report.css": ("magoo.report", "report.css", "text/css"),
    "/report.js": ("magoo.report", "report.js", "text/javascript"),
    "/magoo-logo.png": ("magoo.ui", "magoo-logo.png", "image/png"),
}
_ICONS = "/icons.js"  # Served from Crossby.


class ReviewServer(ThreadingHTTPServer):
    """Serve one repository to a local browser holding the session token."""

    def __init__(self, root: Path, port: int = 0) -> None:
        self.workspace = Workspace(root)
        self.inbox = ReviewInbox()
        self.token = secrets.token_urlsafe(32)
        self.report_lock = Lock()
        self.report_tickets: dict[str, tuple[float, int, bool]] = {}
        super().__init__(("127.0.0.1", port), _Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.timeout = 0.25

    @property
    def url(self) -> str:
        return f"{self.origin}/#token={self.token}"

    def issue_report_ticket(self, run: int, *, embedded: bool) -> str:
        with self.report_lock:
            now = monotonic()
            self.report_tickets = {
                key: value for key, value in self.report_tickets.items() if value[0] > now
            }
            if len(self.report_tickets) >= 20:
                self.report_tickets.pop(next(iter(self.report_tickets)))
            ticket = secrets.token_urlsafe(24)
            self.report_tickets[ticket] = (now + 15 * 60, run, embedded)
        return f"/report/{ticket}"

    def report_for_ticket(self, ticket: str) -> tuple[int, bool] | None:
        with self.report_lock:
            result = self.report_tickets.get(ticket)
        return (result[1], result[2]) if result is not None and result[0] > monotonic() else None


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format: str, *args: Any) -> None:
        # Request URLs and headers can contain access tokens or project details.
        pass

    def _authorize(self, *, api: bool) -> bool:
        origin = self.headers.get("Origin")
        if (
            self.headers.get("Host") != self.server.host
            or (origin is not None and origin != self.server.origin)
            or (self.command == "POST" and origin != self.server.origin)
        ):
            self._json(
                {"error": "Request must come from the local Magoo page."}, HTTPStatus.FORBIDDEN
            )
            return False
        supplied = self.headers.get("X-Magoo-Token", "").encode()
        if api and not secrets.compare_digest(supplied, self.server.token.encode()):
            self._json(
                {"error": "Open Magoo using the URL printed in the terminal."},
                HTTPStatus.UNAUTHORIZED,
            )
            return False
        return True

    def _send(
        self,
        body: bytes,
        content_type: str,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        report: bool = False,
        embedded: bool = False,
    ) -> None:
        self.send_response(status)
        full_content_type = (
            f"{content_type}; charset=utf-8"
            if content_type.startswith("text/") or content_type == "application/json"
            else content_type
        )
        self.send_header("Content-Type", full_content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN" if embedded else "DENY")
        if embedded:
            self.send_header(
                "Content-Security-Policy", "frame-ancestors 'self'; sandbox allow-scripts"
            )
        elif report:
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        elif content_type == "text/html":
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'; frame-src 'self' http://127.0.0.1:*",
            )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(json.dumps(data).encode("utf-8"), "application/json", status)

    def do_GET(self) -> None:
        request = urlsplit(self.path)
        path = request.path
        report = path.startswith("/report/")
        if not self._authorize(api=path not in (*_ASSETS, _ICONS) and not report):
            return
        workspace = self.server.workspace
        try:
            if path == _ICONS:
                self._send(icons_script(), "text/javascript")
            elif path in _ASSETS:
                package, name, content_type = _ASSETS[path]
                asset = resources.files(package).joinpath("assets", name).read_bytes()
                self._send(asset, content_type)
            elif path == "/api/target-choices":
                self._json(workspace.target_choices())
            elif path == "/api/config":
                catalog = workspace.lens_catalog()
                self._json(
                    {
                        "project": workspace.root.name,
                        "tools": list(workspace.tools.values()),
                        "recipes": workspace.recipes(),
                        "lenses": lens_choices(),
                        "project_lenses": catalog["lenses"],
                        "lens_errors": catalog["errors"],
                        "default_kind": workspace.default_kind(),
                    }
                )
            elif path == "/api/lenses":
                self._json(workspace.lens_catalog())
            elif path == "/api/status":
                self._json({"tabs": workspace.review_tabs(), "runs": workspace.runs()})
            elif path == "/api/run-pull-requests":
                refresh = parse_qs(request.query).get("refresh") == ["1"]
                self._json(dict(workspace.run_pull_requests(refresh=refresh)))
            elif path == "/api/review-requests":
                self._json(self.server.inbox.load())
            elif path == "/api/recipes":
                self._json(workspace.recipe_catalog())
            elif path == "/api/recipe":
                self._json(workspace.recipe(parse_qs(request.query).get("ref", [""])[0]))
            elif path == "/api/drafts":
                run_id = int(parse_qs(request.query).get("run", [""])[0])
                self._json(workspace.drafts(run_id))
            elif path == "/api/overlaps":
                run_id = int(parse_qs(request.query).get("run", [""])[0])
                self._json(workspace.overlaps(run_id))
            elif path == "/api/pr-status":
                run_id = int(parse_qs(request.query).get("run", [""])[0])
                self._json(workspace.pr_status(run_id))
            elif path == "/api/report-fragment":
                run_id = int(parse_qs(request.query).get("run", [""])[0])
                self._send(workspace.report_fragment(run_id).encode("utf-8"), "text/html")
            elif report:
                ticket = self.server.report_for_ticket(path.removeprefix("/report/"))
                if ticket is None:
                    self._json({"error": "Open the report again from Runs."}, HTTPStatus.NOT_FOUND)
                else:
                    run, embedded = ticket
                    html = workspace.report(run, embedded=embedded)
                    self._send(html.encode("utf-8"), "text/html", report=True, embedded=embedded)
            else:
                self._json({"error": "Page not found."}, HTTPStatus.NOT_FOUND)
        except (ValueError, RuntimeError, OSError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def _body(self) -> bytes:
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Use a JSON request body.")
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("Provide a JSON request body.")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("The request ended before the complete draft arrived.")
        return body

    def do_POST(self) -> None:
        if not self._authorize(api=True):
            return
        workspace = self.server.workspace
        try:
            body = self._body()
            if self.path == "/api/review-tags":
                tags = _Tags.model_validate_json(body)
                self._json({"tags": self.server.inbox.save(**tags.model_dump())})
            elif self.path in ("/api/ask-context", "/api/ask-page"):
                data = workspace.ask_context(Page.model_validate_json(body))
                self._json(workspace.terminal.view(data, update=self.path == "/api/ask-page"))
            elif self.path == "/api/ask":
                chat = _Ask.model_validate_json(body)
                data = workspace.ask_context(chat.page)
                with workspace.lock:
                    if workspace.closed:
                        raise ValueError("The workspace is closing.")
                    self._json(workspace.terminal.start(data, **chat.model_dump(exclude={"page"})))
            elif self.path == "/api/ask-status":
                self._json({"running": bool(workspace.terminal.view({}).get("cwd"))})
            elif self.path == "/api/ask-stop":
                workspace.terminal.close()
                self._json({"stopped": True})
            elif self.path == "/api/preview":
                state = workspace.preview(**_Review.model_validate_json(body).model_dump())
                self._json(state, HTTPStatus.ACCEPTED)
            elif self.path == "/api/start":
                start = TypeAdapter(_Start | _Review).validate_json(body)
                if isinstance(start, _Start):
                    state = workspace.start(start.tab, start.preview)
                else:
                    state = workspace.prepare(run=True, **start.model_dump())
                self._json(state, HTTPStatus.ACCEPTED)
            elif self.path == "/api/stop":
                self._json(workspace.stop(_Tab.model_validate_json(body).tab))
            elif self.path == "/api/new-tab":
                _Input.model_validate_json(body)
                self._json(workspace.new_tab(), HTTPStatus.CREATED)
            elif self.path == "/api/close-tab":
                self._json({"tabs": workspace.close_tab(_Tab.model_validate_json(body).tab)})
            elif self.path == "/api/open-report":
                report = _OpenReport.model_validate_json(body)
                self._json(
                    {
                        "url": self.server.issue_report_ticket(
                            report.run, embedded=report.embedded
                        ),
                        "resumable": workspace.resumable(report.run),
                        "follow_up": workspace.follow_up_kind(report.run),
                    }
                )
            elif self.path == "/api/follow-up":
                follow_up = _FollowUp.model_validate_json(body)
                self._json(workspace.follow_up(follow_up.run, follow_up.tab), HTTPStatus.ACCEPTED)
            elif self.path == "/api/resume":
                resume = _Resume.model_validate_json(body)
                self._json(workspace.resume(resume.run, resume.tab), HTTPStatus.ACCEPTED)
            elif self.path == "/api/recipe":
                reference = workspace.save_recipe(**_Recipe.model_validate_json(body).model_dump())
                self._json({"reference": reference, "recipes": workspace.recipes()})
            elif self.path == "/api/recipe-changes":
                changes = _RecipeChanges.model_validate_json(body)
                self._json(workspace.recipe_changes(**changes.model_dump()))
            elif self.path == "/api/recipe-check":
                check = _RecipeCheck.model_validate_json(body)
                self._json(workspace.check_recipe(**check.model_dump()))
            elif self.path == "/api/recipe-yaml":
                recipe_yaml = _RecipeYaml.model_validate_json(body)
                text = workspace.render_recipe_form(recipe_yaml.name, recipe_yaml.form)
                self._json({"text": text})
            elif self.path == "/api/recipe-form":
                recipe_text = _RecipeText.model_validate_json(body)
                form = workspace.parse_recipe_form(recipe_text.name, recipe_text.text)
                self._json({"form": form})
            elif self.path == "/api/lens":
                lens = _Lens.model_validate_json(body)
                self._json(
                    workspace.save_lens(lens.id, lens.heading, lens.instructions, lens.revision)
                )
            elif self.path == "/api/delete-lens":
                removed = _DeleteLens.model_validate_json(body)
                self._json(workspace.delete_lens(removed.id, removed.revision))
            elif self.path == "/api/preview-post":
                request = _PreviewPost.model_validate_json(body)
                replies = {
                    fid: {"thread_id": item.thread_id, "body": item.body}
                    for fid, item in request.replies.items()
                }
                self._json(
                    workspace.preview_post(
                        request.run,
                        request.bodies,
                        request.review_body,
                        request.event,
                        replies=replies,
                        summary=request.summary,
                    )
                )
            elif self.path == "/api/render-markdown":
                markdown = _Markdown.model_validate_json(body)
                self._json({"html": render_markdown(markdown.source, location=markdown.location)})
            elif self.path == "/api/post":
                approval = _ConfirmPost.model_validate_json(body)
                self._json(workspace.confirm_post(approval.run, approval.approval))
            elif self.path == "/api/cancel-post":
                approval = _ConfirmPost.model_validate_json(body)
                workspace.cancel_post(approval.run, approval.approval)
                self._json({"status": "cancelled"})
            elif self.path in ("/api/resolve", "/api/reopen"):
                decision = _Finding.model_validate_json(body)
                reopen = self.path == "/api/reopen"
                workspace.decide_finding(
                    decision.run, decision.finding_id, "reopen" if reopen else "resolve"
                )
                self._json({"status": "open" if reopen else "resolved"})
            elif self.path == "/api/discuss":
                discuss_req = _Discuss.model_validate_json(body)
                self._json(
                    workspace.discuss(
                        discuss_req.run,
                        discuss_req.finding_id,
                        question=discuss_req.question,
                        current_draft=discuss_req.current_draft,
                        thread_context=discuss_req.thread_context,
                    )
                )
            elif self.path == "/api/apply-revision":
                rev_req = _ApplyRevision.model_validate_json(body)
                self._json(
                    workspace.apply_revision(rev_req.run, rev_req.finding_id, rev_req.discussion_id)
                )
            else:
                self._json({"error": "Page not found."}, HTTPStatus.NOT_FOUND)
        except (ValueError, RuntimeError, OSError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
