"""Evidence verification for --prior runs plus persistent author notes and dismissals."""

from __future__ import annotations

import contextlib
import difflib
import json
import os
import stat
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from magoo import store
from magoo.findings.models import (
    AuthorNote,
    Dismissal,
    Finding,
    HistoryEntry,
    ReviewCheckpoint,
    RunOutcome,
)

if TYPE_CHECKING:
    from magoo.method.schemas import CodeEvidenceRef

SNAPSHOT_VERSION = 2
_QUOTE_MARKS = " \t\n\"'`\u201c\u201d\u2018\u2019\u2026."
EvidenceIssue = tuple[Literal["scope", "citation"], str]


class FindingError(RuntimeError):
    """A finding could not be found or updated."""


def normalise(text: str) -> str:
    """Collapse whitespace runs so indentation/line-wrap differences don't break checks."""
    return " ".join(text.split())


def check_evidence(
    kind: str,
    text: str,
    *,
    current: Mapping[str, str | None],
    prior: Mapping[str, str | None],
    path: str | None = None,
) -> list[str]:
    """Find changed occurrences in known before/after pairs. None represents verified absence."""
    if kind not in {"quote", "deletion"} or not text.strip():
        return []
    paths = prior.keys() & current.keys()
    if path:
        paths &= {_clean_rel_path(path)}
    matches = []
    for name in sorted(paths):
        before, after = prior[name] or "", current[name] or ""
        if kind == "deletion":
            before, after = after, before
        if before == after:
            continue
        old = [normalise(line) for line in before.splitlines()]
        new = [normalise(line) for line in after.splitlines()]
        haystack = normalise(after)
        wanted = normalise(text)
        if wanted not in haystack:
            wanted = normalise(text.strip(_QUOTE_MARKS))
        if not wanted or wanted not in haystack:
            continue

        def offsets(lines: list[str]) -> list[int]:
            result = [0]
            for line in lines:
                result.append(result[-1] + len(line) + bool(line))
            return result

        # Include quotes straddling either edge of a hunk, on both sides of the diff.
        def occurrences(body: str, start: int, stop: int, wanted: str = wanted) -> list[int]:
            found = []
            index = max(0, start - len(wanted) + 1)
            while (index := body.find(wanted, index, stop + len(wanted) - 1)) >= 0:
                found.append(index)
                index += 1
            return found

        previous = normalise(before)
        starts, ends = offsets(old), offsets(new)
        for tag, a, b, c, d in difflib.SequenceMatcher(None, old, new).get_opcodes():
            if tag not in {"insert", "replace"} or ends[c] == ends[d]:
                continue
            added = occurrences(haystack, ends[c], ends[d] - 1)
            if not added:
                continue
            existing = occurrences(previous, starts[a], starts[b] - 1)
            if len(added) > len(existing):
                matches.append(f"{name}:{bisect_right(ends, added[len(existing)])}")
                break
    return matches


