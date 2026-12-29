"""Boundary checks for release permissions, ordering and hostile dispatch inputs."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

_WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def _workflow(name: str) -> dict:
    return yaml.load((_WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def test_upload_authority_is_isolated_from_checked_out_code() -> None:
    workflow = _workflow("publish.yml")
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert jobs["publish"]["permissions"] == {"id-token": "write"}
    assert jobs["publish"]["environment"] == "pypi"
    assert all("run" not in step for step in jobs["publish"]["steps"])
    assert all("checkout" not in step.get("uses", "") for step in jobs["publish"]["steps"])
    assert jobs["build"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "read",
    }
    assert "permissions" not in jobs["verify"]
    assert jobs["release-notes"]["permissions"] == {"contents": "write"}


def test_notes_depend_on_public_verification_and_cannot_publish_from_an_event() -> None:
    jobs = _workflow("publish.yml")["jobs"]
    assert jobs["publish"]["needs"] == "build"
    assert "publish" in jobs["verify"]["needs"]
    assert "verify" in jobs["release-notes"]["needs"]
    assert set(_workflow("release.yml")["on"]) == {"workflow_call"}


@pytest.mark.parametrize(
    ("tag", "ref", "accepted"),
    [
        ("v0.1.0", "refs/tags/v0.1.0", True),
        ("v0.1.0", "refs/heads/main", False),
        ("v0.1.0", "refs/tags/v0.1.1", False),
        ("", "refs/heads/main", False),
        ("main", "refs/heads/main", False),
        ("vnext", "refs/tags/vnext", False),
        ("v0.1.0\nother=value", "refs/tags/v0.1.0", False),
    ],
)
def test_dispatch_requires_an_exact_matching_tag_before_writing_output(
    tag: str, ref: str, accepted: bool, tmp_path: Path
) -> None:
    resolver = _workflow("publish.yml")["jobs"]["build"]["steps"][0]
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", resolver["run"]],
        env={
            "PATH": os.defpath,
            "RELEASE_TAG": tag,
            "GITHUB_REF": ref,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted
    assert output.read_text() == (f"value={tag}\n" if accepted else "")
