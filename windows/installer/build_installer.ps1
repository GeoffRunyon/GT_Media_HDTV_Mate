<#
.SYNOPSIS
    Stages a Windows 11 payload and builds a single installer .exe.
    Uses Inno Setup 6 (ISCC.exe) if installed; otherwise compiles native UAC sfx_stub.cpp.
.NOTES
    Default builds are clean/redistributable (no proprietary firmware, APKs/XAPKs,
    Dolby AppxBundles, or market-specific lineup.json).
    Pass -PrivateAllInOne ONLY for private personal installers; it bundles:
      - Standalone PyInstaller tuner_daemon.exe + libusb-1.0.dll (no Python needed)
      - firmware\dvb-usb-hdtvmate.fw
      - codecs\DolbyAC4DecoderOEM.AppxBundle & DolbyDigitalPlusDecoderOEM.AppxBundle
      - windows\winusb_service\lineup.default.json (seeded only if lineup.json absent)
      - windows\winusb_inf\zadig.exe (official signed Akeo Consulting binary if present)
    Do NOT redistribute the resulting _Private_ installer publicly.
#>
[CmdletBinding()]
param(
    [switch]$PrivateAllInOne,
    [switch]$IncludeDaemonExe,
    [switch]$IncludeLocalFirmware,
    [switch]$IncludeLocalCodecs,
    [switch]$IncludeLocalLineup,
    [switch]$IncludeZadig,
    [switch]$StageOnly,
    [string]$Version = "1.0.0"
)

$ErrorActionPreference = "Stop"

if ($PrivateAllInOne) {
    $IncludeDaemonExe     = $true
    $IncludeLocalFirmware = $true
    $IncludeLocalCodecs   = $true
    $IncludeLocalLineup   = $true
    $IncludeZadig         = $true
}

$Here     = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $Here "..\..")).Path
$StageDir = Join-Path $Here "stage"
$OutDir   = Join-Path $Here "out"
$BaseName = if ($PrivateAllInOne) { "GTMedia_HDTV_Mate_Private_Setup_${Version}" } else { "GTMedia_HDTV_Mate_Setup_${Version}" }
$VarLabel = if ($PrivateAllInOne) { " (Private All-in-One)" } else { "" }

