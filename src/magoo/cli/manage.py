"""Lifecycle & management commands: resume, report, runs, note, dismiss, post, recipe, setup."""

from __future__ import annotations

import contextlib
import json
import shlex
import webbrowser
from importlib import resources
from pathlib import Path
from typing import Annotated, Any

import typer

from magoo.cli import options as opt
from magoo.ui.console import console

recipe_app = typer.Typer(help="Manage review recipes.", no_args_is_help=True)

_PROJECT_SKILL_ROOTS: dict[str, Path] = {
    "claude": Path(".claude/skills"),
    "codex": Path(".agents/skills"),
    "antigravity": Path(".agents/skills"),
    "cursor": Path(".cursor/skills"),
    "grok": Path(".grok/skills"),
    "copilot": Path(".github/skills"),
}

_GLOBAL_SKILL_ROOTS: dict[str, Path] = {
    "claude": Path(".claude/skills"),
    "codex": Path(".agents/skills"),
    "antigravity": Path(".gemini/antigravity-cli/skills"),
    "cursor": Path(".cursor/skills"),
    "grok": Path(".grok/skills"),
    "copilot": Path(".copilot/skills"),
}

_BUNDLED_SKILLS: tuple[tuple[str, str], ...] = (
    ("magoo", "SKILL.md"),
    ("magoo-ask", "magoo-ask/SKILL.md"),
    ("magoo-recipe", "magoo-recipe/SKILL.md"),
)


def _repo_root(repo: Path) -> Path:
    from magoo.git.repo import GitError, get_repo_root

    try:
        return get_repo_root(repo.resolve())
    except GitError:
        return repo.resolve()


def _linked_runs(root: Path, as_json: bool) -> None:
    from magoo import archive, store
    from magoo.engine.plan import Plan
    from magoo.findings.evidence import FindingError, load_completed_outcome, load_outcome
    from magoo.report import post

    rows = []
    for run in archive.associated(root):
        try:
            state = run.read_state()
            if state.get("status") != "done":
                continue
            pending = False
            plan = Plan.model_validate(store.read_json(run.plan))
            if plan.requires_full_phases:
                load_completed_outcome(run)
            else:
                load_outcome(run)
            if (
                plan.post == "draft"
                and plan.target.kind == "pr"
                and not run.posts.exists()
                and not state.get("delivery")
            ):
                pending = bool(post.load_draft_review(run)[1])
            rows.append(
                {
                    "run": run.id,
                    "store": archive.key_for(run),
                    "status": "draft" if pending else "done",
                }
            )
        except (
            FindingError,
            RuntimeError,
            OSError,
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
        ):
            continue
    rows.sort(key=lambda item: (str(item["store"]), int(str(item["run"]))))
    if as_json:
        console.raw(json.dumps({"runs": rows}))
        return
    if not rows:
        console.info("No linked reviews.")
    for row in rows:
        console.info(f"{row['status']} · magoo report {row['run']} --store {row['store']}")


def cmd_runs(
    worktrees: Annotated[
        bool, typer.Option("--worktrees", help="Index completed reports across linked worktrees.")
    ] = False,
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
) -> None:
    """List checkout history. With --worktrees, return a separate store/run/status index."""
    from magoo import store
    from magoo.findings.evidence import FindingError, load_outcome

    root = _repo_root(repo)
    if worktrees:
        _linked_runs(root, as_json)
        return
    rows = []
    for run_id in store.run_ids(root):
        folder = store.RunFolder(root, run_id)
        state = store.listed_run_state(folder)
        counts: dict[str, int] = {}
        with contextlib.suppress(FindingError):
            counts = load_outcome(folder).counts()
        row = {
            "run": run_id,
            "status": state.get("status", "unknown"),
            "recipe": state.get("recipe", ""),
            "target": state.get("target", ""),
            "started": state.get("started", ""),
            "counts": counts,
            "run_dir": str(folder.path),
        }
        if resume_command := state.get("resume_command"):
            row["resume_command"] = resume_command
        rows.append(row)
    if as_json:
        console.raw(json.dumps({"runs": rows}, indent=2))
        return
    if not rows:
        console.info("No runs recorded for this repository yet.")
        return
    console.rule(f"Magoo runs · {root.name}")
    for row in rows:
        c = row["counts"]
        c_str = " · ".join(f"{p}:{c[p]}" for p in ("P0", "P1", "P2", "P3") if c.get(p)) if c else ""
        console.info(
            f"#{row['run']} [{row['status']}] {row['recipe']} · {row['target']}"
            + (f" ({c_str})" if c_str else "")
        )
        if command := row.get("resume_command"):
            console.hint(f"Resume with: {command}")


