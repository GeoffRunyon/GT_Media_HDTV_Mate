# Agent Runbook: GTMEDIA HD TV Mate — USB Exploration & ATSC 3.0 Driver Development

## 1. Mission & Scope
**Target Device:** GTMEDIA HD TV Mate (USB ATSC 3.0 / ATSC 1.0 Television Tuner)  
**Target Platforms:** Windows 11 (x64/ARM64) and Linux (Kernel 6.x+)  
**Primary Objective:** Systematically explore the attached USB hardware, reverse-engineer its communication protocol and chipset, build a working user-space proof-of-concept (PoC), and develop usable drivers/daemons for full ATSC 3.0 (and ATSC 1.0) television tuning.

### Key Technical Realities (ATSC 3.0)
* **Transport Layer:** Unlike ATSC 1.0 (which outputs MPEG-TS), ATSC 3.0 outputs **ALP (ATSC Link-Layer Protocol)** packets encapsulating IPv4/UDP streams carrying **ROUTE/DASH** or **MMTP** media.
* **DRM / A3SA:** Unencrypted ATSC 3.0 broadcasts can be tuned, demuxed, and played directly. Encrypted (DRM/A3SA) channels require certified decryption keys and a trusted media path; this project focuses on hardware control, full RF/PLP tuning, and raw ALP/IP/TS stream delivery.

---

## 2. Agent Operating Rules & Safety Guardrails
When executing this plan in VS Code, follow these rules strictly:
1. **Non-Destructive First:** Never write to unknown EEPROM/Flash addresses or send unverified vendor control transfers that could brick the USB bridge firmware.
2. **User Confirmation Required:** Pause and ask the user before:
   * Installing/replacing Windows USB drivers (e.g., via Zadig or `pnputil`).
   * Modifying Windows Boot Configuration Data (e.g., enabling Test Signing).
   * Loading custom Linux kernel modules (`insmod`/`modprobe`).
3. **Document Everything:** Maintain a living `docs/hardware_profile.md` file recording every VID/PID, descriptor, I2C address, register map, and packet capture finding.
4. **Iterative Verification:** Do not advance to kernel driver code until the user-space `libusb` prototype can reliably lock onto a broadcast signal and stream data.

---

## 3. Recommended Workspace Structure
Create and maintain the following directory layout in the workspace:

```text
gtmedia-hdtv-mate-driver/
├── docs/
│   ├── hardware_profile.md      # VID/PID, descriptors, chipset IDs
│   ├── protocol_spec.md         # Control transfers, I2C tunneling, tuning sequences
│   └── captures/                # .pcapng / usbmon logs
├── tools/
│   ├── probe_usb.py             # Phase 1 & 2 descriptor & endpoint dumper
│   └── poc_tuner.py             # Phase 3 libusb prototype (tune + dump ALP/TS)
├── linux/
│   ├── userspace_daemon/        # Phase 4A: libusb -> HTTP/HDHomeRun/IPTV bridge
│   └── kernel_module/           # Phase 4B: dvb-usb-v2 / V4L2 kernel driver
└── windows/
    ├── winusb_inf/              # Phase 5A: WinUSB .inf + user-space service
    └── bda_driver/              # Phase 5B: WDK KMDF/AVStream BDA minidriver
```

---

## 4. Phased Execution Plan

### Phase 1: Hardware Discovery & USB Enumeration
**Goal:** Identify the device's USB Vendor ID (VID), Product ID (PID), USB speed, interfaces, endpoints, and any existing OS driver bindings.

#### Step 1.1: Enumerate on Linux (if on Linux/WSL2 with usbipd)
Run the following commands and log the output to `docs/hardware_profile.md`:
```bash
lsusb
# Replace XXXX:YYYY with the discovered VID:PID
lsusb -v -d XXXX:YYYY > docs/lsusb_dump.txt
dmesg | grep -iE "usb|dvb|atsc|gtmedia" | tail -n 50
```

#### Step 1.2: Enumerate on Windows 11 (PowerShell)
```powershell
Get-PnpDevice -Class USB | Select-Object Status, FriendlyName, InstanceId | Format-Table -AutoSize
# Inspect detailed hardware IDs for the GTMEDIA device
Get-PnpDeviceProperty -InstanceId "<DEVICE_INSTANCE_ID>" | Format-Table -AutoSize
```

