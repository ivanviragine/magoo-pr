"""``magoo check`` — preflight and preview the exact review plan without invoking models."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Annotated, Any

import typer

from magoo.cli import options as opt
from magoo.ui.console import console

check_app = typer.Typer(
    help="Preview a review plan (seats, companies, restrictions, plan ID). Starts no agent.",
    no_args_is_help=True,
)


def _build_run_command(
    cmd_parts: list[str],
    *,
    repo: Path,
    recipe: str | None,
    overrides: dict[str, Any],
    prior: int | None,
    plan_id: str,
) -> str:
    """Reconstruct the exact ``magoo`` invocation that reproduces ``plan_id``."""
    parts = ["magoo", *cmd_parts]
    if repo != Path("."):
        parts += ["-C", str(repo)]
    if recipe:
        parts += ["-r", recipe]
    parts.extend(opt.replay_review_options(overrides))
    if prior is not None:
        parts += ["--prior", str(prior)]
    parts += ["--plan", plan_id]
    return shlex.join(parts)


def _check_target(
    *,
    repo: Path,
    resolve_target: Any,
    cmd_parts: list[str],
    recipe: str | None,
    overrides: dict[str, Any],
    prior: str | None,
    as_json: bool,
) -> None:
    from magoo import store
    from magoo.engine.plan import PlanError, build_plan, render_plan
    from magoo.git.repo import GitError, get_repo_root
    from magoo.recipes.loader import ConfigError, resolve_run_config
    from magoo.targets.pr import GhError

    with console.json_mode(as_json):
        try:
            repo_root = get_repo_root(repo.resolve())
            target = resolve_target(repo_root)
            config = resolve_run_config(
                repo_root=repo_root,
                trusted_source=target.trusted_source,
                cross_repository=target.cross_repository,
                include_launch_snapshot=True,
                recipe_ref=recipe,
                overrides=overrides,
            )
            plan, _inputs = build_plan(
                repo_root=repo_root,
                target=target,
                config=config,
                prior=prior,
            )
        except (ConfigError, PlanError, GitError, GhError, OSError) as exc:
            console.error(str(exc))
            if as_json:
                console.raw(json.dumps({"error": str(exc)}, indent=2))
            raise typer.Exit(3) from exc

        run_command = _build_run_command(
            cmd_parts,
            repo=repo,
            recipe=recipe,
            overrides=overrides,
            prior=plan.prior,
            plan_id=plan.plan_id,
        )

        data = plan.dump()
        if plan.capacity_options:
            data["capacity_options"] = plan.capacity_options
        data["run_command"] = run_command

        if plan.refusals:
            if as_json:
                console.raw(json.dumps(data, indent=2))
            else:
                console.untrusted(render_plan(plan))
            raise typer.Exit(2)

        store.record_shown(repo_root, plan.plan_id, plan.dump())
        if as_json:
            console.raw(json.dumps(data, indent=2))
        else:
            if target.is_empty() and prior is None:
                console.warn(f"Nothing to review in {target.label}. The plan below has no changes.")
                console.empty()
            console.untrusted(render_plan(plan))
            console.empty()
            console.hint(f"To run with these options: {run_command}")


@check_app.command("local")
@opt.with_review_options
def check_local(
    staged: Annotated[bool, typer.Option("--staged", help="Staged changes only.")] = False,
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    as_json: opt.Json = False,
) -> None:
    """Preview plan for uncommitted local changes."""
    from magoo.targets import local as local_target

    parts = ["local", *(["--staged"] if staged else [])]
    _check_target(
        repo=repo,
        resolve_target=lambda root: local_target.resolve(root, staged_only=staged),
        cmd_parts=parts,
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        as_json=as_json,
    )


@check_app.command("pr")
@opt.with_review_options
def check_pr(
    number: opt.PullRequestRef,
    base: Annotated[str | None, typer.Option("--base", "-b")] = None,
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    as_json: opt.Json = False,
) -> None:
    """Preview plan for a GitHub pull request."""
    from magoo.targets import pr as pr_target

    parts = ["pr", str(number), *(["--base", base] if base else [])]
    _check_target(
        repo=repo,
        resolve_target=lambda root: pr_target.resolve(root, number, base),
        cmd_parts=parts,
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        as_json=as_json,
    )


@check_app.command("branch")
@opt.with_review_options
def check_branch(
    branch: Annotated[str, typer.Argument(help="Branch or commit-ish.")],
    base: Annotated[str | None, typer.Option("--base", "-b")] = None,
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    as_json: opt.Json = False,
) -> None:
    """Preview plan for a branch against its base."""
    from magoo.targets import branch as branch_target

    parts = ["branch", branch, *(["--base", base] if base else [])]
    _check_target(
        repo=repo,
        resolve_target=lambda root: branch_target.resolve(root, branch, base),
        cmd_parts=parts,
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        as_json=as_json,
    )


@check_app.command("stash")
@opt.with_review_options
def check_stash(
    ref: Annotated[str, typer.Argument(help="Stash ref.")] = "stash@{0}",
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    as_json: opt.Json = False,
) -> None:
    """Preview plan for a stash entry."""
    from magoo.targets import stash as stash_target

    _check_target(
        repo=repo,
        resolve_target=lambda root: stash_target.resolve(root, ref),
        cmd_parts=["stash", ref],
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        as_json=as_json,
    )
