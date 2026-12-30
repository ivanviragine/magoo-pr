"""Read the current state and head of saved runs' pull requests in batches."""

from __future__ import annotations

import json
import os
import subprocess
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import NotRequired, TypedDict

from magoo.report.browser import pr_url
from magoo.targets.base import PullRequestIdentity


class LivePullRequest(TypedDict):
    state: str
    head: str
    author: NotRequired[str]
    own_branch: NotRequired[str]


class PullRequestStatuses(TypedDict):
    pull_requests: dict[str, LivePullRequest]
    unavailable_hosts: list[str]


def _query_host(
    host: str, prs: dict[str, PullRequestIdentity]
) -> dict[str, LivePullRequest] | None:
    fields = []
    for index, identity in enumerate(prs.values()):
        owner, name = map(json.dumps, identity.base_nwo.split("/"))
        fields.append(
            f"pr{index}: repository(owner: {owner}, name: {name}) "
            f"{{ pullRequest(number: {identity.number}) {{ state headRefOid headRefName "
            "author { login } viewerDidAuthor isCrossRepository } }"
        )
    try:
        result = subprocess.run(
            ["gh", "api", "graphql", "--hostname", host, "--input", "-"],
            input=json.dumps({"query": "query { " + " ".join(fields) + " }"}),
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            capture_output=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        payload = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None

    # An inaccessible PR can produce GraphQL errors alongside usable data for others.
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    statuses: dict[str, LivePullRequest] = {}
    for index, url in enumerate(prs):
        repo = data.get(f"pr{index}")
        pr = repo.get("pullRequest") if isinstance(repo, dict) else None
        if isinstance(pr, dict) and pr.get("state") in ("OPEN", "CLOSED", "MERGED"):
            head = pr.get("headRefOid")
            statuses[url] = {
                "state": pr["state"],
                "head": head if isinstance(head, str) else "",
            }
            if author := (pr.get("author") or {}).get("login"):
                statuses[url]["author"] = author
                if pr.get("viewerDidAuthor") and pr.get("isCrossRepository") is False:
                    statuses[url]["own_branch"] = pr.get("headRefName") or ""
    return statuses


def live_pull_requests(identities: Iterable[PullRequestIdentity]) -> PullRequestStatuses:
    by_host: dict[str, dict[str, PullRequestIdentity]] = defaultdict(dict)
    for identity in identities:
        if url := pr_url(identity):
            by_host[identity.hostname.lower()][url.lower()] = identity

    statuses: dict[str, LivePullRequest] = {}
    unavailable_hosts = []
    if by_host:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for host, batch in zip(
                by_host, pool.map(_query_host, by_host, by_host.values()), strict=True
            ):
                if batch is None:
                    unavailable_hosts.append(host)
                else:
                    statuses.update(batch)
    return {"pull_requests": statuses, "unavailable_hosts": unavailable_hosts}
