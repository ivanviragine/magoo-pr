"""Review the drafted comments, then send confirmed batches and one final verdict."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import structlog

from magoo.report.diff import DiffAnchor, DiffIndex, DiffSide
from magoo.report.threads import (
    ReviewThread,
    ThreadOverlap,
    ThreadReply,
    fetch_review_threads,
    post_thread_reply,
)
from magoo.targets.base import PullRequestIdentity
from magoo.ui.console import console

log = structlog.get_logger(__name__)

_ANCHOR = re.compile(r"`?([\w./\-]+\.[A-Za-z0-9_]+):(\d+)(?:-(\d+))?`?")
_LOCATION = re.compile(r"([^`\r\n]+):(\d+)(?:-(\d+))?")
_ANCHOR_FIELD = re.compile(r"^\*\*Anchor:\*\*[ \t]+([^\r\n]+)", re.M)
_FINDING_ID = re.compile(
    r"^\s*(?:[-*]\s*)?\*{0,2}Finding ID(?::\*{0,2}|\*{0,2}\s*:)\s*`?([^`\s]+)`?\s*$",
    re.I | re.M,
)
_PRIORITY = re.compile(r"\bP([0-3])\b")
_SIDE_HINT = re.compile(
    r"^\s*(?:[-*]\s*)?\*{0,2}Side(?::\*{0,2}|\*{0,2}\s*:)\s*`?(LEFT|RIGHT)`?\s*$",
    re.I | re.M,
)
_HEADING = re.compile(r"^#{2,4}[ \t]+")
_DRAFT_HEADER = re.compile(
    r"##[ \t]+[^\r\n]+\r?\n(?:[ \t]*\r?\n)*"
    r"\*\*Finding ID:\*\*[^\r\n]+\r?\n"
    r"\*\*Anchor:\*\*[^\r\n]+\r?\n"
    r"(?:\*\*Side:\*\*[^\r\n]+\r?\n)?\*\*Confidence:\*\*"
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DRAFT_FIELD = re.compile(
    r"^\s*\*{0,2}(Anchor|Finding ID|Side|Overlap|Why|Confidence)\*{0,2}\s*:", re.I
)
_BODY_NOTES_HEADING = "**Additional notes** (no single line to anchor to):"


def parse_anchor(value: str) -> tuple[str, int, int | None] | None:
    """Return a structured ``path:line[-end_line]`` anchor, if exact."""
    match = _LOCATION.fullmatch(value.strip().removeprefix("`").removesuffix("`"))
    if match is None:
        return None
    return match.group(1), int(match.group(2)), int(match.group(3)) if match.group(3) else None


class PostError(RuntimeError):
    """A review could not be posted."""


class UnconfirmedPostError(PostError):
    """The request was attempted, and GitHub's final outcome is unknown."""


class StalePullRequestError(PostError):
    """The PR advanced after Magoo reviewed its pinned head."""


@dataclass(slots=True)
class DraftComment:
    """One inline comment the reviewer drafted."""

    path: str
    line: int
    body: str
    priority: str = "P2"
    finding_id: str | None = None
    end_line: int | None = None
    kept: bool = True
    anchor: DiffAnchor | None = None
    side_hint: DiffSide | None = None

    def to_payload(self) -> dict[str, object]:
        """Return a payload only after the pinned diff proved the location."""
        if self.anchor is None:
            raise ValueError("Draft comment anchor was not validated against the reviewed diff")
        payload = self.anchor.payload_fields()
        payload["body"] = self.body
        return payload


@dataclass(slots=True)
class BodyNote:
    """One finding that must be delivered in the review body, not inline."""

    body: str
    finding_id: str | None = None


@dataclass(slots=True)
class WalkResult:
    """Outcome of walking the drafts."""

    kept: list[DraftComment] = field(default_factory=list)
    skipped: int = 0
    posted: bool = False
    unanchored: list[str] = field(default_factory=list)
    """Drafts with no usable `path:line`. Never silently dropped — they go into
    the review body so the observation still reaches the author."""
    unanchored_ids: list[str | None] = field(default_factory=list)
    replies: list[ThreadReply] = field(default_factory=list)
    """Drafts explicitly redirected by the user as replies on existing PR threads."""
    cancelled: bool = False

    @property
    def kept_count(self) -> int:
        """Total outward-facing observations kept across all delivery forms."""
        return len(self.kept) + len(self.unanchored) + len(self.replies)


@dataclass(frozen=True, slots=True)
class DeliverySnapshot:
    """Mutable GitHub state read only after the independent review finishes."""

    current_head_sha: str
    current_base_sha: str
    review_comments: list[dict[str, object]]
    review_bodies: list[str] = field(default_factory=list)
    review_threads: list[ReviewThread] = field(default_factory=list)
    reviews: list[dict[str, object]] = field(default_factory=list)


