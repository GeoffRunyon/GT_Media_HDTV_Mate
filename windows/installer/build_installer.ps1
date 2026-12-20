<#
.SYNOPSIS
    Stages a clean Windows 11 redistributable payload and builds a single installer .exe.
    Uses Inno Setup 6 (ISCC.exe) if installed; otherwise builds a self-extracting .exe
    using Windows' built-in IExpress (iexpress.exe).
.NOTES
    By default, proprietary firmware (dvb-usb-hdtvmate.fw), downloaded APKs/XAPKs,
    and Dolby AppxBundles (AC4\) are NOT bundled. Use -IncludeLocalFirmware only for
    private backup installers.
#>
[CmdletBinding()]
param(
    [switch]$IncludeLocalFirmware,
    [switch]$StageOnly,
    [string]$Version = "1.0.0"
)

$ErrorActionPreference = "Stop"

$Here     = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $Here "..\..")).Path
$StageDir = Join-Path $Here "stage"
$OutDir   = Join-Path $Here "out"

# Verify built DLLs exist
$dll64 = Join-Path $RepoRoot "windows\directshow_capture\build\x64\gtmedia_dshow.dll"
$dll32 = Join-Path $RepoRoot "windows\directshow_capture\build\x86\gtmedia_dshow.dll"
if (-not (Test-Path $dll64) -or -not (Test-Path $dll32)) {
    throw "DirectShow DLLs missing. Run windows\directshow_capture\build.ps1 first."
}

Write-Host "1) Staging clean payload -> $StageDir" -ForegroundColor Cyan
if (Test-Path $StageDir) { Remove-Item $StageDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $StageDir, $OutDir | Out-Null

# Copy tools & daemon (excluding __pycache__)
$dstTools  = Join-Path $StageDir "tools"
$dstDaemon = Join-Path $StageDir "linux\userspace_daemon"
$dstSvc    = Join-Path $StageDir "windows\winusb_service"
$dstInf    = Join-Path $StageDir "windows\winusb_inf"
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

# Optional local-only firmware copy (excluded from default redistributable builds)
if ($IncludeLocalFirmware) {
    $fwSrc = Join-Path $RepoRoot "firmware\dvb-usb-hdtvmate.fw"
    if (Test-Path $fwSrc) {
        $fwDst = Join-Path $StageDir "firmware"
        New-Item -ItemType Directory -Force -Path $fwDst | Out-Null
        Copy-Item $fwSrc $fwDst -Force
        Write-Warning "Included local proprietary firmware (-IncludeLocalFirmware). Do NOT redistribute publicly."
    } else {
        Write-Warning "firmware\dvb-usb-hdtvmate.fw not found; continuing without firmware."
    }
}

$stagedFiles = Get-ChildItem $StageDir -Recurse -File
Write-Host ("   Staged {0} files ({1:N1} KB)" -f $stagedFiles.Count, (($stagedFiles | Measure-Object Length -Sum).Sum / 1KB)) -ForegroundColor Green

if ($StageOnly) {
    Write-Host "StageOnly requested; skipping EXE packaging."
    exit 0
}

# Try Inno Setup 6 first
$iscc = (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
if (-not $iscc -and (Test-Path "C:\Program Files (x86)\Inno Setup 6\ISCC.exe")) {
    $iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
}
if ($iscc) {
    Write-Host "2) Building single installer EXE with Inno Setup 6..." -ForegroundColor Cyan
    & $iscc (Join-Path $Here "gtmedia_setup.iss")
    if ($LASTEXITCODE -ne 0) { throw "ISCC failed with exit $LASTEXITCODE" }
    Write-Host "Built Inno Setup installer in $OutDir" -ForegroundColor Green
    exit 0
}

# Fallback: compile native UAC-elevated single-EXE self-extractor using MSVC + embedded RCDATA payload.zip
Write-Host "2) Inno Setup not found; building native single-EXE installer via MSVC..." -ForegroundColor Cyan
$zipPath = Join-Path $OutDir "payload.zip"
$rcPath  = Join-Path $OutDir "sfx_payload.rc"
$resPath = Join-Path $OutDir "sfx_payload.res"
$outExe  = Join-Path $OutDir "GTMedia_HDTV_Mate_Setup_${Version}.exe"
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
Write-Host ("Built native UAC single-EXE installer: {0} ({1:N1} KB)" -f $outExe, ((Get-Item $outExe).Length / 1KB)) -ForegroundColor Green
