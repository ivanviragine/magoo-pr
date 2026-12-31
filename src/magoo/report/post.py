"""Decoupled GitHub PR comment posting — ``magoo post [RUN]`` and post-run delivery."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from magoo import store
from magoo.engine.plan import Plan
from magoo.findings.evidence import FindingError, load_completed_outcome
from magoo.findings.models import Finding, RunOutcome
from magoo.method.artifacts import (
    DEFAULT_DRAFT_PRIORITIES as DEFAULT_DRAFT_PRIORITIES,
)
from magoo.method.artifacts import (
    render_comments_draft_md,
)
from magoo.report import summary as summary_mod
from magoo.report import threads as threads_mod
from magoo.report import walk as walk_mod
from magoo.report.diff import DiffIndex
from magoo.report.markdown import render_markdown
from magoo.targets.base import PullRequestIdentity
from magoo.ui.console import console


class PostServiceError(RuntimeError):
    """Posting could not proceed cleanly."""

    def __init__(self, message: str, *, status: str = "failed", sent: int = 0) -> None:
        super().__init__(message)
        self.status = status
        self.sent = sent


@dataclass(frozen=True, slots=True)
class PostPlan:
    """Prepared review payload and deterministic digest for confirmation."""

    run_id: int
    identity: PullRequestIdentity | None
    payload: dict[str, object]
    digest: str
    item_count: int
    skipped_count: int
    warnings: list[str]
    markdown: str


def post_digest(
    payload: dict[str, object],
    identity: PullRequestIdentity | None,
    *,
    replies: list[threads_mod.ThreadReply] | None = None,
) -> str:
    """Digest of the outbound GitHub review payload, thread replies, and pinned destination."""
    destination = asdict(identity) if identity else None
    if destination and destination["comparison_base_sha"] is None:
        del destination["comparison_base_sha"]
    envelope: dict[str, object] = {"destination": destination, "payload": payload}
    if replies:
        envelope["replies"] = [reply.to_payload() for reply in replies]
    encoded = json.dumps(
        envelope,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def previous_posts(run: store.RunFolder) -> list[dict[str, Any]]:
    if not run.posts.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in run.posts.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _is_duplicate_submission(
    previous: list[dict[str, Any]],
    *,
    identity: PullRequestIdentity,
    digest: str,
    event: walk_mod.ReviewEvent,
) -> bool:
    if event == "COMMENT":
        return any(item.get("digest") == digest for item in previous)
    for item in reversed(previous):
        same_target = (
            item.get("base_nwo"),
            item.get("pr"),
            item.get("hostname", "github.com"),
        ) == (identity.base_nwo, identity.number, identity.hostname)
        if same_target and item.get("event") in {"APPROVE", "REQUEST_CHANGES"}:
            return bool(item.get("digest") == digest)
    return False


def _record_post(
    run: store.RunFolder,
    *,
    identity: PullRequestIdentity,
    digest: str,
    count: int,
    event: walk_mod.ReviewEvent = "COMMENT",
    reply_threads: list[str] | None = None,
) -> None:
    entry: dict[str, Any] = {
        "at": store.now(),
        "pr": identity.number,
        "base_nwo": identity.base_nwo,
        "hostname": identity.hostname,
        "commit_id": identity.reviewed_head_sha,
        "event": event,
        "digest": digest,
        "items": count,
    }
    if reply_threads:
        entry["replies"] = len(reply_threads)
        entry["reply_threads"] = reply_threads
    with run.posts.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def pr_identity_from_run(run: store.RunFolder) -> PullRequestIdentity | None:
    if not run.target_meta.is_file():
        return None
    meta = store.read_json(run.target_meta)
    if not isinstance(meta, dict):
        return None
    pr = meta.get("pull_request")
    if not isinstance(pr, dict):
        return None
    return PullRequestIdentity(
        number=int(pr["number"]),
        base_nwo=str(pr["base_nwo"]),
        reviewed_head_sha=str(pr["reviewed_head_sha"]),
        reviewed_base_sha=str(pr["reviewed_base_sha"]),
        hostname=str(pr.get("hostname") or "github.com"),
        comparison_base_sha=pr.get("comparison_base_sha"),
    )


_ALL_PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
_WITH_P2_PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2")


def _finding_id(value: str) -> str:
    key = value.strip().upper()
    return f"F{key}" if key.isdecimal() else key


def _select_findings(
    outcome: RunOutcome,
    wanted: list[str] | None,
    *,
    include_p2: bool = False,
) -> list[Finding]:
    if wanted is None:
        allowed = _WITH_P2_PRIORITIES if include_p2 else DEFAULT_DRAFT_PRIORITIES
        return [f for f in outcome.findings if f.status == "open" and f.priority in allowed]
    eligible = {f.id.upper(): f for f in outcome.open_findings(include_all_held=True)}
    selected: list[Finding] = []
    seen: set[str] = set()
    for fid in wanted:
        item = eligible.get(_finding_id(fid))
        if item is None:
            raise PostServiceError(f"Finding `{fid}` is not an open, reportable finding.")
        if item.id not in seen:
            seen.add(item.id)
            selected.append(item)
    return selected


def _filter_canonical_drafts(
    drafts: list[walk_mod.DraftComment],
    findings: list[Finding],
) -> list[walk_mod.DraftComment]:
    approved: dict[str, tuple[str, tuple[str, int, int | None]]] = {}
    for finding in findings:
        anchor = walk_mod.parse_anchor(finding.location)
        if anchor is not None:
            approved[finding.id] = (finding.priority, anchor)
    counts = Counter(d.finding_id for d in drafts if d.finding_id is not None)
    kept: list[walk_mod.DraftComment] = []
    for draft in drafts:
        if draft.finding_id is None or counts[draft.finding_id] != 1:
            continue
        canonical = approved.get(draft.finding_id)
        if canonical is None:
            continue
        priority, anchor = canonical
        if (draft.priority, draft.path, draft.line, draft.end_line) != (priority, *anchor):
            continue
        kept.append(draft)
    return kept


def review_items(
    drafts: list[walk_mod.DraftComment], findings: list[Finding], index: DiffIndex
) -> list[walk_mod.DraftComment | walk_mod.BodyNote]:
    """Build offline review items using the canonical findings and reviewed diff."""
    drafts_by_id = {d.finding_id: d for d in _filter_canonical_drafts(drafts, findings)}
    items: list[walk_mod.DraftComment | walk_mod.BodyNote] = []
    for finding in findings:
        draft = drafts_by_id.get(finding.id)
        if draft is not None:
            items.append(walk_mod.resolve_draft(draft, index))
        else:
            items.append(
                walk_mod.BodyNote(
                    body=f"**{finding.priority} {finding.id} `{finding.location}`** — "
                    f"{finding.title}. {finding.evidence} **Action:** {finding.action}",
                    finding_id=finding.id,
                )
            )
    return items


def _preview_html(part: str) -> str:
    # Inline and reply headings carry the reviewed path. Keep the wire body intact.
    header = re.match(r"#### (?:Reply on existing thread [^\n`]+)?`([^`\n]+)`", part)
    return render_markdown(part, location=header[1] if header else "")


def _review_preview_parts(payload: dict[str, object]) -> list[str]:
    parts = [str(payload.get("body", ""))]
    comments = payload.get("comments")
    if isinstance(comments, list):
        for item in comments:
            if not isinstance(item, dict):
                continue
            path = item.get("path", "")
            line = item.get("line", "")
            side = item.get("side", "RIGHT")
            parts.append(f"#### `{path}:{line}` ({side})\n\n{item.get('body', '')}")
    return [part for part in parts if part]


def prepared_drafts(
    run: store.RunFolder,
    findings: list[Finding],
    *,
    cap: int,
    saved_cap: int,
    use_saved: bool,
    supplement_unsaved: bool = False,
    expected_diff_sha256: str | None = None,
) -> list[walk_mod.DraftComment | walk_mod.BodyNote]:
    """Read the saved drafts or regenerate the selected subset for review."""
    has_saved_drafts = use_saved and run.comments_draft_md.is_file()
    draft_text = (
        run.comments_draft_md.read_text(encoding="utf-8")
        if has_saved_drafts
        else render_comments_draft_md(findings, max_comments=cap, priorities=_ALL_PRIORITIES)
    )
    raw_drafts, _ = walk_mod.parse_drafts(draft_text)
    if has_saved_drafts and (supplement_unsaved or cap > saved_cap):
        saved_ids = walk_mod.draft_finding_ids(draft_text)
        additional = [f for f in findings if f.id.upper() not in saved_ids]
        extra_drafts, _ = walk_mod.parse_drafts(
            render_comments_draft_md(additional, max_comments=cap, priorities=_ALL_PRIORITIES)
        )
        raw_drafts.extend(extra_drafts)
    diff = run.diff.read_text(encoding="utf-8") if run.diff.is_file() else ""
    if expected_diff_sha256 is not None and store.sha256(diff.encode()) != expected_diff_sha256:
        raise PostServiceError("The saved diff differs from the reviewed snapshot.")
    return review_items(raw_drafts, findings, DiffIndex.parse(diff))


def _check_browser_destination(plan: Plan, identity: PullRequestIdentity | None) -> None:
    if identity is None:
        raise PostServiceError("This run has no GitHub pull request.")
    planned = plan.target.pull_request
    if planned is not None:
        actual = asdict(identity)
        if any(actual.get(key) != value for key, value in planned.items()):
            raise PostServiceError("The saved PR destination differs from the review plan.")


def load_draft_review(
    run: store.RunFolder,
) -> tuple[int, list[tuple[Finding, walk_mod.DraftComment | walk_mod.BodyNote]]]:
    """List editable drafts for a completed PR review, using the delivery path's anchors."""
    plan = Plan.model_validate(store.read_json(run.plan))
    outcome = load_completed_outcome(run)
    _check_browser_destination(plan, pr_identity_from_run(run))
    cap = int(plan.reporting.get("max_comments") or 10)
    findings = outcome.open_findings(include_all_held=True)
    drafts = prepared_drafts(
        run,
        findings,
        cap=max(cap, len(findings)),
        saved_cap=cap,
        use_saved=True,
        supplement_unsaved=True,
        expected_diff_sha256=plan.target.diff_sha256,
    )
    return cap, list(zip(findings, drafts, strict=True))


