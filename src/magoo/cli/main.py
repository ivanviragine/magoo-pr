"""Magoo v2 CLI entry point."""

from __future__ import annotations

import typer

from magoo import __version__
from magoo.cli.ask import ask
from magoo.cli.check import check_app
from magoo.cli.explain import explain
from magoo.cli.manage import (
    cmd_close,
    cmd_discuss,
    cmd_note,
    cmd_post,
    cmd_report,
    cmd_resume,
    cmd_runs,
    cmd_setup,
    cmd_tools,
    recipe_app,
)
from magoo.cli.review import review_app
from magoo.cli.start import start
from magoo.cli.stats import stats
from magoo.cli.ui import ui

app = typer.Typer(
    name="magoo",
    help=(
        "Code review with independent challenges to proposed findings across AI tools and "
        "models, powered by Crossby."
    ),
    no_args_is_help=True,
    add_completion=True,
)

# Primary target verbs (`magoo local`, `magoo pr`, `magoo branch`, `magoo stash`).
app.add_typer(review_app, name="")
app.add_typer(check_app, name="check")
app.add_typer(recipe_app, name="recipe")
app.command("explain")(explain)
app.command("start")(start)
app.command("ask")(ask)
app.command("ui")(ui)
app.command("resume")(cmd_resume)
app.command("report")(cmd_report)
app.command("runs")(cmd_runs)
app.command("stats")(stats)
app.command("note")(cmd_note)
app.command("dismiss", help="Dismiss an open finding.")(cmd_close)
app.command("resolve", help="Mark a finding resolved by the author.")(cmd_close)
app.command("discuss")(cmd_discuss)
app.command("post")(cmd_post)
app.command("setup")(cmd_setup)
app.command("tools")(cmd_tools)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"magoo {__version__}")
        raise typer.Exit(0)


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug logging."),
) -> None:
    """Code review with independent challenges to proposed findings, powered by Crossby."""
    from magoo.logging_setup import configure

    configure(verbose=verbose)


def cli_main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    cli_main()
