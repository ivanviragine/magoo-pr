"""Read review settings from the current checkout or an exact Git tree."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from magoo.git import repo as git
from magoo.targets.base import TrustedSource


class TrustedTreeError(RuntimeError):
    """Trusted repository material is missing, ambiguous, or unsafe."""


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """One exact entry in a pinned Git tree."""

    path: str
    mode: str
    object_type: str
    object_id: str

    @property
    def is_regular_file(self) -> bool:
        return self.object_type == "blob" and self.mode.startswith("100")


@dataclass(frozen=True, slots=True)
class TrustedTree:
    """The source of project configuration, independent of the diff being reviewed."""

    repo_root: Path
    source: TrustedSource

    def entry(self, raw_path: str) -> TreeEntry | None:
        path = normalize_tree_path(raw_path)
        proc = git.run_git(
            "ls-tree", "-z", "--full-tree", self.source.revision, "--", path, cwd=self.repo_root
        )
        records = [record for record in proc.stdout.split("\0") if record]
        if not records:
            return None
        if len(records) != 1:
            raise TrustedTreeError(f"Trusted path is ambiguous: {raw_path}")
        header, separator, returned_path = records[0].partition("\t")
        if not separator or returned_path != path:
            raise TrustedTreeError(f"Trusted path did not resolve exactly: {raw_path}")
        try:
            mode, object_type, object_id = header.split(" ", 2)
        except ValueError as exc:
            raise TrustedTreeError(f"Git returned an invalid tree entry for {raw_path}") from exc
        return TreeEntry(path=path, mode=mode, object_type=object_type, object_id=object_id)

    def read_bytes(self, raw_path: str, *, required: bool = True) -> bytes | None:
        """Read the selected bytes. Pinned reads never consult the checkout."""
        if self.source.local:
            try:
                local_path = self.repo_root / raw_path
                if not local_path.is_file():
                    if not required:
                        return None
                    raise TrustedTreeError(f"Expected a project file: {raw_path}")
                return local_path.read_bytes()
            except FileNotFoundError as exc:
                if not required:
                    return None
                raise TrustedTreeError(f"Local file not found: {raw_path}") from exc
            except OSError as exc:
                raise TrustedTreeError(str(exc)) from exc
        entry = self.entry(raw_path)
        if entry is None:
            if required:
                raise TrustedTreeError(
                    f"Trusted context file does not exist at {self.short_revision}: {raw_path}"
                )
            return None
        return self.read_blob(entry)

    def read_blob(self, entry: TreeEntry) -> bytes:
        """Read the bytes of a regular entry obtained from the pinned tree."""
        if not entry.is_regular_file:
            kind = "symbolic link" if entry.mode == "120000" else entry.object_type
            raise TrustedTreeError(
                f"Trusted context path must be a regular file, not {kind}: {entry.path}"
            )
        return git.run_git(
            "cat-file", "blob", entry.object_id, cwd=self.repo_root, text=False
        ).stdout

    def read_text(self, raw_path: str, *, required: bool = True) -> str | None:
        """Read one regular UTF-8 file without following tree symlinks."""
        content = self.read_bytes(raw_path, required=required)
        try:
            return None if content is None else content.decode("utf-8")
        except UnicodeError as exc:
            raise TrustedTreeError(f"Trusted context file is not valid UTF-8: {raw_path}") from exc

    def list_files(self, prefix: str, *, recursive: bool = False) -> list[str]:
        """List regular files under a normalized tree directory prefix."""
        if self.source.local:
            folder = self.repo_root / prefix
            files = folder.rglob("*") if recursive else folder.glob("*")
            return sorted(p.relative_to(self.repo_root).as_posix() for p in files if p.is_file())
        normalized = normalize_tree_path(prefix)
        proc = git.run_git(
            "ls-tree",
            *(["-r"] if recursive else []),
            "-z",
            "--full-tree",
            self.source.revision,
            "--",
            f"{normalized}/",
            cwd=self.repo_root,
        )
        found: list[str] = []
        for record in proc.stdout.split("\0"):
            if not record:
                continue
            header, separator, returned_path = record.partition("\t")
            if not separator:
                continue
            parts = header.split(" ", 2)
            if len(parts) != 3:
                continue
            mode, object_type, _object_id = parts
            if object_type == "blob" and mode.startswith("100"):
                found.append(returned_path)
        return sorted(found)

    @property
    def short_revision(self) -> str:
        return "checkout" if self.source.local else self.source.revision[:12]


def normalize_tree_path(raw_path: str) -> str:
    """Return a canonical relative POSIX tree path or reject it.

    Git accepts surprising path spellings; rejecting rather than cleaning them
    makes containment inspectable and prevents ``../`` from changing meaning.
    """
    if not isinstance(raw_path, str) or not raw_path or "\0" in raw_path:
        raise TrustedTreeError("Trusted context path must be a non-empty relative path.")
    if "\\" in raw_path:
        raise TrustedTreeError(f"Trusted context path uses an ambiguous separator: {raw_path}")
    candidate = PurePosixPath(raw_path)
    if candidate.is_absolute() or Path(raw_path).is_absolute():
        raise TrustedTreeError(f"Trusted context path must be relative: {raw_path}")
    if any(part in {"", ".", ".."} for part in candidate.parts):
        raise TrustedTreeError(f"Trusted context path must be normalized and contained: {raw_path}")
    normalized = candidate.as_posix()
    if normalized != raw_path:
        raise TrustedTreeError(f"Trusted context path must be normalized: {raw_path}")
    return normalized
