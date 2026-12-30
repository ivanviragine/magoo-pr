"""Reviewer capacity policy for explicitly opted-in plans."""

from __future__ import annotations

from crossby import api
from crossby.api import CapacityPreview

CAPACITY_MODEL_SOURCE = "capacity preview"


def read_capacity(target: api.CapacityTarget, *, estimate: bool = True) -> CapacityPreview:
    """Quota is a ranking hint. A failed probe must not cancel a valid call."""
    try:
        readings = (
            api.preview_capacity((target,))
            if estimate
            else api.preview_capacity((target,), estimate_runs=False)
        )
        if readings:
            return readings[0]
    except Exception:
        pass
    return CapacityPreview(target=target, status="unknown", reason="No quota reading.")


def eligible_capacity(preview: CapacityPreview) -> bool:
    """Require fresh known headroom in every window and rule out known overruns."""
    if preview.status != "available" or not preview.windows:
        return False
    for window in preview.windows:
        if window.fit == "exceeds":
            return False
        if window.reading.unlimited:
            continue
        available = (
            window.remaining_percent
            if window.remaining_percent is not None
            else window.remaining_requests
        )
        if available is None or available <= 0:
            return False
    return True


def capacity_rank(preview: CapacityPreview) -> tuple[bool, float]:
    """Prefer estimated fits, then observed headroom among comparable candidates."""
    fitted = all(window.fit == "fits" for window in preview.windows)
    limiting = preview.limiting_window
    remaining = limiting.remaining_percent if limiting is not None else None
    return fitted, remaining if remaining is not None else -1.0


def capacity_summary(preview: CapacityPreview) -> str:
    if not preview.windows:
        return preview.reason or "Quota binding unavailable."
    limiting = preview.limiting_window
    if limiting is None:
        return "No limiting quota window was reported."
    window = limiting.reading
    headroom = (
        f"{limiting.remaining_percent:.1f}% remaining"
        if limiting.remaining_percent is not None
        else f"{limiting.remaining_requests} requests remaining"
    )
    estimate = limiting.estimate
    cost = (
        f"estimate {estimate.quantity:g} {estimate.unit.replace('_', ' ')} "
        f"({estimate.confidence} confidence)"
        if estimate is not None
        else "run consumption unknown"
    )
    observed = (
        preview.observed_at.isoformat(timespec="seconds") if preview.observed_at else "unknown"
    )
    status = preview.reason or (
        "estimated run exceeds headroom" if limiting.fit == "exceeds" else ""
    )
    return (
        f"{window.name} {window.period or ''} · {headroom} · {cost} · "
        f"{preview.source or 'provider'} at {observed}" + (f" · {status}" if status else "")
    )
