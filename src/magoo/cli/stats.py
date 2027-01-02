"""Cross-project review usage report."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Annotated

import typer
from crossby import api
from rich.table import Table
from rich.text import Text

from magoo.ui.console import console
from magoo.usage import review_usage


def _boundary(value: str | None, option: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.combine(date.fromisoformat(value), time.min, tzinfo=UTC)
    except ValueError as exc:
        raise typer.BadParameter("Use YYYY-MM-DD.", param_hint=option) from exc


def stats(
    project: Annotated[Path | None, typer.Option(help="Filter to a project or worktree.")] = None,
    since: Annotated[str | None, typer.Option(help="First UTC start date to include.")] = None,
    until: Annotated[str | None, typer.Option(help="First UTC start date to exclude.")] = None,
    insights: Annotated[
        bool, typer.Option("--insights", help="Price eligible calls from shared Crossby history.")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print a usage JSON document.")] = False,
) -> None:
    """Summarize recorded usage across Magoo projects."""
    start, end = _boundary(since, "--since"), _boundary(until, "--until")
    if start is not None and end is not None and start >= end:
        raise typer.BadParameter("--since must precede --until.")
    if insights:
        _insights(project, start, end, as_json)
        return
    gaps = {"skipped_journals": 0, "skipped_records": 0, "finish_time_fallbacks": 0}
    groups = review_usage(project=project, since=start, until=end, gaps=gaps)
    if as_json:
        console.raw(
            json.dumps(
                {
                    "schema_version": 1,
                    **({"gaps": gaps} if any(gaps.values()) else {}),
                    "groups": [asdict(g) for g in groups],
                }
            )
        )
        return
    for name, count in gaps.items():
        if count:
            console.detail(f"{name.replace('_', ' ')} · {count}")
    if not groups:
        console.detail("No recorded review attempts match.")
        return
    table = Table(title="Review usage")
    for label in (
        "Project",
        "Tool / model / effort",
        "Role",
        "Attempts",
        "Seconds",
        "Input tokens",
        "Output tokens",
        "Total tokens",
        "Provider USD",
    ):
        table.add_column(label)
    for group in groups:
        table.add_row(
            Text(group.project),
            Text(f"{group.tool} / {group.model or '—'} / {group.effort or '—'}"),
            Text(group.role or "—"),
            str(group.attempts),
            _reported(
                round(group.seconds, 1) if "duration_seconds" in group.reported_attempts else None,
                group.reported_attempts.get("duration_seconds", 0),
            ),
            _reported(group.totals["input_tokens"], group.reported_attempts.get("input_tokens", 0)),
            _reported(
                group.totals["output_tokens"], group.reported_attempts.get("output_tokens", 0)
            ),
            _reported(group.totals["total_tokens"], group.reported_attempts.get("total_tokens", 0)),
            _reported(
                group.totals["reported_cost_usd"],
                group.reported_attempts.get("reported_cost_usd", 0),
            ),
        )
    console.out.print(table)
    console.detail("Parentheses show the number of attempts that reported each metric.")


def _reported(value: int | float | None, count: int) -> str:
    return "—" if value is None else f"{value:,} ({count})"


def _insights(
    project: Path | None, start: datetime | None, end: datetime | None, as_json: bool
) -> None:
    try:
        data = api.usage_insights(app="magoo", project=project, since=start, until=end)
    except (api.UsageHistoryError, OSError, ValueError) as exc:
        raise typer.BadParameter(f"Cannot read Magoo history or pricing. {exc}") from exc
    if as_json:
        console.raw(json.dumps(data))
        return
    if data["skipped_records"]:
        console.detail(f"{data['skipped_records']} unreadable history records skipped.")
    if not data["groups"]:
        console.detail("No matching Magoo attempts in Crossby history.")
        return
    labels = {
        "provider": "Provider",
        "calculated_public": "Calculated · public plan",
        "calculated_manual": "Calculated · manual fee",
        "calculated_history": "Calculated · history",
        "calculated_api": "Calculated · API equivalent",
        "calculated_manual_api": "Calculated · custom API equivalent",
    }
    for group in data["groups"]:
        console.out.print(Text(f"{group['key']} · {group['attempts']} calls", style="bold"))
        percentages = group["coverage"]["percentages"]
        console.out.print(Text("  " + " · ".join(f"{k} {n:.1f}%" for k, n in percentages.items())))
        for name, amount in group["cost_sources"].items():
            console.out.print(Text(f"  [{labels.get(name, name)}] USD {amount}"))
        for reason, count in group["gaps"].items():
            console.out.print(Text(f"  {count} {reason.replace('_', ' ')}"))
    console.detail(
        "Estimates stay outside review receipts. API equivalents use standard token rates."
    )
