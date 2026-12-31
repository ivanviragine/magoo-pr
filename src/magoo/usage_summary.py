"""Version one of the local, opt-in usage summary.

The owning journal is authoritative. Shared history may be missing attempts.
"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from math import isfinite
from typing import Any

Row = dict[str, Any]
_FIELDS = (
    "reported_cost_usd",
    "duration_seconds",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cache_creation_tokens",
    "reasoning_tokens",
    "total_tokens",
    "premium_requests",
    "tool_steps",
)


def summarize(
    rows: list[Row],
    *,
    owner: str,
    run: int,
    segment: str,
    revision: int,
    frozen: bool,
    members: bool = False,
    incomplete: bool = False,
) -> Row:
    totals: dict[str, Decimal] = {}
    coverage: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    bases: set[str] = set()
    seen: set[str] = set()
    calls = []
    for item in rows:
        identity = item.get("attempt_id")
        if identity:
            if identity in seen:
                continue
            seen.add(identity)
        status = item.get("status") or "uncertain"
        outcomes[status] += 1
        if status == "refused":
            continue
        usage = item.get("usage") or {}
        if (
            not isinstance(usage, dict)
            or usage.get("scope", "invocation") != "invocation"
            or status == "uncertain"
        ):
            usage = {}
        detail = usage.get("details") or {}
        amount = None
        for name in _FIELDS:
            value = (
                item.get(name) if name == "duration_seconds" else usage.get(name, detail.get(name))
            )
            if (
                isinstance(value, bool)
                or not isinstance(value, (float, int))
                or value < 0
                or not isfinite(value)
            ):
                continue
            coverage[name] += 1
            number = Decimal(str(value))
            totals[name] = totals.get(name, Decimal(0)) + number
            if name == "reported_cost_usd":
                amount = str(number)
                bases.add(detail.get("cost_basis") or "unknown")
        call = {"attempt_id": identity, "status": status, "reported_cost_usd": amount}
        if "companies" in item:
            call["companies"] = item["companies"]
        calls.append(call)
    uncertain = outcomes.pop("uncertain", 0)
    refused = outcomes.pop("refused", 0)
    returned = sum(outcomes.values())
    result: Row = {
        "version": 1,
        "owner": owner,
        "run": run,
        "segment": segment,
        "revision": revision,
        "frozen": frozen,
        "returned": returned,
        "uncertain": None if incomplete else uncertain,
        "refused": refused,
        "outcomes": dict(outcomes),
        "scope": "invocation",
        "source": "owner",
        "basis": next(iter(bases)) if len(bases) == 1 else "mixed" if bases else None,
        "metrics": {
            k: {
                "amount": str(totals[k]) if k in totals else None,
                "reported": coverage[k],
                "unit": {
                    "reported_cost_usd": "USD",
                    "duration_seconds": "seconds",
                    "premium_requests": "requests",
                    "tool_steps": "steps",
                }.get(k, "tokens"),
            }
            for k in _FIELDS
        },
    }
    if members:
        complete = frozen and not incomplete and all(c["attempt_id"] for c in calls)
        result["membership"] = "complete" if complete else "partial" if calls else "unknown"
        result["members"] = calls
    return result
