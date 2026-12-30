"""Run explicitly selected reviewer tests outside the shared review tree."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any

from magoo.engine.runner import StoppedError
from magoo.sandbox.worktree import test_checkout


def run_tests(
    root: Path,
    revision: str,
    meta: dict[str, Any],
    logs: Path,
    commands: list[str],
    cancel: Event,
    timeout: float,
) -> str:
    """Return the outcome and readable log paths only to the requesting reviewer."""
    logs.mkdir(parents=True, exist_ok=True)
    results = ["\n\n## Recipe test results (separate checkout)"]
    with test_checkout(root, revision, meta) as checkout:
        for i, command in enumerate(commands, 1):
            if cancel.is_set():
                raise StoppedError()
            log = logs / f"test-{i}.log"
            with log.open("wb") as output:
                process = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=checkout,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                deadline = monotonic() + timeout
                try:
                    while process.poll() is None and monotonic() < deadline:
                        if cancel.wait(0.1):
                            raise StoppedError()
                    status = (
                        "timed out" if process.returncode is None else f"exit {process.returncode}"
                    )
                finally:
                    if os.name == "posix":
                        # Shell commands may leave background helpers using this checkout.
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    elif process.poll() is None:
                        process.kill()
                    process.wait()
            results.append(f"- {command} → {status}. Read {log}")
    return "\n".join(results)
