"""Opt-in interactive TUI launcher for Magoo v2 targets, recipes, seats, and options."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeAlias

import typer

from magoo.cli import options as opt
from magoo.engine.catalog import model_supports_effort
from magoo.method.lenses import LENSES
from magoo.ui.console import console

_KNOWN_COMPANIES: tuple[str, ...] = (
    "anthropic",
    "openai",
    "google",
    "amazon",
    "microsoft",
    "github",
    "cursor",
    "xai",
)


@dataclass(frozen=True)
class PullRequestTarget:
    reference: str
    base: str | None

    def display(self) -> str:
        suffix = f" against {self.base}" if self.base else ""
        label = f"#{self.reference}" if self.reference.isdigit() else self.reference
        return f"Pull request {label}{suffix}"


@dataclass(frozen=True)
class LocalTarget:
    staged: bool

    def display(self) -> str:
        return "Staged local changes" if self.staged else "All local changes"


@dataclass(frozen=True)
class BranchTarget:
    ref: str
    base: str | None

    def display(self) -> str:
        suffix = f" against {self.base}" if self.base else ""
        return f"Branch or commit {self.ref}{suffix}"


@dataclass(frozen=True)
class StashTarget:
    ref: str

    def display(self) -> str:
        return f"Stash {self.ref}"


SelectedTarget: TypeAlias = PullRequestTarget | LocalTarget | BranchTarget | StashTarget


@dataclass(frozen=True)
class GlobalToolOverride:
    tool: str | None = None
    model: str | None = None
    effort: str | None = None

    def display(self) -> str:
        if not self.tool and not self.model and not self.effort:
            return "Recipe default"
        parts = [self.tool or "recipe tool"]
        if self.model:
            parts.append(self.model)
        if self.effort:
            parts.append(f"effort={self.effort}")
        return " / ".join(parts)


@dataclass(frozen=True)
class StageOverrides:
    baseline_tool: str | None = None
    baseline_model: str | None = None
    baseline_effort: str | None = None
    reviewers: tuple[str, ...] = ()
    claim_challenger_tool: str | None = None
    claim_challenger_model: str | None = None
    claim_challenger_effort: str | None = None
    rigor: str | None = None
    reconciler_tool: str | None = None
    reconciler_model: str | None = None
    reconciler_effort: str | None = None
    final_challenger_tool: str | None = None
    final_challenger_model: str | None = None
    final_challenger_effort: str | None = None
    seat_options: tuple[str, ...] = ()

    def display(self) -> str:
        bits: list[str] = []
        if self.baseline_tool or self.baseline_model or self.baseline_effort:
            bits.append(
                f"baseline={self.baseline_tool or 'auto'}"
                + (f":{self.baseline_model}" if self.baseline_model else "")
                + (f"({self.baseline_effort})" if self.baseline_effort else "")
            )
        if self.reviewers:
            bits.append(f"{len(self.reviewers)} custom reviewer(s)")
        if (
            self.claim_challenger_tool
            or self.claim_challenger_model
            or self.claim_challenger_effort
            or self.rigor
        ):
            bits.append(
                f"claim challenger={self.claim_challenger_tool or 'recipe'}"
                + (f"[{self.rigor}]" if self.rigor else "")
            )
        if self.reconciler_tool or self.reconciler_model or self.reconciler_effort:
            bits.append(f"reconciler={self.reconciler_tool or 'recipe'}")
        if (
            self.final_challenger_tool
            or self.final_challenger_model
            or self.final_challenger_effort
        ):
            bits.append(f"final challenger={self.final_challenger_tool or 'recipe'}")
        if self.seat_options:
            bits.append(f"{len(self.seat_options)} resource override(s)")
        return ", ".join(bits) if bits else "Inherit recipe seats"


@dataclass(frozen=True)
class ScopeOptions:
    lens: tuple[str, ...] = ()
    weight: tuple[str, ...] = ()
    instruction: tuple[str, ...] = ()
    context: tuple[str, ...] = ()
    no_auto_context: bool = False
    extra_repos: tuple[Path, ...] = ()
    release_context: str | None = None

    def display(self) -> str:
        bits: list[str] = []
        if self.lens:
            bits.append(f"lenses={','.join(self.lens)}")
        if self.weight:
            bits.append(f"weight={','.join(self.weight)}")
        if self.instruction:
            bits.append(f"{len(self.instruction)} instruction(s)")
        if self.context:
            bits.append(f"{len(self.context)} context")
        if self.no_auto_context:
            bits.append("auto-discovery off")
        if self.extra_repos:
            bits.append(f"{len(self.extra_repos)} sibling repo(s)")
        if self.release_context:
            bits.append(f"release={self.release_context}")
        return ", ".join(bits) if bits else "Default (all lenses)"


@dataclass(frozen=True)
class ReportingOptions:
    min_priority: str | None = None
    confidence: int | None = None
    max_findings: int | None = None
    verbosity: str | None = None
    timeout: int | None = None

    def display(self) -> str:
        bits: list[str] = []
        if self.min_priority:
            bits.append(f">={self.min_priority}")
        if self.confidence is not None:
            bits.append(f"conf>={self.confidence}")
        if self.max_findings is not None:
            bits.append(f"max={self.max_findings}")
        if self.verbosity:
            bits.append(self.verbosity)
        if self.timeout is not None:
            bits.append(f"timeout={self.timeout}s")
        return ", ".join(bits) if bits else "Inherit recipe defaults"


@dataclass(frozen=True)
class DeliveryOptions:
    post: str | None = None
    max_comments: int | None = None
    keep_worktree: bool | None = None

    def display(self) -> str:
        bits: list[str] = []
        if self.post:
            bits.append(f"post={self.post}")
        if self.max_comments is not None:
            bits.append(f"max_comments={self.max_comments}")
        if self.keep_worktree:
            bits.append("keep-worktree")
        return ", ".join(bits) if bits else "Inherit (draft)"


def start(
    repo: opt.RepoOpt = Path("."),
    tool: opt.Tool = None,
    model: opt.Model = None,
    effort: opt.Effort = None,
) -> None:
    """Interactively choose a target, recipe, seats, and options, preview the plan, then run."""
    from crossby.services.confirm import ConfirmField, confirm_defaults
    from crossby.ui import prompts

    from magoo import store
    from magoo.engine import catalog
    from magoo.engine.plan import PlanError, build_plan, render_plan
    from magoo.git.repo import GitError, get_repo_root
    from magoo.recipes.loader import ConfigError, resolve_run_config
    from magoo.targets.pr import GhError

    if not prompts.is_tty():
        console.error(
            "`magoo start` requires an interactive terminal. "
            "Use `magoo pr`, `magoo local`, `magoo branch`, or `magoo stash` with explicit flags."
        )
        raise typer.Exit(2)

    try:
        repo_root = get_repo_root(repo.resolve())
    except (GitError, OSError) as exc:
        console.error(str(exc))
        raise typer.Exit(3) from exc

    installed = [t for t in catalog.tools() if t["installed"]]
    if not installed:
        console.error(
            "No installed headless AI tool found. Install a Crossby-supported CLI and try again."
        )
        raise typer.Exit(1)

    target = _prompt_target()
    recipe = _prompt_recipe(repo_root)
    global_override = (
        GlobalToolOverride(tool=tool, model=model, effort=effort)
        if any((tool, model, effort))
        else _prompt_global_override(installed)
    )
    past_runs = store.run_ids(repo_root)

    fields = [
        ConfirmField(
            name="target",
            label="Target",
            current_value=target,
            explicit=False,
            change_fn=lambda _cur, _st: {"target": _prompt_target()},
            render_value=lambda val: val.display(),
        ),
        ConfirmField(
            name="recipe",
            label="Recipe",
            current_value=recipe,
            explicit=False,
            change_fn=lambda cur, _st: {"recipe": _prompt_recipe(repo_root, current=cur)},
            render_value=lambda val: str(val),
        ),
        ConfirmField(
            name="global_override",
            label="Global tool / model / effort",
            current_value=global_override,
            explicit=False,
            change_fn=lambda _cur, _st: {"global_override": _prompt_global_override(installed)},
            render_value=lambda val: val.display(),
        ),
        ConfirmField(
            name="stage_seats",
            label="Stage & lens seats",
            current_value=StageOverrides(),
            explicit=False,
            change_fn=lambda cur, _st: {"stage_seats": _prompt_stage_overrides(cur, installed)},
            render_value=lambda val: val.display(),
        ),
        ConfirmField(
            name="scope",
            label="Scope & context",
            current_value=ScopeOptions(),
            explicit=False,
            change_fn=lambda cur, _st: {"scope": _prompt_scope(cur)},
            render_value=lambda val: val.display(),
        ),
        ConfirmField(
            name="prior",
            label="Prior run",
            current_value=None,
            explicit=False,
            change_fn=lambda _cur, _st: {"prior": _prompt_prior(past_runs)},
            render_value=lambda val: f"#{val}" if val else "None (fresh review)",
        ),
        ConfirmField(
            name="providers",
            label="Provider allowlist",
            current_value=None,
            explicit=False,
            change_fn=lambda _cur, _st: {"providers": _prompt_providers()},
            render_value=lambda val: ", ".join(val) if val else "Inherit recipe",
        ),
        ConfirmField(
            name="reporting",
            label="Reporting & timeout",
            current_value=ReportingOptions(),
            explicit=False,
            change_fn=lambda cur, _st: {"reporting": _prompt_reporting(cur)},
            render_value=lambda val: val.display(),
        ),
        ConfirmField(
            name="delivery",
            label="Delivery & worktree",
            current_value=DeliveryOptions(),
            explicit=False,
            change_fn=lambda cur, _st: {"delivery": _prompt_delivery(cur)},
            render_value=lambda val: val.display(),
        ),
    ]
    selection: dict[str, Any] = confirm_defaults(fields, title="Review configuration")

    sel_target: SelectedTarget = selection["target"]
    sel_recipe: str = str(selection["recipe"])
    sel_global: GlobalToolOverride = selection["global_override"]
    sel_stages: StageOverrides = selection["stage_seats"]
    sel_scope: ScopeOptions = selection["scope"]
    sel_prior: str | None = selection["prior"]
    sel_providers: tuple[str, ...] | None = selection["providers"]
    sel_reporting: ReportingOptions = selection["reporting"]
    sel_delivery: DeliveryOptions = selection["delivery"]

    overrides = _collect_overrides(
        global_override=sel_global,
        stages=sel_stages,
        scope=sel_scope,
        providers=sel_providers,
        reporting=sel_reporting,
        delivery=sel_delivery,
    )

    # Preflight preview before spending tokens.
    try:
        resolved_target = _resolve_target_obj(repo_root, sel_target)
        if resolved_target.is_empty() and sel_prior is None:
            console.warn(f"Nothing to review in {resolved_target.label}.")
            return
        config = resolve_run_config(
            repo_root=repo_root,
            trusted_source=resolved_target.trusted_source,
            cross_repository=resolved_target.cross_repository,
            include_launch_snapshot=True,
            recipe_ref=sel_recipe,
            overrides=overrides,
        )
        plan, _inputs = build_plan(
            repo_root=repo_root,
            target=resolved_target,
            config=config,
            prior=sel_prior,
        )
    except (ConfigError, PlanError, GitError, GhError, OSError) as exc:
        console.error(str(exc))
        raise typer.Exit(3) from exc

    console.untrusted(render_plan(plan))
    console.empty()

    if plan.refusals:
        console.error("Plan refused. Adjust your recipe or tool/provider overrides.")
        raise typer.Exit(2)

    if not prompts.confirm("Start this review?", default=True):
        console.info("Review cancelled.")
        return

    store.record_shown(repo_root, plan.plan_id)
    _delegate(
        repo=repo,
        target=sel_target,
        recipe=sel_recipe,
        global_override=sel_global,
        stages=sel_stages,
        scope=sel_scope,
        prior=sel_prior,
        plan_id=plan.plan_id,
        providers=sel_providers,
        reporting=sel_reporting,
        delivery=sel_delivery,
    )


def _prompt_target() -> SelectedTarget:
    from crossby.ui import prompts

    selected = prompts.select(
        "Select review target",
        ["Local changes", "Pull request", "Branch or commit", "Stash"],
    )
    if selected == 0:
        mode = prompts.select("Select local changes", ["All changes", "Staged only"])
        return LocalTarget(staged=mode == 1)
    if selected == 1:
        from magoo.targets.pr import GhError, normalize_pr_reference

        while True:
            raw = prompts.input_prompt("Pull request number or GitHub URL")
            try:
                reference = normalize_pr_reference(raw)
            except GhError as exc:
                console.error(str(exc))
                continue
            base = prompts.input_prompt("Base ref (optional)", allow_empty=True).strip() or None
            return PullRequestTarget(reference=reference, base=base)
    if selected == 2:
        while True:
            ref = prompts.input_prompt("Branch or commit-ish").strip()
            if ref:
                base = prompts.input_prompt("Base ref (optional)", allow_empty=True).strip() or None
                return BranchTarget(ref=ref, base=base)
            console.error("Branch or commit-ish is required.")
    ref = prompts.input_prompt("Stash ref", default="stash@{0}").strip() or "stash@{0}"
    return StashTarget(ref=ref)


def _prompt_recipe(repo_root: Path, *, current: str | None = None) -> str:
    from crossby.ui import prompts

    from magoo.recipes.loader import RecipeError, list_recipes, load_recipe, trusted_tree_for_head

    tree = trusted_tree_for_head(repo_root)
    grouped = list_recipes(repo_root, trusted_tree=tree)
    named_recipes = [*grouped["starters"], *grouped["user"], *grouped["project"]]
    all_recipes = list(dict.fromkeys(named_recipes))
    hints: list[str] = []
    for name in all_recipes:
        try:
            loaded = load_recipe(repo_root, name, trusted_tree=tree)
            hints.append(loaded.recipe.description or loaded.source)
        except RecipeError:
            hints.append("")
    all_recipes.extend(grouped["drafts"])
    hints.extend("Local draft from the working tree" for _ in grouped["drafts"])
    default_name = current if current in all_recipes else "standard"
    default_idx = all_recipes.index(default_name) if default_name in all_recipes else 0
    idx = int(prompts.select("Select review recipe", all_recipes, default=default_idx, hints=hints))
    return all_recipes[idx]


def _pick_tool_model_effort(
    title_prefix: str,
    installed: list[dict[str, Any]],
    *,
    allow_unset: bool = True,
) -> tuple[str | None, str | None, str | None]:
    from crossby.ui import prompts

    choices = [f"{t['name']} ({t['id']})" for t in installed]
    if allow_unset:
        choices.insert(0, "Use recipe tool, model, and effort")
    idx = prompts.select(f"{title_prefix}: AI tool", choices, default=0)
    if allow_unset and idx == 0:
        return None, None, None
    tool_info = installed[idx - 1 if allow_unset else idx]
    tool_id = str(tool_info["id"])

    model_id: str | None = None
    models = list(tool_info.get("models") or [])
    if models:
        m_choices = [
            "Use recipe or Magoo default model",
            *[str(m["id"]) for m in models],
            "Custom model ID...",
        ]
        m_idx = prompts.select(f"{title_prefix}: model for {tool_info['name']}", m_choices)
        if m_idx == len(m_choices) - 1:
            model_id = prompts.input_prompt("Model ID", allow_empty=True).strip() or None
        elif m_idx > 0:
            model_id = m_choices[m_idx]
    elif tool_info.get("takes_model"):
        model_id = (
            prompts.input_prompt(
                f"{title_prefix}: model ID for {tool_info['name']} (optional)",
                allow_empty=True,
            ).strip()
            or None
        )

    effort_val: str | None = None
    efforts = list(tool_info.get("efforts") or [])
    if efforts and model_supports_effort(tool_id, model_id):
        e_choices = ["Recipe default effort", *efforts]
        e_idx = prompts.select(f"{title_prefix}: reasoning effort", e_choices, default=0)
        effort_val = None if e_idx == 0 else str(e_choices[e_idx])

    return tool_id, model_id, effort_val


def _prompt_global_override(installed: list[dict[str, Any]]) -> GlobalToolOverride:
    tool_id, model_id, effort_val = _pick_tool_model_effort("Review", installed, allow_unset=True)
    return GlobalToolOverride(tool=tool_id, model=model_id, effort=effort_val)


def _prompt_stage_overrides(
    current: StageOverrides, installed: list[dict[str, Any]]
) -> StageOverrides:
    from crossby.ui import prompts

    state = current
    while True:
        choice = prompts.select(
            "Stage & lens seat overrides",
            [
                "Done",
                "Blind baseline (inherit / custom tool)",
                "Add custom per-lens reviewer (--reviewer)",
                f"Clear custom reviewers ({len(state.reviewers)} configured)",
                "Claim challenger (tool / model / effort / rigor)",
                "Stage 3 reconciler (tool / model / effort)",
                "Final challenger (tool / model / effort)",
                "Add seat resource override (--seat-options)",
                f"Clear seat resource overrides ({len(state.seat_options)} configured)",
                "Reset all stage overrides",
            ],
            default=0,
        )
        if choice == 0:
            return state
        if choice == 1:
            b_mode = prompts.select(
                "Blind baseline",
                ["Inherit recipe", "Custom tool/model"],
                default=0,
            )
            if b_mode == 0:
                state = replace(
                    state,
                    baseline_tool=None,
                    baseline_model=None,
                    baseline_effort=None,
                )
            else:
                bt, bm, be = _pick_tool_model_effort("Blind baseline", installed, allow_unset=False)
                state = replace(
                    state,
                    baseline_tool=bt,
                    baseline_model=bm,
                    baseline_effort=be,
                )
        elif choice == 2:
            lens_mode = prompts.select(
                "Seat lenses", ["All 9 lenses", "Select specific lenses"], default=1
            )
            if lens_mode == 0:
                lenses_str = "all"
            else:
                lens_list = list(LENSES)
                idxs = prompts.multi_select("Select lenses for this reviewer", lens_list)
                if not idxs:
                    continue
                lenses_str = ",".join(lens_list[i] for i in idxs)
            st, sm, se = _pick_tool_model_effort(
                f"Reviewer ({lenses_str})", installed, allow_unset=False
            )
            assert st is not None
            spec = f"{lenses_str}:{st}"
            if sm or se:
                spec += f":{sm or ''}"
                if se:
                    spec += f":{se}"
            state = replace(state, reviewers=(*state.reviewers, spec))
        elif choice == 3:
            state = replace(state, reviewers=())
        elif choice == 4:
            ct, cm, ce = _pick_tool_model_effort("Claim challenger", installed, allow_unset=True)
            rigor_opts = ["Inherit rigor", "standard", "strict"]
            r_idx = prompts.select("Claim challenger rigor", rigor_opts, default=0)
            rigor = None if r_idx == 0 else rigor_opts[r_idx]
            state = replace(
                state,
                claim_challenger_tool=ct,
                claim_challenger_model=cm,
                claim_challenger_effort=ce,
                rigor=rigor,
            )
        elif choice == 5:
            st, sm, se = _pick_tool_model_effort("Reconciler", installed, allow_unset=True)
            state = replace(
                state,
                reconciler_tool=st,
                reconciler_model=sm,
                reconciler_effort=se,
            )
        elif choice == 6:
            ft, fm, fe = _pick_tool_model_effort("Final challenger", installed, allow_unset=True)
            state = replace(
                state,
                final_challenger_tool=ft,
                final_challenger_model=fm,
                final_challenger_effort=fe,
            )
        elif choice == 7:
            value = prompts.input_prompt("Seat options (SEAT=JSON)", allow_empty=True).strip()
            if value:
                state = replace(state, seat_options=(*state.seat_options, value))
        elif choice == 8:
            state = replace(state, seat_options=())
        elif choice == 9:
            state = StageOverrides()


def _prompt_scope(current: ScopeOptions) -> ScopeOptions:
    from crossby.ui import prompts

    state = current
    while True:
        choice = prompts.select(
            "Scope & context options",
            [
                "Done",
                "Scope to specific lenses (--lens)",
                "Weight lenses more heavily (--weight)",
                "Add focus instruction (--instruction)",
                "Add team context text or file (--context)",
                "Add related sibling repository (--repo)",
                "Release context (hotfix / routine / low-stakes)",
                f"Automatic context discovery ({'off' if state.no_auto_context else 'on'})",
                "Reset scope options",
            ],
            default=0,
        )
        if choice == 0:
            return state
        if choice == 1:
            lens_list = list(LENSES)
            idxs = prompts.multi_select("Scope review to lenses (empty = all)", lens_list)
            state = replace(state, lens=tuple(lens_list[i] for i in idxs))
        elif choice == 2:
            lens_list = list(LENSES)
            idxs = prompts.multi_select("Weight lenses (additive)", lens_list)
            state = replace(state, weight=tuple(lens_list[i] for i in idxs))
        elif choice == 3:
            text = prompts.input_prompt("Focus instruction", allow_empty=True).strip()
            if text:
                state = replace(state, instruction=(*state.instruction, text))
        elif choice == 4:
            text = prompts.input_prompt("Context text or file path", allow_empty=True).strip()
            if text:
                state = replace(state, context=(*state.context, text))
        elif choice == 5:
            raw = prompts.input_prompt("Sibling repository path", allow_empty=True).strip()
            if raw:
                state = replace(state, extra_repos=(*state.extra_repos, Path(raw)))
        elif choice == 6:
            opts = ["Infer automatically", "hotfix", "routine", "low-stakes"]
            r_idx = prompts.select("Release context", opts, default=0)
            state = replace(state, release_context=None if r_idx == 0 else opts[r_idx])
        elif choice == 7:
            state = replace(state, no_auto_context=not state.no_auto_context)
        elif choice == 8:
            state = ScopeOptions()


def _prompt_prior(past_runs: list[int]) -> str | None:
    from crossby.ui import prompts

    if not past_runs:
        console.info("No previous runs recorded for this repository yet.")
        return None
    recent = list(reversed(past_runs[-10:]))
    choices = ["None (fresh review)", "last (most recent run)", *[f"Run #{rid}" for rid in recent]]
    idx = prompts.select("Compare against prior run (--prior)", choices, default=0)
    if idx == 0:
        return None
    if idx == 1:
        return "last"
    return str(recent[idx - 2])


def _prompt_providers() -> tuple[str, ...] | None:
    from crossby.ui import prompts

    mode = prompts.select(
        "Provider company allowlist (--providers)",
        ["Inherit recipe", "Allow any provider (`any`)", "Select specific companies"],
        default=0,
    )
    if mode == 0:
        return None
    if mode == 1:
        return ("any",)
    comp_list = list(_KNOWN_COMPANIES)
    idxs = prompts.multi_select("Allowed provider companies", comp_list)
    if not idxs:
        return None
    return tuple(comp_list[i] for i in idxs)


def _prompt_reporting(current: ReportingOptions) -> ReportingOptions:
    from crossby.ui import prompts

    pri_opts = ["Inherit", "P0", "P1", "P2", "P3"]
    p_def = pri_opts.index(current.min_priority) if current.min_priority in pri_opts else 0
    p_idx = prompts.select("Minimum reported priority", pri_opts, default=p_def)
    min_priority = None if p_idx == 0 else pri_opts[p_idx]

    conf_raw = prompts.input_prompt(
        "Confidence floor 0-100 (blank = inherit)",
        default="" if current.confidence is None else str(current.confidence),
        allow_empty=True,
    ).strip()
    confidence = max(0, min(100, int(conf_raw))) if conf_raw.isdigit() else None

    max_raw = prompts.input_prompt(
        "Max findings, 0=uncapped (blank = inherit)",
        default="" if current.max_findings is None else str(current.max_findings),
        allow_empty=True,
    ).strip()
    max_findings = int(max_raw) if max_raw.isdigit() else None

    verb_opts = ["Inherit", "concise", "standard", "detailed"]
    v_def = verb_opts.index(current.verbosity) if current.verbosity in verb_opts else 0
    v_idx = prompts.select("Verbosity", verb_opts, default=v_def)
    verbosity = None if v_idx == 0 else verb_opts[v_idx]

    to_raw = prompts.input_prompt(
        "Per-turn timeout in seconds (blank = inherit)",
        default="" if current.timeout is None else str(current.timeout),
        allow_empty=True,
    ).strip()
    timeout = int(to_raw) if to_raw.isdigit() and int(to_raw) > 0 else None

    return ReportingOptions(
        min_priority=min_priority,
        confidence=confidence,
        max_findings=max_findings,
        verbosity=verbosity,
        timeout=timeout,
    )


def _prompt_delivery(current: DeliveryOptions) -> DeliveryOptions:
    from crossby.ui import prompts

    post_opts = ["Inherit (draft)", "never", "draft", "walk"]
    p_def = post_opts.index(current.post) if current.post in post_opts else 0
    p_idx = prompts.select("PR comment delivery", post_opts, default=p_def)
    post = None if p_idx == 0 else post_opts[p_idx]

    mc_raw = prompts.input_prompt(
        "Max PR comments (blank = inherit)",
        default="" if current.max_comments is None else str(current.max_comments),
        allow_empty=True,
    ).strip()
    max_comments = int(mc_raw) if mc_raw.isdigit() and int(mc_raw) > 0 else None

    keep = prompts.confirm(
        "Keep disposable worktree on disk after run?",
        default=bool(current.keep_worktree),
    )
    return DeliveryOptions(
        post=post,
        max_comments=max_comments,
        keep_worktree=True if keep else None,
    )


def _resolve_target_obj(repo_root: Path, target: SelectedTarget) -> Any:
    if isinstance(target, PullRequestTarget):
        from magoo.targets import pr as pr_target

        return pr_target.resolve(repo_root, target.reference, target.base)
    if isinstance(target, LocalTarget):
        from magoo.targets import local as local_target

        return local_target.resolve(repo_root, staged_only=target.staged)
    if isinstance(target, BranchTarget):
        from magoo.targets import branch as branch_target

        return branch_target.resolve(repo_root, target.ref, target.base)
    from magoo.targets import stash as stash_target

    return stash_target.resolve(repo_root, target.ref)


def _collect_overrides(
    *,
    global_override: GlobalToolOverride,
    stages: StageOverrides,
    scope: ScopeOptions,
    providers: tuple[str, ...] | None,
    reporting: ReportingOptions,
    delivery: DeliveryOptions,
) -> dict[str, Any]:
    return opt.collect(
        tool=global_override.tool,
        model=global_override.model,
        effort=global_override.effort,
        baseline_tool=stages.baseline_tool,
        baseline_model=stages.baseline_model,
        baseline_effort=stages.baseline_effort,
        claim_challenger_tool=stages.claim_challenger_tool,
        claim_challenger_model=stages.claim_challenger_model,
        claim_challenger_effort=stages.claim_challenger_effort,
        reconciler_tool=stages.reconciler_tool,
        reconciler_model=stages.reconciler_model,
        reconciler_effort=stages.reconciler_effort,
        final_challenger_tool=stages.final_challenger_tool,
        final_challenger_model=stages.final_challenger_model,
        final_challenger_effort=stages.final_challenger_effort,
        reviewer=list(stages.reviewers) or None,
        seat_options=list(stages.seat_options) or None,
        providers=list(providers) if providers else None,
        rigor=stages.rigor,
        lens=list(scope.lens) or None,
        weight=list(scope.weight) or None,
        instruction=list(scope.instruction) or None,
        context=list(scope.context) or None,
        no_auto_context=scope.no_auto_context,
        extra_repos=list(scope.extra_repos) or None,
        release_context=scope.release_context,
        min_priority=reporting.min_priority,
        confidence=reporting.confidence,
        max_findings=reporting.max_findings,
        verbosity=reporting.verbosity,
        post=delivery.post,
        max_comments=delivery.max_comments,
        timeout=reporting.timeout,
        keep_worktree=delivery.keep_worktree,
    )


def _delegate(
    *,
    repo: Path,
    target: SelectedTarget,
    recipe: str,
    global_override: GlobalToolOverride,
    stages: StageOverrides,
    scope: ScopeOptions,
    prior: str | None,
    plan_id: str,
    providers: tuple[str, ...] | None,
    reporting: ReportingOptions,
    delivery: DeliveryOptions,
) -> None:
    from magoo.cli.review import review_branch, review_local, review_pr, review_stash

    common = _collect_overrides(
        global_override=global_override,
        stages=stages,
        scope=scope,
        providers=providers,
        reporting=reporting,
        delivery=delivery,
    )
    common.update(repo=repo, recipe=recipe, plan_id=plan_id, prior=prior)
    if isinstance(target, PullRequestTarget):
        review_pr(number=target.reference, base=target.base, **common)
    elif isinstance(target, LocalTarget):
        review_local(staged=target.staged, **common)
    elif isinstance(target, BranchTarget):
        review_branch(branch=target.ref, base=target.base, **common)
    else:
        review_stash(ref=target.ref, **common)