def cmd_report(
    run_ref: Annotated[str, typer.Argument(help="Run number or `last`.")] = "last",
    store_id: Annotated[str | None, typer.Option("--store", help="Linked report store.")] = None,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open report.html in the default browser.")
    ] = False,
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
    insights: Annotated[
        bool, typer.Option("--insights", help="Explain costs and finding changes.")
    ] = False,
    usage_summary: Annotated[
        bool, typer.Option("--usage-summary", help="Include review and follow-up usage.")
    ] = False,
    usage_members: Annotated[
        bool, typer.Option("--usage-members", help="Include local attempt IDs and amounts.")
    ] = False,
) -> None:
    """Print the report for a past run."""
    if (usage_summary or usage_members) and not as_json:
        raise typer.BadParameter("Usage projections require --json.")
    from magoo import store
    from magoo.engine.plan import Plan
    from magoo.engine.receipts import RunReceipts
    from magoo.findings.evidence import FindingError, load_completed_outcome, load_outcome
    from magoo.report import html as html_report
    from magoo.report.browser import render_html
    from magoo.report.render import render_outcome, render_receipt_summary

    root = _repo_root(repo)
    plan: Plan | None = None
    receipts: RunReceipts | None = None
    try:
        if store_id is None:
            folder = store.find_run(root, run_ref)
        else:
            from magoo import archive

            folder = archive.find(root, store_id, run_ref)
            if open_browser or folder.read_state().get("status") != "done":
                raise store.StoreError("Linked reports are read-only. Choose a finished run.")
    except store.StoreError as exc:
        console.error(str(exc))
        raise typer.Exit(1) from exc

    try:
        plan = Plan.model_validate(store.read_json(folder.plan))
        receipts = RunReceipts.model_validate(store.read_json(folder.receipts))
        outcome = (
            load_completed_outcome(folder) if plan.requires_full_phases else load_outcome(folder)
        )
        if open_browser and not as_json and folder.read_state().get("status") != "done":
            raise FindingError(f"Run {folder.id} did not complete.")
    except (store.StoreError, FindingError, ValueError) as exc:
        state: dict[str, object] = {}
        with contextlib.suppress(store.StoreError):
            state = store.listed_run_state(folder)
        if (open_browser or as_json) and plan is not None:
            # Keep diagnostics separate from the artifacts written by a running review.
            diagnostic = folder.path / "report-incomplete.html"
            with contextlib.suppress(OSError):
                diagnostic.write_text(
                    render_html(
                        folder,
                        plan,
                        receipts,
                        None,
                        run_state=state,
                        incomplete_reason=str(exc),
                    ),
                    encoding="utf-8",
                )
                if open_browser and not as_json:
                    webbrowser.open(diagnostic.as_uri())
                    console.info(f"Opened {diagnostic}")
        if plan and receipts and state.get("status") in {"failed", "partial", "stopped"}:
            from magoo.cli.review import _as_json
            from magoo.engine.pipeline import SessionResult
            from magoo.findings.policy import EXIT_GATE_FAILED, EXIT_HARNESS_ERROR
            from magoo.report.render import render_result

            receipts.overall_passed = False
            if not receipts.reasons:
                receipts.reasons = [str(state.get("reason") or exc)]
            code = (
                EXIT_HARNESS_ERROR
                if state.get("exit_code") == EXIT_HARNESS_ERROR
                else EXIT_GATE_FAILED
            )
            result = SessionResult(folder.id, code, folder.path, plan, receipts)
            if as_json:
                console.raw(_as_json(result))
            elif not open_browser:
                render_result(result)
            raise typer.Exit(code) from exc
        if state.get("status") == "running":
            console.info(f"Run {folder.id} is still running. Its report is saved when it finishes.")
            console.hint("Follow its progress with `magoo runs` or `magoo ui`.")
        else:
            console.error(str(exc))
        raise typer.Exit(1) from exc

    if insights and open_browser and not as_json:
        html_report.write_reports(folder, plan, receipts, outcome)
    if usage_summary or usage_members or insights:
        from magoo.review_usage import evidence

        data = html_report.build_report_data(folder, plan, receipts, outcome)
        data.update(evidence(folder, data, members=usage_members))
    elif store_id is not None:
        data = html_report.build_report_data(folder, plan, receipts, outcome)
    else:
        data = html_report.write_reports(folder, plan, receipts, outcome)
    if as_json:
        console.raw(json.dumps(data, indent=2, ensure_ascii=False))
        return
    if insights:
        from magoo.review_usage import insight_lines, lines

        for line in lines(data) + insight_lines(data["insights_v1"]):
            console.info(line)
    render_receipt_summary(receipts)
    render_outcome(outcome, run_id=folder.id, run_dir=str(folder.path))
    if open_browser:
        webbrowser.open(folder.report_html.as_uri())
        console.info(f"Opened {folder.report_html}")


