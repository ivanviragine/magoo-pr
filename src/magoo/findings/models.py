"""Canonical finding models persisted in ``findings.json`` and ``classification.json``."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from magoo.method.schemas import CIEvidenceRef
from magoo.recipes.models import PRIORITY_ORDER, Priority

Status = Literal["open", "resolved", "dismissed", "refuted", "unconfirmed"]
Severity = Literal["Blocker", "Major", "Minor", "Nit"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TurnRef(_Model):
    run: int
    turn: str
    participant: str


class ResolvedEvidence(_Model):
    """Checked proof of a resolved finding against the current run's code."""

    kind: Literal["quote", "deletion"]
    locations: list[str] = Field(default_factory=list)
    text: str
    turn: TurnRef
    run: int


class HistoryEntry(_Model):
    run: int
    status: Status
    note: str | None = None


class AuthorNote(_Model):
    text: str
    at: str


class Dismissal(_Model):
    note: str
    at: str


class Objection(_Model):
    run: int
    participant: str
    text: str
    turn: TurnRef


class Finding(_Model):
    """One validated canonical finding with persistent ID and full provenance."""

    @property
    def manually_resolved(self) -> bool:
        return (
            self.status == "resolved"
            and self.author_resolution is not None
            and self.resolved_evidence is None
        )

    def can_reopen(self, run_id: int) -> bool:
        return (
            self.manually_resolved
            and bool(self.history)
            and self.history[-1].run == run_id
            and self.history[-1].status == "resolved"
        )

    id: str
    priority: Priority
    title: str
    location: str
    confidence: int = Field(ge=0, le=100)
    evidence: str
    impact: str
    action: str
    severity: Severity | None = None
    introduced: Literal["introduced", "worsened"] = "introduced"
    side: Literal["RIGHT", "LEFT"] | None = None
    quote: str = ""
    suggestion: str | None = None
    challenge_summary: str = ""
    requires_snapshot_evidence: bool = False
    status: Status = "open"
    first_run: int = 1
    new: bool = True
    raised_by: list[str] = Field(default_factory=list)
    families: list[str] = Field(default_factory=list)
    lenses: list[str] = Field(default_factory=list)
    turns: list[TurnRef] = Field(default_factory=list)
    notes: list[AuthorNote] = Field(default_factory=list)
    dismissal: Dismissal | None = None
    author_resolution: AuthorNote | None = None
    resolved_evidence: ResolvedEvidence | None = None
    remarks: list[str] = Field(default_factory=list)
    history: list[HistoryEntry] = Field(default_factory=list)
    objections: list[Objection] = Field(default_factory=list)
    ci_evidence: list[CIEvidenceRef] = Field(default_factory=list)

    @property
    def rank(self) -> int:
        return PRIORITY_ORDER[self.priority]

    @property
    def open_blocker(self) -> bool:
        return self.status == "open" and self.rank <= 1

    @property
    def number(self) -> int:
        digits = "".join(ch for ch in self.id if ch.isdigit())
        return int(digits) if digits else 0

    @property
    def body(self) -> str:
        lines = [
            f"Evidence/trigger: {self.evidence}",
            f"Impact: {self.impact}",
            f"Action: {self.action}",
        ]
        if self.severity:
            lines.insert(0, f"Severity: {self.severity}")
        if self.challenge_summary:
            lines.append(f"Challenge: {self.challenge_summary}")
        return "\n".join(lines)


class HeldBackFinding(_Model):
    finding: Finding
    reason: str


class Position(_Model):
    participant: str
    position: str
    turns: list[TurnRef] = Field(default_factory=list)


class Disagreement(_Model):
    topic: str
    positions: list[Position] = Field(default_factory=list)


class Failure(_Model):
    who: str
    phase: str
    cause: str


class RunOutcome(_Model):
    """Complete canonical result stored in ``findings.json``."""

    run: int
    prior: int | None = None
    status: Literal["clean", "findings"] = "clean"
    findings: list[Finding] = Field(default_factory=list)
    raw_findings: list[Finding] = Field(default_factory=list)
    held_back: list[HeldBackFinding] = Field(default_factory=list)
    release_checks: list[str] = Field(default_factory=list)
    dropped: list[str] = Field(default_factory=list)
    disagreements: list[Disagreement] = Field(default_factory=list)
    failures: list[Failure] = Field(default_factory=list)

    def get(self, finding_id: str) -> Finding:
        wanted = finding_id.strip().upper()
        for finding in self.findings:
            if finding.id.upper() == wanted:
                return finding
        for item in self.held_back:
            if item.finding.id.upper() == wanted:
                return item.finding
        for finding in self.raw_findings:
            if finding.id.upper() == wanted:
                return finding
        raise KeyError(f"No finding {finding_id} in run {self.run}.")

    def open_findings(self, *, include_all_held: bool = False) -> list[Finding]:
        """Include held blockers in verdicts and every open finding for explicit selection."""
        records = {item.id: item for item in self.findings}
        for held in self.held_back:
            item = held.finding
            if include_all_held or item.priority in {"P0", "P1"}:
                records.setdefault(item.id, item)
        return [item for item in records.values() if item.status == "open"]

    @property
    def manual_resolutions(self) -> int:
        records = [*self.findings, *(item.finding for item in self.held_back)]
        return sum(f.manually_resolved for f in records)

    def refresh_status(self) -> None:
        self.status = "findings" if self.open_findings() else "clean"

    def counts(self) -> dict[str, int]:
        out = {priority: 0 for priority in PRIORITY_ORDER}
        for finding in self.open_findings():
            out[finding.priority] += 1
        return out

    @property
    def held_blockers(self) -> int:
        return sum(item.finding.open_blocker for item in self.held_back)

    @property
    def blocking(self) -> list[Finding]:
        return [item for item in self.open_findings() if item.priority in {"P0", "P1"}]

    @property
    def is_clean(self) -> bool:
        return self.status == "clean" and not self.open_findings()


class Unclassified(_Model):
    """Confirmed by the challenger, with no assigned severity yet."""

    id: str
    title: str
    location: str
    evidence: str


class ReviewCheckpoint(_Model):
    """The latest verified work in an incomplete run, separate from published findings."""

    run: int
    plan_id: str
    revision: str
    phase: str
    outcome: RunOutcome | None = None
    unclassified: list[Unclassified] = Field(default_factory=list)
