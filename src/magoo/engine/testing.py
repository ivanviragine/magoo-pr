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
from magoo.sandbox.worktree import checkout_environment, test_checkout


def _stop_group(process: subprocess.Popen[bytes]) -> None:
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.poll() is None:
        process.kill()
    process.wait()


def run_tests(
    root: Path,
    revision: str,
    meta: dict[str, Any],
    logs: Path,
    commands: list[str],
    cancel: Event,
    timeout: float,
) -> tuple[str, str]:
    """Return this reviewer's evidence and a short progress summary."""
    logs.mkdir(parents=True, exist_ok=True)
    statuses = []
    results = ["\n\n## Recipe test results (separate checkout)"]
    with test_checkout(root, revision, meta) as checkout, contextlib.ExitStack() as helpers:
        for i, command in enumerate(commands, 1):
            if cancel.is_set():
                raise StoppedError()
            log = logs / f"test-{i}.log"
            try:
                with log.open("wb") as output:
                    process = subprocess.Popen(
                        command,
                        shell=True,
                        cwd=checkout,
                        env=checkout_environment(),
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
                    finally:
                        if process.returncode is None:
                            status = "timed out"
                            _stop_group(process)
                        else:
                            status = f"exit {process.returncode}"
                            if os.name == "posix":
                                # Only retain live background fixtures for later commands.
                                with contextlib.suppress(ProcessLookupError):
                                    os.killpg(process.pid, 0)
                                    helpers.callback(_stop_group, process)
            except OSError as exc:
                statuses.append("could not run")
                results.append(f"- {command} could not run. {exc}")
                continue
            statuses.append(status)
            results.append(f"- {command} → {status}. Read {log}")
    return "\n".join(results), ", ".join(statuses)
