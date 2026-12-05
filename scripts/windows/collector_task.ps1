param(
    [switch]$Install,
    [switch]$Remove,
    [switch]$Status,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$taskName = "FogModeTrainDelayCollector"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$collectorScript = Join-Path $projectRoot "backend\scripts\collect_delays.py"

function Invoke-Collector([string[]]$Arguments) {
    Push-Location $projectRoot
    try {
        & $pythonLauncher @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Collector command failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Removed scheduled task: $taskName"
    exit 0
}

if ($Status) {
    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($null -eq $task) {
        Write-Output "Scheduled task is not installed: $taskName"
        exit 1
    }
    $info = Get-ScheduledTaskInfo -TaskName $taskName
    $task | Select-Object TaskName, State
    $info | Select-Object LastRunTime, LastTaskResult, NextRunTime
    exit 0
}

$pythonLauncher = (Get-Command py.exe -ErrorAction Stop).Source

if ($Install) {
    Write-Output "Using cached train_catalog.json and stations.json; no API refresh will be made."
}

if ($Install -or $DryRun -or (-not $Remove -and -not $Status)) {
    Write-Output "Dry run from project root: $projectRoot"
    Invoke-Collector @("-3", $collectorScript, "--due", "--dry-run")
}

if (-not $Install) {
    Write-Output "Dry run only. Use -Install to register the 15-minute task."
    exit 0
}

$actionArguments = "-3 `"$collectorScript`" --due"
$action = New-ScheduledTaskAction `
    -Execute $pythonLauncher `
    -Argument $actionArguments `
    -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 15) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Poll due Fog Mode train runs every 15 minutes." `
    -Force | Out-Null

Write-Output "Installed scheduled task: $taskName"
Write-Output "Project root: $projectRoot"
Write-Output "Check task: .\scripts\windows\collector_task.ps1 -Status"
Write-Output "Remove task: .\scripts\windows\collector_task.ps1 -Remove"
