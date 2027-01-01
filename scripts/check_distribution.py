#!/usr/bin/env python3
"""Inspect Magoo's built distributions and smoke-test an installed wheel."""

from __future__ import annotations

import argparse
import configparser
import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

from release_preflight import DISTRIBUTION_NAME, ROOT, check_versions


def required_skill_files() -> tuple[str, ...]:
    """Return every package-data file Magoo needs to render its bundled skill."""
    skill_root = ROOT / "src" / "magoo" / "skill"
    return tuple(
        path.relative_to(ROOT / "src").as_posix()
        for path in sorted(skill_root.rglob("*"))
        if path.is_file()
    )


_BROWSER_RESOURCES = (
    "magoo/report/assets/report.css",
    "magoo/report/assets/report.js",
    "magoo/ui/assets/index.html",
    "magoo/ui/assets/workspace.css",
    "magoo/ui/assets/workspace.js",
    "magoo/ui/assets/lists.js",
    "magoo/ui/assets/lists.css",
    "magoo/ui/assets/ask.js",
    "magoo/ui/assets/marks.js",
    "magoo/ui/assets/reader.js",
    "magoo/ui/assets/draft-ask.js",
    "magoo/ui/assets/ask.css",
    "magoo/ui/assets/recipes.css",
    "magoo/ui/assets/recipes.js",
    "magoo/ui/assets/execution.js",
    "magoo/ui/assets/execution.css",
)


def required_runtime_files() -> tuple[str, ...]:
    """Return the skill and browser assets required in every installation."""
    return (*required_skill_files(), *_BROWSER_RESOURCES)


def _single_distribution(dist_dir: Path, suffix: str) -> Path:
    candidates = sorted(dist_dir.glob(f"*{suffix}"))
    if len(candidates) != 1:
        raise RuntimeError(f"Expected one {suffix} distribution in {dist_dir}, found {candidates}")
    return candidates[0]


def _metadata_from_wheel(archive: zipfile.ZipFile) -> tuple[str, bytes]:
    metadata_files = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
    if len(metadata_files) != 1:
        raise RuntimeError(f"Wheel must contain one METADATA file, found {metadata_files}")
    metadata_file = metadata_files[0]
    return metadata_file, archive.read(metadata_file)


def inspect_wheel(wheel: Path, *, version: str, required_files: tuple[str, ...]) -> None:
    """Assert that a wheel exposes correct metadata, entry point, and runtime data."""
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        missing = sorted(set(required_files) - names)
        if missing:
            raise RuntimeError(f"Wheel is missing runtime resources: {', '.join(missing)}")

        metadata_file, raw_metadata = _metadata_from_wheel(archive)
        metadata = BytesParser().parsebytes(raw_metadata)
        if metadata["Name"] != DISTRIBUTION_NAME or metadata["Version"] != version:
            raise RuntimeError(
                "Wheel name or version does not match the project metadata: "
                f"Name={metadata['Name']!r}, Version={metadata['Version']!r}"
            )

        entry_points_file = metadata_file.removesuffix("METADATA") + "entry_points.txt"
        if entry_points_file not in names:
            raise RuntimeError("Wheel is missing its console entry-point metadata")
        entry_points = configparser.ConfigParser()
        entry_points.read_string(archive.read(entry_points_file).decode("utf-8"))
        if entry_points.get("console_scripts", "magoo", fallback=None) != "magoo.cli.main:cli_main":
            raise RuntimeError("Wheel does not expose magoo = magoo.cli.main:cli_main")


def inspect_sdist(sdist: Path, *, required_files: tuple[str, ...]) -> None:
    """Assert that the source archive retains every runtime resource too."""
    with tarfile.open(sdist, "r:gz") as archive:
        names = {member.name for member in archive.getmembers() if member.isfile()}
    missing = [
        resource
        for resource in required_files
        if not any(name.endswith(f"/{resource}") for name in names)
    ]
    if missing:
        raise RuntimeError(
            f"Source distribution is missing runtime resources: {', '.join(missing)}"
        )


def _run_installed(python: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the installed console script without exposing the source checkout."""
    executable = shutil.which("magoo", path=str(python.parent))
    if executable is None:
        raise RuntimeError(f"Installed environment at {python.parent} has no magoo console script")
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment["PATH"] = f"{python.parent}{os.pathsep}{environment.get('PATH', '')}"
    return subprocess.run(
        [executable, *args],
        cwd=python.parent,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )


def smoke_test_install(python: Path, *, version: str, required_files: tuple[str, ...]) -> None:
    """Verify the installed wheel starts and can access its own runtime resources."""
    reported_version = _run_installed(python, "--version").stdout.strip()
    if reported_version != f"magoo {version}":
        raise RuntimeError(
            f"Installed magoo reported {reported_version!r}, expected magoo {version}"
        )

    help_output = _run_installed(python, "--help").stdout
    for command in ("pr", "local", "branch", "stash", "explain", "ui"):
        if command not in help_output:
            raise RuntimeError(f"Installed magoo --help is missing the {command!r} command")

    resource_check = """
from importlib.resources import files
import json
import sys

for relative_path in json.loads(sys.argv[1]):
    resource = files('magoo').joinpath(relative_path.removeprefix('magoo/'))
    if not resource.is_file() or not resource.read_text(encoding='utf-8').strip():
        raise SystemExit(f'Missing or empty packaged resource: {relative_path}')
"""
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    subprocess.run(
        [str(python), "-c", resource_check, json.dumps(required_files)],
        cwd=python.parent,
        env=environment,
        text=True,
        check=True,
    )


def check_distribution(dist_dir: Path, installed_python: Path) -> str:
    """Run every artifact and installed-wheel assertion, returning the checked version."""
    version = check_versions()
    resources = required_runtime_files()
    inspect_wheel(_single_distribution(dist_dir, ".whl"), version=version, required_files=resources)
    inspect_sdist(_single_distribution(dist_dir, ".tar.gz"), required_files=resources)
    smoke_test_install(installed_python, version=version, required_files=resources)
    return version


def main() -> int:
    """Run the artifact checker from the packaging workflow."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--installed-python", type=Path, required=True)
    args = parser.parse_args()
    try:
        version = check_distribution(args.dist_dir, args.installed_python)
    except RuntimeError as exc:
        parser.error(str(exc))
    print(f"Distribution check passed for {DISTRIBUTION_NAME} {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
