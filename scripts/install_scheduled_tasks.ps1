param(
    [switch]$Remove
)

$Root = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $Root "scripts\scheduled_run.ps1"
$PowerShell = (Get-Command powershell.exe).Source

if ($Remove) {
    foreach ($name in @("AIINFRA-Daily", "AIINFRA-Weekly", "AIINFRA-Rebalance")) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
        Write-Output "Removed $name"
    }
    exit 0
}

function Register-AiInfraTask {
    param(
        [string]$Name,
        [string]$Plan,
        [datetime]$At,
        [string[]]$DaysOfWeek
    )
    $action = New-ScheduledTaskAction -Execute $PowerShell `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Runner`" -Plan $Plan" `
        -WorkingDirectory $Root
    if ($DaysOfWeek) {
        $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $DaysOfWeek -At $At
    } else {
        $trigger = New-ScheduledTaskTrigger -Daily -At $At
    }
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger `
        -Description "AI INFRA 量化工作台：$Plan 计划（仅本地）" -Force | Out-Null
    Write-Output "Registered $Name at $($At.ToString('HH:mm'))"
}

Register-AiInfraTask -Name "AIINFRA-Daily" -Plan "daily" -At "18:30" `
    -DaysOfWeek @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
Register-AiInfraTask -Name "AIINFRA-Weekly" -Plan "weekly" -At "18:40" `
    -DaysOfWeek @("Friday")
Register-AiInfraTask -Name "AIINFRA-Rebalance" -Plan "rebalance" -At "18:50"

Write-Output "任务只在本地运行；请先确认行情已更新，计划会拒绝使用旧行情。"