def parse_drafts(content: str) -> tuple[list[DraftComment], list[str]]:
    """Split ``comments-draft.md`` into anchored comments and unanchored notes."""
    comments: list[DraftComment] = []
    unanchored: list[str] = []

    for block in _blocks(content):
        anchor_field = _ANCHOR_FIELD.search(block)
        if anchor_field is not None:
            anchor = parse_anchor(anchor_field[1])
        else:
            legacy_anchor = _ANCHOR.search(block)
            anchor = parse_anchor(legacy_anchor[0]) if legacy_anchor else None
        finding_id_match = _FINDING_ID.search(block)
        priority_match = _PRIORITY.search(block)
        side_match = _SIDE_HINT.search(block)
        priority = f"P{priority_match.group(1)}" if priority_match else "P2"
        if anchor is None:
            if block.strip():
                unanchored.append(block.strip())
            continue
        comments.append(
            DraftComment(
                path=anchor[0],
                line=anchor[1],
                end_line=anchor[2],
                body=_clean_body(block),
                priority=priority,
                finding_id=finding_id_match.group(1) if finding_id_match else None,
                side_hint=(side_match.group(1).upper() if side_match else None),  # type: ignore[arg-type]
            )
        )
    return comments, unanchored


def draft_finding_ids(content: str) -> set[str]:
    """Identify saved drafts even when their anchors cannot be used inline."""
    return {
        match[1].upper()
        for block in _blocks(content)
        if (match := _FINDING_ID.search(block)) is not None
    }


def validate_drafts(drafts: list[DraftComment], diff: str) -> tuple[list[DraftComment], list[str]]:
    """Resolve every draft against *diff*, retaining failures in body form."""
    index = DiffIndex.parse(diff)
    valid: list[DraftComment] = []
    invalid: list[str] = []
    for draft in drafts:
        item = resolve_draft(draft, index)
        if isinstance(item, DraftComment):
            valid.append(item)
        else:
            invalid.append(item.body)
    return valid, invalid


def resolve_draft(draft: DraftComment, index: DiffIndex) -> DraftComment | BodyNote:
    """Anchor one draft, preserving its text as a body note if the anchor fails."""
    anchor = index.resolve(draft.path, draft.line, draft.end_line, draft.side_hint)
    if anchor is None:
        return BodyNote(body=_invalid_anchor_note(draft), finding_id=draft.finding_id)
    return replace(draft, anchor=anchor)


def deduplicate_drafts(
    drafts: list[DraftComment], existing: list[dict[str, object]]
) -> tuple[list[DraftComment], int]:
    """Drop drafts equivalent to any existing inline PR review comment."""
    existing_keys = {
        key for comment in existing if (key := _existing_comment_key(comment)) is not None
    }
    kept = [draft for draft in drafts if _draft_key(draft) not in existing_keys]
    return kept, len(drafts) - len(kept)


def deduplicate_body_notes(notes: list[str], review_bodies: list[str]) -> tuple[list[str], int]:
    """Drop body-only notes already delivered in an existing review body.

    New payloads carry an invisible content fingerprint for exact matching.
    The parsed legacy keys keep idempotence for Magoo reviews posted before the
    marker existed.
    """
    legacy_keys: set[str] = set()
    for body in review_bodies:
        legacy_keys.update(_legacy_body_note_keys(body))

    kept = [
        note
        for note in notes
        if _normalize_body(note) not in legacy_keys
        and not any(_body_note_marker(note) in body for body in review_bodies)
    ]
    return kept, len(notes) - len(kept)


def _blocks(content: str) -> list[str]:
    """Split generated drafts on their metadata headers and accept older heading-only drafts."""
    headings: list[int] = []
    draft_headers: list[int] = []
    separators: list[tuple[int, int]] = []
    fence = ""
    offset = 0
    for line in content.splitlines(keepends=True):
        start = offset
        offset += len(line)
        marker = _FENCE.fullmatch(line.rstrip("\r\n"))
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
        elif _HEADING.match(line):
            headings.append(start)
            if _DRAFT_HEADER.match(content, start):
                draft_headers.append(start)
        elif re.fullmatch(r"-{3,}", line.strip()):
            separators.append((start, offset))

    starts = draft_headers or headings
    if starts:
        ends = [*starts[1:], len(content)]
        return [content[start:end] for start, end in zip(starts, ends, strict=True)]
    chunks = []
    start = 0
    for end, next_start in [*separators, (len(content), len(content))]:
        if (chunk := content[start:end]).strip():
            chunks.append(chunk)
        start = next_start
    return chunks


