"""Recipe loading, user/project configuration, and CLI override resolution."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from collections.abc import Iterable
from importlib import resources
from pathlib import Path
from typing import Any, TypeVar

import structlog
import yaml
from pydantic import ValidationError

from magoo.git import repo as git
from magoo.git.trusted import TrustedTree, TrustedTreeError, normalize_tree_path
from magoo.method.lenses import normalize_lens
from magoo.project_lenses import read_project_lenses
from magoo.recipes import model_defaults, starter_defaults
from magoo.recipes.models import (
    DEFAULT_RECIPE,
    ChallengerSeat,
    LoadedRecipe,
    Recipe,
    ReportingPolicy,
    ResolutionAudit,
    ResolvedRunConfig,
    ReviewerSeat,
    Seat,
)
from magoo.recipes.related import RelatedRepositoryError, resolve_related_repositories
from magoo.targets.base import TrustedSource

log = structlog.get_logger(__name__)
SeatType = TypeVar("SeatType", bound=Seat)

CONFIG_NAMES: tuple[str, ...] = (".magoo.yml", ".magoo.yaml")
CONTEXT_FILES: tuple[str, ...] = ("REVIEW.md", ".review.md", ".magoo/REVIEW.md")
PROJECT_RECIPES_DIR = ".magoo/recipes"
BUILTIN_SOURCE = "built-in starter"

_RECIPE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SENSITIVE_PROJECT_FIELDS = frozenset({"post", "max_comments", "tool", "model", "extra_repos"})
_CLI_HINTS = {
    "post": "--post auto",
    "max_comments": "--max-comments",
    "tool": "--tool",
    "model": "--model",
    "extra_repos": "--repo",
}

_BLANK_RECIPE = """\
# Custom Magoo review recipe.
# Omit tool/model to inherit your tool and its Magoo review model default.
name: {name}
description: Custom review recipe
baseline:
  effort: high
reviewers:
  - id: reviewer
    effort: high
    lenses: all
challenger:
  effort: high
  rigor: standard
synthesizer:
  effort: high
turn_timeout: 15m
reporting:
  min_priority: P2
  confidence: 70
  max_findings: 0
  verbosity: standard
"""


class RecipeError(RuntimeError):
    """A recipe cannot be found or is invalid."""


class ConfigError(RuntimeError):
    """Project/user/CLI review configuration is invalid or unauthorized."""


def magoo_home() -> Path:
    """Base user directory for Magoo state, user config, and personal recipes."""
    override = os.environ.get("MAGOO_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".magoo"


def trusted_tree_for_head(repo_root: Path) -> TrustedTree | None:
    """Pin ``HEAD`` for inspect-only commands; return ``None`` outside Git."""
    try:
        revision = git.rev_parse(repo_root, "HEAD")
    except (git.GitError, NotADirectoryError):
        return None
    return TrustedTree(
        repo_root=repo_root,
        source=TrustedSource(revision=revision, description="repository HEAD"),
    )


def starters() -> dict[str, str]:
    """Every built-in starter recipe shipped with Magoo, keyed by name."""
    found: dict[str, str] = {}
    root = resources.files("magoo.recipes").joinpath("starters")
    for entry in root.iterdir():
        if entry.name.endswith(".yml"):
            found[entry.name[: -len(".yml")]] = entry.read_text(encoding="utf-8")
    return dict(sorted(found.items()))


def starter_names() -> list[str]:
    """Ordered names of built-in starter recipes."""
    order = ("quick", "standard", "deep", "paranoid", "ci")
    available = starters()
    ordered = [name for name in order if name in available]
    ordered.extend(name for name in available if name not in ordered)
    return ordered


def parse_recipe(text: str, *, name: str) -> Recipe:
    """Validate YAML text as a :class:`Recipe`."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RecipeError(f"Recipe `{name}` is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RecipeError(f"Recipe `{name}` must be a YAML mapping.")
    data.setdefault("name", name)
    try:
        return Recipe.model_validate(data)
    except ValidationError as exc:
        raise RecipeError(f"Recipe `{name}` is invalid: {_format_validation_error(exc)}") from exc


def is_recipe_path(reference: str) -> bool:
    return "/" in reference or "\\" in reference or reference.endswith((".yml", ".yaml"))


def _load_trusted_recipe(tree: TrustedTree, path: str) -> LoadedRecipe | None:
    try:
        text = tree.read_text(path, required=False)
    except TrustedTreeError as exc:
        raise RecipeError(str(exc)) from exc
    if text is None:
        return None
    name = Path(path).stem
    return LoadedRecipe(
        name=name,
        source=f"trusted repo `{path}`@{tree.short_revision}",
        path=None,
        text=text,
        recipe=parse_recipe(text, name=name),
    )


