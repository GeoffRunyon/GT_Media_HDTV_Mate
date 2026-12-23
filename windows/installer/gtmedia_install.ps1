<#
.SYNOPSIS
    Self-contained Windows 11 install / uninstall orchestrator for GTMEDIA HD TV Mate.
    Called by the Inno Setup / SFX single-EXE installer or run directly as Administrator.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "$env:ProgramFiles\GTMEDIA HD TV Mate",
    [switch]$Uninstall,
    [switch]$SkipVenv,
    [switch]$SkipCodecs,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Administrator privileges are required. Re-launch from an elevated PowerShell prompt." -ForegroundColor Yellow
    exit 1
}

$PayloadDir = $PSScriptRoot
$NormPayload = [System.IO.Path]::GetFullPath($PayloadDir).TrimEnd('\')
$NormInstall = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
$InPlace = ($NormPayload -ieq $NormInstall)

$Dll64Dst = Join-Path $InstallDir "windows\directshow_capture\build\x64\gtmedia_dshow.dll"
$Dll32Dst = Join-Path $InstallDir "windows\directshow_capture\build\x86\gtmedia_dshow.dll"
$DaemonExeDst = Join-Path $InstallDir "daemon\tuner_daemon.exe"
$SvcDirDst = Join-Path $InstallDir "windows\winusb_service"
$LogDirDst = Join-Path $SvcDirDst "logs"
$LineupDst = Join-Path $SvcDirDst "lineup.json"
$LineupSeed = Join-Path $SvcDirDst "lineup.default.json"
$RegPath  = "HKCU:\Software\GTMediaHDTVMate"

if ($Uninstall) {
    Write-Host "Uninstalling GTMEDIA HD TV Mate from $InstallDir..." -ForegroundColor Cyan
    $startPs = Join-Path $SvcDirDst "start_daemon.ps1"
    if (Test-Path $startPs) { try { & $startPs -Stop } catch {} }
    Get-Process -Name "tuner_daemon" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    if (Test-Path $Dll64Dst) { Start-Process "$env:SystemRoot\System32\regsvr32.exe" -ArgumentList "/u /s `"$Dll64Dst`"" -Wait }
    if (Test-Path $Dll32Dst) { Start-Process "$env:SystemRoot\SysWOW64\regsvr32.exe" -ArgumentList "/u /s `"$Dll32Dst`"" -Wait }
    if (Test-Path $InstallDir) { Remove-Item $InstallDir -Recurse -Force }
    Write-Host "Uninstalled cleanly." -ForegroundColor Green
    exit 0
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$TranscriptPath = Join-Path $InstallDir "install.log"
$transcriptStarted = $false
try {
    Start-Transcript -Path $TranscriptPath -Force | Out-Null
    $transcriptStarted = $true
} catch {}

try {
    Write-Host "Installing GTMEDIA HD TV Mate -> $InstallDir" -ForegroundColor Cyan

    # Stop any running instance before replacing files / re-registering COM DLLs
    $existingStart = Join-Path $SvcDirDst "start_daemon.ps1"
    if (Test-Path $existingStart) {
        try { & $existingStart -Stop } catch {}
    }
    Get-Process -Name "tuner_daemon" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

    # Copy payload when invoked from an external staging/SFX folder (skip when Inno already unpacked into $InstallDir)
    if (-not $InPlace) {
        foreach ($item in @("daemon", "tools", "linux", "windows", "firmware", "codecs", "requirements.txt")) {
            $src = Join-Path $PayloadDir $item
            if (Test-Path $src) {
                Copy-Item -Path $src -Destination $InstallDir -Recurse -Force
            }
        }
    } else {
        Write-Host "Payload already extracted to target directory; running post-install configuration..." -ForegroundColor Cyan
    }

    # Ensure writable logs/lineup folder for non-admin VLC/OBS auto-start (*S-1-5-32-545 = BUILTIN\Users)
    New-Item -ItemType Directory -Force -Path $LogDirDst | Out-Null
    try {
        & icacls.exe "$SvcDirDst" /grant "*S-1-5-32-545:(OI)(CI)M" /T /Q | Out-Null
    } catch {
        Write-Warning "Could not update ACL on ${SvcDirDst}: $($_.Exception.Message)"
    }

    # Seed default channel lineup only if target does not already have one
    if ((Test-Path $LineupSeed) -and -not (Test-Path $LineupDst)) {
        Copy-Item -Path $LineupSeed -Destination $LineupDst -Force
        Write-Host "Seeded default channel lineup -> $LineupDst" -ForegroundColor Green
    }

    # Python venv setup (skipped when standalone daemon\tuner_daemon.exe is bundled)
    if (Test-Path $DaemonExeDst) {
        Write-Host "Standalone tuner_daemon.exe bundled; skipping Python venv setup." -ForegroundColor Green
    } elseif (-not $SkipVenv) {
        $sysPy = (Get-Command python -ErrorAction SilentlyContinue).Source
        if (-not $sysPy) { $sysPy = (Get-Command py -ErrorAction SilentlyContinue).Source }
        $venvDir = Join-Path $InstallDir ".venv"
        $venvPy  = Join-Path $venvDir "Scripts\python.exe"
        if ($sysPy -and -not (Test-Path $venvPy)) {
            Write-Host "Creating Python virtual environment and installing pyusb..." -ForegroundColor Cyan
            & $sysPy -m venv $venvDir
            & $venvPy -m pip install --quiet -r (Join-Path $InstallDir "requirements.txt")
        } elseif (-not $sysPy) {
            Write-Warning "Python 3.10+ not found on PATH and no standalone daemon\tuner_daemon.exe bundled."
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
        $defaultCh = "15.1"
        if (Test-Path $LineupDst) {
            try {
                $first = (Get-Content $LineupDst -Raw | ConvertFrom-Json) | Select-Object -First 1
                if ($first -and $first.guide_number) { $defaultCh = [string]$first.guide_number }
            } catch {}
        }
        New-ItemProperty -Path $RegPath -Name "Channel" -Value $defaultCh -PropertyType String -Force | Out-Null
    }

    # Install bundled OEM Dolby AppxBundles and free MPEG-2 Video Extension if missing
    if (-not $SkipCodecs) {
        $pkgs = Get-AppxPackage -ErrorAction SilentlyContinue
        $codecsDir = Join-Path $InstallDir "codecs"

        $bundleMap = @(
            @{ Pattern = "DolbyAC4DecoderOEM*.AppxBundle"; Match = "*DolbyAC4Decoder*"; Label = "Dolby AC-4 Decoder OEM" },
            @{ Pattern = "DolbyDigitalPlusDecoderOEM*.AppxBundle"; Match = "*DolbyDigitalPlusDecoder*"; Label = "Dolby DD+/AC-3 Decoder OEM" }
        )
        if (Test-Path $codecsDir) {
            foreach ($entry in $bundleMap) {
                $already = [bool]($pkgs | Where-Object { $_.Name -like $entry.Match })
                if ($already) {
                    Write-Host "$($entry.Label) already installed; skipping." -ForegroundColor Green
                    continue
                }
                $bundle = Get-ChildItem -Path $codecsDir -Filter $entry.Pattern -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($bundle) {
                    Write-Host "Installing $($entry.Label) from $($bundle.Name)..." -ForegroundColor Cyan
                    try {
                        Add-AppxPackage -Path $bundle.FullName -ErrorAction Stop
                        Write-Host "Installed $($entry.Label)." -ForegroundColor Green
                    } catch {
                        Write-Warning "Could not install $($entry.Label): $($_.Exception.Message)"
                    }
                }
            }
        }

        # Free Microsoft MPEG-2 Video Extension (verified msstore ID: 9N95Q1ZZPMH4)
        $hasMpeg2 = [bool]($pkgs | Where-Object { $_.Name -like "*MPEG2VideoExtension*" })
        if (-not $hasMpeg2) {
            $winget = (Get-Command winget.exe -ErrorAction SilentlyContinue).Source
            if ($winget) {
                Write-Host "Installing free Microsoft MPEG-2 Video Extension (9N95Q1ZZPMH4) via winget..." -ForegroundColor Cyan
                try {
                    & $winget install --id 9N95Q1ZZPMH4 --source msstore --accept-package-agreements --accept-source-agreements --silent | Out-Host
                } catch {
                    Write-Warning "Could not auto-install MPEG-2 Video Extension (offline or Store blocked): $($_.Exception.Message)"
                }
            } else {
                Write-Warning "winget not found; install 'MPEG-2 Video Extension' from Microsoft Store for ATSC 1.0 video."
            }
        } else {
            Write-Host "MPEG-2 Video Extension already installed." -ForegroundColor Green
        }

        $hasHevc = [bool]($pkgs | Where-Object { $_.Name -like "*HEVCVideoExtension*" })
        if (-not $hasHevc) {
            Write-Warning "HEVC Video Extension is not installed (required for ATSC 3.0 HEVC video). Install 'HEVC Video Extensions' from Microsoft Store if needed."
        }
    }

    # WinUSB driver binding (23E2:2B02)
    $cat = Join-Path $InstallDir "windows\winusb_inf\gtmedia_hdtv_mate_winusb.cat"
    $inf = Join-Path $InstallDir "windows\winusb_inf\gtmedia_hdtv_mate_winusb.inf"
    $zadigBundled = Join-Path $InstallDir "windows\winusb_inf\zadig.exe"
    if ((Test-Path $cat) -and (Test-Path $inf)) {
        Write-Host "Installing signed WinUSB package via pnputil..." -ForegroundColor Cyan
        & pnputil.exe /add-driver "$inf" /install | Out-Host
    } else {
        $pnp = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object { $_.InstanceId -like "USB\VID_23E2&PID_2B02*" } | Select-Object -First 1
        if ($pnp) {
            $svc = (Get-PnpDeviceProperty -InstanceId $pnp.InstanceId -KeyName "DEVPKEY_Device_Service" -ErrorAction SilentlyContinue).Data
            if ($svc -ne "WinUSB") {
                Write-Warning "23E2:2B02 is bound to '$svc' instead of 'WinUSB'."
                if ((Test-Path $zadigBundled) -and -not $Quiet) {
                    try {
                        Add-Type -AssemblyName System.Windows.Forms
                        $msg = "GTMEDIA HD TV Mate (23E2:2B02) was detected, but is not yet bound to WinUSB.`n`n" +
                               "Zadig will now open so you can bind it once:`n" +
                               "  1. Options -> List All Devices`n" +
                               "  2. Select 'HDTV Mate' (verify USB ID = 23E2 2B02)`n" +
                               "  3. Set target driver to 'WinUSB' and click 'Install Driver'`n`n" +
                               "Open Zadig now?"
                        $res = [System.Windows.Forms.MessageBox]::Show($msg, "GTMEDIA HD TV Mate - Bind WinUSB", "YesNo", "Information")
                        if ($res -eq [System.Windows.Forms.DialogResult]::Yes) {
                            Start-Process -FilePath $zadigBundled -Verb RunAs
                        }
                    } catch {
                        Write-Warning "Could not launch bundled Zadig: $($_.Exception.Message)"
                    }
                }
            } else {
                Write-Host "USB 23E2:2B02 is already bound to WinUSB." -ForegroundColor Green
            }
        } else {
            Write-Host "HDTV Mate (23E2:2B02) not plugged in. After plugging it in, run 'Bind WinUSB Driver (Zadig)' from Start Menu if needed." -ForegroundColor Yellow
        }
    }

    Write-Host "`nRunning setup check..." -ForegroundColor Cyan
    $chk = Join-Path $InstallDir "windows\setup_check.ps1"
    if (Test-Path $chk) {
        try { & $chk } catch {}
    }

    if (-not $Quiet) {
        Write-Host "`nInstallation complete!" -ForegroundColor Green
        Write-Host "Open VLC -> Media -> Open Capture Device -> DirectShow -> 'GTMEDIA HD TV Mate'."
        Write-Host "Install log saved to: $TranscriptPath"
    }
} finally {
    if ($transcriptStarted) {
        try { Stop-Transcript | Out-Null } catch {}
    }
}
