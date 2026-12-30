"""Per-repo run store and Crossby-compatible event journal.

Runs live under ``$MAGOO_HOME/projects/<repo>-<hash>/runs/<N>/`` (default
``~/.magoo``), strictly outside the user's repository so reviewers never read
earlier findings from the checkout.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Concatenate, ParamSpec, TypeVar

from magoo.review_events import ConversationEvent, EventType

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

HOME_ENV = "MAGOO_HOME"
_RUN_REF = re.compile(r"(?:run\s*|r)?(\d+)", re.IGNORECASE)
_SKIPPED_DIRS = frozenset(
    {"node_modules", "__pycache__", "venv", ".venv", "dist", "build", "target"}
)


class StoreError(RuntimeError):
    """A run or its files cannot be found or read."""


class RunLockBusyError(StoreError):
    """Another process holds the run operation lock."""


P = ParamSpec("P")
T = TypeVar("T")


def home() -> Path:
    override = os.environ.get(HOME_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".magoo"


def project_store(root: Path) -> Path:
    resolved = root.resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:10]
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", resolved.name) or "project"
    return home() / "projects" / f"{name}-{digest}"


def now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, value: Any) -> None:
    """Replace ``path`` atomically with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        temporary.chmod(0o600)
    os.replace(temporary, path)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StoreError(f"Cannot read {path}: {exc}") from None


