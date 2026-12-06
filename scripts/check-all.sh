#!/usr/bin/env bash
set -euo pipefail

uv run --frozen --no-sync python scripts/release.py check
./scripts/test.sh
./scripts/check.sh
