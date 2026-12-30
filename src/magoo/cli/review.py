"""Review target commands: ``magoo pr``, ``magoo local``, ``magoo branch``, ``magoo stash``."""

from __future__ import annotations

import contextlib
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from magoo.cli import options as opt
from magoo.ui.console import console

review_app = typer.Typer(help="Run a review.", no_args_is_help=True)


def _exit_error(
    message: str,
    *,
    code: int = 3,
    as_json: bool = False,
    cause: Exception | None = None,
    refresh: dict[str, Any] | None = None,
) -> NoReturn:
    console.error(message)
    if as_json:
        console.raw(
            json.dumps(
                {
                    "exit_code": code,
                    "outcome": "error",
                    **(refresh or {}),
                    "trustworthy": False,
                    "gate_passed": None,
                    "gate_reasons": [],
                    "classification_status": None,
                    "error": message,
                },
                indent=2,
            )
        )
    if cause is not None:
        raise typer.Exit(code) from cause
    raise typer.Exit(code)


def _refresh_fields(previous_id: str | None, plan: Any) -> dict[str, Any]:
    if not previous_id or previous_id == plan.plan_id:
        return {}
    return {
        "previous_plan_id": previous_id,
        "plan_id": plan.plan_id,
        "effective_preview": plan.dump(),
    }


def _run(
    *,
    repo: Path,
    resolve_target: Any,
    recipe: str | None,
    overrides: dict[str, Any],
    prior: str | None,
    plan_id: str | None,
    as_json: bool,
    include_launch_snapshot: bool = False,
) -> None:
    from magoo import store
    from magoo.engine import pipeline
    from magoo.engine.plan import PlanError, build_plan, describe_refresh, render_plan
    from magoo.findings.policy import EXIT_CLEAN
    from magoo.git.repo import GitError, get_repo_root
    from magoo.recipes.loader import ConfigError, resolve_run_config
    from magoo.report import post as post_mod
    from magoo.report.render import render_result, render_run_header
    from magoo.sandbox.related import SnapshotError
    from magoo.targets.pr import GhError

    with console.json_mode(as_json):
        try:
            repo_root = get_repo_root(repo.resolve())
        except (GitError, OSError) as exc:
            _exit_error(str(exc), as_json=as_json, cause=exc)

        # Preserve preview identity. JSON delivery requires an explicit option.
        requested_post = overrides.get("post")
        if as_json and plan_id is None:
            overrides.setdefault("post", "never")

        try:
            target = resolve_target(repo_root)
            config = resolve_run_config(
                repo_root=repo_root,
                trusted_source=target.trusted_source,
                cross_repository=target.cross_repository,
                include_launch_snapshot=include_launch_snapshot or plan_id is not None,
                recipe_ref=recipe,
                overrides=overrides,
            )
        except (ConfigError, GitError, GhError) as exc:
            _exit_error(str(exc), as_json=as_json, cause=exc)

        if target.is_empty() and prior is None:
            if as_json:
                console.raw(
                    json.dumps(
                        {
                            "exit_code": 0,
                            "outcome": "empty_target",
                            "trustworthy": True,
                            "gate_passed": None,
                            "gate_reasons": [],
                            "classification_status": None,
                            "counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
                            "findings": [],
                            "target": {
                                "kind": target.kind,
                                "label": target.label,
                                "base": target.base,
                                "files_changed": len(target.files),
                            },
                        },
                        indent=2,
                    )
                )
            else:
                console.warn(f"Nothing to review in {target.label}.")
            raise typer.Exit(EXIT_CLEAN)

        if target.omissions:
            console.warn(
                f"{len(target.omissions)} untracked input(s) were omitted from the sandbox; "
                "context.md and target.diff list them."
            )

        try:
            plan, inputs = build_plan(
                repo_root=repo_root,
                target=target,
                config=config,
                prior=prior,
            )
        except PlanError as exc:
            _exit_error(str(exc), as_json=as_json, cause=exc)

        if plan_id is not None and plan_id != plan.plan_id:
            previous = store.previous_preview(repo_root, plan_id)
            console.warn(describe_refresh(plan_id, previous, plan))

        if plan.refusals:
            if not as_json:
                console.untrusted(render_plan(plan))
            _exit_error(
                "Plan refused: " + "; ".join(plan.refusals),
                code=2,
                as_json=as_json,
                refresh=_refresh_fields(plan_id, plan),
            )

        if not as_json:
            render_run_header(plan, target, config)

        cancel = threading.Event()

        def _on_signal(_sig: int, _frame: Any) -> None:
            cancel.set()

        prev_sigint = signal.signal(signal.SIGINT, _on_signal)
        prev_sigterm = signal.signal(signal.SIGTERM, _on_signal)
        try:
            run_folder = pipeline.prepare_run(
                repo_root=repo_root,
                target=target,
                config=config,
                plan=plan,
                inputs=inputs,
            )
            console.step(
                f"Run #{run_folder.id} · reviewing {target.label} with recipe `{plan.recipe}`"
            )
            console.detail(f"artifacts: {run_folder.path}")
            progress_lock = threading.Lock()

            def _progress(message: str) -> None:
                with progress_lock:
                    console.detail(message)

            result = pipeline.execute_run(
                run_folder,
                cancel=cancel,
                target=target,
                config=config,
                on_progress=_progress,
            )
        except (SnapshotError, GitError, OSError, RuntimeError) as exc:
            _exit_error(
                str(exc), as_json=as_json, cause=exc, refresh=_refresh_fields(plan_id, plan)
            )
        finally:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

        mode = config.post if not as_json or requested_post else "never"
        with contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext():
            delivery_exit, delivery = _handle_delivery(
                result, repo_root=repo_root, post_mode=mode, post_mod=post_mod
            )
        if as_json:
            console.raw(_as_json(result, delivery=delivery, previous_plan_id=plan_id))
        else:
            render_result(result)
        raise typer.Exit(result.exit_code if delivery_exit is None else delivery_exit)


