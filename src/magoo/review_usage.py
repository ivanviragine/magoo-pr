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

    def subset(name: str, items: list[Row]) -> Row:
        summary = build(items, name)
        return {
            "returned": summary["returned"],
            "uncertain": summary["uncertain"],
            "basis": summary["basis"],
            **summary["metrics"]["reported_cost_usd"],
        }

    return {
        "unsuccessful": subset(
            "failed_calls",
            [c for c in original if c["status"] not in {"succeeded", "refused", "uncertain"}],
        ),
        "retries": subset(
            "retry_calls",
            [c for c in original if isinstance(c.get("attempt"), int) and c["attempt"] > 1],
        ),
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


def insights(
    run: store.RunFolder,
    report: Row,
    target: Row,
    findings: list[Row],
    prior: int | None,
    held: list[Row],
) -> Row:
    """Compare only findings open in the direct parent with a current history entry."""
    summary = report["usage_summary_v1"]
    old: Row = {}
    if prior is not None and 0 < prior < run.id:
        from magoo.engine.plan import PlanTargetSummary

        try:
            previous = store.read_json(store.RunFolder(run.root, prior).plan)
            old = PlanTargetSummary.model_validate(previous["target"]).model_dump()
        except (store.StoreError, ValueError, TypeError, KeyError):
            pass
    current = {f["id"]: f for f in findings}
    transitions: Counter[str] = Counter()
    revisited = {item["finding"]["id"]: item["finding"] for item in held}
    revisited.update(current)
    for f in revisited.values():
        history = {entry["run"]: entry["status"] for entry in f["history"]}
        if prior is not None and history.get(prior) == "open" and run.id in history:
            transitions[f["status"]] += 1
    digest = target.get("material_digest")
    return {
        "version": 1,
        "owner": "magoo",
        "run": run.id,
        "revision": summary["revision"],
        "files": target["files_changed"],
        "prior_files": old.get("files_changed"),
        "material_changed": digest != old["material_digest"]
        if digest and old.get("material_digest")
        else None,
        "new_open": sum(
            f["first_run"] == run.id and f["status"] == "open" for f in current.values()
        ),
        "rechecked": sum(transitions.values()),
        "resolved": transitions["resolved"],
        "still_open": transitions["open"],
        "unsuccessful": report["unsuccessful"],
        "retries": report["retries"],
    }


def insight_lines(info: Row) -> list[str]:
    result = [
        f"{info['new_open']} new open · {info['rechecked']} previously open revisited · "
        f"{info['resolved']} resolved · {info['still_open']} still open"
    ]
    if info["prior_files"] is not None:
        note = " · inputs changed, compare with care" if info["material_changed"] else ""
        result.append(f"Files reviewed {info['prior_files']} → {info['files']}{note}")
    for label, key in (("Unsuccessful", "unsuccessful"), ("Retry", "retries")):
        item = info[key]
        if item["returned"] or item["uncertain"]:
            price = "$" + item["amount"] if item["amount"] is not None else "—"
            result.append(
                f"{label} calls · {price} reported · "
                f"{item['reported']}/{item['returned']} returned priced · included in review"
            )
    return result


def evidence(run: store.RunFolder, data: Row, *, members: bool = False) -> Row:
    result = segments(run, members=members)
    result["insights_v1"] = insights(
        run, result, data["target"], data["findings"], data["prior"], data["held_back"]
    )
    del result["unsuccessful"], result["retries"]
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
        usd = (
            f"${price['amount']} reported [Provider]"
            if price["amount"] is not None
            else "Cost unknown"
        )
        failures = sum(x for s, x in row["outcomes"].items() if s != "succeeded")
        result.append(
            f"{name} · {usd} · {price['reported']}/{n if n is not None else '?'} priced · "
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
                    f"{preview['cost_samples']} priced reviews [Calculated · history]"
                )
            for metric, item in row["metrics"].items():
                if metric != "reported_cost_usd" and item["reported"]:
                    result.append(
                        f"{metric.replace('_', ' ')} · {item['amount']} "
                        f"({item['reported']}/{n if n is not None else '?'})"
                    )
    return result