def cmd_resume(
    run_ref: Annotated[
        str, typer.Argument(help="Stopped or partial run number, or `last`.")
    ] = "last",
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
) -> None:
    """Resume a stopped, failed, or partial run, reusing completed stages."""
    from magoo import store
    from magoo.cli.review import _as_json
    from magoo.engine import pipeline
    from magoo.git.repo import GitError
    from magoo.report.render import render_result

    root = _repo_root(repo)
    with console.json_mode(as_json):
        try:
            folder = store.find_run(root, run_ref)
        except store.StoreError as exc:
            console.error(str(exc))
            raise typer.Exit(1) from exc

        if folder.read_state().get("status") != "done":
            console.step(f"Resuming run #{folder.id} (reusing completed stages from events.jsonl)")
        import threading

        progress_lock = threading.Lock()

        def _progress(message: str) -> None:
            with progress_lock:
                console.detail(message)

        try:
            result = pipeline.execute_run(folder, resume=True, on_progress=_progress)
        except (GitError, OSError, RuntimeError) as exc:
            from magoo.cli.review import _exit_error

            _exit_error(str(exc), as_json=as_json, cause=exc)
        if as_json:
            console.raw(_as_json(result))
        else:
            render_result(result)
        raise typer.Exit(result.exit_code)


def cmd_note(
    finding_id: Annotated[str, typer.Argument(help="Finding ID, e.g. F1.")],
    text: Annotated[str, typer.Option("--text", "-t", help="Note describing what changed.")],
    run_ref: Annotated[str, typer.Option("--run", help="Run number or `last`.")] = "last",
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
) -> None:
    """Record an author note on a finding (verified on the next `--prior` run)."""
    from magoo import store
    from magoo.findings.evidence import FindingError, add_note

    root = _repo_root(repo)
    try:
        folder = store.find_run(root, run_ref)
        updated = add_note(folder, finding_id, text)
    except (store.StoreError, FindingError) as exc:
        console.error(str(exc))
        raise typer.Exit(1) from exc
    if as_json:
        console.raw(json.dumps(updated.model_dump(mode="json"), indent=2))
        return
    console.success(f"Recorded note on {updated.id} (run #{folder.id}).")


def cmd_close(
    ctx: typer.Context,
    finding_id: Annotated[str, typer.Argument(help="Finding ID, e.g. F3.")],
    note: Annotated[str, typer.Option("--note", "-n", help="Optional reason.")] = "",
    run_ref: Annotated[str, typer.Option("--run", help="Run number or `last`.")] = "last",
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
) -> None:
    """Record an author decision on an open finding."""
    from magoo import store
    from magoo.findings.evidence import FindingError, close_finding

    root = _repo_root(repo)
    try:
        folder = store.find_run(root, run_ref)
        updated = close_finding(
            folder, finding_id, "resolve" if ctx.info_name == "resolve" else "dismiss", note
        )
    except (store.StoreError, FindingError) as exc:
        console.error(str(exc))
        raise typer.Exit(1) from exc
    if as_json:
        console.raw(json.dumps(updated.model_dump(mode="json"), indent=2))
        return
    console.success(
        f"{updated.status.capitalize()} {updated.id} (run #{folder.id})"
        + (f": {note}" if note else "")
    )