def _draft_summaries(
    items: list[walk_mod.DraftComment | walk_mod.BodyNote],
    findings_by_id: dict[str, Finding],
) -> list[threads_mod.DraftSummary]:
    summaries: list[threads_mod.DraftSummary] = []
    for item in items:
        fid = item.finding_id
        if not fid:
            continue
        if isinstance(item, walk_mod.DraftComment):
            path: str | None = item.path
            line: int | None = item.line
        else:
            finding = findings_by_id.get(fid)
            anchor = walk_mod.parse_anchor(finding.location) if finding else None
            path = anchor[0] if anchor else None
            line = anchor[1] if anchor else None
        summaries.append(threads_mod.DraftSummary(key=fid, path=path, line=line, body=item.body))
    return summaries


def load_thread_overlaps(
    run: store.RunFolder,
    *,
    repo_root: Path,
    semantic: bool = True,
    ask: Any = None,
) -> dict[str, Any]:
    """Compare a completed PR run's open drafts with existing PR review threads."""
    plan = Plan.model_validate(store.read_json(run.plan))
    try:
        outcome = load_completed_outcome(run)
    except FindingError as exc:
        raise PostServiceError(str(exc)) from None
    identity = pr_identity_from_run(run)
    _check_browser_destination(plan, identity)
    assert identity is not None
    if identity.comparison_base_sha is not None:
        return {"overlaps": {}, "warning": None}
    try:
        snapshot = walk_mod.fetch_delivery_snapshot(repo_root, identity)
        walk_mod.require_reviewed_snapshot(
            identity, snapshot.current_head_sha, snapshot.current_base_sha
        )
    except walk_mod.PostError as exc:
        raise PostServiceError(str(exc)) from None

    cap = int(plan.reporting.get("max_comments") or 10)
    findings = outcome.open_findings(include_all_held=True)
    if not findings or not snapshot.review_threads:
        return {"overlaps": {}, "warning": None}
    items = prepared_drafts(
        run,
        findings,
        cap=max(cap, len(findings)),
        saved_cap=cap,
        use_saved=True,
        supplement_unsaved=True,
        expected_diff_sha256=plan.target.diff_sha256,
    )
    findings_by_id = {f.id: f for f in findings}
    overlaps, warning = threads_mod.detect_thread_overlaps(
        _draft_summaries(items, findings_by_id),
        snapshot.review_threads,
        plan=plan,
        ask=ask,
        semantic=semantic,
    )
    return {
        "overlaps": {
            fid: [entry.to_dict() for entry in entries] for fid, entries in overlaps.items()
        },
        "warning": warning,
    }


