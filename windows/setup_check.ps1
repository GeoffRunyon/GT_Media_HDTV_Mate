<#
.SYNOPSIS
    Checks (and optionally fixes) all prerequisites for GTMEDIA HD TV Mate on Windows 11.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File ".\windows\setup_check.ps1"
    powershell -ExecutionPolicy Bypass -File ".\windows\setup_check.ps1" -Fix -RunScan
#>
[CmdletBinding()]
param(
    [switch]$Fix,
    [switch]$Build,
    [switch]$Register,
    [switch]$RunScan,
    [int]$Port = 5004
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Pass = 0; $Warn = 0; $Fail = 0

function Report([string]$Level, [string]$Item, [string]$Detail) {
    switch ($Level) {
        "OK"   { $script:Pass++; Write-Host "[ OK ] " -ForegroundColor Green -NoNewline }
        "WARN" { $script:Warn++; Write-Host "[WARN] " -ForegroundColor Yellow -NoNewline }
        "FAIL" { $script:Fail++; Write-Host "[FAIL] " -ForegroundColor Red -NoNewline }
    }
    Write-Host ("{0,-28} {1}" -f $Item, $Detail)
}

Write-Host "=== GTMEDIA HD TV Mate Windows 11 Setup Check ===" -ForegroundColor Cyan
Write-Host "Repo: $RepoRoot`n"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Report $(if ($isAdmin) { "OK" } else { "WARN" }) "Administrator" $(if ($isAdmin) { "Elevated" } else { "Not elevated (needed only for COM registration / driver bind)" })

# 1. USB hardware & WinUSB driver
$pnp = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object { $_.InstanceId -like "USB\VID_23E2&PID_2B02*" } | Select-Object -First 1
if (-not $pnp) {
    Report "WARN" "USB Device (23E2:2B02)" "Not currently plugged in"
} else {
    $svc = (Get-PnpDeviceProperty -InstanceId $pnp.InstanceId -KeyName "DEVPKEY_Device_Service" -ErrorAction SilentlyContinue).Data
    if ($svc -eq "WinUSB") {
        Report "OK" "USB Device (23E2:2B02)" "Present & bound to WinUSB ($($pnp.FriendlyName))"
    } else {
        Report "FAIL" "USB Device (23E2:2B02)" "Bound to '$svc' instead of WinUSB (use Zadig or windows\winusb_inf\)"
    }
}

# 2. Firmware
$fw = Join-Path $RepoRoot "firmware\dvb-usb-hdtvmate.fw"
if (Test-Path $fw) {
    $sz = (Get-Item $fw).Length
    Report "OK" "IT930x Firmware" "Found ($sz bytes) at firmware\dvb-usb-hdtvmate.fw"
} else {
    Report "FAIL" "IT930x Firmware" "Missing firmware\dvb-usb-hdtvmate.fw (extract via tools\extract_fw.py)"
}

# 3. Standalone daemon executable OR Python venv + pyusb
$frozenExe = Join-Path $RepoRoot "daemon\tuner_daemon.exe"
$venvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$sysPy = (Get-Command python -ErrorAction SilentlyContinue).Source
if (Test-Path $frozenExe) {
    Report "OK" "Standalone Daemon" $frozenExe
} else {
    if (-not (Test-Path $venvPy)) {
        if ($Fix -and $sysPy) {
            Write-Host "  -> Creating .venv and installing requirements.txt..." -ForegroundColor Cyan
            & $sysPy -m venv (Join-Path $RepoRoot ".venv")
            & $venvPy -m pip install --quiet -r (Join-Path $RepoRoot "requirements.txt")
        }
    }
    if (Test-Path $venvPy) {
        $pyusbOk = $false
        try { & $venvPy -c "import usb.core; print('ok')" 2>$null | Out-Null; $pyusbOk = ($LASTEXITCODE -eq 0) } catch {}
        if (-not $pyusbOk -and $Fix) {
            & $venvPy -m pip install --quiet -r (Join-Path $RepoRoot "requirements.txt")
            & $venvPy -c "import usb.core; print('ok')" 2>$null | Out-Null
            $pyusbOk = ($LASTEXITCODE -eq 0)
        }
        Report $(if ($pyusbOk) { "OK" } else { "FAIL" }) "Python venv + pyusb" $(if ($pyusbOk) { $venvPy } else { "pyusb missing (run: .venv\Scripts\pip install -r requirements.txt)" })
    } else {
        Report "FAIL" "Python venv + pyusb" "Missing .venv and daemon\tuner_daemon.exe (install Python 3.10+ and re-run with -Fix)"
    }
}

# 4. DirectShow DLLs (x64 & x86)
$dll64 = Join-Path $RepoRoot "windows\directshow_capture\build\x64\gtmedia_dshow.dll"
$dll32 = Join-Path $RepoRoot "windows\directshow_capture\build\x86\gtmedia_dshow.dll"
if ($Build -or ($Fix -and (-not (Test-Path $dll64) -or -not (Test-Path $dll32)))) {
    Write-Host "  -> Building DirectShow DLLs..." -ForegroundColor Cyan
    & (Join-Path $RepoRoot "windows\directshow_capture\build.ps1")
}
Report $(if ((Test-Path $dll64) -and (Test-Path $dll32)) { "OK" } else { "FAIL" }) "DirectShow DLLs" "x64=$(Test-Path $dll64), x86=$(Test-Path $dll32)"

# 5. COM Registration (x64 & x86)
$clsid = "{B6A42D31-51E7-4A89-9D82-8A13F9C01001}"
$reg64 = Test-Path "HKLM:\SOFTWARE\Classes\CLSID\$clsid\InprocServer32"
$reg32 = Test-Path "HKLM:\SOFTWARE\Classes\WOW6432Node\CLSID\$clsid\InprocServer32"
if (($Register -or ($Fix -and (-not $reg64 -or -not $reg32))) -and $isAdmin -and (Test-Path $dll64) -and (Test-Path $dll32)) {
    Write-Host "  -> Registering DirectShow DLLs..." -ForegroundColor Cyan
    & (Join-Path $RepoRoot "windows\directshow_capture\register.ps1")
    $reg64 = Test-Path "HKLM:\SOFTWARE\Classes\CLSID\$clsid\InprocServer32"
    $reg32 = Test-Path "HKLM:\SOFTWARE\Classes\WOW6432Node\CLSID\$clsid\InprocServer32"
}
Report $(if ($reg64 -and $reg32) { "OK" } else { "WARN" }) "COM Registration" "x64=$reg64, x86=$reg32 (run register.ps1 as Admin)"

# 6. Media Foundation Extensions
$pkgs = Get-AppxPackage -ErrorAction SilentlyContinue
$hasMpeg2 = [bool]($pkgs | Where-Object { $_.Name -like "*MPEG2VideoExtension*" })
$hasHevc  = [bool]($pkgs | Where-Object { $_.Name -like "*HEVCVideoExtension*" })
$hasDdp   = [bool]($pkgs | Where-Object { $_.Name -like "*DolbyDigitalPlusDecoder*" })
$hasAc4   = [bool]($pkgs | Where-Object { $_.Name -like "*DolbyAC4Decoder*" })
Report $(if ($hasMpeg2) { "OK" } else { "WARN" }) "MPEG-2 Video Extension" $(if ($hasMpeg2) { "Installed (ATSC 1.0 video ready)" } else { "Install via: winget install --id 9N95Q1ZZPMH4 --source msstore" })
Report $(if ($hasHevc)  { "OK" } else { "WARN" }) "HEVC Video Extension"   $(if ($hasHevc)  { "Installed (ATSC 3.0 video ready)" } else { "Optional: install 'HEVC Video Extensions' from Microsoft Store for ATSC 3.0" })
Report $(if ($hasDdp)   { "OK" } else { "WARN" }) "Dolby DD+/AC-3 Decoder" $(if ($hasDdp)   { "Installed (OEM AppxBundle present)" } else { "Not installed as OEM package (Win11 24H2+ may need codecs\DolbyDigitalPlusDecoderOEM.AppxBundle)" })
Report $(if ($hasAc4)   { "OK" } else { "WARN" }) "Dolby AC-4 Decoder OEM" $(if ($hasAc4)   { "Installed (ATSC 3.0 audio ready)" } else { "Optional: required only for ATSC 3.0 Dolby AC-4 audio" })

# 7. Lineup
$lineup = Join-Path $RepoRoot "windows\winusb_service\lineup.json"
if (Test-Path $lineup) {
    $cnt = (Get-Content $lineup -Raw | ConvertFrom-Json).Count
    Report $(if ($cnt -gt 0) { "OK" } else { "WARN" }) "Channel Lineup" "$cnt channels in windows\winusb_service\lineup.json"
} else {
    Report "WARN" "Channel Lineup" "Not found (daemon will auto-scan on first run)"
}

# 8. Daemon health (optional)
try {
    $st = Invoke-RestMethod "http://127.0.0.1:$Port/status.json" -TimeoutSec 2
    Report "OK" "Daemon (:$Port)" "Running (fw=$($st.fw_version), lineup=$($st.lineup_count))"
} catch {
    Report "OK" "Daemon (:$Port)" "Stopped (auto-starts when VLC/OBS opens the capture device)"
}

if ($RunScan -and (Test-Path $venvPy)) {
    Write-Host "`nTriggering RF scan via daemon..." -ForegroundColor Cyan
    & (Join-Path $RepoRoot "windows\winusb_service\start_daemon.ps1") -Background -ScanOnStart -Port $Port
}

Write-Host "`nSummary: $Pass OK, $Warn WARN, $Fail FAIL" -ForegroundColor $(if ($Fail -gt 0) { "Yellow" } else { "Green" })
if ($Fail -gt 0) { exit 1 }
exit 0
