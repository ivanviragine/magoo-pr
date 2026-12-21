"""Preflight planning — inspect seats, routes, restrictions, and plan_id without calling models."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
from collections.abc import Callable, Mapping
from math import ceil
from pathlib import Path
from typing import Any, Literal, cast

from crossby import api
from crossby.api import (
    AIToolID,
    AskRequest,
    CliBackend,
    EffortLevel,
    MCPServerConfig,
    RestrictionChannel,
)
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_serializer

from magoo import store
from magoo.engine import catalog, routes
from magoo.engine.capacity import (
    CAPACITY_MODEL_SOURCE,
    capacity_rank,
    capacity_summary,
    eligible_capacity,
)
from magoo.engine.workspaces import owned_seat_workspace, review_directory
from magoo.findings.evidence import FindingError, load_completed_outcome
from magoo.git.trusted import TrustedTree, TrustedTreeError, normalize_tree_path
from magoo.project_lenses import LensError, assigned_library_lenses
from magoo.recipes.models import (
    AgentConfig,
    PostMode,
    ResolvedRunConfig,
    Reviewer,
    Rigor,
    role_label,
)
from magoo.targets.base import ReviewTarget, TrustedSource
from magoo.targets.ci import CIStatus

FULL_PHASES_VERSION = 3
PLAN_VERSION = FULL_PHASES_VERSION
ATTEMPTS_PER_TURN = 2
_AUTO_TIMEOUT_SECONDS_PER_KIB = 12
_AUTO_TIMEOUT_CEILING_SECONDS = 90 * 60
READ_ONLY = frozenset({RestrictionChannel.FILE_EDITS, RestrictionChannel.SHELL_WRITES})
MCP_FILE = ".mcp.json"
_MATERIAL_FIELDS = ("intent", "patch", "files", "omissions", "untracked", "ci_snapshot")

PreflightFn = Callable[..., api.PreflightReport]


class PlanError(RuntimeError):
    """A plan could not be assembled."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanSeat(_Model):
    id: str
    stage: str  # baseline, reviewer, challenger, synthesizer, or final-challenge
    tool: str
    model: str | None = None
    model_source: str | None = None
    effort: str | None = None
    lenses: list[str] = Field(default_factory=list)
    lens_instructions: dict[str, str] = Field(default_factory=dict)
    family: str | None = None
    companies: list[str] = Field(default_factory=list)
    route_source: str | None = None
    route_notice: str | None = None
    version: str | None = None
    restrictions: dict[str, str] = Field(default_factory=dict)
    search_commands: bool = False
    skills: list[str] = Field(default_factory=list)
    mcp: list[str] = Field(default_factory=list)

    @property
    def label(self) -> str:
        return self.id if self.stage == "reviewer" else role_label(self.stage)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = cast(dict[str, Any], handler(self))
        if not data.get("lens_instructions"):
            data.pop("lens_instructions", None)
        return data


class PlanTargetSummary(_Model):
    kind: str
    label: str
    slug: str
    base: str
    files_changed: int
    diff_sha256: str
    checkout_revision: str | None = None
    base_revision: str | None = None
    material_digest: str = ""
    omissions: int = 0
    ci_status: CIStatus = "missing"
    pull_request: dict[str, Any] | None = None


class PlanLens(_Model):
    """A project checklist saved with the plan that used it."""

    id: str
    heading: str
    instructions: str


