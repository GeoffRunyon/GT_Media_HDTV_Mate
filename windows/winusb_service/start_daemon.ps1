<#
.SYNOPSIS
    Starts, stops, or checks status of the GTMEDIA HD TV Mate WinUSB HTTP/HDHomeRun daemon on Windows 11.
.EXAMPLE
    .\windows\winusb_service\start_daemon.ps1
    .\windows\winusb_service\start_daemon.ps1 -Background
    .\windows\winusb_service\start_daemon.ps1 -Status
    .\windows\winusb_service\start_daemon.ps1 -Stop
    .\windows\winusb_service\start_daemon.ps1 -Lan -Port 5004
#>
[CmdletBinding()]
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 5004,
    [switch]$Lan,
    [string]$FirmwarePath = "",
    [string]$LineupPath = "",
    [string]$Atsc3UdpRelay = "",
    [switch]$ScanOnStart,
    [switch]$Background,
    [switch]$Stop,
    [switch]$Status
)

$ErrorActionPreference = "Stop"

$ServiceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot   = Resolve-Path (Join-Path $ServiceDir "..\..")
$FrozenExe  = Join-Path $RepoRoot "daemon\tuner_daemon.exe"
$PythonExe  = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$DaemonPy   = Join-Path $RepoRoot "linux\userspace_daemon\tuner_daemon.py"
$LogDir     = Join-Path $ServiceDir "logs"
$PidFile    = Join-Path $LogDir "daemon.pid"

if (-not $FirmwarePath) { $FirmwarePath = Join-Path $RepoRoot "firmware\dvb-usb-hdtvmate.fw" }
if (-not $LineupPath)   { $LineupPath   = Join-Path $ServiceDir "lineup.json" }
if ($Lan) { $BindHost = "0.0.0.0" }

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
}

function Get-RunningDaemon {
    if (-not (Test-Path $PidFile)) { return $null }
    $raw = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $raw -or $raw -notmatch '^\d+$') { return $null }
    $proc = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
    if ($proc -and ($proc.ProcessName -like "python*" -or $proc.ProcessName -like "tuner_daemon*")) { return $proc }
    return $null
}

if ($Stop) {
    $proc = Get-RunningDaemon
    if ($proc) {
        try { Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/stop" -TimeoutSec 2 | Out-Null } catch {}
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped daemon (PID $($proc.Id))."
    } else {
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        Write-Host "Daemon is not running."
    }
    exit 0
}

if ($Status) {
    $proc = Get-RunningDaemon
    if ($proc) {
        Write-Host "Daemon RUNNING (PID $($proc.Id))."
        try {
            $st = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/status.json" -TimeoutSec 3
            $st | ConvertTo-Json -Depth 4
        } catch {
            Write-Warning "HTTP endpoint on port $Port did not respond yet."
        }
    } else {
        Write-Host "Daemon STOPPED."
    }
    exit 0
}

# Pre-flight checks
$UseFrozen = Test-Path $FrozenExe
if (-not $UseFrozen) {
    if (-not (Test-Path $PythonExe)) {
        throw "Neither standalone daemon ($FrozenExe) nor Python venv ($PythonExe) was found."
    }
    if (-not (Test-Path $DaemonPy)) {
        throw "Daemon script not found at $DaemonPy."
    }
}
if (-not (Test-Path $FirmwarePath)) {
    Write-Warning "Firmware file not found at $FirmwarePath. Device must already be warm-booted."
}

$pnp = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like "USB\VID_23E2&PID_2B02*" } | Select-Object -First 1
if (-not $pnp) {
    Write-Warning "HDTV Mate (23E2:2B02) not currently detected."
} else {
    $svc = (Get-PnpDeviceProperty -InstanceId $pnp.InstanceId -KeyName "DEVPKEY_Device_Service" -ErrorAction SilentlyContinue).Data
    if ($svc -ne "WinUSB") {
        Write-Warning "23E2:2B02 is bound to '$svc' (expected 'WinUSB'). See windows\winusb_inf\README.md."
    }
}

$existing = Get-RunningDaemon
if ($existing) {
    Write-Host "Daemon already running (PID $($existing.Id)). Use -Stop first to restart."
    exit 0
}

$commonArgs = @(
    "--host", $BindHost,
    "--port", "$Port",
    "--fw", $FirmwarePath,
    "--lineup", $LineupPath
)
if ($Atsc3UdpRelay) { $commonArgs += @("--atsc3-udp-relay", $Atsc3UdpRelay) }
if ($ScanOnStart)   { $commonArgs += "--scan-on-start" }

if ($UseFrozen) {
    $ExecPath = $FrozenExe
    $ExecArgs = $commonArgs
} else {
    $ExecPath = $PythonExe
    $ExecArgs = @($DaemonPy) + $commonArgs
}

if ($Background) {
    $outLog = Join-Path $LogDir "daemon.out.log"
    $errLog = Join-Path $LogDir "daemon.err.log"
    $proc = Start-Process -FilePath $ExecPath -ArgumentList $ExecArgs -WindowStyle Hidden `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
    Set-Content -Path $PidFile -Value $proc.Id -Encoding ascii
    Write-Host "Started GTMEDIA HD TV Mate daemon in background (PID $($proc.Id)) on http://${BindHost}:$Port/"
    Write-Host "Logs: $outLog | $errLog"
} else {
    Write-Host "Starting GTMEDIA HD TV Mate daemon on http://${BindHost}:$Port/ (Ctrl+C to stop)..."
    & $ExecPath @ExecArgs
}
