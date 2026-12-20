# Hardware Profile: GTMEDIA HD TV Mate

*Living document — Phase 1 populated on 2026-12-19 from live read-only USB hub enumeration (no driver changes performed).*

---

## 1. Host Environment

| Property | Value |
| :--- | :--- |
| OS | Microsoft Windows 11 Home (`10.0.26300`, 64-bit) |
| WSL | WSL2 distro `Ubuntu` present (currently stopped; `usbipd-win` not installed) |
| Python | `Python 3.13.14` (`pyusb` / `libusb` not yet installed) |
| Capture Stack | Wireshark + USBPcap (`C:\Program Files\Wireshark`, `C:\Program Files\USBPcap`, `\Driver\USBPcap` already in device stack) |
| Windows Kits | `C:\Program Files (x86)\Windows Kits\10` (`10.0.22621.0`, `10.0.26100.0`, `10.0.28000.0`, Debuggers `x64`) |
| Reverse-Engineering / Build Tools | Not yet on `PATH`: `jadx`, `apktool`, `ffmpeg`/`ffprobe`, `gcc`/`cl`/`cargo`/`go`/`rustc`, `usbipd` |
| Present System Tools | `git`, `dotnet`, `pnputil`, `wsl` |

---

## 2. USB Enumeration Summary (Directly Verified)

| Field | Value |
| :--- | :--- |
| Device Description (Windows Bus-Reported) | `HDTV Mate` |
| Instance ID | `USB\VID_23E2&PID_2B02\AF0102023700001` |
| Hardware IDs | `USB\VID_23E2&PID_2B02&REV_0100`, `USB\VID_23E2&PID_2B02` |
| VID:PID | `23E2:2B02` (`bcdDevice = 1.00`) |
| USB Spec | `bcdUSB = 2.00` |
| Negotiated Speed | High Speed (`480 Mbps`) |
| Serial Number (`iSerialNumber = 3`) | `AF0102023700001` |
| Parent Hub | `USB\VID_05E3&PID_0610\8&29c54ea8&0&1` (Genesys Logic USB 2.0 Hub), `Port_#0004.Hub_#0009` |
| USB Device Address | `6` |
| Location Path | `PCIROOT(0)#PCI(0102)#PCI(0000)#PCI(0800)#PCI(0003)#USBROOT(0)#USB(1)#USB(4)` |
| Driver Status | **Bound to `WinUSB.sys`** — Problem Code `0` (`Class = USBDevice`, verified 2026-12-19) |
| Device Stack | `\Driver\WINUSB`, `\Driver\USBPcap`, `\Driver\USBHUB3` |
| Compatible IDs | `USB\COMPAT_VID_23E2&Class_FF&SubClass_00&Prot_00`, `USB\Class_FF&SubClass_00&Prot_00`, ... |
| Raw Descriptor Dump | [usb_descriptors.txt](./usb_descriptors.txt) |

---

## 3. USB Descriptors & Endpoints

### Device Descriptor (18 bytes)
```text
12 01 00 02 00 00 00 40 e2 23 02 2b 00 01 01 02 03 01
```
* `bDeviceClass`: `0x00` (defined at interface level)
* `bDeviceSubClass`: `0x00`
* `bDeviceProtocol`: `0x00`
* `bMaxPacketSize0`: `64` bytes
* `idVendor`: `0x23E2`
* `idProduct`: `0x2B02`
* `bcdDevice`: `1.00`
* `iManufacturer`: `1` → **`'Zenview'`** *(verified via WinUSB/PyUSB)*
* `iProduct`: `2` → **`'HDTV Mate'`** *(verified via WinUSB/PyUSB)*
* `iSerialNumber`: `3` → **`'AF0102023700001'`** *(verified via hub IOCTL & WinUSB/PyUSB)*
* `bNumConfigurations`: `1`
* Note: Strings 1 and 2 returned error `31` while unconfigured (`config=0`), and read cleanly once configured under `WinUSB.sys`.

### Configuration Descriptor 1 (46 bytes)
```text
09 02 2e 00 01 01 00 80 fa
09 04 00 00 04 ff 00 00 00
07 05 81 02 00 02 00
07 05 02 02 00 02 00
07 05 84 02 00 02 00
07 05 85 02 00 02 00
```
* `bmAttributes`: `0x80` (Bus-Powered, no remote wakeup)
* `bMaxPower`: `500 mA` (`raw 250`)
* `bNumInterfaces`: `1`

