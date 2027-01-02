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
    capacity_status,
    capacity_summary,
    read_capacity,
)
from magoo.engine.workspaces import owned_seat_workspace
from magoo.findings.evidence import FindingError, load_completed_outcome
from magoo.git.repo import GitError, merge_base
from magoo.git.trusted import TrustedTree, TrustedTreeError, normalize_tree_path
from magoo.project_lenses import LensError, assigned_library_lenses
from magoo.recipes.models import PostMode, ResolvedRunConfig, ReviewerSeat, Rigor, Seat
from magoo.sandbox.worktree import temporary_checkout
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
    tests: list[str] = Field(default_factory=list)
    project_workspace: bool = False
    inspection: dict[str, str] = Field(default_factory=dict)
    skills: list[str] = Field(default_factory=list)
    mcp: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = cast(dict[str, Any], handler(self))
        for name in ("project_workspace", "inspection", "tests"):
            if not data.get(name):
                data.pop(name, None)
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

    def inspection_range(self, meta: dict[str, Any], repo_root: Path) -> str | None:
        if saved := meta.get("inspection_range"):
            return str(saved)
        if (
            self.base_revision
            and self.checkout_revision
            and self.base_revision != self.checkout_revision
        ):
            # Earlier plans saved the base tip, not the point the branch forked.
            with contextlib.suppress(GitError):
                base = merge_base(repo_root, self.base_revision, self.checkout_revision)
                return f"{base}..{self.checkout_revision}"
        return None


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

    @property
    def company_labels(self) -> list[str]:
        names = [routes.display(company) for company in self.companies]
        if any(not seat.companies for seat in self.seats):
            names.append("unknown")
        return names

    def final_challenge_seat(self) -> PlanSeat:
        for item in self.seats:
            if item.stage == "final-challenge":
                return item
        # Original version-3 plans ran Phase 9 with the draft-challenge seat.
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
    base = target.metadata.get("fork_point") or target.trusted_source.revision
    return {
        **({"staged": True} if target.metadata.get("staged") == "true" else {}),
        **(
            {"inspection_range": f"{base}..{target.checkout_ref}"}
            if base and target.kind in {"branch", "pr"}
            else {}
        ),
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
    for key in ("staged", "inspection_range"):
        if key in material:
            fields[key] = material[key]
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
                    f"{seat.id}: MCP server `{name}` changed or was not pinned. "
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
            raise PlanError(f"{seat_id}: skill `{given}` needs a SKILL.md.")
        files: dict[str, SkillResource | str] = {}
        for path in sorted(folder.rglob("*")):
            if path.is_symlink():
                raise PlanError(f"{seat_id}: skill `{given}` contains a symlink: {path.name}")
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


def _project_baseline(tool: AIToolID, checkout: Path, pull_request: bool) -> bool:
    from crossby.ai_tools.hook_inspection import project_hook_sources

    if tool == AIToolID.ANTIGRAVITY_CLI or not project_hook_sources(tool, checkout).clear:
        return False
    settings = (".mcp.json", ".claude", ".codex", ".cursor", ".gemini", ".agents", ".opencode")
    return not (pull_request and any((checkout / name).exists() for name in settings))


def _lens_instructions(seat: Seat, lenses: list[str]) -> dict[str, str]:
    """Checklists this reviewer seat replaces. Other stages have none."""
    if not isinstance(seat, ReviewerSeat):
        return {}
    assigned = set(lenses)
    return {slug: text for slug, text in seat.lens_instructions.items() if slug in assigned}


def _preflight_seat(
    *,
    seat_id: str,
    stage: str,
    seat: Seat,
    model_source: str | None,
    lenses: list[str],
    root: Path,
    timeout: float,
    preflight: PreflightFn,
    env: Mapping[str, str] | None,
    home: Path | None,
    refusals: list[str],
    inputs: PlanInputs,
    inspection_range: str | None = None,
    pull_request: bool = False,
    capacity_check: Callable[[AskRequest], None] | None = None,
) -> PlanSeat:
    lens_instructions = _lens_instructions(seat, lenses)
    tool_str = seat.tool or "claude"
    try:
        tool_id = AIToolID(tool_str)
    except ValueError:
        refusals.append(f"{seat_id}: unknown Crossby tool `{tool_str}`.")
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
            refusals.append(f"{seat_id}: unknown effort level `{seat.effort}`.")

    project = stage == "baseline" and _project_baseline(tool_id, root, pull_request)
    if stage == "baseline" and not project:
        name = "CLAUDE.md" if tool_id is AIToolID.CLAUDE else "AGENTS.md"
        source = root / name
        if source.is_file() and not source.is_symlink():
            inputs.instructions[seat_id] = source.read_text(encoding="utf-8", errors="replace")
    found_route = routes.detect(
        tool_id, seat.model, project=root if project else None, env=env, home=home
    )
    companies = list(found_route.companies)
    route_notice = None
    if not companies:
        route_notice = "Provider route unknown. Using the selected tool."
    elif stage != "baseline" and not (seat.skills or seat.mcp):
        project_route = routes.detect(tool_id, seat.model, project=root, env=env, home=home)
        if set(project_route.companies) != set(companies):
            previous = ", ".join(routes.display(c) for c in project_route.companies) or "unknown"
            route_notice = f"Local project settings would route through {previous}."

    version: str | None = None
    restrictions: dict[str, str] = {}
    inspection: dict[str, str] = {}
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
            if project:
                workspace = api.ProjectWorkspace(path=root)
            else:
                workspace = stack.enter_context(
                    owned_seat_workspace(
                        seat_id=seat_id, tool=tool_id, checkout=root, inputs=inputs
                    )
                )
                readable_dirs = (root.resolve(),)
            if (diff_dir := root.parent / "review-material").is_dir():
                readable_dirs = (*readable_dirs, diff_dir)
            probe = AskRequest(
                backend=CliBackend(tool=tool_id, model=seat.model, effort=effort_enum),
                prompt="preflight",
                workspace=workspace,
                timeout_seconds=timeout,
                require_blocked=READ_ONLY,
                readable_dirs=readable_dirs,
                inspection_root=root,
                inspection_range=inspection_range,
                allow_skills=stage != "baseline",
            )
            report = preflight(probe)
            if capacity_check is not None and not report.unmet and not refusals:
                capacity_check(probe)
        version = report.provenance.installed_version
        restrictions = {item.channel.value: item.state.value for item in report.restrictions}
        if report.inspection:
            inspection = report.inspection.model_dump(
                include={"git", "search", "server"}, exclude_none=True
            )
        for item in report.unmet:
            detail = f": {item.mechanism}" if item.mechanism else ""
            refusals.append(
                f"{seat_id}: {tool_id.value} cannot run read-only "
                f"(`{item.channel.value}` not blocked){detail}."
            )
    except (api.AskError, api.WorkspaceError, OSError, ValueError) as exc:
        refusals.append(f"{seat_id}: {tool_id.value} cannot run this seat: {exc}")

    return PlanSeat(
        id=seat_id,
        stage=stage,
        tool=tool_id.value,
        model=seat.model,
        model_source=model_source,
        effort=seat.effort,
        lenses=lenses,
        lens_instructions=lens_instructions,
        family=found_route.family,
        companies=companies,
        route_source=found_route.source,
        route_notice=route_notice,
        version=version,
        restrictions=dict(sorted(restrictions.items())),
        tests=list(seat.tests) if isinstance(seat, ReviewerSeat) else [],
        project_workspace=project,
        inspection=inspection,
        skills=list(seat.skills),
        mcp=list(seat.mcp),
    )


def _reviewer_with_capacity(
    *,
    site: tuple[str, str, Seat, list[str]],
    candidates: tuple[str, ...],
    inspection_range: str | None,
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
    fallback: dict[str, tuple[int, PlanSeat]] = {}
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
            results.append(read_capacity(target))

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
            inspection_range=inspection_range,
        )
        if refusals:
            options.append(
                {
                    "candidate": spec,
                    "reason": "; ".join(refusals),
                    "eligible": False,
                }
            )
            continue
        preview = checks[0]
        status = capacity_status(preview)
        fits = status == "usable"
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
        else:
            fallback.setdefault(status, (len(options) - 1, candidate))
    if eligible:
        _, selected = max(eligible, key=lambda pair: capacity_rank(pair[0]))
        return selected, options
    if fallback:
        index, selected = fallback.get("unknown") or fallback["insufficient"]
        options[index]["fallback"] = True
        return selected, options
    return None, options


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
        raise PlanError("A review plan requires the baseline, challenger, and synthesizer.")
    if config.capacity_candidates and len(recipe.reviewers) != 1:
        raise PlanError("Capacity candidates require a recipe with one reviewer seat.")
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

    baseline = recipe.baseline
    if baseline.instructions or baseline.skills or baseline.mcp or baseline.search_commands:
        from magoo.ui.console import console

        console.warn("Ignoring legacy first-pass instructions, skills, servers and search options.")
        baseline = Seat(tool=baseline.tool, model=baseline.model, effort=baseline.effort)
    seat_specs: list[tuple[str, str, Seat, list[str]]] = [("baseline", "baseline", baseline, [])]
    for rev in recipe.reviewers:
        seat_specs.append((rev.id, "reviewer", rev, list(rev.resolved_lenses())))
    seat_specs.append(("challenger", "challenger", recipe.challenger, []))
    seat_specs.append(("synthesizer", "synthesizer", recipe.effective_synthesizer(), []))
    seat_specs.append(
        ("final-challenge", "final-challenge", recipe.effective_final_challenge(), [])
    )

    if any(seat.search_commands for _, _, seat, _ in seat_specs):
        from magoo.ui.console import console

        console.warn("Legacy search_commands now uses read-only inspection or a file inventory.")
    mcp_catalog = (
        _load_mcp_definitions(repo_root) if any(seat.mcp for _, _, seat, _ in seat_specs) else {}
    )
    seats: list[PlanSeat] = []
    capacity_options: list[dict[str, Any]] = []
    material = capture_target_material(target)
    inspection_range = material.get("inspection_range")
    with temporary_checkout(repo_root, target.checkout_ref, material) as checkout:
        diff_dir = checkout.parent / "review-material"
        diff_dir.mkdir()
        (diff_dir / "target.diff").write_text(target.diff, encoding="utf-8")
        for seat_id, stage, seat, lenses in seat_specs:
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
                            f"{seat_id}: MCP server `{server_name}` is not defined in {MCP_FILE}."
                        )
                    else:
                        definition = mcp_catalog[server_name].model_dump(mode="json")
                        inputs.mcp_defs.setdefault(seat_id, {})[server_name] = definition
                        mcp_digests[server_name] = _digest(definition)
            if stage == "reviewer" and config.capacity_candidates:
                selected, capacity_options = _reviewer_with_capacity(
                    site=(seat_id, stage, seat, lenses),
                    candidates=config.capacity_candidates,
                    inspection_range=inspection_range,
                    root=checkout,
                    diff_lines=len(target.diff.splitlines()),
                    timeout=turn_timeout,
                    preflight=preflight,
                    env=env,
                    home=home,
                    inputs=inputs,
                )
                if selected is None:
                    refusals.append(f"{seat_id}: No configured reviewer passed preflight.")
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
                    root=checkout,
                    timeout=turn_timeout,
                    preflight=preflight,
                    env=env,
                    home=home,
                    refusals=refusals,
                    inputs=inputs,
                    inspection_range=inspection_range,
                    pull_request=target.pull_request is not None,
                )
            )

    companies = sorted({company for ps in seats for company in ps.companies})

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
        challenger_rigor=recipe.challenger.rigor,
        target=target_summary,
        seats=seats,
        custom_lenses=[
            PlanLens(id=lens.id, heading=lens.heading, instructions=lens.instructions)
            for lens in library_lenses
        ],
        companies=companies,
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
                raise PlanError(f"{seat_id}: trusted skill `{given}` needs a regular SKILL.md.")
            files: dict[str, SkillResource | str] = {}
            for path in paths:
                entry = tree.entry(path)
                assert entry is not None
                files[path.removeprefix(f"{folder}/")] = SkillResource.from_bytes(
                    tree.read_blob(entry), int(entry.mode, 8)
                )
            found[Path(folder).name] = files
    except TrustedTreeError as exc:
        raise PlanError(f"{seat_id}: {exc}") from exc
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