def _reply_preview_parts(replies: list[threads_mod.ThreadReply]) -> list[str]:
    parts: list[str] = []
    for reply in replies:
        loc = f"`{reply.path}:{reply.line}`" if reply.line is not None else f"`{reply.path}`"
        link = f" · [{reply.thread_url}]({reply.thread_url})" if reply.thread_url else ""
        parts.append(
            f"#### Reply on existing thread ({reply.thread_state}) · {loc}{link}\n\n{reply.body}"
        )
    return parts


def _overlap_preview_parts(
    overlaps: dict[str, list[threads_mod.ThreadOverlap]],
    *,
    replied_ids: set[str],
) -> list[str]:
    lines: list[str] = []
    for fid, entries in overlaps.items():
        if fid.upper() in replied_ids:
            continue
        for entry in entries:
            thread = entry.thread
            link = f" ([open thread]({thread.url}))" if thread.url else ""
            note = f" _{entry.context_note}_" if entry.context_note else ""
            lines.append(
                f"- **{fid}** ↔ `{thread.location_label}` (**{thread.state_label}**){link}: "
                f"{entry.reason}{note}"
            )
    if not lines:
        return []
    return ["#### Likely overlap with existing PR review threads\n\n" + "\n".join(lines)]


def _build_preview_markdown(
    *,
    destination: str,
    commit_id: str,
    event: walk_mod.ReviewEvent,
    preview_parts: list[str],
    has_review: bool = True,
    reply_count: int = 0,
) -> str:
    action = walk_mod.review_event_label(event) if has_review else "Thread replies only"
    event_note = f" (`{event}`)" if has_review else ""
    reply_note = f" · **Thread replies:** {reply_count}" if reply_count else ""
    header = (
        f"Review for {destination}\n\n"
        f"**Action:** {action}{event_note}{reply_note} · **Reviewed commit:** `{commit_id}`"
    )
    parts = [header, *preview_parts]
    if not preview_parts:
        parts.append("_(No inline comments or review body.)_")
    return "\n\n".join(parts) + "\n"


@dataclass
class _Batch:
    review: dict[str, object] | None
    replies: list[threads_mod.ThreadReply]
    notes: list[str]

    def payload(self) -> dict[str, object]:
        data = dict(self.review or {})
        if self.replies:
            data["replies"] = [item.to_payload() for item in self.replies]
        return data


def _batches(
    walk: walk_mod.WalkResult,
    replies: list[threads_mod.ThreadReply],
    size: int,
    body: str,
    event: walk_mod.ReviewEvent,
    commit: str,
) -> list[_Batch]:
    # Replies and notes count toward batch size. Only the last batch carries the verdict.
    items = [*replies, *walk.kept, *walk.unanchored]
    result: list[_Batch] = []
    for start in range(0, max(1, len(items)), size):
        group = items[start : start + size]
        last = start + size >= len(items)
        drafts = [item for item in group if isinstance(item, walk_mod.DraftComment)]
        notes = [item for item in group if isinstance(item, str)]
        payload = None
        if drafts or notes or (last and (body.strip() or event != "COMMENT")):
            payload = walk_mod.build_review_payload(
                drafts,
                notes,
                body if last else "",
                commit_id=commit,
                event=event if last else "COMMENT",
            )
        result.append(
            _Batch(
                payload,
                [item for item in group if isinstance(item, threads_mod.ThreadReply)],
                notes,
            )
        )
    return result


def _batch_preview(batches: list[_Batch]) -> list[str]:
    parts = []
    for index, batch in enumerate(batches, 1):
        if len(batches) > 1:
            parts.append(f"### Batch {index} of {len(batches)}")
        parts.extend(_reply_preview_parts(batch.replies))
        if batch.review:
            parts.extend(_review_preview_parts(batch.review))
    return parts


def _send_batches(
    receipts: Path,
    progress: dict[str, Any],
    repo_root: Path,
    identity: PullRequestIdentity,
    latest: walk_mod.DeliverySnapshot,
    batches: list[_Batch],
) -> None:
    """Acknowledge accepted items even when the final audit cannot be written."""
    sent = set(progress.get("sent", []))
    units: list[tuple[dict[str, object], threads_mod.ThreadReply | None, list[str]]] = [
        (reply.to_payload(), reply, []) for batch in batches for reply in batch.replies
    ]
    units.extend((batch.review, None, batch.notes) for batch in batches if batch.review)
    for index, (unit, reply, notes) in enumerate(units):
        try:
            try:
                if reply:
                    walk_mod.post_thread_replies(repo_root, identity, [reply])
                else:
                    walk_mod.post_review(repo_root, identity, unit)
            except walk_mod.UnconfirmedPostError as exc:
                try:
                    current = walk_mod.fetch_delivery_snapshot(repo_root, identity)
                    if current == latest:
                        raise exc
                    login = walk_mod.current_login(repo_root, identity)
                except (walk_mod.PostError, OSError):
                    raise exc from None
                if not walk_mod.received(latest, current, unit, login):
                    raise
                latest = current
        except walk_mod.PostError as exc:
            if sent:
                status = (
                    "unconfirmed" if isinstance(exc, walk_mod.UnconfirmedPostError) else "failed"
                )
                raise PostServiceError(
                    f"{len(sent)} item(s) already sent. {exc}", status=status, sent=len(sent)
                ) from None
            raise
        comments = unit.get("comments") or []
        if reply:
            sent.add(post_digest(unit, identity))
        elif isinstance(comments, list):
            sent.update(post_digest(comment, identity) for comment in comments)
        sent.update(post_digest({"note": note}, identity) for note in notes)
        try:
            store.write_json(
                receipts,
                {**progress, "sent": sorted(sent), "complete": index + 1 == len(units)},
            )
        except OSError as exc:
            raise PostServiceError(
                f"{len(sent)} item(s) already sent. Could not save delivery progress: {exc}",
                sent=len(sent),
            ) from None


