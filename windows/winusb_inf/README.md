# Windows 11 WinUSB Binding for GTMEDIA HD TV Mate (`23E2:2B02`)

This directory prepares the **Phase 5A** binding of `USB\VID_23E2&PID_2B02` to Microsoft's built-in `WinUSB.sys` driver so user-space Python (`pyusb`/`libusb`) and future Windows services can access the tuner with **Secure Boot enabled**.

## Option 1: Zadig (Recommended — Works Without WDK)

Because Windows 11 x64 requires a signed `.cat` file for custom `.inf` packages (and `Inf2Cat.exe` from the WDK is not currently installed on this host), **Zadig** is the fastest path:

1. Install Zadig (or run `bind_winusb.ps1`):
   ```powershell
   winget install --id akeo.ie.Zadig --source winget
   ```
2. Launch Zadig (accept the UAC prompt).
3. Select **Options → List All Devices**.
4. Choose **`HDTV Mate`** — double-check the USB ID reads **`23E2 2B02`**.
5. Ensure the target driver is **`WinUSB`** (v6.1.x.x).
6. Click **Install Driver** (or **Replace Driver**).
7. Verify in PowerShell:
   ```powershell
   Get-PnpDevice -InstanceId "USB\VID_23E2&PID_2B02\*" | Select-Object Status, Class, FriendlyName
   .\.venv\Scripts\python.exe tools\poc_tuner.py --probe
   ```

To revert later: open Device Manager → find `HDTV Mate` under `Universal Serial Bus devices` → **Uninstall device** (check *"Attempt to remove the driver for this device"*).

## Option 2: WDK Signed Catalog + `pnputil` (For Distribution / Packaging)

Once WDK (`Inf2Cat.exe`) is installed alongside Windows SDK:
1. Build the catalog for `gtmedia_hdtv_mate_winusb.inf`:
   ```powershell
   Inf2Cat /driver:.\windows\winusb_inf /os:10_X64,10_ARM64
   ```
2. Sign `gtmedia_hdtv_mate_winusb.cat` with `signtool.exe` (test cert with Test Signing enabled, or EV/Attestation cert for production).
3. Install in an elevated PowerShell:
   ```powershell
   pnputil /add-driver .\windows\winusb_inf\gtmedia_hdtv_mate_winusb.inf /install
   ```