def cmd_discuss(
    finding_id: Annotated[str, typer.Argument(help="Finding ID to discuss (e.g. F1).")],
    run_ref: Annotated[str, typer.Option("--run", "-r", help="Run number or `last`.")] = "last",
    question: Annotated[
        str,
        typer.Option(
            "--question",
            "-q",
            help="Focused question for the read-only challenger against the reviewed snapshot.",
        ),
    ] = "",
    discussion_id: Annotated[
        str | None,
        typer.Option(
            "--discussion-id",
            help="Apply an existing recorded discussion ID when combined with --apply-revision.",
        ),
    ] = None,
    apply_revision: Annotated[
        bool,
        typer.Option(
            "--apply-revision",
            help="Apply a proposed official priority/verdict revision after rechecking the gate.",
        ),
    ] = False,
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
) -> None:
    """Ask a focused follow-up on a finding and optionally apply an evidence-backed revision."""
    from magoo import store
    from magoo.engine import pipeline
    from magoo.findings.evidence import FindingError

    root = _repo_root(repo)
    with console.json_mode(as_json):
        try:
            folder = store.find_run(root, run_ref)
            if discussion_id is not None:
                if not apply_revision:
                    raise FindingError("Pass `--apply-revision` with `--discussion-id`.")
                rev = pipeline.apply_finding_revision(
                    folder, finding_id, discussion_id=discussion_id
                )
                if as_json:
                    console.raw(json.dumps(rev, indent=2, ensure_ascii=False))
                    return
                console.success(
                    f"Applied revision {rev['revision_id']} to {rev['finding_id']} "
                    f"(status={rev['status']}, priority={rev['priority']}, "
                    f"inspected rev={str(rev['inspected_revision'])[:10]})."
                )
                return

            disc = pipeline.run_discuss(folder, finding_id, question=question)
            payload: dict[str, Any] = disc.to_dict()
            if apply_revision:
                rev = pipeline.apply_finding_revision(
                    folder, finding_id, discussion_id=disc.discussion_id
                )
                payload["revision"] = rev
        except (
            store.StoreError,
            FindingError,
            pipeline.RevisionGateError,
            RuntimeError,
            ValueError,
        ) as exc:
            console.error(str(exc))
            if as_json:
                console.raw(json.dumps({"error": str(exc)}, indent=2))
            raise typer.Exit(1) from exc

        if as_json:
            console.raw(json.dumps(payload, indent=2, ensure_ascii=False))
            return

        out = disc.output
        console.kv("finding", f"{disc.finding_id} ({disc.current_priority})")
        console.kv("inspected revision", disc.inspected_revision)
        console.kv("discussion", disc.discussion_id)
        console.kv("verdict", out.verdict + (f" ({out.priority})" if out.priority else ""))
        lines = [
            f"Challenge: {out.challenge}",
            f"Plausibility: {out.plausibility}",
            f"Dominance: {out.dominance}",
            f"Specificity: {out.specificity}",
            f"Rationale: {out.rationale}",
        ]
        for ref in out.code_evidence:
            span = (
                f"{ref.start_line}-{ref.end_line}"
                if ref.end_line != ref.start_line
                else str(ref.start_line)
            )
            lines.append(f"Evidence: {ref.path}:{span} — {ref.excerpt}")
        if out.proposed_draft:
            lines.append(f"\nProposed draft:\n{out.proposed_draft}")
        console.untrusted("\n".join(lines))
        if not disc.evidence_verified and disc.evidence_errors:
            console.warn("Snapshot evidence check failed: " + "; ".join(disc.evidence_errors))
        if "revision" in payload:
            rev_info = payload["revision"]
            console.success(
                f"Applied official revision {rev_info['revision_id']} "
                f"(status={rev_info['status']}, priority={rev_info['priority']})."
            )
        elif disc.proposes_official_change and disc.evidence_verified:
            console.hint(
                f"To apply this official revision (rechecking the final gate): "
                f"magoo discuss {disc.finding_id} --run {folder.id} "
                f"--discussion-id {disc.discussion_id} --apply-revision"
            )


