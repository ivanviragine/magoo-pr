"""Separate original review attempts from later discussion in an append-only journal."""

from __future__ import annotations

from collections import Counter, defaultdict

from magoo import store
from magoo.review_events import EventType
from magoo.usage_summary import Row, summarize


def segments(run: store.RunFolder, *, members: bool = False) -> Row:
    # The first verified finish seals the prefix, even across interrupted runs.
    events = store.read_events(run.events)
    boundary = None
    calls: dict[str, Row] = {}
    phases: dict[str, list[Row]] = defaultdict(list)
    followup = set()
    for e in events:
        if e.type == EventType.CONVERSATION_FINISHED and e.data.get("status") == "done":
            if boundary is None:
                boundary = e.seq
            continue
        if e.type not in (EventType.TURN_STARTED, EventType.TURN_FINISHED):
            continue
        identity = e.data.get("attempt_id")
        key = identity or f"legacy-{e.seq}"
        prior = calls.get(key)
        if prior and (
            prior.get("status") != "uncertain" or (boundary is not None and key not in followup)
        ):
            continue
        if boundary is not None or str(e.data.get("phase", "")).startswith("dig:"):
            followup.add(key)
        calls[key] = {
            **(prior or {}),
            **e.data,
            "status": "uncertain"
            if e.type == EventType.TURN_STARTED
            else e.data.get("status", "unknown"),
        }

    original = [v for key, v in calls.items() if key not in followup]
    later = [v for key, v in calls.items() if key in followup]
    for call in original:
        phases[str(call.get("phase") or "unknown")].append(call)
    revision = events[-1].seq if events else 0

    def build(items: list[Row], name: str, follow: bool = False) -> Row:
        return summarize(
            items,
            owner="magoo",
            run=run.id,
            segment=name,
            revision=revision if follow else boundary or revision,
            frozen=boundary is not None and not follow,
            members=members and name in ("review", "follow_up"),
            incomplete=any(not row.get("attempt_id") for row in items)
            or (not events and not follow),
        )

    return {
        "usage_summary_v1": build(original, "review"),
        "follow_up": build(later, "follow_up", True),
        "phases": {name: build(items, name) for name, items in phases.items()},
        "preview": next(
            (e.data.get("estimate") for e in events if e.type == EventType.CONVERSATION_STARTED),
            None,
        ),
    }


def impact(receipts: Row, findings: list[Row], held: list[Row], prior: int | None) -> Row:
    claims = {
        i
        for reviewer in receipts.get("reviewers", [])
        for i in reviewer.get("claim_ids", reviewer.get("draft_ids", []))
    }
    challenged = receipts.get("claim_challenger", receipts.get("challenger", {})) or {}
    distinct = {f["id"]: f for f in findings}
    statuses = Counter(f["status"] for f in distinct.values())
    return {
        "claims": len(claims),
        "confirmed_claims": len(set(challenged.get("confirmed_ids", []))),
        "dropped_claims": len(set(challenged.get("dropped_ids", []))),
        "findings": dict(statuses),
        "withheld": len({f["finding"]["id"] for f in held}),
        "prior": prior,
        "rechecked": {
            k: v["status"]
            for k, v in distinct.items()
            if prior is not None and any(h["run"] == prior for h in v.get("history", []))
        },
    }


def evidence(run: store.RunFolder, data: Row, *, members: bool = False) -> Row:
    result = segments(run, members=members)
    result["impact"] = impact(data["receipts"], data["findings"], data["held_back"], data["prior"])
    return result


def lines(report: Row) -> list[str]:
    result = []
    for name, row in [
        ("Review", report["usage_summary_v1"]),
        ("Follow-up", report["follow_up"]),
        *report["phases"].items(),
    ]:
        n = row["returned"] + row["uncertain"] if row["uncertain"] is not None else None
        if name == "Follow-up" and not n and not row["returned"]:
            continue
        price = row["metrics"]["reported_cost_usd"]
        usd = "$" + price["amount"] if price["amount"] is not None else "—"
        failures = sum(x for s, x in row["outcomes"].items() if s != "succeeded")
        result.append(
            f"{name} · {usd} reported · {price['reported']}/{n if n is not None else '?'} priced · "
            f"{failures} unsuccessful · {row['refused']} refused · "
            f"{row['uncertain'] if row['uncertain'] is not None else '?'} uncertain"
        )
        if name == "Review":
            preview = report["preview"] or {}
            if (
                n
                and price["reported"] == n
                and preview.get("usd") is not None
                and preview.get("cost_samples")
            ):
                result.append(
                    f"Historical median ${preview['usd']:.4f} across "
                    f"{preview['cost_samples']} priced reviews"
                )
            for metric, item in row["metrics"].items():
                if metric != "reported_cost_usd" and item["reported"]:
                    result.append(
                        f"{metric.replace('_', ' ')} · {item['amount']} "
                        f"({item['reported']}/{n if n is not None else '?'})"
                    )
    return result
