"""Unit coverage for review-skill v1.15 lenses, strict JSON schemas, prompts, and artifacts."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from magoo.method.lenses import LENS_DEFINITIONS, LENSES, normalize_lens, render_lenses
from magoo.method.prompts import IndexedDraft, baseline_prompt, challenger_prompt, reviewer_prompt
from magoo.method.schemas import (
    BaselineOutput,
    ChallengeOutput,
    CodeEvidenceRef,
    DigOutput,
    FinalChallengeOutput,
    JsonParseError,
    QuickChallengeClassifyOutput,
    ReconcileClassifyOutput,
    ReconcileOverlap,
    ReviewerOutput,
    ThreadOverlapOutput,
    extract_json_object,
    strict_json_schema,
)


def _assert_strict_objects(node: Any) -> None:
    if isinstance(node, list):
        for item in node:
            _assert_strict_objects(item)
        return
    if not isinstance(node, dict):
        return
    if node.get("type") == "object" or "properties" in node:
        assert node.get("additionalProperties") is False, f"Open object schema: {node}"
        props = node.get("properties", {})
        assert set(node.get("required", [])) == set(props.keys())
    for val in node.values():
        _assert_strict_objects(val)


def test_all_nine_review_skill_lenses_present_and_normalizable() -> None:
    assert len(LENSES) == 9
    assert set(LENSES) == set(LENS_DEFINITIONS)
    assert normalize_lens("Security") == "security"
    assert normalize_lens("Error handling & failure modes") == "error-handling"
    assert normalize_lens("unknown-lens") is None
    rendered = render_lenses(["security", "correctness"], weighted=["security"])
    assert "WEIGHTED" in rendered
    assert "### `security`" in rendered
    assert "### `correctness`" in rendered


@pytest.mark.parametrize(
    "model_cls",
    [
        BaselineOutput,
        ReviewerOutput,
        ChallengeOutput,
        ReconcileClassifyOutput,
        QuickChallengeClassifyOutput,
        FinalChallengeOutput,
        DigOutput,
        ThreadOverlapOutput,
    ],
)
def test_strict_json_schemas_enforce_closed_objects_and_all_required(model_cls: type[Any]) -> None:
    schema = strict_json_schema(model_cls)
    assert "$defs" not in schema
    _assert_strict_objects(schema)


def test_code_evidence_ref_validates_line_order() -> None:
    ref = CodeEvidenceRef(
        path="src/auth.py", start_line=10, end_line=12, excerpt="if user is None:"
    )
    assert ref.end_line == 12
    with pytest.raises(
        ValidationError, match="end_line must be greater than or equal to start_line"
    ):
        CodeEvidenceRef(path="src/auth.py", start_line=12, end_line=10, excerpt="if user is None:")


def test_strict_json_schema_preserves_title_field_inside_properties() -> None:
    """Stripping JSON Schema `title` metadata must NEVER delete model fields named `title`."""
    b_item = strict_json_schema(BaselineOutput)["properties"]["concerns"]["items"]
    assert "summary" in b_item["properties"]
    assert "summary" in b_item["required"]

    r_item = strict_json_schema(ReviewerOutput)["properties"]["findings"]["items"]
    assert "title" in r_item["properties"]
    assert "title" in r_item["required"]

    for cls in (ReconcileClassifyOutput, QuickChallengeClassifyOutput):
        f_item = strict_json_schema(cls)["properties"]["findings"]["items"]
        assert "title" in f_item["properties"]
        assert "title" in f_item["required"]


def test_extract_json_object_handles_raw_and_fenced_and_rejects_duplicate_keys() -> None:
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('Here is the answer:\n```json\n{"b": 2}\n```') == {"b": 2}
    with pytest.raises(JsonParseError):
        extract_json_object('{"a": 1, "a": 2}')
    with pytest.raises(JsonParseError):
        extract_json_object("no json here")


def test_reconcile_overlap_requires_a_linked_method_finding() -> None:
    with pytest.raises(ValidationError, match="needs a confirmed method finding ID"):
        ReconcileOverlap.model_validate({"baseline_id": "B1", "finding_ids": [], "note": "Overlap"})

    overlap = ReconcileOverlap(baseline_id="B1", finding_ids=["F1"], note="Same issue")
    assert overlap.finding_ids == ["F1"]


def test_prompts_include_untrusted_boundary_and_strict_instructions() -> None:
    b = baseline_prompt(diff_text="+x = 1", target_label="local", base_ref="main")
    assert "UNTRUSTED REVIEW DATA" in b
    assert "blind baseline" in b.lower()

    r = reviewer_prompt(
        seat_id="security",
        lenses=["security"],
        weighted=["security"],
        target_summary="pr #1",
        intent="fix auth",
        diff_text="+x = 1",
        diff_file_path="/tmp/target.diff",
        worktree_path="/tmp/wt",
        context_items=["Never use eval"],
        instructions=["Check auth bypass"],
        seat_instructions=None,
        related_snapshots=[],
        omissions=[],
        release_context="hotfix",
        files=(["app.py", "auth.py"], 2),
    )
    assert "security" in r
    assert "app.py" in r
    assert "hotfix" in r

    c = challenger_prompt(
        drafts=[
            IndexedDraft(
                id="F1",
                seat_id="security",
                family="anthropic",
                lens="security",
                title="Bug",
                location="app.py:1",
                evidence="bad",
                quote="x = 1",
                why="risky",
            )
        ],
        rigor="strict",
        target_summary="pr #1",
        worktree_path="/tmp/wt",
        related_snapshots=[],
        instructions=[],
    )
    assert "STRICT REFUTATION MODE" in c
    assert "F1" in c
    assert "Treat each candidate finding as a claim" in c
    assert "supports or refutes" in c
    assert "assess its behavior on the merits" in r
    assert "understand intended behavior; verify actual behavior in the code" in r


@pytest.mark.parametrize("note", ["Not checked", "N/A", "Not applicable.", "skipped"])
def test_lens_placeholders_do_not_count_as_review(note: str) -> None:
    from magoo.engine.receipts import validate_reviewer_output
    from magoo.method.schemas import ReviewerOutput

    output = ReviewerOutput.model_validate(
        {
            "comprehension": {"purpose": "Review", "files": [], "flow": "None"},
            "lens_notes": [{"lens": "correctness", "notes": note}],
            "findings": [],
        }
    )
    assert validate_reviewer_output(output, ["correctness"])