#### Step 1.3: Analyze Descriptors
Inspect `docs/lsusb_dump.txt` (or write `tools/probe_usb.py` using `pyusb`) to answer:
* What is the **VID:PID**? Does it match a known USB bridge (e.g., Cypress FX2/FX3, Realtek, ITE, Empia, Sony, or a custom microcontroller)?
* Does it enumerate as a **Vendor-Specific** class (`bInterfaceClass = 0xFF`) or a standard class (e.g., Bulk/Isochronous streaming)?
* What are the **Endpoints**? (e.g., `EP0` Control, `EP1 OUT` Bulk commands, `EP2 IN` Bulk responses, `EP6 IN` / `EP81 IN` Bulk or Isochronous stream data).

---

### Phase 2: Protocol Reverse Engineering & Chipset Identification
**Goal:** Determine how the host initializes the tuner, uploads firmware (if required), talks to the demodulator/tuner ICs (typically over I2C tunneled through USB), and starts/stops the RF data stream.

#### Step 2.1: Traffic Capture (Dynamic Analysis)
If the device works with an official Android app (e.g., *HDTV Player*) or Windows software:
* **On Windows:** Use **Wireshark + USBPcap** to capture USB traffic during plug-in, channel scan, and tuning.
* **On Linux:** Use `usbmon` (`sudo modprobe usbmon`) with Wireshark.
* **On Android (via USB passthrough / VM / rooted phone):** Capture USB packets or logcat output while tuning a known ATSC 1.0 and ATSC 3.0 channel.

#### Step 2.2: Official App / Firmware Analysis (Static Analysis)
If the user provides the official Android APK or Windows binary:
* Use `jadx` / `apktool` to inspect Java/Kotlin classes and native `.so` libraries (e.g., `libdvb`, `libatsc3`, `libusb`).
* Search for:
  * Firmware binary blobs (`.fw`, `.bin`) or byte arrays.
  * USB `controlTransfer` and `bulkTransfer` wrappers.
  * I2C read/write opcodes and known ATSC 3.0 demodulator strings (e.g., Sony `CXD2880`/`CXD2878`, LG `LG3307`, MaxLinear, Silicon Labs, or AltoBeam).

#### Step 2.3: Document the Protocol
Create `docs/protocol_spec.md` detailing:
1. **Initialization Sequence:** Power-on, GPIO toggles, firmware download (if any).
2. **I2C Tunneling Format:** How USB control/bulk packets map to I2C device addresses and register reads/writes.
3. **Tuning Sequence:** Setting center frequency (kHz/Hz), bandwidth (6 MHz), modulation (ATSC 1.0 8-VSB vs. ATSC 3.0 OFDM), and PLP (Physical Layer Pipe) IDs.
4. **Streaming Control:** Commands to start/stop the Bulk/Isochronous stream and read lock/SNR/RSSI status.

---

### Phase 3: Cross-Platform User-Space Proof of Concept (`libusb`)
**Goal:** Achieve RF lock and capture a valid ATSC 1.0 MPEG-TS or ATSC 3.0 ALP stream in user space without writing a kernel driver yet.

#### Step 3.1: Build `tools/poc_tuner.py` (or C/Rust with `libusb-1.0`)
Implement a minimal CLI tool:
1. Open the device by VID:PID and claim the vendor interface.
2. Execute the Phase 2 initialization sequence.
3. Tune to a local known-good **ATSC 1.0** frequency first (easier to verify via `0x47` MPEG-TS sync bytes).
4. Poll demodulator status registers until `LOCK == 1` and print SNR/RSSI.
5. Read from the streaming IN endpoint and save 10 seconds of data to `capture_atsc1.ts`.
6. Verify playback in VLC or `ffprobe capture_atsc1.ts`.

#### Step 3.2: Extend to ATSC 3.0
1. Switch the demodulator to ATSC 3.0 mode and tune to a local ATSC 3.0 lighthouse frequency.
2. Select active PLP(s) (starting with PLP 0 / LLS).
3. Capture raw ALP packets to `capture_atsc3.alp`.
4. Write a lightweight ALP parser (or pipe into an open-source ATSC 3.0 stack like `libatsc3`) to extract IPv4/UDP packets, verify LLS (Low-Level Signaling) XML tables, and demux ROUTE/DASH or MMTP streams.

---

### Phase 4: Linux Driver Development
**Goal:** Make the tuner usable by standard Linux media applications (VLC, TVHeadend, Kodi, `dvbv5`).

#### Path 4A: User-Space Bridge Daemon (Recommended First Milestone)
Because the Linux DVBv5 kernel API has limited native support for ATSC 3.0 ALP/PLP/IP streams, build a fast user-space daemon (`linux/userspace_daemon/`) in C/Rust/Go:
* Uses `libusb-1.0` with asynchronous transfers for zero-drop streaming.
* Includes udev rules (`/etc/udev/rules.d/99-gtmedia-hdtv-mate.rules`) for non-root access.
* Exposes an **HDHomeRun-compatible HTTP/UPnP API** or **M3U8/IPTV endpoint**, allowing immediate use with Plex, Jellyfin, Kodi, TVHeadend, and VLC.

