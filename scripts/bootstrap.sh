#!/usr/bin/env sh
# Native Linux install (secondary target; verified on Ubuntu 24.04, see docs/status.md).
# Equivalent manual commands: uv sync --frozen && uv run humanai install
#   && uv run python -m humanai.embedding provision && uv run humanai doctor
# Usage: scripts/bootstrap.sh [--root DIR]     (default root: $XDG_DATA_HOME/humanai)
set -eu
ws=$(cd "$(dirname "$0")/.." && pwd)
command -v uv >/dev/null 2>&1 || { echo "uv not found: https://docs.astral.sh/uv/getting-started/installation/"; exit 1; }
echo "== uv sync (CPython from .python-version, locked dependencies)"
uv sync --frozen --project "$ws"
echo "== humanai install"
uv run --frozen --project "$ws" humanai "$@" install
echo "== embedding model (pinned revision, SHA-256 verified; skipped when already present)"
uv run --frozen --project "$ws" python -m humanai.embedding "$@" provision
echo "== humanai doctor"
uv run --frozen --project "$ws" humanai "$@" doctor
