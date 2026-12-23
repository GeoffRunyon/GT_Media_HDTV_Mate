# Gtek / GTMEDIA / Zenview HD TV Mate (`23E2:2B02`) — Hardware, Protocol, Driver & Developer Reference

*Compiled from live read-only USB/IT930x/demodulator hardware probes (2026-12-19 & 2026-12-22), extracted firmware analysis, upstream reference inspection (`koreapyj/cxd28xx`), and the complete user-space/DirectShow driver stack in this repository.*

> **Safety Notice:** All live probes performed for this document were strictly **read-only** (standard USB `GET_DESCRIPTOR`, IT930x `QUERYINFO`/`REG_READ`, and safe `SLV-X` register reads). Unknown EEPROM/Flash addresses and the reported **Microchip ATECC608** secure element (`0x64` / `0xC8`) were **never written or poked**.

---

## 1. Device Identity & Overview

| Field | Value |
| :--- | :--- |
| Market Names | GTMEDIA HD TV Mate, Zenview HDTV Mate, Gtek HDTV Mate |
| USB `idVendor:idProduct` | `0x23E2:0x2B02` (`bcdDevice = 0x0100` / `1.00`) |
| USB `iManufacturer` (index `1`) | `'Zenview'` |
| USB `iProduct` (index `2`) | `'HDTV Mate'` |
| USB `iSerialNumber` (index `3`) | `'AF0102023700001'` (unit-specific; `AF01...` IT930x prefix) |
| Windows Instance ID (attached unit) | `USB\VID_23E2&PID_2B02\AF0102023700001` |
| Windows Driver Binding | `WinUSB.sys` (`Class = USBDevice`, `ProblemCode = 0`, Secure Boot **ON**) |
| Active Stack | `\Driver\WINUSB` → `\Driver\USBPcap` → `\Driver\USBHUB3` |
| Primary Use | Single-tuner USB 2.0 ATSC 1.0 (8-VSB) & ATSC 3.0 (NextGen TV / OFDM) receiver |
| DRM / A3SA Status | Unencrypted (FTA) broadcasts fully playable; commercial Widevine/A3SA DRM streams are **not** decrypted by this open driver |

---

## 2. Hardware Specifications & Block Architecture

```mermaid
flowchart LR
    Host["USB 2.0 Host (480 Mbps)\nEP1 IN / EP2 OUT / EP4 IN / EP5 IN"]
    IT["ITE IT9306 Bridge\nREG 0x1222..24 = 01 06 93\nFW 1.12.0.0 | 64-entry PID Filter"]
    Demod["Sony CXD2878 / CXD6801 SiP\nchip_id = 0x396 | 24 MHz XTAL\nSLV-X 0x6E | SLV-T 0x6C\nSLV-R 0x4C | SLV-M 0x18"]
    Tuner["Sony ASCOT3I RF Tuner\n(Internal SiP, 0x60 behind\nSLV-X 0x08 repeater)\n0x7F = 0xE1 | 24 MHz XTAL"]
    Sec["ATECC608 (reported)\n7-bit 0x64 / 8-bit 0xC8\nDo NOT write"]
    RF["RF Coax Input\n(ATSC 1.0 / 3.0, 6 MHz)"]

    Host <-->|"Bulk 512B"| IT
    IT <-->|"I2C Bus 3\n(notify 0x38)"| Demod
    IT -.->|"GPIO2 RST\nGPIO11 I2C EN\nGPIO14 PWR"| Demod
    Demod -->|"Serial TS Port 0\n(MPEG-TS / ALP-div-TS)"| IT
    Demod <-->|"Internal I2C\nRepeater"| Tuner
    IT -.->|"I2C Bus 3 (unused)"| Sec
    RF --> Tuner
```

### 2.1 Verified Integrated Circuits

| Role | Chip / Revision | Verification Evidence | Key Parameters |
| :--- | :--- | :--- | :--- |
| USB-to-TS / I2C Bridge | **ITE IT9306** (IT930x family), rev `0x01` | Live `REG_READ 0x1222..0x1224 = 01 06 93` (full `0x1220..0x1227 = 80 03 01 06 93 02 12 ED`) | USB 2.0 HS, 16 GPIOs, 5 TS ports (Port 0 used), 64-entry HW PID filter, internal I2C masters |
| Demodulator | **Sony CXD2878 / CXD6801 (SiP)** | Live `SLV-X` (`0x6E`) `0xFB=0x03`, `0xFD=0x96` → `chip_id = 0x396` | `24 MHz` XTAL (`SLV-X 0x14 = 0x01`), Serial TS Port 0 (`TSDATA0`, continuous clock), ATSC 3.0 output = `ALP-div-TS` |
| RF Silicon Tuner | **Sony ASCOT3I** (internal SiP) | Live-verified via `SLV-X` repeater `0x08`, `reg 0x7F = 0xE1` | `24 MHz` XTAL (`REF_R = 0x03`), `1 kHz` frequency step (20-bit kHz register `0x70..0x72`, raw max `1,048,575 kHz`) |
| Secure Element | **Microchip ATECC608** *(reported)* | Prior art (`koreapyj/cxd28xx`) reports 7-bit `0x64` (8-bit `0xC8`) on bus 3 | Unused for unencrypted broadcasts; deliberately skipped during safe probes |

### 2.2 USB 2.0 Descriptors & Endpoints (Live-Verified 2026-12-22)

- **Speed / Power:** USB `2.00` High Speed (`480 Mbps`), `bMaxPacketSize0 = 64`, `bNumConfigurations = 1`, `bmAttributes = 0x80` (Bus-Powered, no remote wakeup), `bMaxPower = 500 mA` (`raw 250`), `langids = ['0x409']`.
- **Interface 0, Alt 0:** Vendor-Specific (`bInterfaceClass = 0xFF`, `bInterfaceSubClass = 0x00`, `bInterfaceProtocol = 0x00`), `4` Bulk endpoints:

| Endpoint | Address | Direction | Type | MPS | `bInterval` | Role |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| EP1 | `0x81` | IN | Bulk | `512` B | `0` | Command responses (`IT930x` RX frames) |
| EP2 | `0x02` | OUT | Bulk | `512` B | `0` | Commands / register & I2C writes (`IT930x` TX frames) |
| EP4 | `0x84` | IN | Bulk | `512` B | `0` | Primary MPEG-TS / `ALP-div-TS` stream |
| EP5 | `0x85` | IN | Bulk | `512` B | `0` | Secondary stream endpoint (**unused** on single-tuner HDTV Mate; times out idle) |