def load_recipe(
    repo_root: Path,
    reference: str,
    *,
    trusted_tree: TrustedTree | None = None,
    user_home: Path | None = None,
) -> LoadedRecipe:
    """Load a recipe from explicit path, trusted repo tree, user home, or built-in starters."""
    home_dir = user_home or magoo_home()
    ref_path = Path(reference).expanduser()

    # 1. Explicit file path (relative to cwd/repo or absolute).
    explicit_candidates: list[Path] = []
    if ref_path.is_absolute() or is_recipe_path(reference):
        explicit_candidates.append(ref_path if ref_path.is_absolute() else repo_root / ref_path)
        if not ref_path.is_absolute():
            explicit_candidates.append(Path.cwd() / ref_path)
    for candidate in explicit_candidates:
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8")
            return LoadedRecipe(
                name=candidate.stem,
                source=f"explicit file `{candidate}`",
                path=candidate.resolve(),
                text=text,
                recipe=parse_recipe(text, name=candidate.stem),
            )
    if explicit_candidates:
        raise RecipeError(f"Recipe file not found: {reference}")

    # 2. Trusted repository `.magoo/recipes/<name>.yml|yaml`.
    if trusted_tree is not None:
        for ext in (".yml", ".yaml"):
            rel = f"{PROJECT_RECIPES_DIR}/{reference}{ext}"
            loaded = _load_trusted_recipe(trusted_tree, rel)
            if loaded is not None:
                return loaded

    # 3. User-level personal recipes `~/.magoo/recipes/<name>.yml|yaml`.
    for ext in (".yml", ".yaml"):
        user_file = home_dir / "recipes" / f"{reference}{ext}"
        if user_file.is_file():
            text = user_file.read_text(encoding="utf-8")
            return LoadedRecipe(
                name=reference,
                source=f"user recipe `{user_file}`",
                path=user_file.resolve(),
                text=text,
                recipe=parse_recipe(text, name=reference),
            )

    # 4. Built-in starters.
    shipped = starters()
    if reference in shipped:
        text = shipped[reference]
        return LoadedRecipe(
            name=reference,
            source=BUILTIN_SOURCE,
            path=None,
            text=text,
            recipe=parse_recipe(text, name=reference),
        )

    # Helpful error if an uncommitted local recipe exists on disk.
    for ext in (".yml", ".yaml"):
        local_candidate = repo_root / PROJECT_RECIPES_DIR / f"{reference}{ext}"
        if local_candidate.is_file():
            raise RecipeError(
                f"Recipe `{reference}` exists in `{PROJECT_RECIPES_DIR}/{reference}{ext}` "
                "but is not in the trusted base commit. Pass the file path explicitly "
                f"(`-r {PROJECT_RECIPES_DIR}/{reference}{ext}`) or commit it on the base branch."
            )

    known = ", ".join(starter_names())
    raise RecipeError(
        f"Unknown recipe `{reference}`. Built-in starters: {known}. "
        f"Custom recipes live in `{PROJECT_RECIPES_DIR}/` or `{home_dir / 'recipes'}/`."
    )


def list_recipes(
    repo_root: Path,
    *,
    trusted_tree: TrustedTree | None = None,
    user_home: Path | None = None,
) -> dict[str, list[str]]:
    """List named recipes and explicit paths for local project drafts."""
    home_dir = user_home or magoo_home()
    project_paths: set[str] = set()
    if trusted_tree is not None:
        with contextlib.suppress(TrustedTreeError):
            project_paths = {
                path
                for path in trusted_tree.list_files(PROJECT_RECIPES_DIR)
                if Path(path).suffix in {".yml", ".yaml"}
            }
    user_dir = home_dir / "recipes"
    user_names = (
        sorted(p.stem for p in user_dir.iterdir() if p.is_file() and p.suffix in {".yml", ".yaml"})
        if user_dir.is_dir()
        else []
    )
    return {
        "project": sorted({Path(path).stem for path in project_paths}),
        "drafts": _project_recipe_drafts(repo_root, trusted_tree, project_paths),
        "user": user_names,
        "starters": starter_names(),
    }


def named_recipe_catalog(
    root: Path, groups: dict[str, list[str]], tree: TrustedTree | None
) -> dict[str, Any]:
    """Export only display fields from named recipes, without drafts or prompt contents."""
    seen: set[str] = set()
    recipes: list[dict[str, Any]] = []
    for source in ("project", "user", "starters"):
        for name in groups[source]:
            if name in seen or not _RECIPE_NAME_RE.fullmatch(name):
                continue
            seen.add(name)
            try:
                recipe = load_recipe(root, name, trusted_tree=tree).recipe
            except (RecipeError, ValueError, OSError):
                continue
            seats: list[tuple[str, Seat]] = [
                ("baseline", recipe.baseline or recipe.challenger),
                *((reviewer.id, reviewer) for reviewer in recipe.reviewers),
                ("challenger", recipe.challenger),
                ("synthesizer", recipe.effective_synthesizer()),
                ("final-challenge", recipe.effective_final_challenge()),
            ]
            recipes.append(
                {
                    "name": name,
                    "source": source,
                    "description": recipe.description[:300],
                    "rigor": recipe.challenger.rigor,
                    "priority": recipe.reporting.min_priority,
                    "confidence": recipe.reporting.confidence,
                    "seats": [
                        {
                            "id": key,
                            "tool": seat.tool,
                            "model": seat.model,
                            "effort": seat.effort,
                            "lenses": seat.lenses if isinstance(seat, ReviewerSeat) else [],
                        }
                        for key, seat in seats
                    ],
                }
            )
    return {"schema_version": 1, "recipes": recipes}


def _project_recipe_drafts(
    repo_root: Path, trusted_tree: TrustedTree | None, project_paths: set[str]
) -> list[str]:
    """List new or edited recipe files without parsing their YAML."""
    folder = repo_root / PROJECT_RECIPES_DIR
    if folder.is_symlink() or folder.parent.is_symlink():
        return []
    try:
        candidates = sorted(folder.iterdir())
    except OSError:
        return []

    drafts: list[str] = []
    for candidate in candidates:
        try:
            if (
                candidate.suffix not in {".yml", ".yaml"}
                or candidate.is_symlink()
                or not candidate.is_file()
            ):
                continue
            path = candidate.relative_to(repo_root).as_posix()
            if trusted_tree is not None and path in project_paths:
                pinned = trusted_tree.read_bytes(path)
                # A checkout may have converted the line endings of the same YAML.
                if pinned is not None and candidate.read_bytes().replace(
                    b"\r\n", b"\n"
                ) == pinned.replace(b"\r\n", b"\n"):
                    continue
            drafts.append(path)
        except (OSError, TrustedTreeError, git.GitError):
            continue
    return drafts


