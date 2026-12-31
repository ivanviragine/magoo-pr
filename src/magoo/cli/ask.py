"""Open a regular Claude or Codex session with Magoo context."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Annotated

import typer


def ask(
    question: Annotated[
        str | None, typer.Argument(help="First question. Omit to start idle.")
    ] = None,
    run: Annotated[
        list[str] | None, typer.Option("--run", "-r", help="Run number or last. Repeat to compare.")
    ] = None,
    pr: Annotated[str | None, typer.Option("--pr", help="PR number or URL.")] = None,
    local: Annotated[bool, typer.Option("--local", help="Focus on uncommitted changes.")] = False,
    staged: Annotated[bool, typer.Option("--staged", help="Focus on staged changes.")] = False,
    github: bool = typer.Option(
        True, "--github/--no-github", help="Include live PR discussion when relevant."
    ),
    tool: str = typer.Option("", help="Open claude or codex."),
    model: str = typer.Option("", help="Model for that tool."),
    effort: str = typer.Option("", help="Reasoning effort."),
    interactive: bool = typer.Option(False, "--interactive", "-i", hidden=True),
    page: Path | None = typer.Option(None, "--page", hidden=True),
    repo: Path = typer.Option(Path("."), "--repo-path", "-C"),
) -> None:
    """Open an interactive session in this checkout, optionally with review context."""
    from magoo import session, store
    from magoo.git.repo import get_repo_root

    if page:
        try:
            typer.echo(page.read_text(encoding="utf-8"))
        except OSError as exc:
            typer.echo("Ask session has ended.", err=True)
            raise typer.Exit(1) from exc
        return
    if sum((bool(run), pr is not None, local, staged)) > 1:
        raise typer.BadParameter("Choose only one of --run, --pr, --local or --staged.")
    try:
        folder = repo.resolve()
        root = get_repo_root(folder)
        if not run and pr is None and not local and not staged and store.run_ids(root):
            run = ["last"]
        fields = session.context(
            root,
            folder,
            runs=run or [],
            pr=pr or "",
            changes="local" if local else "staged" if staged else "",
        )
        if not github:
            fields["discussion"] = (
                "Use saved comments only. Do not query GitHub for discussion unless asked."
            )
        tool = tool or next((t for t in session.TOOLS if shutil.which(t)), "claude")
        argv = session.command(fields, tool=tool, model=model, effort=effort, question=question)
        result = subprocess.run(argv, cwd=folder, check=False)
    except (ValueError, RuntimeError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    raise typer.Exit(result.returncode)
