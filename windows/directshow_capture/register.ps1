$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Please run this script from an Administrator PowerShell window (needed to register COM capture devices in HKLM)." -ForegroundColor Yellow
    exit 1
}

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$dll64 = Join-Path $here "build\x64\gtmedia_dshow.dll"
$dll32 = Join-Path $here "build\x86\gtmedia_dshow.dll"

if (-not (Test-Path $dll64) -or -not (Test-Path $dll32)) {
    throw "DLLs not built yet. Run build.ps1 first."
}

Write-Host "Registering x64 DirectShow capture device (OBS / FFmpeg / 64-bit apps)..." -ForegroundColor Cyan
$p64 = Start-Process -FilePath "$env:SystemRoot\System32\regsvr32.exe" -ArgumentList "/s `"$dll64`"" -Wait -PassThru
if ($p64.ExitCode -ne 0) { throw "x64 regsvr32 failed with exit $($p64.ExitCode)" }

Write-Host "Registering x86 DirectShow capture device (32-bit VLC / legacy apps)..." -ForegroundColor Cyan
$p32 = Start-Process -FilePath "$env:SystemRoot\SysWOW64\regsvr32.exe" -ArgumentList "/s `"$dll32`"" -Wait -PassThru
if ($p32.ExitCode -ne 0) { throw "x86 regsvr32 failed with exit $($p32.ExitCode)" }

# Ensure default HKCU settings exist
$regPath = "HKCU:\Software\GTMediaHDTVMate"
if (-not (Test-Path $regPath)) {
    New-Item -Path $regPath -Force | Out-Null
    New-ItemProperty -Path $regPath -Name "BaseUrl" -Value "http://127.0.0.1:5004" -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $regPath -Name "Channel" -Value "15.1" -PropertyType String -Force | Out-Null
}

Write-Host "Registered successfully!" -ForegroundColor Green
Write-Host "  Video device: GTMEDIA HD TV Mate"
Write-Host "  Audio device: GTMEDIA HD TV Mate Audio"
Write-Host "Switch channels anytime with: .\set_channel.ps1 15.4"
