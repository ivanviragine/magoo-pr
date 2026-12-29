"""Read live GitHub discussion for PRs already identified by Magoo."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any
from urllib.parse import urlsplit

from magoo.targets.pr import GhError, normalize_pr_reference

_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state headRefOid
      comments(last: 50) {
        totalCount
        nodes { author { login } body url createdAt }
      }
      reviews(last: 50) {
        totalCount
        nodes { author { login } state body url createdAt }
      }
      reviewThreads(last: 50) {
        totalCount
        nodes {
          path line originalLine isResolved isOutdated
          comments(first: 20) {
            totalCount
            nodes { author { login } body url createdAt }
          }
        }
      }
    }
  }
}
"""


def pr_url(identity: dict[str, Any]) -> str:
    host = identity.get("hostname") or "github.com"
    return normalize_pr_reference(
        f"https://{host}/{identity.get('base_nwo')}/pull/{identity.get('number')}"
    )


def _read(url: str) -> dict[str, Any]:
    parsed = urlsplit(normalize_pr_reference(url))
    _, owner, name, _, number = parsed.path.split("/")
    result = subprocess.run(
        ["gh", "api", "--hostname", parsed.netloc, "graphql", "--input", "-"],
        input=json.dumps(
            {
                "query": _QUERY,
                "variables": {"owner": owner, "name": name, "number": int(number)},
            }
        ),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        timeout=15,
        check=True,
    )
    response = json.loads(result.stdout)
    if response.get("errors"):
        raise GhError("GitHub could not return all discussion fields.")
    pull = response["data"]["repository"]["pullRequest"]
    if not isinstance(pull, dict):
        raise GhError("No PR discussion available.")
    return pull


def discussion(url: str, budget: int) -> tuple[str, str]:
    """Bound untrusted text and explicitly report every incomplete source."""
    title = url.split("://", 1)[1].replace("/pull/", "#")
    try:
        pull = _read(url)
        partial = False

        def nodes(connection: dict[str, Any]) -> list[dict[str, Any]]:
            nonlocal partial
            values = [node for node in connection["nodes"] if node]
            partial |= len(values) != connection["totalCount"]
            return values

        def comment(node: dict[str, Any]) -> dict[str, Any]:
            nonlocal partial
            body = node["body"]
            partial |= len(body) > 2400
            return {
                "author": (node.get("author") or {}).get("login"),
                "url": node["url"],
                "at": node.get("createdAt"),
                "text": body[:2400],
            }

        threads = [
            {
                "file": node["path"],
                "line": node["line"] or node["originalLine"],
                "resolved": node["isResolved"],
                "outdated": node["isOutdated"],
                "comments": [comment(c) for c in nodes(node["comments"])],
            }
            for node in nodes(pull["reviewThreads"])
        ]
        groups = {
            "threads": threads,
            "conversation": [comment(c) for c in nodes(pull["comments"])],
            "reviews": [{**comment(c), "state": c["state"]} for c in nodes(pull["reviews"])],
        }
        # Keep recent material from each category, without cutting JSON mid-comment.
        selected: dict[str, list[dict[str, Any]]] = {key: [] for key in groups}
        for i in range(1, max(map(len, groups.values())) + 1):
            for key, group in groups.items():
                if i > len(group):
                    continue
                item = group[-i]
                size = len(json.dumps(item, ensure_ascii=False).encode()) + 2
                if size > budget:
                    partial = True
                    continue
                selected[key].insert(0, item)
                budget -= size
        evidence = {
            "url": url,
            "state": pull["state"],
            "current_head": pull["headRefOid"],
            "coverage": "partial" if partial else "complete",
            **selected,
        }
        summary = (
            f"{title} · {len(selected['threads'])} threads · "
            f"{len(selected['conversation'])} comments · {len(selected['reviews'])} reviews"
        )
        return json.dumps(evidence, ensure_ascii=False), summary + (" (partial)" if partial else "")
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        GhError,
    ):
        return json.dumps(
            {"url": url, "coverage": "unavailable"}
        ), f"{title} · unavailable, check gh access"
