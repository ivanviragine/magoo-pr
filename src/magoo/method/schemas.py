"""Strict Pydantic schemas and JSON-schema builders for every Magoo pipeline stage.

OpenAI/Codex ``--output-schema`` and Antigravity ``--json-schema`` require every
object in a JSON Schema to declare ``additionalProperties: false`` and list every
property in ``required``. Every schema model here therefore uses typed lists rather
than open ``dict[str, ...]`` mappings, and :func:`strict_json_schema` normalizes
the emitted JSON Schema for all providers.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Priority = Literal["P0", "P1", "P2", "P3"]
Severity = Literal["Blocker", "Major", "Minor", "Nit"]

_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Stage 1A: Blind Baseline (Phase 0) ------------------------------------


class BaselineConcern(_StrictModel):
    id: NonEmpty
    summary: NonEmpty
    location: str = ""
    details: NonEmpty


class BaselineOutput(_StrictModel):
    concerns: list[BaselineConcern]
    no_concerns_reason: str | None = None

    @model_validator(mode="after")
    def _non_empty_or_explained(self) -> BaselineOutput:
        if not self.concerns and not (self.no_concerns_reason and self.no_concerns_reason.strip()):
            raise ValueError(
                "Provide at least one concern or explain why there are none in no_concerns_reason."
            )
        ids = [concern.id for concern in self.concerns]
        if len(set(ids)) != len(ids) or any(not re.fullmatch(r"B[1-9][0-9]*", key) for key in ids):
            raise ValueError("Use unique baseline concern IDs such as B1, B2.")
        return self


# --- Stage 1B: Method / Lens Reviewer (Phases 2-4) -------------------------


class FileRole(_StrictModel):
    path: NonEmpty
    role: NonEmpty


class Comprehension(_StrictModel):
    purpose: NonEmpty
    files: list[FileRole]
    flow: NonEmpty


class LensNote(_StrictModel):
    lens: NonEmpty
    notes: NonEmpty


class DraftCandidate(_StrictModel):
    title: NonEmpty
    lens: NonEmpty
    location: NonEmpty
    evidence: NonEmpty
    quote: str = ""
    why: NonEmpty


class ReviewerOutput(_StrictModel):
    comprehension: Comprehension
    lens_notes: list[LensNote]
    findings: list[DraftCandidate]


# --- Stage 2: Adversarial Challenge (Phases 5-6) ---------------------------


class CodeEvidenceRef(_StrictModel):
    """One verifiable code reference in the pinned review snapshot."""

    path: NonEmpty
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    excerpt: NonEmpty

    @model_validator(mode="after")
    def _ordered_range(self) -> CodeEvidenceRef:
        # Accept a reversed range: excerpt verification still checks the cited lines.
        if self.end_line < self.start_line:
            self.start_line, self.end_line = self.end_line, self.start_line
        return self


class CIEvidenceRef(_StrictModel):
    """One verifiable CI check provenance reference bound to the reviewed commit."""

    check_name: NonEmpty
    status: Literal["passing", "failing", "missing", "stale"]
    commit_sha: NonEmpty
    addresses_trigger_path: bool
    relevance: NonEmpty


class ChallengeVerdict(_StrictModel):
    id: NonEmpty
    verdict: Literal["confirmed", "unconfirmed", "dropped"]
    challenge: NonEmpty
    plausibility: NonEmpty
    dominance: NonEmpty
    specificity: NonEmpty
    evidence: NonEmpty
    depends_on_outside_diff: bool = False
    missing_snapshot: NonEmpty | None = None
    code_evidence: list[CodeEvidenceRef] = Field(default_factory=list)
    ci_evidence: list[CIEvidenceRef] = Field(default_factory=list)


class ChallengeOutput(_StrictModel):
    verdicts: list[ChallengeVerdict]


_EVIDENCE_REF_MODELS: dict[str, type[BaseModel]] = {
    "code_evidence": CodeEvidenceRef,
    "ci_evidence": CIEvidenceRef,
}


def validation_errors(exc: ValidationError) -> list[str]:
    """Render Pydantic errors as ``path: message`` lines for repair prompts and receipts."""
    lines: list[str] = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        path = ".".join(str(part) for part in error["loc"]) or "output"
        lines.append(f"{path}: {error['msg']}")
    return lines


def discard_malformed_challenge_evidence(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Drop Stage 2 evidence entries that fail their schema where that cannot hide a finding.

    A malformed ``ci_evidence`` entry is dropped only from a ``confirmed`` verdict.
    Full reviews use the returned notes to keep verdicts with malformed code citations
    under review. Returns the cleaned payload and one note per discarded entry.
    """
    verdicts = payload.get("verdicts")
    if not isinstance(verdicts, list):
        return payload, []
    cleaned = copy.deepcopy(payload)
    notes: list[str] = []
    for index, verdict in enumerate(cleaned["verdicts"]):
        if not isinstance(verdict, dict):
            continue
        raw_id = verdict.get("id")
        label = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"verdict {index}"
        for key, ref_model in _EVIDENCE_REF_MODELS.items():
            if key not in verdict:
                continue
            if key == "ci_evidence" and verdict.get("verdict") != "confirmed":
                continue
            refs = verdict[key]
            if not isinstance(refs, list):
                verdict[key] = []
                notes.append(f"{label} {key}: expected a list")
                continue
            kept: list[Any] = []
            for position, ref in enumerate(refs):
                try:
                    ref_model.model_validate(ref)
                except ValidationError as exc:
                    reason = "; ".join(validation_errors(exc))
                    notes.append(f"{label} {key}[{position}] ({reason})")
                    continue
                kept.append(ref)
            verdict[key] = kept
    return cleaned, notes


