"""Text-first labels shared by the review reader, phase documents and live steps."""

from hashlib import sha256
from html import escape

_SEATS = {
    "baseline": "gold",
    "reviewer": "blue",
    "correctness": "blue",
    "security": "pink",
    "design": "violet",
    "operations": "teal",
    "challenger": "red",
}
_PALETTE = tuple(dict.fromkeys(_SEATS.values()))
_STATES = {
    "new": "blue",
    "updated": "violet",
    "reopened": "red",
    "open": "gold",
    "still open": "gold",
    "recurring": "pink",
    "resolved": "teal",
    "verified fix": "teal",
    "manually resolved": "gold",
    "held back": "gold",
    "unconfirmed": "gold",
}


def reviewer_tone(name: str) -> str:
    key = name.casefold()
    if key in _SEATS:
        return _SEATS[key]
    return _PALETTE[sha256(key.encode()).digest()[0] % len(_PALETTE)]


def reviewer_badge(name: str) -> str:
    return f"<span class='chip reviewer tone-{reviewer_tone(name)}'>{escape(name)}</span>"


def lifecycle_badge(label: str) -> str:
    tone = _STATES.get(label.casefold(), "muted")
    return f"<span class='chip lifecycle tone-{tone}'>{escape(label)}</span>"


def confidence_badge(score: int) -> str:
    if score >= 85:
        label, tone = "High", "teal"
    elif score >= 70:
        label, tone = "Medium", "blue"
    else:
        label, tone = "Low", "gold"
    return (
        f"<span class='chip confidence tone-{tone}' "
        "title='Confidence · Low 0-69% · Medium 70-84% · High 85-100%'>"
        f"{score}% · {label}</span>"
    )
