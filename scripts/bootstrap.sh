#!/usr/bin/env sh
# Native Linux install (secondary target; not yet verified on Linux, see docs/status.md).
# Equivalent manual commands: uv sync --frozen && uv run humanai install && uv run humanai doctor
# Usage: scripts/bootstrap.sh [--root DIR]     (default root: $XDG_DATA_HOME/humanai)
set -eu
ws=$(cd "$(dirname "$0")/.." && pwd)
command -v uv >/dev/null 2>&1 || { echo "uv not found: https://docs.astral.sh/uv/getting-started/installation/"; exit 1; }
uv sync --frozen --project "$ws"
uv run --frozen --project "$ws" humanai "$@" install
uv run --frozen --project "$ws" humanai "$@" doctor