# --- Stage 3: Reconcile & Classify (Phases 7-8) ----------------------------


class ReconcileOverlap(_StrictModel):
    baseline_id: NonEmpty
    finding_ids: list[NonEmpty]
    note: NonEmpty

    @field_validator("finding_ids")
    @classmethod
    def _require_linked_findings(cls, ids: list[str]) -> list[str]:
        if not ids:
            raise ValueError(
                "An overlap needs a confirmed method finding ID. Use baseline_only otherwise."
            )
        return ids


class BaselineOnlyVerdict(_StrictModel):
    baseline_id: NonEmpty
    promoted: bool
    investigation: NonEmpty
    reason: NonEmpty


class MethodOnlyCheck(_StrictModel):
    finding_id: NonEmpty
    kept: bool
    reason: NonEmpty


class ReconciliationSection(_StrictModel):
    in_both: list[ReconcileOverlap]
    baseline_only: list[BaselineOnlyVerdict]
    method_only: list[MethodOnlyCheck]


class ClassifiedFinding(_StrictModel):
    id: NonEmpty
    source_ids: list[NonEmpty]
    title: NonEmpty
    priority: Priority
    severity: Severity | None = None
    introduced: Literal["introduced", "worsened"]
    confidence: int = Field(ge=0, le=100)
    location: NonEmpty
    side: Literal["RIGHT", "LEFT"] | None = None
    quote: str = ""
    evidence: NonEmpty
    impact: NonEmpty
    action: NonEmpty
    suggestion: str | None = None
    challenge_summary: NonEmpty


class DroppedItem(_StrictModel):
    id: NonEmpty
    reason: NonEmpty


class DisagreementPosition(_StrictModel):
    participant: NonEmpty
    position: NonEmpty


class DisagreementItem(_StrictModel):
    topic: NonEmpty
    positions: list[DisagreementPosition]


class PriorVerdictItem(_StrictModel):
    id: NonEmpty
    verdict: Literal["resolved", "still_open"]
    evidence_kind: Literal["quote", "deletion"] | None = None
    evidence_text: str | None = None
    evidence_path: str | None = None
    comment: str = ""
    same_as_new: list[str] = Field(default_factory=list)
    objection: str | None = None


class ReconcileClassifyOutput(_StrictModel):
    reconciliation: ReconciliationSection
    status: Literal["clean", "findings"]
    findings: list[ClassifiedFinding]
    release_checks: list[str]
    dropped: list[DroppedItem]
    disagreements: list[DisagreementItem]
    prior_verdicts: list[PriorVerdictItem]

    @model_validator(mode="after")
    def _status_matches(self) -> ReconcileClassifyOutput:
        if self.status == "clean" and self.findings:
            raise ValueError("status 'clean' requires an empty findings list")
        if self.status == "findings" and not self.findings:
            raise ValueError("status 'findings' requires at least one finding")
        ids = [item.id for item in self.findings]
        if len(ids) != len(set(ids)):
            raise ValueError("finding ids must be unique")
        return self


class QuickChallengeClassifyOutput(_StrictModel):
    """Combined Stage 2 for the fast ``quick`` recipe (Challenge + Classify)."""

    verdicts: list[ChallengeVerdict]
    status: Literal["clean", "findings"]
    findings: list[ClassifiedFinding]
    release_checks: list[str]
    dropped: list[DroppedItem]
    prior_verdicts: list[PriorVerdictItem]

    @model_validator(mode="after")
    def _status_matches(self) -> QuickChallengeClassifyOutput:
        if self.status == "clean" and self.findings:
            raise ValueError("status 'clean' requires an empty findings list")
        if self.status == "findings" and not self.findings:
            raise ValueError("status 'findings' requires at least one finding")
        ids = [item.id for item in self.findings]
        if len(ids) != len(set(ids)):
            raise ValueError("finding ids must be unique")
        return self


