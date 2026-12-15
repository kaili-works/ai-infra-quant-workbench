param(
    [string]$Version = "0.5.0",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$dirty = git status --porcelain
if ($dirty) {
    Write-Error "Working tree is not clean; commit changes before building a release."
    exit 1
}

$tests = "skipped"
if (-not $SkipTests) {
    $output = python -m pytest 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Tests failed."
        exit 1
    }
    $line = ($output -split "`r?`n" | Where-Object { $_ -match "passed" } | Select-Object -Last 1)
    if ($null -eq $line -or $line.Trim() -eq "") {
        $tests = "all tests passed"
    } else {
        $tests = $line.Trim()
    }
}

New-Item -ItemType Directory -Force -Path dist | Out-Null
$zip = Join-Path "dist" ("ai_infra_quant_v" + $Version + ".zip")
$prefix = "ai_infra_quant_v" + $Version + "/"
git archive --format=zip --prefix=$prefix -o $zip HEAD
if ($LASTEXITCODE -ne 0) {
    Write-Error "git archive failed."
    exit 1
}

$commit = git rev-parse --short HEAD
$sha = (Get-FileHash $zip -Algorithm SHA256).Hash
$size = (Get-Item $zip).Length / 1MB
$info = @(
    "# Release v$Version",
    "commit: $commit",
    "created: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')",
    "tests: $tests",
    "sha256: $sha",
    "install: pip install -r requirements.lock; pip install --no-deps -e .",
    "start: powershell -ExecutionPolicy Bypass -File scripts/start.ps1"
)
$infoPath = Join-Path "dist" ("ai_infra_quant_v" + $Version + ".release.txt")
$info | Set-Content -Path $infoPath -Encoding UTF8

Write-Host ("[OK] " + $zip)
Write-Host ("     size   : {0:N1} MB" -f $size)
Write-Host ("     commit : " + $commit)
Write-Host ("     tests  : " + $tests)
Write-Host ("     sha256 : " + $sha)
Write-Host ("     info   : " + $infoPath)