class Plan(_Model):
    version: int = PLAN_VERSION
    plan_id: str = ""
    root: str
    recipe: str
    recipe_source: str
    repo_workspace: Literal["owned"] | None = None
    combine_challenge_and_classify: bool = False
    challenger_rigor: Rigor | None = None
    target: PlanTargetSummary
    seats: list[PlanSeat]
    custom_lenses: list[PlanLens] = Field(default_factory=list)
    companies: list[str]
    providers: list[str] | None = None
    provider_overrides: dict[str, list[str] | None] = Field(default_factory=dict)
    require_baseline_isolation: bool = False
    turn_timeout: float
    auto_turn_timeout: bool = False
    max_sessions: int
    prior: int | None = None
    scoped_lenses: list[str] = Field(default_factory=list)
    related_repositories: list[dict[str, str]] = Field(default_factory=list)
    inputs_digest: str = ""
    mcp_digests: dict[str, str] = Field(default_factory=dict)
    reporting: dict[str, Any] = Field(default_factory=dict)
    post: PostMode = "draft"
    keep_worktree: bool | None = None
    refusals: list[str] = Field(default_factory=list)
    # Quota readings explain the proposal. The approved identity pins the final seat.
    _capacity_options: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @property
    def capacity_options(self) -> list[dict[str, Any]]:
        return self._capacity_options

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = cast(dict[str, Any], handler(self))
        if not data.get("custom_lenses"):
            data.pop("custom_lenses", None)
        return data

    @property
    def requires_full_phases(self) -> bool:
        return self.version >= FULL_PHASES_VERSION

    def seat(self, seat_id: str) -> PlanSeat:
        for item in self.seats:
            if item.id == seat_id:
                return item
        raise KeyError(f"Unknown seat {seat_id}")

    def providers_for(self, seat_id: str) -> list[str] | None:
        return self.provider_overrides.get(seat_id, self.providers)

    def final_challenge_seat(self) -> PlanSeat:
        for item in self.seats:
            if item.stage == "final-challenge":
                return item
        # Original version-3 plans ran Phase 9 with the claim challenger.
        return self.seat("challenger")

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class SkillResource(_Model):
    base64_data: str
    execute_bits: int = Field(default=0, ge=0, le=0o111)

    @classmethod
    def from_bytes(cls, data: bytes, mode: int) -> SkillResource:
        return cls(base64_data=base64.b64encode(data).decode("ascii"), execute_bits=mode & 0o111)

    def to_bytes(self) -> bytes:
        return base64.b64decode(self.base64_data, validate=True)

    @model_serializer
    def _serialize(self) -> dict[str, str | int]:
        saved: dict[str, str | int] = {"base64_data": self.base64_data}
        # Keep existing plan digests stable for snapshots without executable bits.
        if self.execute_bits:
            saved["execute_bits"] = self.execute_bits
        return saved


class PlanInputs(_Model):
    """Captured instructions, skills, and context frozen at plan time."""

    instructions: dict[str, str] = Field(default_factory=dict)
    skills: dict[str, dict[str, dict[str, SkillResource | str]]] = Field(default_factory=dict)
    mcp_defs: dict[str, dict[str, dict[str, Any]]] = Field(default_factory=dict, exclude=True)
    context: list[str] = Field(default_factory=list)
    user_instructions: list[str] = Field(default_factory=list)
    weight: list[str] = Field(default_factory=list)
    release_context: str | None = None


def _hash_plan(plan: Plan) -> str:
    body = plan.dump()
    body.pop("plan_id", None)
    return _digest(body)[:12]


def _digest(data: Any) -> str:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def capture_target_material(target: ReviewTarget) -> dict[str, Any]:
    """Freeze the review inputs shared by approval and worktree reconstruction."""
    return {
        "intent": target.intent,
        "patch": {"b64": base64.b64encode(target.patch).decode("ascii")} if target.patch else None,
        "files": list(target.files),
        "omissions": [
            {"path": str(item.relative_path), "reason": item.reason} for item in target.omissions
        ],
        "untracked": [
            {
                "path": str(snap.relative_path),
                "mode": snap.mode,
                "b64": base64.b64encode(snap.data).decode("ascii"),
            }
            for snap in target.untracked
        ],
        "ci_snapshot": (
            target.ci_snapshot.model_dump(mode="json") if target.ci_snapshot is not None else None
        ),
    }


def _canonical_material(material: dict[str, Any]) -> dict[str, Any]:
    """Extract approval-hashed target material, omitting volatile CI fetch timestamps."""
    fields = {field: material.get(field) for field in _MATERIAL_FIELDS}
    ci_raw = fields.get("ci_snapshot")
    if isinstance(ci_raw, dict):
        fields["ci_snapshot"] = {k: v for k, v in ci_raw.items() if k != "fetched_at"}
    return fields


def verify_target_material(plan: Plan, metadata: dict[str, Any], diff: str) -> None:
    """Refuse a changed or incomplete snapshot before giving it to an agent."""
    if not plan.target.material_digest:
        return  # Saved runs written before target material was bound to the plan.
    actual_fields = _canonical_material(metadata)
    actual = _digest(actual_fields)
    legacy_match = (
        actual_fields.get("ci_snapshot") is None
        and _digest({k: v for k, v in actual_fields.items() if k != "ci_snapshot"})
        == plan.target.material_digest
    )
    if (actual != plan.target.material_digest and not legacy_match) or store.sha256(
        diff.encode()
    ) != plan.target.diff_sha256:
        raise PlanError("Saved review material differs from the approved plan. Start a new review.")


