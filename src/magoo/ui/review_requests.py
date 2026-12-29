"""Load pending GitHub review requests for the active gh account."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, TypedDict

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
            candidates[url] = {
                "repository": repository,
                "number": number,
                "title": node["title"],
                "url": url,
                "direct": any(r.get("login", "").casefold() == login.casefold() for r in reviewers),
                "teams": sorted({_team_handle(r) for r in reviewers if "slug" in r}),
            }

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
