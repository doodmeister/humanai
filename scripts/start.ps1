<#
.SYNOPSIS
  humanai start (see `uv run humanai start --help`). Optional -Root overrides the data root.
#>
param([string]$Root = "")
$ws = Split-Path -Parent $PSScriptRoot
$rootArgs = @()
if ($Root) { $rootArgs = @('--root', $Root) }
& uv run --frozen --project $ws humanai @rootArgs start
exit $LASTEXITCODE