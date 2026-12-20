# GTMEDIA HD TV Mate — Phase 4A User-Space Daemon (Linux & Windows)

`tuner_daemon.py` exposes the attached `23E2:2B02` tuner (ITE IT930x + Sony CXD2878 + ASCOT3I) as an **HDHomeRun-compatible HTTP API** and **M3U IPTV playlist**, reusing the live-verified hardware layer in [tools/poc_tuner.py](../../tools/poc_tuner.py).

## Files
- `tuner_daemon.py` — shared cross-platform HTTP/HDHomeRun/IPTV/EPG/ATSC 3.0 daemon with same-RF multi-client fan-out, IT930x hardware PID filtering, and USB unplug/replug reconnect
- `psip_xmltv.py` — PAT/PMT/TVCT/MGT/EIT/ETT section parser, single-program PAT rewriter, and XMLTV generator
- `hdhr_discovery.py` — Silicondust HDHomeRun UDP discovery responder (port `65001`)
- `atsc3_bridge.py` — ATSC 3.0 `ALP-div-TS` → LLS XML, LMT, ROUTE/LCT object reassembler, multipart SLS (`MPD`/`S-TSID`/`USBD`/`HELD`) unpacker, live `DLT_RAW` PCAP streamer, and UDP/multicast relay
- `99-gtmedia-hdtv-mate.rules` — Linux udev rule for non-root USB access (`GROUP="video"`, `TAG+="uaccess"`)
- `gtmedia-hdtv-mate.service` — hardened `systemd` service unit
- `install.sh` — Linux installer script

## Linux Setup (Phase 4A)
1. Install system `libusb-1.0` and Python `venv` (e.g. Debian/Ubuntu: `sudo apt install libusb-1.0-0 python3-venv`).
2. Extract firmware (if not already present):
   ```bash
   python3 tools/extract_fw.py path/to/HDTV_Player.apk --out firmware/dvb-usb-hdtvmate.fw
   ```
3. Run the installer (or copy `99-gtmedia-hdtv-mate.rules` manually):
   ```bash
   sudo chmod +x linux/userspace_daemon/install.sh
   sudo linux/userspace_daemon/install.sh
   ```
4. If the out-of-tree `it930x` kernel module (`cxd28xx`) is installed on your host, unload/blacklist it before running the user-space daemon (the daemon also auto-detaches active kernel drivers on Linux when permitted).
5. Start the service and run a channel scan:
   ```bash
   sudo systemctl enable --now gtmedia-hdtv-mate
   curl -X POST "http://127.0.0.1:5004/lineup.post?scan=start"
   ```

## Windows 11 Quick Run (Shared Daemon Code)
With `23E2:2B02` bound to `WinUSB.sys` (Phase 5A):
```powershell
.\.venv\Scripts\python.exe linux\userspace_daemon\tuner_daemon.py --fw firmware\dvb-usb-hdtvmate.fw --host 127.0.0.1 --port 5004
```

## HTTP Endpoints
| Method & Path | Purpose |
| :--- | :--- |
| `GET /` | Minimal status page with links |
| `GET /discover.json` | HDHomeRun discovery JSON |
| `GET /lineup_status.json` | HDHomeRun scan status |
| `GET /lineup.json` | Discovered virtual channels (ATSC 1.0 TVCT & ATSC 3.0 SLT) |
| `POST /lineup.post?scan=start` | Trigger background RF 2–36 scan |
| `GET /lineup.m3u` | M3U IPTV playlist (with `url-tvg="/epg.xml"`) for VLC / Kodi / Jellyfin / TVHeadend |
| `GET /epg.xml` (alias `/xmltv.xml`) | Live XMLTV program guide parsed from ATSC 1.0 PSIP MGT/EIT/ETT |
| `POST /api/epg-scan` | Background EPG sweep across tuned ATSC 1.0 RF frequencies |
| `GET /auto/v<GuideNumber>[?full=1]` | Single-program HW-PID-filtered stream with rewritten PAT (pass `?full=1` for full 19 Mbps RF mux); multiple clients on the same RF share one tuner pump |
| `GET /tune?freq=<Hz>&mode=<atsc1\|atsc3>[&plp=<0-63>]` | Direct RF stream |
| `GET /status.json` | Live lock, RSSI, SNR, firmware, chip ID, active clients, HW PID filter PIDs, reconnect count, EPG stats |
| `GET /api/stop` | Stop active stream |
| `GET /atsc3/bridge?freq=<Hz>[&plp=0..63][&udp=host:port\|multicast]` | Start live background ATSC 3.0 bridge & optional UDP relay (`TTL=1` in multicast mode) |
| `GET /atsc3/status.json` | ATSC 3.0 bridge counters, LLS tables, LMT PLP map, UDP relay stats |
| `GET /atsc3/services.json` | SLT services joined with LMT PLP IDs, unpacked SLS parts, `mpd_url`, `tsi_map`, and cached ROUTE objects |
| `GET /atsc3/lls.xml[?table=slt\|cdt\|rrt]` | Latest decoded LLS XML table |
| `GET /atsc3/files/<dst_ip>/<name>` | Serve live reassembled ROUTE/SLS/DASH/ESG object (including unpacked `mpd*.xml`, `stsid*.xml`, `usbd*.xml`, `held.xml`) |
| `GET /atsc3/player` | Minimal built-in HTML5/dash.js viewer linking discovered ATSC 3.0 `mpd_url` manifests |
| `GET /atsc3/pcap?freq=<Hz>[&plp=0..63]` | Live `DLT_RAW` (`101`) libpcap stream for Wireshark/tshark |

HDHomeRun UDP auto-discovery listens on port `65001` by default (`--hdhr-udp-port` / `--no-hdhr-udp`). Hardware PID filtering is enabled by default (`--no-hw-pid-filter` for software-only filtering).

### ATSC 3.0 Live Bridge Examples
```bash
# Stream decapsulated ATSC 3.0 IPv4/UDP directly into Wireshark
curl -s "http://127.0.0.1:5004/atsc3/pcap?freq=473000000" | wireshark -k -i -

# Start background ROUTE/DASH reassembly + loopback UDP relay
curl "http://127.0.0.1:5004/atsc3/bridge?freq=473000000&udp=127.0.0.1:9000"
curl "http://127.0.0.1:5004/atsc3/services.json"
curl "http://127.0.0.1:5004/atsc3/lls.xml?table=slt"
```

CLI options also include `--atsc3-udp-relay <host:port|multicast>` and `--offline-atsc3 <capture.ts>` (to serve/inspect an existing `ALP-div-TS` capture without hardware).

> **Note:** On ATSC 3.0 channels (`mode=atsc3`), `/auto/v...` and `/tune` emit CXD2878 `ALP-div-TS` (188-byte TS wrapper carrying A/330 ALP packets). Use `/atsc3/*` to inspect/serve decapsulated LLS, LMT, ROUTE objects, PCAP, or UDP payloads. ATSC 1.0 channels (`mode=atsc1`) output standard playable MPEG-TS directly.
