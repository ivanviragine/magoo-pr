"""Project lens library: checklists shared by every recipe in a checkout."""

from __future__ import annotations

import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import ValidationError

from magoo.git.trusted import TrustedTree, TrustedTreeError
from magoo.method.lenses import LENSES
from magoo.recipes.models import CustomLens, Recipe

PROJECT_LENSES_DIR = ".magoo/lenses"
_SUFFIXES = (".yml", ".yaml")


class LensError(RuntimeError):
    """A project lens file is missing, invalid, or unsafe to write."""


@dataclass(frozen=True)
class LensRecord:
    """One library checklist and whether this checkout still matches git."""

    lens: CustomLens
    source: Literal["committed", "draft"]
    revision: str


def read_project_lenses(
    repo_root: Path, *, trusted_tree: TrustedTree | None, include_drafts: bool = False
) -> tuple[list[LensRecord], list[str]]:
    """Return library lenses and readable errors.

    By default only lenses committed to the trusted revision count, the same rule
    that applies to named project recipes. With ``include_drafts`` the checkout's
    ``.magoo/lenses`` directory is the list: a deleted file stays deleted, and an
    edited file replaces the committed checklist. A missing directory keeps the
    committed lenses. Only the workspace, where the person at the keyboard writes
    the drafts, asks for them.
    """
    trusted, trusted_errors = _trusted_texts(trusted_tree)
    workdir: tuple[dict[str, str], list[str]] | None = None
    if include_drafts:
        try:
            workdir = _workdir_texts(repo_root)
        except LensError as exc:
            return [], [str(exc)]
    if workdir is None:
        texts = trusted
        origins = {lens_id: "committed" for lens_id in texts}
    else:
        texts = workdir[0]
        origins = {
            lens_id: "committed" if texts[lens_id] == trusted.get(lens_id) else "draft"
            for lens_id in texts
        }
        trusted_errors.extend(workdir[1])
    records: list[LensRecord] = []
    errors = list(trusted_errors)
    for lens_id in sorted(texts):
        try:
            lens = parse_lens_text(texts[lens_id], lens_id)
        except LensError as exc:
            errors.append(str(exc))
            continue
        source: Literal["committed", "draft"] = (
            "committed" if origins[lens_id] == "committed" else "draft"
        )
        records.append(LensRecord(lens=lens, source=source, revision=_revision(texts[lens_id])))
    return records, errors


def assigned_library_lenses(
    recipe: Recipe, library: tuple[CustomLens, ...]
) -> tuple[CustomLens, ...]:
    """Return the library checklists a recipe assigns, in first-use order."""
    known = {lens.id: lens for lens in library}
    missing: list[str] = []
    chosen: list[CustomLens] = []
    seen: set[str] = set()
    for reviewer in recipe.reviewers:
        slugs = () if reviewer.lenses == "all" else reviewer.lenses
        for slug in slugs:
            if slug in LENSES or slug in seen:
                continue
            lens = known.get(slug)
            if lens is None:
                missing.append(slug)
                continue
            seen.add(slug)
            chosen.append(lens)
    if missing:
        names = ", ".join(dict.fromkeys(missing))
        raise LensError(
            f"Unknown lens(es): {names}. Add them on the Lenses page and commit them to the base "
            "branch to use them outside the workspace, or choose a built-in lens."
        )
    return tuple(chosen)


def save_project_lens(
    repo_root: Path,
    *,
    lens_id: str,
    heading: str,
    instructions: str,
    revision: str,
) -> None:
    """Create or replace one ``.magoo/lenses/<id>.yml`` file."""
    try:
        lens = CustomLens(id=lens_id, heading=heading, instructions=instructions)
    except ValidationError as exc:
        raise LensError(f"Lens `{lens_id}` is invalid: {_invalid(exc)}") from exc
    folder = _folder(repo_root)
    folder.mkdir(parents=True, exist_ok=True)
    path = _existing_file(folder, lens.id)
    text = render_lens(lens)
    if not revision:
        if path is not None:
            raise LensError(f"Lens `{lens.id}` already exists.")
        path = folder / f"{lens.id}.yml"
        try:
            with path.open("x", encoding="utf-8") as target:
                target.write(text)
        except FileExistsError:
            raise LensError(f"Lens `{lens.id}` already exists.") from None
        return
    if path is None or path.is_symlink() or not path.is_file():
        raise LensError(f"Lens `{lens.id}` is not in this checkout. Reload the library.")
    if _revision(path.read_text(encoding="utf-8")) != revision:
        raise LensError("This lens changed on disk. Reload it before saving.")
    _replace(path, text)


def delete_project_lens(repo_root: Path, *, lens_id: str, revision: str) -> None:
    """Remove one lens file from the checkout. Commit the deletion to drop a committed lens."""
    try:
        slug = CustomLens(id=lens_id, heading="Lens", instructions="- Check.").id
    except ValidationError as exc:
        raise LensError(f"Lens `{lens_id}` is invalid: {_invalid(exc)}") from exc
    folder = _folder(repo_root)
    path = _existing_file(folder, slug)
    if path is None or path.is_symlink() or not path.is_file():
        raise LensError(f"Lens `{slug}` is not in this checkout.")
    if _revision(path.read_text(encoding="utf-8")) != revision:
        raise LensError("This lens changed on disk. Reload it before deleting.")
    path.unlink()