def cmd_post(
    run_ref: Annotated[str, typer.Argument(help="Run number or `last`.")] = "last",
    finding: Annotated[
        list[str] | None,
        typer.Option("--finding", "-f", help="Finding ID to include (repeatable)."),
    ] = None,
    include_p2: Annotated[
        bool,
        typer.Option("--include-p2", help="Include P2 findings in the default batch."),
    ] = False,
    event: Annotated[
        str,
        typer.Option(
            "--event",
            help="GitHub review action: comment (default), approve, or request-changes.",
        ),
    ] = "comment",
    body: Annotated[
        str,
        typer.Option("--body", help="Optional main GitHub review comment (Markdown)."),
    ] = "",
    summary: Annotated[
        bool | None,
        typer.Option(
            "--summary/--no-summary",
            help="Add Magoo's review summary to the main review comment "
            "(default: on for approve, off otherwise).",
        ),
    ] = None,
    summary_only: Annotated[
        bool,
        typer.Option(
            "--summary-only",
            help="Comment on the reviewed commit without inline findings or a verdict.",
        ),
    ] = False,
    reply: Annotated[
        list[str] | None,
        typer.Option(
            "--reply",
            help="Reply on an existing PR thread as FINDING_ID=THREAD_ID (repeatable).",
        ),
    ] = None,
    semantic_overlap: Annotated[
        bool,
        typer.Option(
            "--semantic-overlap/--no-semantic-overlap",
            help="Compare drafts semantically against relevant existing PR threads.",
        ),
    ] = True,
    walk: Annotated[
        bool, typer.Option("--walk", help="Interactively keep/edit/skip/reply/elaborate/dig.")
    ] = False,
    markdown: Annotated[
        bool, typer.Option("--markdown", help="Print Markdown review without posting.")
    ] = False,
    confirm: Annotated[
        str | None,
        typer.Option("--confirm", help="Digest confirming the exact previewed payload."),
    ] = None,
    auto: Annotated[
        bool, typer.Option("--auto", help="Post unattended without confirmation (CI).")
    ] = False,
    max_comments: opt.MaxComments = None,
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
) -> None:
    """Preview, walk, or post a completed run's findings on its pull request."""
    from magoo import store
    from magoo.engine.pipeline import apply_finding_revision, run_dig, run_discuss
    from magoo.report import post as post_mod

    root = _repo_root(repo)
    with console.json_mode(as_json):
        try:
            reply_targets: dict[str, str] = {}
            for spec in reply or []:
                fid, sep, tid = spec.partition("=")
                if not sep or not fid.strip() or not tid.strip():
                    raise post_mod.PostServiceError(
                        f"Invalid `--reply` value `{spec}`. Expected FINDING_ID=THREAD_ID."
                    )
                if fid.strip() in reply_targets and reply_targets[fid.strip()] != tid.strip():
                    raise post_mod.PostServiceError(f"Choose one thread for {fid.strip()}.")
                reply_targets[fid.strip()] = tid.strip()
            folder = store.find_run(root, run_ref)
            res = post_mod.execute_post(
                folder,
                repo_root=root,
                finding_ids=finding,
                include_p2=include_p2,
                event=event,
                review_body=body,
                summary=summary,
                summary_only=summary_only,
                reply_targets=reply_targets or None,
                semantic_overlap=semantic_overlap,
                walk_interactive=walk,
                markdown_only=markdown,
                confirm_digest=confirm,
                auto=auto,
                max_comments=max_comments,
                dig_fn=lambda fid: run_dig(folder, fid),
                discuss_fn=lambda fid, q, draft: run_discuss(
                    folder, fid, question=q, current_draft=draft
                ),
                apply_revision_fn=lambda fid, did: apply_finding_revision(
                    folder, fid, discussion_id=did
                ),
            )
        except (store.StoreError, post_mod.PostServiceError) as exc:
            console.error(str(exc))
            if as_json:
                status = exc.status if isinstance(exc, post_mod.PostServiceError) else "failed"
                console.raw(json.dumps({"error": str(exc), "status": status}, indent=2))
            raise typer.Exit(1) from exc

        if as_json:
            console.raw(json.dumps(res, indent=2, ensure_ascii=False))
            return

        if markdown:
            if res.get("markdown"):
                console.raw(str(res["markdown"]))
            elif res.get("message"):
                console.info(str(res["message"]))
            return

        if res.get("posted"):
            action = res.get("action_label") or "Comment"
            console.success(
                f"Posted {action} review ({res['items']} item(s)) to {res['pr']} "
                f"(digest {res['digest']})."
            )
            return

        if res.get("needs_confirmation"):
            for warn in res.get("warnings") or []:
                console.warn(str(warn))
            console.untrusted(str(res.get("markdown", "")))
            console.hint(f"To post this exact review: {res['confirm_command']}")
            raise typer.Exit(3)

        console.info(str(res.get("message") or "Nothing posted."))


