"""Project-scoped operations for the local review workspace."""

from __future__ import annotations

import contextlib
import difflib
import re
import secrets
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any, Literal

from magoo import project_lenses, session, store
from magoo.engine import catalog, pipeline
from magoo.engine.plan import Plan, PlanInputs, build_plan, describe_refresh, render_plan
from magoo.engine.receipts import RunReceipts
from magoo.engine.runner import SeatUpdate
from magoo.findings.evidence import FindingError, load_completed_outcome, record_decision
from magoo.findings.models import RunOutcome
from magoo.git import repo as git
from magoo.recipes import form as recipe_form
from magoo.recipes import loader
from magoo.recipes.models import LoadedRecipe, ResolvedRunConfig
from magoo.report import post, summary, walk
from magoo.report.browser import pr_url, render_html, review_gate_heading
from magoo.report.highlight import highlight_code
from magoo.report.markdown import render_markdown
from magoo.targets import branch, local, pr, stash
from magoo.targets.base import PullRequestIdentity, ReviewTarget
from magoo.ui.execution import Execution, estimate, plan_seats
from magoo.ui.pull_requests import PullRequestStatuses, live_pull_requests


@dataclass(frozen=True, slots=True)
class PreparedReview:
    target: ReviewTarget
    config: ResolvedRunConfig
    plan: Plan
    inputs: PlanInputs


@dataclass(frozen=True, slots=True)
class PostPreview:
    token: str
    bodies: dict[str, str]
    replies: dict[str, dict[str, str]]
    review_body: str
    event: walk.ReviewEvent
    digest: str
    summary: bool = False


@dataclass(frozen=True, slots=True)
class _PullRequestStatusSnapshot:
    urls: frozenset[str]
    started_at: float
    expires_at: float
    statuses: PullRequestStatuses


@dataclass(slots=True)
class ReviewTab:
    id: int
    job: dict[str, Any] = field(default_factory=lambda: {"status": "idle"})
    cancel: Event = field(default_factory=Event)
    worker: Thread | None = None
    prepared: PreparedReview | None = None
    execution: Execution | None = None

    def snapshot(self) -> dict[str, Any]:
        snapshot = {"tab": self.id, **self.job}
        if self.execution:
            snapshot["execution"] = self.execution.view()
        return snapshot


_BUSY = frozenset({"checking", "starting", "running", "stopping"})
_RESUMABLE = frozenset({"failed", "partial", "stopped", "interrupted"})
_TERMINAL = frozenset({"done", "failed", "partial", "stopped"})
_RECENT_RUN_LIMIT = 30
_ACTION_LABELS = {
    "COMMENT": "Comment",
    "APPROVE": "Approved",
    "REQUEST_CHANGES": "Changes requested",
}


def _delivery_view(run: store.RunFolder) -> dict[str, Any] | None:
    """Return the posting mark for a run, leaving the review status untouched."""
    state = run.read_state()
    recorded = state.get("delivery")
    delivery = recorded if isinstance(recorded, dict) else {}
    status = delivery.get("status")
    if status == "unconfirmed":
        return {"state": "unconfirmed", "label": "Check GitHub", "at": delivery.get("at") or ""}
    latest: dict[str, Any] = {}
    with contextlib.suppress(OSError, store.StoreError, ValueError):
        posts = post.previous_posts(run)
        if posts:
            latest = posts[-1]
    if status != "posted" and not latest.get("at"):
        return None
    event = str(delivery.get("event") or latest.get("event") or "COMMENT")
    return {
        "state": "posted",
        "label": "Posted",
        "action": _ACTION_LABELS.get(event, "Comment"),
        "at": delivery.get("at") or latest.get("at") or "",
    }


def _counts_view(run: store.RunFolder) -> dict[str, Any] | None:
    if store.listed_run_state(run).get("status") != "done":
        return None
    try:
        outcome = load_completed_outcome(run)
        counts = outcome.counts()
    except FindingError:
        return None
    open_counts = {priority: count for priority, count in counts.items() if count}
    blocking = open_counts.get("P0", 0) + open_counts.get("P1", 0)
    open_total = sum(open_counts.values())
    if blocking:
        noun = "finding" if blocking == 1 else "findings"
        headline = f"{blocking} {noun} to fix before merge"
    elif open_total:
        noun = "finding" if open_total == 1 else "findings"
        headline = f"{open_total} open {noun}"
    else:
        headline = "No open findings reported"
    if manual := outcome.manual_resolutions:
        headline = (headline + " · " if open_total else "") + f"{manual} manually resolved"
    return {
        "open": open_counts,
        "blocking": blocking,
        "headline": headline,
        "manual": manual,
    }


def _preview_scope(root: Path, kind: str, target: ReviewTarget) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "files": target.files,
        "base": target.base,
        "label": target.label,
    }
    if kind == "pr":
        state = target.metadata.get("pr_state", "").lower()
        if state == "open" and target.metadata.get("is_draft") == "True":
            state = "draft"
        scope["state"] = state
    elif kind in ("local", "staged"):
        scope["omitted"] = [str(item.relative_path) for item in target.omissions]
        for name, args in (
            ("staged", ("diff", "--cached", "--name-only")),
            ("unstaged", ("diff", "--name-only")),
            ("untracked", ("ls-files", "--others", "--exclude-standard")),
        ):
            paths = git.run_git(*args, "-z", "--", cwd=root, text=False).stdout
            scope[name] = paths.count(b"\0")
    return scope


def _plan_brief(plan: Plan) -> dict[str, Any]:
    seats = [
        {
            "id": seat.id,
            "stage": "final challenge" if seat.stage == "final-challenge" else seat.stage,
            "tool": seat.tool,
            "model": seat.model or f"{seat.tool} default",
            "effort": seat.effort or "default",
            "lenses": list(seat.lenses),
        }
        for seat in plan_seats(plan)
    ]
    companies = ", ".join(plan.company_labels) or "unknown"
    access = [f"Companies on route: {companies}"]
    access.append("First pass and reviewers can read the pinned checkout in parallel.")
    access.extend(
        f"Read-only context: {repo['name']}@{repo['revision'][:12]}"
        for repo in plan.related_repositories
    )
    return {
        "seats": seats,
        "access": access,
        "capacity": [
            {
                "candidate": choice["candidate"],
                "eligible": bool(choice["eligible"]),
                "reason": choice["reason"],
            }
            for choice in plan.capacity_options
        ],
        "files": plan.target.files_changed,
        "label": plan.target.label,
        "refusals": plan.refusals,
    }