def new_recipe(
    target_dir: Path,
    name: str,
    *,
    starter: str | None = None,
) -> Path:
    """Create ``<target_dir>/<name>.yml`` from scratch or a starter; never overwrites."""
    if not _RECIPE_NAME_RE.fullmatch(name):
        raise RecipeError("Recipe name must match [a-z0-9][a-z0-9_-]{0,31}.")
    if starter is None:
        text = _BLANK_RECIPE.format(name=name)
    else:
        shipped = starters()
        if starter not in shipped:
            raise RecipeError(f"Unknown starter `{starter}`. Choose from: {', '.join(shipped)}.")
        text = shipped[starter]
    target = target_dir / f"{name}.yml"
    if target.exists():
        raise RecipeError(f"{target} already exists.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def load_user_config(*, user_home: Path | None = None) -> dict[str, Any]:
    """Read optional personal defaults from ``$MAGOO_HOME/config.yml``."""
    home_dir = user_home or magoo_home()
    for name in ("config.yml", "config.yaml"):
        path = home_dir / name
        if not path.is_file():
            continue
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{path} must contain a YAML mapping.")
        return raw
    return {}


def load_project_config(tree: TrustedTree | None) -> tuple[dict[str, Any], str | None]:
    """Read trusted ``.magoo.yml`` from the pinned Git tree."""
    if tree is None:
        return {}, None
    source: str | None = None
    for name in CONFIG_NAMES:
        try:
            entry = tree.entry(name)
        except TrustedTreeError as exc:
            raise ConfigError(str(exc)) from exc
        if entry is None:
            continue
        if not entry.is_regular_file:
            raise ConfigError(f"Trusted project config must be a regular file: {name}")
        source = name
        break
    if source is None:
        return {}, None
    try:
        text = tree.read_text(source)
        assert text is not None
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source} at {tree.short_revision} is not valid YAML: {exc}") from exc
    except TrustedTreeError as exc:
        raise ConfigError(str(exc)) from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{source} must contain a YAML mapping at the top level.")
    return raw, source


def discover_context(tree: TrustedTree | None) -> tuple[list[str], list[str]]:
    """Read conventional review context files from the trusted Git tree."""
    if tree is None:
        return [], []
    found: list[str] = []
    provenance: list[str] = []
    for name in CONTEXT_FILES:
        try:
            entry = tree.entry(name)
            if entry is None:
                continue
            text = tree.read_text(name)
            assert text is not None
        except TrustedTreeError as exc:
            raise ConfigError(str(exc)) from exc
        found.append(f"From trusted `{name}` at {tree.short_revision}:\n{text.strip()}")
        provenance.append(f"automatic trusted context `{name}`")
    return found, provenance