def _load_mcp_definitions(root: Path) -> dict[str, MCPServerConfig]:
    path = root / MCP_FILE
    if not path.is_file():
        return {}
    try:
        declared = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
    except (OSError, ValueError, AttributeError) as exc:
        raise PlanError(f"{MCP_FILE} cannot be read: {exc}") from None
    if not isinstance(declared, dict):
        raise PlanError(f"`mcpServers` in {MCP_FILE} is not a JSON object.")
    out: dict[str, MCPServerConfig] = {}
    for name, entry in declared.items():
        if not isinstance(entry, dict):
            raise PlanError(f"{MCP_FILE}: server {name} must be a JSON object.")
        if "url" in entry:
            out[name] = MCPServerConfig(
                url=entry["url"],
                transport=entry.get("type", "http"),
                headers=entry.get("headers", {}),
                env=entry.get("env", {}),
            )
        else:
            out[name] = MCPServerConfig(
                command=entry.get("command"),
                args=entry.get("args", []),
                env=entry.get("env", {}),
            )
    return out


def restore_mcp_definitions(plan: Plan, inputs: PlanInputs, root: Path) -> None:
    """Restore only the MCP definitions bound to the approved plan."""
    if plan.inputs_digest and _digest(inputs.model_dump(mode="json")) != plan.inputs_digest:
        raise PlanError("Captured review inputs changed. Start a new review plan.")
    if not any(seat.mcp for seat in plan.seats):
        return
    catalog = _load_mcp_definitions(root)
    for seat in plan.seats:
        for name in seat.mcp:
            server = catalog.get(name)
            definition = server.model_dump(mode="json") if server is not None else None
            if definition is None or _digest(definition) != plan.mcp_digests.get(name):
                raise PlanError(
                    f"{seat.label}: MCP server `{name}` changed or was not pinned. "
                    "Start a new review plan."
                )
            inputs.mcp_defs.setdefault(seat.id, {})[name] = definition


def _read_seat_skills(
    root: Path, seat_id: str, skill_paths: tuple[str, ...]
) -> dict[str, dict[str, SkillResource | str]]:
    found: dict[str, dict[str, SkillResource | str]] = {}
    for given in skill_paths:
        folder = (root / given).resolve()
        if not (folder / "SKILL.md").is_file():
            raise PlanError(f"{role_label(seat_id)}: skill `{given}` needs a SKILL.md.")
        files: dict[str, SkillResource | str] = {}
        for path in sorted(folder.rglob("*")):
            if path.is_symlink():
                raise PlanError(
                    f"{role_label(seat_id)}: skill `{given}` contains a symlink: {path.name}"
                )
            if path.is_file():
                files[path.relative_to(folder).as_posix()] = SkillResource.from_bytes(
                    path.read_bytes(), path.stat().st_mode
                )
        found[folder.name] = files
    return found


def _resolve_prior(root: Path, reference: str | None) -> int | None:
    if reference is None:
        return None
    if reference.strip().lower() in {"last", "latest"}:
        for run_id in reversed(store.run_ids(root)):
            folder = store.RunFolder(root, run_id)
            try:
                load_completed_outcome(folder)
            except FindingError:
                continue
            return run_id
        raise PlanError("No earlier completed Magoo run found for `--prior last`.")
    try:
        folder = store.find_run(root, reference)
        load_completed_outcome(folder)
    except (store.StoreError, FindingError) as exc:
        raise PlanError(str(exc)) from None
    return folder.id


def review_restrictions(
    tool: AIToolID,
    *,
    baseline: bool,
    require_baseline_isolation: bool = False,
    project: Path | None = None,
) -> frozenset[RestrictionChannel]:
    from crossby.ai_tools.hook_inspection import project_hook_sources

    required = READ_ONLY
    if baseline and (require_baseline_isolation or tool is AIToolID.CLAUDE):
        required = required | {RestrictionChannel.READS_OUTSIDE_WORKSPACE}
    # Keep the refusal for existing project hooks. Crossby 0.80 warns by default.
    if project is not None and not project_hook_sources(tool, project).clear:
        required = required | {RestrictionChannel.HOOKS}
    return required


def _lens_instructions(seat: AgentConfig, lenses: list[str]) -> dict[str, str]:
    """Checklists this reviewer replaces. Other stages have none."""
    if not isinstance(seat, Reviewer):
        return {}
    assigned = set(lenses)
    return {slug: text for slug, text in seat.lens_instructions.items() if slug in assigned}


