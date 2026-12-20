# Windows 11 Single-EXE Installer Builder

Prepares a clean, self-contained Windows 11 installer (`GTMedia_HDTV_Mate_Setup_<version>.exe`) that deploys:
- `tools\` (`poc_tuner.py`, `extract_fw.py`, `probe_usb.py`)
- `linux\userspace_daemon\` (`tuner_daemon.py`, `psip_xmltv.py`, `atsc3_bridge.py`, `atsc_huffman.py`, `hdhr_discovery.py`)
- `windows\directshow_capture\build\{x64,x86}\gtmedia_dshow.dll` (registered automatically via `regsvr32`)
- `windows\winusb_service\`, `windows\winusb_inf\`, `windows\setup_check.ps1`, and `gtmedia_install.ps1`

## Legal / Redistribution Note
By default, `build_installer.ps1` **excludes** all proprietary binaries (`firmware\dvb-usb-hdtvmate.fw`, `.apk`/`.xapk` packages, and `AC4\` Dolby AppxBundles) and **excludes** market-specific `lineup.json` so the daemon cleanly auto-scans on first run. End users supply their own firmware (via `tools\extract_fw.py`), bind `23E2:2B02` to `WinUSB` (via Zadig, or a signed `.cat` placed in `windows\winusb_inf\`), and install Microsoft's Store extensions (`MPEG-2 Video Extension`, optional `HEVC Video Extensions`, optional `DolbyAC4DecoderOEM`).

Use `-IncludeLocalFirmware` **only** for private personal backup installers.

## Build the Single `.exe`
1. Build the DirectShow DLLs first:
   ```powershell
   powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\build.ps1"
   ```
2. Build the installer `.exe`:
   ```powershell
   powershell -ExecutionPolicy Bypass -File ".\windows\installer\build_installer.ps1"
   ```
   - **If Inno Setup 6 is installed** (`winget install JRSoftware.InnoSetup`), it builds a full wizard installer with Start Menu shortcuts and Add/Remove Programs uninstaller from `gtmedia_setup.iss`.
   - **Otherwise**, it compiles `sfx_stub.cpp` via MSVC with `payload.zip` embedded as Win32 `RCDATA` and a `requireAdministrator` UAC manifest to produce a standalone `out\GTMedia_HDTV_Mate_Setup_1.0.0.exe` immediately.

## Standalone Check / Repair Script
```powershell
powershell -ExecutionPolicy Bypass -File ".\windows\setup_check.ps1"
powershell -ExecutionPolicy Bypass -File ".\windows\setup_check.ps1" -Fix
```

## Notes for Public Distribution
- Code-sign the resulting `.exe` and both `gtmedia_dshow.dll` binaries with an Authenticode cert to avoid SmartScreen prompts.
- To install `windows\winusb_inf\gtmedia_hdtv_mate_winusb.inf` silently without Zadig, sign a matching `gtmedia_hdtv_mate_winusb.cat` catalog via WDK `Inf2Cat` + `signtool` (WHQL/Attestation for Secure Boot ON).
- For native BDA (`VLC -> TV - digital`, DVBViewer, MediaPortal), see `windows\bda_driver\README.md`.
