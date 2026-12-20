$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$vcvars = "C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvarsall.bat"
if (-not (Test-Path $vcvars)) {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $vswhere) {
        $vsPath = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
        $vcvars = Join-Path $vsPath "VC\Auxiliary\Build\vcvarsall.bat"
    }
}
if (-not (Test-Path $vcvars)) {
    throw "MSVC vcvarsall.bat not found."
}

foreach ($arch in @("x64", "x86")) {
    $outDir = Join-Path $here "build\$arch"
    New-Item -ItemType Directory -Force -Path $outDir | Out-Null
    Write-Host "=== Building $arch ===" -ForegroundColor Cyan

    $testObjDir = Join-Path $outDir "test_obj"
    New-Item -ItemType Directory -Force -Path $testObjDir | Out-Null
    $cmd = "`"$vcvars`" $arch >nul && " +
           "cl /nologo /std:c++17 /EHsc /O2 /MT /W3 /DUNICODE /D_UNICODE /LD " +
           "`"$here\dshow_filter.cpp`" `"$here\ts_mf_decoder.cpp`" `"$here\cea608.cpp`" `"$here\channel_page.cpp`" " +
           "/Fo:`"$outDir\\`" /Fe:`"$outDir\gtmedia_dshow.dll`" " +
           "/link /DEF:`"$here\gtmedia_dshow.def`" " +
           "ole32.lib oleaut32.lib strmiids.lib uuid.lib winmm.lib advapi32.lib winhttp.lib mfplat.lib mfreadwrite.lib mfuuid.lib shlwapi.lib user32.lib gdi32.lib && " +
           "cl /nologo /std:c++17 /EHsc /O2 /MT /W3 /DUNICODE /D_UNICODE " +
           "`"$here\ts_mf_decoder.cpp`" `"$here\cea608.cpp`" `"$here\test_decoder.cpp`" " +
           "/Fo:`"$testObjDir\\`" /Fe:`"$outDir\test_decoder.exe`" " +
           "/link ole32.lib advapi32.lib winhttp.lib mfplat.lib mfreadwrite.lib mfuuid.lib shlwapi.lib user32.lib gdi32.lib"

    cmd /c $cmd
    if ($LASTEXITCODE -ne 0) {
        throw "Build failed for $arch (exit $LASTEXITCODE)"
    }
    Write-Host "Built: $outDir\gtmedia_dshow.dll" -ForegroundColor Green
}
