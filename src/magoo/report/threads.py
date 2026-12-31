"""Post-review PR thread inspection, semantic overlap detection, and thread replies.

All functions here operate ONLY during Phase 10 delivery, after the independent
review has completed. Existing PR review threads are treated strictly as untrusted
review data.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import structlog
from crossby import api
from crossby.api import (
    AIToolID,
    AskRequest,
    AskResult,
    CliBackend,
    EffortLevel,
    RestrictionChannel,
)

from magoo.engine import routes
from magoo.engine.plan import Plan, PlanSeat
from magoo.engine.runner import AskFn, supports_response_schema
from magoo.method.prompts import thread_overlap_prompt
from magoo.method.schemas import (
    JsonParseError,
    ThreadOverlapOutput,
    extract_json_object,
    strict_json_schema,
)
from magoo.targets.base import PullRequestIdentity

log = structlog.get_logger(__name__)

_MAX_GRAPHQL_PAGES = 20
_MAX_THREAD_EXCERPT_CHARS = 400
_MAX_DRAFT_EXCERPT_CHARS = 600
_MAX_CANDIDATES_PER_DRAFT = 5
_MAX_TOTAL_CANDIDATE_THREADS = 20
_SAME_FILE_PROXIMITY_LINES = 40
_HEURISTIC_PROXIMITY_LINES = 25

_HISTORICAL_CONTEXT_NOTE = (
    "Historical thread (resolved or outdated) — treat as context and verify "
    "whether this defect still recurs in the reviewed commit before skipping."
)

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "into",
        "when",
        "where",
        "which",
        "while",
        "should",
        "could",
        "would",
        "must",
        "have",
        "has",
        "had",
        "been",
        "being",
        "will",
        "not",
        "but",
        "are",
        "was",
        "were",
        "can",
        "may",
        "might",
        "also",
        "only",
        "just",
        "more",
        "most",
        "some",
        "any",
        "all",
        "each",
        "than",
        "then",
        "there",
        "here",
        "they",
        "them",
        "their",
        "your",
        "our",
        "its",
        "about",
        "above",
        "below",
        "after",
        "before",
        "between",
        "through",
        "during",
        "without",
        "within",
        "because",
        "instead",
        "either",
        "neither",
        "both",
        "same",
        "other",
        "such",
        "make",
        "makes",
        "made",
        "line",
        "lines",
        "code",
        "file",
        "issue",
        "bug",
        "fix",
        "change",
        "changes",
        "comment",
        "review",
        "finding",
        "action",
        "impact",
        "evidence",
        "suggestion",
        "def",
        "return",
        "none",
        "true",
        "false",
        "self",
        "cls",
    }
)

_THREADS_QUERY = """\
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          originalLine
          comments(first: 5) {
            nodes {
              databaseId
              url
              body
              author {
                login
              }
            }
          }
        }
      }
    }
  }
}
"""

_REPLY_MUTATION = """\
mutation($threadId: ID!, $body: String!) {
  addPullRequestReviewThreadReply(
    input: {pullRequestReviewThreadId: $threadId, body: $body}
  ) {
    comment {
      id
      url
    }
  }
}
"""


@dataclass(frozen=True, slots=True)
class ReviewThread:
    """One existing GitHub pull request review thread."""

    thread_id: str
    url: str
    path: str
    line: int | None
    original_line: int | None
    is_resolved: bool
    is_outdated: bool
    author: str
    excerpt: str
    root_comment_id: int | None = None

    @property
    def is_historical(self) -> bool:
        return self.is_resolved or self.is_outdated

    @property
    def state_label(self) -> str:
        if self.is_resolved and self.is_outdated:
            return "resolved, outdated"
        if self.is_resolved:
            return "resolved"
        if self.is_outdated:
            return "outdated"
        return "open"

    @property
    def effective_line(self) -> int | None:
        return self.line if self.line is not None else self.original_line

    @property
    def location_label(self) -> str:
        eff = self.effective_line
        if eff is None:
            return self.path or "(unknown location)"
        suffix = " (outdated)" if self.line is None and self.original_line is not None else ""
        return f"{self.path}:{eff}{suffix}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "url": self.url,
            "path": self.path,
            "line": self.line,
            "original_line": self.original_line,
            "location": self.location_label,
            "state": self.state_label,
            "is_resolved": self.is_resolved,
            "is_outdated": self.is_outdated,
            "is_historical": self.is_historical,
            "author": self.author,
            "excerpt": self.excerpt,
        }


@dataclass(frozen=True, slots=True)
class ThreadOverlap:
    """A suggested overlap between a selected draft and an existing PR review thread."""

    finding_id: str
    thread: ReviewThread
    reason: str
    source: Literal["semantic", "heuristic"]
    context_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "thread_id": self.thread.thread_id,
            "url": self.thread.url,
            "path": self.thread.path,
            "location": self.thread.location_label,
            "state": self.thread.state_label,
            "is_resolved": self.thread.is_resolved,
            "is_outdated": self.thread.is_outdated,
            "is_historical": self.thread.is_historical,
            "author": self.thread.author,
            "excerpt": self.thread.excerpt,
            "reason": self.reason,
            "source": self.source,
            "context_note": self.context_note,
        }


@dataclass(frozen=True, slots=True)
class ThreadReply:
    """An explicit user-chosen reply on an existing PR review thread."""

    finding_id: str | None
    thread_id: str
    thread_url: str
    thread_state: str
    path: str
    line: int | None
    body: str

    def to_payload(self) -> dict[str, object]:
        return {
            "thread_id": self.thread_id,
            "body": self.body,
        }


@dataclass(frozen=True, slots=True)
class DraftSummary:
    """Minimal draft representation used for overlap matching."""

    key: str
    path: str | None
    line: int | None
    body: str


def _clean_path(value: str | None) -> str:
    if not value:
        return ""
    cleaned = value.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _safe_thread_url(raw: object, hostname: str) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or parsed.hostname != hostname:
        return ""
    return cleaned


def _truncate(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def _tokenize(text: str) -> set[str]:
    tokens: set[str] = set()
    for match in _TOKEN_RE.findall(text):
        lower = match.lower()
        if lower not in _STOPWORDS:
            tokens.add(lower)
        # Split snake_case / camelCase identifiers into sub-tokens as well.
        for sub in re.split(r"_|(?=[A-Z])", match):
            sub_lower = sub.lower()
            if len(sub_lower) >= 3 and sub_lower not in _STOPWORDS:
                tokens.add(sub_lower)
    return tokens


def _parse_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_review_threads_page(
    data: object, *, hostname: str
) -> tuple[list[ReviewThread], str | None]:
    """Parse one GraphQL ``reviewThreads`` response page into ``ReviewThread`` records."""
    if not isinstance(data, dict):
        raise ValueError("GitHub GraphQL returned malformed review thread data.")
    if data.get("errors"):
        raise ValueError(f"GitHub GraphQL returned errors: {data['errors']}")
    threads_conn = (
        (data.get("data") or {}).get("repository", {}) if isinstance(data.get("data"), dict) else {}
    )
    if not isinstance(threads_conn, dict):
        return [], None
    pr_obj = threads_conn.get("pullRequest")
    if not isinstance(pr_obj, dict):
        return [], None
    conn = pr_obj.get("reviewThreads")
    if not isinstance(conn, dict):
        return [], None

    nodes = conn.get("nodes")
    parsed: list[ReviewThread] = []
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            tid = node.get("id")
            if not isinstance(tid, str) or not tid:
                continue
            comments_conn = node.get("comments")
            raw_nodes = comments_conn.get("nodes") if isinstance(comments_conn, dict) else None
            comment_nodes = raw_nodes if isinstance(raw_nodes, list) else []
            valid_comments = [c for c in comment_nodes if isinstance(c, dict)]
            first = valid_comments[0] if valid_comments else {}
            url = _safe_thread_url(first.get("url"), hostname)
            author_obj = first.get("author")
            author = (
                str(author_obj.get("login"))
                if isinstance(author_obj, dict) and author_obj.get("login")
                else "unknown"
            )
            snippets: list[str] = []
            for idx, comment in enumerate(valid_comments):
                c_body = comment.get("body")
                if not isinstance(c_body, str) or not c_body.strip():
                    continue
                if idx == 0:
                    snippets.append(c_body.strip())
                else:
                    c_author_obj = comment.get("author")
                    c_author = (
                        str(c_author_obj.get("login"))
                        if isinstance(c_author_obj, dict) and c_author_obj.get("login")
                        else "reply"
                    )
                    snippets.append(f"@{c_author}: {c_body.strip()}")
            excerpt = _truncate(" | ".join(snippets), _MAX_THREAD_EXCERPT_CHARS)
            parsed.append(
                ReviewThread(
                    thread_id=tid,
                    url=url,
                    path=_clean_path(str(node.get("path") or "")),
                    line=_parse_int(node.get("line")),
                    original_line=_parse_int(node.get("originalLine")),
                    is_resolved=bool(node.get("isResolved", False)),
                    is_outdated=bool(node.get("isOutdated", False)),
                    author=author,
                    excerpt=excerpt,
                    root_comment_id=_parse_int(first.get("databaseId")),
                )
            )

    page_info = conn.get("pageInfo")
    next_cursor: str | None = None
    if isinstance(page_info, dict) and page_info.get("hasNextPage"):
        cursor = page_info.get("endCursor")
        if isinstance(cursor, str) and cursor:
            next_cursor = cursor
    return parsed, next_cursor


def fetch_review_threads(
    binary: str, repo_root: Path, identity: PullRequestIdentity
) -> list[ReviewThread]:
    """Fetch PR review threads (including resolved/outdated state) via GitHub GraphQL."""
    owner, sep, name = identity.base_nwo.partition("/")
    if not sep or not owner or not name:
        return []
    threads: list[ReviewThread] = []
    cursor: str | None = None
    for _ in range(_MAX_GRAPHQL_PAGES):
        variables: dict[str, object] = {
            "owner": owner,
            "name": name,
            "number": identity.number,
        }
        if cursor is not None:
            variables["after"] = cursor
        cmd = [
            binary,
            "api",
            "--hostname",
            identity.hostname,
            "graphql",
            "--input",
            "-",
        ]
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            input=json.dumps({"query": _THREADS_QUERY, "variables": variables}),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"gh graphql exited with {proc.returncode}")
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("gh api graphql returned unparseable JSON") from exc
        page_threads, cursor = parse_review_threads_page(payload, hostname=identity.hostname)
        threads.extend(page_threads)
        if cursor is None:
            break
    return threads


def post_thread_reply(
    binary: str, repo_root: Path, identity: PullRequestIdentity, reply: ThreadReply
) -> None:
    """Post a single explicit reply on an existing PR review thread via GraphQL."""
    from magoo.report.walk import PostError, UnconfirmedPostError

    cmd = [
        binary,
        "api",
        "--hostname",
        identity.hostname,
        "graphql",
        "--input",
        "-",
    ]
    body_payload = json.dumps(
        {
            "query": _REPLY_MUTATION,
            "variables": {"threadId": reply.thread_id, "body": reply.body},
        }
    )
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        input=body_payload,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"gh exited with code {proc.returncode}"
        if any(code in detail for code in ("HTTP 400", "HTTP 401", "HTTP 403", "HTTP 404", "422")):
            raise PostError(f"GitHub rejected the thread reply: {detail}")
        raise UnconfirmedPostError(
            f"Could not confirm the thread reply submission: {detail}. "
            "Check the pull request before retrying."
        )
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UnconfirmedPostError(
            "Could not parse GitHub's response to the thread reply. "
            "Check the pull request before retrying."
        ) from exc
    if isinstance(parsed, dict) and parsed.get("errors"):
        raise PostError(f"GitHub rejected the thread reply: {parsed['errors']}")


def select_candidate_threads(
    drafts: Sequence[DraftSummary],
    threads: Sequence[ReviewThread],
) -> dict[str, list[tuple[ReviewThread, int, list[str]]]]:
    """Pre-filter relevant existing review threads for each selected draft.

    Returns a mapping ``draft_key -> [(thread, score, shared_terms), ...]`` sorted
    by descending relevance, bounded per draft and overall so only relevant
    excerpts are ever sent to a semantic comparison model.
    """
    if not drafts or not threads:
        return {}
    thread_tokens = {thread.thread_id: _tokenize(thread.excerpt) for thread in threads}
    raw: dict[str, list[tuple[ReviewThread, int, list[str]]]] = {}

    for draft in drafts:
        d_path = _clean_path(draft.path)
        d_tokens = _tokenize(draft.body)
        scored: list[tuple[int, ReviewThread, list[str]]] = []
        for thread in threads:
            if not thread.excerpt.strip():
                continue
            t_path = _clean_path(thread.path)
            same_file = bool(d_path and t_path and d_path == t_path)
            t_tokens = thread_tokens[thread.thread_id]
            shared = sorted(d_tokens & t_tokens)
            denom = min(len(d_tokens), len(t_tokens))
            ratio = (len(shared) / denom) if denom else 0.0

            line_dist: int | None = None
            if same_file and draft.line is not None and thread.effective_line is not None:
                line_dist = abs(draft.line - thread.effective_line)

            score = 0
            if same_file:
                if line_dist is not None and line_dist <= _SAME_FILE_PROXIMITY_LINES:
                    score += (_SAME_FILE_PROXIMITY_LINES + 1 - line_dist) * 2
                if len(shared) >= 2:
                    score += len(shared) * 10
                elif line_dist is not None and line_dist <= 15:
                    score += 10
            elif len(shared) >= 3 and ratio >= 0.25:
                score += len(shared) * 8

            if score > 0:
                scored.append((score, thread, shared[:5]))
        if scored:
            scored.sort(key=lambda item: (-item[0], item[1].thread_id))
            raw[draft.key] = [
                (thread, score, shared)
                for score, thread, shared in scored[:_MAX_CANDIDATES_PER_DRAFT]
            ]

    # Enforce global cap on unique threads sent downstream.
    if not raw:
        return {}
    best_score_by_thread: dict[str, int] = {}
    for entries in raw.values():
        for thread, score, _ in entries:
            prev = best_score_by_thread.get(thread.thread_id, 0)
            if score > prev:
                best_score_by_thread[thread.thread_id] = score
    allowed_ids = {
        tid
        for tid, _ in sorted(best_score_by_thread.items(), key=lambda pair: (-pair[1], pair[0]))[
            :_MAX_TOTAL_CANDIDATE_THREADS
        ]
    }
    bounded: dict[str, list[tuple[ReviewThread, int, list[str]]]] = {}
    for key, entries in raw.items():
        kept = [entry for entry in entries if entry[0].thread_id in allowed_ids]
        if kept:
            bounded[key] = kept
    return bounded


def _context_note(thread: ReviewThread) -> str:
    return _HISTORICAL_CONTEXT_NOTE if thread.is_historical else ""


def find_heuristic_overlaps(
    drafts: Sequence[DraftSummary],
    threads: Sequence[ReviewThread],
) -> dict[str, list[ThreadOverlap]]:
    """Deterministic fallback overlap suggestions based on file proximity and shared terms."""
    candidates = select_candidate_threads(drafts, threads)
    drafts_by_key = {d.key: d for d in drafts}
    out: dict[str, list[ThreadOverlap]] = {}
    for key, entries in candidates.items():
        draft = drafts_by_key[key]
        d_path = _clean_path(draft.path)
        matches: list[ThreadOverlap] = []
        for thread, _score, shared in entries:
            same_file = bool(d_path and _clean_path(thread.path) == d_path)
            line_dist = (
                abs(draft.line - thread.effective_line)
                if same_file and draft.line is not None and thread.effective_line is not None
                else None
            )
            if same_file and line_dist is not None and line_dist <= _HEURISTIC_PROXIMITY_LINES:
                if line_dist == 0:
                    loc_reason = "Same file and line"
                elif line_dist == 1:
                    loc_reason = "Same file (1 line away)"
                else:
                    loc_reason = f"Same file ({line_dist} lines away)"
                if shared:
                    reason = f"{loc_reason} with shared terms: {', '.join(shared[:4])}."
                else:
                    reason = f"{loc_reason} as an existing review thread."
            elif same_file and len(shared) >= 2:
                reason = f"Same file with shared terms: {', '.join(shared[:4])}."
            elif len(shared) >= 3:
                reason = f"Related discussion sharing terms: {', '.join(shared[:4])}."
            else:
                continue
            matches.append(
                ThreadOverlap(
                    finding_id=key,
                    thread=thread,
                    reason=reason,
                    source="heuristic",
                    context_note=_context_note(thread),
                )
            )
        if matches:
            out[key] = matches
    return out


def _overlap_seat(plan: Plan) -> PlanSeat | None:
    """Prefer the saved final challenger for semantic thread comparisons."""
    for role in ("final-challenge", "challenger", "synthesizer"):
        try:
            return plan.seat(role)
        except KeyError:
            continue
    return plan.seats[0] if plan.seats else None


def _parse_overlap_output(result: AskResult) -> ThreadOverlapOutput:
    if not result.succeeded:
        raise RuntimeError(result.error or f"status={result.status.value}")
    if isinstance(result.output, api.JsonOutput):
        return ThreadOverlapOutput.model_validate(result.output.value)
    text = result.text
    if text is None:
        raise RuntimeError("The thread overlap check returned no output.")
    try:
        obj = extract_json_object(text)
    except JsonParseError as exc:
        raise RuntimeError(str(exc)) from exc
    return ThreadOverlapOutput.model_validate(obj)


def detect_thread_overlaps(
    drafts: Sequence[DraftSummary],
    threads: Sequence[ReviewThread],
    *,
    plan: Plan | None = None,
    ask: AskFn | None = None,
    semantic: bool = True,
) -> tuple[dict[str, list[ThreadOverlap]], str | None]:
    """Compare selected drafts against relevant existing PR review threads.

    When ``semantic=True`` and a reviewer seat exists in ``plan``, sends
    only bounded, relevant excerpts to that reviewer and treats all thread
    content as untrusted review data. Falls back to heuristic matching if semantic
    comparison is disabled or unavailable.
    """
    candidates = select_candidate_threads(drafts, threads)
    if not candidates:
        return {}, None

    if not semantic or plan is None:
        return find_heuristic_overlaps(drafts, threads), None

    seat = _overlap_seat(plan)
    if seat is None:
        return (
            find_heuristic_overlaps(drafts, threads),
            "No review seat in plan.json for semantic thread comparison; "
            "using lexical overlap hints.",
        )

    drafts_by_key = {d.key: d for d in drafts}
    draft_payload = [
        {
            "finding_id": key,
            "path": _clean_path(drafts_by_key[key].path),
            "line": drafts_by_key[key].line,
            "body": _truncate(drafts_by_key[key].body, _MAX_DRAFT_EXCERPT_CHARS),
            "candidate_thread_ids": [thread.thread_id for thread, _, _ in entries],
        }
        for key, entries in candidates.items()
    ]
    unique_threads: dict[str, ReviewThread] = {}
    allowed_pairs: set[tuple[str, str]] = set()
    for key, entries in candidates.items():
        for thread, _, _ in entries:
            unique_threads[thread.thread_id] = thread
            allowed_pairs.add((key, thread.thread_id))

    thread_payload = [
        {
            "thread_id": thread.thread_id,
            "path": thread.path,
            "line": thread.effective_line,
            "state": thread.state_label,
            "author": thread.author,
            "excerpt": _truncate(thread.excerpt, _MAX_THREAD_EXCERPT_CHARS),
        }
        for thread in unique_threads.values()
    ]
    prompt_text = thread_overlap_prompt(
        drafts_json=json.dumps(draft_payload, ensure_ascii=False),
        threads_json=json.dumps(thread_payload, ensure_ascii=False),
    )

    ask_fn = ask or api.ask
    try:
        with tempfile.TemporaryDirectory(prefix="magoo-overlap-") as tmp_dir:
            tool_id = AIToolID(seat.tool)
            workspace = api.ProjectWorkspace(path=Path(tmp_dir))
            actual = routes.detect(tool_id, seat.model, project=workspace.path)
            notice = None
            if not actual.companies or set(actual.companies) != set(seat.companies):
                route = ", ".join(routes.display(c) for c in actual.companies) or "unknown"
                notice = f"Current provider route for thread comparison is {route}."
            backend = CliBackend(
                tool=tool_id,
                model=seat.model or None,
                effort=EffortLevel(seat.effort) if seat.effort else None,
            )
            schema = (
                strict_json_schema(ThreadOverlapOutput)
                if supports_response_schema(seat.tool)
                else None
            )
            request = AskRequest(
                prompt=prompt_text,
                backend=backend,
                workspace=workspace,
                timeout_seconds=min(plan.turn_timeout, 90.0),
                require_blocked=(
                    RestrictionChannel.FILE_EDITS,
                    RestrictionChannel.SHELL_WRITES,
                ),
                response_schema=schema,
            )
            result = ask_fn(request)
            parsed = _parse_overlap_output(result)
    except Exception as exc:
        log.warning("thread_overlap.semantic_failed", error=str(exc))
        return (
            find_heuristic_overlaps(drafts, threads),
            f"Semantic thread overlap check failed ({exc}); showing lexical overlap hints.",
        )

    overlaps: dict[str, list[ThreadOverlap]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for match in parsed.matches:
        if not match.likely_overlap:
            continue
        pair = (match.finding_id, match.thread_id)
        if pair not in allowed_pairs or pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        thread = unique_threads[match.thread_id]
        overlaps.setdefault(match.finding_id, []).append(
            ThreadOverlap(
                finding_id=match.finding_id,
                thread=thread,
                reason=match.reason.strip(),
                source="semantic",
                context_note=_context_note(thread),
            )
        )
    return overlaps, notice