def resolve_run_config(
    *,
    repo_root: Path,
    trusted_source: TrustedSource | None = None,
    recipe_ref: str | None = None,
    loaded_recipe: LoadedRecipe | None = None,
    expected_recipe_revision: str | None = None,
    overrides: dict[str, Any] | None = None,
    auto_context: bool = True,
    user_home: Path | None = None,
    default_tool_fn: Any = None,
    lens_drafts: bool = False,
    cross_repository: bool = False,
    include_launch_snapshot: bool = False,
) -> ResolvedRunConfig:
    """Resolve recipe + user defaults + trusted project config + explicit CLI overrides.

    Project lenses come from the trusted revision. ``lens_drafts`` also reads
    uncommitted ``.magoo/lenses`` files from the checkout, which only the local
    workspace requests.
    """
    tree = (
        TrustedTree(repo_root=repo_root, source=trusted_source)
        if trusted_source is not None
        else trusted_tree_for_head(repo_root)
    )
    user_cfg = load_user_config(user_home=user_home)
    project_cfg, project_config_name = load_project_config(tree)
    explicit = _explicit_values(overrides)
    capacity_candidates = tuple(dict.fromkeys(explicit.get("capacity_candidate") or ()))
    if len(capacity_candidates) > 6:
        raise ConfigError("Choose at most six capacity candidates.")
    if capacity_candidates and any(key in explicit for key in ("tool", "model", "effort", "seat")):
        raise ConfigError(
            "Capacity candidates cannot be combined with explicit reviewer overrides."
        )

    # Check sensitive project settings before applying anything.
    _check_project_authority(project_cfg, explicit=explicit)

    # Select recipe: CLI > trusted project (`recipe` or legacy `preset`) > user config > default.
    project_recipe = project_cfg.get("recipe") or project_cfg.get("preset")
    if project_recipe is not None and (
        not isinstance(project_recipe, str) or not project_recipe.strip()
    ):
        raise ConfigError("recipe in trusted project config must be a non-empty string.")
    user_recipe = user_cfg.get("recipe")
    chosen_ref = str(recipe_ref or project_recipe or user_recipe or DEFAULT_RECIPE)
    project_selected = loaded_recipe is None and not recipe_ref and project_recipe is not None

    loaded: LoadedRecipe | None
    try:
        if loaded_recipe is not None:
            loaded = loaded_recipe
        elif project_selected and tree is not None and is_recipe_path(chosen_ref):
            loaded = _load_trusted_recipe(tree, chosen_ref)
            if loaded is None:
                raise RecipeError(f"Recipe file not found at {tree.short_revision}: {chosen_ref}")
        else:
            loaded = load_recipe(
                repo_root,
                chosen_ref,
                trusted_tree=tree,
                user_home=user_home,
            )
    except RecipeError as exc:
        raise ConfigError(str(exc)) from exc

    # Check the bytes actually parsed, even if the file changed while resolving the PR.
    if (
        expected_recipe_revision is not None
        and hashlib.sha256(loaded.text.encode()).hexdigest() != expected_recipe_revision
    ):
        raise ConfigError("The recipe changed since saving. Reload it before previewing.")
    recipe = loaded.recipe
    recipe_source = loaded.source
    recipe_model_source = "recipe"
    saved_backend_defaults: starter_defaults.StarterDefaults | None = None
    configured_provider_limit: tuple[str, ...] | None = None
    if loaded.source == BUILTIN_SOURCE:
        try:
            saved_defaults = starter_defaults.read(user_home or magoo_home())
            if loaded.name in saved_defaults:
                saved_backend_defaults = starter_defaults.StarterDefaults.model_validate(
                    saved_defaults[loaded.name]
                )
                recipe = starter_defaults.apply(recipe, saved_backend_defaults)
                configured_provider_limit = _intersect_provider_limits(
                    user_cfg.get("providers"), project_cfg.get("providers")
                )
                allowed = _intersect_provider_limits(
                    saved_backend_defaults.providers, configured_provider_limit
                )
                recipe = recipe.model_copy(update={"providers": allowed})
                # A saved null effort deliberately uses the selected model's default.
                user_cfg = {**user_cfg, "effort": None}
                recipe_source += " with personal defaults"
                recipe_model_source = "saved setup"
        except (RuntimeError, ValueError) as exc:
            raise ConfigError(f"Cannot load review defaults for `{loaded.name}`: {exc}") from exc

    # A project-selected recipe cannot opt in to the reviewer's MCP servers.
    if project_selected or loaded.source.startswith("trusted repo"):
        all_seats: list[Seat] = [
            *recipe.reviewers,
            recipe.challenger,
            *([recipe.baseline] if recipe.baseline else []),
            *([recipe.synthesizer] if recipe.synthesizer else []),
            recipe.effective_final_challenge(),
        ]
        if any(seat.mcp for seat in all_seats):
            raise ConfigError(
                f"Repository recipe `{loaded.name}` cannot enable MCP servers automatically. "
                "Select a personal recipe or an explicit recipe path with `--recipe`."
            )

    # Apply project reporting / provider / weight / release_context settings.
    reporting_updates: dict[str, Any] = {}
    for field_name in ("min_priority", "confidence", "max_findings", "verbosity", "max_comments"):
        if field_name in project_cfg and project_cfg[field_name] is not None:
            reporting_updates[field_name] = project_cfg[field_name]
        if field_name in explicit:
            reporting_updates[field_name] = explicit[field_name]
    if reporting_updates:
        try:
            new_reporting = ReportingPolicy.model_validate(
                {**recipe.reporting.model_dump(), **reporting_updates}
            )
        except ValidationError as exc:
            raise ConfigError(_format_validation_error(exc)) from exc
        recipe = recipe.model_copy(update={"reporting": new_reporting})

    # Providers: project or user config can restrict if recipe leaves it unset.
    if recipe.providers is None:
        raw_providers = project_cfg.get("providers") or user_cfg.get("providers")
        if raw_providers is not None:
            recipe = recipe.model_copy(
                update={"providers": tuple(str(p).strip().lower() for p in raw_providers)}
            )

    # Timeout override.
    if "timeout" in explicit:
        try:
            timeout = Recipe(turn_timeout=explicit["timeout"]).turn_timeout
        except ValidationError as exc:
            raise ConfigError(_format_validation_error(exc)) from exc
        recipe = recipe.model_copy(update={"turn_timeout": timeout})

    # Apply CLI seat/lens overrides cleanly.
    try:
        recipe, model_sources = _apply_seat_overrides(
            recipe,
            profile=loaded.name if loaded.source == BUILTIN_SOURCE else DEFAULT_RECIPE,
            recipe_model_source=recipe_model_source,
            explicit=explicit,
            user_cfg=user_cfg,
            default_tool_fn=default_tool_fn,
        )
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc

    # Context resolution (auto trusted + project + explicit CLI).
    context: list[str] = []
    context_sources: list[str] = []
    if auto_context and not explicit.get("no_auto_context"):
        auto_vals, auto_srcs = discover_context(tree)
        context.extend(auto_vals)
        context_sources.extend(auto_srcs)
    if "context" in project_cfg:
        proj_vals, proj_srcs = _project_context(project_cfg["context"], tree)
        context.extend(proj_vals)
        context_sources.extend(proj_srcs)
    cli_context = list(explicit.get("context") or [])
    context.extend(_expand_cli_context(cli_context, repo_root))
    context_sources.extend("explicit CLI context" for _ in cli_context)

    # Preview can include the launch repository for a cross-repository PR.
    try:
        extra_repos = resolve_related_repositories(
            list(explicit.get("extra_repos") or []),
            primary_repo=repo_root,
            cross_repository=cross_repository,
            include_launch_snapshot=include_launch_snapshot,
        )
    except RelatedRepositoryError as exc:
        raise ConfigError(str(exc)) from exc

    weight = list(project_cfg.get("weight") or [])
    if "weight" in explicit:
        weight = list(explicit["weight"])

    scoped_lenses = list(explicit.get("lens") or [])
    release_context = explicit.get("release_context") or project_cfg.get("release_context")
    if "require_baseline_isolation" in explicit:
        require_baseline_isolation = bool(explicit["require_baseline_isolation"])
    else:
        for label, cfg_map in (("trusted project config", project_cfg), ("user config", user_cfg)):
            raw_iso = cfg_map.get("require_baseline_isolation")
            if raw_iso is not None and not isinstance(raw_iso, bool):
                raise ConfigError(f"`require_baseline_isolation` in {label} must be a boolean.")
        require_baseline_isolation = bool(
            recipe.require_baseline_isolation
            or project_cfg.get("require_baseline_isolation")
            or user_cfg.get("require_baseline_isolation")
        )
    post_mode = explicit.get("post") or project_cfg.get("post") or "draft"
    if post_mode == "auto" and "post" not in explicit:
        raise ConfigError(
            "trusted project config cannot authorize `post: auto`. Pass `--post auto` on the CLI."
        )

    records, lens_errors = read_project_lenses(
        repo_root, trusted_tree=tree, include_drafts=lens_drafts
    )
    if lens_errors:
        raise ConfigError("Project lenses are invalid: " + " ".join(lens_errors))
    library = tuple(record.lens for record in records)

    audit = ResolutionAudit(
        trusted_revision=tree.source.revision if tree else "",
        trusted_source=tree.source.description if tree else "no repository tree",
        project_config=project_config_name,
        selected_recipe=loaded.name,
        recipe_source=recipe_source,
        settings={"recipe": recipe_source},
        model_sources=model_sources,
        provider_overrides=_provider_overrides(
            loaded.name, recipe, saved_backend_defaults, explicit, configured_provider_limit
        ),
        context_sources=context_sources,
    )
    try:
        return ResolvedRunConfig(
            recipe=recipe,
            library=library,
            recipe_name=loaded.name,
            recipe_source=recipe_source,
            auto_turn_timeout=loaded.source == BUILTIN_SOURCE and "timeout" not in explicit,
            instruction=list(explicit.get("instruction") or []),
            weight=weight,
            scoped_lenses=scoped_lenses,
            capacity_candidates=capacity_candidates,
            context=context,
            extra_repos=extra_repos,
            release_context=release_context,
            require_baseline_isolation=require_baseline_isolation,
            post=post_mode,
            keep_worktree=bool(explicit.get("keep_worktree", False)),
            audit=audit,
        )
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def parse_seat_spec(spec: str, index: int = 1) -> ReviewerSeat:
    """Parse ``LENSES:TOOL[:MODEL[:EFFORT]]`` into a validated ``ReviewerSeat``."""
    parts = [part.strip() for part in spec.split(":")]
    if len(parts) < 2 or len(parts) > 4:
        raise ConfigError(
            f"Invalid --seat spec `{spec}`. Expected LENSES:TOOL[:MODEL[:EFFORT]], "
            "e.g. `security:claude:claude-opus-5.6:high` or `all:codex`."
        )
    lenses_raw, tool_raw = parts[0], parts[1]
    model_raw = parts[2] if len(parts) >= 3 else ""
    effort_raw = parts[3] if len(parts) == 4 else ""
    if not lenses_raw or not tool_raw:
        raise ConfigError(
            f"Invalid --seat spec `{spec}`: both LENSES and TOOL are required "
            "(e.g. `security,concurrency:claude:claude-opus-5.6:high`)."
        )

    lenses: str | tuple[str, ...]
    if lenses_raw.lower() == "all":
        lenses = "all"
        seat_id = "reviewer" if index == 1 else f"reviewer-{index}"
    else:
        raw_slugs = [slug.strip() for slug in lenses_raw.split(",") if slug.strip()]
        if not raw_slugs:
            raise ConfigError(f"Invalid --seat spec `{spec}`: at least one lens is required.")
        normalized_list: list[str] = []
        for slug in raw_slugs:
            norm = normalize_lens(slug)
            if norm is None:
                raise ConfigError(f"Invalid --seat spec `{spec}`: unknown lens `{slug}`.")
            if norm not in normalized_list:
                normalized_list.append(norm)
        normalized = tuple(normalized_list)
        lenses = normalized
        seat_id = normalized[0] if len(normalized) == 1 else f"seat-{index}"

    try:
        return ReviewerSeat(
            id=seat_id,
            tool=tool_raw,
            model=model_raw or None,
            effort=effort_raw or None,
            lenses=lenses,
        )
    except ValidationError as exc:
        raise ConfigError(f"Invalid --seat spec `{spec}`: {_format_validation_error(exc)}") from exc


