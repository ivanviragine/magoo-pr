"""Terminal interface for Ask Magoo."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from threading import Event
from typing import Annotated

import typer


def ask(
    question: Annotated[str | None, typer.Argument(help="Ask once, or omit to chat.")] = None,
    run: Annotated[
        list[str] | None,
        typer.Option("--run", "-r", help="Run number or last. Repeat to compare up to three."),
    ] = None,
    pr: Annotated[
        str | None, typer.Option("--pr", help="Lightweight review of a PR number or URL.")
    ] = None,
    local: Annotated[
        bool, typer.Option("--local", help="Review uncommitted changes including untracked files.")
    ] = False,
    staged: Annotated[bool, typer.Option("--staged", help="Review only the staged diff.")] = False,
    github: bool = typer.Option(
        True,
        "--github/--no-github",
        help="Include live GitHub discussion for PR runs and follow-ups.",
    ),
    tool: str = typer.Option("", help="Installed AI tool for the conversation."),
    model: str = typer.Option("", help="Model for that tool."),
    effort: str = typer.Option("", help="Reasoning effort."),
    interactive: bool = typer.Option(
        False, "--interactive", "-i", help="Continue after the answer."
    ),
    repo: Path = typer.Option(Path("."), "--repo-path", "-C"),
) -> None:
    """Discuss saved runs (default last) or get a single-agent, diff-only skill review."""
    from crossby import api
    from pydantic import ValidationError

    from magoo import store
    from magoo.ask import HISTORY, Exchange, Mode, Turn, answer
    from magoo.engine import catalog
    from magoo.git.repo import get_repo_root

    if sum((bool(run), pr is not None, local, staged)) > 1:
        raise typer.BadParameter("Choose only one of --run, --pr, --local or --staged.")
    if run and len(run) > 3:
        raise typer.BadParameter("Compare at most three runs.")
    try:
        root = get_repo_root(repo.resolve())
        mode: Mode = (
            "pr" if pr is not None else "local" if local else "staged" if staged else "runs"
        )
        ids = [store.find_run(root, ref).id for ref in run or ["last"]] if mode == "runs" else []
        if not tool:
            choices = [t["id"] for t in catalog.installed_tools()]
            if not choices:
                raise ValueError("No AI tool installed. Check magoo tools.")
            tool = choices[0]
            if len(choices) > 1:
                options = ", ".join(choices)
                if not sys.stdin.isatty():
                    raise ValueError(f"Choose --tool from {options}.")
                tool = typer.prompt(f"AI tool ({options})", default=tool)
        topic = ", ".join(f"Run {n}" for n in ids) or f"Lightweight review · {pr or mode} diff"
        typer.echo(f"Ask Magoo · {tool} · {topic}", err=True)
        history: list[Exchange] = []
        scope = ""
        chat = interactive or (question is None and mode == "runs")
        if not question and mode != "runs":
            question = "Review this diff and prioritize the findings."
        while True:
            if question is None:
                try:
                    question = input("You (/exit to quit)> ").strip()
                except EOFError:
                    return
                if question in {"/exit", "/quit"}:
                    return
                if not question:
                    question = None
                    continue
            turn = Turn(
                tool=tool,
                model=model,
                effort=effort,
                mode=mode,
                runs=ids,
                github=github,
                target=pr or "",
                history=history,
                scope=scope,
                question=question,
            )
            cancel = Event()
            try:
                reply = answer(root, turn, cancel)
            except KeyboardInterrupt:
                cancel.set()
                raise
            for source in reply.sources:
                typer.echo(f"GitHub · {source}", err=True)
            typer.echo(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", reply.answer))
            if not chat:
                return
            history = [*history, Exchange(question=question, answer=reply.answer)][-HISTORY:]
            scope = reply.scope
            question = None
    except ValidationError as exc:
        typer.echo(exc.errors(include_input=False)[0]["msg"], err=True)
        raise typer.Exit(1) from exc
    except (ValueError, RuntimeError, OSError, api.WorkspaceError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