def _handle_delivery(
    result: Any, *, repo_root: Path, post_mode: str, post_mod: Any
) -> tuple[int | None, dict[str, Any]]:
    skipped = {"mode": post_mode, "status": "skipped", "posted": False, "items": 0}
    if post_mode == "never" or not result.trustworthy or result.outcome is None:
        return None, skipped
    open_findings = [f for f in result.outcome.findings if f.status == "open"]
    if not open_findings:
        return None, {**skipped, "status": "no_comments"}
    if post_mode == "draft":
        if any(f.priority in post_mod.DEFAULT_DRAFT_PRIORITIES for f in open_findings):
            console.hint(f"Walk or post drafted comments later: magoo post {result.run_id} --walk")
        elif any(f.priority == "P2" for f in open_findings):
            console.hint(
                "No P0/P1 drafts created; include P2 findings with: "
                f"magoo post {result.run_id} --include-p2 --walk"
            )
        return None, {**skipped, "status": "draft"}
    from magoo import store
    from magoo.engine.pipeline import apply_finding_revision, run_dig, run_discuss
    from magoo.findings.policy import EXIT_DELIVERY_FAILED

    run_folder = store.RunFolder(repo_root, result.run_id)
    revised_exit_code: int | None = None

    def _apply_revision(fid: str, did: str) -> dict[str, Any]:
        nonlocal revised_exit_code
        rev = apply_finding_revision(run_folder, fid, discussion_id=did)
        if isinstance(rev.get("exit_code"), int) and not isinstance(rev.get("exit_code"), bool):
            from magoo.engine.receipts import RunReceipts
            from magoo.findings.evidence import load_completed_outcome

            refreshed = load_completed_outcome(run_folder)
            result.receipts = RunReceipts.model_validate(store.read_json(run_folder.receipts))
            revised_exit_code = result.exit_code = rev["exit_code"]
            result.outcome = refreshed
        return rev

    try:
        res = post_mod.execute_post(
            run_folder,
            repo_root=repo_root,
            walk_interactive=(post_mode == "walk"),
            auto=(post_mode == "auto"),
            dig_fn=lambda fid: run_dig(run_folder, fid),
            discuss_fn=lambda fid, q, draft: run_discuss(
                run_folder, fid, question=q, current_draft=draft
            ),
            apply_revision_fn=_apply_revision,
        )
    except post_mod.PostServiceError as exc:
        res = {"status": exc.status, "error": str(exc), "items": exc.sent, "posted": bool(exc.sent)}
    except (store.StoreError, OSError) as exc:
        res = {"status": "failed", "error": str(exc)}

    delivery = {**skipped, **res}
    try:
        run_folder.update_state(
            delivery={
                "items": delivery["items"],
                "at": store.now(),
                "mode": post_mode,
                "status": res["status"],
                "error": res.get("error"),
                "message": res.get("message"),
                "audit_error": res.get("audit_error"),
            }
        )
    except (OSError, store.StoreError) as exc:
        console.error(f"Could not save the delivery outcome: {exc}")

    if res["status"] in {"failed", "unconfirmed"}:
        console.error(str(res["error"]))
        if post_mode == "auto":
            return EXIT_DELIVERY_FAILED, delivery
    elif res.get("posted"):
        console.success(f"Posted {res['items']} review item(s) to {res['pr']}.")
    elif res.get("needs_confirmation"):
        console.warn(f"Non-interactive post refused; run: {res['confirm_command']}")
    elif res.get("message"):
        console.info(str(res["message"]))
    return revised_exit_code, delivery


