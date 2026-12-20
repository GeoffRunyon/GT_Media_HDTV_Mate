# Phase 5B: Windows Kernel-Mode BDA `.sys` Driver Scaffold (Not Yet Built)

This folder is the **design and starter scaffold** for a native Windows **Broadcast Driver Architecture (BDA) / AVStream** kernel driver targeting the GTMEDIA HD TV Mate (`USB\VID_23E2&PID_2B02`).

> **Why this is a scaffold (not built or installed yet):**
> - None of the installed Windows SDKs (`10.0.22621.0`, `10.0.26100.0`, `10.0.28000.0`) include the **WDK kernel headers (`km\`)** (`wdm.h`, `ks.h`, `bdamedia.h`, `bdatypes.h`).
> - Installing an unsigned/test-signed kernel `.sys` driver requires enabling **Test Signing** (`bcdedit /set testsigning on`) and turning **Secure Boot OFF** (or EV/WHQL signing via Microsoft Partner Center).
> - For everyday use **with Secure Boot ON**, keep using our working user-mode stack:
>   - `windows\directshow_capture\` (DirectShow virtual capture device for VLC DirectShow / OBS / FFmpeg)
>   - `windows\winusb_service\` (HDHomeRun HTTP + UDP `65001` server for Plex / Jellyfin / NextPVR / Channels DVR)

## What BDA Unlocks
- **VLC → Media → Open Capture Device → TV - digital → ATSC**
- **DVBViewer**, **MediaPortal**, **Windows Media Center** (legacy), native BDA channel scanning

## Recommended Architecture (Split Kernel Stub + Existing User-Mode Tuner)
Rather than re-implementing the entire IT930x firmware loader, Sony CXD2878 I2C sequences, and ASCOT3I RF logic in ring-0 C, use the cleanest reliable BDA architecture:
1. **Virtual/Root-Enumerated AVStream BDA Filter (`gtmedia_bda.sys`):**
   - Exposes `KSFILTER_DESCRIPTOR` for **BDA ATSC Network Provider → Tuner (`KSCATEGORY_BDA_NETWORK_TUNER`) → Receiver Capture (`KSCATEGORY_BDA_RECEIVER_COMPONENT`)**.
   - Implements `IBDA_Topology`, `IBDA_FrequencyFilter` (RF frequency in kHz), `IBDA_SignalStatistics` (locked/strength/quality), `IBDA_DigitalDemodulator` (`BDA_MOD_8VSB`), and `IBDA_PinControl`.
   - Forwards tune/status commands and pulls 188-byte MPEG-TS packets over an inverted-call IOCTL channel to our existing Python/WinUSB daemon (`tuner_daemon.py` / `poc_tuner.py`).
2. **No kernel USB firmware/I2C bugs:** Keeps USB recovery, firmware loading, and `ATECC608` read-only safety entirely in user mode.

## Steps to Build & Test (Requires Separate Dev Setup)
1. Install **Visual Studio Build Tools + Windows Driver Kit (WDK)** matching Windows 11 SDK `10.0.26100.0`.
2. Implement the AVStream dispatch callbacks listed in `gtmedia_bda.h` inside a WDK `KMDF/AVStream` `.vcxproj`.
3. Create a test-signing cert (`makecert` / `New-SelfSignedCertificate`), sign `gtmedia_bda.sys` + `.cat`, disable Secure Boot, enable `bcdedit /set testsigning on`, reboot, and install via `pnputil /add-driver gtmedia_bda.inf /install`.
4. Verify in GraphStudioNext (`KSCATEGORY_BDA_NETWORK_TUNER` + `KSCATEGORY_BDA_RECEIVER_COMPONENT`) and VLC *TV - digital*.
