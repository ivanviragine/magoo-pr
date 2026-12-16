"""Validation and pinning for explicitly selected related repositories."""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from magoo.git import repo as git


class RelatedRepositoryError(RuntimeError):
    """A ``--repo`` path cannot satisfy the read-only snapshot contract."""


class RelatedRepository(BaseModel):
    """Pinned, validated related repository selected explicitly on the CLI.

    ``source_root`` is required to materialize the snapshot but is excluded from
    serialization. Manifests retain only the safe name/revision/snapshot ID.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    revision: str
    snapshot_id: str
    source_root: Path = Field(exclude=True, repr=False)
    snapshot_path: Path | None = Field(default=None, exclude=True, repr=False)

    def display(self) -> str:
        """Return a stable identifier suitable for previews and prompts."""
        return f"{self.name}@{self.revision[:12]} ({self.snapshot_id})"


def snapshot_id_for(index: int, source_root: Path, revision: str) -> str:
    identity = hashlib.sha256(str(source_root).encode()).hexdigest()[:8]
    return f"{index:02d}-{_slug(source_root.name)}-{revision[:12]}-{identity}"


def resolve_related_repositories(
    values: list[Path | str],
    *,
    primary_repo: Path,
    cross_repository: bool = False,
    include_launch_snapshot: bool = False,
) -> list[RelatedRepository]:
    """Canonicalize exact Git roots, reject overlap, and pin each ``HEAD``."""
    primary = primary_repo.resolve()
    home = Path.home().resolve()
    resolved: list[RelatedRepository] = []
    seen: set[Path] = set()

    def add_snapshot(root: Path, revision: str) -> None:
        resolved.append(
            RelatedRepository(
                name=root.name,
                revision=revision,
                snapshot_id=snapshot_id_for(len(resolved) + 1, root, revision),
                source_root=root,
            )
        )

    for raw in values:
        supplied = Path(raw).expanduser()
        try:
            candidate = supplied.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RelatedRepositoryError(f"--repo path does not exist: {raw}") from exc

        if candidate == Path(candidate.anchor):
            raise RelatedRepositoryError("--repo cannot expose the filesystem root.")
        if candidate == home:
            raise RelatedRepositoryError("--repo cannot expose the user's home directory.")
        if _overlaps(candidate, primary) and not (cross_repository and candidate == primary):
            raise RelatedRepositoryError(
                f"--repo must not be the primary repository or its ancestor/descendant: {raw}"
            )
        try:
            top = git.get_repo_root(candidate)
        except (git.GitError, NotADirectoryError) as exc:
            raise RelatedRepositoryError(
                f"--repo must be an exact Git repository root: {raw}"
            ) from exc
        if top != candidate:
            raise RelatedRepositoryError(
                f"--repo must name the exact Git top-level, not a nested path: {raw}"
            )
        if candidate in seen:
            raise RelatedRepositoryError(f"--repo was supplied more than once: {raw}")
        seen.add(candidate)

        add_snapshot(candidate, git.rev_parse(candidate, "HEAD"))

    if (
        cross_repository
        and include_launch_snapshot
        and primary not in seen
        and primary not in {home, Path(primary.anchor)}
        and (launch_revision := git.find_commit(primary, "HEAD")) is not None
    ):
        add_snapshot(primary, launch_revision)
    return resolved


def _overlaps(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _slug(value: str) -> str:
    slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in value)
    return slug.strip("-")[:40] or "repo"
