#!/usr/bin/env bash
set -euo pipefail

# Avoid launching the macOS developer-tools shim for every Git call.
if [[ $OSTYPE == darwin* && $(command -v git) == /usr/bin/git ]]; then
    git_core=$(git --exec-path)
    if [[ -x "$git_core/git" ]]; then
        export PATH="$git_core:$PATH"
    fi
fi

# Keep individual files and explicit pytest arguments serial.
if [[ $# == 0 ]]; then
    set -- -n auto --maxprocesses=4 --dist=worksteal -q tests/
fi

exec uv run --extra dev pytest "${@:-tests/}"