def parse_lens_text(text: str, lens_id: str) -> CustomLens:
    """Validate the YAML body of one lens file. The id is the filename."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise LensError(f"Lens `{lens_id}` is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise LensError(f"Lens `{lens_id}` must be a YAML mapping.")
    unknown = sorted(str(key) for key in data if key not in {"heading", "instructions"})
    if unknown:
        raise LensError(f"Lens `{lens_id}` has unsupported fields: {', '.join(unknown)}.")
    try:
        return CustomLens(
            id=lens_id,
            heading=str(data.get("heading", "")),
            instructions=str(data.get("instructions", "")),
        )
    except ValidationError as exc:
        raise LensError(f"Lens `{lens_id}` is invalid: {_invalid(exc)}") from exc


def render_lens(lens: CustomLens) -> str:
    """YAML body stored beside the id in the filename."""
    text = yaml.safe_dump(
        {"heading": lens.heading, "instructions": lens.instructions},
        sort_keys=False,
        allow_unicode=True,
    )
    return text if text.endswith("\n") else f"{text}\n"


def _trusted_texts(tree: TrustedTree | None) -> tuple[dict[str, str], list[str]]:
    if tree is None:
        return {}, []
    try:
        paths = tree.list_files(PROJECT_LENSES_DIR)
    except TrustedTreeError as exc:
        return {}, [str(exc)]
    texts: dict[str, str] = {}
    errors: list[str] = []
    for path in paths:
        name = path.removeprefix(f"{PROJECT_LENSES_DIR}/")
        if "/" in name:
            continue
        lens_id, problem = _classify_filename(name)
        if problem is not None:
            errors.append(problem)
            continue
        if lens_id is None:
            continue
        if lens_id in texts:
            errors.append(f"Multiple files use lens id `{lens_id}`.")
            continue
        try:
            content = tree.read_text(path, required=True)
        except TrustedTreeError as exc:
            errors.append(str(exc))
            continue
        if content is not None:
            texts[lens_id] = content
    return texts, errors


def _workdir_texts(repo_root: Path) -> tuple[dict[str, str], list[str]] | None:
    magoo = repo_root / ".magoo"
    folder = magoo / "lenses"
    if not folder.exists():
        return None
    if magoo.is_symlink() or folder.is_symlink():
        raise LensError("Project lenses must be regular files in .magoo/lenses.")
    texts: dict[str, str] = {}
    errors: list[str] = []
    try:
        candidates = sorted(folder.iterdir())
    except OSError as exc:
        raise LensError(f"Could not read .magoo/lenses: {exc}") from exc
    for candidate in candidates:
        lens_id, problem = _classify_filename(candidate.name)
        if problem is not None or candidate.is_symlink() or not candidate.is_file():
            if candidate.name.startswith("."):
                continue
            errors.append(problem or f"`.magoo/lenses/{candidate.name}` is not a lens file.")
            continue
        if lens_id is None or lens_id in texts:
            errors.append(f"Multiple files use lens id `{lens_id}`.")
            continue
        try:
            texts[lens_id] = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            errors.append(f"Lens `{lens_id}` could not be read: {exc}")
    return texts, errors


def _folder(repo_root: Path) -> Path:
    magoo = repo_root / ".magoo"
    folder = magoo / "lenses"
    if magoo.is_symlink() or folder.is_symlink():
        raise LensError("Project lenses must be regular files in .magoo/lenses.")
    return folder


def _existing_file(folder: Path, lens_id: str) -> Path | None:
    try:
        found = [path for path in folder.iterdir() if _classify_filename(path.name)[0] == lens_id]
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LensError(f"Could not read .magoo/lenses: {exc}") from exc
    if len(found) > 1:
        raise LensError(f"Multiple files use lens id `{lens_id}`.")
    return found[0] if found else None


def _classify_filename(filename: str) -> tuple[str | None, str | None]:
    """Return ``(id, error)``. Non-lens names produce an error and no id."""
    path = Path(filename)
    if path.suffix not in _SUFFIXES or not path.stem:
        return None, f"`.magoo/lenses/{filename}` is not a lens file."
    if path.stem.strip().lower() in LENSES:
        slug = path.stem.strip().lower()
        return (
            None,
            f"Lens `{slug}` is built in. Choose another name, "
            "or replace its checklist on a reviewer seat.",
        )
    try:
        return CustomLens(id=path.stem, heading="Lens", instructions="- Check.").id, None
    except ValidationError:
        return None, f"`.magoo/lenses/{filename}` is not a lens file."


def _replace(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temp:
        temp.write(text)
    try:
        Path(temp.name).replace(path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _revision(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _invalid(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"]) or "lens"
        parts.append(f"{field}: {error['msg']}")
    return "; ".join(parts)
