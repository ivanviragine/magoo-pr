"""Regression coverage for the static-check selector script."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).parents[1] / "scripts" / "check.sh"


def test_combined_selectors_run_both_check_sets(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "uv.log"
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "$MAGOO_UV_LOG"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    environment = {
        **os.environ,
        "MAGOO_UV_LOG": str(log),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
    }

    subprocess.run(
        [str(_SCRIPT), "--lint", "--types"],
        cwd=tmp_path,
        env=environment,
        check=True,
    )

    calls = log.read_text(encoding="utf-8").splitlines()
    assert any("ruff check" in call for call in calls)
    assert any("ruff format --check" in call for call in calls)
    assert any("mypy" in call for call in calls)
