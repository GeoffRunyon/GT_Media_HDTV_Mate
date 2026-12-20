# Windows 11 DirectShow Virtual Capture Device (`GTMEDIA HD TV Mate`)

User-mode **x64 + x86 DirectShow capture device** COM DLL that exposes the GTMEDIA HD TV Mate (`23E2:2B02`) in standard Windows capture apps **without** installing the WDK, enabling Test Signing, or disabling Secure Boot.

## Registered Devices
- **Video (`CLSID_VideoInputDeviceCategory`):** `GTMEDIA HD TV Mate` (`YUY2` `1280×720` default, `1920×1080`, **`3840×2160` 4K UHD**, `704×480`, plus `RGB32` `1280×720` / `640×480`, `29.97 fps`)
- **Audio (`CLSID_AudioInputDeviceCategory`):** `GTMEDIA HD TV Mate Audio` (`PCM 48 kHz, 16-bit, Stereo`, normalized 5.1 → stereo downmix)

Uses only Windows 11 Media Foundation decoders (`Microsoft.MPEG2VideoExtension`, `Microsoft Dolby Digital Plus Decoder MFT`, `Microsoft.HEVCVideoExtension`, `Microsoft Video Processor MFT`, plus `Dolby AC4 Decoder MFT` when `DolbyLaboratories.DolbyAC4DecoderOEM` is installed) — zero third-party GPL DLLs.

- **ATSC 1.0:** Full MPEG-2 video + AC-3 stereo audio (live HW PID-filtered `/auto/v<ch>`).
- **ATSC 3.0 (HEVC + Dolby AC-4 bridge):** Queries `/atsc3/resolve?ch=<ch>`, parses live MPD manifests (broadband DASH today on `33.10 T2` / `33.11 PBTV` via RF 14 `PLP 0`, and ready for OTA ROUTE `PLP 1` once RF 14 SNR clears FEC lock), and decodes 10-bit `HEVC` video + **Dolby `AC-4` → 48 kHz stereo PCM audio** via `MFCreateSourceReaderFromByteStream`. *(Widevine-protected channels like `10.1.3 WAVY` display a DRM status card; if `DolbyAC4DecoderOEM` is not installed on another PC, audio falls back gracefully to silence.)*

> **Important DirectShow vs. BDA distinction:**
> - **DirectShow** (this DLL) shows up in **VLC → Media → Open Capture Device → DirectShow**, OBS Studio, FFmpeg (`-f dshow`), and GraphStudioNext with **Secure Boot ON**.
> - **NextPVR / Jellyfin / Plex / Channels DVR** already work natively over our running **HDHomeRun** server (`http://127.0.0.1:5004/` + UDP `65001`) with no kernel driver.
> - **VLC → "TV - digital" (ATSC) / DVBViewer / MediaPortal** require a kernel-mode **BDA** `.sys` driver (Phase 5B), which requires installing the WDK, enabling Test Signing (`bcdedit /set testsigning on`), and disabling Secure Boot (or EV/WHQL signing).

## Build (No Admin Required)
```powershell
powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\build.ps1"
```
Outputs `build\x64\gtmedia_dshow.dll` (OBS / 64-bit apps) and `build\x86\gtmedia_dshow.dll` (32-bit VLC).

## Register / Unregister (Run in Administrator PowerShell)
```powershell
powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\register.ps1"
powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\unregister.ps1"
```

## Use in VLC (Daemon Auto-Starts!)
1. Open VLC → **Media → Open Capture Device...**
   - Capture mode: **DirectShow**
   - Video device name: **`GTMEDIA HD TV Mate`**
   - Audio device name: **`GTMEDIA HD TV Mate Audio`**
   - Click **Play** — the capture device automatically starts `tuner_daemon.py` in the background (hidden window, mutex-guarded so Video & Audio spawn only one instance, PID written to `windows\winusb_service\logs\daemon.pid`) whenever pointing at `127.0.0.1` / `localhost`. Clicking **Configure…** also auto-starts the daemon so all 52 channels populate immediately.
2. Switch channels live using the **built-in GUI Channel Picker** inside VLC (no restart needed):
   - In VLC's **Open Capture Device** dialog, click **Configure…** next to `GTMEDIA HD TV Mate` (or check **Device properties** before clicking Play).
   - Double-click any channel (or select and click **Tune Now** / **Apply**). Both Video and Audio switch within ~0.5 s.
   - Or switch from PowerShell anytime:
   ```powershell
   powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\set_channel.ps1" -List
   powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\set_channel.ps1" 15.4
   ```

> **Note:** When the daemon is stopped or locking a new channel, the video device emits a status card frame and the audio device outputs silence so capture apps never hang. Both video and audio devices connect to `/auto/v<Channel>` and share the same single RF tuner pump automatically via the daemon's same-RF fan-out. To request 4K output in VLC, set **Advanced options → Video size** to `3840x2160` (or pass `:dshow-size=3840x2160`) and leave frame rate blank (`:dshow-fps=29.97` fails VLC's exact float match against `29.970000`). Also add `:dshow-aspect-ratio=16:9` if VLC defaults to 4:3 (`sar 3:4`).