def _clean_rel_path(rel_path: str) -> str:
    cleaned = rel_path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _read_snapshot_file(root: Path, rel_path: str) -> str | None:
    """Safely read a regular UTF-8 file inside ``root`` without following symlinks."""
    cleaned = _clean_rel_path(rel_path)
    if not cleaned:
        return None
    path = Path(cleaned)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return None
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        return None
    try:
        with contextlib.ExitStack() as stack:
            parent = os.open(root.resolve(), os.O_DIRECTORY)
            stack.callback(os.close, parent)
            for part in path.parts[:-1]:
                parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    return None
                return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def code_evidence_issues(
    refs: Sequence[CodeEvidenceRef],
    *,
    worktree: Path,
    related_roots: Mapping[str, Path] | None = None,
) -> list[EvidenceIssue]:
    """Check pinned citations, correcting uniquely relocated line numbers in place."""
    if not refs:
        return [("citation", "no code_evidence references were provided")]
    errors: list[EvidenceIssue] = []
    extra = related_roots or {}
    for ref in refs:
        cleaned = _clean_rel_path(ref.path)
        path = Path(cleaned)
        if path.is_absolute() and not any(
            path.is_relative_to(root) for root in (worktree, *extra.values())
        ):
            errors.append(
                (
                    "scope",
                    f"`{ref.path}` is outside the approved snapshots. Start a fresh review with "
                    "the repository registered via --repo, or use evidence from this plan.",
                )
            )
            continue
        if path.is_absolute() or ".." in path.parts:
            errors.append(
                (
                    "scope",
                    f"`{ref.path}` is not a relative citation. Use a path within the pinned "
                    "checkout or `snapshot:<id>/<path>` for an approved related repository.",
                )
            )
            continue
        explicit = cleaned.startswith("snapshot:")
        prefix, sep, rest = cleaned.removeprefix("snapshot:").partition("/")
        if explicit and prefix not in extra:
            errors.append(
                (
                    "scope",
                    f"Snapshot `{prefix}` is unregistered. Use an approved snapshot ID or start "
                    "a fresh review with the required repository registered via --repo.",
                )
            )
            continue
        content = None if explicit else _read_snapshot_file(worktree, cleaned)
        if content is None and sep and prefix in extra:
            content = _read_snapshot_file(extra[prefix], rest)
        if content is None:
            errors.append(("citation", f"`{ref.path}` was not found in the pinned snapshot"))
            continue
        lines = content.splitlines()
        wanted = normalise(ref.excerpt.strip(_QUOTE_MARKS))
        if not wanted:
            errors.append(
                ("citation", f"`{ref.path}:{ref.start_line}-{ref.end_line}` excerpt is empty")
            )
            continue
        in_bounds = ref.end_line <= len(lines)
        if in_bounds and wanted in normalise("\n".join(lines[ref.start_line - 1 : ref.end_line])):
            continue

        # A repeated quote at the supplied range is valid. Move only unambiguous citations.
        offsets: list[int] = []
        numbers: list[int] = []
        parts: list[str] = []
        size = 0
        for number, line in enumerate(lines, start=1):
            if part := normalise(line):
                offsets.append(size)
                numbers.append(number)
                parts.append(part)
                size += len(part) + 1
        whole = " ".join(parts)
        match = whole.find(wanted)
        if match >= 0 and whole.find(wanted, match + 1) < 0:
            ref.start_line = numbers[bisect_right(offsets, match) - 1]
            ref.end_line = numbers[bisect_right(offsets, match + len(wanted) - 1) - 1]
            continue
        reason = "excerpt did not match the pinned snapshot" if in_bounds else "is out of bounds"
        if match >= 0:
            reason += " and the excerpt occurs more than once"
        errors.append(("citation", f"`{ref.path}:{ref.start_line}-{ref.end_line}` {reason}"))
    return errors


def verify_code_evidence(
    refs: Sequence[CodeEvidenceRef],
    *,
    worktree: Path,
    related_roots: Mapping[str, Path] | None = None,
) -> tuple[bool, list[str]]:
    errors = [
        message
        for _, message in code_evidence_issues(refs, worktree=worktree, related_roots=related_roots)
    ]
    return not errors, errors


def material_files(run: store.RunFolder) -> dict[str, str | None]:
    """Load verified file contents or absence. Missing entries have unknown contents."""
    try:
        mapping = store.read_json(run.touched_files)
    except store.StoreError:
        return {}
    if not isinstance(mapping, dict) or not isinstance(files := mapping.get("files"), dict):
        return {}
    if mapping.get("version") == 1:
        return {key: body for key, body in files.items() if isinstance(body, str) or body is None}
    if mapping.get("version") != SNAPSHOT_VERSION:
        return {}
    result: dict[str, str | None] = {}
    for path, digest in files.items():
        if digest is None:
            result[path] = None
        elif isinstance(digest, str) and len(digest) == 64 and digest.isalnum():
            with contextlib.suppress(OSError, UnicodeDecodeError):
                data = (run.path / "snapshots" / digest).read_bytes()
                if store.sha256(data) == digest:
                    result[path] = data.decode("utf-8")
    return result


def load_checkpoint(path: Path, run_id: int, plan_id: str) -> ReviewCheckpoint | None:
    """Read the last checkpoint only for the requested run and plan."""
    with contextlib.suppress(store.StoreError, ValueError):
        checkpoint = ReviewCheckpoint.model_validate(store.read_json(path / "checkpoint.json"))
        if checkpoint.run == run_id and checkpoint.plan_id == plan_id:
            return checkpoint
    return None


def load_completed_outcome(run: store.RunFolder) -> RunOutcome:
    """Read the findings of a completed review with verifiable passing receipts."""
    from magoo.engine.plan import Plan
    from magoo.engine.receipts import RunReceipts

    try:
        if run.read_state().get("status") == "done":
            receipts = RunReceipts.model_validate(store.read_json(run.receipts))
            plan = Plan.model_validate(store.read_json(run.plan))
            if receipts.overall_passed:
                if plan.requires_full_phases:
                    receipts.evaluate(plan=plan)
                if receipts.overall_passed:
                    return load_outcome(run)
    except (store.StoreError, ValueError) as exc:
        raise FindingError(f"Run {run.id} has unreadable review artifacts: {exc}") from None
    raise FindingError(f"Run {run.id} did not complete with passing receipts.")