@recipe_app.command("list")
def recipe_list(
    repo: opt.RepoOpt = Path("."),
    as_json: opt.Json = False,
    details: Annotated[
        bool, typer.Option("--details", help="Show named recipe settings with --json.")
    ] = False,
) -> None:
    """List checkout recipes, local drafts, personal recipes, and starters."""
    from magoo.recipes.loader import checkout_tree, list_recipes, named_recipe_catalog

    root = _repo_root(repo)
    tree = checkout_tree(root)
    grouped = list_recipes(root, trusted_tree=tree)
    if details:
        if not as_json:
            raise typer.BadParameter("Use --details with --json.")
        console.raw(json.dumps(named_recipe_catalog(root, grouped, tree), indent=2))
        return
    if as_json:
        console.raw(json.dumps(grouped, indent=2))
        return
    console.rule("Recipes")
    console.kv("starters", ", ".join(grouped["starters"]) or "(none)")
    console.kv("user (~/.magoo)", ", ".join(grouped["user"]) or "(none)")
    console.kv("project recipes (checkout)", ", ".join(grouped["project"]) or "(none)")
    if grouped["drafts"]:
        console.kv("project recipe drafts (use path with -r)", ", ".join(grouped["drafts"]))


@recipe_app.command("show")
def recipe_show(
    name: Annotated[str, typer.Argument(help="Recipe name or YAML path.")],
    repo: opt.RepoOpt = Path("."),
) -> None:
    """Print the raw YAML for a recipe."""
    from magoo.recipes.loader import RecipeError, checkout_tree, load_recipe

    root = _repo_root(repo)
    try:
        loaded = load_recipe(root, name, trusted_tree=checkout_tree(root))
    except RecipeError as exc:
        console.error(str(exc))
        raise typer.Exit(1) from exc
    console.raw(loaded.text.rstrip())


@recipe_app.command("new")
def recipe_new(
    name: Annotated[str, typer.Argument(help="Name for the new recipe.")],
    starter: Annotated[
        str | None, typer.Option("--from", help="Starter recipe to copy (e.g. deep, standard).")
    ] = None,
    personal: Annotated[
        bool, typer.Option("--user", help="Write to ~/.magoo/recipes/ instead of .magoo/recipes/.")
    ] = False,
    interactive: Annotated[
        bool,
        typer.Option("--interactive", "-i", help="Build the recipe interactively in the terminal."),
    ] = False,
    repo: opt.RepoOpt = Path("."),
) -> None:
    """Create a new custom YAML recipe."""
    from magoo.cli.recipe_wizard import build_recipe_interactive
    from magoo.recipes.loader import PROJECT_RECIPES_DIR, RecipeError, magoo_home, new_recipe

    root = _repo_root(repo)
    target_dir = magoo_home() / "recipes" if personal else root / PROJECT_RECIPES_DIR
    try:
        if interactive:
            written = build_recipe_interactive(name, target_dir=target_dir)
            if written is None:
                return
        else:
            written = new_recipe(target_dir, name, starter=starter)
    except RecipeError as exc:
        console.error(str(exc))
        raise typer.Exit(1) from exc
    console.success(f"Created recipe: {written}")
    console.hint(f"Inspect resolved seats with: magoo explain -r {shlex.quote(str(written))}")


