$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Please run this script from an Administrator PowerShell window." -ForegroundColor Yellow
    exit 1
}

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$dll64 = Join-Path $here "build\x64\gtmedia_dshow.dll"
$dll32 = Join-Path $here "build\x86\gtmedia_dshow.dll"

if (Test-Path $dll64) {
    Start-Process -FilePath "$env:SystemRoot\System32\regsvr32.exe" -ArgumentList "/u /s `"$dll64`"" -Wait | Out-Null
}
if (Test-Path $dll32) {
    Start-Process -FilePath "$env:SystemRoot\SysWOW64\regsvr32.exe" -ArgumentList "/u /s `"$dll32`"" -Wait | Out-Null
}
Write-Host "Unregistered GTMEDIA HD TV Mate DirectShow capture devices." -ForegroundColor Green
