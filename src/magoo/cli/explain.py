"""``magoo explain`` — inspect the resolved recipe, seats, and rendered stage prompts."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from magoo.cli import options as opt
from magoo.ui.console import console


@opt.with_review_options
def explain(
    recipe: opt.RecipeOpt = None,
    stage: Annotated[
        str | None,
        typer.Option(
            "--stage",
            help=(
                "Print the rendered prompt for one stage: "
                "baseline, reviewer, claim-challenger, reconciler, final-challenger."
            ),
        ),
    ] = None,
    repo: opt.RepoOpt = Path("."),
    *,
    overrides: dict[str, Any],
) -> None:
    """Show effective resolved recipe, seats, reporting policy, and stage prompts."""
    from magoo.git.repo import GitError, get_repo_root
    from magoo.method import prompts
    from magoo.recipes.loader import ConfigError, resolve_run_config, trusted_tree_for_head

    try:
        repo_root = get_repo_root(repo.resolve())
    except GitError:
        repo_root = repo.resolve()

    try:
        tree = trusted_tree_for_head(repo_root)
        config = resolve_run_config(
            repo_root=repo_root,
            trusted_source=tree.source if tree else None,
            recipe_ref=recipe,
            overrides=overrides,
        )
    except ConfigError as exc:
        console.error(str(exc))
        raise typer.Exit(3) from exc

    if stage is not None:
        key = stage.strip().lower().replace("_", "-")
        rep = config.recipe.reporting
        if key == "baseline":
            console.raw(
                prompts.baseline_prompt(
                    diff_text="<target diff>",
                    target_label="<target>",
                    base_ref="<base>",
                )
            )
            raise typer.Exit(0)
        if key == "reviewer":
            first = config.recipe.reviewers[0]
            console.raw(
                prompts.reviewer_prompt(
                    seat_id=first.id,
                    lenses=first.resolved_lenses(),
                    lens_instructions=first.lens_instructions,
                    weighted=config.weight,
                    target_summary="<target>",
                    intent="<author intent>",
                    diff_text="<target diff>",
                    diff_file_path="<run>/target.diff",
                    worktree_path="<worktree>",
                    context_items=config.context,
                    instructions=config.instruction,
                    seat_instructions=first.instructions,
                    lens_catalog={
                        lens.id: (lens.heading, lens.instructions) for lens in config.library
                    },
                    related_snapshots=[
                        (r.display(), "<read-only snapshot>") for r in config.extra_repos
                    ],
                    omissions=[],
                    release_context=config.release_context,
                    search_commands=first.search_commands,
                )
            )
            raise typer.Exit(0)
        if key in {"claim-challenger", "challenger"}:
            console.raw(
                prompts.claim_challenger_prompt(
                    claims=[],
                    rigor=config.recipe.claim_challenger.rigor,
                    target_summary="<target>",
                    worktree_path="<worktree>",
                    reviewed_diff="<pinned diff>",
                    related_snapshots=[],
                    instructions=config.instruction,
                    search_commands=config.recipe.claim_challenger.search_commands,
                )
            )
            raise typer.Exit(0)
        if key in {"reconciler", "synthesizer"}:
            console.raw(
                prompts.reconcile_classify_prompt(
                    baseline_concerns=[],
                    baseline_enabled=config.recipe.baseline is not None,
                    confirmed=[],
                    dropped_in_challenge=[],
                    target_summary="<target>",
                    worktree_path="<worktree>",
                    release_context=config.release_context,
                    min_priority=rep.min_priority,
                    confidence_floor=rep.confidence,
                    max_findings=rep.max_findings,
                    verbosity=rep.verbosity,
                    instructions=config.instruction,
                    reviewed_diff="<pinned diff>",
                    search_commands=config.recipe.effective_reconciler().search_commands,
                )
            )
            raise typer.Exit(0)
        if key in {"final-challenger", "final-challenge"}:
            console.raw(
                prompts.final_challenge_prompt(
                    target_summary="<target>",
                    worktree_path="<worktree>",
                    reviewed_diff="<pinned diff>",
                    candidate_json="[]",
                    witnesses="<baseline and method artifacts>",
                    related_snapshots=[],
                    instructions=config.instruction,
                    search_commands=config.recipe.effective_final_challenger().search_commands,
                    files=None,
                )
            )
            raise typer.Exit(0)
        console.error(
            f"Unknown stage `{stage}`. Choose from: baseline, reviewer, "
            "claim-challenger, reconciler, final-challenger."
        )
        raise typer.Exit(3)

    console.rule(f"Effective configuration · recipe `{config.recipe_name}`")
    console.kv(
        "trusted source",
        (
            f"{config.audit.trusted_revision[:12]} · {config.audit.trusted_source}"
            if config.audit.trusted_revision
            else "(none; project config not read)"
        ),
    )
    console.kv("project config", config.audit.project_config or "(none)")
    for key, value in config.summary_rows():
        console.kv(key, value)
    timeout_description = f"{config.recipe.turn_timeout:g}s"
    if config.auto_turn_timeout:
        timeout_description += " baseline (scales with the target diff)"
    console.kv("turn timeout", timeout_description)
    console.kv("verbosity", config.recipe.reporting.verbosity)
    console.kv("delivery", config.post)
    console.kv("max comments", str(config.recipe.reporting.max_comments))
    console.kv("keep worktree", "yes" if config.keep_worktree else "no")
    if config.context:
        console.kv("context", f"{len(config.context)} source(s)")
    if config.extra_repos:
        console.kv("extra repos", ", ".join(r.display() for r in config.extra_repos))
    console.empty()
    console.rule("Review roles")

    def model_description(seat_id: str, model: str | None) -> str:
        source = config.audit.model_sources.get(seat_id)
        return f"{model} [{source}]" if source else str(model)

    if config.recipe.baseline is not None:
        b = config.recipe.baseline
        model = model_description("baseline", b.model)
        console.detail(f"blind baseline: {b.tool} / {model} ({b.effort or 'default'})")
    for rev in config.recipe.reviewers:
        model = model_description(rev.id, rev.model)
        console.detail(
            f"{rev.id:<12}: {rev.tool} / {model} ({rev.effort or 'default'}) "
            f"· lenses={','.join(rev.resolved_lenses())}"
        )
    ch = config.recipe.claim_challenger
    model = model_description("challenger", ch.model)
    console.detail(
        f"claim challenger: {ch.tool} / {model} ({ch.effort or 'default'}) · rigor={ch.rigor}"
    )
    reconciler = config.recipe.effective_reconciler()
    model = model_description("synthesizer", reconciler.model)
    console.detail(f"reconciler: {reconciler.tool} / {model} ({reconciler.effort or 'default'})")
    final = config.recipe.effective_final_challenger()
    model = model_description("final-challenge", final.model)
    console.detail(f"final challenger: {final.tool} / {model} ({final.effort or 'default'})")
    console.empty()
    console.hint("Inspect a rendered stage prompt with: magoo explain --stage reviewer")