#### Path 4B: Native Linux Kernel Driver (`dvb-usb-v2`)
Once the protocol is 100% stable:
* Scaffold an out-of-tree kernel module (`linux/kernel_module/`) using `drivers/media/usb/dvb-usb-v2/`.
* Register an `i2c_adapter` for the USB-to-I2C bridge.
* Bind to existing in-kernel frontend/tuner drivers if the chipset is already supported, or implement a custom `dvb_frontend_ops` driver.
* Provide a `Makefile` and DKMS configuration for clean installation across kernel updates.

---

### Phase 5: Windows 11 Driver Development
**Goal:** Make the tuner usable on Windows 11 without requiring disabling Secure Boot for everyday use.

#### Path 5A: WinUSB + User-Space Tuner Service (Recommended First Milestone)
* **Driver Binding:** Create a WCID / WinUSB `.inf` package (`windows/winusb_inf/`) so Windows 11 binds the device to Microsoft's built-in, signed `WinUSB.sys` driver (can be tested immediately via Zadig).
* **Service:** Port the cross-platform `libusb` / `WinUSB` daemon to a Windows Service (`windows/winusb_service/`) that exposes the tuner via HTTP/HDHomeRun emulation or a local ATSC 3.0 player backend.
* **Advantage:** Works cleanly on Windows 11 with Secure Boot enabled and requires no kernel-mode driver signing (EV certificate / WHQL).

#### Path 5B: Native Windows 11 BDA Kernel Driver (Advanced)
If native integration with legacy Windows BDA (Broadcast Driver Architecture) apps is required:
* Set up the **Windows Driver Kit (WDK)** in Visual Studio / VS Code.
* Scaffold a **KMDF / AVStream BDA Minidriver** (`windows/bda_driver/`).
* Implement the BDA Tuner Filter and Capture Filter topology.
* *Note:* Testing requires enabling Test Signing (`bcdedit /set testsigning on`) and creating a self-signed test certificate. Production distribution requires Microsoft Attestation / WHQL signing.

---

## 5. Agent Progress Checklist
Update this checklist as milestones are completed:

- [x] **Phase 1:** VID/PID identified and USB descriptors dumped to `docs/hardware_profile.md`.
- [x] **Phase 2:** USB bridge, tuner, and ATSC 3.0 demodulator ICs identified *(live-verified: IT930x/IT9306 FW `1.12.0.0`, Sony CXD2878/CXD6801 `0x396`, Sony ASCOT3I `0x7F=0xE1`)*.
- [x] **Phase 2:** Init, I2C, tuning, and streaming commands documented in `docs/protocol_spec.md` *(init & I2C live-verified; RF tune & streaming pending Phase 3 antenna test)*.
- [x] **Phase 3:** `tools/poc_tuner.py` locks onto ATSC 1.0 and captures valid MPEG-TS *(RF 31 / 575 MHz, `25.0 dB` SNR, `19.42 Mbps`, `0` TEI/`0` CC errors, `WHRO-HD` TVCT decoded; VLC/ffprobe not installed locally)*.
- [x] **Phase 3:** `tools/poc_tuner.py` locks onto ATSC 3.0 and extracts valid ALP/IP/LLS data *(RF 14 / 473 MHz, PLP 0, `0` sync miss/`0` TEI, `232` IPv4/UDP pkts, `LMT`, `SLT` XML `bsid=8848`, Pearl TV `CDT` XML; PLP 1 video needs >5 dB SNR)*.
- [x] **Phase 4A:** Linux user-space daemon + udev rules ready *(shared `tuner_daemon.py` live-verified over WinUSB on Windows 11; Linux `99-gtmedia-hdtv-mate.rules`, `systemd` unit, and `install.sh` created, untested on live Linux host)*.
- [ ] **Phase 4B:** Linux `dvb-usb-v2` kernel module (optional/stretch).
- [x] **Phase 5A:** Windows 11 WinUSB `.inf` + user-space tuner service working *(WinUSB bound with Secure Boot enabled, `start_daemon.ps1` / `register_task.ps1` + 52-channel `lineup.json` live-verified)*.
- [ ] **Phase 5B:** Windows 11 BDA minidriver (optional/stretch).

---

## 6. Immediate First Prompt for the Agent
> **Agent Action:** Begin at **Phase 1**. Detect the current OS in the VS Code terminal, check if the GTMEDIA HD TV Mate is attached, and run the appropriate enumeration commands to populate `docs/hardware_profile.md`. Ask the user to plug in the device if it is not yet detected.