def _follow_up_message(
    prior: int | None, reviewed: PullRequestIdentity, current: PullRequestIdentity | None
) -> str:
    if current is None or (current.hostname, current.base_nwo, current.number) != (
        reviewed.hostname,
        reviewed.base_nwo,
        reviewed.number,
    ):
        raise ValueError(
            f"Run {prior} reviewed {reviewed.base_nwo}#{reviewed.number}. "
            "Enter that pull request or remove the earlier run."
        )
    if (current.reviewed_head_sha, current.reviewed_base_sha) == (
        reviewed.reviewed_head_sha,
        reviewed.reviewed_base_sha,
    ):
        return (
            f"No new commits since run {prior}. Starting repeats the review and rechecks "
            "its findings."
        )
    return (
        f"Reviews commit {current.reviewed_head_sha[:10]} and checks whether run {prior}'s "
        f"findings (reviewed at {reviewed.reviewed_head_sha[:10]}) still apply."
    )


def _local_follow_up_message(prior: int, reviewed_diff: str, target: ReviewTarget) -> str:
    if store.sha256(target.diff.encode()) == reviewed_diff:
        return (
            f"The changes are the same as in run {prior}. Starting repeats the review and "
            "rechecks its findings."
        )
    scope = (
        f"branch {target.label}"
        if target.kind == "branch"
        else "every uncommitted change, staged or not"
    )
    return f"Reviews {scope}, and checks whether run {prior}'s findings still apply."


def _discussion_for_browser(
    disc: pipeline.FindingDiscussion, outcome: RunOutcome
) -> dict[str, Any]:
    try:
        location = outcome.get(disc.finding_id).location
    except KeyError:
        location = ""
    # Keep the exact replacement Markdown separate from its safe rendered preview.
    return {
        **disc.to_dict(),
        "answer_html": render_markdown(disc.output.rationale),
        "suggestion_html": render_markdown(disc.output.proposed_draft or "", location=location),
        "excerpts_html": [
            highlight_code(ref.excerpt, "excerpt", ref.path) for ref in disc.output.code_evidence
        ],
    }