def describe_refresh(previous_id: str, previous: dict[str, Any], plan: Plan) -> str:
    """Describe changes to the checked options or target without dumping prompt content."""
    if previous_id == plan.plan_id:
        return ""
    current = plan.dump()
    changed = [
        key.replace("_", " ")
        for key, value in current.items()
        if previous and key != "plan_id" and previous.get(key) != value
    ]
    details = ", ".join(changed) or "current inputs"
    return f"Refreshed plan {previous_id} → {plan.plan_id} ({details})."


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
        lines.append(f"Challenger rigor: {plan.challenger_rigor}")
    companies = ", ".join(plan.company_labels) or "unknown"
    lines.append(f"Companies on route: {companies}")
    if plan.repo_workspace == "owned":
        lines.append("Review workspace: read-only access to the pinned checkout.")
        lines.append(
            "First pass reads the pinned checkout. Configured seats use separate launch folders."
        )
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
    # Say what every seat shares once, so the differences between seats stand out.
    shared = [
        item
        for item in (plan.seats[0].restrictions.items() if len(plan.seats) > 1 else ())
        if all(item in seat.restrictions.items() for seat in plan.seats)
    ]
    if shared:
        lines.append("Every seat: " + " · ".join(f"{name}: {state}" for name, state in shared))
        lines.append("")
    lines.append("Seats:")
    for seat in plan.seats:
        model = seat.model or f"{seat.tool} default"
        effort = f" ({seat.effort or 'model default effort'})"
        lens_info = f" · lenses: {', '.join(seat.lenses)}" if seat.lenses else ""
        ver = f" · v{seat.version}" if seat.version else ""
        stage = "Phase 9" if seat.stage == "final-challenge" else seat.stage
        lines.append(f"  - {seat.id} [{stage}]: {seat.tool} / {model}{effort}{ver}{lens_info}")
        details = [routes.display(company) for company in seat.companies]
        if seat.route_notice:
            details.append(seat.route_notice)
        if seat.model_source:
            details.append(f"model source: {seat.model_source}")
        details.extend(
            f"{item[0]}: {item[1]}" for item in seat.restrictions.items() if item not in shared
        )
        if seat.skills:
            details.append(f"skills: {', '.join(seat.skills)}")
        if seat.mcp:
            details.append(f"MCP: {', '.join(seat.mcp)}")
        if seat.tests:
            details.append(f"Tests: {seat.tests}")
        if seat.inspection:
            details.append(f"Git: {seat.inspection['git']}, search: {seat.inspection['search']}")
        if details:
            lines.append("    " + " · ".join(details))
    if plan.requires_full_phases and not any(
        seat.stage == "final-challenge" for seat in plan.seats
    ):
        lines.append("  - final challenge [Phase 9]: fresh session using the challenger seat")
    if plan.capacity_options:
        lines.extend(("", "Reviewer capacity"))
        for choice in plan.capacity_options:
            eligibility = "eligible" if choice["eligible"] else "ineligible"
            if choice.get("fallback"):
                eligibility = "selected fallback"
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