def project_files(root: Path, limit: int = 300) -> tuple[list[str], int]:
    """Return up to ``limit`` shallowest relative paths plus total count."""
    found: list[str] | None = None
    if (root / ".git").exists():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            done = subprocess.run(
                [
                    "git",
                    "-C",
                    str(root),
                    "ls-files",
                    "-z",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if done.returncode == 0:
                found = [item for item in done.stdout.decode(errors="replace").split("\0") if item]
    if found is None:
        found = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = [
                name for name in dirs if not name.startswith(".") and name not in _SKIPPED_DIRS
            ]
            base = Path(folder).relative_to(root)
            found += [(base / name).as_posix() for name in files if not name.startswith(".")]
            if len(found) > 50 * limit:
                break
    unique = sorted(set(found), key=lambda path: (path.count("/"), path))
    return unique[:limit], len(unique)


class RunFolder:
    """File layout for one numbered review run."""

    def __init__(self, root: Path, run_id: int) -> None:
        self.root = root.resolve()
        self.id = run_id
        self.path = project_store(self.root) / "runs" / str(run_id)
        self.plan = self.path / "plan.json"
        self.inputs = self.path / "inputs.json"
        self.target_meta = self.path / "target-meta.json"
        self.state = self.path / "state.json"
        self.events = self.path / "events.jsonl"
        self.receipts = self.path / "receipts.json"
        self.diff = self.path / "target.diff"
        self.touched_files = self.path / "touched-files.json"
        self.context_md = self.path / "context.md"
        self.baseline_md = self.path / "baseline-review.md"
        self.comprehension_md = self.path / "comprehension.md"
        self.deep_review_md = self.path / "deep-review.md"
        self.findings_draft_md = self.path / "findings-draft.md"
        self.challenge_md = self.path / "challenge.md"
        self.findings_final_md = self.path / "findings-final.md"
        self.reconciliation_md = self.path / "reconciliation.md"
        self.classification_md = self.path / "classification.md"
        self.final_challenge_md = self.path / "final-challenge.md"
        self.classification_json = self.path / "classification.json"
        self.findings_json = self.path / "findings.json"
        self.checkpoint = self.path / "checkpoint.json"
        self.author = self.path / "author.jsonl"
        self.discussions = self.path / "discussions.jsonl"
        self.revisions = self.path / "revisions.jsonl"
        self.comments_draft_md = self.path / "comments-draft.md"
        self.posts = self.path / "posts.jsonl"
        self.report_json = self.path / "report.json"
        self.report_md = self.path / "report.md"
        self.report_html = self.path / "report.html"
        self.worktree = self.path / "worktree"
        self.rejected_outputs = self.path / "rejected-outputs"

    def exists(self) -> bool:
        return self.plan.is_file()

    def read_state(self) -> dict[str, Any]:
        if not self.state.is_file():
            return {"status": "unknown"}
        value = read_json(self.state)
        return value if isinstance(value, dict) else {"status": "unknown"}

    def update_state(self, **changes: Any) -> dict[str, Any]:
        state = self.read_state() if self.state.is_file() else {}
        state.update(changes)
        write_json(self.state, state)
        return state


def run_ids(root: Path) -> list[int]:
    folder = project_store(root) / "runs"
    if not folder.is_dir():
        return []
    return sorted(int(entry.name) for entry in folder.iterdir() if entry.name.isdigit())


def create_run(root: Path) -> RunFolder:
    """Allocate the next sequential run folder with exclusive mode 0700."""
    folder = project_store(root) / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        folder.chmod(0o700)
    number = max(run_ids(root), default=0) + 1
    while True:
        candidate = folder / str(number)
        try:
            candidate.mkdir(mode=0o700)
            with contextlib.suppress(OSError):
                candidate.chmod(0o700)
            from magoo import archive

            run = RunFolder(root, number)
            archive.remember(run)
            return run
        except FileExistsError:
            number += 1


def find_run(root: Path, reference: str | int = "last") -> RunFolder:
    """Resolve a run by number (``3``, ``r3``, ``run 3``) or ``last``."""
    ids = run_ids(root)
    if isinstance(reference, str) and reference.strip().lower() in {"last", "latest"}:
        if not ids:
            raise StoreError("This repository has no Magoo runs yet.")
        return RunFolder(root, ids[-1])
    match = _RUN_REF.fullmatch(str(reference).strip())
    if not match:
        raise StoreError(f"`{reference}` is not a valid run reference; use a run number or `last`.")
    run = RunFolder(root, int(match[1]))
    if not run.exists():
        known = ", ".join(str(item) for item in ids) or "none"
        raise StoreError(f"No run {match[1]} for this repository (runs: {known}).")
    return run


@contextlib.contextmanager
def run_lock(run: RunFolder, operation: str, *, wait_seconds: float = 0) -> Iterator[None]:
    """Hold a process lock, optionally waiting briefly for contention to clear."""
    deadline = monotonic() + wait_seconds
    with (run.path / f".{operation}.lock").open("a", encoding="utf-8") as handle:
        while True:
            try:
                if sys.platform == "win32":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise RunLockBusyError(
                        f"Run #{run.id} already has an active {operation} operation."
                    ) from None
                sleep(min(remaining, 0.01))
            else:
                break
        yield


def listed_run_state(run: RunFolder) -> dict[str, Any]:
    """Show an abandoned running state as interrupted without rewriting it."""
    state = run.read_state()
    if state.get("status") != "running":
        return state
    try:
        with run_lock(run, "review"):
            state = run.read_state()
            if state.get("status") == "running":
                return {
                    **state,
                    "status": "interrupted",
                    "resume_command": f"magoo resume {run.id}",
                }
    except RunLockBusyError:
        # The worker may have recorded a terminal state since the initial read.
        return run.read_state()
    except OSError:
        # An inaccessible lock cannot establish that the worker exited.
        return state
    return state


def lock_review(
    fn: Callable[Concatenate[RunFolder, P], T],
) -> Callable[Concatenate[RunFolder, P], T]:
    """Serialize review execution, resume, and dig for a run."""

    @wraps(fn)
    def locked(run: RunFolder, /, *args: P.args, **kwargs: P.kwargs) -> T:
        # A status probe holds this lock only while it re-reads state.json.
        with run_lock(run, "review", wait_seconds=0.25):
            return fn(run, *args, **kwargs)

    return locked


class EventLog:
    """Thread-safe append-only review ``events.jsonl`` writer."""

    def __init__(self, path: Path, run_id: str) -> None:
        self.path = path
        self.run_id = run_id
        self._lock = threading.Lock()
        self._seq = max((event.seq for event in read_events(path)), default=0)

    def emit(self, type_: EventType, **data: Any) -> ConversationEvent:
        with self._lock:
            self._seq += 1
            event = ConversationEvent(
                run_id=self.run_id,
                seq=self._seq,
                ts=datetime.now(tz=UTC),
                type=type_,
                data=data,
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+b") as handle:
                if handle.seek(0, os.SEEK_END):
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        handle.write(b"\n")
                handle.write(event.model_dump_json().encode("utf-8") + b"\n")
        return event


def read_events(path: Path) -> list[ConversationEvent]:
    """Read every complete event in ``events.jsonl``; ignore a truncated tail line."""
    if not path.is_file():
        return []
    events: list[ConversationEvent] = []
    with path.open("rb") as handle:
        for line in handle:
            if not line.strip():
                continue
            with contextlib.suppress(ValueError):
                events.append(ConversationEvent.model_validate_json(line))
    return events


def turns(run: RunFolder) -> dict[str, dict[str, Any]]:
    """Every committed message turn in ``run``, keyed by turn ID."""
    found: dict[str, dict[str, Any]] = {}
    for event in read_events(run.events):
        if event.type is EventType.MESSAGE_COMMITTED:
            turn_id = str(event.data.get("turn", ""))
            if turn_id:
                found[turn_id] = dict(event.data)
    return found


def record_shown(root: Path, plan_id: str) -> None:
    """Record that ``magoo check`` showed ``plan_id``."""
    path = project_store(root) / "shown" / plan_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(now() + "\n", encoding="utf-8")


def was_shown(root: Path, plan_id: str) -> bool:
    return (project_store(root) / "shown" / plan_id).is_file()
