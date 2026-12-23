# Windows 11 Single-EXE Installer Builder

Prepares a self-contained Windows 11 installer using Inno Setup 6 (`ISCC.exe`, preferred) or the native MSVC UAC SFX fallback (`sfx_stub.cpp`).

## Build Modes

### 1. Public / Redistributable Build (Default)
```powershell
powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\build.ps1"
powershell -ExecutionPolicy Bypass -File ".\windows\installer\build_installer.ps1"
```
Produces `out\GTMedia_HDTV_Mate_Setup_<version>.exe`. Excludes all proprietary binaries (`firmware\dvb-usb-hdtvmate.fw`, `.apk`/`.xapk` packages, `AC4\` Dolby AppxBundles) and market-specific `lineup.json` so the daemon auto-scans on first run.

### 2. Private All-in-One Build (Do NOT Redistribute Publicly)
```powershell
powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\build.ps1"
powershell -ExecutionPolicy Bypass -File ".\windows\installer\build_installer.ps1" -PrivateAllInOne
```
Produces `out\GTMedia_HDTV_Mate_Private_Setup_<version>.exe` bundling:
- Standalone PyInstaller `daemon\tuner_daemon.exe` + `libusb-1.0.dll` (zero Python install required on target PC)
- `firmware\dvb-usb-hdtvmate.fw` (IT930x firmware)
- `codecs\DolbyAC4DecoderOEM.AppxBundle` & `codecs\DolbyDigitalPlusDecoderOEM.AppxBundle` (auto-installed via `Add-AppxPackage` if absent)
- `windows\winusb_service\lineup.default.json` (seeded to `lineup.json` only if missing)
- `windows\winusb_inf\zadig.exe` (official signed Akeo Consulting binary, auto-offered if `23E2:2B02` isn't bound to WinUSB yet)
- Automatic free `MPEG-2 Video Extension` (`9N95Q1ZZPMH4`) install attempt via `winget` (`msstore`) if missing
- `BUILTIN\Users` Modify ACL on `windows\winusb_service` so non-admin VLC/OBS can auto-start the daemon, write logs, and save channel scans

## Individual Switches
- `-IncludeDaemonExe` — Freeze `tuner_daemon.py` via PyInstaller (`--onedir`) and run `--self-test`
- `-IncludeLocalFirmware` — Copy `firmware\dvb-usb-hdtvmate.fw`
- `-IncludeLocalCodecs` — Copy `AC4\Dolby*.AppxBundle`
- `-IncludeLocalLineup` — Seed `windows\winusb_service\lineup.default.json`
- `-IncludeZadig` — Include Authenticode-verified `zadig.exe`
- `-StageOnly` — Populate `stage\` and skip EXE compilation

## Standalone Check / Repair Script
```powershell
powershell -ExecutionPolicy Bypass -File ".\windows\setup_check.ps1"
powershell -ExecutionPolicy Bypass -File ".\windows\setup_check.ps1" -Fix
```

## Notes for Public Distribution
- Code-sign the resulting `.exe` and both `gtmedia_dshow.dll` binaries with an Authenticode cert to avoid SmartScreen prompts.
- To install `windows\winusb_inf\gtmedia_hdtv_mate_winusb.inf` silently without Zadig, sign a matching `gtmedia_hdtv_mate_winusb.cat` catalog via WDK `Inf2Cat` + `signtool` (WHQL/Attestation for Secure Boot ON).
- For native BDA (`VLC -> TV - digital`, DVBViewer, MediaPortal), see `windows\bda_driver\README.md`.
