<#
.SYNOPSIS
  humanai stop (see `uv run humanai stop --help`). Optional -Root overrides the data root.
#>
param([string]$Root = "")
$ws = Split-Path -Parent $PSScriptRoot
$rootArgs = @()
if ($Root) { $rootArgs = @('--root', $Root) }
& uv run --frozen --project $ws humanai @rootArgs stop
exit $LASTEXITCODE