def execute_post(
    run: store.RunFolder,
    *,
    repo_root: Path,
    finding_ids: list[str] | None = None,
    include_p2: bool = False,
    walk_interactive: bool = False,
    markdown_only: bool = False,
    confirm_digest: str | None = None,
    auto: bool = False,
    max_comments: int | None = None,
    dig_fn: Any = None,
    discuss_fn: Any = None,
    apply_revision_fn: Any = None,
    edited_bodies: dict[str, str] | None = None,
    review_body: str = "",
    preview_only: bool = False,
    event: str = "COMMENT",
    reply_targets: dict[str, str] | None = None,
    reply_bodies: dict[str, str] | None = None,
    semantic_overlap: bool = True,
    overlap_ask: Any = None,
    summary: bool | None = None,
    summary_only: bool = False,
) -> dict[str, Any]:
    """Preview, optionally walk, and post the selected findings.

    ``summary`` adds Magoo's review summary to the main review comment. ``None``
    adds it to approvals only.
    """
    try:
        review_event = walk_mod.normalize_review_event(event)
    except ValueError as exc:
        raise PostServiceError(str(exc)) from None
    if summary_only:
        if review_event != "COMMENT" or finding_ids or edited_bodies or reply_targets:
            raise PostServiceError(
                "A commit summary is a comment without inline findings or replies."
            )
        summary = True
        finding_ids = []
    if auto and review_event != "COMMENT":
        raise PostServiceError(
            "Unattended delivery (--auto) only supports the Comment review action. "
            "Preview and explicitly confirm Approve or Request changes."
        )

    if finding_ids is not None:
        finding_ids = [_finding_id(key) for key in finding_ids]
    if edited_bodies is not None:
        edited_bodies = {_finding_id(key): value for key, value in edited_bodies.items()}
    normalized_replies: dict[str, str] = {}
    for raw_fid, raw_tid in (reply_targets or {}).items():
        fid = _finding_id(raw_fid)
        tid = raw_tid.strip()
        if not fid or not tid:
            raise PostServiceError("Reply mappings must use the form FINDING_ID=THREAD_ID.")
        if fid in normalized_replies and normalized_replies[fid] != tid:
            raise PostServiceError(f"Choose one thread for {fid}.")
        normalized_replies[fid] = tid
    normalized_reply_bodies = {
        _finding_id(k): v for k, v in (reply_bodies or {}).items() if k.strip()
    }
    if auto and normalized_replies:
        raise PostServiceError(
            "Unattended delivery (--auto) cannot reply on existing PR threads. "
            "Preview and explicitly confirm thread replies."
        )
    if markdown_only and normalized_replies:
        raise PostServiceError("`--reply` cannot be combined with `--markdown`.")

    plan = Plan.model_validate(store.read_json(run.plan))
    try:
        outcome = load_completed_outcome(run)
    except FindingError as exc:
        raise PostServiceError(str(exc)) from None

    reviewed = pr_identity_from_run(run)

    def _summarized(body: str, active_event: walk_mod.ReviewEvent, commit: str) -> str:
        if not (summary if summary is not None else active_event == "APPROVE"):
            return body
        try:
            # A walk revision can change findings after the initial load.
            current = load_completed_outcome(run)
        except FindingError as exc:
            raise PostServiceError(str(exc)) from None
        rendered = summary_mod.render_review_summary(
            run,
            plan,
            current,
            event=active_event,
            reviewed_commit=reviewed.reviewed_head_sha if reviewed else commit,
        )
        if (
            summary_only
            and reviewed
            and identity
            and (
                commit != reviewed.reviewed_head_sha
                or identity.reviewed_base_sha != reviewed.reviewed_base_sha
            )
        ):
            rendered = (
                f"**Reviewed `{reviewed.reviewed_base_sha}..{reviewed.reviewed_head_sha}`**\n\n"
                f"The PR now compares `{identity.reviewed_base_sha}..{commit}`. "
                "This review covers only the earlier comparison.\n\n" + rendered
            )
        return summary_mod.with_review_summary(body, rendered)

    effective_finding_ids = finding_ids
    if normalized_replies:
        if edited_bodies is not None:
            overlap_ids = {k.strip().upper() for k in edited_bodies} & set(normalized_replies)
            if overlap_ids:
                raise PostServiceError(
                    "A finding cannot be posted as both a new draft and a thread reply: "
                    + ", ".join(sorted(overlap_ids))
                )
            combined_ids = list(edited_bodies) + [
                fid for fid in normalized_replies if fid not in {k.upper() for k in edited_bodies}
            ]
            effective_finding_ids = combined_ids
        elif effective_finding_ids is not None:
            seen_upper = {fid.strip().upper() for fid in effective_finding_ids}
            effective_finding_ids = [
                *effective_finding_ids,
                *(fid for fid in normalized_replies if fid not in seen_upper),
            ]
        else:
            # Default selection plus any explicitly targeted reply finding (e.g. a P2).
            default_selected = _select_findings(outcome, None, include_p2=include_p2)
            seen_upper = {f.id.upper() for f in default_selected}
            effective_finding_ids = [
                *(f.id for f in default_selected),
                *(fid for fid in normalized_replies if fid not in seen_upper),
            ]

    selected = _select_findings(outcome, effective_finding_ids, include_p2=include_p2)
    saved_cap = int(plan.reporting.get("max_comments") or 10)
    cap = max_comments or saved_cap
    interactive = walk_interactive and sys.stdin.isatty()
    explicit = effective_finding_ids is not None or edited_bodies is not None or interactive
    allows_empty_items = (
        summary_only
        or review_event == "APPROVE"
        or (review_event == "REQUEST_CHANGES" and bool(review_body.strip()))
        or (review_event == "COMMENT" and bool(normalized_replies))
        # The browser can explicitly deselect every draft and send just the main comment.
        or (edited_bodies == {} and not selected and bool(review_body.strip()))
    )
    if not selected and not allows_empty_items:
        if edited_bodies is not None:
            if review_event == "REQUEST_CHANGES":
                raise PostServiceError(
                    "Requesting changes requires at least one finding or a main review comment."
                )
            raise PostServiceError("Write a main review comment or select a finding.")
        if review_event == "REQUEST_CHANGES":
            raise PostServiceError(
                "Requesting changes requires at least one finding or a review comment (`--body`)."
            )
        has_optional_p2 = (
            finding_ids is None
            and not include_p2
            and any(f.status == "open" and f.priority == "P2" for f in outcome.findings)
        )
        message = (
            "No open P0/P1 findings to post. Pass --include-p2 or --finding <ID> to include "
            "P2 findings."
            if has_optional_p2
            else "No open findings to post."
        )
        return {
            "run": run.id,
            "posted": False,
            "status": "no_findings",
            "items": 0,
            "event": review_event,
            "message": message,
        }

    findings_by_id = {f.id: f for f in selected}
    findings_by_upper = {f.id.upper(): f for f in selected}
    items = (
        prepared_drafts(
            run,
            selected,
            cap=max(cap, len(selected)) if explicit else cap,
            saved_cap=saved_cap,
            use_saved=True,
            supplement_unsaved=include_p2 or explicit,
            expected_diff_sha256=plan.target.diff_sha256 if edited_bodies is not None else None,
        )
        if selected
        else []
    )
    if edited_bodies is not None:
        expected_ids = {f.id.upper() for f in selected}
        supplied_ids = {k.strip().upper() for k in edited_bodies} | set(normalized_replies)
        if supplied_ids != expected_ids:
            raise PostServiceError("Select the exact open findings to include.")
        if any(not body.strip() for body in edited_bodies.values()):
            raise PostServiceError("Comments must be nonempty.")
        if any(
            not (normalized_reply_bodies.get(fid, "")).strip()
            for fid in normalized_replies
            if fid in normalized_reply_bodies
        ):
            raise PostServiceError("Reply comments must be nonempty.")
        if not preview_only and confirm_digest is None:
            raise PostServiceError("Preview the edited review before posting.")
        edited_upper = {k.strip().upper(): v for k, v in edited_bodies.items()}
        items = [
            replace(
                item,
                body=edited_upper[finding.id.upper()]
                if finding.id.upper() in edited_upper
                else normalized_reply_bodies.get(finding.id.upper(), item.body),
            )
            for finding, item in zip(selected, items, strict=True)
        ]

    # Key retries by the original selection, before GitHub filters accepted drafts.
    selection = post_digest(
        {
            "drafts": sorted(finding_ids or [])
            if interactive
            else sorted(item.finding_id or "" for item in items),
            "replies": normalized_replies,
            "body": review_body,
            "event": review_event,
            "summary": summary,
            "walk": interactive,
        },
        reviewed,
    )
    receipts = run.path / "post-batches" / f"{selection}.json"
    progress = store.read_json(receipts) if receipts.exists() else {}
    submission = post_digest(
        {
            "drafts": [(item.finding_id, item.body) for item in items],
            "reply_bodies": normalized_reply_bodies,
        },
        reviewed,
    )
    if progress.get("complete") and progress.get("submission") == submission:
        return {
            "run": run.id,
            "posted": False,
            "items": 0,
            "status": "duplicate",
            "event": review_event,
            "message": "Review already posted.",
        }
    if progress.get("complete"):
        progress = {}
    sent = set(progress.get("sent", []))
    if prior_action := progress.get("action"):
        review_event = prior_action
        allows_empty_items = allows_empty_items or review_event == "APPROVE"
    if restored := progress.get("walk"):
        normalized_replies = {
            fid: tid for fid, tid in restored["replies"].items() if fid in findings_by_upper
        }
        normalized_reply_bodies = restored["bodies"]
        items = [
            replace(item, body=normalized_reply_bodies[item.finding_id])
            for item in items
            if item.finding_id in normalized_reply_bodies
        ]
        selected = [f for f in selected if f.id in normalized_reply_bodies]

    # Split explicitly targeted thread replies from new review drafts.
    reply_draft_bodies: dict[str, str] = {}
    new_items: list[walk_mod.DraftComment | walk_mod.BodyNote] = []
    for finding, item in zip(selected, items, strict=True):
        fid_upper = finding.id.upper()
        if fid_upper in normalized_replies:
            body_text = normalized_reply_bodies.get(fid_upper, item.body)
            if not body_text.strip():
                raise PostServiceError(f"Reply comment for `{finding.id}` cannot be empty.")
            reply_draft_bodies[finding.id] = body_text
        else:
            new_items.append(item)
    items = new_items

    identity = reviewed
    if summary_only or edited_bodies is not None:
        _check_browser_destination(plan, identity)
    warnings: list[str] = []
    earlier_posts = previous_posts(run)
    for prev in earlier_posts:
        prev_event = f" {prev['event']}" if prev.get("event") else ""
        warnings.append(
            f"Run #{run.id} was already posted{prev_event} to {prev.get('base_nwo')}#"
            f"{prev.get('pr')} on {str(prev.get('at', ''))[:10]} ({prev.get('digest')})."
        )

    if markdown_only:
        preview = walk_mod.walk_items(
            items, interactive=False, max_comments=len(items) if explicit else cap
        )
        commit = (
            identity.reviewed_head_sha if identity else plan.target.checkout_revision or "local"
        )
        batches = _batches(
            preview, [], cap, _summarized(review_body, review_event, commit), review_event, commit
        )
        data = [part.payload() for part in batches]
        payload: dict[str, object] = data[0] if len(data) == 1 else {"batches": data}
        preview_parts = _batch_preview(batches)
        return {
            "run": run.id,
            "posted": False,
            "status": "preview",
            "event": review_event,
            "action_label": walk_mod.review_event_label(review_event),
            "digest": post_digest(payload, identity),
            "items": preview.kept_count,
            "skipped": preview.skipped,
            "batches": len(batches),
            "warnings": warnings,
            "markdown": "\n\n".join(preview_parts) + "\n" if preview_parts else "",
        }

    if identity is None:
        raise PostServiceError(
            f"Run #{run.id} reviewed a `{plan.target.kind}` target, which has no GitHub PR. "
            "Use `magoo post --markdown` to print formatted comments."
        )

    if identity.comparison_base_sha is not None:
        raise PostServiceError(
            "This run used a different comparison base. "
            "Run a fresh review against the PR's own base to post on GitHub."
        )

    try:
        snapshot = walk_mod.fetch_delivery_snapshot(repo_root, identity)
        if summary_only:
            identity = replace(
                identity,
                reviewed_head_sha=snapshot.current_head_sha,
                reviewed_base_sha=snapshot.current_base_sha,
            )
        else:
            walk_mod.require_reviewed_snapshot(
                identity, snapshot.current_head_sha, snapshot.current_base_sha
            )
    except walk_mod.PostError as exc:
        raise PostServiceError(str(exc)) from None

    # Validate explicitly requested reply threads against the live PR snapshot.
    threads_by_id = {thread.thread_id: thread for thread in snapshot.review_threads}
    explicit_replies: list[threads_mod.ThreadReply] = []
    for fid_upper, thread_id in normalized_replies.items():
        finding = findings_by_upper[fid_upper]
        thread = threads_by_id.get(thread_id)
        if thread is None:
            raise PostServiceError(
                f"Review thread `{thread_id}` was not found on PR "
                f"{identity.base_nwo}#{identity.number}."
            )
        explicit_replies.append(
            threads_mod.ThreadReply(
                finding_id=finding.id,
                thread_id=thread.thread_id,
                thread_url=thread.url,
                thread_state=thread.state_label,
                path=thread.path,
                line=thread.effective_line,
                body=reply_draft_bodies[finding.id],
            )
        )

    had_items = bool(items)
    allows_deduped_verdict = (
        allows_empty_items
        or bool(explicit_replies)
        or (review_event == "REQUEST_CHANGES" and had_items)
    )
    if had_items:
        valid_drafts, dup_inline = walk_mod.deduplicate_drafts(
            [item for item in items if isinstance(item, walk_mod.DraftComment)],
            snapshot.review_comments,
        )
        unanchored, dup_body = walk_mod.deduplicate_body_notes(
            [item.body for item in items if isinstance(item, walk_mod.BodyNote)],
            snapshot.review_bodies,
        )
        if dup_inline + dup_body:
            console.info(
                f"{dup_inline + dup_body} item(s) already exist on the PR and were skipped."
            )
        inline_ids = {id(draft) for draft in valid_drafts}
        note_bodies = set(unanchored)
        items = [
            item
            for item in items
            if (
                id(item) in inline_ids
                if isinstance(item, walk_mod.DraftComment)
                else item.body in note_bodies
            )
        ]
        if not items and not allows_deduped_verdict:
            return {
                "run": run.id,
                "posted": False,
                "items": 0,
                "event": review_event,
                "status": "duplicate",
                "message": "No new comments remain after deduplication.",
            }

    overlaps_by_id: dict[str, list[threads_mod.ThreadOverlap]] = {}
    if items and snapshot.review_threads and confirm_digest is None:
        use_semantic = semantic_overlap and not auto
        overlaps_by_id, overlap_warn = threads_mod.detect_thread_overlaps(
            _draft_summaries(items, findings_by_id),
            snapshot.review_threads,
            plan=plan,
            ask=overlap_ask,
            semantic=use_semantic,
        )
        if overlap_warn:
            warnings.append(overlap_warn)
        if overlaps_by_id and auto:
            matched_ids = ", ".join(sorted(overlaps_by_id))
            warnings.append(
                f"Existing PR thread(s) may overlap with {matched_ids}; "
                "run without --auto to inspect or reply on them."
            )

    def _elaborate(fid: str) -> str:
        item = findings_by_id.get(fid)
        if item is None:
            return "No additional details recorded."
        lens_line = f"Lenses: {', '.join(item.lenses)}\n" if item.lenses else ""
        return (
            f"{item.id} ({item.priority}, confidence {item.confidence})\n"
            f"Raised by: {', '.join(item.raised_by)}\n"
            f"{lens_line}"
            f"Evidence: {item.evidence}\n"
            f"Impact: {item.impact}\n"
            f"Action: {item.action}\n"
            f"Challenge: {item.challenge_summary or '(none)'}"
        )

    revised_in_walk = False

    def _reload_live_findings() -> dict[str, Finding]:
        reloaded = load_completed_outcome(run)
        live = {f.id.upper(): f for f in reloaded.open_findings(include_all_held=True)}
        findings_by_id.clear()
        findings_by_id.update({f.id: f for f in live.values()})
        return live

    def _apply_revision_tracked(fid: str, did: str) -> Any:
        nonlocal revised_in_walk
        assert apply_revision_fn is not None
        rev = apply_revision_fn(fid, did)
        revised_in_walk = True
        return rev

    remaining_cap = len(items) if explicit else cap
    walk_res = (
        walk_mod.walk_items(
            items,
            interactive=interactive,
            max_comments=remaining_cap,
            elaborate_fn=_elaborate,
            dig_fn=dig_fn,
            discuss_fn=discuss_fn,
            apply_revision_fn=_apply_revision_tracked if apply_revision_fn is not None else None,
            live_findings_fn=_reload_live_findings if apply_revision_fn is not None else None,
            overlaps=overlaps_by_id,
        )
        if items
        else walk_mod.WalkResult()
    )
    if walk_res.cancelled:
        return {
            "run": run.id,
            "posted": False,
            "status": "cancelled",
            "items": 0,
            "event": review_event,
            "message": "Posting cancelled.",
        }
    if revised_in_walk:
        live_after_walk = _reload_live_findings()
        walk_mod._reconcile_walk_result(walk_res, live_after_walk)
        explicit_replies = [
            r
            for r in explicit_replies
            if r.finding_id is None or r.finding_id.upper() in live_after_walk
        ]
    all_replies = [*explicit_replies, *walk_res.replies]
    walk_choices = {}
    if interactive:
        walk_choices = {
            "replies": {r.finding_id: r.thread_id for r in all_replies},
            "bodies": {
                **{r.finding_id: r.body for r in all_replies},
                **{d.finding_id: d.body for d in walk_res.kept},
                **dict(zip(walk_res.unanchored_ids, walk_res.unanchored, strict=True)),
            },
        }
    if sent:
        walk_res.kept = [
            item for item in walk_res.kept if post_digest(item.to_payload(), identity) not in sent
        ]
        walk_res.unanchored = [
            note
            for note in walk_res.unanchored
            if post_digest({"note": note}, identity) not in sent
        ]
        all_replies = [
            reply for reply in all_replies if post_digest(reply.to_payload(), identity) not in sent
        ]
    if (
        sent
        and not (walk_res.kept or walk_res.unanchored or all_replies)
        and review_event == "COMMENT"
        and normalized_replies
        and not review_body.strip()
    ):
        return {
            "run": run.id,
            "posted": False,
            "items": 0,
            "status": "duplicate",
            "event": review_event,
            "message": "No new comments remain after deduplication.",
        }
    deduped_all = (
        had_items and not (walk_res.kept or walk_res.unanchored) and (not items or bool(sent))
    )
    if (
        not walk_res.kept
        and not walk_res.unanchored
        and not all_replies
        and not (allows_empty_items or (review_event == "REQUEST_CHANGES" and deduped_all))
    ):
        return {
            "run": run.id,
            "posted": False,
            "status": "no_comments",
            "items": 0,
            "event": review_event,
            "message": "No comments kept.",
        }

    # Re-check live PR head/base and deduplicate again after an interactive walk.
    try:
        latest = walk_mod.fetch_delivery_snapshot(repo_root, identity)
        walk_mod.require_reviewed_snapshot(
            identity, latest.current_head_sha, latest.current_base_sha
        )
    except walk_mod.PostError as exc:
        raise PostServiceError(str(exc)) from None

    if all_replies:
        latest_thread_ids = {thread.thread_id for thread in latest.review_threads}
        for reply in all_replies:
            if reply.thread_id not in latest_thread_ids:
                raise PostServiceError(
                    f"Review thread `{reply.thread_id}` is no longer available on PR "
                    f"{identity.base_nwo}#{identity.number}."
                )

    had_kept = bool(walk_res.kept or walk_res.unanchored)
    walk_res.kept, _ = walk_mod.deduplicate_drafts(walk_res.kept, latest.review_comments)
    walk_res.unanchored, _ = walk_mod.deduplicate_body_notes(
        walk_res.unanchored, latest.review_bodies
    )
    deduped_verdict = deduped_all or (had_kept and not walk_res.kept and not walk_res.unanchored)
    if (
        had_kept
        and not walk_res.kept
        and not walk_res.unanchored
        and not all_replies
        and not allows_deduped_verdict
    ):
        return {
            "run": run.id,
            "posted": False,
            "items": 0,
            "event": review_event,
            "status": "duplicate",
            "message": "No new comments remain after final deduplication.",
        }

    if (
        review_event == "REQUEST_CHANGES"
        and not walk_res.kept
        and not walk_res.unanchored
        and not review_body.strip()
        and not deduped_verdict
    ):
        raise PostServiceError(
            "Requesting changes requires at least one new review finding or a review comment."
        )

    destination = f"https://{identity.hostname}/{identity.base_nwo}/pull/{identity.number}"
    payload_path = run.path / "review-payload.json"
    replied_ids = {r.finding_id.upper() for r in all_replies if r.finding_id}
    total_items = len(walk_res.kept) + len(walk_res.unanchored) + len(all_replies)

    def _assemble(
        active_event: walk_mod.ReviewEvent,
    ) -> tuple[list[_Batch], bool, str, list[str], str]:
        effective_body = review_body
        if (
            active_event == "REQUEST_CHANGES"
            and not effective_body.strip()
            and not walk_res.kept
            and not walk_res.unanchored
            and deduped_verdict
        ):
            effective_body = "Requesting changes based on the existing review comments."
        effective_body = _summarized(effective_body, active_event, identity.reviewed_head_sha)
        has_review = bool(
            walk_res.kept
            or walk_res.unanchored
            or effective_body.strip()
            or active_event != "COMMENT"
        )
        batches = _batches(
            walk_res, all_replies, cap, effective_body, active_event, identity.reviewed_head_sha
        )
        data = [batch.payload() for batch in batches]
        stored_payload: dict[str, object] = data[0] if len(data) == 1 else {"batches": data}
        built_digest = post_digest(stored_payload, identity)
        store.write_json(payload_path, stored_payload)
        parts = [
            *_batch_preview(batches),
            *_overlap_preview_parts(overlaps_by_id, replied_ids=replied_ids),
        ]
        markdown = _build_preview_markdown(
            destination=destination,
            commit_id=identity.reviewed_head_sha,
            event=active_event,
            preview_parts=parts,
            has_review=has_review,
            reply_count=len(all_replies),
        )
        return batches, has_review, built_digest, parts, markdown

    batches, has_review, digest, preview_parts, md_preview = _assemble(review_event)

    tty_confirm = not auto and confirm_digest is None and sys.stdin.isatty()
    if preview_only or (not auto and confirm_digest is None and not tty_confirm):
        serialized_overlaps = {
            fid: [entry.to_dict() for entry in entries]
            for fid, entries in overlaps_by_id.items()
            if fid.upper() not in replied_ids
        }
        confirmation: dict[str, Any] = {
            "run": run.id,
            "posted": False,
            "needs_confirmation": True,
            "status": "needs_confirmation",
            "batches": len(batches),
            "skipped": walk_res.skipped,
            "event": review_event,
            "action_label": (
                walk_mod.review_event_label(review_event) if has_review else "Thread replies"
            ),
            "commit_id": identity.reviewed_head_sha,
            "digest": digest,
            "items": total_items,
            "replies": len(all_replies),
            "overlaps": serialized_overlaps,
            "warnings": warnings,
            "payload_path": str(payload_path),
            "markdown": md_preview,
            "destination": destination,
        }
        if preview_only:
            confirmation["html"] = "".join(_preview_html(part) for part in preview_parts)
        else:
            command = ["magoo", "post", str(run.id), "-C", str(repo_root)]
            if include_p2 and finding_ids is None:
                command.append("--include-p2")
            for fid in finding_ids or []:
                command.extend(("--finding", fid))
            for fid, thread_id in normalized_replies.items():
                command.extend(("--reply", f"{fid}={thread_id}"))
            if max_comments is not None:
                command.extend(("--max-comments", str(max_comments)))
            if review_event != "COMMENT":
                command.extend(("--event", walk_mod.review_event_cli_value(review_event)))
            if review_body:
                command.extend(("--body", review_body))
            if summary_only:
                command.append("--summary-only")
            elif summary is not None:
                command.append("--summary" if summary else "--no-summary")
            command.extend(("--confirm", digest))
            confirmation["confirm_command"] = shlex.join(command)
        return confirmation

    approved = auto
    if not auto and confirm_digest is not None:
        if confirm_digest.strip() != digest:
            raise PostServiceError(
                f"Confirmation digest mismatch: got `{confirm_digest}`, expected `{digest}`. "
                "Preview the review again before confirming."
            )
        approved = True
    elif tty_confirm:
        for w in warnings:
            console.warn(w)
        while True:
            console.untrusted(md_preview)
            noun = "item" if total_items == 1 else "items"
            action_label = (
                walk_mod.review_event_label(review_event) if has_review else "Thread replies"
            )
            try:
                ans = (
                    input(
                        f"  Post {action_label} ({total_items} {noun}) to "
                        f"{identity.base_nwo}#{identity.number} "
                        f"(digest {digest})? [y/N/c=comment/a=approve/r=request-changes]: "
                    )
                    .strip()
                    .lower()
                )
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            if ans in {"y", "yes"}:
                approved = True
                break
            if summary_only and ans in {"a", "r"}:
                console.warn("The summary covers an earlier commit. Only a comment applies.")
                continue
            if ans in {"c", "a", "r"}:
                choices: dict[str, walk_mod.ReviewEvent] = {
                    "c": "COMMENT",
                    "a": "APPROVE",
                    "r": "REQUEST_CHANGES",
                }
                chosen = choices[ans]
                if chosen != review_event:
                    has_review_content = bool(
                        walk_res.kept or walk_res.unanchored or review_body.strip()
                    )
                    if chosen == "COMMENT" and not (has_review_content or all_replies):
                        console.warn(
                            "Comment reviews require at least one finding, thread reply, "
                            "or review comment."
                        )
                        continue
                    if (
                        chosen == "REQUEST_CHANGES"
                        and not has_review_content
                        and not deduped_verdict
                    ):
                        console.warn(
                            "Request changes requires at least one finding or a review comment."
                        )
                        continue
                    review_event = chosen
                    batches, has_review, digest, preview_parts, md_preview = _assemble(review_event)
                continue
            approved = False
            break

    if not approved:
        return {
            "run": run.id,
            "posted": False,
            "event": review_event,
            "digest": digest,
            "items": total_items,
            "replies": len(all_replies),
            "payload_path": str(payload_path),
            "status": "cancelled",
            "message": "Posting cancelled.",
        }

    audit_error = None
    try:
        with store.run_lock(run, "post"):
            if _is_duplicate_submission(
                history := previous_posts(run), identity=identity, digest=digest, event=review_event
            ):
                return {
                    "run": run.id,
                    "posted": False,
                    "items": 0,
                    "event": review_event,
                    "status": "duplicate",
                    "message": "Review already posted.",
                }
            current = store.read_json(receipts) if receipts.exists() else {}
            if history != earlier_posts or (not current.get("complete") and current != progress):
                raise PostServiceError(
                    "More comments were posted. Preview the remaining items again."
                )
            progress["submission"] = submission
            if tty_confirm:
                progress["action"] = review_event
                if interactive:
                    progress["walk"] = walk_choices
                store.write_json(receipts, progress)
            _send_batches(receipts, progress, repo_root, identity, latest, batches)
            try:
                _record_post(
                    run,
                    identity=identity,
                    digest=digest,
                    count=total_items,
                    event=review_event,
                    reply_threads=[r.thread_id for r in all_replies],
                )
                receipts.unlink(missing_ok=True)
            except OSError as exc:
                audit_error = str(exc)
    except walk_mod.UnconfirmedPostError as exc:
        raise PostServiceError(str(exc), status="unconfirmed") from None
    except walk_mod.PostError as exc:
        raise PostServiceError(str(exc)) from None

    if audit_error is not None:
        console.warn(
            f"GitHub accepted the review. Could not save the local post audit: {audit_error}"
        )
    return {
        "run": run.id,
        "posted": True,
        "status": "posted",
        "batches": len(batches),
        "event": review_event,
        "action_label": (
            walk_mod.review_event_label(review_event) if has_review else "Thread replies"
        ),
        "audit_error": audit_error,
        "digest": digest,
        "items": total_items,
        "replies": len(all_replies),
        "skipped": walk_res.skipped,
        "pr": f"{identity.base_nwo}#{identity.number}",
    }