def _intersect_provider_limits(*limits: Iterable[str] | None) -> tuple[str, ...] | None:
    sets = [
        {str(company).strip().lower() for company in limit} for limit in limits if limit is not None
    ]
    return tuple(sorted(set.intersection(*sets))) if sets else None


def _provider_overrides(
    profile: str,
    recipe: Recipe,
    saved: starter_defaults.StarterDefaults | None,
    explicit: dict[str, Any],
    configured_limit: tuple[str, ...] | None,
) -> dict[str, tuple[str, ...] | None]:
    """Use configured policy for explicitly changed seats in a saved setup."""
    if saved is None or "providers" in explicit:
        return {}

    stage_overrides = {
        "baseline": "baseline",
        "challenger": "challenge",
        "synthesizer": "synthesizer",
        "final-challenge": "final_challenge",
    }
    global_override = bool(explicit.get("tool") or explicit.get("model"))
    overrides = {}
    for seat_id, seat in starter_defaults.seats_for(recipe).items():
        stage = stage_overrides.get(seat_id)
        if stage:
            requested = (
                global_override or explicit.get(f"{stage}_tool") or explicit.get(f"{stage}_model")
            )
        else:
            requested = global_override or explicit.get("seat")
        if not requested:
            continue
        prior = saved.seats.get(seat_id)
        if prior is None:
            overrides[seat_id] = configured_limit
            continue
        prior_model = prior.model or model_defaults.default_model(profile, prior.tool.value)
        if (seat.tool, seat.model) != (prior.tool.value, prior_model):
            overrides[seat_id] = configured_limit
    return overrides


