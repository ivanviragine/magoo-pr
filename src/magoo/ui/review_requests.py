"""Load pending GitHub review requests for the active gh account."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from threading import Lock
from typing import Any, TypedDict

from magoo import store
from magoo.targets.pr import GhError, normalize_pr_reference

_SEARCH = """
query($endCursor: String) {
  viewer { login }
  search(
    query: "is:pr is:open review-requested:@me sort:updated-desc"
    type: ISSUE
    first: 50
    after: $endCursor
  ) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number
        title
        state
        isDraft
        reviewDecision
        createdAt
        updatedAt
        author { login }
        labels(first: 50) {
          pageInfo { hasNextPage }
          nodes { name }
        }
        repository { nameWithOwner }
        reviewRequests(first: 100) {
          pageInfo { hasNextPage }
          nodes {
            requestedReviewer {
              ... on User { login }
              ... on Team { slug organization { login } }
            }
          }
        }
      }
    }
  }
}
"""


class ReviewRequest(TypedDict):
    repository: str
    number: int
    title: str
    url: str
    direct: bool
    teams: list[str]
    author: str
    draft: bool
    decision: str
    created: str
    updated: str
    labels: list[str]
    tags: list[str]


def _api_pages(host: str, endpoint: str, *args: str) -> list[Any]:
    try:
        result = subprocess.run(
            ["gh", "api", endpoint, "--hostname", host, "--paginate", "--slurp", *args],
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GhError("Install the GitHub CLI (gh) to load review requests.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GhError("GitHub took too long to respond. Try refreshing.") from exc
    if result.returncode:
        raise GhError("Could not load GitHub review requests. Check gh auth status and try again.")
    try:
        pages = json.loads(result.stdout)
    except ValueError as exc:
        raise GhError("The GitHub CLI returned an unreadable response.") from exc
    if not isinstance(pages, list) or not pages:
        raise GhError("The GitHub CLI returned an unexpected response.")
    return pages


def _team_handle(team: dict[str, Any]) -> str:
    return f"{team['organization']['login']}/{team['slug']}".casefold()


def pending_review_requests() -> dict[str, Any]:
    """Find open requests and match team reviewers against the viewer's memberships."""
    host = os.environ.get("GH_HOST") or "github.com"
    pages = _api_pages(host, "graphql", "-f", f"query={_SEARCH}")
    login: str = pages[0]["data"]["viewer"]["login"]
    searches = [page["data"]["search"] for page in pages]
    warnings = []
    if searches[0]["issueCount"] > 1000:
        warnings.append("GitHub limits this search to the 1,000 most recently updated PRs.")

    candidates: dict[str, ReviewRequest] = {}
    incomplete_reviewers = False
    incomplete_labels = False
    for search in searches:
        for node in search["nodes"] or []:
            if not node or node.get("state") != "OPEN":
                continue
            repository = node["repository"]["nameWithOwner"]
            number = node["number"]
            url = normalize_pr_reference(f"https://{host}/{repository}/pull/{number}")
            review_requests = node["reviewRequests"]
            if review_requests is None:
                incomplete_reviewers = True
                continue
            incomplete_reviewers |= review_requests["pageInfo"]["hasNextPage"]
            reviewers = [
                request["requestedReviewer"]
                for request in review_requests["nodes"] or []
                if request and request["requestedReviewer"]
            ]
            labels = node.get("labels") or {}
            incomplete_labels |= bool(labels.get("pageInfo", {}).get("hasNextPage"))
            candidates[url] = {
                "author": (node.get("author") or {}).get("login") or "",
                "draft": bool(node.get("isDraft")),
                "decision": node.get("reviewDecision") or "",
                "created": node.get("createdAt") or "",
                "updated": node.get("updatedAt") or "",
                "labels": [label["name"] for label in labels.get("nodes") or [] if label],
                "tags": [],
                "repository": repository,
                "number": number,
                "title": node["title"],
                "url": url,
                "direct": any(r.get("login", "").casefold() == login.casefold() for r in reviewers),
                "teams": sorted({_team_handle(r) for r in reviewers if "slug" in r}),
            }

    if incomplete_labels:
        warnings.append("Only the first 50 labels are available for some PRs.")
    if incomplete_reviewers:
        warnings.append("GitHub returned incomplete reviewer details for some PRs.")
    memberships: set[str] = set()
    if any(request["teams"] for request in candidates.values()):
        try:
            team_pages = _api_pages(host, "user/teams", "-X", "GET", "-F", "per_page=100")
            memberships = {_team_handle(team) for page in team_pages for team in page}
        except (GhError, OSError):
            warnings.append(
                "Team requests are unavailable. Check your GitHub organization access in gh."
            )

    requests = []
    for request in candidates.values():
        request["teams"] = [team for team in request["teams"] if team in memberships]
        if request["direct"] or request["teams"]:
            requests.append(request)
    return {"login": login, "requests": requests, "warnings": warnings}


class ReviewInbox:
    """Personal tags live outside the checkout and never modify GitHub labels."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._login = ""
        self._urls: set[str] = set()

    @staticmethod
    def _path(login: str, url: str) -> Path:
        key = store.sha256(f"{login}\n{url}".casefold().encode())
        return store.home() / "review-tags" / f"{key}.json"

    def load(self) -> dict[str, Any]:
        payload = pending_review_requests()
        with self._lock:
            self._login = payload["login"]
            self._urls = {row["url"] for row in payload["requests"]}
            unreadable = False
            for row in payload["requests"]:
                path = self._path(self._login, row["url"])
                if not path.is_file():
                    continue
                try:
                    tags = store.read_json(path)
                    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                        raise ValueError
                    row["tags"] = tags
                except (store.StoreError, ValueError):
                    unreadable = True
            if unreadable:
                payload["warnings"].append("Some personal tags could not be read.")
        return payload

    def save(self, login: str, url: str, tags: list[str]) -> list[str]:
        cleaned: dict[str, str] = {}
        for value in tags:
            tag = " ".join(value.split())
            if not tag or len(tag) > 32 or "," in tag:
                raise ValueError("Use 1 to 32 characters per tag, without commas.")
            cleaned.setdefault(tag.casefold(), tag)
        with self._lock:
            if login != self._login or url not in self._urls:
                raise ValueError("Refresh review requests before editing tags for this PR.")
            values = list(cleaned.values())
            store.write_json(self._path(login, url), values)
            return values