def cmd_tools(
    as_json: opt.Json = False,
    show_all: Annotated[bool, typer.Option("--all", help="Expand models for absent CLIs.")] = False,
) -> None:
    """List installed headless Crossby AI tools, known models, and supported efforts."""
    from magoo.engine import catalog
    from magoo.engine.runner import supports_response_schema

    entries = [
        {**item, "supports_response_schema": supports_response_schema(str(item["id"]))}
        for item in catalog.tools()
    ]
    if as_json:
        console.raw(json.dumps({"tools": entries}, indent=2, ensure_ascii=False))
        return
    if not entries:
        console.warn("No headless Crossby AI tools discovered.")
        return
    console.rule("Crossby AI Tools")
    for item in sorted(entries, key=lambda item: not item["installed"]):
        if not show_all and not item["installed"]:
            continue
        status = "installed" if item["installed"] else "not installed"
        schema_note = "native JSON schema" if item["supports_response_schema"] else "JSON-from-text"
        header = f"{item['name']} ({item['id']}) · {status} · {schema_note}"
        if item["installed"]:
            console.success(header)
        else:
            console.info(header)
        if item["efforts"]:
            console.detail(f"efforts: {', '.join(item['efforts'])}")
        models = item["models"]
        if models:
            model_strs = [
                f"{m['id']}" + (f" [{m['tier']}]" if m.get("tier") else "") for m in models
            ]
            console.detail(f"models : {', '.join(model_strs)}")
        elif item["takes_model"]:
            console.detail("models : explicit model ID required (no built-in list)")
    missing = [entry["id"] for entry in entries if not entry["installed"]]
    if missing and not show_all:
        console.info(f"Not installed · {', '.join(missing)}. Use magoo tools --all for models.")


def _setup_prerequisites(
    repo: Path, *, accounts: bool, check: bool, as_json: bool, preview: bool
) -> dict[str, Any]:
    """Leave feature policy and all account decisions to the installed Crossby."""
    try:
        from crossby.prerequisites import format_setup, inspect_setup
    except ModuleNotFoundError as exc:
        if exc.name != "crossby.prerequisites":
            raise
        message = (
            "This Crossby lacks setup checks. Upgrade Crossby in Magoo's environment "
            "or install matching suite builds, then retry magoo setup --check."
        )
    else:
        try:
            report: dict[str, Any] = inspect_setup(
                repo.resolve(), product="magoo", accounts=accounts, versions=check
            )
            summary = format_setup(report)
        except (OSError, RuntimeError, ValueError):
            # Keep provider diagnostics private and skill installation independent.
            message = "Crossby could not inspect prerequisites. Retry magoo setup --check."
        else:
            if as_json:
                console.raw(json.dumps(report, indent=2))
            elif not preview:
                console.untrusted(summary)
            return report

    unavailable = {"product": "magoo", "error": message}
    if as_json:
        console.raw(json.dumps(unavailable))
    elif not preview:
        console.warn(message)
    if check:
        raise typer.Exit(1)
    return unavailable


