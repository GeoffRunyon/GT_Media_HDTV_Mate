<#
.SYNOPSIS
    Registers or removes a Windows Task Scheduler user-logon task for the GTMEDIA HD TV Mate daemon.
    Works with Secure Boot enabled and requires no custom kernel driver signing.
.EXAMPLE
    .\windows\winusb_service\register_task.ps1
    .\windows\winusb_service\register_task.ps1 -Lan -Port 5004
    .\windows\winusb_service\register_task.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [string]$TaskName = "GTMediaHDTVMateDaemon",
    [int]$Port = 5004,
    [switch]$Lan,
    [string]$Atsc3UdpRelay = "",
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    } else {
        Write-Host "Scheduled task '$TaskName' is not registered."
    }
    exit 0
}

$ServiceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Launcher   = Join-Path $ServiceDir "start_daemon.ps1"
if (-not (Test-Path $Launcher)) {
    throw "Launcher script not found at $Launcher"
}

$argParts = @(
    "-NoProfile",
    "-ExecutionPolicy", "Bypass",
    "-WindowStyle", "Hidden",
    "-File", "`"$Launcher`"",
    "-Background",
    "-Port", "$Port"
)
if ($Lan) { $argParts += "-Lan" }
if ($Atsc3UdpRelay) { $argParts += @("-Atsc3UdpRelay", "`"$Atsc3UdpRelay`"") }

$action   = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($argParts -join " ")
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered scheduled task '$TaskName' (runs at logon for $env:USERNAME)."
Write-Host "Start immediately with: Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Remove later with:      `"$($MyInvocation.MyCommand.Path)`" -Unregister"
