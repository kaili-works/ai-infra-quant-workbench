param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Continue"
$cwd = (Get-Location).Path
$env:PYTHONPATH = Join-Path $cwd "src"

$cpu = (Get-CimInstance Win32_Processor | Select-Object -First 1).Name.Trim()
$ram = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB, 1)
$os = (Get-CimInstance Win32_OperatingSystem).Caption
$pyVersion = & $Python -c "import sys; print(sys.version.split()[0])"
Write-Output ("# {0} | {1} GB | {2} | Python {3}" -f $cpu, $ram, $os, $pyVersion)

$cases = @(
    @{ Name = "select"; Args = @("-m", "quant_workbench.cli", "select", "--as-of", "2026-12-10") },
    @{ Name = "backtest"; Args = @("-m", "quant_workbench.cli", "backtest", "--start", "2021-01-01", "--end", "2026-12-10") },
    @{ Name = "hybrid_portfolio"; Args = @("-m", "quant_workbench.cli", "hybrid-portfolio", "--config", "configs/fundized_chinext.yaml", "--as-of", "2026-12-10") },
    @{ Name = "hybrid_backtest"; Args = @("-m", "quant_workbench.cli", "hybrid-backtest", "--config", "configs/fundized_chinext.yaml", "--start", "2021-01-01", "--end", "2026-12-10") },
    @{ Name = "diagnose"; Args = @("-m", "quant_workbench.cli", "diagnose", "--start", "2021-01-01", "--end", "2026-12-10") },
    @{ Name = "prosperity"; Args = @("-m", "quant_workbench.cli", "prosperity", "--as-of", "2026-12-10") }
)

Write-Output "case`tstatus`tseconds`tpeak_mb"
foreach ($item in $cases) {
    $out = Join-Path $env:TEMP ("tw_bench_" + $item.Name + ".log")
    $err = Join-Path $env:TEMP ("tw_bench_" + $item.Name + ".err")
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $process = Start-Process -FilePath $Python -ArgumentList $item.Args -WorkingDirectory $cwd -NoNewWindow -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
    $peak = 0
    while (-not $process.HasExited) {
        try {
            $current = (Get-Process -Id $process.Id -ErrorAction Stop).WorkingSet64
            if ($current -gt $peak) { $peak = $current }
        } catch { }
        Start-Sleep -Milliseconds 200
    }
    $process.WaitForExit()
    $process.Refresh()
    $watch.Stop()

    $text = Get-Content $out -Raw -ErrorAction SilentlyContinue
    $errText = Get-Content $err -Raw -ErrorAction SilentlyContinue
    $code = $process.ExitCode
    if ($null -eq $code) {
        $failed = ($text -match "\[FAIL\]") -or ($errText -match "Traceback") -or [string]::IsNullOrWhiteSpace($text)
        $code = if ($failed) { 1 } else { 0 }
    }
    $status = if ($code -eq 0) { "OK" } else { "FAIL" }
    Write-Output ("{0}`t{1}`t{2:N1}`t{3:N0}" -f $item.Name, $status, $watch.Elapsed.TotalSeconds, ($peak / 1MB))
    if ($code -ne 0) {
        $tail = Get-Content $err -Tail 3 -ErrorAction SilentlyContinue
        Write-Output ("  stderr: " + ($tail -join " | "))
    }
}
