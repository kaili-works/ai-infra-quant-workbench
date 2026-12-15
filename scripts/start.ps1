param(
    [int]$Port = 8502,
    [string]$Database = "data/quant_workbench.db",
    [switch]$NoBrowser,
    [switch]$Lan
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = $null
foreach ($candidate in @("$root\.venv\Scripts\python.exe", "$root\venv\Scripts\python.exe")) {
    if (Test-Path $candidate) {
        $python = $candidate
        break
    }
}
if (-not $python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        $python = $cmd.Source
    }
}
if (-not $python) {
    Write-Error "Python not found. Create .venv or install Python 3.10+."
    exit 1
}

if (-not (Test-Path $Database)) {
    Write-Error "Database not found: $Database. Run data-sync/backfill first."
    exit 1
}

$env:PYTHONPATH = Join-Path $root "src"
$headless = if ($NoBrowser) { "true" } else { "false" }
$address = if ($Lan) { "0.0.0.0" } else { "127.0.0.1" }

Write-Host "AI INFRA QUANT WORKBENCH - local workbench"
Write-Host "  python : $python"
Write-Host "  db     : $Database"
if ($Lan) {
    $ips = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254*" } |
        Select-Object -ExpandProperty IPAddress
    Write-Host "  url    : http://$($ips -join "  http://"):$Port (局域网/手机可访问，无鉴权)"
} else {
    Write-Host "  url    : http://127.0.0.1:$Port (localhost only)"
}

& $python -m streamlit run ui/app.py --server.port $Port --server.address $address --server.headless $headless
exit $LASTEXITCODE
