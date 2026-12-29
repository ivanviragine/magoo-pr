"""Launch the local Magoo review workspace."""

from __future__ import annotations

import signal
import webbrowser
from pathlib import Path
from threading import Event
from typing import Annotated
from urllib.parse import urlencode

import typer


def ui(
    repo: Annotated[
        Path, typer.Option("--repo-path", "-C", help="Git checkout for this workspace.")
    ] = Path("."),
    port: Annotated[
        int, typer.Option(min=0, max=65535, help="Loopback port (0 picks a free port).")
    ] = 0,
    pr: Annotated[str | None, typer.Option("--pr", help="Prefill a PR URL or number.")] = None,
    run: Annotated[int | None, typer.Option("--run", min=1, help="Read a saved report.")] = None,
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Print the URL without opening it.")
    ] = False,
) -> None:
    """Launch a local browser workspace for reviews, comments and recipes."""
    from magoo.git.repo import GitError, get_repo_root
    from magoo.targets.pr import GhError, normalize_pr_reference
    from magoo.ui.server import ReviewServer

    if pr is not None and run is not None:
        raise typer.BadParameter("Choose --run or --pr.")
    try:
        selection = (
            {"pr": normalize_pr_reference(pr)}
            if pr is not None
            else ({"run": str(run)} if run else {})
        )
        server = ReviewServer(get_repo_root(repo.resolve()), port)
    except (GitError, GhError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    stopped = Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    with server:
        try:
            url = server.url + ("&" + urlencode(selection) if selection else "")
            typer.echo(f"Magoo PR · {server.workspace.root.name}\n{url}")
            if not no_open:
                webbrowser.open(url)
            while not stopped.is_set():
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            server.workspace.close()
            signal.signal(signal.SIGTERM, previous)