class Workspace:
    """Own independent review tabs and delivery previews for a fixed repo."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tools = {tool["id"]: tool for tool in catalog.tools() if tool["installed"]}
        self.lock = Lock()
        self.delivery_lock = Lock()
        self.recipe_lock = Lock()
        self.lens_lock = Lock()
        self._pr_status_lock = Lock()
        self._pr_status_snapshot: _PullRequestStatusSnapshot | None = None
        self.closed = False
        self.terminal = session.Terminal()
        self.tabs = {1: ReviewTab(1)}
        self._workers: set[Thread] = set()
        self.next_tab = 2
        self.pending: dict[int, PostPreview] = {}
        self._facts_cache: dict[int, tuple[tuple[int, ...], dict[str, Any]]] = {}

    def default_kind(self) -> str:
        """Start with local changes when this checkout cannot load a pull request."""
        if shutil.which("gh") and session.has_github_remote(self.root):
            return "pr"
        changes = git.run_git("status", "--porcelain", cwd=self.root, check=False).stdout
        return "local" if changes.strip() else "pr"

    def target_choices(self) -> dict[str, Any]:
        refs = git.run_git(
            "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes", cwd=self.root
        ).stdout.splitlines()
        stashes = git.run_git("stash", "list", "--format=%gd%x00%gs", cwd=self.root)
        return {
            "branches": refs,
            "current": git.current_branch(self.root),
            "base": git.detect_main_branch(self.root),
            "stashes": [line.partition("\0")[::2] for line in stashes.stdout.splitlines()],
        }

    def recipes(self) -> dict[str, list[str]]:
        groups = loader.list_recipes(self.root, trusted_tree=loader.checkout_tree(self.root))
        # Named checkout recipes use .yml before .yaml. For the same file keep
        # only the editable draft path, without exposing shadowed personal names.
        drafts = set(groups["drafts"])
        folder = self.root / loader.PROJECT_RECIPES_DIR
        for name in groups["project"].copy():
            ext = ".yml" if (folder / f"{name}.yml").is_file() else ".yaml"
            if f"{loader.PROJECT_RECIPES_DIR}/{name}{ext}" in drafts:
                for group in ("project", "user", "starters"):
                    groups[group] = [item for item in groups[group] if item != name]
        return groups

    def _recipes_include(self, reference: str) -> bool:
        # Display deduplication must not invalidate a saved named recipe.
        groups = loader.list_recipes(self.root, trusted_tree=loader.checkout_tree(self.root))
        return any(reference in group for group in groups.values())

    def recipe_catalog(self) -> dict[str, Any]:
        """List effective choices in launcher order, keeping broken drafts discoverable."""
        tree = loader.checkout_tree(self.root)
        groups = self.recipes()
        summaries: dict[str, dict[str, Any]] = {}
        for group in ("project", "user", "starters", "drafts"):
            for reference in groups[group]:
                if reference in summaries:
                    continue
                try:
                    ref = self._recipe_ref(reference)
                    recipe = loader.load_recipe(self.root, ref, trusted_tree=tree).recipe
                    summaries[reference] = {
                        "description": recipe.description,
                        "reviewers": len(recipe.reviewers),
                        "priority": recipe.reporting.min_priority,
                        "rigor": recipe.challenger.rigor,
                    }
                except (ValueError, RuntimeError, OSError) as exc:
                    summaries[reference] = {"error": str(exc)}
        return {"recipes": groups, "summaries": summaries}

    def _recipe_ref(self, reference: str) -> str:
        # The CLI also searches the cwd for explicit paths. Only a listed local
        # draft may be opened as a file, never a name like "example.yml" that
        # came from a committed recipe called "example.yml.yml".
        if reference.startswith(f"{loader.PROJECT_RECIPES_DIR}/"):
            return str(self._draft_path(Path(reference).name))
        if loader.is_recipe_path(reference) or reference.startswith("~"):
            raise ValueError("Choose a recipe name without a path or YAML extension.")
        return reference

    def recipe(self, reference: str) -> dict[str, Any]:
        if not self._recipes_include(reference):
            raise ValueError("Choose a recipe from this repository's list.")
        ref = self._recipe_ref(reference)
        if reference.startswith(f"{loader.PROJECT_RECIPES_DIR}/"):
            text = Path(ref).read_text(encoding="utf-8")
            draft: dict[str, Any] = {
                "name": Path(reference).stem,
                "source": "Project draft",
                "draft": reference,
                "text": text,
                "revision": store.sha256(text.encode()),
            }
            try:
                draft["form"] = self.parse_recipe_form(draft["name"], text)
            except loader.RecipeError as exc:
                draft["error"] = str(exc)
            return draft
        loaded = loader.load_recipe(self.root, ref, trusted_tree=loader.checkout_tree(self.root))
        return {
            "name": loaded.name,
            "source": loaded.source,
            "text": loaded.text,
            "draft": "",
            "revision": store.sha256(loaded.text.encode()),
            "form": recipe_form.recipe_form(loaded.recipe),
        }

    def render_recipe_form(self, name: str, form: dict[str, Any]) -> str:
        """Return the YAML for a recipe built in the form."""
        return recipe_form.dump_recipe_form(form, name=name.strip() or "custom")

    def parse_recipe_form(self, name: str, text: str) -> dict[str, Any]:
        """Return the form for recipe YAML the editor parsed."""
        chosen = name.strip() or "custom"
        return recipe_form.recipe_form(loader.parse_recipe(text, name=chosen))

    def recipe_changes(self, name: str, text: str, original: str) -> dict[str, Any]:
        """Review exactly the proposed YAML without reading a caller-supplied path."""
        recipe = loader.parse_recipe(text, name=name)
        lines = difflib.unified_diff(
            original.splitlines(), text.splitlines(), fromfile="Original", tofile=name, lineterm=""
        )
        return {
            "diff": list(lines),
            "revision": store.sha256(text.encode()),
            "legacy": recipe.combine_challenge_and_classify,
        }

    def check_recipe(self, name: str, text: str, target: str, reference: str) -> dict[str, Any]:
        """Check the editor snapshot without creating a draft or review tab."""
        name = name.strip() or "custom"
        recipe = loader.parse_recipe(text, name=name)
        if not target:
            records, errors = project_lenses.read_project_lenses(
                self.root, trusted_tree=loader.trusted_tree_for_head(self.root), include_drafts=True
            )
            if errors:
                raise ValueError("Project lenses are invalid: " + " ".join(errors))
            project_lenses.assigned_library_lenses(recipe, tuple(record.lens for record in records))
            return {"status": "valid"}

        if reference and not self._recipes_include(reference):
            raise ValueError("Reopen the recipe from the library before checking it.")
        recipe_ref = self._recipe_ref(reference) if reference else None
        edited = None
        if recipe_ref is None:
            edited = LoadedRecipe(
                name=name, source="recipe editor", path=None, text=text, recipe=recipe
            )
        pr_target = pr.resolve(self.root, pr.normalize_pr_reference(target))
        config = self._pr_config(
            pr_target,
            recipe_ref=recipe_ref,
            loaded_recipe=edited,
            expected_recipe_revision=store.sha256(text.encode()) if reference else None,
        )
        if pr_target.is_empty():
            return {"status": "empty", "label": pr_target.label}
        plan, _ = build_plan(repo_root=self.root, target=pr_target, config=config)
        return {
            "status": "refused" if plan.refusals else "ready",
            "label": plan.target.label,
            "refusals": plan.refusals,
            "plan": "\n".join(filter(None, (config.provider_notice, render_plan(plan)))),
        }

    def _draft_path(self, filename: str) -> Path:
        folder = self.root / loader.PROJECT_RECIPES_DIR
        path = folder / filename
        if folder.parent.is_symlink() or folder.is_symlink() or path.is_symlink():
            raise ValueError("Recipe drafts must be regular files in .magoo/recipes.")
        return path

    def save_recipe(self, name: str, text: str, draft: str, revision: str) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name):
            raise ValueError("Use 1-32 lowercase letters, digits, hyphens or underscores.")
        loader.parse_recipe(text, name=name)
        filename = Path(draft).name if draft else f"{name}.yml"
        if draft and draft not in (
            f"{loader.PROJECT_RECIPES_DIR}/{name}.yml",
            f"{loader.PROJECT_RECIPES_DIR}/{name}.yaml",
        ):
            raise ValueError("Save a renamed recipe as a new draft.")
        with self.recipe_lock:
            path = self._draft_path(filename)
            if draft:
                if not path.is_file() or store.sha256(path.read_text().encode()) != revision:
                    raise ValueError("This recipe changed on disk. Reload it before saving.")
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=path.parent, delete=False
                ) as temp:
                    temp.write(text)
                try:
                    Path(temp.name).replace(path)
                finally:
                    Path(temp.name).unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with path.open("x", encoding="utf-8") as target:
                        target.write(text)
                except FileExistsError:
                    raise ValueError("That project recipe already exists.") from None
        return path.relative_to(self.root).as_posix()

    def lens_catalog(self) -> dict[str, Any]:
        records, errors = project_lenses.read_project_lenses(
            self.root, trusted_tree=loader.trusted_tree_for_head(self.root), include_drafts=True
        )
        return {
            "lenses": [
                {
                    "id": record.lens.id,
                    "heading": record.lens.heading,
                    "instructions": record.lens.instructions,
                    "source": record.source,
                    "revision": record.revision,
                }
                for record in records
            ],
            "errors": errors,
        }

    def save_lens(
        self, lens_id: str, heading: str, instructions: str, revision: str
    ) -> dict[str, Any]:
        with self.lens_lock:
            project_lenses.save_project_lens(
                self.root,
                lens_id=lens_id,
                heading=heading,
                instructions=instructions,
                revision=revision,
            )
        return self.lens_catalog()

    def delete_lens(self, lens_id: str, revision: str) -> dict[str, Any]:
        with self.lens_lock:
            project_lenses.delete_project_lens(self.root, lens_id=lens_id, revision=revision)
        return self.lens_catalog()

    def _run(self, run_id: int) -> store.RunFolder:
        run = store.find_run(self.root, run_id)
        expected = store.home().resolve() / "projects" / store.project_store(self.root).name
        if run.path.resolve() != expected / "runs" / str(run_id):
            raise ValueError("The run folder moved outside its recorded location.")
        return run

    def runs(self) -> list[dict[str, Any]]:
        latest = []
        for run_id in reversed(store.run_ids(self.root)[-_RECENT_RUN_LIMIT:]):
            with contextlib.suppress(store.StoreError, ValueError):
                run = self._run(run_id)
                state = store.listed_run_state(run)
                latest.append(
                    {
                        "id": run_id,
                        "target": state.get("target", ""),
                        "recipe": state.get("recipe", ""),
                        "status": state.get("status", "unknown"),
                        "started": state.get("started"),
                        "ended": state.get("ended"),
                        "resume_command": state.get("resume_command"),
                        "resumable": self._resume_plan(run, state) is not None,
                        **self._run_facts(run, state=state),
                    }
                )
        return latest

    def run_pull_requests(self, *, refresh: bool = False) -> PullRequestStatuses:
        requested_at = monotonic()
        identities = []
        for run_id in store.run_ids(self.root)[-_RECENT_RUN_LIMIT:]:
            with contextlib.suppress(store.StoreError, ValueError):
                if identity := self._run_pr_identity(self._run(run_id)):
                    identities.append(identity)
        urls = frozenset(url.lower() for identity in identities if (url := pr_url(identity)))
        # Coalesce lookups across browser tabs without holding the local review lock.
        with self._pr_status_lock:
            started_at = monotonic()
            cached = self._pr_status_snapshot
            if (
                cached
                and cached.urls == urls
                and started_at < cached.expires_at
                and (not refresh or cached.started_at >= requested_at)
            ):
                return cached.statuses
            statuses = live_pull_requests(identities)
            ttl = 15 if statuses["unavailable_hosts"] else 60
            self._pr_status_snapshot = _PullRequestStatusSnapshot(
                urls, started_at, monotonic() + ttl, statuses
            )
            return statuses

    def _run_facts(
        self, run: store.RunFolder, *, state: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        def stamp(path: Path) -> int:
            try:
                return path.stat().st_mtime_ns
            except OSError:
                return 0

        key = (
            stamp(run.state),
            stamp(run.findings_json),
            stamp(run.receipts),
            stamp(run.posts),
            stamp(run.author),
            stamp(run.plan),
            stamp(run.target_meta),
        )
        cached = self._facts_cache.get(run.id)
        if cached is not None and cached[0] == key:
            return cached[1]
        state = run.read_state() if state is None else state
        gate_heading = review_gate_heading(state)
        report_rejected = False
        if gate_heading:
            with contextlib.suppress(store.StoreError, ValueError):
                receipts = RunReceipts.model_validate(store.read_json(run.receipts))
                gate_heading = review_gate_heading(state, receipts)
                final = receipts.final_challenge
                report_rejected = bool(final and final.objection)
        identity = self._run_pr_identity(run, state)
        url = pr_url(identity)
        facts = {
            "delivery": _delivery_view(run),
            "counts": _counts_view(run),
            "gate_heading": gate_heading,
            "report_rejected": report_rejected,
            "follow_up": self.follow_up_kind(run.id),
            "pull_request": {"url": url, "reviewed_head": identity.reviewed_head_sha}
            if identity is not None and url
            else None,
        }
        self._facts_cache[run.id] = (key, facts)
        return facts

    def _annotate(self, payload: dict[str, Any]) -> None:
        run_id = payload.get("run")
        status = payload.get("status")
        if not isinstance(run_id, int) or status in _BUSY:
            return
        try:
            run = self._run(run_id)
        except (store.StoreError, OSError, ValueError):
            return
        payload.update(self._run_facts(run))
        if status in _TERMINAL:
            payload["resumable"] = self._resume_plan(run) is not None

    @staticmethod
    def _resume_plan(
        run: store.RunFolder, state: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Return the saved plan when the browser can resume this run, else None."""
        status = (store.listed_run_state(run) if state is None else state).get("status")
        if status not in _RESUMABLE:
            return None
        try:
            plan = store.read_json(run.plan)
        except store.StoreError:
            return None
        # Plans saved before owned workspaces cannot resume; see pipeline.execute_run.
        if not isinstance(plan, dict) or plan.get("repo_workspace") != "owned":
            return None
        return plan

    def resumable(self, run_id: int) -> bool:
        try:
            return self._resume_plan(self._run(run_id)) is not None
        except (store.StoreError, OSError, ValueError):
            return False

    def review_tabs(self) -> list[dict[str, Any]]:
        with self.lock:
            snapshots = [tab.snapshot() for tab in self.tabs.values()]
        for snapshot in snapshots:
            self._annotate(snapshot)
        return snapshots

    def _tab(self, tab_id: int) -> ReviewTab:
        if self.closed:
            raise ValueError("Magoo is shutting down.")
        tab = self.tabs.get(tab_id)
        if tab is None:
            raise ValueError("That review tab is closed.")
        return tab

    def _new_tab(self) -> ReviewTab:
        tab = ReviewTab(self.next_tab)
        self.next_tab += 1
        self.tabs[tab.id] = tab
        return tab

    def new_tab(self) -> dict[str, Any]:
        with self.lock:
            if self.closed:
                raise ValueError("Magoo is shutting down.")
            return self._new_tab().snapshot()

    def close_tab(self, tab_id: int) -> list[dict[str, Any]]:
        with self.lock:
            tab = self._tab(tab_id)
            if tab.job["status"] in _BUSY:
                raise ValueError(
                    "Wait for the preflight or stop the review before closing its tab."
                )
            del self.tabs[tab.id]
            if not self.tabs:
                self._new_tab()
            snapshots = [item.snapshot() for item in self.tabs.values()]
        for snapshot in snapshots:
            self._annotate(snapshot)
        return snapshots

    def _seat(self, tab: ReviewTab, event: SeatUpdate) -> None:
        with self.lock:
            if tab.execution:
                tab.execution.update(event)

    def _update(
        self, tab: ReviewTab, *, receipts: RunReceipts | None = None, **changes: Any
    ) -> None:
        with self.lock:
            tab.job.update(changes)
            status = changes.get("status")
            if tab.execution and status in _TERMINAL:
                tab.execution.finish(str(status), changes.get("message", ""), receipts)

    def preview(self, **options: Any) -> dict[str, Any]:
        return self.prepare(**options)

    def prepare(
        self,
        *,
        tab: int,
        target: str,
        kind: str = "pr",
        base: str = "",
        recipe: str,
        tool: str,
        model: str,
        effort: str,
        prior: int | None = None,
        expected_recipe_revision: str | None = None,
        run: bool = False,
        preview: str | None = None,
    ) -> dict[str, Any]:
        if kind not in {"pr", "local", "staged", "branch", "stash"}:
            raise ValueError("Unknown review target.")
        reference = pr.normalize_pr_reference(target) if kind == "pr" else target.strip()
        if kind in ("local", "staged"):
            reference = kind
        if kind in ("branch", "stash") and not reference:
            raise ValueError("Specify the branch or stash to review.")
        if base and kind != "branch":
            raise ValueError("A base can only be selected for a branch review.")
        if recipe and not self._recipes_include(recipe):
            raise ValueError("Choose a recipe from this repository's list.")
        prior_identity = None
        if prior is not None:
            prior_identity = self._follow_up_identity(self._run(prior))
            if kind != "pr" and prior_identity is not None:
                raise ValueError("A pull request follow-up requires a PR target.")
            if kind == "pr" and prior_identity is None:
                raise ValueError(f"Run {prior} is not a completed pull request review.")
            if kind != "pr" and self._local_follow_up(self._run(prior)) is None:
                raise ValueError(f"Run {prior} is not a completed review of this checkout.")
        options = {
            "target": reference,
            **({"kind": kind, "base": base} if kind != "pr" else {}),
            "recipe": recipe,
            "tool": tool,
            "model": model,
            "effort": effort,
            "prior": prior,
        }
        recipe = self._recipe_ref(recipe)
        capability = self.tools.get(tool)
        if tool and capability is None:
            raise ValueError("Choose an installed AI tool.")
        if model and (not capability or not capability["takes_model"]):
            raise ValueError("The selected tool does not take a model override.")
        if effort and (not capability or effort not in capability["efforts"]):
            raise ValueError("The selected tool does not support that effort.")
        overrides = {k: v for k, v in {"tool": tool, "model": model, "effort": effort}.items() if v}
        with self.lock:
            review = self._tab(tab)
            if review.job["status"] in _BUSY:
                raise ValueError("This tab already has a review or preflight running.")
            previous = None
            if preview is not None:
                if review.prepared is None or review.job.get("preview") != preview:
                    raise ValueError("The selected preview belongs to another tab or was replaced.")
                previous = review.prepared.plan
            review.prepared = None
            review.execution = None
            cancel = review.cancel = Event()
            review.job = {
                "status": "checking",
                "launching": run,
                "preview": secrets.token_urlsafe(16),
                "options": options,
            }
            self._spawn(
                review,
                lambda: self._preflight(
                    review,
                    cancel,
                    reference,
                    recipe,
                    overrides,
                    prior,
                    prior_identity,
                    expected_recipe_revision,
                    kind,
                    base,
                    run,
                    previous,
                ),
            )
            return review.snapshot()

    def _spawn(self, tab: ReviewTab, task: Callable[[], None]) -> None:
        # A stopped lookup can still be unwinding when the tab is reused or closed.
        self._workers = {worker for worker in self._workers if worker.is_alive()}
        tab.worker = Thread(target=task, daemon=False)
        tab.worker.start()
        self._workers.add(tab.worker)

    def _pr_config(
        self,
        target: ReviewTarget,
        *,
        recipe_ref: str | None = None,
        overrides: dict[str, Any] | None = None,
        expected_recipe_revision: str | None = None,
        loaded_recipe: LoadedRecipe | None = None,
    ) -> ResolvedRunConfig:
        return loader.resolve_run_config(
            repo_root=self.root,
            trusted_source=target.trusted_source,
            cross_repository=target.cross_repository,
            include_launch_snapshot=True,
            recipe_ref=recipe_ref,
            loaded_recipe=loaded_recipe,
            expected_recipe_revision=expected_recipe_revision,
            overrides={**(overrides or {}), "post": "draft" if target.kind == "pr" else "never"},
            lens_drafts=True,
        )

    def _preflight(
        self,
        tab: ReviewTab,
        cancel: Event,
        reference: str,
        recipe: str,
        overrides: dict[str, str],
        prior: int | None = None,
        prior_identity: PullRequestIdentity | None = None,
        expected_recipe_revision: str | None = None,
        kind: str = "pr",
        base: str = "",
        run: bool = False,
        previous: Plan | None = None,
    ) -> None:
        if cancel.is_set():
            return
        try:
            if kind in ("local", "staged"):
                target = local.resolve(self.root, staged_only=kind == "staged")
            elif kind == "branch":
                target = branch.resolve(self.root, reference, base or None)
            elif kind == "stash":
                target = stash.resolve(self.root, reference)
            else:
                target = pr.resolve(self.root, reference)
            if cancel.is_set():
                return
            scope = _preview_scope(self.root, kind, target) if not run else None
            with self.lock:
                if cancel.is_set():
                    return
                if scope is not None:
                    tab.job["scope"] = scope
            message = ""
            if prior_identity is not None:
                message = _follow_up_message(prior, prior_identity, target.pull_request)
            elif prior is not None:
                reviewed = Plan.model_validate(store.read_json(self._run(prior).plan)).target
                message = _local_follow_up_message(prior, reviewed.diff_sha256, target)
            config = self._pr_config(
                target,
                recipe_ref=recipe or None,
                expected_recipe_revision=expected_recipe_revision,
                overrides=overrides,
            )
            # Like the CLI, a follow-up can still check earlier findings when the diff is empty.
            if target.is_empty() and prior is None:
                with self.lock:
                    if not cancel.is_set():
                        tab.job.update(status="empty", message="No changes to review.")
                return
            plan, inputs = build_plan(
                repo_root=self.root,
                target=target,
                config=config,
                prior=None if prior is None else str(prior),
            )
            brief = _plan_brief(plan)
            if config.provider_notice:
                brief["access"].append(config.provider_notice)
            if not plan.refusals and not run:
                brief["estimate"] = estimate(self.root, plan)
            refresh = describe_refresh(previous.plan_id, previous.dump(), plan) if previous else ""
            with self.lock:
                if cancel.is_set():
                    return
                tab.execution = Execution(plan)
                tab.job.update(
                    plan=render_plan(plan), brief=brief, message=message, refresh=refresh
                )
                if plan.refusals:
                    tab.job.update(status="refused")
                    return
                prepared = PreparedReview(target, config, plan, inputs)
                if not run:
                    tab.prepared = prepared
                    tab.job.update(status="ready")
                    return
                tab.job.update(status="starting", progress="Preparing the reviewed snapshot")
                tab.execution.start()
        except (RuntimeError, OSError, ValueError) as exc:
            with self.lock:
                if not cancel.is_set():
                    tab.job.update(status="failed", message=str(exc))
            return
        self._review(tab, prepared)

    @staticmethod
    def _run_pr_identity(
        run: store.RunFolder, state: dict[str, Any] | None = None
    ) -> PullRequestIdentity | None:
        state = run.read_state() if state is None else state
        kind = str(state.get("target", "")).partition(":")[0]
        if kind in {"branch", "local", "staged", "stash"}:
            return None
        try:
            return post.pr_identity_from_run(run)
        except (store.StoreError, KeyError, TypeError, ValueError):
            return None

    def _follow_up_identity(self, run: store.RunFolder) -> PullRequestIdentity | None:
        """Return the PR a completed run reviewed, or None when it cannot anchor a follow-up."""
        state = store.listed_run_state(run)
        if state.get("status") != "done":
            return None
        return self._run_pr_identity(run, state)

    def _local_follow_up(self, run: store.RunFolder) -> dict[str, str] | None:
        """Return the target that holds the fixes for a completed local review."""
        if store.listed_run_state(run).get("status") != "done":
            return None
        target = Plan.model_validate(store.read_json(run.plan)).target
        if target.kind == "local":
            # A fix for staged changes can still be unstaged, so look at all of them.
            return {"kind": "local", "target": "", "base": ""}
        if target.kind == "branch":
            return {"kind": "branch", "target": target.label, "base": target.base or ""}
        return None

    def follow_up_kind(self, run_id: int) -> str | None:
        """Say whether a new review can recheck this run: of its ``pr`` or the ``local`` code."""
        with contextlib.suppress(store.StoreError, ValueError):
            run = self._run(run_id)
            if self._follow_up_identity(run):
                return "pr"
            if self._local_follow_up(run):
                return "local"
        return None

    def follow_up(self, run_id: int, tab_id: int) -> dict[str, Any]:
        """Preview a review of the current code that rechecks this run's findings."""
        run = self._run(run_id)
        identity = self._follow_up_identity(run)
        checkout = None if identity else self._local_follow_up(run)
        if identity is None and checkout is None:
            raise ValueError(f"Run {run_id} is not a completed review that can be rechecked.")
        with self.lock:
            job = self._tab(tab_id).job
            previous = job.get("options") if job.get("run") == run_id else None
        if isinstance(previous, dict):
            # Keep the PR reference and settings chosen for the reviewed run.
            choices = {
                key: str(previous.get(key) or "")
                for key in ("target", "recipe", "tool", "model", "effort")
            }
        else:
            plan = store.read_json(run.plan)
            recipe = str(plan.get("recipe") or "") if isinstance(plan, dict) else ""
            choices = {
                "target": "",
                "recipe": recipe if recipe and self._recipes_include(recipe) else "",
                "tool": "",
                "model": "",
                "effort": "",
            }
        if checkout is not None:
            choices.update(checkout)
        else:
            choices["target"] = choices["target"] or pr_url(identity)
        return self.preview(tab=tab_id, prior=run_id, **choices)

    def pr_status(self, run_id: int) -> dict[str, Any]:
        """Compare a PR run's reviewed commits with the pull request's current commits."""
        run = self._run(run_id)
        identity = post.pr_identity_from_run(run)
        if identity is None:
            raise ValueError(f"Run {run_id} did not review a pull request.")
        head, base = walk.fetch_current_commits(self.root, identity)
        head_moved = head != identity.reviewed_head_sha
        # A run reviewed against another comparison base never matched the PR's own base.
        base_moved = identity.comparison_base_sha is None and base != identity.reviewed_base_sha
        return {
            "pull_request": f"{identity.base_nwo}#{identity.number}",
            "reviewed_head": identity.reviewed_head_sha,
            "current_head": head,
            "head_moved": head_moved,
            "base_moved": base_moved,
            "moved": head_moved or base_moved,
        }

    def start(self, tab_id: int, preview: str) -> dict[str, Any]:
        """Recheck the selected options once, just like a direct start."""
        with self.lock:
            tab = self._tab(tab_id)
            if tab.prepared is None or tab.job.get("preview") != preview:
                raise ValueError("The selected preview belongs to another tab or was replaced.")
            options = tab.job["options"]
        return self.prepare(tab=tab_id, run=True, preview=preview, **options)

    def _review(self, tab: ReviewTab, prepared: PreparedReview) -> None:
        try:
            folder = pipeline.prepare_run(
                repo_root=self.root,
                target=prepared.target,
                config=prepared.config,
                plan=prepared.plan,
                inputs=prepared.inputs,
            )
        except (RuntimeError, OSError, ValueError) as exc:
            self._update(tab, status="failed", message=str(exc))
            return
        self._update(tab, run=folder.id)
        self._execute(tab, folder, target=prepared.target, config=prepared.config)

    def resume(self, run_id: int, tab_id: int | None = None) -> dict[str, Any]:
        """Continue an incomplete run in a tab, reusing its completed stages."""
        run = self._run(run_id)
        plan = self._resume_plan(run)
        if plan is None:
            raise ValueError("Only a failed, partial, stopped, or interrupted review can resume.")
        saved_plan = Plan.model_validate(plan)
        target = plan.get("target")
        pull_request = target.get("pull_request") if isinstance(target, dict) else None
        number = pull_request.get("number") if isinstance(pull_request, dict) else None
        recipe = str(plan.get("recipe") or "")
        summary = saved_plan.target
        kind = summary.kind
        if kind == "local" and summary.label.startswith("staged changes on "):
            kind = "staged"
        options = {
            "target": str(number) if number else summary.label,
            **(
                {"kind": kind, "base": summary.base if kind == "branch" else ""}
                if not number
                else {}
            ),
            "recipe": recipe if recipe and self._recipes_include(recipe) else "",
            "tool": "",
            "model": "",
            "effort": "",
        }
        with self.lock:
            if self.closed:
                raise ValueError("Magoo is shutting down.")
            reused = None if tab_id is None else self._tab(tab_id)
            if reused is not None and reused.job["status"] in _BUSY:
                raise ValueError("This tab already has a review or preflight running.")
            if any(
                item.job.get("run") == run_id and item.job["status"] in _BUSY
                for item in self.tabs.values()
            ):
                raise ValueError(f"Run {run_id} is already running in another tab.")
            job: dict[str, Any] = {"options": options}
            if reused is not None and reused.job.get("run") == run_id:
                job.update(
                    {key: reused.job[key] for key in ("options", "plan") if key in reused.job}
                )
            tab = reused or self._new_tab()
            tab.prepared = None
            tab.cancel = Event()
            tab.job = {
                **job,
                "status": "starting",
                "run": run_id,
                "progress": f"Resuming run {run_id} from its completed stages",
            }
            tab.execution = Execution(saved_plan)
            tab.execution.start()
            self._spawn(tab, lambda: self._execute(tab, run, resume=True))
            return tab.snapshot()

    def _execute(self, tab: ReviewTab, run: store.RunFolder, **options: Any) -> None:
        with self.lock:
            if not tab.cancel.is_set():
                tab.job.update(status="running")
        try:
            result = pipeline.execute_run(
                run,
                cancel=tab.cancel,
                on_seat=lambda event: self._seat(tab, event),
                **options,
            )
            state = run.read_state()
            self._update(
                tab,
                status="done" if result.trustworthy else state.get("status", "failed"),
                message=state.get("reason") or "",
                receipts=result.receipts,
                exit_code=result.exit_code,
                resumable=self.resumable(run.id),
            )
        except (RuntimeError, OSError, ValueError) as exc:
            self._update(tab, status="failed", message=str(exc), resumable=self.resumable(run.id))

    def stop(self, tab_id: int) -> dict[str, Any]:
        with self.lock:
            tab = self._tab(tab_id)
            if tab.job["status"] not in {"starting", "running"} and not (
                tab.job["status"] == "checking" and tab.job.get("launching")
            ):
                raise ValueError("No review is running in this tab.")
            tab.cancel.set()
            if tab.job["status"] == "checking":
                tab.job.update(status="stopped", message="Review stopped before launch.")
            else:
                tab.job.update(status="stopping", progress="Waiting for the review to stop")
            return tab.snapshot()

    def ask_context(self, page: session.Page) -> dict[str, Any]:
        # Use already-fetched PR metadata. Opening Ask never waits on GitHub.
        snapshot = self._pr_status_snapshot
        live = snapshot.statuses["pull_requests"] if snapshot else {}
        return session.page_context(self.root, page, live)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.terminal.close()
            for tab in self.tabs.values():
                tab.cancel.set()
        for worker in self._workers:
            worker.join()
        with self.delivery_lock:
            self.pending.clear()

    def decide_finding(
        self, run_id: int, finding_id: str, action: Literal["resolve", "reopen"]
    ) -> None:
        with self.delivery_lock:
            run = self._run(run_id)
            load_completed_outcome(run)
            record_decision(run, finding_id, action)
            self.pending.pop(run_id, None)

    def report(self, run_id: int, *, embedded: bool = False, local_links: bool = False) -> str:
        run = self._run(run_id)
        plan = Plan.model_validate(store.read_json(run.plan))
        state = store.listed_run_state(run)
        verification_error = ""
        try:
            outcome = load_completed_outcome(run)
        except FindingError as exc:
            outcome = None
            verification_error = str(exc)
        receipts = None
        with contextlib.suppress(store.StoreError, ValueError):
            receipts = RunReceipts.model_validate(store.read_json(run.receipts))
        return render_html(
            run,
            plan,
            receipts,
            outcome,
            usage=pipeline.session_usage_summary(run) if outcome is not None else None,
            run_state=state,
            incomplete_reason=verification_error,
            embedded=embedded,
            checkout=self.root if local_links else None,
        )

    def report_fragment(self, run_id: int) -> str:
        """Return the report's reading column for the workspace page."""
        document = self.report(run_id, embedded=True, local_links=True)
        main = re.search(r"<main>(.*)</main>", document, re.DOTALL)
        if main is None:
            raise ValueError("The report could not be shown.")
        extras = re.search(r"<div id='copy-status'.*<script>", document, re.DOTALL)
        extra = extras.group(0).removesuffix("<script>") if extras else ""
        posting = (
            " data-posting-available"
            if re.search(r"<body[^>]*data-posting-available", document)
            else ""
        )
        return (
            f"<div class='report-mount embedded' data-run='{run_id}'{posting}>"
            f"{main.group(1)}{extra}</div>"
        )

    def drafts(self, run_id: int) -> dict[str, Any]:
        run = self._run(run_id)
        cap, items = post.load_draft_review(run)
        identity = post.pr_identity_from_run(run)
        assert identity is not None
        outcome = load_completed_outcome(run)
        held = {item.finding.id: item.reason for item in outcome.held_back}
        approval_summary = summary.render_review_summary(
            run,
            Plan.model_validate(store.read_json(run.plan)),
            outcome,
            event="APPROVE",
            reviewed_commit=identity.reviewed_head_sha,
        )
        delivery = run.read_state().get("delivery")
        recorded = delivery if isinstance(delivery, dict) else {}
        last_post: dict[str, Any] = next(
            (
                entry
                for entry in reversed(post.previous_posts(run))
                if (entry.get("base_nwo"), entry.get("pr"), entry.get("hostname", "github.com"))
                == (identity.base_nwo, identity.number, identity.hostname)
            ),
            {},
        )
        warning = (
            "A submission could not be confirmed. Check the PR before retrying."
            if isinstance(delivery, dict) and delivery.get("status") == "unconfirmed"
            else ""
        )
        receipt = recorded if recorded.get("status") == "posted" else last_post
        preselected_count = 0
        serialized_comments: list[dict[str, Any]] = []
        for finding, item in items:
            default_selected = (
                not receipt
                and finding.id not in held
                and finding.priority in post.DEFAULT_DRAFT_PRIORITIES
                and preselected_count < cap
            )
            if default_selected:
                preselected_count += 1
            serialized_comments.append(
                {
                    "id": finding.id,
                    "title": finding.title,
                    "priority": finding.priority,
                    "preselected": default_selected,
                    "held_reason": held.get(finding.id),
                    "placement": f"{item.path}:{item.line}"
                    if isinstance(item, walk.DraftComment)
                    else "Review body note",
                    "body": item.body,
                }
            )
        applied_ids = {
            str(rec.get("discussion_id"))
            for rec in pipeline.load_revisions(run)
            if rec.get("gate_passed")
        }
        discussions_by_id: dict[str, list[dict[str, Any]]] = {}
        for disc in pipeline.load_discussions(run):
            entry = _discussion_for_browser(disc, outcome)
            entry["applied"] = disc.discussion_id in applied_ids
            discussions_by_id.setdefault(disc.finding_id, []).append(entry)
        return {
            "cap": cap,
            "destination": f"{identity.base_nwo}#{identity.number}",
            "url": pr_url(identity),
            "head": identity.reviewed_head_sha,
            "posting_available": identity.comparison_base_sha is None,
            "warning": warning,
            "posted_at": receipt.get("at"),
            "posted_event": receipt.get("event"),
            "posted_items": receipt.get("items"),
            "comments": serialized_comments,
            "manual_resolutions": outcome.manual_resolutions,
            "discussions": discussions_by_id,
            "approval_summary": {
                "markdown": approval_summary,
                "html": render_markdown(approval_summary),
            },
        }

    def overlaps(self, run_id: int) -> dict[str, Any]:
        run = self._run(run_id)
        return post.load_thread_overlaps(run, repo_root=self.root)

    def discuss(
        self,
        run_id: int,
        finding_id: str,
        *,
        question: str = "",
        current_draft: str = "",
        thread_context: str = "",
    ) -> dict[str, Any]:
        run = self._run(run_id)
        disc = pipeline.run_discuss(
            run,
            finding_id,
            question=question,
            current_draft=current_draft or None,
            thread_context=thread_context,
        )
        return _discussion_for_browser(disc, load_completed_outcome(run))

    def apply_revision(self, run_id: int, finding_id: str, discussion_id: str) -> dict[str, Any]:
        run = self._run(run_id)
        result = pipeline.apply_finding_revision(run, finding_id, discussion_id=discussion_id)
        with self.delivery_lock:
            self.pending.pop(run_id, None)
        return result

    def preview_post(
        self,
        run_id: int,
        bodies: dict[str, str],
        review_body: str,
        event: walk.ReviewEvent = "COMMENT",
        replies: dict[str, dict[str, str]] | None = None,
        summary: bool = False,
    ) -> dict[str, Any]:
        clean_replies = replies or {}
        with self.delivery_lock:
            if self.closed:
                raise ValueError("Magoo is shutting down.")
            self.pending.pop(run_id, None)
            result = self._post(
                run_id,
                bodies,
                review_body,
                event=event,
                replies=clean_replies,
                preview_only=True,
                summary=summary,
            )
            if result.get("needs_confirmation"):
                token = secrets.token_urlsafe(24)
                self.pending[run_id] = PostPreview(
                    token,
                    bodies,
                    clean_replies,
                    review_body,
                    result["event"],
                    result["digest"],
                    summary,
                )
                return {**result, "approval": token}
            return result

    def confirm_post(self, run_id: int, token: str) -> dict[str, Any]:
        with self.delivery_lock:
            if self.closed:
                raise ValueError("Magoo is shutting down.")
            preview = self.pending.get(run_id)
            if preview is None or preview.token != token:
                raise ValueError("Preview the current batch before posting.")
            del self.pending[run_id]
            return self._post(
                run_id,
                preview.bodies,
                preview.review_body,
                event=preview.event,
                replies=preview.replies,
                confirm_digest=preview.digest,
                summary=preview.summary,
            )

    def cancel_post(self, run_id: int, token: str) -> None:
        with self.delivery_lock:
            preview = self.pending.get(run_id)
            if preview is not None and preview.token == token:
                del self.pending[run_id]

    def _post(
        self,
        run_id: int,
        bodies: dict[str, str],
        review_body: str,
        *,
        event: walk.ReviewEvent = "COMMENT",
        replies: dict[str, dict[str, str]] | None = None,
        preview_only: bool = False,
        confirm_digest: str | None = None,
        summary: bool = False,
    ) -> dict[str, Any]:
        run = self._run(run_id)
        reply_targets = {fid: entry["thread_id"] for fid, entry in (replies or {}).items()}
        reply_bodies = {fid: entry["body"] for fid, entry in (replies or {}).items()}
        try:
            result = post.execute_post(
                run,
                repo_root=self.root,
                finding_ids=list(bodies),
                edited_bodies=bodies,
                review_body=review_body,
                event=event,
                reply_targets=reply_targets or None,
                reply_bodies=reply_bodies or None,
                preview_only=preview_only,
                confirm_digest=confirm_digest,
                summary=summary,
                summary_only=summary and event == "COMMENT" and not bodies and not replies,
            )
            if result.get("posted"):
                posted_at = store.now()
                with contextlib.suppress(OSError, store.StoreError):
                    run.update_state(
                        delivery={
                            "at": posted_at,
                            "mode": "browser",
                            "status": "posted",
                            "event": result.get("event", event),
                            "items": result["items"],
                            "audit_error": result.get("audit_error"),
                        }
                    )
                result["posted_at"] = posted_at
            return result
        except post.PostServiceError as exc:
            if exc.status == "unconfirmed":
                # Preserve the warning on refresh and in the portable report.
                with contextlib.suppress(OSError, store.StoreError):
                    run.update_state(
                        delivery={
                            "at": store.now(),
                            "mode": "browser",
                            "status": exc.status,
                            "error": str(exc),
                        }
                    )
                return {"status": exc.status, "message": str(exc)}
            raise