def cmd_setup(
    tool: Annotated[
        str,
        typer.Option(
            "--tool",
            "-t",
            help=(
                "Install Magoo's coding-agent skills for: "
                "claude, codex, antigravity, cursor, grok, copilot, or all."
            ),
        ),
    ] = "all",
    global_install: Annotated[
        bool,
        typer.Option(
            "--global",
            "-g",
            "--user",
            help="Install skills into user home directories instead of this repository.",
        ),
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="Overwrite existing SKILL.md.")] = False,
    review_defaults: Annotated[
        bool | None,
        typer.Option(
            "--review-defaults/--skills-only",
            help="Configure built-in recipe defaults only, or install skills only.",
        ),
    ] = None,
    preview: Annotated[
        bool, typer.Option("--preview", help="Print the built-in defaults proposal as JSON.")
    ] = False,
    defaults_file: Annotated[
        Path | None,
        typer.Option("--defaults-file", help="Validate or save a reviewed defaults proposal."),
    ] = None,
    repo: Annotated[
        Path,
        typer.Option(
            "--repo-path", "-C", exists=True, file_okay=False, help="Project to check or set up."
        ),
    ] = Path("."),
    check: Annotated[
        bool, typer.Option("--check", help="Show prerequisites without installing or editing.")
    ] = False,
    accounts: Annotated[
        bool, typer.Option("--accounts", help="Also check account signals. May contact providers.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the --check report as JSON.")
    ] = False,
    skip_checks: Annotated[bool, typer.Option("--skip-checks", hidden=True)] = False,
) -> None:
    """Check prerequisites, install skills and configure built-in review recipes."""
    if as_json and not check:
        raise typer.BadParameter("Use --json with --check. --preview already prints JSON.")
    if check and (preview or force or defaults_file is not None or review_defaults is not None):
        raise typer.BadParameter(
            "Use --check separately from skill or recipe changes and --preview."
        )
    if skip_checks and (check or accounts or review_defaults is not False):
        raise typer.BadParameter("--skip-checks is only available for installing skills.")
    defaults_only = preview or defaults_file is not None or review_defaults is True
    if defaults_only and review_defaults is False:
        raise typer.BadParameter("Choose either --skills-only or the review defaults options.")

    roots_map = _GLOBAL_SKILL_ROOTS if global_install else _PROJECT_SKILL_ROOTS
    choice = tool.strip().lower()
    if choice == "antigravity-cli":
        choice = "antigravity"
    if choice == "all":
        skill_roots = list(dict.fromkeys(roots_map.values()))
    elif choice in roots_map:
        skill_roots = [roots_map[choice]]
    else:
        valid = ", ".join([*roots_map, "all"])
        console.error(f"Unknown tool `{tool}`. Choose from: {valid}.")
        raise typer.Exit(1)

    prerequisites = None
    if not skip_checks:
        prerequisites = _setup_prerequisites(
            repo, accounts=accounts, check=check, as_json=as_json, preview=preview
        )
    if check:
        return
    if defaults_only:
        _configure_review_defaults(
            preview=preview, defaults_file=defaults_file, prerequisites=prerequisites
        )
        return

    try:
        base = Path.home().resolve() if global_install else _repo_root(repo)
    except FileNotFoundError:
        base = repo.resolve()
        console.warn(f"Git unavailable. Installing project skills directly in {base}.")

    skill_pkg = resources.files("magoo.skill")
    skill_payloads = [
        (skill_dir, skill_pkg.joinpath(rel_resource).read_text(encoding="utf-8"))
        for skill_dir, rel_resource in _BUNDLED_SKILLS
    ]

    targets = {
        base / root_rel / skill_dir / "SKILL.md": text
        for root_rel in skill_roots
        for skill_dir, text in skill_payloads
    }
    written: list[Path] = []
    skipped: list[Path] = []
    try:
        for dest in targets:
            if dest.is_symlink() or not dest.resolve().is_relative_to(base):
                raise ValueError(f"Refusing to install skills through a link at {dest}.")
        for dest, skill_text in targets.items():
            if dest.exists() and not force:
                skipped.append(dest)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w" if force else "x", encoding="utf-8") as output:
                output.write(skill_text)
            written.append(dest)
    except (OSError, RuntimeError, ValueError) as exc:
        console.error(f"Could not install skills: {exc}")
        raise typer.Exit(1) from exc

    for path in written:
        console.success(f"Installed skill: {path}")
    for path in skipped:
        console.info(f"Already exists (pass --force to update): {path}")

    if review_defaults is not False:
        _configure_review_defaults()


def _configure_review_defaults(
    *,
    preview: bool = False,
    defaults_file: Path | None = None,
    prerequisites: dict[str, Any] | None = None,
) -> None:
    from crossby.ui import prompts

    from magoo.cli.setup_defaults import configure

    try:
        written = configure(
            preview=preview,
            defaults_file=defaults_file,
            interactive=prompts.is_tty(),
            prerequisites=prerequisites,
        )
    except typer.Exit:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        console.error(str(exc))
        raise typer.Exit(1) from exc
    if written is not None:
        console.success(f"Saved review defaults: {written}")