### Interface 0, Alternate Setting 0
* `bInterfaceClass`: `0xFF` (Vendor Specific)
* `bInterfaceSubClass`: `0x00`
* `bInterfaceProtocol`: `0x00`
* `bNumEndpoints`: `4`

| Endpoint | Address | Direction | Transfer Type | Max Packet Size | Likely Role (To Verify in Phase 2) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| EP1 | `0x81` | IN | Bulk | 512 bytes | Command response / register readback |
| EP2 | `0x02` | OUT | Bulk | 512 bytes | Command / I2C / register write |
| EP4 | `0x84` | IN | Bulk | 512 bytes | Primary TS/ALP stream data |
| EP5 | `0x85` | IN | Bulk | 512 bytes | Secondary TS/ALP stream data |

---

## 4. Chipset Leads (Public Prior Art — Pending Hardware Verification)

Public open-source Linux driver work ([koreapyj/cxd28xx](https://github.com/koreapyj/cxd28xx)) identifies `23e2:2b02` (GTMEDIA / Zenview HDTV Mate) as:

| Role | Reported IC | Notes |
| :--- | :--- | :--- |
| USB Bridge | **ITE IT930x** (e.g., IT9303) | Matches the `AF01...` serial prefix and classic 4-endpoint Bulk layout (`0x81`, `0x02`, `0x84`, `0x85`). |
| Demodulator / Tuner | **Sony CXD2878** (with internal Ascot3/FREIA tuner) | Multi-standard ATSC 3.0 / ATSC 1.0 / QAM-B demodulator. |
| Secure Element | **Microchip ATECC608** | Reported at I2C address `0xC8` (device does not support A3SA commercial DRM playback). |
| Firmware | `dvb-usb-hdtvmate.fw` | Extracted from official Android APK (`liba3_phy_sony.so`) using `utils/extract_firmware_hdtvmate.c` in `koreapyj/cxd28xx`. |

> **Verification Status (Updated 2026-12-19 — Phase 2 COMPLETE & LIVE-VERIFIED):**
> - **USB Bridge — LIVE VERIFIED:** `ITE IT930x / IT9306` (`REG_READ 0x1222..0x1224 = 01 06 93`, rev `0x01`), bound to `WinUSB.sys` (`ProblemCode = 0`).
> - **Firmware — EXTRACTED & BOOTED:** `firmware/dvb-usb-hdtvmate.fw` (`7013` bytes, `147` valid scatter blocks, SHA-256 `294a1d673a9d6e8b48a6a46c51da727a9f23df5d5ce6eb2495732f19462698fa`) extracted from `HDTV_Player_2.42.xapk` (`com.zva3.mobile.litetvandroid` v2.42, `config.arm64_v8a.apk!/lib/arm64-v8a/liba3_phy_sony.so`). Cold boot `0.0.0.0` → warm boot **`1.12.0.0` (`0x010C0000`)**.
> - **Demodulator — LIVE VERIFIED:** **Sony `CXD2878 / CXD6801 (SiP)`** (`SLV-X 0x6E` regs `0xFB=0x03`, `0xFD=0x96` → **`chip_id = 0x396`**). Note: right after `GPIO2` reset pulse only `0x6E` (`SLV-X`) ACKs; `0x6C` (`SLV-T`) comes alive once `cxd2878_init()` negates `XSRST`.
> - **Tuner — LIVE VERIFIED:** **Sony `ASCOT3I`** (`0x60` behind `SLV-X` repeater, `reg 0x7F = 0xE1`).
> - **I2C NACK Quirk Discovered:** On FW `1.12.0.0`, bare `GENERIC_I2C_RD` returns stale bytes with `result = 0x00` even on NACKing addresses; repeated-start `0xF424` + `wr(reg)` + `rd` properly returns **`result = 0x15`** on NACK.
> - **Cold-boot register snapshot:** `0x4976=0x01`, `0x4977=0x00`, `0x4978=0x00`, `0x4BFB=0x00`, `0xF6A7=0x00`, `0xF103=0x07`, `0x4975=0x00`, `0x4971=0x00`, `0xDA1A=0x00`, `0xD833=0x00`, `0xDA5A=0x00`, `0xDD11=0x0F`, `0xDD0C=0x80`, `0xD8B8=0x00`, `0xD8D4=0x00`, `0xD8E4=0x00`.
> - **Next:** Phase 4A (Linux user-space daemon + udev) and/or Phase 5A (Windows 11 WinUSB user-space HDHomeRun/HTTP tuner service). Full protocol documented in [protocol_spec.md](./protocol_spec.md).

---

## 5. Phase 3 Live RF Verification Results (2026-12-19)

Swept North American VHF/UHF channels RF 2–36 (`ATSC 1.0` + `ATSC 3.0`, 6 MHz):

### Locked ATSC 1.0 Channels (8-VSB)
| RF Ch | Freq (MHz) | RSSI (dBm) | SNR (dB) | Notes |
| :---: | :---: | :---: | :---: | :--- |
| RF16 | 485.0 | -40.1 | 20.8 | Locked |
| RF19 | 503.0 | -38.6 | 17.6 | Locked |
| RF20 | 509.0 | -42.4 | 18.3 | Locked |
| RF21 | 515.0 | -47.0 | 16.3 | Locked |
| **RF31** | **575.0** | **-47.5** | **25.0** | **Captured 10s (`24,272,304` B = `19.42 Mbps`, `129,108/129,108` `0x47`, `0` TEI, `0` CC errors): `15.1 WHRO-HD`, `15.2 World`, `15.3 Kids` (`TSID 0x0BDB`)** |
| RF32 | 581.0 | -50.2 | 21.1 | Locked |
| RF33 | 587.0 | -50.9 | 17.1 | Locked |
| RF35 | 599.0 | -43.2 | 21.6 | Locked |

### Locked ATSC 3.0 Lighthouse (`bsid="8848"`)
| RF Ch | Freq (MHz) | RSSI (dBm) | SNR (dB) | PLP Lock | Notes |
| :---: | :---: | :---: | :---: | :---: | :--- |
| **RF14** | **473.0** | **-58.5** | **4.8–6.1** | `0x1` (PLP 0) | **Captured 10s (`290,368` B, auto-aligned @ `+160`, `1,543` TS pkts, `0` sync miss, `0` TEI): `232` IPv4/UDP pkts, `10` ALP-LMT (`2` PLPs), `LLS 0x02` `SLT` XML, `LLS 0x06` Pearl TV `CDT` XML** |

* **RF14 SLT services:** `10.1 WAVY` (DRM Widevine `edef8ba9-...`), `43.1 WVBT`, `45.1 WNLO-CD`, `33.1 WTVZ`, `43.2 WVBT-CW` (unencrypted — mapped to **PLP 1** in LMT), plus PLP 0 services `33.10 T2`, `33.11 PBTV`, `33.20 GMLOOP`, and `SG-FE00` (`239.255.0.255:8000`).
* **RF14 PLP 1 note:** Demod locks OFDM (`sync=6`) on PLP 1, 2, 3 but `ts=0` at current ~4.8–5.8 dB SNR (re-tested 2026-12-19: `5.8 dB` SNR, PLP 0 locked, PLP 1 `ts=0`). PLP 0 carries rugged signaling/broadband streams; PLP 1 HD video requires higher SNR, e.g., antenna repositioning/amplification.
* **Verified RF14 LMT (`A/330`) multicast→PLP map:** PLP 0 = `239.255.0.255`, `239.2.33.10`, `239.2.33.11`, `239.2.33.20`; PLP 1 = `239.2.10.1`, `239.2.43.1`, `239.2.45.1`, `239.2.33.1`, `239.2.43.2`.
* **ATSC 3.0 PCAP & bridge:** [capture_atsc3_rf14.pcap](./captures/capture_atsc3_rf14.pcap) generated by `atsc3_bridge.py` (`26/26` complete ROUTE/SLS/ESG objects, `9/9` LMT mappings).
* **Stream alignment quirk:** `EP4 IN` flush reads up to 512 bytes (not a multiple of 188), so `ALP-div-TS` streams may start at a non-zero offset (e.g., `+160` or `+32`). `AlpDivTsDecap.feed_raw()` now auto-syncs on 3 consecutive `0x47` markers spaced 188 bytes apart and carries trailing bytes across reads.

---

## 5. Next Steps (Phase 2 Gate)

Before installing WinUSB/Zadig on Windows, loading Linux kernel modules, or sending vendor commands over `EP2 OUT`:
1. Confirm the desired Phase 2 path (user-provided official APK / firmware / USBPcap capture, and/or inspecting the `koreapyj/cxd28xx` reference protocol implementation).
2. Confirm whether to bind `23E2:2B02` to `WinUSB.sys` (for Windows user-space `libusb`/WinUSB access) or attach it to WSL2 Ubuntu via `usbipd-win` (for Linux testing).
3. Record verified bridge ID, I2C addresses, init sequence, tuning commands, and streaming start/stop format in `docs/protocol_spec.md`.