# --- Phase 10 Interactive Dig ----------------------------------------------


class FinalChallengeAssessment(_StrictModel):
    """Classification needed when Phase 9 confirms a draft omitted by reconciliation."""

    confidence: int = Field(ge=0, le=100)
    introduced: Literal["introduced", "worsened"]
    impact: NonEmpty
    action: NonEmpty


class FinalChallengeVerdict(_StrictModel):
    id: NonEmpty
    verdict: Literal["confirmed", "refuted", "unconfirmed"]
    evidence: NonEmpty
    priority: Priority | None
    depends_on_outside_diff: bool = False
    code_evidence: list[CodeEvidenceRef] = Field(default_factory=list)
    ci_evidence: list[CIEvidenceRef] = Field(default_factory=list)
    assessment: FinalChallengeAssessment | None = None
    max_unconfirmed_priority: Literal["P2", "P3"] | None = None

    @model_validator(mode="after")
    def _priority_for_confirmed_only(self) -> FinalChallengeVerdict:
        if (self.verdict == "confirmed") != (self.priority is not None):
            raise ValueError("Set a priority only for a confirmed finding.")
        if self.max_unconfirmed_priority is not None and self.verdict != "unconfirmed":
            raise ValueError("Set max_unconfirmed_priority only for an unconfirmed draft.")
        return self


class FinalChallengeOutput(_StrictModel):
    verdicts: list[FinalChallengeVerdict]
    review_complete: bool
    summary: NonEmpty


class DigOutput(_StrictModel):
    verdict: Literal["confirmed", "reprioritize", "drop"]
    priority: Priority | None = None
    challenge: NonEmpty
    plausibility: NonEmpty
    dominance: NonEmpty
    specificity: NonEmpty
    rationale: NonEmpty
    depends_on_outside_diff: bool = False
    code_evidence: list[CodeEvidenceRef] = Field(default_factory=list)
    proposed_draft: str | None = None

    @model_validator(mode="after")
    def _priority_matches_verdict(self) -> DigOutput:
        if self.verdict == "reprioritize" and self.priority is None:
            raise ValueError("Set a priority when verdict is 'reprioritize'.")
        if self.verdict == "drop" and self.priority is not None:
            raise ValueError("Set priority to null when verdict is 'drop'.")
        return self


class ThreadOverlapMatch(_StrictModel):
    finding_id: NonEmpty
    thread_id: NonEmpty
    likely_overlap: bool
    reason: NonEmpty


class ThreadOverlapOutput(_StrictModel):
    matches: list[ThreadOverlapMatch]


# --- Strict JSON Schema normalization & JSON extraction --------------------


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Build a strict JSON Schema accepted by Claude, Codex, and Antigravity.

    Resolves ``$defs``/``$ref`` inline, enforces ``additionalProperties: false``,
    and lists every property in ``required`` on every object schema.
    """
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def _transform(node: Any) -> Any:
        if isinstance(node, list):
            return [_transform(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref_name = str(node["$ref"]).rsplit("/", 1)[-1]
            target = copy.deepcopy(defs[ref_name])
            return _transform(target)
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in {"title", "default"}:
                continue
            if key == "properties" and isinstance(value, dict):
                out["properties"] = {
                    prop_name: _transform(prop_schema) for prop_name, prop_schema in value.items()
                }
                continue
            out[key] = _transform(value)
        if out.get("type") == "object" or "properties" in out:
            out["type"] = "object"
            props = out.get("properties", {})
            out["required"] = list(props.keys())
            out["additionalProperties"] = False
        return out

    transformed = _transform(raw)
    assert isinstance(transformed, dict)
    return transformed


class JsonParseError(ValueError):
    """Model output could not be decoded into a single JSON object."""


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def extract_json_object(raw: str | None) -> dict[str, Any]:
    """Parse one JSON object from raw text or a fenced JSON code block."""
    if not raw or not raw.strip():
        raise JsonParseError("response was empty")
    text = raw.strip()
    candidates = [text]
    for match in _FENCE.finditer(text):
        candidates.append(match.group(1).strip())
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    last_error = "no JSON object found"
    for candidate in candidates:
        try:
            loaded = json.loads(candidate, object_pairs_hook=_reject_duplicate_keys)
        except ValueError as exc:
            last_error = str(exc)
            continue
        if isinstance(loaded, dict):
            return loaded
        last_error = f"expected a JSON object, got {type(loaded).__name__}"
    raise JsonParseError(f"could not parse JSON object: {last_error}")