def _preflight_seat(
    *,
    seat_id: str,
    stage: str,
    seat: AgentConfig,
    model_source: str | None,
    lenses: list[str],
    root: Path,
    timeout: float,
    preflight: PreflightFn,
    env: Mapping[str, str] | None,
    home: Path | None,
    refusals: list[str],
    inputs: PlanInputs,
    require_baseline_isolation: bool = False,
    capacity_check: Callable[[AskRequest], None] | None = None,
) -> PlanSeat:
    label = role_label(seat_id)
    lens_instructions = _lens_instructions(seat, lenses)
    tool_str = seat.tool or "claude"
    try:
        tool_id = AIToolID(tool_str)
    except ValueError:
        refusals.append(f"{label}: unknown Crossby tool `{tool_str}`.")
        return PlanSeat(
            id=seat_id,
            stage=stage,
            tool=tool_str,
            model=seat.model,
            model_source=model_source,
            effort=seat.effort,
            lenses=lenses,
            lens_instructions=lens_instructions,
        )

    effort_enum: EffortLevel | None = None
    if seat.effort:
        try:
            effort_enum = EffortLevel(seat.effort)
        except ValueError:
            refusals.append(f"{label}: unknown effort level `{seat.effort}`.")

    family: str | None = None
    companies: list[str] = []
    route_source: str | None = None
    route_notice: str | None = None
    try:
        found_route = routes.route(tool_id, seat.model, project=None, env=env, home=home)
        family = found_route.family
        companies = list(found_route.companies)
        route_source = found_route.source
        if stage != "baseline" and not (seat.skills or seat.mcp):
            with contextlib.suppress(routes.RouteError):
                project_route = routes.route(tool_id, seat.model, project=root, env=env, home=home)
                if set(project_route.companies) != set(companies):
                    previous = ", ".join(
                        routes.display(company) for company in project_route.companies
                    )
                    route_notice = f"Local project settings would route through {previous}."
    except routes.RouteError as exc:
        refusals.append(f"{label}: route cannot be determined: {exc}")

    version: str | None = None
    restrictions: dict[str, str] = {}
    try:
        if not seat.model:
            raise ValueError("Choose an explicit model for this review seat.")
        if effort_enum is not None:
            available = catalog.model_efforts(tool_id.value, seat.model)
            if effort_enum.value not in available:
                guidance = "Omit the effort override to use native effort."
                if available:
                    guidance += f" Available levels: {', '.join(available)}."
                raise ValueError(
                    f"Model {seat.model!r} cannot preserve effort={seat.effort!r}. {guidance}"
                )
        with contextlib.ExitStack() as stack:
            workspace: api.Workspace
            readable_dirs: tuple[Path, ...] = ()
            if stage == "baseline":
                workspace = api.ProjectWorkspace(path=stack.enter_context(review_directory(root)))
            else:
                workspace = stack.enter_context(
                    owned_seat_workspace(
                        seat_id=seat_id, tool=tool_id, checkout=root, inputs=inputs
                    )
                )
                readable_dirs = (root.resolve(),)
            probe = AskRequest(
                backend=CliBackend(tool=tool_id, model=seat.model, effort=effort_enum),
                prompt="preflight",
                workspace=workspace,
                timeout_seconds=timeout,
                require_blocked=review_restrictions(
                    tool_id,
                    baseline=stage == "baseline",
                    require_baseline_isolation=require_baseline_isolation,
                    project=workspace.path,
                ),
                readable_dirs=readable_dirs,
                allow_search_commands=seat.search_commands,
            )
            report = preflight(probe)
            if capacity_check is not None and not report.unmet and not refusals:
                capacity_check(probe)
        version = report.provenance.installed_version
        restrictions = {item.channel.value: item.state.value for item in report.restrictions}
        for item in report.unmet:
            detail = f": {item.mechanism}" if item.mechanism else ""
            if item.channel is RestrictionChannel.READS_OUTSIDE_WORKSPACE:
                refusals.append(
                    f"{label}: {tool_id.value} cannot verify outside-workspace read isolation "
                    f"(`{item.channel.value}` not blocked){detail}."
                )
            else:
                refusals.append(
                    f"{label}: {tool_id.value} cannot run read-only "
                    f"(`{item.channel.value}` not blocked){detail}."
                )
        if (
            stage == "baseline"
            and require_baseline_isolation
            and restrictions.get(RestrictionChannel.READS_OUTSIDE_WORKSPACE.value) != "enforced"
            and not any(
                item.channel is RestrictionChannel.READS_OUTSIDE_WORKSPACE for item in report.unmet
            )
        ):
            refusals.append(
                f"{label}: {tool_id.value} did not report verified outside-workspace read "
                "isolation (required by baseline isolation policy)."
            )
    except (api.AskError, api.WorkspaceError, OSError, ValueError) as exc:
        refusals.append(f"{label}: {tool_id.value} cannot run this seat: {exc}")

    return PlanSeat(
        id=seat_id,
        stage=stage,
        tool=tool_id.value,
        model=seat.model,
        model_source=model_source,
        effort=seat.effort,
        lenses=lenses,
        lens_instructions=lens_instructions,
        family=family,
        companies=companies,
        route_source=route_source,
        route_notice=route_notice,
        version=version,
        restrictions=dict(sorted(restrictions.items())),
        search_commands=seat.search_commands,
        skills=list(seat.skills),
        mcp=list(seat.mcp),
    )


