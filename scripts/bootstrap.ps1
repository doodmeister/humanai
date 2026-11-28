<#
.SYNOPSIS
  Install HumanAI natively (no admin, no containers): Python env, pinned Neo4j, config, credentials, doctor.
.DESCRIPTION
  Equivalent manual commands, from the workspace root:
    uv sync --frozen                      # .venv with CPython 3.13.5 (.python-version) and locked deps
    uv run humanai install                # download + SHA-256-verify Neo4j, unpack, hardened config, password
    uv run python -m humanai.embedding provision   # pinned embedding model (SHA-256 verified)
    uv run humanai doctor                 # static checks; exit 0 = ready to `uv run humanai start`
  -Root overrides the data root (default %LOCALAPPDATA%\HumanAILocal, or $env:HUMANAI_HOME).
#>
param(
    [string]$Root = "",
    [switch]$SkipSync
)
$ErrorActionPreference = 'Stop'
$ws = Split-Path -Parent $PSScriptRoot

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "uv not found. Install it (user-level, no admin): https://docs.astral.sh/uv/getting-started/installation/"
    exit 1
}
$rootArgs = @()
if ($Root) { $rootArgs = @('--root', $Root) }

if (-not $SkipSync) {
    Write-Host "== uv sync (CPython from .python-version, locked dependencies)"
    & uv sync --frozen --project $ws
    if ($LASTEXITCODE -ne 0) { Write-Host "uv sync failed ($LASTEXITCODE)"; exit $LASTEXITCODE }
}

Write-Host "== humanai install"
& uv run --frozen --project $ws humanai @rootArgs install
if ($LASTEXITCODE -ne 0) { Write-Host "install failed ($LASTEXITCODE)"; exit $LASTEXITCODE }

Write-Host "== embedding model (pinned revision, SHA-256 verified; skipped when already present)"
& uv run --frozen --project $ws python -m humanai.embedding @rootArgs provision
if ($LASTEXITCODE -ne 0) { Write-Host "model provisioning failed ($LASTEXITCODE)"; exit $LASTEXITCODE }

Write-Host "== humanai doctor"
& uv run --frozen --project $ws humanai @rootArgs doctor
exit $LASTEXITCODE