def load_outcome(run: store.RunFolder) -> RunOutcome:
    """Load ``findings.json`` and replay any author notes or dismissals from ``author.jsonl``."""
    if not run.findings_json.is_file():
        state = run.read_state()
        reason = state.get("reason") or f"status is {state.get('status', 'unknown')}"
        raise FindingError(f"Run {run.id} has no findings: {reason}.")
    outcome = RunOutcome.model_validate(store.read_json(run.findings_json))
    records = [
        *outcome.findings,
        *outcome.raw_findings,
        *(item.finding for item in outcome.held_back),
    ]
    by_id: dict[str, list[Finding]] = {}
    for finding in records:
        by_id.setdefault(finding.id.upper(), []).append(finding)
    for entry in _author_entries(run.author):
        fid = str(entry.get("finding", "")).upper()
        for finding in by_id.get(fid, []):
            # A later reviewer verdict can supersede an earlier resolve/reopen pair.
            # Replay only transitions that record_decision would still allow.
            if entry.get("kind") in ("dismiss", "resolve") and finding.status != "open":
                continue
            if entry.get("kind") == "dismiss":
                finding.status = "dismissed"
                finding.dismissal = Dismissal(note=str(entry["text"]), at=str(entry["at"]))
                finding.history.append(
                    HistoryEntry(run=run.id, status="dismissed", note="dismissed by author")
                )
            elif entry.get("kind") == "resolve":
                finding.status = "resolved"
                finding.author_resolution = AuthorNote(text=str(entry["text"]), at=str(entry["at"]))
                finding.history.append(
                    HistoryEntry(run=run.id, status="resolved", note="resolved by author")
                )
            elif entry.get("kind") == "reopen" and finding.can_reopen(run.id):
                finding.status = "open"
                finding.author_resolution = None
                finding.history.append(
                    HistoryEntry(run=run.id, status="open", note="reopened by author")
                )
            elif entry.get("kind") == "note":
                finding.notes.append(AuthorNote(text=str(entry["text"]), at=str(entry["at"])))
    outcome.refresh_status()
    return outcome


def _author_entries(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and "text" in entry and "at" in entry:
            entries.append(entry)
    return entries


def _append_author(run: store.RunFolder, entry: dict[str, Any]) -> None:
    run.author.parent.mkdir(parents=True, exist_ok=True)
    with run.author.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def add_note(run: store.RunFolder, finding_id: str, text: str) -> Finding:
    """Record an author note on a finding (a claim, verified on the next ``--prior`` run)."""
    if not text.strip():
        raise FindingError("A note requires non-empty text.")
    outcome = load_outcome(run)
    try:
        finding = outcome.get(finding_id)
    except KeyError as exc:
        raise FindingError(str(exc)) from None
    _append_author(
        run,
        {"kind": "note", "finding": finding.id, "text": text.strip(), "at": store.now()},
    )
    return load_outcome(run).get(finding.id)


def dismiss_finding(run: store.RunFolder, finding_id: str, note: str = "") -> Finding:
    return close_finding(run, finding_id, "dismiss", note)


def close_finding(
    run: store.RunFolder, finding_id: str, kind: Literal["dismiss", "resolve"], note: str = ""
) -> Finding:
    return record_decision(run, finding_id, kind, note)


def record_decision(
    run: store.RunFolder,
    finding_id: str,
    kind: Literal["dismiss", "resolve", "reopen"],
    note: str = "",
) -> Finding:
    """Record the author's decision separately from reviewer evidence."""
    with store.run_lock(run, "author", wait_seconds=1):
        outcome = load_outcome(run)
        try:
            finding = outcome.get(finding_id)
        except KeyError as exc:
            raise FindingError(str(exc)) from None
        if kind == "reopen":
            if not finding.can_reopen(run.id):
                raise FindingError("Only findings manually resolved in this run can be reopened.")
        elif finding.status != "open":
            raise FindingError(
                f"{finding.id} is already {finding.status}; only open findings can be closed."
            )
        _append_author(
            run,
            {"kind": kind, "finding": finding.id, "text": note.strip(), "at": store.now()},
        )
        return load_outcome(run).get(finding.id)
