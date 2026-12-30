"""Build the same disposable launch workspace for preview and review turns."""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from crossby import api
from crossby.api import AIToolID, MCPServerConfig

if TYPE_CHECKING:
    from magoo.engine.plan import PlanInputs


@contextlib.contextmanager
def review_directory(checkout: Path) -> Iterator[Path]:
    """Create a launch directory outside the checkout and other Git workspaces."""
    parent = Path(tempfile.gettempdir()).resolve()
    if parent.is_relative_to(checkout.resolve()) or any(
        (folder / ".git").exists() or (folder / ".git").is_symlink()
        for folder in (parent, *parent.parents)
    ):
        raise api.WorkspaceError(
            "Magoo needs a temporary directory outside Git checkouts. Check TMPDIR."
        )
    with tempfile.TemporaryDirectory(prefix="magoo-seat-", dir=parent) as directory:
        yield Path(directory)


@contextlib.contextmanager
def owned_seat_workspace(
    *,
    seat_id: str,
    tool: AIToolID,
    checkout: Path,
    inputs: PlanInputs,
) -> Iterator[api.OwnedWorkspace]:
    """Provision a review seat with only the resources captured in its plan."""
    with review_directory(checkout) as scratch:
        skills_stage = scratch / "skills"
        skill_dirs: list[Path] = []
        executable_files: dict[Path, int] = {}
        for name, files in inputs.skills.get(seat_id, {}).items():
            for rel, resource in files.items():
                relative_path = Path(name) / rel
                if relative_path.is_absolute() or ".." in relative_path.parts:
                    raise api.WorkspaceError(f"Invalid saved skill path: {relative_path}")
                dest = skills_stage / relative_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(
                    resource.encode("utf-8") if isinstance(resource, str) else resource.to_bytes()
                )
                execute_bits = 0 if isinstance(resource, str) else resource.execute_bits & 0o111
                if execute_bits:
                    dest.chmod(dest.stat().st_mode | execute_bits)
                    executable_files[relative_path] = execute_bits
            skill_dirs.append(skills_stage / name)

        mcp_servers = {
            name: MCPServerConfig(**entry)
            for name, entry in inputs.mcp_defs.get(seat_id, {}).items()
        }
        owned = api.provision(
            api.OwnedWorkspaceSpec(
                path=scratch / "agent",
                tool=tool,
                instructions=inputs.instructions.get(seat_id),
                skills=tuple(skill_dirs),
                mcp_servers=api.inspection_servers(tool, checkout, mcp_servers),
            )
        )
        try:
            # Crossby may give copied skill files default permissions.
            for relative_path, execute_bits in executable_files.items():
                dest = owned.path / owned.layout.skills / relative_path
                dest.chmod(dest.stat().st_mode | execute_bits)
            yield owned
        finally:
            with contextlib.suppress(api.WorkspaceError):
                api.cleanup(owned)
