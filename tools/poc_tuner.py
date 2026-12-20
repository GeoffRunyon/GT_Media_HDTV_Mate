#!/usr/bin/env python3
"""Cross-platform user-space PoC tuner for GTMEDIA / Zenview HD TV Mate (23E2:2B02).

Hardware architecture (from koreapyj/cxd28xx reference + Phase 1 USB capture):
  - USB Bridge : ITE IT930x (EP2 OUT=0x02, EP1 IN=0x81, EP4 IN=0x84)
  - Demodulator: Sony CXD2878 / CXD6801 / CXD6802 (I2C bus 3, SLV-T=0x6C)
  - Tuner      : Sony ASCOT3 / FREIA internal tuner (I2C 0x60 behind SLV-X repeater)
  - ATSC 3.0   : ALP-div-TS (188-byte TS wrapper with 3-byte header) -> A/330 ALP

Safety:
  - `--probe` is strictly read-only (only opens device, checks strings, and sends
    IT930X_CMD_QUERYINFO 0x0022). It never writes GPIOs, registers, or firmware.
  - Firmware upload only runs if `--fw <path>` is explicitly supplied and the
    bridge reports cold boot (fw_version == 0). All blocks are validated first.
  - Never writes to unknown EEPROM/Flash or the reported ATECC608 (0x64 / 0xC8).

Examples:
  python tools/poc_tuner.py --self-test
  python tools/poc_tuner.py --probe
  python tools/poc_tuner.py --init --fw path/to/dvb-usb-hdtvmate.fw --i2c-scan
  python tools/poc_tuner.py --mode atsc1 --freq 503000000 --duration 10 --out capture_atsc1.ts
  python tools/poc_tuner.py --mode atsc3 --freq 599000000 --plp 0 --duration 10 --out capture_atsc3.ts
  python tools/poc_tuner.py --parse-alp capture_atsc3.ts
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import gzip
import socket
import struct
import sys
import time
from typing import Optional

# ---------------------------------------------------------------------------
# USB & IT930x constants
# ---------------------------------------------------------------------------

DEFAULT_VID = 0x23E2
DEFAULT_PID = 0x2B02

EP_CMD_IN = 0x81
EP_CMD_OUT = 0x02
EP_TS_IN = 0x84

CMD_REG_READ = 0x0000
CMD_REG_WRITE = 0x0001
CMD_QUERYINFO = 0x0022
CMD_BOOT = 0x0023
CMD_FW_SCATTER_WRITE = 0x0029
CMD_GENERIC_I2C_RD = 0x002A
CMD_GENERIC_I2C_WR = 0x002B

CMD_MAX_PKT = 512
CMD_MAX_PAYLOAD = 250
CMD_TIMEOUT_MS = 1000
I2C_SHORT_MAX = 40
I2C_STAGE_CHUNK = 40

TS_PKT_SIZE = 188
URB_BUF_SIZE = TS_PKT_SIZE * 348  # 65424 bytes (matches it930x.c)

# IT930x bridge registers
REG_I2C_TRIG = 0x4900
REG_I2C_BUS0_FE0 = 0x4971
REG_I2C_ADDR_FE0 = 0x4975
REG_CLK_DISABLE = 0x4976
REG_EXT_CLK_RESET = 0x4977
REG_TS_CLK_CFG = 0x4978
REG_PLL_RESET = 0x4BFB
REG_TS_OUT_CFG0 = 0xD830
REG_TS_OUT_CFG1 = 0xD831
REG_TS_OUT_CFG2 = 0xD832
REG_TS_OUT_EN = 0xD833
REG_TS_SYNC_BYPASS = 0xDA1A
REG_TS_FAIL_IGNORE = 0xDA5A
REG_I2C_READ_BUF = 0xF000
REG_I2C_WRITE_BUF = 0xF001
REG_I2C_BUS1_SPEED = 0xF103
REG_I2C_BUS_CTRL = 0xF424
REG_I2C_BUS0_SPEED = 0xF6A7

# GPIO table (1-indexed -> (en, on, val)) from it930x.c
IT930X_GPIOS: dict[int, tuple[int, int, int]] = {
    1: (0xD8B0, 0xD8B1, 0xD8AF),
    2: (0xD8B8, 0xD8B9, 0xD8B7),   # HDTV Mate demod reset (active-low pulse)
    3: (0xD8B4, 0xD8B5, 0xD8B3),
    4: (0xD8C0, 0xD8C1, 0xD8BF),
    5: (0xD8BC, 0xD8BD, 0xD8BB),
    6: (0xD8C8, 0xD8C9, 0xD8C7),
    7: (0xD8C4, 0xD8C5, 0xD8C3),
    8: (0xD8D0, 0xD8D1, 0xD8CF),
    9: (0xD8CC, 0xD8CD, 0xD8CB),
    10: (0xD8D8, 0xD8D9, 0xD8D7),
    11: (0xD8D4, 0xD8D5, 0xD8D3),  # HDTV Mate I2C bus enable (set HIGH)
    12: (0xD8E0, 0xD8E1, 0xD8DF),
    13: (0xD8DC, 0xD8DD, 0xD8DB),
    14: (0xD8E4, 0xD8E5, 0xD8E3),  # HDTV Mate power rail (set HIGH)
    15: (0xD8E8, 0xD8E9, 0xD8E7),
    16: (0xD8EC, 0xD8ED, 0xD8EB),
}

# HDTV Mate board parameters (it930x.c lines 2710-2724)
BOARD_I2C_BUS = 3
BOARD_TS_PORT = 0
BOARD_DEMOD_SLVT = 0x6C
BOARD_TUNER_ADDR = 0x60
BOARD_GPIO_RESET = 2
BOARD_GPIO_I2C_EN = 11
BOARD_GPIO_ALWAYS_HI = 14
BOARD_I2C_NOTIFY = 0x38

# ---------------------------------------------------------------------------
# Sony CXD2878 / ASCOT3 constants
# ---------------------------------------------------------------------------

CHIP_ID_NAMES = {
    0x090: "CXD2856 / CXD6800 (SiP)",
    0x091: "CXD2857",
    0x396: "CXD2878 / CXD6801 (SiP)",
    0x297: "CXD2879",
    0x197: "CXD6802 (SiP)",
    0x19C: "CXD6822 (SiP2)",
    0x39A: "CXD2878A / CXD6821 (SiP2)",
}

DEMOD_XTAL_24MHZ = 1       # SONY_DEMOD_XTAL_24000KHz
ASCOT3_XTAL_24MHZ = 2      # SONY_ASCOT3_XTAL_24000KHz

SYS_UNKNOWN = "unknown"
SYS_ATSC1 = "atsc1"
SYS_ATSC3 = "atsc3"

ASCOT3_ID_UNKNOWN = 0
ASCOT3_ID_2871 = 2
ASCOT3_ID_2872 = 3
ASCOT3_ID_2871A = 4
ASCOT3_ID_2875 = 5

AUTO = 0xFF
OFFSET = lambda ofs: ofs & 0x1F  # noqa: E731

# ASCOT3I adjustment entries: (OUTLMT, RF_GAIN, IF_BPF_GC, RFOVLD_VL, RFOVLD_VH,
# RFOVLD_U, IFOVLD_VL, IFOVLD_VH, IFOVLD_U, IF_BPF_F0, BW, FIF_OFFSET, BW_OFFSET, IS_LOWERLOCAL)
ASCOT3_PARAMS = {
    ("atsc1", 6): (0x00, AUTO, 0x08, 0x0B, 0x0B, 0x0B, 0x03, 0x03, 0x03, 0x00, 0x00, OFFSET(-6), OFFSET(-3), 0x00),
    ("atsc3", 6): (0x00, AUTO, 0x08, 0x0B, 0x0B, 0x0B, 0x02, 0x02, 0x02, 0x00, 0x00, OFFSET(-8), OFFSET(-3), 0x00),
    ("atsc3", 7): (0x00, AUTO, 0x08, 0x0B, 0x0B, 0x0B, 0x02, 0x02, 0x02, 0x00, 0x01, OFFSET(-6), OFFSET(-5), 0x00),
    ("atsc3", 8): (0x00, AUTO, 0x08, 0x0B, 0x0B, 0x0B, 0x02, 0x02, 0x02, 0x00, 0x02, OFFSET(-4), OFFSET(-6), 0x00),
}

LOG2_LOOKUP = (
    0, 4, 9, 13, 17, 21, 25, 29,
    32, 36, 39, 43, 46, 49, 52, 55,
    58, 61, 64, 67, 70, 73, 75, 78,
    81, 83, 86, 88, 91, 93, 95, 98,
)


def make_iffreq_config(iffreq_mhz: float) -> int:
    return int((iffreq_mhz / 48.0) * 16777216.0 + 0.5)


def make_atsc_iffreq_config(iffreq_mhz: float) -> int:
    return int((iffreq_mhz / 24.0) * 4294967296.0 + 0.5)


def sony_math_log2(x: int) -> int:
    if x <= 0:
        return 0
    xval = x
    count = x.bit_length() - 1
    res = count * 100
    if count > 0:
        if count <= 5:
            index = (xval << (5 - count)) & 0x1F
        else:
            index = (xval >> (count - 5)) & 0x1F
        res += LOG2_LOOKUP[index]
    return res


def sony_math_log10(x: int) -> int:
    return (100 * sony_math_log2(x) + 166) // 332


# ---------------------------------------------------------------------------
# Pure IT930x framing & firmware parsing helpers (unit-testable offline)
# ---------------------------------------------------------------------------

def it930x_checksum(buf: bytes) -> int:
    """Ones-complement of 16-bit big-endian word sum (matches it930x.c)."""
    total = 0
    limit = len(buf) - 1
    for i in range(0, limit, 2):
        total += (buf[i] << 8) | buf[i + 1]
    if len(buf) & 1:
        total += buf[-1] << 8
    return (~total) & 0xFFFF


def build_it930x_cmd_frame(cmd: int, seq: int, payload: bytes = b"") -> bytes:
    if len(payload) > CMD_MAX_PAYLOAD:
        raise ValueError(f"Payload too large: {len(payload)} > {CMD_MAX_PAYLOAD}")
    body = struct.pack(">HB", cmd, seq & 0xFF) + payload
    csum = it930x_checksum(body)
    frame_len = len(body) + 2
    return bytes([frame_len]) + body + struct.pack(">H", csum)


def parse_it930x_rx_frame(rx: bytes, expected_rx_len: int = 0) -> bytes:
    if len(rx) < 5:
        raise IOError(f"IT930x response too short: {len(rx)} bytes ({rx.hex()})")
    rx_csum = struct.unpack_from(">H", rx, len(rx) - 2)[0]
    calc_csum = it930x_checksum(rx[1:-2])
    if rx_csum != calc_csum:
        raise IOError(
            f"IT930x checksum mismatch: got 0x{rx_csum:04X}, expected 0x{calc_csum:04X} ({rx.hex()})"
        )
    result = rx[2]
    if result != 0:
        raise IOError(f"IT930x command failed: result=0x{result:02X} ({rx.hex()})")
    payload = rx[3:-2]
    if expected_rx_len and len(payload) < expected_rx_len:
        raise IOError(
            f"IT930x response payload short: got {len(payload)}, expected {expected_rx_len}"
        )
    return payload[:expected_rx_len] if expected_rx_len else payload


def parse_firmware_blocks(fw: bytes) -> list[bytes]:
    """Validate and split IT930x scatter firmware blob into command payloads."""
    blocks: list[bytes] = []
    i = 0
    total = len(fw)
    while i < total:
        if i + 7 > total:
            raise ValueError(f"Truncated firmware block header at offset {i}")
        if fw[i] != 0x03:
            raise ValueError(f"Invalid firmware block marker 0x{fw[i]:02X} at offset {i}")
        seg_cnt = fw[i + 3]
        hdr_len = 4 + seg_cnt * 3
        if i + hdr_len > total:
            raise ValueError(f"Truncated firmware segment table at offset {i}")
        data_len = sum(fw[i + 6 + j * 3] for j in range(seg_cnt))
        if data_len == 0:
            i += hdr_len
            continue
        payload_len = hdr_len + data_len
        if i + payload_len > total:
            raise ValueError(f"Truncated firmware data at offset {i}")
        if payload_len > CMD_MAX_PAYLOAD:
            raise ValueError(f"Firmware block too large ({payload_len} > {CMD_MAX_PAYLOAD}) at offset {i}")
        blocks.append(fw[i : i + payload_len])
        i += payload_len
    return blocks


# ---------------------------------------------------------------------------
# USB / PyUSB backend loader (Windows libusb-package + Linux system libusb)
# ---------------------------------------------------------------------------

def _import_pyusb():
    try:
        import usb.core
        import usb.util
        import usb.backend.libusb1
    except ImportError as exc:
        raise SystemExit(
            "Missing PyUSB. Install dependencies with:\n"
            "  python -m venv .venv && .venv/Scripts/pip install pyusb libusb-package\n"
            f"Original error: {exc}"
        ) from exc

    backend = None
    try:
        import libusb_package
        backend = libusb_package.get_libusb1_backend()
    except ImportError:
        backend = usb.backend.libusb1.get_backend()
    except Exception:
        backend = usb.backend.libusb1.get_backend()

    return usb.core, usb.util, backend


def open_usb_device(vid: int, pid: int):
    usb_core, usb_util, backend = _import_pyusb()
    if backend is None:
        raise SystemExit(
            "No libusb-1.0 backend found. On Windows install `libusb-package` in .venv; "
            "on Linux install `libusb-1.0-0`."
        )
    dev = usb_core.find(idVendor=vid, idProduct=pid, backend=backend)
    if dev is None:
        raise SystemExit(
            f"USB device {vid:04X}:{pid:04X} not found. "
            "Check connection and driver binding (WinUSB on Windows / udev rule on Linux)."
        )

    # Detach kernel driver on Linux if attached (e.g. dvb-usb / it930x)
    if sys.platform != "win32":
        try:
            if dev.is_kernel_driver_active(0):
                dev.detach_kernel_driver(0)
        except Exception:
            pass

    try:
        dev.set_configuration()
    except usb_core.USBError as exc:
        if sys.platform == "win32" and getattr(exc, "errno", None) in (13, 19):
            raise SystemExit(
                f"Cannot configure {vid:04X}:{pid:04X}: {exc}\n"
                "Bind 23E2:2B02 to WinUSB.sys first (see windows/winusb_inf/README.md)."
            ) from exc
        # Some WinUSB setups succeed even if set_configuration throws NotImplemented
        pass

    try:
        usb_util.claim_interface(dev, 0)
    except usb_core.USBError as exc:
        raise SystemExit(
            f"Failed to claim interface 0 on {vid:04X}:{pid:04X}: {exc}\n"
            "On Windows 11, verify 23E2:2B02 is bound to WinUSB.sys (not unbound / Problem 28)."
        ) from exc

    return dev, usb_core, usb_util


def safe_usb_string(usb_util, dev, idx: int) -> str:
    if not idx:
        return ""
    try:
        return usb_util.get_string(dev, idx) or ""
    except Exception as exc:
        return f"<unreadable: {exc}>"


# ---------------------------------------------------------------------------
# IT930x USB Bridge Client
# ---------------------------------------------------------------------------

class IT930xBridge:
    def __init__(self, dev, usb_core, usb_util):
        self.dev = dev
        self.usb_core = usb_core
        self.usb_util = usb_util
        self.seq = 0
        self.fw_version = 0

    def close(self) -> None:
        try:
            self.usb_util.release_interface(self.dev, 0)
        except Exception:
            pass
        try:
            self.usb_util.dispose_resources(self.dev)
        except Exception:
            pass

    def cmd_sync(self, cmd: int, tx_payload: bytes = b"", rx_len: int = 0, timeout_ms: int = CMD_TIMEOUT_MS) -> bytes:
        frame = build_it930x_cmd_frame(cmd, self.seq, tx_payload)
        self.seq = (self.seq + 1) & 0xFF
        self.dev.write(EP_CMD_OUT, frame, timeout=timeout_ms)
        rx = bytes(self.dev.read(EP_CMD_IN, CMD_MAX_PKT, timeout=timeout_ms))
        return parse_it930x_rx_frame(rx, expected_rx_len=rx_len)

    def query_fw_version(self) -> int:
        rx = self.cmd_sync(CMD_QUERYINFO, b"\x01", rx_len=4)
        self.fw_version = struct.unpack(">I", rx)[0]
        return self.fw_version

    @staticmethod
    def fmt_fw_version(ver: int) -> str:
        return f"{(ver >> 24) & 0xFF}.{(ver >> 16) & 0xFF}.{(ver >> 8) & 0xFF}.{ver & 0xFF}"

    def read_regs(self, reg: int, length: int) -> bytes:
        if length > CMD_MAX_PAYLOAD:
            raise ValueError("reg read len > 250")
        payload = struct.pack(">BBI", length, 2, reg)
        return self.cmd_sync(CMD_REG_READ, payload, rx_len=length)

    def write_regs(self, reg: int, data: bytes) -> None:
        if len(data) > CMD_MAX_PAYLOAD:
            raise ValueError("reg write len > 250")
        payload = struct.pack(">BBI", len(data), 2, reg) + data
        self.cmd_sync(CMD_REG_WRITE, payload)

    def read_reg(self, reg: int) -> int:
        return self.read_regs(reg, 1)[0]

    def write_reg(self, reg: int, val: int) -> None:
        self.write_regs(reg, bytes([val & 0xFF]))

    def patch_reg_bit(self, reg: int, val: int, mask: int) -> None:
        cur = self.read_reg(reg)
        nxt = (cur & ~mask) | (val & mask)
        if nxt != cur:
            self.write_reg(reg, nxt)

    def gpio_set(self, gpio: int, high: bool) -> None:
        en_reg, on_reg, val_reg = IT930X_GPIOS[gpio]
        self.write_reg(en_reg, 0x01)
        self.write_reg(on_reg, 0x01)
        self.write_reg(val_reg, 0x01 if high else 0x00)

    def gpio_pulse(self, gpio: int) -> None:
        en_reg, on_reg, val_reg = IT930X_GPIOS[gpio]
        self.write_reg(val_reg, 0x01)
        self.write_reg(en_reg, 0x01)
        self.write_reg(on_reg, 0x01)
        self.write_reg(val_reg, 0x00)
        self.write_reg(val_reg, 0x01)

    def load_firmware(self, fw_path: str) -> None:
        with open(fw_path, "rb") as f:
            fw_bytes = f.read()
        blocks = parse_firmware_blocks(fw_bytes)
        print(f"[IT930x] Loading {len(blocks)} firmware blocks from {fw_path} ({len(fw_bytes)} bytes)...")
        for blk in blocks:
            self.cmd_sync(CMD_FW_SCATTER_WRITE, blk)
        self.cmd_sync(CMD_BOOT)

    def stage_pre_init(self) -> None:
        self.write_reg(0xDA05, 0x01)
        self.gpio_pulse(BOARD_GPIO_RESET)
        self.gpio_set(BOARD_GPIO_ALWAYS_HI, True)
        self.write_reg(REG_CLK_DISABLE, 0x00)
        self.write_reg(REG_PLL_RESET, 0x00)
        self.write_reg(REG_TS_CLK_CFG, 0x00)
        self.write_reg(REG_EXT_CLK_RESET, 0x00)
        self.write_reg(REG_I2C_BUS0_SPEED, 0x07)
        self.write_reg(REG_I2C_BUS1_SPEED, 0x07)
        self.write_reg(REG_TS_SYNC_BYPASS, 0x00)

    def stage_fw_ready(self, fw_path: Optional[str]) -> int:
        ver = self.query_fw_version()
        if ver:
            print(f"[IT930x] Warm boot, firmware version: {self.fmt_fw_version(ver)} (0x{ver:08X})")
            return ver
        if not fw_path:
            raise SystemExit(
                "[IT930x] Device is in cold boot (fw_version = 0.0.0.0).\n"
                "Provide --fw <dvb-usb-hdtvmate.fw> (extract `brFirmware_codes` from the Android "
                "APK's liba3_phy_sony.so using ref/cxd28xx/utils/extract_firmware_hdtvmate.c, or "
                "supply dvb-usb-it9303-01.fw from linux-firmware)."
            )
        self.load_firmware(fw_path)
        ver = self.query_fw_version()
        if not ver:
            raise RuntimeError("IT930x firmware boot completed but QUERYINFO still returned 0")
        print(f"[IT930x] Booted firmware version: {self.fmt_fw_version(ver)} (0x{ver:08X})")
        return ver

    def stage_post_boot(self) -> None:
        self.write_reg(REG_I2C_BUS0_SPEED, 0x07)
        self.write_reg(REG_I2C_BUS1_SPEED, 0x07)
        self.write_reg(REG_TS_SYNC_BYPASS, 0x00)
        self.patch_reg_bit(0xF41F, 0x04, 0x04)
        self.write_reg(0xDA10, 0x00)
        self.write_reg(0xF41A, 0x01)
        self.write_reg(0xDA1D, 0x01)

        val = self.read_reg(0xDD11)
        self.write_reg(0xDD11, val & ~0x20)
        self.write_reg(0xDD13, 0x00)
        val = self.read_reg(0xDD11)
        self.write_reg(0xDD11, val | 0x20)

        dd88 = struct.pack("<H", URB_BUF_SIZE // 4)
        self.write_regs(0xDD88, dd88)
        self.write_reg(0xDD0C, 0x80)
        self.write_reg(0xDA05, 0x00)
        self.write_reg(0xDA06, 0x00)
        self.write_reg(0xDA1D, 0x00)

        self.write_reg(0xD920, 0x00)
        self.write_reg(REG_TS_OUT_EN, 0x01)
        self.write_reg(REG_TS_OUT_CFG0, 0x00)
        self.write_reg(REG_TS_OUT_CFG1, 0x01)
        self.write_reg(REG_TS_OUT_CFG2, 0x00)

        self.write_reg(REG_CLK_DISABLE, 0x01)
        self.write_reg(REG_I2C_ADDR_FE0, BOARD_I2C_NOTIFY)
        self.write_reg(REG_I2C_BUS0_FE0, BOARD_I2C_BUS)

        self.gpio_set(BOARD_GPIO_I2C_EN, True)
        self.gpio_pulse(BOARD_GPIO_RESET)
        self.write_reg(REG_TS_FAIL_IGNORE, 0x1F)

    def hw_init(self, fw_path: Optional[str] = None) -> int:
        self.stage_pre_init()
        ver = self.stage_fw_ready(fw_path)
        self.stage_post_boot()
        print("[IT930x] Bridge initialization complete.")
        return ver

    # --- I2C Relay ---

    def _i2c_write_raw(self, bus: int, addr8: int, data: bytes) -> None:
        if not data:
            return
        if len(data) <= I2C_SHORT_MAX:
            payload = bytes([len(data), bus, addr8]) + data
            self.cmd_sync(CMD_GENERIC_I2C_WR, payload)
            return
        if len(data) > 255:
            raise ValueError("I2C write > 255 bytes")
        off = 0
        while off < len(data):
            chunk = data[off : off + I2C_STAGE_CHUNK]
            self.write_regs(REG_I2C_WRITE_BUF + off, chunk)
            off += len(chunk)
        self.write_regs(REG_I2C_TRIG, bytes([0xF4, bus, addr8, len(data)]))

    def _i2c_read_raw(self, bus: int, addr8: int, length: int) -> bytes:
        if not length:
            return b""
        if length <= I2C_SHORT_MAX:
            payload = bytes([length, bus, addr8])
            return self.cmd_sync(CMD_GENERIC_I2C_RD, payload, rx_len=length)
        if length > 255:
            raise ValueError("I2C read > 255 bytes")
        self.write_regs(REG_I2C_TRIG, bytes([0xF5, bus, addr8, length]))
        return self.read_regs(REG_I2C_READ_BUF, length)

    def i2c_write(self, addr7: int, data: bytes, bus: int = BOARD_I2C_BUS) -> None:
        self._i2c_write_raw(bus, (addr7 << 1) & 0xFE, data)

    def i2c_read(self, addr7: int, length: int, bus: int = BOARD_I2C_BUS) -> bytes:
        return self._i2c_read_raw(bus, (addr7 << 1) & 0xFE, length)

    def i2c_write_read(self, addr7: int, wr_data: bytes, rd_len: int, bus: int = BOARD_I2C_BUS) -> bytes:
        addr8 = (addr7 << 1) & 0xFE
        self.write_reg(REG_I2C_BUS_CTRL, 0x01)
        try:
            self._i2c_write_raw(bus, addr8, wr_data)
        finally:
            self.write_reg(REG_I2C_BUS_CTRL, 0x00)
        return self._i2c_read_raw(bus, addr8, rd_len)

    def scan_i2c_bus(self, bus: int = BOARD_I2C_BUS, skip: tuple[int, ...] = (0x64,)) -> list[int]:
        found: list[int] = []
        for addr7 in range(0x08, 0x78):
            if addr7 in skip:
                continue
            try:
                # IT930x FW 1.12.0.0 ignores NACK on bare GENERIC_I2C_RD,
                # whereas repeated-start wr(0x00)+rd(1) returns result=0x15 on NACK.
                self.i2c_write_read(addr7, b"\x00", 1, bus=bus)
                found.append(addr7)
            except IOError:
                continue
        return found

    # --- TS Port & Streaming ---

    def stage_ts_port_cfg(self) -> None:
        self.write_reg(REG_TS_SYNC_BYPASS, 0x00)
        self.write_reg(0xDA34, 0x00)
        self.write_reg(0xDA51, 0xBC)
        self.write_reg(0xDA5F, 0x00)
        self.write_reg(0xDA60, 0x00)
        self.write_reg(0xDA61, 0x00)
        self.write_reg(0xDA62, 0x00)
        port = BOARD_TS_PORT
        self.write_reg(0xDA58 + port, 0x00)  # serial mode
        self.write_reg(0xDA73 + port, 0x01)  # sync-byte aggregation mode
        self.write_reg(0xDA78 + port, 0x47)  # standard MPEG-TS sync byte
        self.write_reg(0xDA4C + port, 0x01)  # enable port
        self.write_reg(REG_TS_FAIL_IGNORE, 0x1F)

    # --- Hardware 64-entry PID filter (it930x.c lines 1374-1511) ---

    PID_FILTER_MAX = 64
    _PID_PORT_REGS = (
        (0xDA15, 0xDA11, 0xDA13),  # port 0: (pid_index, map_index, remap_mode)
        (0xDA26, 0xDA23, 0xDA25),  # port 1
        (0xDA2A, 0xDA27, 0xDA29),  # port 2
        (0xDA2E, 0xDA2B, 0xDA2D),  # port 3
        (0xDA80, 0xDA7D, 0xDA7F),  # port 4
    )

    def pid_filter_reset(self, port: int = BOARD_TS_PORT) -> None:
        pid_index_reg, _map_reg, _remap_reg = self._PID_PORT_REGS[port]
        for idx in range(self.PID_FILTER_MAX):
            self.write_reg(0xDA14, 0x00)  # PID_INDEX_EN = 0
            self.write_reg(0xDA17, 0x1F)  # PID_DAT_H
            self.write_reg(0xDA16, 0xFF)  # PID_DAT_L
            self.write_reg(pid_index_reg, idx)

    def pid_filter_set_mode(self, enable: bool, port: int = BOARD_TS_PORT) -> None:
        _pid_index_reg, _map_reg, remap_reg = self._PID_PORT_REGS[port]
        aggre_reg = 0xDA73 + port
        if enable:
            self.write_reg(remap_reg, 0x02)  # BLOCK unlisted PIDs (PASS table entries)
            self.write_reg(0xDA81 + 2 * port, 0x00)  # PID_OFFSET_L
            self.write_reg(0xDA82 + 2 * port, 0x00)  # PID_OFFSET_H
            aggre = self.read_reg(aggre_reg)
            self.write_reg(aggre_reg, aggre | 0x02)
        else:
            self.write_reg(remap_reg, 0x00)  # PASS all PIDs
            aggre = self.read_reg(aggre_reg)
            self.write_reg(aggre_reg, aggre & 0x01)

    def pid_filter_add(self, idx: int, pid: int, port: int = BOARD_TS_PORT) -> None:
        pid_index_reg, map_index_reg, _remap_reg = self._PID_PORT_REGS[port]
        hi, lo = (pid >> 8) & 0x1F, pid & 0xFF
        self.write_reg(0xDA17, hi)
        self.write_reg(0xDA16, lo)
        self.write_reg(0xDA14, 0x01)
        self.write_reg(pid_index_reg, idx)
        self.write_reg(0xDA17, hi)
        self.write_reg(0xDA16, lo)
        self.write_reg(map_index_reg, idx)

    def pid_filter_remove(self, idx: int, port: int = BOARD_TS_PORT) -> None:
        pid_index_reg, _map_reg, _remap_reg = self._PID_PORT_REGS[port]
        self.write_reg(0xDA14, 0x00)
        self.write_reg(pid_index_reg, idx)

    def pid_filter_program(self, pids: Optional[set[int]], port: int = BOARD_TS_PORT) -> bool:
        """Program hardware filter to pass only `pids` (or disable when None / >64)."""
        if pids is None or len(pids) == 0 or len(pids) > self.PID_FILTER_MAX:
            self.pid_filter_set_mode(False, port=port)
            return False
        self.pid_filter_reset(port=port)
        for idx, pid in enumerate(sorted(pids)):
            self.pid_filter_add(idx, pid & 0x1FFF, port=port)
        self.pid_filter_set_mode(True, port=port)
        return True

    def flush_ts_fifo(self) -> int:
        try:
            data = self.dev.read(EP_TS_IN, URB_BUF_SIZE, timeout=100)
            return len(data)
        except Exception:
            return 0

    def read_ts_chunk(self, timeout_ms: int = 1000) -> bytes:
        try:
            return bytes(self.dev.read(EP_TS_IN, URB_BUF_SIZE, timeout=timeout_ms))
        except self.usb_core.USBTimeoutError:
            return b""


# ---------------------------------------------------------------------------
# Sony CXD2878 + ASCOT3 Demodulator / Tuner Control
# ---------------------------------------------------------------------------

class CXD2878Tuner:
    def __init__(self, bridge: IT930xBridge, slvt: int = BOARD_DEMOD_SLVT, tuner_addr: int = BOARD_TUNER_ADDR):
        self.bridge = bridge
        self.slvt = slvt
        self.slvx = slvt + 2          # 0x6E
        self.slvr = slvt - 0x20       # 0x4C
        self.slvm = slvt - 0x54       # 0x18
        self.tuner_addr = tuner_addr  # 0x60
        self.chip_id = 0
        self.tuner_id = ASCOT3_ID_UNKNOWN
        self.state = "unknown"
        self.system = SYS_UNKNOWN
        self.bw_mhz = 6
        self.warm = False
        self.iffreq_atsc = make_atsc_iffreq_config(3.7)
        self.iffreq_atsc3 = {
            6: make_iffreq_config(3.6),
            7: make_iffreq_config(4.2),
            8: make_iffreq_config(4.8),
        }
        self.atsc_no_signal_thresh = 0x7FFB61
        self.atsc_signal_thresh = 0x7C4926

    # --- I2C helpers ---

    def wrm(self, addr: int, reg: int, data: bytes) -> None:
        self.bridge.i2c_write(addr, bytes([reg]) + data)

    def wr(self, addr: int, reg: int, val: int) -> None:
        self.wrm(addr, reg, bytes([val & 0xFF]))

    def rdm(self, addr: int, reg: int, length: int = 1) -> bytes:
        return self.bridge.i2c_write_read(addr, bytes([reg]), length)

    def rd(self, addr: int, reg: int) -> int:
        return self.rdm(addr, reg, 1)[0]

    def set_bits(self, addr: int, reg: int, data: int, mask: int) -> None:
        if mask == 0:
            return
        if mask != 0xFF:
            cur = self.rd(addr, reg)
            data = (data & mask) | (cur & (~mask & 0xFF))
        self.wr(addr, reg, data)

    def set_bank_bits(self, addr: int, bank: int, reg: int, data: int, mask: int) -> None:
        self.wr(addr, 0x00, bank)
        self.set_bits(addr, reg, data, mask)

    def i2c_repeater(self, enable: bool) -> None:
        self.wr(self.slvx, 0x08, 0x01 if enable else 0x00)
        time.sleep(0.020)

    def lock_flag(self, enable: bool) -> None:
        self.set_bank_bits(self.slvx, 0x00, 0xA5, 0x00, 0x0F)
        self.set_bank_bits(self.slvx, 0x00, 0x82, 0x01, 0x04)
        self.set_bank_bits(self.slvx, 0x00, 0xA2, 0x07 if enable else 0x00, 0x04)

    # --- ATSC 1.0 SLV-R mailbox ---

    def _slvr_cmd(self, cmd: bytes, expected_echo: int, timeout_s: float = 1.0) -> None:
        self.wrm(self.slvr, 0x0A, cmd)
        deadline = time.monotonic() + timeout_s
        while True:
            rdata = self.rdm(self.slvr, 0x0A, 6)
            if rdata[0] != 0x00:
                if rdata[5] != expected_echo:
                    raise IOError(f"SLV-R echo mismatch: got 0x{rdata[5]:02X}, expected 0x{expected_echo:02X}")
                if (rdata[0] & 0x3F) != 0x30:
                    raise IOError(f"SLV-R status error: 0x{rdata[0]:02X} ({rdata.hex()})")
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"SLV-R mailbox cmd 0x{expected_echo:02X} timed out")
            time.sleep(0.010)

    def atsc_slvr_write(self, bank: int, reg: int, val: int, mask: int = 0xFF) -> None:
        self._slvr_cmd(bytes([0xC5, bank, reg, val & 0xFF, mask & 0xFF, 0x00]), 0xC5)

    def atsc_slvr_write_multi(self, bank: int, reg: int, data: bytes) -> None:
        for i, b in enumerate(data):
            self.atsc_slvr_write(bank, reg + i, b, 0xFF)

    def atsc_softreset(self) -> None:
        self.wr(self.slvr, 0x00, 0x01)  # demodabort
        self.wr(self.slvr, 0x48, 0x01)  # atsccpustate = IDLE
        self._slvr_cmd(bytes([0xB3, 0x10, 0x00, 0x00, 0x00, 0x00]), 0xB3)  # 8-VSB

    # --- Chip ID & Init ---

    def read_chip_id(self) -> int:
        self.wr(self.slvx, 0x00, 0x00)
        d0 = self.rd(self.slvx, 0xFB)
        d1 = self.rd(self.slvx, 0xFD)
        self.chip_id = ((d0 & 0x03) << 8) | d1
        return self.chip_id

    def ascot3_init(self) -> None:
        ver_byte = self.rd(self.tuner_addr, 0x7F)
        hi = ver_byte & 0xF0
        if hi == 0xE0:
            self.tuner_id = ASCOT3_ID_2871A
            print(f"[ASCOT3] Detected ASCOT3I (0x7F=0x{ver_byte:02X})")
        else:
            self.tuner_id = ASCOT3_ID_UNKNOWN
            print(f"[ASCOT3] Tuner reg 0x7F=0x{ver_byte:02X}")

        self.wrm(self.tuner_addr, 0x99, bytes([0x7A, 0x01]))
        adata = bytes([
            0x18,  # 24 MHz XTAL (SONY_ASCOT3_XTAL_24000KHz)
            0x84, 0xA8, 0x82, 0x00, 0x00,
            0xC4, 0x40, 0x10, 0x00, 0x45, 0x75,
            0x07, 0x1C, 0x3F, 0x02, 0x10, 0x20, 0x0A, 0x00,
        ])
        self.wrm(self.tuner_addr, 0x81, adata)
        self.wr(self.tuner_addr, 0x9B, 0x00)
        time.sleep(0.010)

        err = self.rd(self.tuner_addr, 0x1A)
        if err != 0:
            raise IOError(f"ASCOT3 boot error: reg 0x1A = 0x{err:02X}")

        if self.tuner_id == ASCOT3_ID_UNKNOWN:
            self.wrm(self.tuner_addr, 0x17, bytes([0x8C, 0x06]))
            time.sleep(0.001)
            d = self.rd(self.tuner_addr, 0x19)
            if d & 0x08:
                self.tuner_id = ASCOT3_ID_2875
            else:
                self.wrm(self.tuner_addr, 0x17, bytes([0x96, 0x06]))
                time.sleep(0.001)
                d = self.rd(self.tuner_addr, 0x19)
                self.tuner_id = ASCOT3_ID_2871 if (d & 0x40) else ASCOT3_ID_2872

        if self.tuner_id == ASCOT3_ID_2871A:
            self.wrm(self.tuner_addr, 0x17, bytes([0x2A, 0x0E]))
            time.sleep(0.001)
            d = self.rd(self.tuner_addr, 0x19)
            self.wr(self.tuner_addr, 0x95, d & 0x0F)
            self.wr(self.tuner_addr, 0xB0, 0x00)
            self.wr(self.tuner_addr, 0x30, 0xE0)
            self.wr(self.tuner_addr, 0xB1, 0x1E)
            self.wr(self.tuner_addr, 0xB3, 0x02)
            time.sleep(0.001)
            _ = self.rd(self.tuner_addr, 0xB4)
            self.wr(self.tuner_addr, 0xB3, 0x00)
            time.sleep(0.001)
            self.wr(self.tuner_addr, 0xB1, 0x00)
            self.wr(self.tuner_addr, 0x30, 0xE1)
            self.wr(self.tuner_addr, 0xB0, 0x01)
        else:
            self.wrm(self.tuner_addr, 0x17, bytes([0x8D, 0x06]))
            time.sleep(0.001)
            d = self.rd(self.tuner_addr, 0x19)
            self.wr(self.tuner_addr, 0x95, d >> 4)

        self.set_bits(self.tuner_addr, 0x67, 0x00, 0xFE)
        self.set_bits(self.tuner_addr, 0x74, 0x02, 0x03)
        self.wrm(self.tuner_addr, 0x5E, bytes([0x15, 0x00, 0x00]))
        self.wr(self.tuner_addr, 0x88, 0x00)
        self.wr(self.tuner_addr, 0x87, 0xC0)
        self.wr(self.tuner_addr, 0x80, 0x01)

    def init(self) -> int:
        if self.warm:
            return self.chip_id
        chip_id = self.read_chip_id()
        if chip_id not in CHIP_ID_NAMES:
            raise RuntimeError(f"Unexpected/unknown Sony demod chip ID: 0x{chip_id:03X}")
        print(f"[CXD2878] Detected {CHIP_ID_NAMES[chip_id]} (chip_id=0x{chip_id:03X})")

        self.wr(self.slvx, 0x02, 0x00)
        time.sleep(0.004)
        self.wr(self.slvx, 0x00, 0x00)
        self.wr(self.slvx, 0x1D, 0x00)
        self.wr(self.slvx, 0x14, DEMOD_XTAL_24MHZ)
        time.sleep(0.001)
        self.wr(self.slvx, 0x50, 0x00)
        self.wr(self.slvx, 0x10, 0x00)
        time.sleep(0.021)

        if chip_id in (0x19C, 0x39A):  # FREIA SiP2
            self.wr(self.slvt, 0x00, 0x95)
            self.wr(self.slvt, 0x23, 0x03)

        self.state = "sleep"
        self.set_bank_bits(self.slvx, 0x00, 0x1A, 0x01, 0xFF)
        time.sleep(0.002)

        self.i2c_repeater(True)
        try:
            if chip_id in (0x396, 0x297, 0x197):
                self.ascot3_init()
            else:
                raise NotImplementedError(
                    f"Only ASCOT3 init is ported in poc_tuner.py; chip 0x{chip_id:03X} needs FREIA/HELENE."
                )
        finally:
            self.i2c_repeater(False)

        self.set_bank_bits(self.slvx, 0x00, 0x1A, 0x01, 0xFF)

        # Serial TS output (ts_mode=0, ts_ser_data=0 -> TSDATA0, ts_clk_mask=1)
        self.set_bank_bits(self.slvt, 0x00, 0xC4, 0x80, 0x80)
        self.set_bank_bits(self.slvt, 0x02, 0xE4, 0x00, 0x01)
        self.set_bank_bits(self.slvt, 0x00, 0xC4, 0x00, 0x08)
        self.set_bank_bits(self.slvt, 0x00, 0xC4, 0x00, 0x10)
        self.set_bank_bits(self.slvt, 0x00, 0xC6, 0x01, 0x1F)
        self.set_bank_bits(self.slvt, 0x60, 0x52, 0x01, 0x1F)

        # 4 mA TS pin drive strength
        self.set_bank_bits(self.slvt, 0x00, 0x95, 0x01, 0x03)
        self.set_bank_bits(self.slvt, 0x00, 0x95, 0x14, 0x3C)
        self.set_bank_bits(self.slvt, 0x00, 0x96, 0x54, 0xFF)
        self.set_bank_bits(self.slvt, 0x00, 0x97, 0x54, 0xFF)

        self.lock_flag(False)
        self.warm = True
        return chip_id

    # --- TS output & clock config ---

    def set_stream_output(self, enable: bool) -> None:
        self.wr(self.slvt, 0x00, 0x00)
        sel = self.rd(self.slvt, 0xA9) & 0x03
        if sel == 0x01:
            self.wr(self.slvt, 0x00, 0x01)
            self.wr(self.slvt, 0xC0, 0x00 if enable else 0x01)
        elif sel == 0x02:
            self.wr(self.slvt, 0x00, 0x02)
            self.wr(self.slvt, 0xC0, 0x00 if enable else 0x01)
        else:
            self.wr(self.slvt, 0x00, 0x00)
            self.wr(self.slvt, 0xC3, 0x00 if enable else 0x01)

    def set_ts_data_pin_hiz(self, enable: bool) -> None:
        self.wr(self.slvt, 0x00, 0x00)
        sel = self.rd(self.slvt, 0xA9) & 0x03
        if sel == 0x00:
            c4 = self.rd(self.slvt, 0xC4) & 0x88
            mask = 0x01 if c4 == 0x80 else (0x80 if c4 == 0x88 else 0xFF)
        else:
            mask = 0xFF
        self.wr(self.slvt, 0x00, 0x00)
        self.set_bits(self.slvt, 0x81, 0xFF if enable else 0x00, mask)

    def set_ts_clk_mode_and_freq(self) -> None:
        self.wr(self.slvt, 0x00, 0x00)
        serial_ts = self.rd(self.slvt, 0xC4)

        if self.system == SYS_ATSC1:
            ts_rate_ctrl_off, ts_in_off, ts_clk_manual_on = 1, 0, 0
        elif self.system == SYS_ATSC3:
            # ALP_DIV_TS mode
            ts_rate_ctrl_off, ts_in_off, ts_clk_manual_on = 0, 1, 1
        else:
            raise ValueError(f"Unsupported system: {self.system}")

        self.set_bits(self.slvt, 0xD3, ts_rate_ctrl_off, 0x01)
        self.set_bits(self.slvt, 0xDE, ts_in_off, 0x01)
        self.set_bits(self.slvt, 0xDA, ts_clk_manual_on, 0x01)

        if serial_ts & 0x80:
            # Continuous Clock, Mid Freq, full rate: (1, 1, 8, 1)
            self.set_bits(self.slvt, 0xC4, 1, 0x03)
            self.set_bits(self.slvt, 0xD1, 1, 0x03)
            clk_period, clk_sel = 8, 1
        else:
            clk_period, clk_sel = 8, 1

        self.wr(self.slvt, 0xD9, clk_period)
        self.set_bits(self.slvt, 0x32, 0x00, 0x01)
        self.set_bits(self.slvt, 0x33, clk_sel, 0x03)
        self.set_bits(self.slvt, 0x32, 0x01, 0x01)

        self.wr(self.slvt, 0x00, 0x01)
        bypass = 0x00 if ((serial_ts & 0x80) and self.system == SYS_ATSC3) else 0x01
        self.set_bits(self.slvt, 0xE7, bypass, 0x01)

        self.wr(self.slvt, 0x00, 0x10)
        self.set_bits(self.slvt, 0x66, 0x01, 0x01)
        self.wr(self.slvt, 0x00, 0x40)
        self.set_bits(self.slvt, 0x66, 0x01, 0x01)

        is_alp_ts = self.system == SYS_ATSC3
        self.wr(self.slvt, 0x00, 0x95)
        self.wr(self.slvt, 0x11, 0x5C if is_alp_ts else 0x60)
        self.wr(self.slvt, 0x00, 0x02)
        self.wr(self.slvt, 0xE7, 0x01 if is_alp_ts else 0x00)

    def sleep(self) -> None:
        if self.state == "active":
            self.set_stream_output(False)
            self.wr(self.slvt, 0x00, 0x00)
            self.set_bits(self.slvt, 0x80, 0x1F, 0x1F)
            self.set_ts_data_pin_hiz(True)
            if self.system == SYS_ATSC1:
                self.wr(self.slvr, 0x00, 0x01)
                self.wr(self.slvr, 0x48, 0x01)
                self.wr(self.slvt, 0x00, 0x00)
                self.wr(self.slvt, 0xD3, 0x00)
            elif self.system == SYS_ATSC3:
                self.wr(self.slvt, 0x00, 0x1D)
                self.wr(self.slvt, 0xBF, 0x00)

        self.wr(self.slvx, 0x00, 0x00)
        self.wr(self.slvx, 0x18, 0x01)
        self.wr(self.slvt, 0x00, 0x00)
        self.wr(self.slvt, 0x49, 0x33)
        self.wr(self.slvt, 0x4B, 0x21)
        self.wr(self.slvt, 0xFE, 0x01)
        self.wr(self.slvt, 0x2C, 0x00)
        self.wr(self.slvt, 0xA9, 0x00)
        self.wr(self.slvx, 0x17, 0x01)
        self.state = "sleep"
        self.system = SYS_UNKNOWN

    # --- ASCOT3 Tuner ---

    def ascot3_tune(self, freq_khz: int) -> None:
        p = ASCOT3_PARAMS[(self.system, self.bw_mhz)]
        outlmt, rf_gain, if_bpf_gc, rf_vl, rf_vh, rf_u, if_vl, if_vh, if_u, if_f0, bw, fif_ofs, bw_ofs, lower_lo = p

        self.set_bits(self.tuner_addr, 0x74, 0x02, 0x03)
        self.wrm(self.tuner_addr, 0x87, bytes([0xC4, 0x40]))
        self.wrm(self.tuner_addr, 0x91, bytes([0x10, 0x20]))
        self.wrm(self.tuner_addr, 0x9C, bytes([0x00, lower_lo & 0x01]))
        # 24 MHz XTAL -> REF_R = 0x03
        self.wrm(self.tuner_addr, 0x5E, bytes([0xEE, 0x02, 0x1E, 0x67, 0x03, 0xB4, 0x78, 0x08, 0x30]))
        self.set_bits(self.tuner_addr, 0x67, 0x00, 0x06)

        if freq_khz <= 172000:
            rfovld, ifovld = rf_vl, if_vl
        elif freq_khz <= 464000:
            rfovld, ifovld = rf_vh, if_vh
        else:
            rfovld, ifovld = rf_u, if_u

        d69 = (0x80 if rf_gain == AUTO else ((rf_gain << 4) & 0x70)) | (if_bpf_gc & 0x0F)
        d6d = ((if_f0 << 4) & 0x30) | (bw & 0x03)
        data3 = bytes([
            outlmt & 0x03,
            d69,
            0x00,
            rfovld & 0x0F,
            (ifovld & 0x07) | 0x20,
            d6d,
            fif_ofs & 0x1F,
            bw_ofs & 0x1F,
            freq_khz & 0xFF,
            (freq_khz >> 8) & 0xFF,
            (freq_khz >> 16) & 0x0F,
            0xFF,
            0x11,
            0x99, 0x00, 0x24, 0x87,
        ])
        self.wrm(self.tuner_addr, 0x68, data3)
        time.sleep(0.050)
        self.wr(self.tuner_addr, 0x88, 0x00)
        self.wr(self.tuner_addr, 0x87, 0xC0)
        time.sleep(0.010)

    def ascot3_read_rssi_x100(self, freq_khz: int) -> int:
        if_bpf_gc_tbl = (0, 0, 0, 0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 20, 20)
        self.wrm(self.tuner_addr, 0x87, bytes([0xC4, 0x41]))
        self.wrm(self.tuner_addr, 0x59, bytes([0x05, 0x01]))
        ifagc = self.rd(self.tuner_addr, 0x5B)
        self.wrm(self.tuner_addr, 0x59, bytes([0x03, 0x01]))
        rfagc = self.rd(self.tuner_addr, 0x5B)
        self.wr(self.tuner_addr, 0x59, 0x04)
        self.wr(self.tuner_addr, 0x88, 0x04)
        self.wr(self.tuner_addr, 0x87, 0xC0)

        agcreg_x140 = ifagc * 140
        gc_idx = self.rd(self.tuner_addr, 0x69) & 0x0F
        if_bpf_gc_x100 = if_bpf_gc_tbl[gc_idx] * 100
        if agcreg_x140 > 9945:
            ifgain = 870 + if_bpf_gc_x100
        else:
            ifgain = 870 + if_bpf_gc_x100 + (769 * (9945 - agcreg_x140) + 1275) // 2550

        max_agc_x140 = max(ifagc, rfagc) * 140
        if freq_khz > 700000:
            rfmax = 4150
        elif freq_khz > 600000:
            rfmax = 4130
        elif freq_khz > 532000:
            rfmax = 4170
        elif freq_khz > 464000:
            rfmax = 4050
        elif freq_khz > 400000:
            rfmax = 4280
        elif freq_khz > 350000:
            rfmax = 4260
        elif freq_khz > 320000:
            rfmax = 4110
        elif freq_khz > 285000:
            rfmax = 4310
        elif freq_khz > 215000:
            rfmax = 4250
        elif freq_khz > 184000:
            rfmax = 4020
        elif freq_khz > 172000:
            rfmax = 3920
        elif freq_khz > 150000:
            rfmax = 4080
        elif freq_khz > 86000:
            rfmax = 4180
        elif freq_khz > 65000:
            rfmax = 4200
        else:
            rfmax = 4020

        if max_agc_x140 < 4896:
            rfgain = rfmax
        elif max_agc_x140 < 5457:
            rfgain = rfmax - (70 * (max_agc_x140 - 4896) + 127) // 255
        elif max_agc_x140 < 8823:
            rfgain = rfmax - 154
        elif max_agc_x140 < 24786:
            rfgain = rfmax - 154 - (70 * (max_agc_x140 - 8823) + 127) // 255
        elif max_agc_x140 < 30090:
            rfgain = rfmax - 4536 - (57 * (max_agc_x140 - 24786) + 127) // 255
        else:
            rfgain = rfmax - 4536 - 1186 - (160 * (max_agc_x140 - 30090) + 127) // 255

        return -ifgain - rfgain

    # --- ATSC 1.0 / 3.0 tuning ---

    def _sl_to_aa(self) -> None:
        self.set_ts_clk_mode_and_freq()
        self.wr(self.slvx, 0x00, 0x00)
        self.wr(self.slvx, 0x17, 0x0F)
        self.wr(self.slvt, 0x00, 0x00)
        self.wr(self.slvt, 0xA9, 0x00)
        self.wr(self.slvt, 0x2C, 0x01)
        self.wr(self.slvt, 0x4B, 0x74)
        self.wr(self.slvt, 0x49, 0x00)
        self.wr(self.slvx, 0x18, 0x00)

        self.wr(self.slvr, 0x00, 0x01)
        self.wr(self.slvr, 0x48, 0x01)
        self.atsc_slvr_write_multi(0xA3, 0xA1, struct.pack("<I", self.iffreq_atsc))
        self.atsc_slvr_write(0xA0, 0x13, 0x03, 0x03)
        data1 = bytes([0x31, 0xA5, 0x2E, 0x9F, 0x2B, 0x99, 0x00, 0xCD, 0x00, 0xCD, 0x00, 0x00, 0x2B, 0x9D])
        self.atsc_slvr_write_multi(0x06, 0xA0, data1)

        no_sig = self.atsc_no_signal_thresh.to_bytes(3, "little")
        sig = self.atsc_signal_thresh.to_bytes(3, "little")
        self.atsc_slvr_write_multi(0xA0, 0x6F, no_sig)
        self.atsc_slvr_write_multi(0x09, 0x80, no_sig)
        self.atsc_slvr_write_multi(0xA0, 0x73, sig)
        self.atsc_slvr_write_multi(0x09, 0x83, sig)
        self.atsc_slvr_write(0x06, 0x71, 0x05, 0x07)
        self.atsc_slvr_write(0xA3, 0xA0, 0x10, 0x10)

        self.wr(self.slvt, 0x00, 0x00)
        self.set_bits(self.slvt, 0x80, 0x08, 0x1F)
        self.set_ts_data_pin_hiz(False)

    def _sl_to_aa3_band_setting(self) -> None:
        nominal = {
            6: bytes([0x1B, 0xC7, 0x1C, 0x71, 0xC7]),
            7: bytes([0x17, 0xCF, 0x3C, 0xF3, 0xCF]),
            8: bytes([0x14, 0xD5, 0x55, 0x55, 0x55]),
        }[self.bw_mhz]
        itb_coef = {
            6: bytes([0x31, 0xA8, 0x29, 0x9B, 0x27, 0x9C, 0x28, 0x9E, 0x29, 0xA4, 0x29, 0xA2, 0x29, 0xA8]),
            7: bytes([0x30, 0xB1, 0x29, 0x9A, 0x28, 0x9C, 0x28, 0xA0, 0x29, 0xA2, 0x2B, 0xA6, 0x2B, 0xAD]),
            8: bytes([0x2F, 0xBA, 0x28, 0x9B, 0x28, 0x9D, 0x28, 0xA1, 0x29, 0xA5, 0x2A, 0xAC, 0x29, 0xB5]),
        }[self.bw_mhz]
        chan_width = {6: 0x04, 7: 0x02, 8: 0x00}[self.bw_mhz]
        aci_filter = {
            6: bytes([0x01, 0x1E, 0xC3, 0x3E, 0xC2, 0x79, 0x84, 0x1E, 0xC3, 0x3E]),
            7: bytes([0x01, 0x19, 0x94, 0x23, 0xCC, 0xD7, 0xBA, 0x19, 0x94, 0x23]),
            8: bytes([0x01, 0x14, 0x65, 0x08, 0xD7, 0x65, 0xEF, 0x14, 0x65, 0x08]),
        }[self.bw_mhz]
        sym_int = {
            6: bytes([0xDE, 0x39, 0x0D, 0xE4]),
            7: bytes([0xBE, 0x7A, 0x0B, 0xE8]),
            8: bytes([0xA6, 0xAB, 0x0A, 0x6B]),
        }[self.bw_mhz]
        if_val = self.iffreq_atsc3[self.bw_mhz]
        iffreq_bytes = bytes([(if_val >> 16) & 0xFF, (if_val >> 8) & 0xFF, if_val & 0xFF])

        self.wr(self.slvt, 0x00, 0x90)
        self.wrm(self.slvt, 0x9F, nominal)
        self.wr(self.slvt, 0x00, 0x10)
        self.wrm(self.slvt, 0xA6, itb_coef)
        self.wr(self.slvt, 0xA5, 0x01)
        self.wrm(self.slvt, 0xB6, iffreq_bytes)
        self.wr(self.slvt, 0xD7, chan_width)
        self.wr(self.slvt, 0x00, 0x1D)
        self.wrm(self.slvt, 0xBF, aci_filter)
        self.wr(self.slvt, 0x00, 0x99)
        self.wrm(self.slvt, 0x89, sym_int)

    def _sl_to_aa3(self) -> None:
        self.set_ts_clk_mode_and_freq()
        self.wr(self.slvx, 0x00, 0x00)
        self.wr(self.slvx, 0x17, 0x0E)
        self.wr(self.slvt, 0x00, 0x00)
        self.wr(self.slvt, 0xA9, 0x00)  # ALP_DIV_TS outputs 188-byte TS
        self.wr(self.slvt, 0x2C, 0x01)
        self.wr(self.slvt, 0x4B, 0x74)
        self.wr(self.slvt, 0x49, 0x00)
        self.wr(self.slvx, 0x18, 0x00)
        self.wr(self.slvt, 0x00, 0x11)
        self.wr(self.slvt, 0x6A, 0x50)
        self.wrm(self.slvt, 0x33, bytes([0x00, 0x03, 0x3B]))
        self.wr(self.slvt, 0x00, 0x95)
        self.wr(self.slvt, 0x23, 0x03)
        self._sl_to_aa3_band_setting()
        self.wr(self.slvt, 0x00, 0x00)
        self.set_bits(self.slvt, 0x80, 0x08, 0x1F)
        self.set_ts_data_pin_hiz(False)

    def tune_atsc1(self, freq_hz: int) -> None:
        if not self.warm:
            self.init()
        self.bw_mhz = 6
        if self.state == "active" and self.system == SYS_ATSC1:
            self.set_stream_output(False)
        else:
            if self.state == "active":
                self.sleep()
            self.system = SYS_ATSC1
            self._sl_to_aa()
        self.state = "active"
        self.i2c_repeater(True)
        try:
            self.ascot3_tune(freq_hz // 1000)
        finally:
            self.i2c_repeater(False)
        self.atsc_softreset()
        self.set_stream_output(True)
        time.sleep(0.020)

    def tune_atsc3(
        self,
        freq_hz: int,
        plp: Optional[int] = None,
        bw_mhz: int = 6,
        plps: Optional[list[int]] = None,
    ) -> None:
        if not self.warm:
            self.init()
        if bw_mhz not in (6, 7, 8):
            raise ValueError("ATSC 3.0 bandwidth must be 6, 7, or 8 MHz")
        self.bw_mhz = bw_mhz

        self.wr(self.slvt, 0x00, 0x90)
        self.wr(self.slvt, 0xF3, 0x00)
        self.wr(self.slvt, 0x00, 0x98)
        self.wr(self.slvt, 0xC6, 0x04)
        self.wr(self.slvt, 0x00, 0x9B)
        self.wr(self.slvt, 0x11, 0x20)
        self.wr(self.slvt, 0x00, 0x9A)
        self.wrm(self.slvt, 0x3C, bytes([0x05, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]))
        self.wr(self.slvt, 0x50, 0x05)

        self.wr(self.slvt, 0x00, 0x93)
        selected: list[int] = []
        if plps is not None:
            for pid in plps:
                if not (0 <= pid <= 63):
                    raise ValueError("PLP ID must be 0..63")
                if pid not in selected:
                    selected.append(pid)
            if len(selected) > 4:
                raise ValueError("CXD2878 supports up to 4 concurrent PLPs (0x93:80..83)")
        elif plp is not None:
            if not (0 <= plp <= 63):
                raise ValueError("PLP ID must be 0..63")
            selected = [plp]

        plpids = bytearray([0x00, 0x00, 0x00, 0x00])
        if selected:
            for i, pid in enumerate(selected):
                plpids[i] = 0x80 | (pid & 0x3F)
            self.wr(self.slvt, 0x85, 0x00)  # strict manual PLP selection
        else:
            plpids[0] = 0x80
            self.wr(self.slvt, 0x85, 0x01)  # auto (all PLPs)
        self.wrm(self.slvt, 0x80, bytes(plpids))
        self.wr(self.slvt, 0x9C, 0x01)

        if self.state == "active" and self.system == SYS_ATSC3:
            self.set_stream_output(False)
            self._sl_to_aa3_band_setting()
        else:
            if self.state == "active":
                self.sleep()
            self.system = SYS_ATSC3
            self._sl_to_aa3()
        self.state = "active"

        self.i2c_repeater(True)
        try:
            self.ascot3_tune(freq_hz // 1000)
        finally:
            self.i2c_repeater(False)

        self.wr(self.slvt, 0x00, 0x00)
        self.wr(self.slvt, 0xFE, 0x01)
        self.set_stream_output(True)
        time.sleep(0.020)

    def read_atsc3_l1_diagnostics(self) -> dict:
        """Read verified CXD2878 ATSC 3.0 PLP/FEC/BCH monitor registers (cxd2878.c §5413)."""
        code_rates = [
            "2/15", "3/15", "4/15", "5/15", "6/15", "7/15",
            "8/15", "9/15", "10/15", "11/15", "12/15", "13/15",
        ]
        fec_names = {0: "16K_LDPC", 1: "64K_LDPC"}
        nbch_tbl = (
            (2160, 3240, 4320, 5400, 6480, 7560, 8640, 9720, 10800, 11880, 12960, 14040),
            (8640, 12960, 17280, 21600, 25920, 30240, 34560, 38880, 43200, 47520, 51840, 56160),
        )
        self.wr(self.slvt, 0x00, 0x93)
        plp_cfg = self.rdm(self.slvt, 0x80, 4)
        plp_auto = bool(self.rd(self.slvt, 0x85) & 0x01)
        fec_raw = self.rdm(self.slvt, 0x90, 2)
        cr_raw = self.rdm(self.slvt, 0x94, 2)
        plp_fec = (fec_raw[0] >> 4) & 0x0F
        plp_cr = (cr_raw[0] >> 4) & 0x0F

        self.wr(self.slvt, 0x00, 0x94)
        bch = self.rdm(self.slvt, 0x4A, 7)
        period = (bch[0] >> 4) & 0x0F
        bch_valid = bool(bch[3] & 0x01)
        bch_errors = ((bch[4] & 0x3F) << 16) | (bch[5] << 8) | bch[6]
        ber_est = None
        if bch_valid and plp_fec in (0, 1) and 0 <= plp_cr < 12:
            n_bch = nbch_tbl[plp_fec][plp_cr]
            frames = 1 << period
            if frames * n_bch > 0:
                ber_est = round(bch_errors / float(frames * n_bch), 7)

        return {
            "bw_mhz": self.bw_mhz,
            "plp_auto": plp_auto,
            "configured_plps": [b & 0x3F for b in plp_cfg if b & 0x80],
            "plp_fec_type": fec_names.get(plp_fec, f"raw:{plp_fec}"),
            "plp_code_rate": code_rates[plp_cr] if 0 <= plp_cr < len(code_rates) else f"raw:{plp_cr}",
            "bch_valid": bch_valid,
            "bch_period_pow2": period,
            "bch_errors": bch_errors,
            "bch_ber_est": ber_est,
            "raw_93_90_94": [fec_raw.hex(), cr_raw.hex()],
            "raw_94_4a": bch.hex(),
        }

    def read_status(self, freq_hz: int, include_rssi: bool = True) -> dict:
        locked = False
        syncstat = 0
        tslockstat = 0
        unlockdetected = 1
        vqlockstat = 0
        plp_lock = 0

        if self.system == SYS_ATSC1:
            ifout = 500
            self.wr(self.slvm, 0x00, 0x0F)
            tslockstat = self.rd(self.slvm, 0x11) & 0x01
            self.wr(self.slvm, 0x00, 0x09)
            r62 = self.rd(self.slvm, 0x62)
            syncstat = 1 if (r62 & 0x10) else 0
            unlockdetected = 0 if (r62 & 0x40) else 1
            self.wr(self.slvm, 0x00, 0x0D)
            vqlockstat = self.rd(self.slvm, 0x86) & 0x01
            locked = bool(vqlockstat and tslockstat)
        elif self.system == SYS_ATSC3:
            ifout = 400
            self.wr(self.slvt, 0x00, 0x90)
            r10 = self.rd(self.slvt, 0x10)
            syncstat = r10 & 0x07
            unlockdetected = (r10 >> 4) & 1
            self.wr(self.slvt, 0x00, 0x95)
            r40 = self.rd(self.slvt, 0x40)
            tslockstat = (r40 >> 5) & 1
            plp_lock = r40 & 0x0F
            locked = bool(tslockstat and not unlockdetected and syncstat >= 6)
        else:
            return {"locked": False}

        self.lock_flag(locked)

        rssi_dbm: Optional[float] = None
        if include_rssi:
            self.i2c_repeater(True)
            try:
                rflevel = self.ascot3_read_rssi_x100(freq_hz // 1000)
            finally:
                self.i2c_repeater(False)
            rssi_dbm = (rflevel - ifout + 256) / 100.0

        snr_db: Optional[float] = None
        if locked:
            if self.system == SYS_ATSC1:
                self.wr(self.slvm, 0x00, 0x0D)
                tmp = self.rdm(self.slvm, 0x70, 3)
                dcl = ((tmp[2] & 0x7F) << 16) | (tmp[1] << 8) | tmp[0]
                if dcl > 0:
                    snr_mdB = 70418 - 100 * sony_math_log10(dcl) - 1500
                    snr_db = snr_mdB / 1000.0
            elif self.system == SYS_ATSC3:
                self.wr(self.slvt, 0x00, 0x90)
                tmp = self.rdm(self.slvt, 0x28, 3)
                mode = self.rd(self.slvt, 0x58)
                dcl = (tmp[0] << 16) | (tmp[1] << 8) | tmp[2]
                if dcl > 0:
                    if mode == 0x00:
                        dcl = min(dcl, 419404)
                        snr_mdB = 100 * (sony_math_log10(dcl) - sony_math_log10(519913 - dcl)) + 33800
                    else:
                        dcl = min(dcl, 704089)
                        snr_mdB = 100 * (sony_math_log10(dcl) - sony_math_log10(971204 - dcl)) + 35800
                    snr_db = (snr_mdB - 1500) / 1000.0

        return {
            "locked": locked,
            "syncstat": syncstat,
            "tslockstat": tslockstat,
            "unlockdetected": unlockdetected,
            "vqlockstat": vqlockstat,
            "plp_lock_mask": plp_lock,
            "rssi_dbm": rssi_dbm,
            "snr_db": snr_db,
        }


# ---------------------------------------------------------------------------
# A/330 ALP Parser & CXD2878 ALP-div-TS Decapsulator
# ---------------------------------------------------------------------------

ALP_TYPE_IPV4 = 0
ALP_TYPE_COMPRESSED_IP = 2
ALP_TYPE_LLS = 4
ALP_TYPE_TYPE_EXT = 6
ALP_TYPE_MPEG2_TS = 7

ALP_SIGTYPE_LMT = 0x01
ALP_SIGTYPE_RDT = 0x02


@dataclass
class AlpStats:
    raw_bytes_in: int = 0
    ts_reassembled: int = 0
    ts_tei: int = 0
    ts_sync_miss: int = 0
    ts_null_skip: int = 0
    ts_overflow: int = 0
    frame_err_pusi: int = 0
    ip_packets: int = 0
    ip_bytes: int = 0
    seg_completed: int = 0
    seg_errors: int = 0
    concat_delivered: int = 0
    type_compressed_ip: int = 0
    type_lls: int = 0
    type_ext: int = 0
    type_ts: int = 0
    type_unknown: int = 0
    udp_destinations: Counter = field(default_factory=Counter)
    lls_previews: list[str] = field(default_factory=list)
    _lls_seen: set = field(default_factory=set, repr=False)


class AlpParser:
    """Port of ref/cxd28xx/alp.c (A/330 single, segmented, concatenated)."""

    MAX_SEG_BUF = 65536

    def __init__(self) -> None:
        self.stats = AlpStats()
        self._seg_buf = bytearray()
        self._seg_type = 0
        self._seg_next_sn = 0
        self._seg_active = False

    def _seg_reset(self) -> None:
        self._seg_buf.clear()
        self._seg_next_sn = 0
        self._seg_active = False

    def _record_lls_preview(self, key: str, text: str) -> None:
        if key not in self.stats._lls_seen and len(self.stats.lls_previews) < 12:
            self.stats._lls_seen.add(key)
            self.stats.lls_previews.append(text)

    def _parse_lls_udp(self, udp_payload: bytes) -> None:
        if len(udp_payload) < 4:
            return
        tid, gid, ver = udp_payload[0], udp_payload[1], udp_payload[2]
        body = udp_payload[4:]
        if tid == 0xFE:
            # A/331 LLS Multi-table: byte 3 = num_tables; entries [tid, gid, ver, len_be16, data...]
            ntables = udp_payload[3]
            pos = 4
            for _ in range(ntables):
                if pos + 5 > len(udp_payload):
                    break
                stid, sgid, sver = udp_payload[pos], udp_payload[pos + 1], udp_payload[pos + 2]
                slen = struct.unpack_from(">H", udp_payload, pos + 3)[0]
                pos += 5
                sub = udp_payload[pos : pos + slen]
                pos += slen
                if sub[:2] == b"\x1f\x8b":
                    try:
                        xml = gzip.decompress(sub).decode("utf-8", errors="replace")
                        self._record_lls_preview(
                            f"fe:{stid}:{sgid}:{sver}",
                            f"LLS(0x{stid:02X} v{sver}): " + xml[:240].replace("\n", " "),
                        )
                    except Exception:
                        pass
            return
        try:
            if body[:2] == b"\x1f\x8b":
                xml = gzip.decompress(body).decode("utf-8", errors="replace")
            else:
                xml = body.decode("utf-8", errors="replace")
            if "<" in xml:
                self._record_lls_preview(
                    f"lls:{tid}:{gid}:{ver}",
                    f"LLS(0x{tid:02X} v{ver}): " + xml[:240].replace("\n", " "),
                )
        except Exception:
            pass

    def _dispatch(self, ptype: int, payload: bytes) -> None:
        if ptype == ALP_TYPE_IPV4:
            if len(payload) < 20:
                return
            self.stats.ip_packets += 1
            self.stats.ip_bytes += len(payload)
            ver = payload[0] >> 4
            ihl = (payload[0] & 0x0F) * 4
            if ver == 4 and len(payload) >= ihl + 8 and payload[9] == 17:
                dst_ip = socket.inet_ntoa(payload[16:20])
                dst_port = struct.unpack_from(">H", payload, ihl + 2)[0]
                key = f"{dst_ip}:{dst_port}"
                self.stats.udp_destinations[key] += 1
                if dst_ip == "224.0.23.60" and dst_port == 4937:
                    self._parse_lls_udp(payload[ihl + 8 :])
        elif ptype == ALP_TYPE_COMPRESSED_IP:
            self.stats.type_compressed_ip += 1
        elif ptype == ALP_TYPE_LLS:
            self.stats.type_lls += 1
            sig_type = payload[0] if payload else 0
            if len(payload) > 5 and sig_type in (ALP_SIGTYPE_LMT, ALP_SIGTYPE_RDT):
                payload = payload[5:]
            if sig_type == ALP_SIGTYPE_LMT and payload:
                num_plps = ((payload[0] >> 2) & 0x3F) + 1
                self._record_lls_preview(
                    f"lmt:{len(payload)}:{payload[:8].hex()}",
                    f"ALP-LMT(plps={num_plps}, {len(payload)}B): {payload[:16].hex()}",
                )
            elif payload:
                self._record_lls_preview(
                    f"alplls:{sig_type}:{payload[:8].hex()}",
                    f"ALP-LLS(sig=0x{sig_type:02X}, {len(payload)}B): {payload[:16].hex()}",
                )
        elif ptype == ALP_TYPE_TYPE_EXT:
            self.stats.type_ext += 1
        elif ptype == ALP_TYPE_MPEG2_TS:
            self.stats.type_ts += 1
        else:
            self.stats.type_unknown += 1

    def _handle_segmented(self, ptype: int, buf: bytes) -> None:
        if len(buf) < 3:
            return
        alp_len = ((buf[0] & 0x07) << 8) | buf[1]
        addhdr = buf[2]
        seg_sn = (addhdr >> 3) & 0x1F
        lsi = (addhdr >> 2) & 1
        sif = (addhdr >> 1) & 1
        hef = addhdr & 1
        hdr_size = 3 + sif + hef
        if alp_len + 2 > len(buf) or alp_len < (hdr_size - 2):
            self.stats.seg_errors += 1
            self._seg_reset()
            return
        payload_len = alp_len - (hdr_size - 2)
        payload = buf[hdr_size : hdr_size + payload_len]

        if seg_sn == 0:
            self._seg_reset()
            self._seg_active = True
            self._seg_type = ptype
            self._seg_next_sn = 1
        elif not self._seg_active or seg_sn != self._seg_next_sn or ptype != self._seg_type:
            self.stats.seg_errors += 1
            self._seg_reset()
            return
        else:
            self._seg_next_sn = seg_sn + 1

        if len(self._seg_buf) + len(payload) > self.MAX_SEG_BUF:
            self.stats.seg_errors += 1
            self._seg_reset()
            return
        self._seg_buf.extend(payload)
        if lsi:
            self.stats.seg_completed += 1
            self._dispatch(self._seg_type, bytes(self._seg_buf))
            self._seg_reset()

    def _handle_concatenated(self, ptype: int, buf: bytes) -> None:
        if len(buf) < 3:
            return
        alp_len = ((buf[0] & 0x07) << 8) | buf[1]
        len_msb = (buf[2] >> 4) & 0x0F
        count = (buf[2] >> 1) & 0x07
        sif = buf[2] & 1
        total_payload = (len_msb << 11) | alp_len
        num_pkts = count + 2

        bit_off = 24
        comp_lens: list[int] = []
        for _ in range(count + 1):
            byte_i = bit_off // 8
            rem_b = bit_off % 8
            if byte_i + 2 > len(buf):
                return
            if rem_b <= 4:
                val = ((buf[byte_i] << 8) | buf[byte_i + 1]) >> (4 - rem_b)
            else:
                if byte_i + 3 > len(buf):
                    return
                val = ((buf[byte_i] << 16) | (buf[byte_i + 1] << 8) | buf[byte_i + 2]) >> (12 - (rem_b - 4))
            comp_lens.append(val & 0x0FFF)
            bit_off += 12

        if (count & 1) == 0:
            bit_off += 4
        hdr_size = (bit_off + 7) // 8 + sif
        addl = hdr_size - 2
        if total_payload < addl:
            return
        data_len = total_payload - addl
        if hdr_size + data_len > len(buf):
            return

        off = hdr_size
        consumed = 0
        for i in range(num_pkts):
            if i < count + 1:
                plen = comp_lens[i]
            else:
                if data_len < consumed:
                    return
                plen = data_len - consumed
            if off + plen > len(buf):
                return
            self.stats.concat_delivered += 1
            self._dispatch(ptype, buf[off : off + plen])
            off += plen
            consumed += plen

    @staticmethod
    def peek_total_size(buf: bytes) -> int:
        if len(buf) < 2:
            return 0
        alp_len = ((buf[0] & 0x07) << 8) | buf[1]
        flags = buf[0] & 0x18
        if flags == 0x18:  # concatenated
            if len(buf) < 3:
                return 0
            alp_len |= ((buf[2] >> 4) & 0x0F) << 11
            return 2 + alp_len
        if flags == 0x08:  # extended header
            if len(buf) < 3:
                return 0
            addl = buf[2]
            sif = (addl >> 1) & 1
            hef = addl & 1
            full_len = (((addl >> 3) & 0x1F) << 11) | alp_len
            hdr = 3 + sif
            if hef:
                if len(buf) < hdr + 2:
                    return 0
                hdr += 2 + buf[hdr + 1] + 1
            return hdr + full_len
        return 2 + alp_len

    def process_packet(self, pkt: bytes) -> None:
        if len(pkt) < 2:
            return
        ptype = (pkt[0] >> 5) & 0x07
        pc = (pkt[0] >> 4) & 1
        if pc:
            sc = (pkt[0] >> 3) & 1
            if sc == 0:
                self._handle_segmented(ptype, pkt)
            else:
                self._handle_concatenated(ptype, pkt)
            return

        hm = (pkt[0] >> 3) & 1
        alp_len = ((pkt[0] & 0x07) << 8) | pkt[1]
        if hm:
            if len(pkt) < 3:
                return
            addl = pkt[2]
            sif = (addl >> 1) & 1
            hef = addl & 1
            hdr_size = 3 + sif
            if hef:
                if hdr_size + 2 > len(pkt):
                    return
                hdr_size += 2 + pkt[hdr_size + 1] + 1
            alp_len = (((addl >> 3) & 0x1F) << 11) | alp_len
            if ptype != ALP_TYPE_IPV4:
                return
        else:
            hdr_size = 2
            if hdr_size - 2 >= alp_len:
                return
            alp_len = alp_len - (hdr_size - 2)

        if hdr_size > len(pkt):
            return
        self._dispatch(ptype, pkt[hdr_size : hdr_size + alp_len])

    def feed(self, buf: bytes) -> int:
        pos = 0
        n = len(buf)
        while pos < n:
            rem = buf[pos:]
            total = self.peek_total_size(rem)
            if total == 0 or total > len(rem):
                break
            self.process_packet(rem[:total])
            pos += total
        return pos


class AlpDivTsDecap:
    """Port of cxd2878_alp_feed_raw (3-byte TS header wrapping ALP stream)."""

    HDR_SIZE = 3
    PAYLOAD_SIZE = TS_PKT_SIZE - HDR_SIZE
    MAX_BUF = 16384

    def __init__(self, parser: AlpParser) -> None:
        self.parser = parser
        self._buf = bytearray()
        self._active = False
        self._raw_carry = bytearray()
        self._synced = False

    def _reset(self) -> None:
        self._buf.clear()
        self._active = False

    def _append(self, data: bytes) -> None:
        if len(self._buf) + len(data) > self.MAX_BUF:
            self.parser.stats.ts_overflow += 1
            self._reset()
            return
        self._buf.extend(data)

    def _drain(self) -> None:
        if not self._active or not self._buf:
            return
        consumed = self.parser.feed(bytes(self._buf))
        if consumed > 0:
            del self._buf[:consumed]
            if not self._buf:
                self._active = False

    def _process_ts(self, pkt: bytes) -> None:
        if pkt[0] != 0x47:
            return
        tei = bool(pkt[1] & 0x80)
        if tei:
            self.parser.stats.ts_tei += 1
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if pid == 0x1FFF:
            self.parser.stats.ts_null_skip += 1
            return
        self.parser.stats.ts_reassembled += 1
        pusi = (pkt[1] >> 6) & 1
        payload = pkt[self.HDR_SIZE :]
        if pusi:
            ptr = payload[0]
            if ptr > self.PAYLOAD_SIZE - 1:
                self.parser.stats.frame_err_pusi += 1
                ptr = self.PAYLOAD_SIZE - 1
            if self._active and ptr > 0:
                self._append(payload[1 : 1 + ptr])
                self._drain()
                if self._active:
                    self.parser.stats.frame_err_pusi += 1
            if not tei:
                self._reset()
            rem = payload[1 + ptr :]
            if rem:
                self._active = True
                self._append(rem)
                self._drain()
        elif self._active:
            self._append(payload)
            self._drain()

    def feed_raw(self, buf: bytes) -> None:
        self.parser.stats.raw_bytes_in += len(buf)
        data = self._raw_carry + buf
        pos = 0
        end = len(data)
        while pos + TS_PKT_SIZE <= end:
            if data[pos] == 0x47:
                if self._synced:
                    self._process_ts(bytes(data[pos : pos + TS_PKT_SIZE]))
                    pos += TS_PKT_SIZE
                    continue
                # Require 3 consecutive 0x47 sync bytes when acquiring lock (or accept single packet if buffer too short)
                if pos + TS_PKT_SIZE * 2 < end:
                    if data[pos + TS_PKT_SIZE] == 0x47 and data[pos + TS_PKT_SIZE * 2] == 0x47:
                        self._synced = True
                        self._process_ts(bytes(data[pos : pos + TS_PKT_SIZE]))
                        pos += TS_PKT_SIZE
                        continue
                elif pos + TS_PKT_SIZE == end:
                    self._process_ts(bytes(data[pos : pos + TS_PKT_SIZE]))
                    pos += TS_PKT_SIZE
                    continue
            if self._synced:
                self.parser.stats.ts_sync_miss += 1
                self._synced = False
            pos += 1
        self._raw_carry = bytearray(data[pos:])


def print_alp_stats(stats: AlpStats) -> None:
    print(f"  raw_bytes_in       : {stats.raw_bytes_in}")
    print(f"  ts_reassembled     : {stats.ts_reassembled}")
    print(f"  ts_null_skip       : {stats.ts_null_skip}")
    print(f"  ts_sync_miss       : {stats.ts_sync_miss}")
    print(f"  ts_tei / overflow  : {stats.ts_tei} / {stats.ts_overflow}")
    print(f"  frame_err_pusi     : {stats.frame_err_pusi}")
    print(f"  alp_ip_packets     : {stats.ip_packets} ({stats.ip_bytes} bytes)")
    print(f"  alp_seg_completed  : {stats.seg_completed} (errors={stats.seg_errors})")
    print(f"  alp_concat_deliv   : {stats.concat_delivered}")
    print(f"  alp_lls / comp_ip  : {stats.type_lls} / {stats.type_compressed_ip}")
    if stats.udp_destinations:
        print("  top UDP streams    :")
        for dst, count in stats.udp_destinations.most_common(10):
            print(f"    {dst:<22} {count} packets")
    if stats.lls_previews:
        print("  LLS previews       :")
        for prev in stats.lls_previews:
            print(f"    {prev}")


# ---------------------------------------------------------------------------
# North American VHF/UHF ATSC Channel Table (post-repack RF 2-36; optional legacy 37-69)
# ---------------------------------------------------------------------------

def na_channel_freq_hz(ch: int, allow_legacy: bool = False) -> int:
    if 2 <= ch <= 4:
        return (57 + 6 * (ch - 2)) * 1_000_000
    if 5 <= ch <= 6:
        return (79 + 6 * (ch - 5)) * 1_000_000
    if 7 <= ch <= 13:
        return (177 + 6 * (ch - 7)) * 1_000_000
    max_uhf = 69 if allow_legacy else 36
    if 14 <= ch <= max_uhf:
        return (473 + 6 * (ch - 14)) * 1_000_000
    raise ValueError(f"Unsupported North American RF channel: {ch} (valid: 2-{max_uhf})")


def atsc3_region_freq_hz(region: str, ch: int, allow_legacy: bool = False) -> tuple[int, int]:
    """Return (freq_hz, bw_mhz) for ATSC 3.0 regional channel plans (us/kr/7mhz/8mhz)."""
    reg = region.lower()
    if reg in ("us", "na"):
        return na_channel_freq_hz(ch, allow_legacy=allow_legacy), 6
    if reg == "kr":
        if 14 <= ch <= 51:
            return (473 + 6 * (ch - 14)) * 1_000_000, 6
        if 7 <= ch <= 13:
            return (177 + 6 * (ch - 7)) * 1_000_000, 6
        raise ValueError(f"Unsupported KR ATSC 3.0 RF channel: {ch} (valid: 7-13, 14-51)")
    if reg == "7mhz":
        if 5 <= ch <= 12:
            return int((177.5 + 7 * (ch - 5)) * 1_000_000), 7
        raise ValueError(f"Unsupported 7 MHz channel: {ch} (valid: 5-12)")
    if reg in ("eu", "8mhz"):
        if 21 <= ch <= 69:
            return (474 + 8 * (ch - 21)) * 1_000_000, 8
        raise ValueError(f"Unsupported 8 MHz UHF channel: {ch} (valid: 21-69)")
    raise ValueError(f"Unknown region: {region!r} (expected us/kr/7mhz/8mhz)")


def parse_channel_spec(spec: str, allow_legacy: bool = False) -> list[int]:
    channels: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            if lo > hi:
                raise ValueError(f"Invalid channel range: {part}")
            channels.extend(range(lo, hi + 1))
        else:
            channels.append(int(part))
    # Validate and deduplicate preserving order
    seen: set[int] = set()
    out: list[int] = []
    for ch in channels:
        na_channel_freq_hz(ch, allow_legacy=allow_legacy)
        if ch not in seen:
            seen.add(ch)
            out.append(ch)
    return out


# ---------------------------------------------------------------------------
# Self-test (offline verification)
# ---------------------------------------------------------------------------

def run_self_test() -> int:
    # 1. IT930x frame & checksum check
    frame = build_it930x_cmd_frame(CMD_QUERYINFO, 0x07, b"\x01")
    assert frame[0] == len(frame) - 1
    assert frame[1:4] == b"\x00\x22\x07"
    assert frame[4] == 0x01
    # Validate round-trip RX parse
    rx_body = bytes([0x07, 0x00, 0x01, 0x02, 0x03, 0x04])
    rx = bytes([len(rx_body) + 2]) + rx_body + struct.pack(">H", it930x_checksum(rx_body))
    assert parse_it930x_rx_frame(rx, 4) == b"\x01\x02\x03\x04"

    # 2. Firmware scatter parser
    fake_fw = bytes([0x03, 0x00, 0x00, 0x01, 0x00, 0x00, 0x04, 0xAA, 0xBB, 0xCC, 0xDD])
    assert parse_firmware_blocks(fake_fw) == [fake_fw]

    # 3. Sony math & IF freq constants
    assert sony_math_log10(100) == 200 or abs(sony_math_log10(100) - 200) <= 5
    assert make_iffreq_config(3.6) == 1258291
    assert make_atsc_iffreq_config(3.7) == 662140791

    # 4. ALP-div-TS + A/330 single IPv4/UDP packet round-trip
    ip_hdr = bytearray(20)
    ip_hdr[0] = 0x45
    ip_hdr[9] = 17  # UDP
    ip_hdr[12:16] = socket.inet_aton("10.0.0.1")
    ip_hdr[16:20] = socket.inet_aton("224.0.23.60")
    udp_hdr = struct.pack(">HHHH", 12345, 4937, 20, 0)
    xml = b"<SLT><Service/></SLT>"
    lls_udp_payload = b"\x01\x01\x00\x00" + xml
    ipv4_pkt = bytes(ip_hdr) + udp_hdr + lls_udp_payload
    alp_single = struct.pack(">H", len(ipv4_pkt)) + ipv4_pkt  # ptype=0, pc=0, hm=0

    # Wrap in 188-byte ALP-div-TS packet (PUSI=1, pointer=0)
    ts = bytearray(TS_PKT_SIZE)
    ts[0] = 0x47
    ts[1] = 0x40  # PUSI=1
    ts[2] = 0x00
    ts[3] = 0x00  # pointer=0
    ts[4 : 4 + len(alp_single)] = alp_single

    parser = AlpParser()
    decap = AlpDivTsDecap(parser)
    decap.feed_raw(bytes(ts))
    assert parser.stats.ts_reassembled == 1
    assert parser.stats.ip_packets == 1
    assert parser.stats.udp_destinations["224.0.23.60:4937"] == 1
    assert parser.stats.lls_previews and "<SLT>" in parser.stats.lls_previews[0]

    # 5. Concatenated ALP packet (2 small IPv4 packets)
    p1 = bytes([0x45]) + b"\x00" * 19
    p2 = bytes([0x45]) + b"\x00" * 23
    data_len = len(p1) + len(p2)
    # 2 pkts -> count=0, num_pkts=2, total_payload = data_len + 3 (addl hdr: b2 + 12b + 4b pad = 3B)
    total_payload = data_len + 3
    b0 = 0x18 | ((total_payload >> 8) & 0x07)
    b1 = total_payload & 0xFF
    b2 = ((total_payload >> 11) & 0x0F) << 4  # count=0, sif=0
    comp_len_bytes = bytes([(len(p1) >> 4) & 0xFF, (len(p1) & 0x0F) << 4])
    alp_concat = bytes([b0, b1, b2]) + comp_len_bytes + p1 + p2
    parser2 = AlpParser()
    consumed = parser2.feed(alp_concat)
    assert consumed == len(alp_concat)
    assert parser2.stats.concat_delivered == 2
    assert parser2.stats.ip_packets == 2

    # 6. North American RF channel frequency mapping
    assert na_channel_freq_hz(2) == 57_000_000
    assert na_channel_freq_hz(4) == 69_000_000
    assert na_channel_freq_hz(5) == 79_000_000
    assert na_channel_freq_hz(6) == 85_000_000
    assert na_channel_freq_hz(7) == 177_000_000
    assert na_channel_freq_hz(13) == 213_000_000
    assert na_channel_freq_hz(14) == 473_000_000
    assert na_channel_freq_hz(36) == 605_000_000
    assert parse_channel_spec("2-4,14,36") == [2, 3, 4, 14, 36]

    print("SELF-TEST PASSED (framing, checksum, fw parser, Sony math, ALP-div-TS, A/330 ALP, RF table).")
    return 0


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def cmd_probe(args) -> int:
    dev, _, usb_util = open_usb_device(args.vid, args.pid)
    bridge = IT930xBridge(dev, _import_pyusb()[0], usb_util)
    try:
        print(f"Opened {args.vid:04X}:{args.pid:04X} (read-only probe)")
        print(f"  Manufacturer : {safe_usb_string(usb_util, dev, dev.iManufacturer)!r}")
        print(f"  Product      : {safe_usb_string(usb_util, dev, dev.iProduct)!r}")
        print(f"  Serial       : {safe_usb_string(usb_util, dev, dev.iSerialNumber)!r}")
        try:
            ver = bridge.query_fw_version()
            print(f"  IT930x FW    : {bridge.fmt_fw_version(ver)} (0x{ver:08X}) "
                  f"[{'warm' if ver else 'cold boot'}]")
        except Exception as exc:
            print(f"  IT930x FW    : QUERYINFO failed: {exc}")
        return 0
    finally:
        bridge.close()


def cmd_parse_alp(path: str) -> int:
    parser = AlpParser()
    decap = AlpDivTsDecap(parser)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(URB_BUF_SIZE)
            if not chunk:
                break
            decap.feed_raw(chunk)
    print(f"ALP-div-TS summary for {path}:")
    print_alp_stats(parser.stats)
    return 0


def cmd_scan(args) -> int:
    allow_legacy = getattr(args, "allow_legacy", False)
    channels = parse_channel_spec(args.scan_channels, allow_legacy=allow_legacy)
    modes = ["atsc1", "atsc3"] if args.scan_mode == "both" else [args.scan_mode]

    dev, usb_core, usb_util = open_usb_device(args.vid, args.pid)
    bridge = IT930xBridge(dev, usb_core, usb_util)
    tuner = CXD2878Tuner(bridge)
    hits: list[dict] = []
    try:
        bridge.hw_init(fw_path=args.fw)
        tuner.init()

        for mode in modes:
            print(f"\n=== Scanning {mode.upper()} across RF {channels[0]}..{channels[-1]} ({len(channels)} ch) ===", flush=True)
            for ch in channels:
                freq = na_channel_freq_hz(ch, allow_legacy=allow_legacy)
                if mode == "atsc1":
                    tuner.tune_atsc1(freq)
                else:
                    tuner.tune_atsc3(freq, plp=None, bw_mhz=6)

                t0 = time.monotonic()
                deadline = t0 + args.scan_dwell
                best_st = None
                # Give demod a brief settle window before checking early-exit
                time.sleep(0.35)
                while True:
                    st = tuner.read_status(freq)
                    best_st = st
                    elapsed = time.monotonic() - t0
                    if st["locked"]:
                        break
                    # Early exit only if no signal / no OFDM clearly detected after settle
                    if mode == "atsc3" and st["unlockdetected"] == 1 and elapsed >= 0.9:
                        break
                    if mode == "atsc1" and st["unlockdetected"] == 1 and st["syncstat"] == 0 and elapsed >= 0.9:
                        break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.25)

                snr_s = f"{best_st['snr_db']:5.1f} dB" if best_st["snr_db"] is not None else "   N/A  "
                tag = "LOCK" if best_st["locked"] else "    "
                extra = f" plp=0x{best_st['plp_lock_mask']:X}" if mode == "atsc3" else f" vq={best_st['vqlockstat']}"
                print(
                    f"  [{tag}] {mode.upper():<5} RF{ch:02d} {freq / 1e6:5.1f} MHz | "
                    f"rssi={best_st['rssi_dbm']:6.1f} dBm | snr={snr_s} | "
                    f"sync={best_st['syncstat']} ts={best_st['tslockstat']} unlk={best_st['unlockdetected']}{extra}",
                    flush=True,
                )
                if best_st["locked"]:
                    hits.append({
                        "mode": mode,
                        "ch": ch,
                        "freq_hz": freq,
                        "rssi_dbm": best_st["rssi_dbm"],
                        "snr_db": best_st["snr_db"],
                        "plp_lock_mask": best_st["plp_lock_mask"],
                    })

        print("\n=== Scan Summary ===")
        if not hits:
            print("No locked ATSC 1.0 or ATSC 3.0 channels found.")
        else:
            for h in hits:
                snr_s = f"{h['snr_db']:.1f} dB" if h["snr_db"] is not None else "N/A"
                plp_s = f" plp_mask=0x{h['plp_lock_mask']:X}" if h["mode"] == "atsc3" else ""
                print(
                    f"  {h['mode'].upper():<5} RF{h['ch']:02d} ({h['freq_hz']} Hz / {h['freq_hz']/1e6:.1f} MHz) "
                    f"RSSI={h['rssi_dbm']:.1f} dBm SNR={snr_s}{plp_s}"
                )
        return 0
    finally:
        bridge.close()


def cmd_tuner(args) -> int:
    dev, usb_core, usb_util = open_usb_device(args.vid, args.pid)
    bridge = IT930xBridge(dev, usb_core, usb_util)
    tuner = CXD2878Tuner(bridge)
    try:
        bridge.hw_init(fw_path=args.fw)
        if args.i2c_scan:
            found = bridge.scan_i2c_bus(BOARD_I2C_BUS)
            print(f"[I2C bus {BOARD_I2C_BUS}] Responding addresses:")
            for a7 in found:
                print(f"  7-bit=0x{a7:02X}  8-bit=0x{(a7 << 1):02X}")

        chip_id = tuner.init()
        if not args.mode:
            print(f"Initialization succeeded (CXD28xx chip_id=0x{chip_id:03X}).")
            return 0

        if not args.freq:
            raise SystemExit("--freq <Hz> is required when --mode is specified.")

        if args.mode == "atsc1":
            print(f"[Tune] ATSC 1.0 (8-VSB) {args.freq} Hz ...")
            tuner.tune_atsc1(args.freq)
        else:
            plp_desc = f"PLP {args.plp}" if args.plp is not None else "all PLPs"
            print(f"[Tune] ATSC 3.0 ({args.bw} MHz, {plp_desc}) {args.freq} Hz ...")
            tuner.tune_atsc3(args.freq, plp=args.plp, bw_mhz=args.bw)

        deadline = time.monotonic() + args.lock_timeout
        locked = False
        while time.monotonic() < deadline:
            st = tuner.read_status(args.freq)
            snr_str = f"{st['snr_db']:.1f} dB" if st["snr_db"] is not None else "N/A"
            print(
                f"  locked={st['locked']} sync={st['syncstat']} tslock={st['tslockstat']} "
                f"rssi={st['rssi_dbm']:.1f} dBm snr={snr_str}"
                + (f" plp_lock=0x{st['plp_lock_mask']:X}" if args.mode == "atsc3" else "")
            )
            if st["locked"]:
                locked = True
                break
            time.sleep(0.5)

        if not locked:
            print("Warning: did not achieve lock before timeout.")
            if not args.capture_unlocked:
                return 2

        out_path = args.out or (f"capture_{args.mode}.ts")
        bridge.stage_ts_port_cfg()
        flushed = bridge.flush_ts_fifo()
        print(f"[Stream] Flushed {flushed} stale bytes; capturing {args.duration}s to {out_path} ...")

        parser = AlpParser()
        decap = AlpDivTsDecap(parser)
        total_bytes = 0
        sync_hits = 0
        sync_checks = 0
        t_end = time.monotonic() + args.duration

        with open(out_path, "wb") as out_f:
            try:
                while time.monotonic() < t_end:
                    chunk = bridge.read_ts_chunk(timeout_ms=1000)
                    if not chunk:
                        continue
                    out_f.write(chunk)
                    total_bytes += len(chunk)
                    for pos in range(0, len(chunk) - TS_PKT_SIZE + 1, TS_PKT_SIZE):
                        sync_checks += 1
                        if chunk[pos] == 0x47:
                            sync_hits += 1
                    if args.mode == "atsc3":
                        decap.feed_raw(chunk)
            except KeyboardInterrupt:
                print("\n[Stream] Interrupted by user.")

        print(f"[Done] Saved {total_bytes} bytes to {out_path} (0x47 sync: {sync_hits}/{sync_checks})")
        if args.mode == "atsc3":
            print_alp_stats(parser.stats)
        return 0
    finally:
        bridge.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="GTMEDIA HD TV Mate PoC user-space tuner (IT930x + CXD2878)")
    ap.add_argument("--vid", type=lambda x: int(x, 16), default=DEFAULT_VID, help="USB VID hex (default: 23e2)")
    ap.add_argument("--pid", type=lambda x: int(x, 16), default=DEFAULT_PID, help="USB PID hex (default: 2b02)")
    ap.add_argument("--self-test", action="store_true", help="Run offline unit tests and exit")
    ap.add_argument("--probe", action="store_true", help="Strictly read-only USB + QUERYINFO FW version check")
    ap.add_argument("--init", action="store_true", help="Initialize IT930x bridge + CXD2878 demod + ASCOT3 tuner")
    ap.add_argument("--fw", type=str, default=None, help="Path to dvb-usb-hdtvmate.fw (or dvb-usb-it9303-01.fw)")
    ap.add_argument("--i2c-scan", action="store_true", help="Scan IT930x I2C bus 3 (0x08..0x77) after init")
    ap.add_argument("--mode", choices=("atsc1", "atsc3"), default=None, help="Tuning standard")
    ap.add_argument("--freq", type=int, default=None, help="RF center frequency in Hz (e.g. 503000000)")
    ap.add_argument("--bw", type=int, choices=(6, 7, 8), default=6, help="ATSC 3.0 bandwidth MHz (default: 6)")
    ap.add_argument("--plp", type=int, default=None, help="ATSC 3.0 PLP ID 0-63 (omit for auto/all PLPs)")
    ap.add_argument("--duration", type=float, default=10.0, help="Capture duration in seconds (default: 10)")
    ap.add_argument("--lock-timeout", type=float, default=10.0, help="Lock poll timeout in seconds (default: 10)")
    ap.add_argument("--capture-unlocked", action="store_true", help="Capture stream even if lock times out")
    ap.add_argument("--out", type=str, default=None, help="Output capture path")
    ap.add_argument("--parse-alp", type=str, default=None, help="Parse an offline ALP-div-TS capture file")
    ap.add_argument("--scan", action="store_true", help="Sweep North American VHF/UHF channels for ATSC 1.0/3.0")
    ap.add_argument("--scan-channels", type=str, default="2-36", help="Channel spec, e.g. 2-36 or 7-13,14-36 (add --allow-legacy for 37-69)")
    ap.add_argument("--allow-legacy", action="store_true", help="Allow pre-repack/legacy North American UHF channels RF 37-69 (609-803 MHz)")
    ap.add_argument("--scan-mode", choices=("both", "atsc1", "atsc3"), default="both", help="Standards to scan")
    ap.add_argument("--scan-dwell", type=float, default=2.5, help="Max dwell time per channel in seconds (default: 2.5)")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()
    if args.parse_alp:
        return cmd_parse_alp(args.parse_alp)
    if args.probe:
        return cmd_probe(args)
    if args.scan:
        return cmd_scan(args)
    if args.init or args.i2c_scan or args.mode:
        return cmd_tuner(args)

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
