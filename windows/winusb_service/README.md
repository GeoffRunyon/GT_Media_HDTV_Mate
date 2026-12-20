# Windows 11 WinUSB User-Space Tuner Service (Phase 5A)

Runs the shared HDHomeRun / IPTV / ATSC 3.0 bridge daemon ([linux/userspace_daemon/tuner_daemon.py](../../linux/userspace_daemon/tuner_daemon.py)) on Windows 11 over Microsoft's signed `WinUSB.sys` driver — **works with Secure Boot enabled** and requires no kernel driver signing or Test Signing.

## Prerequisite
Bind `USB\VID_23E2&PID_2B02` to `WinUSB.sys` once (see [windows/winusb_inf/README.md](../winusb_inf/README.md)).

## Files
- `lineup.json` — pre-scanned local channel lineup (ATSC 1.0 TVCT + ATSC 3.0 SLT)
- `start_daemon.ps1` — foreground/background launcher with `-Status`, `-Stop`, `-Lan`, `-Port`, `-Atsc3UdpRelay`
- `register_task.ps1` — registers/removes a Task Scheduler auto-start task (`GTMediaHDTVMateDaemon`)
- `logs/` — runtime PID and stdout/stderr logs (created automatically)

## Quick Commands
```powershell
# Start in foreground (localhost only)
.\windows\winusb_service\start_daemon.ps1

# Start in background, check status, and stop
.\windows\winusb_service\start_daemon.ps1 -Background
.\windows\winusb_service\start_daemon.ps1 -Status
.\windows\winusb_service\start_daemon.ps1 -Stop

# Expose on LAN (add a Windows Firewall rule for TCP 5004 if needed)
.\windows\winusb_service\start_daemon.ps1 -Lan -Port 5004 -Background

# Auto-start on Windows logon (optional; no admin/Test Signing required)
.\windows\winusb_service\register_task.ps1
.\windows\winusb_service\register_task.ps1 -Unregister
```

## Connecting Media Players
- **Web status page:** `http://127.0.0.1:5004/`
- **VLC / Kodi / Jellyfin IPTV M3U:** `http://127.0.0.1:5004/lineup.m3u`
- **XMLTV program guide:** `http://127.0.0.1:5004/epg.xml` (trigger multi-RF refresh with `Invoke-RestMethod -Method Post http://127.0.0.1:5004/api/epg-scan`)
- **Single-program subchannel streaming:** `http://127.0.0.1:5004/auto/v15.4` (HW-PID-filtered + rewritten PAT; append `?full=1` for full mux; same-RF clients share one tuner)
- **HDHomeRun discovery / lineup:** `http://127.0.0.1:5004/discover.json`, `/lineup.json`, and UDP port `65001` (for Plex / Jellyfin / Channels DVR auto-discovery)
- **ATSC 3.0 live bridge:** `http://127.0.0.1:5004/atsc3/player`, `/atsc3/services.json`, `/atsc3/lls.xml`, `/atsc3/pcap?freq=473000000`, `/atsc3/bridge?freq=473000000&udp=127.0.0.1:9000`

> **Rescanning later:** Run `Invoke-RestMethod -Method Post "http://127.0.0.1:5004/lineup.post?scan=start"` to rebuild `lineup.json` across RF 2–36.
> **Optional Session-0 Windows Service:** If you need the daemon running before user logon, wrap `python.exe` from `.venv\Scripts\` with `nssm install GTMediaHDTVMate` pointing at `tuner_daemon.py --host 127.0.0.1 --port 5004 --fw <path> --lineup <path>`.
