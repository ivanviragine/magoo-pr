"""Unit coverage for review-skill v1.15 lenses, strict JSON schemas, prompts, and artifacts."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from magoo.method.lenses import LENS_DEFINITIONS, LENSES, normalize_lens, render_lenses
from magoo.method.prompts import (
    IndexedDraft,
    baseline_prompt,
    challenger_prompt,
    quick_challenge_classify_prompt,
    repair_prompt,
    reviewer_prompt,
)
from magoo.method.schemas import (
    BaselineOutput,
    ChallengeOutput,
    CIEvidenceRef,
    CodeEvidenceRef,
    DigOutput,
    FinalChallengeOutput,
    JsonParseError,
    QuickChallengeClassifyOutput,
    ReconcileClassifyOutput,
    ReconcileOverlap,
    ReviewerOutput,
    ThreadOverlapOutput,
    discard_malformed_challenge_evidence,
    extract_json_object,
    strict_json_schema,
)
from magoo.targets.ci import CICheckRecord, CISnapshot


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
    custom = render_lenses(["security"], instructions={"security": "- Only the token cache."})
    assert "Only the token cache." in custom
    assert "AuthZ" not in custom
    assert "### `security`" in custom
    defined = render_lenses(
        ["billing"],
        catalog={"billing": ("Billing", "- Charges match the invoice.")},
    )
    assert "### `billing` — Billing" in defined
    assert "Charges match the invoice." in defined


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


def test_code_evidence_ref_orders_a_reversed_line_range() -> None:
    ref = CodeEvidenceRef(
        path="src/auth.py", start_line=10, end_line=12, excerpt="if user is None:"
    )
    assert (ref.start_line, ref.end_line) == (10, 12)
    reversed_ref = CodeEvidenceRef.model_validate(
        {"path": "src/auth.py", "start_line": "12", "end_line": 10, "excerpt": "if user is None:"}
    )
    assert (reversed_ref.start_line, reversed_ref.end_line) == (10, 12)
    with pytest.raises(ValidationError):
        CodeEvidenceRef(path="src/auth.py", start_line=0, end_line=10, excerpt="if user is None:")


def _ci_ref(**changes: Any) -> dict[str, Any]:
    return {
        "check_name": "CI/test",
        "status": "failing",
        "commit_sha": "abc1234567",
        "addresses_trigger_path": True,
        "relevance": "Fails on the trigger path.",
        **changes,
    }


def _verdict(fid: str, verdict: str, **evidence: Any) -> dict[str, Any]:
    return {
        "id": fid,
        "verdict": verdict,
        "challenge": "Tried to refute it.",
        "plausibility": "Reachable.",
        "dominance": "Independent.",
        "specificity": "Introduced.",
        "evidence": "app.py:6 divides unguarded.",
        **evidence,
    }


def test_challenge_evidence_cleanup_never_hides_a_finding() -> None:
    bad_ci = {"check": "CI/test", "commit": "abc1234567", "summary": "Failed."}
    bad_code = {"path": "app.py", "start_line": 0, "end_line": 2, "excerpt": "x"}
    good_code = {"path": "app.py", "start_line": 6, "end_line": 6, "excerpt": "return a / b"}
    payload = {
        "verdicts": [
            _verdict("F1", "confirmed", ci_evidence=[bad_ci, _ci_ref()], code_evidence=[bad_code]),
            _verdict("F2", "dropped", code_evidence=[bad_code, good_code]),
            _verdict("F3", "unconfirmed", ci_evidence=[_ci_ref(status=None)]),
            _verdict("F4", "dropped", ci_evidence=[bad_ci]),
            _verdict("F5", "confirmed", ci_evidence=None),
        ]
    }

    cleaned, notes = discard_malformed_challenge_evidence(payload)

    assert payload["verdicts"][0]["ci_evidence"] == [bad_ci, _ci_ref()]  # input untouched
    f1, f2, f3, f4, f5 = cleaned["verdicts"]
    assert f1["ci_evidence"] == [_ci_ref()] and f1["code_evidence"] == []
    assert f2["code_evidence"] == [good_code]
    # CI evidence on a verdict that removes a finding keeps failing validation.
    assert f3["ci_evidence"] == [_ci_ref(status=None)]
    assert f4["ci_evidence"] == [bad_ci]
    assert f5["ci_evidence"] == []
    assert notes[0].startswith("F1 code_evidence[0] (start_line:")
    assert notes[1].startswith("F1 ci_evidence[0] (check_name: Field required;")
    assert "check: Extra inputs are not permitted" in notes[1]
    assert notes[2].startswith("F2 code_evidence[0] (start_line:")
    assert notes[3] == "F5 ci_evidence: expected a list"
    assert len(notes) == 4
    with pytest.raises(ValidationError):
        ChallengeOutput.model_validate(cleaned)  # F3 and F4 still fail

    salvageable = {"verdicts": [f1, f2, f5]}
    assert discard_malformed_challenge_evidence(salvageable)[1] == []
    assert len(ChallengeOutput.model_validate(salvageable).verdicts) == 3
    assert discard_malformed_challenge_evidence({"verdicts": "oops"}) == ({"verdicts": "oops"}, [])


def test_repair_prompt_names_every_required_key_when_a_schema_is_given() -> None:
    plain = repair_prompt(["verdicts.0.ci_evidence.0.status: Field required"])
    assert "JSON Schema" not in plain

    with_schema = repair_prompt(
        ["verdicts.0.ci_evidence.0.status: Field required"],
        previous_output='{"verdicts": []}',
        schema=strict_json_schema(ChallengeOutput),
    )
    assert "use exactly those key names and no others" in with_schema
    assert (
        '"required":["check_name","status","commit_sha","addresses_trigger_path","relevance"]'
        in with_schema
    )
    assert with_schema.index("JSON Schema") < with_schema.index("<previous-output>")


def _contract(prompt: str) -> dict[str, Any]:
    block = prompt.split("## Output format (strict JSON)", 1)[1].split("```json\n", 1)[1]
    loaded = json.loads(block.split("\n```", 1)[0])
    assert isinstance(loaded, dict)
    return loaded


def test_challenge_prompts_show_the_full_ci_evidence_shape_when_ci_is_present() -> None:
    snapshot = CISnapshot(
        reviewed_commit_sha="abc1234567",
        status="failing",
        checks=[
            CICheckRecord(
                name="CI/test",
                source="check_run",
                commit_sha="abc1234567",
                status="failing",
            )
        ],
    )
    challenge_block = snapshot.render_context_block()
    reviewer_block = snapshot.render_context_block(cite_evidence=False)
    assert "Each entry is an object with exactly these keys: `check_name`" in challenge_block
    assert "`ci_evidence`" not in reviewer_block
    assert "name the check and its status in the finding's evidence" in reviewer_block

    draft = IndexedDraft(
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
    common: dict[str, Any] = {
        "drafts": [draft],
        "rigor": "standard",
        "target_summary": "pr #1",
        "worktree_path": "/tmp/wt",
    }
    quick_args: dict[str, Any] = {
        "min_priority": "P3",
        "confidence_floor": 0,
        "max_findings": 0,
        "verbosity": "normal",
        "instructions": [],
    }
    ci_keys = set(CIEvidenceRef.model_fields)
    for build in (
        lambda block: challenger_prompt(
            **common, related_snapshots=[], instructions=[], ci_block=block
        ),
        lambda block: quick_challenge_classify_prompt(**common, **quick_args, ci_block=block),
    ):
        with_ci = _contract(build(challenge_block))["verdicts"][0]["ci_evidence"]
        assert [set(entry) for entry in with_ci] == [ci_keys]
        assert _contract(build(""))["verdicts"][0]["ci_evidence"] == []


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
    b = baseline_prompt(target_label="PR #123", patch="target.diff", intent="Fix stale metrics")
    assert "Review this PR" in b and "Do not invoke skills." in b
    assert "PR #123" in b and "target.diff" in b and "Fix stale metrics" in b
    assert all(name not in b for name in ("Magoo", "REVIEW.md", "lens", "priority"))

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
    assert "AuthZ/AuthN" in r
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
