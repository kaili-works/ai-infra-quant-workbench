param(
    [ValidateSet("daily", "weekly", "rebalance")]
    [string]$Plan = "daily"
)

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$env:PYTHONPATH = "src"

python -m quant_workbench.cli schedule-run --plan $Plan --if-due
exit $LASTEXITCODE