def _reviewer_with_capacity(
    *,
    site: tuple[str, str, AgentConfig, list[str]],
    candidates: tuple[str, ...],
    allowed: tuple[str, ...] | None,
    root: Path,
    diff_lines: int,
    preflight: PreflightFn,
    timeout: float,
    inputs: PlanInputs,
    env: Mapping[str, str] | None,
    home: Path | None,
) -> tuple[PlanSeat | None, list[dict[str, Any]]]:
    seat_id, stage, seat, lenses = site
    eligible: list[tuple[api.CapacityPreview, PlanSeat]] = []
    options: list[dict[str, Any]] = []
    for spec in candidates:
        parts = [part.strip() for part in spec.split(":")]
        if len(parts) not in (2, 3) or not all(parts):
            raise PlanError(f"Invalid capacity candidate {spec!r}. Use TOOL:MODEL[:EFFORT].")
        tool, model = parts[:2]
        effort = parts[2] if len(parts) == 3 else None
        choice = seat.model_copy(update={"tool": tool, "model": model, "effort": effort})
        checks: list[api.CapacityPreview] = []
        refusals: list[str] = []

        def probe_capacity(
            request: AskRequest, *, results: list[api.CapacityPreview] = checks
        ) -> None:
            target = api.CapacityTarget(
                tool=request.backend.tool,
                model=request.backend.model or "",
                effort=request.backend.effort,
                working_dir=request.workspace.path,
                workflow="magoo.review.reviewer",
                diff_lines=diff_lines,
            )
            results.extend(api.preview_capacity((target,)))

        try:
            binding = routes.route(AIToolID(tool), model, project=None, env=env, home=home)
        except (ValueError, routes.RouteError) as exc:
            options.append({"candidate": spec, "reason": str(exc), "eligible": False})
            continue
        if allowed is not None and set(binding.companies).difference(allowed):
            options.append(
                {
                    "candidate": spec,
                    "reason": "Provider route is outside the allowlist.",
                    "eligible": False,
                }
            )
            continue
        candidate = _preflight_seat(
            seat_id=seat_id,
            stage=stage,
            seat=choice,
            model_source=CAPACITY_MODEL_SOURCE,
            lenses=lenses,
            root=root,
            timeout=timeout,
            preflight=preflight,
            env=env,
            home=home,
            refusals=refusals,
            inputs=inputs,
            capacity_check=probe_capacity,
        )
        if refusals or not checks:
            options.append(
                {
                    "candidate": spec,
                    "reason": "; ".join(refusals) or "No quota reading.",
                    "eligible": False,
                }
            )
            continue
        preview = checks[0]
        fits = eligible_capacity(preview)
        options.append(
            {
                "candidate": spec,
                "reason": capacity_summary(preview),
                "eligible": fits,
                "preview": preview.model_dump(mode="json"),
            }
        )
        if fits:
            eligible.append((preview, candidate))
    if not eligible:
        return None, options
    _, selected = max(eligible, key=lambda pair: capacity_rank(pair[0]))
    return selected, options