# Verify built DirectShow DLLs exist
$dll64 = Join-Path $RepoRoot "windows\directshow_capture\build\x64\gtmedia_dshow.dll"
$dll32 = Join-Path $RepoRoot "windows\directshow_capture\build\x86\gtmedia_dshow.dll"
if (-not (Test-Path $dll64) -or -not (Test-Path $dll32)) {
    throw "DirectShow DLLs missing. Run windows\directshow_capture\build.ps1 first."
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# Optional: build standalone tuner_daemon.exe via PyInstaller (--onedir for fast startup)
$daemonDist = Join-Path $OutDir "daemon_dist\tuner_daemon"
if ($IncludeDaemonExe) {
    $pyinst = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
    if (-not (Test-Path $pyinst)) {
        throw "PyInstaller not found at $pyinst. Install with: .\.venv\Scripts\python.exe -m pip install pyinstaller"
    }
    Write-Host "0) Building standalone daemon\tuner_daemon.exe with PyInstaller..." -ForegroundColor Cyan
    $distRoot = Join-Path $OutDir "daemon_dist"
    $workRoot = Join-Path $OutDir "daemon_build"
    if (Test-Path $distRoot) { Remove-Item $distRoot -Recurse -Force }
    if (Test-Path $workRoot) { Remove-Item $workRoot -Recurse -Force }
    & $pyinst --onedir --noconfirm --clean --console `
        --name tuner_daemon `
        --paths (Join-Path $RepoRoot "tools") `
        --paths (Join-Path $RepoRoot "linux\userspace_daemon") `
        --hidden-import usb.backend.libusb1 `
        --hidden-import usb.core `
        --hidden-import usb.util `
        --hidden-import libusb_package `
        --hidden-import importlib_resources `
        --collect-binaries libusb_package `
        --distpath "$distRoot" `
        --workpath "$workRoot" `
        --specpath "$OutDir" `
        (Join-Path $RepoRoot "linux\userspace_daemon\tuner_daemon.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed (exit $LASTEXITCODE)" }

    $builtExe = Join-Path $daemonDist "tuner_daemon.exe"
    if (-not (Test-Path $builtExe)) { throw "Expected $builtExe was not created." }
    $hasLibusb = Get-ChildItem -Path $daemonDist -Filter "libusb-1.0.dll" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $hasLibusb) { throw "libusb-1.0.dll was not bundled into $daemonDist." }

    Write-Host "   Running offline self-test on frozen tuner_daemon.exe..." -ForegroundColor Cyan
    & $builtExe --self-test
    if ($LASTEXITCODE -ne 0) { throw "Frozen tuner_daemon.exe --self-test failed (exit $LASTEXITCODE)" }
    Write-Host ("   Built & verified standalone daemon (libusb: {0})" -f $hasLibusb.FullName) -ForegroundColor Green
}

Write-Host "1) Staging payload -> $StageDir" -ForegroundColor Cyan
if (Test-Path $StageDir) { Remove-Item $StageDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

# Copy core tools, daemon scripts, service scripts, INF, and DirectShow DLLs
$dstTools   = Join-Path $StageDir "tools"
$dstDaemon  = Join-Path $StageDir "linux\userspace_daemon"
$dstSvc     = Join-Path $StageDir "windows\winusb_service"
$dstInf     = Join-Path $StageDir "windows\winusb_inf"
$dstDshow64 = Join-Path $StageDir "windows\directshow_capture\build\x64"
$dstDshow32 = Join-Path $StageDir "windows\directshow_capture\build\x86"
New-Item -ItemType Directory -Force -Path $dstTools, $dstDaemon, $dstSvc, $dstInf, $dstDshow64, $dstDshow32 | Out-Null

Copy-Item (Join-Path $RepoRoot "requirements.txt") $StageDir -Force
Copy-Item (Join-Path $Here "gtmedia_install.ps1") $StageDir -Force
Copy-Item (Join-Path $RepoRoot "tools\*.py") $dstTools -Force
Copy-Item (Join-Path $RepoRoot "linux\userspace_daemon\*.py") $dstDaemon -Force
Copy-Item (Join-Path $RepoRoot "windows\setup_check.ps1") (Join-Path $StageDir "windows\setup_check.ps1") -Force
Copy-Item (Join-Path $RepoRoot "windows\winusb_service\*.ps1") $dstSvc -Force
Copy-Item (Join-Path $RepoRoot "windows\winusb_service\README.md") $dstSvc -Force
Copy-Item (Join-Path $RepoRoot "windows\winusb_inf\*") $dstInf -Force
Copy-Item (Join-Path $RepoRoot "windows\directshow_capture\*.ps1") (Join-Path $StageDir "windows\directshow_capture") -Force
Copy-Item (Join-Path $RepoRoot "windows\directshow_capture\README.md") (Join-Path $StageDir "windows\directshow_capture") -Force
Copy-Item $dll64 $dstDshow64 -Force
Copy-Item $dll32 $dstDshow32 -Force

if ($IncludeDaemonExe) {
    $dstFrozen = Join-Path $StageDir "daemon"
    New-Item -ItemType Directory -Force -Path $dstFrozen | Out-Null
    Copy-Item (Join-Path $daemonDist "*") $dstFrozen -Recurse -Force
}

if ($IncludeLocalFirmware) {
    $fwSrc = Join-Path $RepoRoot "firmware\dvb-usb-hdtvmate.fw"
    if (Test-Path $fwSrc) {
        $fwDst = Join-Path $StageDir "firmware"
        New-Item -ItemType Directory -Force -Path $fwDst | Out-Null
        Copy-Item $fwSrc $fwDst -Force
        Write-Warning "Included local proprietary firmware (dvb-usb-hdtvmate.fw). Do NOT redistribute publicly."
    } else {
        Write-Warning "firmware\dvb-usb-hdtvmate.fw not found; continuing without firmware."
    }
}

if ($IncludeLocalCodecs) {
    $ac4Dir = Join-Path $RepoRoot "AC4"
    $codecDst = Join-Path $StageDir "codecs"
    if (Test-Path $ac4Dir) {
        $ac4 = Get-ChildItem $ac4Dir -Filter "DolbyLaboratories.DolbyAC4DecoderOEM*.AppxBundle" -ErrorAction SilentlyContinue | Select-Object -First 1
        $ddp = Get-ChildItem $ac4Dir -Filter "DolbyLaboratories.DolbyDigitalPlusDecoderOEM*.AppxBundle" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($ac4 -or $ddp) {
            New-Item -ItemType Directory -Force -Path $codecDst | Out-Null
            if ($ac4) {
                Copy-Item $ac4.FullName (Join-Path $codecDst "DolbyAC4DecoderOEM.AppxBundle") -Force
                Write-Warning "Included OEM DolbyAC4DecoderOEM.AppxBundle. Do NOT redistribute publicly."
            }
            if ($ddp) {
                Copy-Item $ddp.FullName (Join-Path $codecDst "DolbyDigitalPlusDecoderOEM.AppxBundle") -Force
                Write-Warning "Included OEM DolbyDigitalPlusDecoderOEM.AppxBundle. Do NOT redistribute publicly."
            }
        } else {
            Write-Warning "No Dolby AppxBundles found in AC4\."
        }
    } else {
        Write-Warning "AC4\ folder not found; skipping Dolby bundles."
    }
}

if ($IncludeLocalLineup) {
    $lineupSrc = Join-Path $RepoRoot "windows\winusb_service\lineup.json"
    if (Test-Path $lineupSrc) {
        Copy-Item $lineupSrc (Join-Path $dstSvc "lineup.default.json") -Force
        Write-Host "   Included default lineup seed (windows\winusb_service\lineup.default.json)" -ForegroundColor Yellow
    } else {
        Write-Warning "windows\winusb_service\lineup.json not found; daemon will auto-scan on first run."
    }
}

if ($IncludeZadig) {
    $zadigSrc = (Get-Command zadig.exe -ErrorAction SilentlyContinue).Source
    if (-not $zadigSrc) {
        $found = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Filter "zadig.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $zadigSrc = $found.FullName }
    }
    if ($zadigSrc -and (Test-Path $zadigSrc)) {
        $sig = Get-AuthenticodeSignature $zadigSrc
        if ($sig.Status -eq "Valid") {
            Copy-Item $zadigSrc (Join-Path $dstInf "zadig.exe") -Force
            Write-Host ("   Included signed Zadig ({0})" -f $sig.SignerCertificate.Subject) -ForegroundColor Yellow
        } else {
            Write-Warning "Skipping zadig.exe because Authenticode status is '$($sig.Status)'."
        }
    } else {
        Write-Warning "zadig.exe not found on this PC; installer will remind users to run bind_winusb.ps1."
    }
}

$stagedFiles = Get-ChildItem $StageDir -Recurse -File
$totalKB = ($stagedFiles | Measure-Object Length -Sum).Sum / 1KB
Write-Host ("   Staged {0} files ({1:N2} MB)" -f $stagedFiles.Count, ($totalKB / 1024.0)) -ForegroundColor Green

# Breakdown audit
foreach ($sub in @("daemon", "firmware", "codecs", "windows", "tools", "linux")) {
    $sp = Join-Path $StageDir $sub
    if (Test-Path $sp) {
        $items = Get-ChildItem $sp -Recurse -File
        $mb = ($items | Measure-Object Length -Sum).Sum / 1MB
        Write-Host ("     {0,-12} {1,4} files  {2,6:N2} MB" -f "$sub\", $items.Count, $mb)
    }
}

if ($StageOnly) {
    Write-Host "StageOnly requested; skipping EXE packaging."
    exit 0
}

# Try Inno Setup 6 first
$iscc = (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
if (-not $iscc) {
    $iscc = @(
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if ($iscc) {
    Write-Host "2) Building single installer EXE with Inno Setup 6 ($iscc)..." -ForegroundColor Cyan
    & $iscc `
        "/DAppVersion=$Version" `
        "/DOutputBaseFilename=$BaseName" `
        "/DVariantLabel=$VarLabel" `
        (Join-Path $Here "gtmedia_setup.iss")
    if ($LASTEXITCODE -ne 0) { throw "ISCC failed with exit $LASTEXITCODE" }
    $outExe = Join-Path $OutDir "${BaseName}.exe"
    Write-Host ("Built Inno Setup single-EXE installer: {0} ({1:N2} MB)" -f $outExe, ((Get-Item $outExe).Length / 1MB)) -ForegroundColor Green
    exit 0
}

# Fallback: compile native UAC-elevated single-EXE self-extractor using MSVC + embedded RCDATA payload.zip
Write-Host "2) Inno Setup not found; building native single-EXE installer via MSVC..." -ForegroundColor Cyan
$zipPath = Join-Path $OutDir "payload.zip"
$rcPath  = Join-Path $OutDir "sfx_payload.rc"
$resPath = Join-Path $OutDir "sfx_payload.res"
$outExe  = Join-Path $OutDir "${BaseName}.exe"
$sfxSrc  = Join-Path $Here "sfx_stub.cpp"

if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
if (Test-Path $outExe)  { Remove-Item $outExe -Force }
Compress-Archive -Path (Join-Path $StageDir "*") -DestinationPath $zipPath -Force

$zipEsc = $zipPath -replace '\\', '\\\\'
[System.IO.File]::WriteAllText($rcPath, "101 RCDATA `"$zipEsc`"`r`n", [System.Text.Encoding]::ASCII)

$vcvars = "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvarsall.bat"
if (-not (Test-Path $vcvars)) {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $vswhere) {
        $vsPath = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
        $vcvars = Join-Path $vsPath "VC\Auxiliary\Build\vcvarsall.bat"
    }
}
if (-not (Test-Path $vcvars)) {
    throw "Neither Inno Setup 6 nor MSVC vcvarsall.bat was found."
}

$objDir = Join-Path $OutDir "obj"
New-Item -ItemType Directory -Force -Path $objDir | Out-Null
$cmd = "`"$vcvars`" x64 >nul && rc /nologo /fo `"$resPath`" `"$rcPath`" && " +
       "cl /nologo /std:c++17 /EHsc /O2 /MT /W3 /DUNICODE /D_UNICODE " +
       "`"$sfxSrc`" `"$resPath`" /Fo:`"$objDir\\`" /Fe:`"$outExe`" " +
       "/link /SUBSYSTEM:WINDOWS /MANIFESTUAC:`"level='requireAdministrator' uiAccess='false'`" user32.lib"
cmd /c $cmd
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $outExe)) {
    throw "MSVC single-EXE build failed (exit $LASTEXITCODE)"
}
Remove-Item $zipPath, $rcPath, $resPath -Force -ErrorAction SilentlyContinue
Remove-Item $objDir -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $OutDir "gtmedia_iexpress.sed"), (Join-Path $OutDir "run_install.cmd") -Force -ErrorAction SilentlyContinue
Write-Host ("Built native UAC single-EXE installer: {0} ({1:N2} MB)" -f $outExe, ((Get-Item $outExe).Length / 1MB)) -ForegroundColor Green