def _parse_providers_override(raw: list[str]) -> tuple[str, ...] | None:
    items = [piece.strip().lower() for entry in raw for piece in entry.split(",") if piece.strip()]
    if not items:
        raise ConfigError("--providers requires at least one company name or `any`.")
    if any(item in {"any", "*"} for item in items):
        return None
    return tuple(dict.fromkeys(items))


def _apply_seat_overrides(
    recipe: Recipe,
    *,
    profile: str,
    recipe_model_source: str,
    explicit: dict[str, Any],
    user_cfg: dict[str, Any],
    default_tool_fn: Any = None,
) -> tuple[Recipe, dict[str, str]]:
    """Resolve stage, reviewer, and resource overrides for this invocation."""
    global_tool: str | None = explicit.get("tool")
    global_model: str | None = explicit.get("model")
    global_effort: str | None = explicit.get("effort")
    user_tool: str | None = user_cfg.get("tool")
    user_model: str | None = user_cfg.get("model")
    user_effort: str | None = user_cfg.get("effort")

    detected_tool: str | None = None
    model_sources: dict[str, str] = {}

    def _pin_backend(
        seat_id: str,
        tool: str,
        model: str | None,
        source: str,
        effort: str | None,
        *,
        explicit_effort: bool,
        effort_source: Seat | None = None,
    ) -> dict[str, Any]:
        defaulted_model = not model
        if not model:
            model = model_defaults.default_model(profile, tool)
            if model is None:
                raise ConfigError(
                    f"{seat_id}: Magoo has no default review model for {tool!r} in "
                    f"recipe {profile!r}. Choose an explicit model for this seat or another tool."
                )
            source = "Magoo profile default"
        # Effort paired with this backend in the recipe is intentional. Omit
        # recipe and user defaults when the selected model cannot use them.
        paired_effort = (
            effort_source is not None
            and effort_source.effort is not None
            and effort_source.model == model
            and effort_source.tool in {None, tool}
        )
        if not explicit_effort and (defaulted_model or not paired_effort):
            effort = model_defaults.default_model_effort(tool, model, effort)
        model_sources[seat_id] = source
        return {"tool": tool, "model": model, "effort": effort}

    def _resolve_default_tool() -> str:
        nonlocal detected_tool
        if detected_tool is None:
            if default_tool_fn is not None:
                detected_tool = str(default_tool_fn())
            else:
                from magoo.engine.catalog import default_tool

                detected_tool = default_tool()
        return detected_tool

    def _update_seat(
        seat_id: str,
        seat: Seat,
        *,
        inherited_source: str | None = None,
        seat_tool: str | None = None,
        seat_model: str | None = None,
        seat_effort: str | None = None,
    ) -> dict[str, Any]:
        tool = seat_tool or global_tool or seat.tool or user_tool
        if not tool:
            tool = _resolve_default_tool()
        # If CLI overrode the tool to something different from the recipe's seat tool,
        # clear the recipe's model unless an explicit model override was also given.
        tool_changed = (seat_tool is not None and seat_tool != seat.tool) or (
            global_tool is not None and seat.tool is not None and global_tool != seat.tool
        )
        model: str | None = None
        source = inherited_source or recipe_model_source
        if seat_model is not None or global_model is not None:
            model = seat_model if seat_model is not None else global_model
            source = "per-run override"
        elif not tool_changed:
            if seat.model is not None:
                model = seat.model
            elif seat.tool is None and (user_tool is None or tool == user_tool):
                model = user_model
                source = "user configuration"
        assigned_effort = seat_effort or global_effort
        return _pin_backend(
            seat_id,
            tool,
            model,
            source,
            assigned_effort or seat.effort or user_effort,
            explicit_effort=bool(assigned_effort),
            effort_source=seat,
        )

    if explicit.get("no_baseline"):
        raise ConfigError("Every review requires a blind baseline. Remove --no-baseline.")

    # Reviewers (replaced by --seat specs if given, optionally scoped by --lens).
    scoped_lenses: list[str] = list(explicit.get("lens") or [])
    raw_seat_specs: list[str] = list(explicit.get("seat") or [])
    new_reviewers: list[ReviewerSeat] = []

    if raw_seat_specs:
        used_ids: set[str] = set()
        parsed_seats: list[ReviewerSeat] = []
        seats_with_effort: set[str] = set()
        for idx, spec in enumerate(raw_seat_specs, start=1):
            parsed = parse_seat_spec(spec, index=idx)
            base_id = parsed.id
            unique_id = base_id
            suffix = 2
            while unique_id in used_ids:
                unique_id = f"{base_id}-{suffix}"
                suffix += 1
            used_ids.add(unique_id)
            updates: dict[str, Any] = {"id": unique_id}
            if parsed.effort is not None or global_effort:
                seats_with_effort.add(unique_id)
            if parsed.effort is None and (global_effort or user_effort):
                updates["effort"] = global_effort or user_effort
            parsed_seats.append(parsed.model_copy(update=updates))

        for reviewer in parsed_seats:
            if scoped_lenses:
                assigned = reviewer.resolved_lenses()
                overlap = tuple(lens for lens in assigned if lens in scoped_lenses)
                if not overlap:
                    continue
                reviewer = reviewer.model_copy(update={"lenses": overlap})
            new_reviewers.append(reviewer)
        if not new_reviewers:
            first_seat = parsed_seats[0]
            new_reviewers.append(first_seat.model_copy(update={"lenses": tuple(scoped_lenses)}))
        new_reviewers = [
            reviewer.model_copy(
                update=_pin_backend(
                    reviewer.id,
                    reviewer.tool or _resolve_default_tool(),
                    reviewer.model,
                    "per-run override",
                    reviewer.effort,
                    explicit_effort=reviewer.id in seats_with_effort,
                )
            )
            for reviewer in new_reviewers
        ]
    else:
        for reviewer in recipe.reviewers:
            if scoped_lenses:
                assigned = reviewer.resolved_lenses()
                overlap = tuple(lens for lens in assigned if lens in scoped_lenses)
                if not overlap:
                    continue
                reviewer = reviewer.model_copy(update={"lenses": overlap})
            new_reviewers.append(reviewer.model_copy(update=_update_seat(reviewer.id, reviewer)))
        if not new_reviewers:
            # Scoped lenses didn't match a subset; attach them to the first reviewer.
            first = recipe.reviewers[0]
            updates = _update_seat(first.id, first)
            updates["lenses"] = tuple(scoped_lenses)
            new_reviewers.append(first.model_copy(update=updates))

    missing_lenses = [
        lens
        for lens in scoped_lenses
        if not any(lens in reviewer.resolved_lenses() for reviewer in new_reviewers)
    ]
    if missing_lenses:
        first = new_reviewers[0]
        new_reviewers[0] = first.model_copy(
            update={"lenses": (*first.resolved_lenses(), *missing_lenses)}
        )

    if scoped_lenses:
        for index, reviewer in enumerate(new_reviewers):
            assigned_lenses = set(reviewer.resolved_lenses())
            instructions = {
                lens: text
                for lens, text in reviewer.lens_instructions.items()
                if lens in assigned_lenses
            }
            new_reviewers[index] = reviewer.model_copy(update={"lens_instructions": instructions})

    # Challenger seat.
    challenger_updates = _update_seat(
        "challenger",
        recipe.challenger,
        seat_tool=explicit.get("challenge_tool"),
        seat_model=explicit.get("challenge_model"),
        seat_effort=explicit.get("challenge_effort"),
    )
    if "rigor" in explicit:
        challenger_updates["rigor"] = explicit["rigor"]
    new_challenger = ChallengerSeat.model_validate(
        {**recipe.challenger.model_dump(), **challenger_updates}
    )

    # Existing single-witness recipe files inherit a baseline from their challenger.
    base_baseline = recipe.baseline or Seat(
        tool=new_challenger.tool, model=new_challenger.model, effort=new_challenger.effort
    )
    new_baseline = base_baseline.model_copy(
        update=_update_seat(
            "baseline",
            base_baseline,
            inherited_source=model_sources["challenger"] if recipe.baseline is None else None,
            seat_tool=explicit.get("baseline_tool"),
            seat_model=explicit.get("baseline_model"),
            seat_effort=explicit.get("baseline_effort"),
        )
    )
    seat_options = _parse_seat_options(
        explicit.get("seat_options", []),
        {
            "baseline",
            "challenger",
            "synthesizer",
            "final-challenge",
            *(r.id for r in new_reviewers),
        },
    )
    new_challenger = _with_seat_options(new_challenger, seat_options.get("challenger", {}))

    base_synth = recipe.synthesizer or Seat(
        tool=new_challenger.tool,
        model=new_challenger.model,
        effort=new_challenger.effort,
        search_commands=new_challenger.search_commands,
    )
    new_synth = base_synth.model_copy(
        update=_update_seat(
            "synthesizer",
            base_synth,
            inherited_source=model_sources["challenger"] if recipe.synthesizer is None else None,
            seat_tool=explicit.get("synthesizer_tool"),
            seat_model=explicit.get("synthesizer_model"),
            seat_effort=explicit.get("synthesizer_effort"),
        )
    )

    # Resolve inherited fields from the effective draft challenger. A model declared
    # in the final-challenge recipe belongs to that recipe's original effective tool.
    final_spec = recipe.final_challenge or Seat()
    final_fields = final_spec.model_fields_set
    recipe_tool = (global_tool or final_spec.tool) if final_spec.tool else new_challenger.tool
    final_tool = explicit.get("final_challenge_tool") or recipe_tool or _resolve_default_tool()
    final_source = recipe_model_source
    if "final_challenge_model" in explicit:
        final_model = explicit["final_challenge_model"] or None
        final_source = "per-run override"
    elif global_model is not None and (final_spec.tool or "model" in final_fields):
        final_model = global_model or None
        final_source = "per-run override"
    elif "model" in final_fields:
        original_tool = final_spec.tool or recipe.challenger.tool or user_tool
        final_model = final_spec.model if original_tool in {None, final_tool} else None
    else:
        final_model = new_challenger.model if final_tool == new_challenger.tool else None
        final_source = model_sources["challenger"]
    final_effort = (
        global_effort or final_spec.effort if "effort" in final_fields else new_challenger.effort
    )
    final_effort_source = (
        recipe.effective_final_challenge() if "effort" in final_fields else new_challenger
    )
    base_final = recipe.model_copy(
        update={"challenger": new_challenger}
    ).effective_final_challenge()
    final_override_effort = explicit.get("final_challenge_effort")
    new_final = base_final.model_copy(
        update=_pin_backend(
            "final-challenge",
            final_tool,
            final_model,
            final_source,
            final_override_effort or final_effort,
            explicit_effort=bool(final_override_effort or global_effort),
            effort_source=final_effort_source,
        )
    )

    # Provider allowlist resolution.
    providers = recipe.providers
    if "providers" in explicit:
        providers = _parse_providers_override(list(explicit["providers"]))

    resolved = recipe.model_copy(
        update={
            "baseline": _with_seat_options(new_baseline, seat_options.get("baseline", {})),
            "reviewers": tuple(
                _with_seat_options(r, seat_options.get(r.id, {})) for r in new_reviewers
            ),
            "challenger": new_challenger,
            "synthesizer": _with_seat_options(new_synth, seat_options.get("synthesizer", {})),
            "final_challenge": _with_seat_options(
                new_final, seat_options.get("final-challenge", {})
            ),
            "combine_challenge_and_classify": False,
            "providers": providers,
        }
    )
    return resolved, model_sources


