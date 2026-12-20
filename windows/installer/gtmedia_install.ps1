<#
.SYNOPSIS
    Self-contained Windows 11 install / uninstall orchestrator for GTMEDIA HD TV Mate.
    Called by the Inno Setup / IExpress single-EXE installer or run directly as Administrator.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "$env:ProgramFiles\GTMEDIA HD TV Mate",
    [switch]$Uninstall,
    [switch]$SkipVenv,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Administrator privileges are required. Re-launch from an elevated PowerShell prompt." -ForegroundColor Yellow
    exit 1
}

$PayloadDir = $PSScriptRoot
$Dll64Dst = Join-Path $InstallDir "windows\directshow_capture\build\x64\gtmedia_dshow.dll"
$Dll32Dst = Join-Path $InstallDir "windows\directshow_capture\build\x86\gtmedia_dshow.dll"
$RegPath  = "HKCU:\Software\GTMediaHDTVMate"

if ($Uninstall) {
    Write-Host "Uninstalling GTMEDIA HD TV Mate from $InstallDir..." -ForegroundColor Cyan
    $startPs = Join-Path $InstallDir "windows\winusb_service\start_daemon.ps1"
    if (Test-Path $startPs) { try { & $startPs -Stop } catch {} }
    if (Test-Path $Dll64Dst) { Start-Process "$env:SystemRoot\System32\regsvr32.exe" -ArgumentList "/u /s `"$Dll64Dst`"" -Wait }
    if (Test-Path $Dll32Dst) { Start-Process "$env:SystemRoot\SysWOW64\regsvr32.exe" -ArgumentList "/u /s `"$Dll32Dst`"" -Wait }
    if (Test-Path $InstallDir) { Remove-Item $InstallDir -Recurse -Force }
    Write-Host "Uninstalled cleanly." -ForegroundColor Green
    exit 0
}

Write-Host "Installing GTMEDIA HD TV Mate -> $InstallDir" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

# Copy payload preserving exact repo layout so DirectShow daemon auto-start works out of the box
foreach ($item in @("tools", "linux", "windows", "firmware", "requirements.txt")) {
    $src = Join-Path $PayloadDir $item
    if (Test-Path $src) {
        Copy-Item -Path $src -Destination $InstallDir -Recurse -Force
    }
}

# Create Python venv & install pyusb if Python is present
if (-not $SkipVenv) {
    $sysPy = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $sysPy) { $sysPy = (Get-Command py -ErrorAction SilentlyContinue).Source }
    $venvDir = Join-Path $InstallDir ".venv"
    $venvPy  = Join-Path $venvDir "Scripts\python.exe"
    if ($sysPy -and -not (Test-Path $venvPy)) {
        Write-Host "Creating Python virtual environment and installing pyusb..." -ForegroundColor Cyan
        & $sysPy -m venv $venvDir
        & $venvPy -m pip install --quiet -r (Join-Path $InstallDir "requirements.txt")
    } elseif (-not $sysPy) {
        Write-Warning "Python 3.10+ not found on PATH. Install Python from python.org, then run windows\setup_check.ps1 -Fix."
    }
}

# Register DirectShow COM capture devices (x64 + x86)
if (Test-Path $Dll64Dst) {
    Write-Host "Registering x64 DirectShow device..." -ForegroundColor Cyan
    $p = Start-Process "$env:SystemRoot\System32\regsvr32.exe" -ArgumentList "/s `"$Dll64Dst`"" -Wait -PassThru
    if ($p.ExitCode -ne 0) { throw "x64 regsvr32 failed (exit $($p.ExitCode))" }
}
if (Test-Path $Dll32Dst) {
    Write-Host "Registering x86 DirectShow device..." -ForegroundColor Cyan
    $p = Start-Process "$env:SystemRoot\SysWOW64\regsvr32.exe" -ArgumentList "/s `"$Dll32Dst`"" -Wait -PassThru
    if ($p.ExitCode -ne 0) { throw "x86 regsvr32 failed (exit $($p.ExitCode))" }
}

# Seed default HKCU config (without overwriting an existing channel choice)
if (-not (Test-Path $RegPath)) {
    New-Item -Path $RegPath -Force | Out-Null
}
New-ItemProperty -Path $RegPath -Name "RepoRoot" -Value $InstallDir -PropertyType String -Force | Out-Null
if (-not (Get-ItemProperty $RegPath -Name "BaseUrl" -ErrorAction SilentlyContinue)) {
    New-ItemProperty -Path $RegPath -Name "BaseUrl" -Value "http://127.0.0.1:5004" -PropertyType String -Force | Out-Null
}
if (-not (Get-ItemProperty $RegPath -Name "Channel" -ErrorAction SilentlyContinue)) {
    New-ItemProperty -Path $RegPath -Name "Channel" -Value "15.1" -PropertyType String -Force | Out-Null
}

# Check WinUSB driver binding (if device is plugged in)
$cat = Join-Path $InstallDir "windows\winusb_inf\gtmedia_hdtv_mate_winusb.cat"
$inf = Join-Path $InstallDir "windows\winusb_inf\gtmedia_hdtv_mate_winusb.inf"
if ((Test-Path $cat) -and (Test-Path $inf)) {
    Write-Host "Installing signed WinUSB package via pnputil..." -ForegroundColor Cyan
    pnputil /add-driver "$inf" /install | Out-Host
}

Write-Host "`nRunning setup check..." -ForegroundColor Cyan
$chk = Join-Path $InstallDir "windows\setup_check.ps1"
if (Test-Path $chk) {
    try { & $chk } catch {}
}

if (-not $Quiet) {
    Write-Host "`nInstallation complete!" -ForegroundColor Green
    Write-Host "Next steps:"
    Write-Host "  1. Bind USB 23E2:2B02 to WinUSB via Zadig if not already bound."
    Write-Host "  2. Place dvb-usb-hdtvmate.fw in '$InstallDir\firmware\' (see tools\extract_fw.py)."
    Write-Host "  3. Install 'MPEG-2 Video Extension' (and 'HEVC Video Extensions' for ATSC 3.0) from Microsoft Store."
    Write-Host "  4. Open VLC -> Media -> Open Capture Device -> DirectShow -> 'GTMEDIA HD TV Mate' (daemon auto-starts and auto-scans on first run)."
}
