<#
.SYNOPSIS
    Helper to install/launch Zadig so USB\VID_23E2&PID_2B02 can be bound to WinUSB.sys.
    Does not bypass UAC or alter certificate stores silently.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$dev = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\VID_23E2&PID_2B02*' }
if (-not $dev) {
    Write-Warning "HDTV Mate (23E2:2B02) is not currently detected. Plug it in first."
    exit 1
}

Write-Host "Found device: $($dev.FriendlyName) [$($dev.Status)] ($($dev.InstanceId))"
Write-Host "Current Class: $($dev.Class)"
Write-Host ""

$zadig = Get-Command zadig -ErrorAction SilentlyContinue
if (-not $zadig) {
    Write-Host "Installing Zadig via winget (akeo.ie.Zadig)..."
    winget install --id akeo.ie.Zadig --source winget --accept-package-agreements --accept-source-agreements
    $zadig = Get-Command zadig -ErrorAction SilentlyContinue
}

Write-Host ""
Write-Host "In Zadig (accept the UAC prompt):"
Write-Host "  1. Options -> List All Devices"
Write-Host "  2. Select 'HDTV Mate' and verify USB ID = 23E2 2B02"
Write-Host "  3. Set target driver to 'WinUSB' (NOT libusbK / libusb-win32)"
Write-Host "  4. Click 'Install Driver'"
Write-Host ""
Write-Host "Then verify with:"
Write-Host "  .\.venv\Scripts\python.exe tools\poc_tuner.py --probe"

if ($zadig) {
    Start-Process -FilePath $zadig.Source -Verb RunAs
} else {
    Write-Host "Launch 'zadig' from the Start Menu or Winget Links folder to complete binding."
}