def _parse_seat_options(values: list[str], seat_ids: set[str]) -> dict[str, dict[str, Any]]:
    allowed = {"instructions", "skills", "mcp", "search_commands"}
    options: dict[str, dict[str, Any]] = {}
    for value in values:
        seat_id, separator, encoded = value.partition("=")
        if not separator:
            raise ConfigError("--seat-options expects SEAT=JSON.")
        if seat_id not in seat_ids:
            raise ConfigError(
                f"Unknown --seat-options seat {seat_id!r}. "
                f"Choose from: {', '.join(sorted(seat_ids))}."
            )
        try:
            overrides = json.loads(encoded)
        except (ValueError, RecursionError) as exc:
            raise ConfigError(f"Invalid JSON for --seat-options {seat_id!r}.") from exc
        if not isinstance(overrides, dict) or set(overrides) - allowed:
            raise ConfigError(
                "--seat-options requires a JSON object with instructions, skills, mcp, "
                "or search_commands."
            )
        options.setdefault(seat_id, {}).update(overrides)
    return options


def _with_seat_options(seat: SeatType, overrides: dict[str, Any]) -> SeatType:
    if not overrides:
        return seat
    return type(seat).model_validate({**seat.model_dump(), **overrides})


def _explicit_values(overrides: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if isinstance(value, list) and not value:
            continue
        out[key] = value
    return out


def _check_project_authority(project_cfg: dict[str, Any], *, explicit: dict[str, Any]) -> None:
    for key in _SENSITIVE_PROJECT_FIELDS:
        if key not in project_cfg or project_cfg[key] is None:
            continue
        if key in explicit:
            continue
        val = project_cfg[key]
        if key == "post" and val != "auto":
            continue
        if key == "max_comments" and isinstance(val, int) and val <= 10:
            continue
        raise ConfigError(
            f"Trusted project config cannot authorize `{key}`. "
            f"Pass `{_CLI_HINTS[key]}` explicitly on the CLI to grant that capability."
        )


def _project_context(raw: Any, tree: TrustedTree | None) -> tuple[list[str], list[str]]:
    if not isinstance(raw, list):
        raise ConfigError("context in trusted project config must be a list.")
    out: list[str] = []
    sources: list[str] = []
    for item in raw:
        if isinstance(item, str):
            _reject_unsafe_literal_path(item)
            out.append(item)
            sources.append("trusted project literal context")
            continue
        if not isinstance(item, dict) or set(item) not in ({"file"}, {"text"}):
            raise ConfigError(
                "context entries must be strings, `{file: path}`, or `{text: value}`."
            )
        if "text" in item:
            if not isinstance(item["text"], str):
                raise ConfigError("context `text` must be a string.")
            out.append(item["text"])
            sources.append("trusted project literal context")
            continue
        path = item["file"]
        if not isinstance(path, str):
            raise ConfigError("context `file` must be a string path.")
        if tree is None:
            raise ConfigError("context file references require a trusted Git tree.")
        try:
            normalized = normalize_tree_path(path)
            text = tree.read_text(normalized)
        except TrustedTreeError as exc:
            raise ConfigError(str(exc)) from exc
        assert text is not None
        out.append(f"From trusted `{normalized}` at {tree.short_revision}:\n{text.strip()}")
        sources.append(f"trusted project context file `{normalized}`")
    return out, sources


def _reject_unsafe_literal_path(value: str) -> None:
    candidate = Path(value)
    if candidate.is_absolute() or "\\" in value or ".." in candidate.parts:
        raise ConfigError(
            f"Trusted project context cannot reference an absolute or parent path: {value}. "
            "Use a contained `{file: path}` entry or pass `--context` explicitly."
        )


def _expand_cli_context(values: list[str], repo_root: Path) -> list[str]:
    out: list[str] = []
    for value in values:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = repo_root / candidate
        if candidate.is_file():
            body = candidate.read_text(encoding="utf-8").strip()
            out.append(f"From explicit CLI file `{value}`:\n{body}")
        else:
            out.append(value)
    return out


def _format_validation_error(exc: ValidationError) -> str:
    lines: list[str] = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"]) or "config"
        lines.append(f"{field}: {error['msg']}")
    return "; ".join(lines)
