"""Shared CLI flags across target review commands, ``check``, and ``explain``."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from inspect import Parameter, signature
from pathlib import Path
from typing import Annotated, Any

import typer

from magoo.method.lenses import LENSES
from magoo.recipes.loader import starter_names

RepoOpt = Annotated[
    Path,
    typer.Option("--repo-path", "-C", help="Repository to read from. Never written to."),
]


def _pr_reference(value: str) -> str:
    from magoo.targets.pr import GhError, normalize_pr_reference

    try:
        return normalize_pr_reference(value)
    except GhError as exc:
        raise typer.BadParameter(str(exc)) from exc


PullRequestRef = Annotated[
    str,
    typer.Argument(metavar="PR", help="PR number or full GitHub PR URL.", callback=_pr_reference),
]


# --- Recipe & role overrides ----------------------------------------------

RecipeOpt = Annotated[
    str | None,
    typer.Option(
        "--recipe",
        "-r",
        "--preset",
        "-p",
        help=f"Recipe name or YAML path. Built-in recipes: {', '.join(starter_names())}.",
    ),
]

Tool = Annotated[
    str | None,
    typer.Option(
        "--tool",
        "-t",
        help="Override tool for recipe seats. Set tools on ad-hoc reviewers with --reviewer.",
    ),
]
Model = Annotated[
    str | None,
    typer.Option(
        "--model",
        "-m",
        help="Override model for recipe seats. Set models on ad-hoc reviewers with --reviewer.",
    ),
]
Effort = Annotated[
    str | None,
    typer.Option("--effort", "-e", help="Reasoning effort: low, medium, high, xhigh, max."),
]

BaselineTool = Annotated[
    str | None,
    typer.Option("--baseline-tool", help="Override AI tool for the blind baseline pass."),
]
BaselineModel = Annotated[
    str | None,
    typer.Option("--baseline-model", help="Override model for the blind baseline pass."),
]
BaselineEffort = Annotated[
    str | None,
    typer.Option("--baseline-effort", help="Override reasoning effort for the blind baseline."),
]
NoBaseline = Annotated[
    bool | None,
    typer.Option("--no-baseline", hidden=True),
]

ClaimChallengerTool = Annotated[
    str | None,
    typer.Option(
        "--claim-challenger-tool",
        "--challenge-tool",
        help="Override AI tool for the claim challenger.",
    ),
]
ClaimChallengerModel = Annotated[
    str | None,
    typer.Option(
        "--claim-challenger-model",
        "--challenge-model",
        help="Override model for the claim challenger.",
    ),
]
ClaimChallengerEffort = Annotated[
    str | None,
    typer.Option(
        "--claim-challenger-effort",
        "--challenge-effort",
        help="Override effort for the claim challenger.",
    ),
]
ReconcilerTool = Annotated[
    str | None,
    typer.Option(
        "--reconciler-tool", "--synthesizer-tool", help="Override AI tool for Stage 3 reconciler."
    ),
]
ReconcilerModel = Annotated[
    str | None,
    typer.Option(
        "--reconciler-model", "--synthesizer-model", help="Override model for Stage 3 reconciler."
    ),
]
ReconcilerEffort = Annotated[
    str | None,
    typer.Option(
        "--reconciler-effort",
        "--synthesizer-effort",
        help="Override effort for Stage 3 reconciler.",
    ),
]
FinalChallengerTool = Annotated[
    str | None,
    typer.Option(
        "--final-challenger-tool",
        "--final-challenge-tool",
        help="Override AI tool for the Phase 9 final challenger.",
    ),
]
FinalChallengerModel = Annotated[
    str | None,
    typer.Option(
        "--final-challenger-model",
        "--final-challenge-model",
        help="Override model for the Phase 9 final challenger.",
    ),
]
FinalChallengerEffort = Annotated[
    str | None,
    typer.Option(
        "--final-challenger-effort",
        "--final-challenge-effort",
        help="Override effort for the Phase 9 final challenger.",
    ),
]
SeatOptions = Annotated[
    list[str] | None,
    typer.Option(
        "--seat-options",
        help=(
            "Set seat resources as SEAT=JSON with instructions, skills, mcp, or "
            "search_commands. Repeatable."
        ),
    ),
]
ReviewerOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--reviewer",
        "--seat",
        help=(
            "Ad-hoc reviewer LENSES:TOOL[:MODEL[:EFFORT]] (replaces recipe reviewers). Repeatable."
        ),
    ),
]
ProvidersOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--providers",
        help=(
            "Restrict allowed provider companies (comma-separated or repeatable), "
            "e.g. openai,anthropic (or `any`)."
        ),
    ),
]
RequireBaselineIsolation = Annotated[
    bool | None,
    typer.Option(
        "--require-baseline-isolation/--no-require-baseline-isolation",
        help="Require the Phase 0 baseline backend to block reads outside its workspace.",
    ),
]
Rigor = Annotated[
    str | None,
    typer.Option(
        "--rigor",
        help=(
            "standard | strict. Strict requires a concrete code trigger "
            "for every confirmed finding."
        ),
    ),
]

# --- Scope & Context ------------------------------------------------------

Lens = Annotated[
    list[str] | None,
    typer.Option(
        "--lens",
        help=(
            "Scope review to specific lens(es). Repeatable. One of: "
            f"{', '.join(LENSES)}, or a committed project lens."
        ),
    ),
]
Weight = Annotated[
    list[str] | None,
    typer.Option(
        "--weight",
        "-w",
        help=(
            "Weight lenses more heavily (additive). Repeatable. One of: "
            f"{', '.join(LENSES)}, or a committed project lens."
        ),
    ),
]
Instruction = Annotated[
    list[str] | None,
    typer.Option(
        "--instruction",
        "-i",
        help="Extra focus during review, both challenges, and reconciliation. Repeatable.",
    ),
]
Context = Annotated[
    list[str] | None,
    typer.Option(
        "--context",
        help="Explicit team conventions: literal text or host file path. Repeatable.",
    ),
]
NoAutoContext = Annotated[
    bool,
    typer.Option("--no-auto-context", help="Skip automatic discovery of trusted REVIEW.md files."),
]
ExtraRepos = Annotated[
    list[Path] | None,
    typer.Option(
        "--repo",
        help="Git repository root to pin as read-only evidence. Repeatable.",
    ),
]
ReleaseContextOpt = Annotated[
    str | None,
    typer.Option("--release-context", help="hotfix | routine | low-stakes."),
]

# --- Reporting & Delivery -------------------------------------------------

MinPriority = Annotated[
    str | None,
    typer.Option("--min-priority", help="Lowest priority to report: P0, P1, P2, P3."),
]
Confidence = Annotated[
    int | None,
    typer.Option(
        "--confidence", min=0, max=100, help="Hold back findings scored below this (0-100)."
    ),
]
MaxFindings = Annotated[
    int | None,
    typer.Option(
        "--max-findings",
        min=0,
        help="Cap reported findings (0 = uncapped; P0 never dropped).",
    ),
]
VerbosityOpt = Annotated[
    str | None,
    typer.Option("--verbosity", help="concise | standard | detailed."),
]
Post = Annotated[
    str | None,
    typer.Option("--post", help="never | draft | walk | auto."),
]
MaxComments = Annotated[
    int | None,
    typer.Option("--max-comments", min=1, help="Cap comments in a posted PR review."),
]

# --- Iteration & Execution ------------------------------------------------

Prior = Annotated[
    str | None,
    typer.Option("--prior", help="Earlier run to check against: run number or `last`."),
]
PlanId = Annotated[
    str | None,
    typer.Option("--plan", help="Verify plan ID matches `magoo check` before running."),
]
Timeout = Annotated[
    int | None,
    typer.Option("--timeout", min=1, max=21600, help="Per-turn timeout in seconds."),
]
KeepWorktree = Annotated[
    bool | None,
    typer.Option("--keep-worktree", help="Retain the disposable worktree on disk for inspection."),
]
Json = Annotated[
    bool,
    typer.Option("--json", help="Emit one JSON document on stdout. Implies --post never."),
]


def collect(**kwargs: Any) -> dict[str, Any]:
    """Drop unset CLI options so project/user/recipe layers remain intact."""
    out: dict[str, Any] = {}
    for key, value in kwargs.items():
        if value is None:
            continue
        if isinstance(value, list) and not value:
            continue
        out[key] = value
    return out


def _review_overrides(
    tool: Tool = None,
    model: Model = None,
    effort: Effort = None,
    baseline_tool: BaselineTool = None,
    baseline_model: BaselineModel = None,
    baseline_effort: BaselineEffort = None,
    no_baseline: NoBaseline = None,
    claim_challenger_tool: ClaimChallengerTool = None,
    claim_challenger_model: ClaimChallengerModel = None,
    claim_challenger_effort: ClaimChallengerEffort = None,
    reconciler_tool: ReconcilerTool = None,
    reconciler_model: ReconcilerModel = None,
    reconciler_effort: ReconcilerEffort = None,
    final_challenger_tool: FinalChallengerTool = None,
    final_challenger_model: FinalChallengerModel = None,
    final_challenger_effort: FinalChallengerEffort = None,
    reviewer: ReviewerOpt = None,
    capacity_candidate: Annotated[
        list[str] | None,
        typer.Option(
            "--capacity-candidate",
            help="Repeat TOOL:MODEL[:EFFORT] for one auto-selected reviewer.",
        ),
    ] = None,
    seat_options: SeatOptions = None,
    providers: ProvidersOpt = None,
    require_baseline_isolation: RequireBaselineIsolation = None,
    rigor: Rigor = None,
    lens: Lens = None,
    weight: Weight = None,
    instruction: Instruction = None,
    context: Context = None,
    no_auto_context: NoAutoContext = False,
    extra_repos: ExtraRepos = None,
    release_context: ReleaseContextOpt = None,
    min_priority: MinPriority = None,
    confidence: Confidence = None,
    max_findings: MaxFindings = None,
    verbosity: VerbosityOpt = None,
    post: Post = None,
    max_comments: MaxComments = None,
    timeout: Timeout = None,
    keep_worktree: KeepWorktree = None,
) -> dict[str, Any]:
    return collect(**locals())


_REVIEW_OPTIONS = signature(_review_overrides, eval_str=True).parameters


def with_review_options(command: Callable[..., None]) -> Callable[..., None]:
    """Expose shared options to Typer and pass their normalized values as `overrides`."""
    original = signature(command, eval_str=True)
    parameters = [p for p in original.parameters.values() if p.kind != Parameter.KEYWORD_ONLY]
    controls = {
        p.name: p.replace(kind=Parameter.POSITIONAL_OR_KEYWORD)
        for p in original.parameters.values()
        if p.kind == Parameter.KEYWORD_ONLY and p.name != "overrides"
    }
    parameters.extend(
        p for name, p in _REVIEW_OPTIONS.items() if name not in {"timeout", "keep_worktree"}
    )
    keep_worktree = _REVIEW_OPTIONS["keep_worktree"]
    if "plan_id" in controls:
        # Review has always put the plan options before timeout and retention.
        parameters.extend((controls.pop("prior"), controls.pop("plan_id")))
    else:
        keep_worktree = keep_worktree.replace(default=False)
    parameters.extend((_REVIEW_OPTIONS["timeout"], keep_worktree, *controls.values()))
    exposed = original.replace(parameters=parameters)

    @wraps(command)
    def invoke(*args: Any, **kwargs: Any) -> None:
        bound = exposed.bind(*args, **kwargs)
        bound.apply_defaults()
        values = bound.arguments
        overrides = _review_overrides(**{name: values.pop(name) for name in _REVIEW_OPTIONS})
        command(**values, overrides=overrides)

    # Typer reads both the signature and the function's resolved type annotations.
    vars(invoke)["__signature__"] = exposed
    invoke.__annotations__ = {p.name: p.annotation for p in parameters}
    invoke.__annotations__["return"] = exposed.return_annotation
    return invoke


def replay_review_options(overrides: dict[str, Any]) -> list[str]:
    """Serialize the same options for the review command shown by `magoo check`."""
    scalars: list[str] = []
    switches: list[str] = []
    repeated: list[str] = []
    for name in _REVIEW_OPTIONS:
        value = overrides.get(name)
        flag = "--repo" if name == "extra_repos" else f"--{name.replace('_', '-')}"
        if isinstance(value, bool):
            if value:
                switches.append(flag)
            elif name == "require_baseline_isolation":
                switches.append(f"--no-{flag[2:]}")
        elif isinstance(value, list):
            for item in value:
                repeated.extend((flag, str(item)))
        elif value is not None:
            scalars.extend((flag, str(value)))
    return scalars + switches + repeated
