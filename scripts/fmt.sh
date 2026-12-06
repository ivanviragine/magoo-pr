#!/usr/bin/env bash
set -euo pipefail

uv run ruff check --fix src/ tests/ scripts/
uv run ruff format src/ tests/ scripts/