def _clean_body(block: str) -> str:
    """Strip the leading draft heading and metadata, preserving the Markdown body."""
    lines = block.splitlines()
    start = 1 if lines and _HEADING.match(lines[0]) else 0
    while start < len(lines) and (not lines[start].strip() or _DRAFT_FIELD.match(lines[start])):
        start += 1
    return "\n".join(lines[start:]).strip()


def walk(
    drafts: list[DraftComment],
    unanchored: list[str],
    *,
    interactive: bool,
    max_comments: int,
    elaborate_fn: Any = None,
    dig_fn: Any = None,
    discuss_fn: Any = None,
    apply_revision_fn: Any = None,
    overlaps: dict[str, list[ThreadOverlap]] | None = None,
) -> WalkResult:
    """Walk inline drafts followed by body notes."""
    return walk_items(
        [*drafts, *(BodyNote(body=note) for note in unanchored)],
        interactive=interactive,
        max_comments=max_comments,
        elaborate_fn=elaborate_fn,
        dig_fn=dig_fn,
        discuss_fn=discuss_fn,
        apply_revision_fn=apply_revision_fn,
        overlaps=overlaps,
    )


def walk_items(
    items: list[DraftComment | BodyNote],
    *,
    interactive: bool,
    max_comments: int,
    elaborate_fn: Any = None,
    dig_fn: Any = None,
    discuss_fn: Any = None,
    apply_revision_fn: Any = None,
    live_findings_fn: Any = None,
    overlaps: dict[str, list[ThreadOverlap]] | None = None,
) -> WalkResult:
    """Decide which drafts to keep.

    Inline comments and body-only fallbacks share one cap and one decision path.
    Non-interactive mode keeps the first items up to that cap.
    """
    result = WalkResult()
    if not interactive:
        for item in items[:max_comments]:
            _keep_walk_item(result, item)
        result.skipped = len(items) - result.kept_count
        return result

    pending = list(items)
    console.rule(f"{len(pending)} drafted review item(s)")
    idx = 0
    while idx < len(pending):
        item = pending[idx]
        idx += 1
        if result.kept_count >= max_comments:
            console.warn(f"Comment cap ({max_comments}) reached — skipping the rest.")
            result.skipped += len(pending) - idx + 1
            break

        outcome, chosen, revised = _walk_one(
            item,
            index=idx,
            total=len(pending),
            elaborate_fn=elaborate_fn,
            dig_fn=dig_fn,
            discuss_fn=discuss_fn,
            apply_revision_fn=apply_revision_fn,
            overlaps=overlaps,
        )
        if revised and live_findings_fn is not None:
            live = live_findings_fn()
            _reconcile_walk_result(result, live)
            reconciled_tail: list[DraftComment | BodyNote] = []
            for upcoming in pending[idx:]:
                fid = upcoming.finding_id.upper() if upcoming.finding_id else None
                if fid is not None and fid not in live:
                    result.skipped += 1
                    continue
                if (
                    isinstance(upcoming, DraftComment)
                    and fid is not None
                    and live[fid].priority != upcoming.priority
                ):
                    upcoming = replace(upcoming, priority=live[fid].priority)
                reconciled_tail.append(upcoming)
            pending = [*pending[:idx], *reconciled_tail]
        if outcome == "quit":
            return WalkResult(skipped=len(items), cancelled=True)
        if outcome == "skip":
            result.skipped += 1
            continue
        if outcome == "reply" and isinstance(chosen, ThreadReply):
            result.replies.append(chosen)
            continue
        assert isinstance(chosen, (DraftComment, BodyNote))
        _keep_walk_item(result, chosen)

    return result


def _reconcile_walk_result(result: WalkResult, live: dict[str, Any]) -> None:
    """Prune or update already-kept items after a Phase 9 revision gate recheck."""
    kept: list[DraftComment] = []
    for draft in result.kept:
        fid = draft.finding_id.upper() if draft.finding_id else None
        if fid is not None and fid not in live:
            console.warn(
                f"Removed previously kept {draft.finding_id} — no longer open after revision."
            )
            result.skipped += 1
            continue
        if fid is not None and live[fid].priority != draft.priority:
            draft = replace(draft, priority=live[fid].priority)
        kept.append(draft)
    result.kept = kept

    new_unanchored: list[str] = []
    new_unanchored_ids: list[str | None] = []
    for note, fid_raw in zip(result.unanchored, result.unanchored_ids, strict=False):
        fid = fid_raw.upper() if fid_raw else None
        if fid is not None and fid not in live:
            console.warn(
                f"Removed previously kept note for {fid_raw} — no longer open after revision."
            )
            result.skipped += 1
            continue
        new_unanchored.append(note)
        new_unanchored_ids.append(fid_raw)
    result.unanchored = new_unanchored
    result.unanchored_ids = new_unanchored_ids

    kept_replies: list[ThreadReply] = []
    for reply in result.replies:
        fid = reply.finding_id.upper() if reply.finding_id else None
        if fid is not None and fid not in live:
            console.warn(
                f"Removed previously queued reply for {reply.finding_id} — "
                "no longer open after revision."
            )
            result.skipped += 1
            continue
        kept_replies.append(reply)
    result.replies = kept_replies