def build_plan(
    *,
    repo_root: Path,
    target: ReviewTarget,
    config: ResolvedRunConfig,
    prior: str | None = None,
    preflight: PreflightFn | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[Plan, PlanInputs]:
    """Assemble and preflight the complete execution plan without invoking any model."""
    recipe = config.recipe
    if recipe.baseline is None or recipe.combine_challenge_and_classify:
        raise PlanError(
            "A review plan requires the blind baseline, claim challenger, and reconciler."
        )
    if config.capacity_candidates and len(recipe.reviewers) != 1:
        raise PlanError("Capacity candidates require a recipe with one reviewer.")
    diff_bytes = target.diff.encode("utf-8")
    turn_timeout = recipe.turn_timeout
    if config.auto_turn_timeout:
        extra_seconds = ceil(len(diff_bytes) * _AUTO_TIMEOUT_SECONDS_PER_KIB / 1024)
        turn_timeout = min(turn_timeout + extra_seconds, _AUTO_TIMEOUT_CEILING_SECONDS)
    preflight = preflight or api.preflight
    prior_run = _resolve_prior(repo_root, prior)
    refusals: list[str] = []
    if (
        target.pull_request is not None
        and target.pull_request.comparison_base_sha is not None
        and config.post in {"walk", "auto"}
    ):
        refusals.append(
            "GitHub posting requires the PR's own comparison base. "
            "Use --post never to review with this --base."
        )
    inputs = PlanInputs(
        context=list(config.context),
        user_instructions=list(config.instruction),
        weight=list(config.weight),
        release_context=config.release_context,
    )

    mcp_digests: dict[str, str] = {}
    tree = (
        TrustedTree(
            repo_root, TrustedSource(config.audit.trusted_revision, config.audit.trusted_source)
        )
        if config.recipe_source.startswith("trusted repo")
        else None
    )

    seat_specs: list[tuple[str, str, AgentConfig, list[str]]] = [
        ("baseline", "baseline", recipe.baseline, [])
    ]
    for rev in recipe.reviewers:
        seat_specs.append((rev.id, "reviewer", rev, list(rev.resolved_lenses())))
    seat_specs.append(("challenger", "challenger", recipe.claim_challenger, []))
    seat_specs.append(("synthesizer", "synthesizer", recipe.effective_reconciler(), []))
    seat_specs.append(
        ("final-challenge", "final-challenge", recipe.effective_final_challenger(), [])
    )

    mcp_catalog = (
        _load_mcp_definitions(repo_root) if any(seat.mcp for _, _, seat, _ in seat_specs) else {}
    )
    seats: list[PlanSeat] = []
    capacity_options: list[dict[str, Any]] = []
    for seat_id, stage, seat, lenses in seat_specs:
        label = role_label(seat_id)
        if stage == "baseline" and (
            seat.instructions or seat.skills or seat.mcp or seat.search_commands
        ):
            refusals.append(
                f"{label}: the diff-only baseline cannot use instructions, skills, MCP, "
                "or search commands."
            )
        if seat.instructions:
            inputs.instructions[seat_id] = _resolve_seat_instructions(
                repo_root, seat.instructions, tree
            )
        if seat.skills:
            inputs.skills[seat_id] = (
                _read_trusted_skills(tree, seat_id, seat.skills)
                if tree is not None
                else _read_seat_skills(repo_root, seat_id, seat.skills)
            )
        if seat.mcp:
            for server_name in seat.mcp:
                if server_name not in mcp_catalog:
                    refusals.append(
                        f"{label}: MCP server `{server_name}` is not defined in {MCP_FILE}."
                    )
                else:
                    definition = mcp_catalog[server_name].model_dump(mode="json")
                    inputs.mcp_defs.setdefault(seat_id, {})[server_name] = definition
                    mcp_digests[server_name] = _digest(definition)
        if stage == "reviewer" and config.capacity_candidates:
            selected, capacity_options = _reviewer_with_capacity(
                site=(seat_id, stage, seat, lenses),
                candidates=config.capacity_candidates,
                allowed=config.audit.provider_overrides.get(seat_id, recipe.providers),
                root=repo_root,
                diff_lines=len(target.diff.splitlines()),
                timeout=turn_timeout,
                preflight=preflight,
                env=env,
                home=home,
                inputs=inputs,
            )
            if selected is None:
                refusals.append(
                    f"{label}: No eligible capacity candidate. Choose a fixed reviewer."
                )
            else:
                seats.append(selected)
            continue
        seats.append(
            _preflight_seat(
                seat_id=seat_id,
                stage=stage,
                seat=seat,
                model_source=config.audit.model_sources.get(seat_id),
                lenses=lenses,
                root=repo_root,
                timeout=turn_timeout,
                preflight=preflight,
                env=env,
                home=home,
                refusals=refusals,
                inputs=inputs,
                require_baseline_isolation=config.require_baseline_isolation,
            )
        )

    companies = sorted({company for ps in seats for company in ps.companies})
    provider_overrides = config.audit.provider_overrides
    for ps in seats:
        allowed = provider_overrides.get(ps.id, recipe.providers)
        if allowed is None:
            continue
        outside = [company for company in ps.companies if company not in allowed]
        if outside:
            names = ", ".join(routes.display(c) for c in outside)
            source = "configured" if ps.id in provider_overrides else "recipe"
            refusals.append(
                f"{ps.label}: would send code to {names}, which {source} `providers` "
                f"({', '.join(allowed)}) does not allow."
            )

    pr_dict = (
        {
            "number": target.pull_request.number,
            "base_nwo": target.pull_request.base_nwo,
            "reviewed_head_sha": target.pull_request.reviewed_head_sha,
            "reviewed_base_sha": target.pull_request.reviewed_base_sha,
            "hostname": target.pull_request.hostname,
        }
        if target.pull_request is not None
        else None
    )
    if pr_dict is not None and target.pull_request and target.pull_request.comparison_base_sha:
        pr_dict["comparison_base_sha"] = target.pull_request.comparison_base_sha
    target_summary = PlanTargetSummary(
        kind=target.kind,
        label=target.label,
        slug=target.slug,
        base=target.base,
        files_changed=len(target.files),
        diff_sha256=store.sha256(diff_bytes),
        checkout_revision=target.checkout_ref,
        base_revision=target.trusted_source.revision,
        material_digest=_digest(_canonical_material(capture_target_material(target))),
        omissions=len(target.omissions),
        ci_status=target.ci_snapshot.status if target.ci_snapshot is not None else "missing",
        pull_request=pr_dict,
    )
    related_meta = [
        {
            "name": r.name,
            "revision": r.revision,
            "snapshot_id": r.snapshot_id,
            "access": "read-only",
        }
        for r in config.extra_repos
    ]

    try:
        library_lenses = assigned_library_lenses(recipe, tuple(config.library))
    except LensError as exc:
        raise PlanError(str(exc)) from exc

    plan = Plan(
        root=str(repo_root.resolve()),
        recipe=config.recipe_name,
        recipe_source=config.recipe_source,
        repo_workspace="owned",
        combine_challenge_and_classify=recipe.combine_challenge_and_classify,
        challenger_rigor=recipe.claim_challenger.rigor,
        target=target_summary,
        seats=seats,
        custom_lenses=[
            PlanLens(id=lens.id, heading=lens.heading, instructions=lens.instructions)
            for lens in library_lenses
        ],
        companies=companies,
        providers=list(recipe.providers) if recipe.providers is not None else None,
        provider_overrides={
            seat: list(limit) if limit is not None else None
            for seat, limit in provider_overrides.items()
        },
        require_baseline_isolation=config.require_baseline_isolation,
        turn_timeout=turn_timeout,
        auto_turn_timeout=config.auto_turn_timeout,
        max_sessions=len(seats) * ATTEMPTS_PER_TURN,
        prior=prior_run,
        scoped_lenses=list(config.scoped_lenses),
        related_repositories=related_meta,
        inputs_digest=_digest(inputs.model_dump(mode="json")),
        mcp_digests=mcp_digests,
        reporting=recipe.reporting.model_dump(mode="json"),
        post=config.post,
        keep_worktree=config.keep_worktree,
        refusals=refusals,
    )
    plan.plan_id = _hash_plan(plan)
    plan._capacity_options = capacity_options
    return plan, inputs


def _read_trusted_skills(
    tree: TrustedTree, seat_id: str, folders: tuple[str, ...]
) -> dict[str, dict[str, SkillResource | str]]:
    found: dict[str, dict[str, SkillResource | str]] = {}
    try:
        for given in folders:
            folder = normalize_tree_path(given)
            paths = tree.list_files(folder, recursive=True)
            if f"{folder}/SKILL.md" not in paths:
                raise PlanError(
                    f"{role_label(seat_id)}: trusted skill `{given}` needs a regular SKILL.md."
                )
            files: dict[str, SkillResource | str] = {}
            for path in paths:
                entry = tree.entry(path)
                assert entry is not None
                files[path.removeprefix(f"{folder}/")] = SkillResource.from_bytes(
                    tree.read_blob(entry), int(entry.mode, 8)
                )
            found[Path(folder).name] = files
    except TrustedTreeError as exc:
        raise PlanError(f"{role_label(seat_id)}: {exc}") from exc
    return found


def _resolve_seat_instructions(root: Path, value: str, tree: TrustedTree | None) -> str:
    if tree is not None:
        if "\n" in value:
            return value
        try:
            path = normalize_tree_path(value)
        except TrustedTreeError:
            return value
        try:
            text = tree.read_text(path, required=False)
        except TrustedTreeError as exc:
            raise PlanError(str(exc)) from exc
        return value if text is None else text
    try:
        is_file = "\n" not in value and (root / value).is_file()
    except OSError:
        is_file = False
    if is_file:
        return (root / value).read_text(encoding="utf-8")
    return value


def render_plan(plan: Plan) -> str:
    """Human-readable preview printed by ``magoo check``."""
    lines = [
        f"Plan {plan.plan_id} · recipe `{plan.recipe}` ({plan.recipe_source})",
        f"Target: {plan.target.kind} — {plan.target.label} "
        f"(base {plan.target.base or 'unspecified'}, {plan.target.files_changed} file(s))",
    ]
    if plan.target.checkout_revision is not None and plan.target.base_revision is not None:
        lines.append(
            f"Checkout {plan.target.checkout_revision[:12]} · base {plan.target.base_revision[:12]}"
        )
    if plan.target.ci_status != "missing":
        lines.append(f"Existing CI evidence: {plan.target.ci_status}")
    if plan.prior is not None:
        lines.append(f"Checking against earlier run: #{plan.prior}")
    if plan.scoped_lenses:
        lines.append(f"Scoped lenses: {', '.join(plan.scoped_lenses)}")
    if plan.challenger_rigor is not None:
        lines.append(f"Claim challenger rigor: {plan.challenger_rigor}")
    companies = ", ".join(routes.display(c) for c in plan.companies) or "none"
    lines.append(f"Companies on route: {companies}")
    if plan.repo_workspace == "owned":
        lines.append(
            "Review workspace: Magoo-owned launch folders with read access to the pinned checkout."
        )
        lines.append("Checkout hooks and project settings are outside the launch folder.")
    if plan.require_baseline_isolation:
        lines.append("Baseline read isolation: required (reads outside workspace must be enforced)")
    timeout_mode = " automatic" if plan.auto_turn_timeout else ""
    lines.append(
        f"Max sessions: {plan.max_sessions} (turn timeout {plan.turn_timeout:g}s{timeout_mode})"
    )
    max_comments = plan.reporting.get("max_comments")
    cap = f" (up to {max_comments} comments)" if max_comments and plan.post != "never" else ""
    lines.append(f"GitHub delivery: {plan.post}{cap}")
    if plan.keep_worktree:
        lines.append("Keep the disposable worktree after review.")
    lines.append("")
    lines.append("Seats:")
    for seat in plan.seats:
        model = seat.model or f"{seat.tool} default"
        effort = f" ({seat.effort or 'model default effort'})"
        lens_info = f" · lenses: {', '.join(seat.lenses)}" if seat.lenses else ""
        ver = f" · v{seat.version}" if seat.version else ""
        stage = {
            "baseline": "Phase 0",
            "reviewer": "reviewer",
            "challenger": "Phases 5-6",
            "synthesizer": "Phases 7-8",
            "final-challenge": "Phase 9",
        }.get(seat.stage, seat.stage)
        lines.append(f"  - {seat.label} [{stage}]: {seat.tool} / {model}{effort}{ver}{lens_info}")
        details = [routes.display(company) for company in seat.companies]
        if seat.route_notice:
            details.append(seat.route_notice)
        if seat.model_source:
            details.append(f"model source: {seat.model_source}")
        if seat.id in plan.provider_overrides:
            details.append("per-run backend choice; configured provider limits apply")
        details.extend(f"{name}: {state}" for name, state in seat.restrictions.items())
        if (
            seat.stage == "baseline"
            and RestrictionChannel.READS_OUTSIDE_WORKSPACE.value not in seat.restrictions
        ):
            details.append("reads_outside_workspace: unverified")
        if seat.skills:
            details.append(f"skills: {', '.join(seat.skills)}")
        if seat.mcp:
            details.append(f"MCP: {', '.join(seat.mcp)}")
        if seat.search_commands:
            details.append("search commands enabled")
        if details:
            lines.append("    " + " · ".join(details))
    if plan.requires_full_phases and not any(
        seat.stage == "final-challenge" for seat in plan.seats
    ):
        lines.append("  - Final challenger [Phase 9]: fresh session using the claim challenger")
    if plan.capacity_options:
        lines.extend(("", "Reviewer capacity"))
        for choice in plan.capacity_options:
            eligibility = "eligible" if choice["eligible"] else "ineligible"
            lines.append(f"  - {choice['candidate']} · {eligibility} · {choice['reason']}")
    if plan.related_repositories:
        lines.append("")
        lines.append("Related read-only repositories:")
        for repo in plan.related_repositories:
            lines.append(f"  - {repo['name']}@{repo['revision'][:12]} ({repo['snapshot_id']})")
    if plan.refusals:
        lines.append("")
        lines.append("REFUSED:")
        for reason in plan.refusals:
            lines.append(f"  ! {reason}")
    return "\n".join(lines)