def _as_json(
    result: Any, *, delivery: dict[str, Any] | None = None, previous_plan_id: str | None = None
) -> str:
    checkpoint = result.checkpoint if not result.trustworthy else None
    outcome = result.outcome if result.trustworthy else (checkpoint.outcome if checkpoint else None)
    partial = (
        {
            "failed_phase": result.receipts.failed_phase,
            "saved_phase": checkpoint.phase if checkpoint else None,
            "unclassified": [row.model_dump(mode="json") for row in checkpoint.unclassified]
            if checkpoint
            else [],
        }
        if not result.trustworthy
        else {}
    )
    return json.dumps(
        {
            "run": result.run_id,
            "exit_code": result.exit_code,
            **({"delivery": delivery} if delivery is not None else {}),
            "trustworthy": result.trustworthy,
            "gate_passed": result.receipts.overall_passed,
            "gate_reasons": result.receipts.reasons,
            "firewall_status": result.receipts.firewall_status,
            "firewall_intact": result.receipts.firewall_status == "confirmed"
            if result.receipts.firewall_status in {"confirmed", "failed"}
            else None,
            **partial,
            "classification_status": outcome.status if outcome and result.trustworthy else None,
            "classification_errors": [],
            "raw_findings_count": len(outcome.raw_findings) if outcome else 0,
            "launch": None,
            "omissions": [
                {"path": str(item.relative_path), "reason": item.reason}
                for item in (result.target.omissions if result.target else [])
            ],
            "trusted_configuration": result.config.audit.model_dump(mode="json")
            if result.config
            else {},
            "related_repositories": result.plan.related_repositories,
            "recipe": result.plan.recipe,
            "seats": [seat.model_dump(mode="json") for seat in result.plan.seats],
            "plan_id": result.plan.plan_id,
            **_refresh_fields(previous_plan_id, result.plan),
            "prior": result.plan.prior,
            "receipts": result.receipts.model_dump(mode="json"),
            "target": result.plan.target.model_dump(mode="json"),
            "counts": outcome.counts() if outcome else {},
            "held_count": len(outcome.held_back) if outcome else 0,
            "held_blockers": outcome.held_blockers if outcome else 0,
            "status": outcome.status if outcome and result.trustworthy else "incomplete",
            "findings": [{**f.model_dump(mode="json"), "body": f.body} for f in outcome.findings]
            if outcome
            else [],
            "held_back": [h.model_dump(mode="json") for h in outcome.held_back] if outcome else [],
            "release_checks": outcome.release_checks if outcome else [],
            "disagreements": [d.model_dump(mode="json") for d in outcome.disagreements]
            if outcome
            else [],
            "run_dir": str(result.run_dir),
            "scratchpad": str(result.run_dir),
            "html": str(
                result.run_dir / ("report.html" if result.trustworthy else "report-incomplete.html")
            ),
        },
        indent=2,
        ensure_ascii=False,
    )


@review_app.command("branch")
@opt.with_review_options
def review_branch(
    branch: Annotated[str, typer.Argument(help="Branch (or commit-ish) to review.")],
    base: Annotated[
        str | None, typer.Option("--base", "-b", help="Ref to measure against. Auto-detected.")
    ] = None,
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    plan_id: opt.PlanId = None,
    as_json: opt.Json = False,
) -> None:
    """Review what a branch adds on top of its base."""
    from magoo.targets import branch as branch_target

    _run(
        repo=repo,
        resolve_target=lambda root: branch_target.resolve(root, branch, base),
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        plan_id=plan_id,
        as_json=as_json,
    )


@review_app.command("pr")
@opt.with_review_options
def review_pr(
    number: opt.PullRequestRef,
    base: Annotated[
        str | None,
        typer.Option("--base", "-b", help="Compare against this ref instead of the PR's base."),
    ] = None,
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    plan_id: opt.PlanId = None,
    as_json: opt.Json = False,
) -> None:
    """Review a GitHub pull request."""
    from magoo.targets import pr as pr_target

    _run(
        repo=repo,
        resolve_target=lambda root: pr_target.resolve(root, number, base),
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        plan_id=plan_id,
        as_json=as_json,
    )


@review_app.command("local")
@opt.with_review_options
def review_local(
    staged: Annotated[bool, typer.Option("--staged", help="Review only staged changes.")] = False,
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    plan_id: opt.PlanId = None,
    as_json: opt.Json = False,
) -> None:
    """Review uncommitted work. Your working tree is never modified."""
    from magoo.targets import local as local_target

    _run(
        repo=repo,
        resolve_target=lambda root: local_target.resolve(root, staged_only=staged),
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        plan_id=plan_id,
        as_json=as_json,
    )


@review_app.command("stash")
@opt.with_review_options
def review_stash(
    ref: Annotated[str, typer.Argument(help="Stash ref, e.g. stash@{0} or 0.")] = "stash@{0}",
    repo: opt.RepoOpt = Path("."),
    recipe: opt.RecipeOpt = None,
    *,
    overrides: dict[str, Any],
    prior: opt.Prior = None,
    plan_id: opt.PlanId = None,
    as_json: opt.Json = False,
) -> None:
    """Review a stash entry without disturbing the stash list."""
    from magoo.targets import stash as stash_target

    _run(
        repo=repo,
        resolve_target=lambda root: stash_target.resolve(root, ref),
        recipe=recipe,
        overrides=overrides,
        prior=prior,
        plan_id=plan_id,
        as_json=as_json,
    )