def _keep_walk_item(result: WalkResult, item: DraftComment | BodyNote) -> None:
    if isinstance(item, DraftComment):
        result.kept.append(item)
    else:
        result.unanchored.append(item.body)
        result.unanchored_ids.append(item.finding_id)


def _walk_one(
    item: DraftComment | BodyNote,
    *,
    index: int,
    total: int,
    elaborate_fn: Any = None,
    dig_fn: Any = None,
    discuss_fn: Any = None,
    apply_revision_fn: Any = None,
    overlaps: dict[str, list[ThreadOverlap]] | None = None,
) -> tuple[str, DraftComment | BodyNote | ThreadReply, bool]:
    """Show one draft and loop on ``edit``/``elaborate``/``discuss`` until keep/reply/skip/quit."""
    revised = False
    while True:
        console.empty()
        console.kv("comment", f"{index} of {total}")
        finding_id = item.finding_id
        if isinstance(item, DraftComment):
            console.kv("priority", item.priority)
            console.kv("anchor", f"{item.path}:{item.line}")
        else:
            console.kv("delivery", "review body (inline anchor unavailable)")
        console.empty()
        console.untrusted(item.body)
        console.empty()

        item_overlaps = overlaps.get(finding_id, []) if (overlaps and finding_id) else []
        if item_overlaps:
            console.warn("Likely overlap with existing PR review thread(s):")
            for idx, overlap in enumerate(item_overlaps, start=1):
                thread = overlap.thread
                link = f" · {thread.url}" if thread.url else ""
                console.untrusted(
                    f"  [{idx}] ({thread.state_label}) {thread.location_label}{link}\n"
                    f"      Why it may match: {overlap.reason}"
                )
                if overlap.context_note:
                    console.warn(f"      {overlap.context_note}")
            console.empty()

        opts: list[str] = ["k", "e", "s"]
        if item_overlaps:
            opts.append("r")
        if finding_id and elaborate_fn is not None:
            opts.append("l")
        if finding_id and (discuss_fn is not None or dig_fn is not None):
            opts.append("d")
        opts.append("q")

        choice = _ask("keep this review item?", tuple(opts), default="k")
        if choice == "e":
            item = _edit(item) if isinstance(item, DraftComment) else _edit_note(item)
            continue
        if choice == "r" and item_overlaps:
            selected = _choose_overlap(item_overlaps)
            if selected is None:
                continue
            thread = selected.thread
            return (
                "reply",
                ThreadReply(
                    finding_id=finding_id,
                    thread_id=thread.thread_id,
                    thread_url=thread.url,
                    thread_state=thread.state_label,
                    path=thread.path,
                    line=thread.effective_line,
                    body=item.body,
                ),
                revised,
            )
        if choice == "l" and finding_id and elaborate_fn is not None:
            console.empty()
            console.untrusted(str(elaborate_fn(finding_id)))
            continue
        if choice == "d" and finding_id and (discuss_fn is not None or dig_fn is not None):
            if discuss_fn is not None:
                question = _ask_line(
                    "  Focused question for challenger (Enter for general re-check): "
                )
                console.step(f"Discussing {finding_id} against the reviewed snapshot…")
                try:
                    disc = discuss_fn(finding_id, question, item.body)
                    dig_out = disc.output
                    lines = [
                        f"Inspected revision: {disc.inspected_revision}",
                        f"Verdict: {dig_out.verdict}"
                        + (f" ({dig_out.priority})" if dig_out.priority else ""),
                        f"Challenge: {dig_out.challenge}",
                        f"Plausibility: {dig_out.plausibility}",
                        f"Dominance: {dig_out.dominance}",
                        f"Specificity: {dig_out.specificity}",
                        f"Rationale: {dig_out.rationale}",
                    ]
                    for ref in dig_out.code_evidence:
                        span = (
                            f"{ref.start_line}-{ref.end_line}"
                            if ref.end_line != ref.start_line
                            else str(ref.start_line)
                        )
                        lines.append(f"Evidence: {ref.path}:{span} — {ref.excerpt}")
                    if dig_out.proposed_draft:
                        lines.append(f"\nProposed draft:\n{dig_out.proposed_draft}")
                    console.untrusted("\n".join(lines))
                    if not disc.evidence_verified and disc.evidence_errors:
                        console.warn(
                            "Snapshot evidence check failed: " + "; ".join(disc.evidence_errors)
                        )
                    follow_opts: list[str] = ["c", "s"]
                    if dig_out.proposed_draft:
                        follow_opts.insert(0, "a")
                    if (
                        apply_revision_fn is not None
                        and disc.proposes_official_change
                        and disc.evidence_verified
                    ):
                        follow_opts.insert(0, "v")
                    follow = _ask(
                        "after this discussion?",
                        tuple(follow_opts),
                        default="c",
                    )
                    if follow == "a" and dig_out.proposed_draft:
                        item = replace(item, body=dig_out.proposed_draft.strip())
                    elif follow == "s":
                        return "skip", item, revised
                    elif follow == "v" and apply_revision_fn is not None:
                        console.step("Applying official revision and rechecking final gate…")
                        rev = apply_revision_fn(finding_id, disc.discussion_id)
                        revised = True
                        console.success(
                            f"Revision {rev['revision_id']} passed final gate "
                            f"({rev['status']} · {rev['priority']})."
                        )
                        if rev.get("status") != "open":
                            return "skip", item, revised
                        if isinstance(item, DraftComment) and rev.get("priority"):
                            item = replace(item, priority=str(rev["priority"]))
                        if dig_out.proposed_draft:
                            item = replace(item, body=dig_out.proposed_draft.strip())
                except Exception as exc:
                    console.warn(f"Discussion failed: {exc}")
                continue
            console.step(f"Digging deeper on {finding_id}…")
            try:
                dig_out = dig_fn(finding_id)
                console.untrusted(
                    f"Verdict: {dig_out.verdict}"
                    + (f" ({dig_out.priority})" if dig_out.priority else "")
                    + f"\nChallenge: {dig_out.challenge}\n"
                    f"Plausibility: {dig_out.plausibility}\n"
                    f"Dominance: {dig_out.dominance}\n"
                    f"Specificity: {dig_out.specificity}\n"
                    f"Rationale: {dig_out.rationale}"
                )
            except Exception as exc:
                console.warn(f"Dig failed: {exc}")
            continue
        if choice == "q":
            return "quit", item, revised
        if choice == "s":
            return "skip", item, revised
        return "keep", item, revised