- **Device Descriptor Raw (18 B):** `12 01 00 02 00 00 00 40 e2 23 02 2b 00 01 01 02 03 01`
- **Config Descriptor 1 Raw (46 B):** `09 02 2e 00 01 01 00 80 fa 09 04 00 00 04 ff 00 00 00 07 05 81 02 00 02 00 07 05 02 02 00 02 00 07 05 84 02 00 02 00 07 05 85 02 00 02 00`
- **BOS Descriptor (`0x0F00`):** Not present (`STALL` / Pipe error — USB 2.00 only, no MS OS 2.0).
- **MS OS 1.0 String Descriptor (`0x03EE`):** Present with **`MSFT100`** (`12034d005300460054003100300030000000`), but `bMS_VendorCode = 0x00` — see [Section 5](#5-anomalies-quirks--undocumented--unused-features).

### 2.3 Firmware Specification

| Property | Value |
| :--- | :--- |
| File | `firmware/dvb-usb-hdtvmate.fw` *(proprietary — do not redistribute publicly)* |
| Source | Extracted via `tools/extract_fw.py` from `HDTV_Player_2.42.xapk` (`com.zva3.mobile.litetvandroid` v2.42, `config.arm64_v8a.apk!/lib/arm64-v8a/liba3_phy_sony.so`, symbol `brFirmware_codes`) |
| Size / Format | `7,013` bytes, `147` scatter blocks (`0x03` header magic) |
| SHA-256 | `294a1d673a9d6e8b48a6a46c51da727a9f23df5d5ce6eb2495732f19462698fa` |
| Cold → Warm Boot | `0.0.0.0` (`0x00000000`) → **`1.12.0.0` (`0x010C0000`)** |
| Fallback Note | Upstream `koreapyj/cxd28xx` notes `dvb-usb-it9303-01.fw` also boots with slightly worse ATSC 3.0 performance (untested on this unit) |

### 2.4 I2C Bus 3 Slave Address Map & GPIO Map

| Logical Slave | 7-bit Addr | 8-bit Wire Addr | Purpose |
| :--- | :--- | :--- | :--- |
| `SLV-T` | `0x6C` | `0xD8` | Sony demodulator main, terrestrial & ATSC 3.0 banks |
| `SLV-X` | `0x6E` | `0xDC` | Sony demodulator system, chip ID (`0xFB`/`0xFD`), XTAL, `XSRST`, I2C repeater (`0x08`) |
| `SLV-R` | `0x4C` | `0x98` | ATSC 1.0 RISC/MCU indirect command mailbox |
| `SLV-M` | `0x18` | `0x30` | ATSC 1.0 lock, SNR & status monitor |
| `ASCOT3I` Tuner | `0x60` | `0xC0` | Internal RF tuner (requires `SLV-X 0x08 = 0x01` repeater enabled) |
| `ATECC608` *(reported)* | `0x64` | `0xC8` | Secure element (do **not** write) |

Each IT930x GPIO (`1..16`) exposes `en` (1 = output), `on` (1 = enable), and `val` (output level; `val - 1` is input readback):

| GPIO | Registers (`en`, `on`, `val`) | Function on HDTV Mate |
| :--- | :--- | :--- |
| GPIO 2 | `0xD8B8`, `0xD8B9`, `0xD8B7` | Demodulator reset (active-low pulse) |
| GPIO 11 | `0xD8D4`, `0xD8D5`, `0xD8D3` | I2C bus enable (set HIGH post-boot) |
| GPIO 14 | `0xD8E4`, `0xD8E5`, `0xD8E3` | Power rail enable (set HIGH pre-init) |

*Remaining 13 GPIOs (`1, 3–10, 12–13, 15–16`) sit in `0xD8AF..0xD8ED` and read `0x00` on the attached unit.*

### 2.5 Live Register Snapshots (Cold Boot vs. Warm Post-Reset)

Captured 2026-12-19 (cold boot `0.0.0.0`) and 2026-12-22 (warm `1.12.0.0`, demod held in `XSRST=1`):

| Block / Address | Cold Boot (`0.0.0.0`) | Warm Post-Reset (`1.12.0.0`) | Interpretation |
| :--- | :--- | :--- | :--- |
| `0x1220..0x1227` | — | `80 03 01 06 93 02 12 ED` | Bridge rev `0x01`, chip ID `0x9306` (LE `06 93`) |
| `0x4963..0x4978` | `4971=00`, `4975=00`, `4976=01` | `00..00 01 A0 00 00 00 03 00 00 00 38 01 00 00` | `0x496D=0xA0` (default EEPROM addr), `0x4971=0x03` (bus 3), `0x4975=0x38` (notify), `0x4976=0x01` |
| `0x4900..0x490F` | — | `00 02 00 00 ... 00` | Long I2C trigger idle (`0x4900`) |
| `0xD830..0xD833` | `D833=00` | `00 01 00 01` | `TS_OUT_CFG0..2` + `TS_OUT_EN=1` |
| `0xD8B6..0xD8B9` (GPIO2) | `D8B8=00` | `01 01 01 01` | Reset output driven HIGH |
| `0xD8D2..0xD8D5` (GPIO11) | `D8D4=00` | `01 01 01 01` | I2C enable driven HIGH |
| `0xD8E2..0xD8E5` (GPIO14) | `D8E4=00` | `01 01 01 01` | Power rail driven HIGH |
| `0xDA13..0xDA17` | — | `00 01 00 FB 1F` | Port 0 PID filter disabled (`0xDA13=0`) |
| `0xDA4C..0xDA5B` | `DA5A=00` | `01 00..00 01 00 00 1F 00` | Port 0 enabled (`0xDA4C=1`), serial (`0xDA58=0`), fail-ignore (`0xDA5A=0x1F`) |
| `0xDA73..0xDA7C` | — | `01 00 00 00 00 47 47 47 47 47` | Port 0 aggre sync-byte mode, sync=`0x47` on all 5 ports |
| `0xDD0C..0xDD13` | `DD0C=80`, `DD11=0F` | `80 00 00 00 85 0F 01 1B` | USB transfer ctrl |
| `0xDD88..0xDD8F` | — | `DB 03 00 00 00 01 00 00` | Default threshold `0x03DB = 987` (`987×4 = 3,948 B = 21×188 B`) until post-boot writes `0x3FE4` (`65,424 B = 348×188 B`) |
| `0xF103` / `0xF6A7` | `07` / `00` | `07` / `07` | I2C bus 1 / bus 0 speed |
| `0xF41A..0xF424` | — | `01 00 00 00 10 04 00 00 00 00 00` | `0xF41A=1`, `0xF41F=0x04`, `0xF424=0` (normal STOP) |
| `0x461B..0x461F` | — | `00 00 00 00 00` | EEPROM config area reads zero |
| `0xF020..0xF02F` | — | `00 .. 00` | IR config inactive |
| `SLV-X` (warm, `xsrst=1`) | N/A | `FB=03 FD=96` (`0x396`), `0x10=0x01`, `0x14=0x01`, `0x08=0x00`, `0x17=0x01`, `0x18=0x01` | Only `0x6E` ACKs until `cxd2878_init()` clears `XSRST` (`0x10=0x00`); `0x18`/`0x4C`/`0x6C` return `0x15` NACK |

### 2.6 RF & Modulation Specifications

| Parameter | Active Driver (ATSC) | Underlying Silicon (`CXD2878/CXD6801` + `ASCOT3I`) |
| :--- | :--- | :--- |
| Frequency Range | US/NA `RF 2–36` (`54–608 MHz`, default); optional `--allow-legacy` `RF 37–69` (`611–803 MHz`); direct `--freq` arbitrary Hz | `ASCOT3I` RSSI gain table spans `<42 MHz` to `>986 MHz`; 20-bit kHz tuning register spans `0–1,048,575 kHz`; `cxd2878.c` clamps `42–1002 MHz` (ISDB-T), `47–1002 MHz` (DVB-C/J.83B), `54–858 MHz` (ATSC), `174–868 MHz` (DVB-T/T2) |
| Frequency Step | `1 kHz` | `1 kHz` (`FRF_L/M/H`, 20-bit LE integer kHz) |
| Bandwidths | `6 MHz` (ATSC 1.0/3.0), `7`/`8 MHz` helper support (ATSC 3.0 Korea/global) | `1.7 MHz`, `5 MHz`, `6 MHz`, `7 MHz`, `8 MHz` |
| Digital Standards | **ATSC 1.0** (`8-VSB`, `IF=3.7 MHz`), **ATSC 3.0** (`OFDM`, `IF=3.6 MHz`, up to **4 PLPs**) | Also **DVB-T**, **DVB-T2** (T2-Lite `1.7 MHz`), **DVB-C** (Annex A/C), **J.83B / QAM-B** (US Cable), **ISDB-T** (6/7/8 MHz). Tuner table also contains Analog TV (`M/N`, `B/G`, `I`, `D/K`, `L/L'`) presets, though the digital demod cannot demodulate analog TV |
| Signal Metrics | RSSI: `0.01 dBm` (`ascot3_read_rssi`), SNR: `0.001 dB` (with upstream `-1.5 dB` offset) | Plus ATSC 3.0 L1-Basic/L1-Detail (`read_atsc3_l1_diagnostics()`) and per-PLP lock bits (`0x95:0x40[3:0]`) |
| TS Output Rate | `19.42 Mbps` full ATSC 1.0 mux; down to `~2.7 Mbps` single-program w/ HW PID filter | USB 2.0 HS bulk cap far exceeds broadcast rates |

---

## 3. How to Interface With the Hardware Directly

### 3.1 USB Command Framing (`EP2 OUT` / `EP1 IN`)

Max command payload: `250` bytes. Max packet: `512` bytes. Default timeout: `1000 ms`.

```text
TX (EP2 OUT): [len = total-1] [cmd_hi] [cmd_lo] [seq] [payload: 0..250B] [csum_hi] [csum_lo]
RX (EP1 IN) : [len = total-1] [seq] [result: 0x00=OK] [payload...]       [csum_hi] [csum_lo]
```

Checksum (big-endian 16-bit inverted sum over bytes `[1 .. end-3]`, **no** end-around carry):

```python
def it930x_checksum(buf: bytes) -> int:
    total = 0
    for i in range(0, len(buf) - 1, 2):
        total += (buf[i] << 8) | buf[i + 1]
    if len(buf) & 1:
        total += buf[-1] << 8
    return (~total) & 0xFFFF
```

| Command ID | Name | TX Payload | RX Payload |
| :--- | :--- | :--- | :--- |
| `0x0000` | `REG_READ` | `[len, proc=0x02, addr32_be]` | `len` bytes |
| `0x0001` | `REG_WRITE` | `[len, proc=0x02, addr32_be, data...]` | none |
| `0x0022` | `QUERYINFO` | `[0x01]` | 4-byte FW version BE (`0` = cold boot) |
| `0x0023` | `BOOT` | none | none |
| `0x0029` | `FW_SCATTER_WRITE` | raw scatter block (`<= 250` B) | none |
| `0x002A` | `GENERIC_I2C_RD` | `[len, bus, addr8]` | `len` bytes |
| `0x002B` | `GENERIC_I2C_WR` | `[len, bus, addr8, data...]` | none |
| `0x0033`–`0x0035` | `UART_READ/WRITE/CTRL` | Smartcard UART *(unused on HDTV Mate)* | — |

### 3.2 Init, I2C Tunneling, Tuning & Streaming Summary

Full byte-for-byte register sequences live in [docs/protocol_spec.md](./docs/protocol_spec.md) and are implemented directly in [tools/poc_tuner.py](./tools/poc_tuner.py):

1. **Pre-init & Firmware Load:** Set `0xDA05=1`, pulse `GPIO2`, set `GPIO14=1`, init clock/I2C speed regs. If `QUERYINFO(0x01) == 0`, parse `dvb-usb-hdtvmate.fw` scatter blocks (`0x03` header, `seg_cnt=p[3]`, `hdr=4+seg_cnt*3`, `len=sum(p[6+j*3])`), send via `0x0029`, then `BOOT` (`0x0023`), verify FW `1.12.0.0`.
2. **Post-boot:** Configure `0xF41F |= 0x04`, `0xDD11` bit-5 toggle, `0xDD88..89 = (188*348)//4 = 0x3FE4`, `0xD830..33`, `0x4976=1`, `0x4975=0x38`, `0x4971=0x03`, `GPIO11=1`, pulse `GPIO2`, `0xDA5A=0x1F`.
3. **I2C Bus 3 Tunneling:**
   - Short write (`<=40 B`): `0x002B`. Long write (`41..255 B`): stage 40 B chunks to `0xF001+off`, trigger `[0xF4, bus, addr8, len]` at `0x4900`.
   - Short read (`<=40 B`): `0x002A`. Long read (`41..255 B`): trigger `[0xF5, bus, addr8, len]` at `0x4900`, read `0xF000`.
   - **Always use repeated-start for register reads:** `0xF424=1` → write `[reg]` → `0xF424=0` → read `len` bytes (returns `result=0x15` on NACK instead of stale `0x00` bytes).
   - **Tuner (`0x60`) accesses:** Wrap with `SLV-X` (`0x6E`) `0x08=0x01` (+20 ms) before and `0x08=0x00` (+20 ms) after.
4. **Hardware 64-Entry PID Filter (Port 0):**
   - Registers: `PID_MAP_IDX=0xDA11`, `PID_REMAP_MODE=0xDA13`, `PID_INDEX_EN=0xDA14`, `PID_IDX=0xDA15`, `PID_DAT_L=0xDA16`, `PID_DAT_H=0xDA17`, `PID_AGGRE_MODE=0xDA73`, `PID_OFFSET_L/H=0xDA81/82`.
   - Enable passlist: `0xDA13=0x02`, zero `0xDA81/82`, `0xDA73 |= 0x02`. Pass all: `0xDA13=0x00`, `0xDA73 &= 0x01`.
   - Verified on RF 31 (`15.4 Create`): dropped USB/LAN traffic from **`19.01 Mbps` (`28` PIDs) → `2.72 Mbps` (`5` PIDs, `6.98×` cut)**, `0` TEI, `0` sync misses.
5. **Streaming (`EP4 IN`, `0x84`):** Flush stale FIFO (one short bulk read, 100 ms), then read multiples of `188` B (driver uses `188 × 348 = 65,424` B chunks). Always resync on 3×`0x47` spaced `188` B apart.
6. **ATSC 3.0 `ALP-div-TS` Decapsulation:** Each 188 B TS packet carries a 3 B header (`pkt[0..2]`) + `185` B payload (`pkt[3..187]`). Skip PID `0x1FFF`; respect `TEI` (`pkt[1] & 0x80`) and `PUSI` (`(pkt[1] >> 6) & 1`, `pointer = payload[0]`); emit A/330 ALP packets (`type = (b0 >> 5) & 7`: `0`=IPv4, `2`=Compressed IP, `4`=LLS, `6`=Ext, `7`=TS).

---

## 4. Complete Driver Stack Capabilities

### 4.1 Low-Level CLI Tools (`tools/`)

- **`tools/probe_usb.py`** (`--vid`, `--pid`, `--out`): Read-only Windows Hub IOCTL / PyUSB descriptor dumper (works even before WinUSB binding).
- **`tools/extract_fw.py`** (`input`, `--out`, `--self-test`): Extracts `dvb-usb-hdtvmate.fw` (`brFirmware_codes`) directly from `.apk`, `.xapk`, or `liba3_phy_sony.so`.
- **`tools/poc_tuner.py`**: Full cross-platform `libusb`/WinUSB hardware library and CLI:
  - `--probe` (read-only), `--init`, `--fw`, `--i2c-scan`, `--self-test`
  - `--mode atsc1|atsc3 --freq <Hz> [--bw 6|7|8] [--plp 0..63] [--duration <s>] [--lock-timeout <s>] [--capture-unlocked] [--out <path>]`
  - `--scan [--scan-channels 2-36] [--allow-legacy]` (adds pre-repack `RF 37–69`, `611–803 MHz`)
  - `--parse-alp <file>` (offline `ALP-div-TS` → A/330 ALP → IP/UDP/LLS decoder)
  - Multi-PLP support (up to 4 PLPs via `SLV-T 0x93:80..83`), `read_atsc3_l1_diagnostics()` (`0x93:90/94`, `0x94:4A..50`), `atsc3_region_freq_hz()` (`us`/`kr`/`7mhz`/`8mhz`), and `IT930xBridge` hardware PID filter API.

### 4.2 Cross-Platform User-Space Daemon (`linux/userspace_daemon/`)

Shared across **Windows 11 (`WinUSB.sys`)** and **Linux (`libusb-1.0`, udev `99-gtmedia-hdtv-mate.rules`, systemd `gtmedia-hdtv-mate.service`, `install.sh`)**, and also frozen as standalone **`daemon\tuner_daemon.exe`** (`PyInstaller 6.22.3`, `libusb-1.0.dll`, ~`916 ms` cold start, no Python required).

**Core Features:**
- **HDHomeRun Emulation:** HTTP API + **UDP auto-discovery responder on port `65001`** (`hdhr_discovery.py`, IEEE 802.3 CRC-32 LE) for Plex, Jellyfin, Kodi, Channels DVR, and NextPVR.
- **Hardware PID Filtering + Single-Program PAT Rewrite:** `/auto/v<ch>` programs the IT930x 64-entry passlist and rewrites `PAT` so players lock onto subchannels like `15.4` directly (`?full=1` streams the full mux).
- **Same-RF Multi-Client Fan-Out:** Multiple clients watching different subchannels on one RF mux share one tuner pump with union HW PID filtering and generation-guarded unsubscribe (`pump_gen` + `_transition_lock`) preventing stale-thread races on rapid ATSC 3.0 ↔ 1.0 switches.
- **Auto-Recovery & First-Run Auto-Scan:** Catches `USBError`/disconnects, re-probes, reloads firmware on cold boot, and re-tunes automatically. If `lineup.json` is absent or empty, triggers an automatic `RF 2–36` scan (`--no-auto-scan` opt-out).
- **ATSC 1.0 PSIP Engine (`psip_xmltv.py` + `atsc_huffman.py`):** Multi-packet `TVCT` (`0xC8`), `CVCT` (`0xC9`), `STT` (`0xCD`, live `GPS_UTC_offset` + DST), `RRT` (`0xCA`), `MGT`/`EIT`/`ETT` (incl. channel `ETT`), Content Advisory (`0x87` → `<rating system="VCHIP">`), Caption Service (`0x86` → `<subtitles>`), Extended Channel Name (`0xA0`), `DCCT`/`DCCSCT` (`0xD3`/`0xD4`), `SCTE-18 EAS` (`0xD8`), **A/65 Annex C Huffman tables `C.5` (`0x01`) & `C.7` (`0x02`)**, and `parse_pmt_details()` (`mpeg2`/`h264`, `ac3`/`eac3`/`aac`, ISO-639 `0x0A`, AC-3 `0x81` `bsmod`/channels, `0x86` captions).
- **ATSC 3.0 Live Bridge (`atsc3_bridge.py`):** `ALP-div-TS` resync, A/330 ALP, IPv4 & IPv6 (with extension-header stripping), `LCT` (`h_flag` half-word), `ROUTE` object reassembly, multipart `SLS` unpacking (`MPD`, `S-TSID`, `USBD`, `HELD`), **OMA-BCAST `ESG`** merged into `/epg.xml`, **A/331 LLS** (`0x01 SLT`, `0x02 RRT`, `0x03 SystemTime`, `0x04 AEAT`, `0x05 OnscreenMsg`, `0x06 CDT`, `0xFE` multi-table), lightweight `MMTP` header detector, `DLT_RAW` (`101`) live PCAP streamer, and UDP/multicast relay (`TTL=1`).

**HTTP Endpoints (default `http://127.0.0.1:5004`):**

| Method & Path | Purpose |
| :--- | :--- |
| `GET /` | Minimal HTML status page with quick links |
| `GET /discover.json` | HDHomeRun discovery JSON |
| `GET /lineup_status.json` | Scan state & progress JSON |
| `GET /lineup.json` | Virtual channel list (`ATSC 1.0 TVCT` + `ATSC 3.0 SLT`) |
| `POST /lineup.post?scan=start` | Trigger background RF channel scan |
| `GET /lineup.m3u` (alias `/playlist.m3u8`) | M3U IPTV playlist with `url-tvg="/epg.xml"` |
| `GET /epg.xml` (alias `/xmltv.xml`) | XMLTV program guide (ATSC 1.0 PSIP + ATSC 3.0 ESG) |
| `POST /api/epg-scan` | Background PSIP EPG sweep across ATSC 1.0 RF muxes |
| `GET /api/psip.json` | Parsed PSIP summary (`STT`, `RRT`, `DCCT`, `DCCSCT`, PMT metadata) |
| `GET /api/alerts.json` | Merged emergency alerts (ATSC 1.0 `SCTE-18 EAS` + ATSC 3.0 `AEAT`) |
| `GET /auto/v<GuideNumber>[?full=1]` | HW-PID-filtered single-program MPEG-TS (ATSC 1.0) or `ALP-div-TS` (ATSC 3.0) |
| `GET /tune?freq=<Hz>&mode=<atsc1\|atsc3>[&plp=<0-63>]` | Raw RF tuning stream |
| `GET /status.json` | Live lock, RSSI, SNR, FW, chip ID, clients, HW PID filter state, reconnect count, EPG stats |
| `GET /api/stop` | Stop active stream |
| `GET /atsc3/bridge?freq=<Hz>[&plp=0..63][&udp=host:port\|multicast]` | Start background ATSC 3.0 bridge & optional UDP relay |
| `GET /atsc3/status.json` | Bridge counters, LLS tables, LMT map, UDP relay stats |
| `GET /atsc3/services.json` | SLT services joined with LMT PLPs, unpacked SLS parts, `mpd_url`, `tsi_map`, cached ROUTE objects |
| `GET /atsc3/lls.xml[?table=slt\|cdt\|rrt\|system_time\|aeat]` | Latest decoded LLS XML table |
| `GET /atsc3/lls.json` | Parsed `SystemTime`, `RRT`, `AEAT`, and LLS metadata |
| `GET /atsc3/l1.json` | Live CXD2878 ATSC 3.0 L1-Basic / L1-Detail / configured PLPs diagnostics |
| `GET /atsc3/files/<dst_ip>/<name>` | Serve live reassembled ROUTE / SLS / DASH / ESG objects |
| `GET /atsc3/resolve?ch=<GuideNumber>` | Resolve ATSC 3.0 channel to broadband/OTA `MPD` manifest metadata |
| `GET /atsc3/player` | Built-in HTML5 / `dash.js` ATSC 3.0 viewer |
| `GET /atsc3/pcap?freq=<Hz>[&plp=0..63]` | Live `DLT_RAW` (`101`) libpcap stream for Wireshark/tshark |

**Daemon CLI Flags:** `--host`, `--port`, `--hdhr-udp-port`, `--no-hdhr-udp`, `--no-hw-pid-filter`, `--vid`, `--pid`, `--fw`, `--lineup`, `--device-id`, `--name`, `--scan-channels`, `--scan-mode {both,atsc1,atsc3}`, `--scan-dwell`, `--scan-on-start`, `--no-auto-scan`, `--mock-ts`, `--atsc3-udp-relay`, `--offline-atsc3`, `--self-test`.

### 4.3 Windows 11 DirectShow Virtual Capture Device (`windows/directshow_capture/gtmedia_dshow.dll`)

Pure Windows SDK COM DLLs (**`x64` + `x86`**, static CRT `/MT`, zero third-party GPL DLLs, works with **Secure Boot ON**):

- **Video Filter:** `GTMEDIA HD TV Mate` (`{B6A42D31-51E7-4A89-9D82-8A13F9C01001}`, `CLSID_VideoInputDeviceCategory`)
- **Audio Filter:** `GTMEDIA HD TV Mate Audio` (`{B6A42D31-51E7-4A89-9D82-8A13F9C01002}`, `CLSID_AudioInputDeviceCategory`)
- **Property Page (GUI Channel Picker):** `400×376` (`ISpecifyPropertyPages`) — channel list, `Tune Now` / `Apply`, `Audio Lang`, `CC`, `CC2`, `Center CC`.
- **Video Output Capabilities (`7` modes, emits `FORMAT_VideoInfo`, accepts both `VideoInfo` & `VideoInfo2`):**
  - `1280×720` `YUY2` `29.97 fps` *(default, `333667`)*
  - `1920×1080` `YUY2` `29.97 fps`
  - `3840×2160` `YUY2` `29.97 fps` *(4K UHD, `16,588,800` B/frame, `cBuffers=2`, `64 MB` queue cap; 4K `RGB32` omitted for 32-bit `x86` safety)*
  - `704×480` `YUY2` `29.97 fps`
  - `1280×720` `RGB32` `29.97 fps`
  - `640×480` `RGB32` `29.97 fps`
  - `1280×720` `YUY2` `59.94 fps` *(`166833`)*
- **Audio Output Capabilities (`2` modes, `48 kHz` `16-bit` PCM):**
  - `2 ch` stereo (`0x1 WAVE_FORMAT_PCM`, normalized 5.1 → stereo downmix)
  - `6 ch` 5.1 surround (`0xFFFE WAVEFORMATEXTENSIBLE`, with stereo upmix fallback)
- **Media Foundation Decoding:** `MPEG-2` (`Microsoft.MPEG2VideoExtension`), `H.264` (`0x1B`), `HEVC` (`Microsoft.HEVCVideoExtension`), `AC-3`/`E-AC-3` (`Microsoft Dolby Digital Plus Decoder MFT` / `DolbyDigitalPlusDecoderOEM`), `Dolby AC-4` (`DolbyLaboratories.DolbyAC4DecoderOEM`, graceful silence if absent), `Video Processor MFT` interlace-aware deinterlacing (`1080i`/`480i`) and scaling.
- **ATSC 1.0 Closed Captions (`cea608.cpp`):** `GA94` extractor for MPEG-2 `user_data` (`0xB2`, **cross-PES GOP `temporal_reference` reordering**) and H.264 `ITU-T T.35` SEI (`NAL 6`). Pop-On / Roll-Up / Paint-On, per-cell colors (`white`/`green`/`blue`/`cyan`/`red`/`yellow`/`magenta`), italics, underline, `CC1`/`CC2` isolation, optional horizontal centering.
- **ATSC 3.0 Bridge:** Queries `/atsc3/resolve?ch=<ch>`, supports multi-`<Period>`, `lang=` audio selection, hierarchical `<BaseURL>`, `$Number$`/`$Number%0Nd$`, `<SegmentList>`/`<SegmentBase>`, shared `g_atsc3_sync_key` A/V sync across Video/Audio pins, and `IMSC1`/`TTML` subtitle overlay (reusing the `Cea608Decoder` renderer).
- **Daemon Auto-Start:** Cross-process mutex `Local\GTMediaHDTVMateDaemonStartMutex` prevents duplicate launches when Video & Audio pins open simultaneously. Prefers `daemon\tuner_daemon.exe`, falls back to `.venv\Scripts\python.exe linux\userspace_daemon\tuner_daemon.py`. Writes PID to `windows\winusb_service\logs\daemon.pid`.
- **Registry Configuration (`HKCU\Software\GTMediaHDTVMate`):**

| Value | Type | Default / Purpose |
| :--- | :--- | :--- |
| `BaseUrl` | `REG_SZ` | `http://127.0.0.1:5004` (auto-start only triggers for `127.0.0.1` / `localhost`) |
| `Channel` | `REG_SZ` | Active virtual channel (e.g., `15.1`) |
| `RepoRoot` | `REG_SZ` | Optional override root containing `daemon\tuner_daemon.exe` or `linux\userspace_daemon\tuner_daemon.py` |
| `Width` / `Height` | `REG_DWORD` | Clamped up to `3840×2160` |
| `AudioLang` | `REG_SZ` | Preferred ISO-639 audio track language (empty = default) |
| `AudioPid` | `REG_DWORD` | Explicit audio PID override (`0` = auto) |
| `AudioTracks` | `REG_SZ` | Published live by decoder (e.g., `52:eng:CM:ac3`) |
| `Captions` | `REG_DWORD` | `0` = off, `1` = overlay enabled |
| `CaptionChannel` | `REG_DWORD` | `1` (`CC1`) or `2` (`CC2`) |
| `CenterCaptions` | `REG_DWORD` | `0` = grid positions, `1` = horizontally centered |

### 4.4 Packaging, Service & BDA Scaffold

- **Windows 11 Service Scripts (`windows/winusb_service/`):** `start_daemon.ps1` (`-Background`, `-Stop`, `-Status`, `-Lan`, `-Port`, `-ScanOnStart`, `-Atsc3UdpRelay`), `register_task.ps1` (at-logon Task Scheduler task), `setup_check.ps1` (12-point health check).
- **Windows 11 Installer (`windows/installer/`):** Inno Setup 6 (`gtmedia_setup.iss`) + MSVC UAC SFX fallback (`sfx_stub.cpp`). `build_installer.ps1` builds clean public `GTMedia_HDTV_Mate_Setup_1.0.0.exe` (`0.61 MB`) by default, or `-PrivateAllInOne` → `GTMedia_HDTV_Mate_Private_Setup_1.0.0.exe` (`36.89 MB`, bundles frozen `tuner_daemon.exe`, firmware, Dolby AC-4 & DD+ AppxBundles, signed Zadig, default lineup seed, non-admin `BUILTIN\Users` ACL, and `winget` `9N95Q1ZZPMH4` MPEG-2 install).
- **Phase 5B BDA Kernel Driver Scaffold (`windows/bda_driver/`):** Interface header (`gtmedia_bda.h`, IOCTLs `0x801..0x804` on device type `0x823E`) and design doc — **not built** (requires WDK `km\` headers + Test Signing/Secure Boot OFF or WHQL EV signing).

---

## 5. Anomalies, Quirks & Undocumented / Unused Features

### 5.1 Live-Verified Hardware & Firmware Anomalies

1. **Broken / Stubbed Microsoft OS 1.0 (`MSFT100`) Descriptor (WCID):**
   - Standard `GET_DESCRIPTOR` string index `0xEE` returns **`12034d005300460054003100300030000000`** (`"MSFT100"`), **but `bMS_VendorCode` is `0x00`**, and querying `bRequest=0x00` (`0xC0`/`0xC1`, `wIndex=0x0004` Extended Compat ID or `0x0005` Extended Properties) **STALLs** (`Errno 32: Pipe error`).
   - *Impact:* Windows 11 will **not** auto-bind `WinUSB.sys` despite the `"MSFT100"` response — Zadig or a signed `.cat` is still required.
2. **Bare `GENERIC_I2C_RD` Returns Fake Success on NACK (FW `1.12.0.0`):**
   - Issuing `0x002A` without a preceding repeated-start write returns **stale bytes with `result = 0x00`** even for non-existent I2C addresses.
   - *Workaround:* Always use `0xF424=0x01` → `write([reg])` → `0xF424=0x00` → `read(n)`, which properly returns **`result = 0x15`** on NACK.
3. **USB Strings 1 & 2 Return Error `31` While Unconfigured:**
   - Before `set_configuration(1)` (at `config=0`), `iManufacturer` (`1`) and `iProduct` (`2`) fail with Windows error `31` while `iSerialNumber` (`3`) succeeds. Both read cleanly (`'Zenview'`, `'HDTV Mate'`) once configured.
4. **`ALP-div-TS` Arbitrary Byte Offset After FIFO Flush:**
   - Flushing `EP4 IN` reads up to `512` B (not a multiple of `188` B), so subsequent `ALP-div-TS` captures begin at non-zero offsets (observed `+32`, `+160`). Consumers must resync on 3×`0x47` spaced `188` B apart and preserve remainder bytes across reads.
5. **Default USB Transfer Threshold (`0xDD88..89 = 0x03DB`):**
   - Post-reset warm state leaves `0xDD88..89 = DB 03` (`987 × 4 = 3,948 B = 21 × 188 B`). `stage_post_boot` upgrades this to `0x3FE4` (`16,356 × 4 = 65,424 B = 348 × 188 B`) for low-overhead bulk streaming.
6. **Bridge Part ID (`IT9306` vs. "IT9303"):**
   - Commonly labeled "IT930x / IT9303", but `0x1222..0x1224` reads `01 06 93` (silicon ID **`IT9306`**, rev `0x01`).
7. **Slave Accessibility While `XSRST = 1`:**
   - After a `GPIO2` reset pulse (before `cxd2878_init()`), only `SLV-X` (`0x6E`) responds on I2C bus 3; `SLV-T` (`0x6C`), `SLV-R` (`0x4C`), and `SLV-M` (`0x18`) all NACK (`0x15`) until `SLV-X 0x10` is cleared.
8. **Branding Mismatch:**
   - Sold under GTMEDIA / Gtek / Zenview branding, but USB descriptors report strictly `'Zenview'` / `'HDTV Mate'`.

### 5.2 Undocumented / Unused Silicon & Protocol Capabilities

| Feature | Where Exposed | Status on HDTV Mate |
| :--- | :--- | :--- |
| **`EP5 IN` (`0x85`)** | USB Config Descriptor | Bulk IN endpoint present in hardware, **unused** on single-frontend board (idle/timeout) |
| **Multi-Standard Demodulation** | `CXD2878/CXD6801` + `ASCOT3I` (`cxd2878.c`) | Hardware supports **DVB-T, DVB-T2 (incl. `1.7 MHz` T2-Lite), DVB-C (Annex A/C), J.83B/QAM-B (US Cable), ISDB-T (6/7/8 MHz)** in addition to ATSC 1.0/3.0; not yet exposed in `tuner_daemon.py` |
| **ATSC 3.0 `BBP` & Raw `ALP` Modes** | `cxd2878.h` (`SONY_DEMOD_OUTPUT_ATSC3_BBP`, `..._ALP`) | Demod can output raw **BaseBand Packets (`BBP`)** prior to ALP or unwrapped ALP instead of `ALP-div-TS` (untested over IT930x port 0) |
| **`TS_SYNC_BYPASS` (`0xDA1A`)** | IT930x bridge register | Allows bypassing `0x47` sync-byte framing on TS port (potential raw byte forwarding for non-TS `BBP`/`ALP` modes) |
| **5-Port TS Aggregator** | `0xDA4C..50`, `0xDA78..7C` (`47 47 47 47 47`) | Bridge supports 5 concurrent frontends; only Port 0 wired |
| **Smartcard UART** | Commands `0x0033–0x0035`, regs `0x496A/6B/65/7904/49E8` | Unused (no smartcard slot wired) |
| **EEPROM Pointer (`0x496D = 0xA0`)** | IT930x bridge register | Default `0x50` (7-bit) EEPROM slot; `0x461B..1F` read `00`; **do not write** |
| **IR Receiver Block (`0xF020..2F`)** | IT930x bridge register | Inactive / all zeros |
| **Microchip `ATECC608` (`0x64`/`0xC8`)** | Reported on I2C bus 3 | Secure element unused by open stack; no A3SA DRM key provisioning path |
| **ASCOT3I Analog TV Presets** | `cxd2878_priv.h` (`ATV_MN_SAP`, `BG`, `I`, `DK`, `L/L'`) | Tuner registers exist; digital demodulator cannot decode analog video/audio |

### 5.3 Upstream Reference (`ref/cxd28xx`) & Windows Quirks

- `cxd2878.c:365,438`: `rdata[0]&0x3F!=0x30` precedence bug (fixed in `poc_tuner.py`).
- `cxd2878.c:400`: uninitialized `waittime` in `cxd2878_atsc_softreset` (fixed in `poc_tuner.py`).
- `cxd2878.c:4772,5487`: recursive `i2c_lock` acquisition bug; `cxd2878.c:5324`: subtracts `1500` millidB (`1.5 dB`) from reported SNR.
- `atsc3_bridge.py`: Official A/331 Table 6.1 LLS IDs (`0x01=SLT, 0x02=RRT, 0x03=SystemTime, 0x04=AEAT, 0x05=OnscreenMsg, 0x06=CDT`) and Table 6.2 `0xFE` multi-table 5-byte header + 4-byte entry headers.
- **VLC `3.0.24` DirectShow quirks:** Rejects `FORMAT_VideoInfo2` (filter emits `FORMAT_VideoInfo` while accepting both on connect); rejects explicit `:dshow-fps=29.97` against `29.970000` (leave FPS blank for 4K/capture); use `:dshow-aspect-ratio=16:9` if VLC defaults to `4:3`; `VIDEO_STREAM_CONFIG_CAPS` bitrate fields are signed `LONG` (clamped to `LONG_MAX` at 4K).
- **Windows 11 24H2+ clean installs:** Inbox Dolby AC-3 decoder may be absent; `DolbyDigitalPlusDecoderOEM.AppxBundle` restores AC-3/E-AC-3 decoding.

---

## 6. Capabilities for Use as an SDR Device

### Bottom Line: **No — Not a Raw I/Q SDR**, Yes for RF Power/Protocol Tooling

| Capability | Supported? | Technical Reason |
| :--- | :---: | :--- |
| **Raw I/Q Sample Streaming** (SDR#, GNU Radio, FM/SSB/ADS-B/LoRa, FFT waterfall) | **No** | `ASCOT3I` outputs analog low-IF (`3.6–5.1 MHz`) directly into the internal `TADC` inside the `CXD6801` SiP. Neither `CXD2878` nor `IT9306` FW `1.12.0.0` exposes raw ADC I/Q samples over USB. |
| **Transmit (TX)** | **No** | Receive-only silicon. |
| **Swept RF Power Meter / Coarse Spectrum Scanner** | **Yes** | `ascot3_read_rssi()` samples internal `IFAGC + RFAGC` (`0.01 dBm` resolution) across `~42–1002 MHz` at `1 kHz` steps (`~60 ms` settle/step → `~15` points/s). Useful for antenna aiming, interference hunting, and band occupancy scans. |
| **ATSC 3.0 Baseband / L1 / ALP / IP Analysis** | **Yes** | L1-Basic/Detail telemetry, per-PLP lock & SNR (`0.001 dB`), live `DLT_RAW` PCAP to Wireshark (`/atsc3/pcap`), and experimental `BBP`/`ALP` output modes in `CXD2878`. |
| **Multi-Standard Digital TV / Cable Receiver** | **Hardware-capable** *(driver mod needed)* | Extending `poc_tuner.py` from `ref/cxd28xx/cxd2878.c` enables DVB-T/T2, DVB-C, J.83B (US QAM cable), and ISDB-T. |

*Practical SDR recommendation:* For true wideband I/Q SDR alongside TV reception, insert a passive coax splitter and pair the HDTV Mate with a dedicated I/Q SDR (RTL-SDR Blog V4, Airspy, SDRplay, or HackRF).

---

## 7. Application Development Guide & Verified Benchmarks

### 7.1 Quick Integration Recipes

- **HTTP / HDHomeRun (recommended for new apps — cross-platform, handles fan-out & reconnect):**
  ```bash
  # Discover & inspect lineup / signal / EPG / alerts
  curl http://127.0.0.1:5004/discover.json
  curl http://127.0.0.1:5004/status.json
  curl http://127.0.0.1:5004/lineup.json
  curl http://127.0.0.1:5004/epg.xml
  curl http://127.0.0.1:5004/api/alerts.json

  # Stream a single HW-PID-filtered subchannel (e.g., 15.4 Create)
  curl -o out.ts http://127.0.0.1:5004/auto/v15.4

  # Pipe live ATSC 3.0 IPv4/UDP directly into Wireshark
  curl -s "http://127.0.0.1:5004/atsc3/pcap?freq=473000000" | wireshark -k -i -
  ```
- **DirectShow (Windows apps: VLC, OBS, FFmpeg):**
  - Open Video = `GTMEDIA HD TV Mate`, Audio = `GTMEDIA HD TV Mate Audio` (daemon auto-starts).
  - Switch channels, audio language, or captions programmatically via `windows\directshow_capture\set_channel.ps1` (or write `HKCU\Software\GTMediaHDTVMate` directly):
    ```powershell
    powershell -ExecutionPolicy Bypass -File ".\windows\directshow_capture\set_channel.ps1" 15.4 -Captions 1 -CenterCaptions 1
    ```
- **Direct USB (`tools/poc_tuner.py`):** Import `IT930xBridge`, `CXD2878Tuner`, `AlpParser`, `AlpStats`, and `AlpDivTsDecap` directly if building a custom standalone tool. **Only one process** may claim USB interface `0` at a time.

### 7.2 Architecture Rules for Developers

1. **Single-tuner concurrency:** Multiple HTTP clients may watch different subchannels on the **same RF mux** simultaneously via the daemon's fan-out; tuning a different RF frequency preempts existing clients.
2. **Never poll `EP2`/`EP1` concurrently** across threads without a lock — IT930x sequence matching is synchronous per command frame.
3. **Never write to `0x64` (`ATECC608`) or EEPROM (`0x50` / `0x461B`).**
4. **Always realign `EP4 IN` streams** on 3×`0x47` @ `188` B stride (especially `ALP-div-TS`).
5. **Respect A/330 & A/331 quirks:** Handle `TEI` before resetting `PUSI` buffers, strip IPv6 extension headers, and parse `0xFE` multi-table LLS headers with 5 B preamble + 4 B per-entry headers.

### 7.3 Live-Verified Performance Benchmarks (Hampton Roads, VA)

- **ATSC 1.0 Scan (RF 2–36):** Locked RF `16, 19, 20, 21, 31, 32, 33, 35` (`16.3–25.0 dB` SNR, `-50.9` to `-38.6 dBm` RSSI); `52` total lineup channels (`44` ATSC 1.0 + `8` ATSC 3.0).
- **RF 31 (`575.0 MHz`, `WHRO-HD`, `25.0 dB` SNR):** `19.42 Mbps` full mux, `0` TEI, `0` CC errors; HW PID filter on `15.4 Create` cut stream to **`2.72 Mbps` (`6.98×` reduction)**; live `/epg.xml` emitted `92` programmes (`87` V-Chip ratings, `73` subtitle descriptors).
- **RF 14 (`473.0 MHz`, ATSC 3.0 Lighthouse `bsid=8848`, `4.8–6.1 dB` SNR):** PLP `0` locked (`SLT`, `CDT`, `LMT`, `SystemTime` `utc_offset=37s`, broadband `33.10 T2` / `33.11 PBTV` HEVC + AC-4 decoded cleanly); PLP `1` HD video channels (`43.1`, `45.1`, `33.1`, `43.2`) require higher RF SNR to clear LDPC FEC lock.
- **DirectShow 4K Scaling (`3840×2160 YUY2`, 6 s):** `15.1` (`1080i` → `4K`): `x64` `28.33 fps` unique (`5.6%` dupes), `x86` `25.50 fps` unique; `33.10` (ATSC 3.0 HEVC → `4K`): `x64` `29.67 fps` unique (`1.1%` dupes), `x86` `29.83 fps` unique (`0.6%` dupes).
- **Frozen Daemon (`tuner_daemon.exe`):** `--self-test` passed; cold HTTP start ready in `916 ms`.

---

## 8. Related Repository Documentation

- [docs/hardware_profile.md](./docs/hardware_profile.md) — Phase 1–3 enumeration & RF sweep logs
- [docs/protocol_spec.md](./docs/protocol_spec.md) — Byte-level IT930x / CXD2878 / ASCOT3I register protocol
- [docs/usb_descriptors.txt](./docs/usb_descriptors.txt) — Raw Phase 1 hub IOCTL descriptor dump
- [linux/userspace_daemon/README.md](./linux/userspace_daemon/README.md) — Linux udev/systemd & HTTP API guide
- [windows/directshow_capture/README.md](./windows/directshow_capture/README.md) — DirectShow capture device guide
- [windows/installer/README.md](./windows/installer/README.md) — Public & Private All-in-One installer guide
- [windows/bda_driver/README.md](./windows/bda_driver/README.md) — Phase 5B kernel BDA scaffold