def _choose_overlap(overlaps: list[ThreadOverlap]) -> ThreadOverlap | None:
    if len(overlaps) == 1:
        return overlaps[0]
    try:
        raw = input(f"  Reply on which thread? [1-{len(overlaps)}, empty to cancel]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw.isdigit():
        return None
    picked = int(raw)
    if 1 <= picked <= len(overlaps):
        return overlaps[picked - 1]
    return None


def _edit(draft: DraftComment) -> DraftComment:
    """Open ``$EDITOR``/``$VISUAL`` on the draft body and return the edited copy.

    Editing is a convenience, not a required step: an unset or unusable editor,
    a non-zero editor exit, or an emptied-out result all fall back to the
    original draft rather than losing it or posting a blank comment.
    """
    edited = _edit_text(draft.body)
    return replace(draft, body=edited) if edited != draft.body else draft


def _edit_note(note: BodyNote) -> BodyNote:
    edited = _edit_text(note.body)
    return BodyNote(body=edited, finding_id=note.finding_id) if edited != note.body else note


def _edit_text(original: str) -> str:
    """Edit outward-facing text, preserving the original on any failure."""
    import os
    import shutil
    import subprocess
    import tempfile

    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        console.warn("No $EDITOR or $VISUAL set — keeping the draft as written.")
        return original
    editor_cmd = editor.split()
    if not shutil.which(editor_cmd[0]):
        console.warn(f"Editor '{editor_cmd[0]}' not found — keeping the draft as written.")
        return original

    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
        handle.write(original)
        temp_path = handle.name

    try:
        proc = subprocess.run([*editor_cmd, temp_path], check=False)
        if proc.returncode != 0:
            console.warn("Editor exited with an error — keeping the draft as written.")
            return original
        edited = Path(temp_path).read_text(encoding="utf-8").strip()
    finally:
        Path(temp_path).unlink(missing_ok=True)

    if not edited:
        console.warn("Edited comment was empty — keeping the original.")
        return original
    return edited


def _ask_line(prompt: str) -> str:
    """Read a free-form line when stdin is a terminal, else return empty string."""
    import sys

    if not sys.stdin.isatty():
        return ""
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def _ask(question: str, options: tuple[str, ...], default: str) -> str:
    """Single-key prompt. Falls back to *default* when stdin is not a terminal."""
    import sys

    if not sys.stdin.isatty():
        return default
    labels = {
        "k": "keep",
        "e": "edit",
        "s": "skip",
        "r": "reply on thread",
        "l": "elaborate",
        "d": "discuss",
        "a": "accept proposed draft",
        "v": "apply official revision",
        "c": "continue",
        "q": "quit",
    }
    rendered = " · ".join(f"[{o}]{labels.get(o, o)}" for o in options)
    try:
        answer = input(f"  {question} {rendered} ({default}): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return "q"
    return answer[:1] if answer[:1] in options else default


ReviewEvent = Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"]
REVIEW_EVENTS: tuple[ReviewEvent, ...] = ("COMMENT", "APPROVE", "REQUEST_CHANGES")
_REVIEW_EVENT_LABELS: dict[ReviewEvent, str] = {
    "COMMENT": "Comment",
    "APPROVE": "Approve",
    "REQUEST_CHANGES": "Request changes",
}
_REVIEW_EVENT_CLI: dict[ReviewEvent, str] = {
    "COMMENT": "comment",
    "APPROVE": "approve",
    "REQUEST_CHANGES": "request-changes",
}


def normalize_review_event(value: str | None) -> ReviewEvent:
    """Resolve a CLI, UI, or API review action name to a GitHub review event."""
    if value is None or not value.strip():
        return "COMMENT"
    cleaned = value.strip().upper().replace("-", "_")
    if cleaned == "COMMENT":
        return "COMMENT"
    if cleaned == "APPROVE":
        return "APPROVE"
    if cleaned == "REQUEST_CHANGES":
        return "REQUEST_CHANGES"
    raise ValueError(
        f"Unsupported GitHub review action `{value}`. "
        "Choose `comment`, `approve`, or `request-changes`."
    )


def review_event_label(event: ReviewEvent) -> str:
    """Human-readable label for a GitHub review event."""
    return _REVIEW_EVENT_LABELS[event]


def review_event_cli_value(event: ReviewEvent) -> str:
    """CLI flag value for a GitHub review event."""
    return _REVIEW_EVENT_CLI[event]


def build_review_payload(
    kept: list[DraftComment],
    unanchored: list[str],
    summary: str,
    *,
    commit_id: str,
    event: ReviewEvent = "COMMENT",
) -> dict[str, object]:
    """Assemble one batched GitHub review payload.

    ``event`` defaults to ``COMMENT``. ``APPROVE`` and ``REQUEST_CHANGES`` are
    only emitted when explicitly selected and confirmed by the user.
    """
    normalized_event = normalize_review_event(event)
    body = summary if summary.strip() else ""
    if unanchored:
        if body:
            body += "\n\n---\n\n"
        body += f"{_BODY_NOTES_HEADING}\n\n"
        body += "\n\n".join(f"{_body_note_marker(note)}\n- {note}" for note in unanchored)
    elif not body and kept and normalized_event in {"COMMENT", "REQUEST_CHANGES"}:
        # GitHub requires a review body for COMMENT and REQUEST_CHANGES reviews.
        body = "See the inline review comments."
    return {
        "event": normalized_event,
        "commit_id": commit_id,
        "body": body,
        "comments": [c.to_payload() for c in kept],
    }


def fetch_delivery_snapshot(repo_root: Path, identity: PullRequestIdentity) -> DeliverySnapshot:
    """Read current PR commits and existing review content via ``gh``."""
    import shutil

    binary = shutil.which("gh")
    if binary is None:
        raise PostError("`gh` is required to post a review but was not found.")

    endpoint = f"repos/{identity.base_nwo}/pulls/{identity.number}"
    comments_data = _gh_api_json(
        binary,
        _api_args(identity, "--paginate", "--slurp", f"{endpoint}/comments?per_page=100"),
        repo_root,
    )
    comments = _flatten_pages(comments_data, description="review comments")
    reviews_data = _gh_api_json(
        binary,
        _api_args(identity, "--paginate", "--slurp", f"{endpoint}/reviews?per_page=100"),
        repo_root,
    )
    reviews = _flatten_pages(reviews_data, description="reviews")
    review_bodies = [body for review in reviews if isinstance((body := review.get("body")), str)]
    current_head, current_base = _fetch_current_commits(binary, repo_root, identity)
    try:
        review_threads = fetch_review_threads(binary, repo_root, identity)
    except Exception as exc:
        log.warning("review.threads_fetch_failed", error=str(exc))
        review_threads = []
    return DeliverySnapshot(
        current_head_sha=current_head,
        current_base_sha=current_base,
        review_comments=comments,
        review_bodies=review_bodies,
        review_threads=review_threads,
        reviews=reviews,
    )


def current_login(root: Path, identity: PullRequestIdentity) -> str:
    """Resolve the sender only when a response was lost and a new review appeared."""
    user = _gh_api_json("gh", _api_args(identity, "user"), root)
    return str(user.get("login") or "") if isinstance(user, dict) else ""


def received(
    before: DeliverySnapshot,
    after: DeliverySnapshot,
    unit: dict[str, object],
    login: str,
) -> bool:
    """Match a lost response to a new GitHub review or a reply on the selected thread."""

    def ours(row: dict[str, object]) -> bool:
        user = row.get("user")
        return bool(login) and isinstance(user, dict) and user.get("login") == login

    if "thread_id" in unit:
        root = next(
            (
                thread.root_comment_id
                for thread in before.review_threads
                if thread.thread_id == unit["thread_id"]
            ),
            None,
        )
        previous = {item.get("id") for item in before.review_comments}
        return root is not None and any(
            item.get("id") not in previous
            and ours(item)
            and item.get("in_reply_to_id") == root
            and item.get("body") == unit["body"]
            for item in after.review_comments
        )
    states = {"COMMENT": "COMMENTED", "APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED"}
    previous = {item.get("id") for item in before.reviews}
    for review in after.reviews:
        if (
            review.get("id") in previous
            or not ours(review)
            or review.get("state") != states[str(unit["event"])]
            or review.get("commit_id") != unit["commit_id"]
            or (review.get("body") or "") != unit["body"]
        ):
            continue
        comments = {
            _existing_comment_key(c)
            for c in after.review_comments
            if c.get("pull_request_review_id") == review.get("id")
        }
        expected = unit.get("comments")
        if isinstance(expected, list) and all(_comment_key(c) in comments for c in expected):
            return True
    return False


def post_thread_replies(
    repo_root: Path,
    identity: PullRequestIdentity,
    replies: list[ThreadReply],
    *,
    verify_snapshot: bool = True,
) -> None:
    """Submit user-confirmed replies onto existing PR review threads."""
    import shutil

    if not replies:
        return
    binary = shutil.which("gh")
    if binary is None:
        raise PostError("GitHub CLI (gh) is required to post thread replies.")
    if verify_snapshot:
        current_head, current_base = _fetch_current_commits(binary, repo_root, identity)
        require_reviewed_snapshot(identity, current_head, current_base)
    sent = 0
    for reply in replies:
        try:
            post_thread_reply(binary, repo_root, identity, reply)
            sent += 1
        except PostError as exc:
            if sent > 0 and not isinstance(exc, UnconfirmedPostError):
                raise UnconfirmedPostError(
                    f"Posted {sent} thread reply(s), then GitHub rejected the next reply: {exc}. "
                    "Check the pull request before retrying."
                ) from None
            raise
    log.info(
        "review.thread_replies_posted",
        nwo=identity.base_nwo,
        pr=identity.number,
        replies=sent,
    )


def post_review(repo_root: Path, identity: PullRequestIdentity, payload: dict[str, object]) -> None:
    """Submit the batched review via the GitHub API."""
    import shutil

    binary = shutil.which("gh")
    if binary is None:
        raise PostError("GitHub CLI (gh) is required to post a review.")
    current_head, current_base = _fetch_current_commits(binary, repo_root, identity)
    require_reviewed_snapshot(identity, current_head, current_base)

    proc = subprocess.run(
        [
            binary,
            *_api_args(identity),
            "--include",
            "--silent",
            "--method",
            "POST",
            f"repos/{identity.base_nwo}/pulls/{identity.number}/reviews",
            "--input",
            "-",
        ],
        cwd=repo_root,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        response = re.match(r"HTTP/\S+\s+(\d{3})\b", proc.stdout)
        status = int(response[1]) if response else None
        detail = proc.stderr.strip() or f"gh exited with code {proc.returncode}"
        if status is not None and 400 <= status < 500 and status != 408:
            raise PostError(f"GitHub rejected the review: {detail}")
        if status != 201:
            raise UnconfirmedPostError(
                f"Could not confirm the review submission: {detail}. "
                "Check the pull request before retrying."
            )
    log.info(
        "review.posted",
        nwo=identity.base_nwo,
        pr=identity.number,
        comments=len(payload.get("comments", [])),  # type: ignore[arg-type]
    )


def _gh_api_json(binary: str, args: list[str], cwd: Path) -> object:
    proc = subprocess.run([binary, *args], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise PostError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise PostError(f"gh {' '.join(args)} returned unparseable JSON") from exc


def fetch_current_commits(repo_root: Path, identity: PullRequestIdentity) -> tuple[str, str]:
    """Read the pull request's current head and base commits via ``gh``."""
    import shutil

    binary = shutil.which("gh")
    if binary is None:
        raise PostError("`gh` is required to check the pull request but was not found.")
    return _fetch_current_commits(binary, repo_root, identity)


def _fetch_current_commits(
    binary: str, repo_root: Path, identity: PullRequestIdentity
) -> tuple[str, str]:
    endpoint = f"repos/{identity.base_nwo}/pulls/{identity.number}"
    pr_data = _gh_api_json(binary, _api_args(identity, endpoint), repo_root)
    if not isinstance(pr_data, dict):
        raise PostError("GitHub returned malformed pull request metadata.")
    head = pr_data.get("head")
    current_head = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(current_head, str) or not current_head:
        raise PostError("GitHub did not return the pull request's current head commit.")
    base = pr_data.get("base")
    current_base = base.get("sha") if isinstance(base, dict) else None
    if not isinstance(current_base, str) or not current_base:
        raise PostError("GitHub did not return the pull request's current base commit.")
    return current_head, current_base


def require_reviewed_snapshot(
    identity: PullRequestIdentity, current_head_sha: str, current_base_sha: str
) -> None:
    """Fail unless GitHub still exposes the exact comparison that was reviewed."""
    if current_head_sha != identity.reviewed_head_sha:
        raise StalePullRequestError(
            f"PR {identity.base_nwo}#{identity.number} advanced from the reviewed head "
            f"{identity.reviewed_head_sha[:8]} to {current_head_sha[:8]}; nothing was posted. "
            "Start a follow-up review of the new commits to check whether these findings "
            "still apply. Use magoo post <run> --summary-only to comment on the earlier commit."
        )
    if current_base_sha != identity.reviewed_base_sha:
        raise StalePullRequestError(
            f"PR {identity.base_nwo}#{identity.number} changed from the reviewed base "
            f"{identity.reviewed_base_sha[:8]} to {current_base_sha[:8]}; nothing was posted. "
            "Start a follow-up review of the new snapshot to check whether these findings "
            "still apply. Use magoo post <run> --summary-only to comment on the earlier commit."
        )


def _flatten_pages(value: object, *, description: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise PostError(f"GitHub returned malformed {description}.")
    pages = value if all(isinstance(page, list) for page in value) else [value]
    comments: list[dict[str, object]] = []
    for page in pages:
        if not isinstance(page, list):
            raise PostError(f"GitHub returned malformed {description}.")
        for comment in page:
            if not isinstance(comment, dict):
                raise PostError(f"GitHub returned malformed {description}.")
            comments.append(comment)
    return comments


def _invalid_anchor_note(draft: DraftComment) -> str:
    end = f"-{draft.end_line}" if draft.end_line is not None else ""
    return f"**{draft.priority} `{draft.path}:{draft.line}{end}`** — {draft.body}"


def _draft_key(draft: DraftComment) -> tuple[object, ...]:
    payload = draft.to_payload()
    return _comment_key(payload)


def _existing_comment_key(comment: dict[str, object]) -> tuple[object, ...] | None:
    # GitHub clears the current coordinates when a comment becomes outdated but
    # retains `original_*`. Such a thread no longer applies to the reviewed
    # diff and must not suppress a newly reintroduced finding at that location.
    line = _integer(comment.get("line"))
    if line is None:
        return None
    start_line = _integer(comment.get("start_line"))
    side = comment.get("side")
    start_side = comment.get("start_side")
    normalized: dict[str, object] = {
        "path": comment.get("path", ""),
        "line": line,
        "side": side,
        "body": comment.get("body", ""),
    }
    if start_line is not None:
        normalized["start_line"] = start_line
        normalized["start_side"] = start_side or side
    return _comment_key(normalized)


def _comment_key(comment: dict[str, object]) -> tuple[object, ...]:
    return (
        comment.get("path"),
        comment.get("start_line"),
        comment.get("start_side"),
        comment.get("line"),
        comment.get("side"),
        _normalize_body(comment.get("body")),
    )


def _normalize_body(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "\n".join(line.rstrip() for line in value.replace("\r\n", "\n").split("\n")).strip()


def _body_note_marker(note: str) -> str:
    digest = hashlib.sha256(_normalize_body(note).encode("utf-8")).hexdigest()
    return f"<!-- magoo:body-note:v1:{digest} -->"


def _legacy_body_note_keys(body: str) -> set[str]:
    """Parse body-only notes emitted before fingerprints were introduced."""
    normalized = _normalize_body(body)
    _, marker, section = normalized.partition(_BODY_NOTES_HEADING)
    if not marker:
        return set()
    section = section.strip()
    if not section.startswith("- "):
        return set()
    return {_normalize_body(note) for note in section[2:].split("\n\n- ")}


def _integer(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _api_args(identity: PullRequestIdentity, *args: str) -> list[str]:
    """Build a `gh api` command pinned to the PR's GitHub hostname."""
    return ["api", "--hostname", identity.hostname, *args]
