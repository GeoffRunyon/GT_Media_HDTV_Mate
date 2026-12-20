#!/usr/bin/env python3
"""Read-only USB descriptor and endpoint dumper for GTMEDIA HD TV Mate.

Supports:
  1. Windows native hub IOCTL probing (no WinUSB/Zadig driver required,
     strictly read-only via IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX and
     IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION).
  2. Cross-platform PyUSB / libusb fallback (Linux or Windows with WinUSB).

Usage:
  python tools/probe_usb.py
  python tools/probe_usb.py --vid 23e2 --pid 2b02 --out docs/usb_descriptors.txt
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import platform
import struct
import sys
from typing import Optional

DEFAULT_VID = 0x23E2
DEFAULT_PID = 0x2B02

USB_DESC_DEVICE = 0x01
USB_DESC_CONFIGURATION = 0x02
USB_DESC_STRING = 0x03
USB_DESC_INTERFACE = 0x04
USB_DESC_ENDPOINT = 0x05
USB_DESC_DEVICE_QUALIFIER = 0x06
USB_DESC_INTERFACE_ASSOC = 0x0B
USB_DESC_BOS = 0x0F
USB_DESC_SS_EP_COMPANION = 0x30

SPEED_NAMES = {
    0: "Low Speed (1.5 Mbps)",
    1: "Full Speed (12 Mbps)",
    2: "High Speed (480 Mbps)",
    3: "SuperSpeed (5 Gbps+)",
}

CLASS_NAMES = {
    0x00: "Defined at Interface level",
    0x02: "Communications (CDC)",
    0x08: "Mass Storage",
    0x09: "Hub",
    0x0E: "Video",
    0xEF: "Miscellaneous (IAD)",
    0xFE: "Application Specific",
    0xFF: "Vendor Specific",
}

TRANSFER_TYPES = {
    0: "Control",
    1: "Isochronous",
    2: "Bulk",
    3: "Interrupt",
}

SYNC_TYPES = {
    0: "No Synchronization",
    1: "Asynchronous",
    2: "Adaptive",
    3: "Synchronous",
}

USAGE_TYPES = {
    0: "Data",
    1: "Feedback",
    2: "Implicit Feedback Data",
    3: "Reserved",
}


def fmt_class(cls: int) -> str:
    name = CLASS_NAMES.get(cls, "Unknown")
    return f"0x{cls:02X} ({name})"


def parse_device_descriptor(raw: bytes) -> dict:
    if len(raw) < 18 or raw[1] != USB_DESC_DEVICE:
        return {}
    (
        bLength,
        bDescriptorType,
        bcdUSB,
        bDeviceClass,
        bDeviceSubClass,
        bDeviceProtocol,
        bMaxPacketSize0,
        idVendor,
        idProduct,
        bcdDevice,
        iManufacturer,
        iProduct,
        iSerialNumber,
        bNumConfigurations,
    ) = struct.unpack_from("<BBHBBBBHHHBBBB", raw, 0)
    return {
        "bLength": bLength,
        "bDescriptorType": bDescriptorType,
        "bcdUSB": bcdUSB,
        "bDeviceClass": bDeviceClass,
        "bDeviceSubClass": bDeviceSubClass,
        "bDeviceProtocol": bDeviceProtocol,
        "bMaxPacketSize0": bMaxPacketSize0,
        "idVendor": idVendor,
        "idProduct": idProduct,
        "bcdDevice": bcdDevice,
        "iManufacturer": iManufacturer,
        "iProduct": iProduct,
        "iSerialNumber": iSerialNumber,
        "bNumConfigurations": bNumConfigurations,
        "raw": raw[:18],
    }


def decode_string_descriptor(raw: bytes) -> str:
    if len(raw) < 2 or raw[1] != USB_DESC_STRING:
        return ""
    length = min(raw[0], len(raw))
    payload = raw[2:length]
    try:
        return payload.decode("utf-16le", errors="replace")
    except Exception:
        return payload.hex()


def format_config_descriptor(raw: bytes, get_string_fn) -> list[str]:
    lines: list[str] = []
    if len(raw) < 9 or raw[1] != USB_DESC_CONFIGURATION:
        return [f"  (Invalid or empty config descriptor: {raw.hex()})"]

    (
        bLength,
        bDescriptorType,
        wTotalLength,
        bNumInterfaces,
        bConfigurationValue,
        iConfiguration,
        bmAttributes,
        bMaxPower,
    ) = struct.unpack_from("<BBHBBBBB", raw, 0)

    attrs = []
    if bmAttributes & 0x40:
        attrs.append("Self-Powered")
    else:
        attrs.append("Bus-Powered")
    if bmAttributes & 0x20:
        attrs.append("Remote Wakeup")

    lines.append(f"  Configuration Descriptor (val={bConfigurationValue}):")
    lines.append(f"    wTotalLength       : {wTotalLength} bytes (captured {len(raw)})")
    lines.append(f"    bNumInterfaces     : {bNumInterfaces}")
    lines.append(f"    iConfiguration     : {iConfiguration} {repr(get_string_fn(iConfiguration)) if iConfiguration else ''}")
    lines.append(f"    bmAttributes       : 0x{bmAttributes:02X} ({', '.join(attrs)})")
    lines.append(f"    bMaxPower          : {bMaxPower * 2} mA (raw {bMaxPower})")

    offset = bLength
    limit = min(wTotalLength, len(raw))
    while offset + 2 <= limit:
        dlen = raw[offset]
        dtype = raw[offset + 1]
        if dlen == 0 or offset + dlen > limit:
            lines.append(f"    [Truncated descriptor at offset {offset}: len={dlen}, type=0x{dtype:02X}]")
            break
        desc = raw[offset : offset + dlen]
        if dtype == USB_DESC_INTERFACE and dlen >= 9:
            (
                _,
                _,
                ifnum,
                alt,
                num_eps,
                icls,
                isub,
                iprot,
                istr,
            ) = struct.unpack_from("<BBBBBBBBB", desc, 0)
            lines.append(f"    Interface Descriptor:")
            lines.append(f"      bInterfaceNumber   : {ifnum}")
            lines.append(f"      bAlternateSetting  : {alt}")
            lines.append(f"      bNumEndpoints      : {num_eps}")
            lines.append(f"      bInterfaceClass    : {fmt_class(icls)}")
            lines.append(f"      bInterfaceSubClass : 0x{isub:02X}")
            lines.append(f"      bInterfaceProtocol : 0x{iprot:02X}")
            lines.append(f"      iInterface         : {istr} {repr(get_string_fn(istr)) if istr else ''}")
        elif dtype == USB_DESC_ENDPOINT and dlen >= 7:
            _, _, ep_addr, bm_attr, w_mps, b_interval = struct.unpack_from("<BBBBHB", desc, 0)
            direction = "IN" if (ep_addr & 0x80) else "OUT"
            ep_num = ep_addr & 0x0F
            xfer = TRANSFER_TYPES[bm_attr & 0x03]
            mps_base = w_mps & 0x07FF
            add_tx = (w_mps >> 11) & 0x03
            extra = ""
            if (bm_attr & 0x03) == 1:
                extra = f", sync={SYNC_TYPES[(bm_attr >> 2) & 3]}, usage={USAGE_TYPES[(bm_attr >> 4) & 3]}"
            if add_tx:
                extra += f", {add_tx + 1} tx/uframe"
            lines.append(f"      Endpoint Descriptor:")
            lines.append(f"        bEndpointAddress : 0x{ep_addr:02X} (EP{ep_num} {direction})")
            lines.append(f"        bmAttributes     : 0x{bm_attr:02X} ({xfer}{extra})")
            lines.append(f"        wMaxPacketSize   : {mps_base} bytes (raw 0x{w_mps:04X})")
            lines.append(f"        bInterval        : {b_interval}")
        elif dtype == USB_DESC_SS_EP_COMPANION and dlen >= 6:
            _, _, max_burst, comp_attr, bytes_per_int = struct.unpack_from("<BBBBH", desc, 0)
            lines.append(
                f"        SS EP Companion  : bMaxBurst={max_burst}, bmAttributes=0x{comp_attr:02X}, "
                f"wBytesPerInterval={bytes_per_int}"
            )
        elif dtype == USB_DESC_INTERFACE_ASSOC and dlen >= 8:
            _, _, first_if, if_cnt, fcls, fsub, fprot, ifunc = struct.unpack_from("<BBBBBBBB", desc, 0)
            lines.append(
                f"    Interface Association: first={first_if}, count={if_cnt}, "
                f"class={fmt_class(fcls)}, sub=0x{fsub:02X}, prot=0x{fprot:02X}, "
                f"iFunction={ifunc}"
            )
        else:
            lines.append(f"    Descriptor type 0x{dtype:02X} (len={dlen}): {desc.hex(' ')}")
        offset += dlen

    return lines


def format_device_report(
    dev_desc: dict,
    speed_str: str,
    location: str,
    get_string_fn,
    configs: list[bytes],
    extra_lines: Optional[list[str]] = None,
) -> str:
    lines: list[str] = []
    vid = dev_desc["idVendor"]
    pid = dev_desc["idProduct"]
    bcd_usb = dev_desc["bcdUSB"]
    bcd_dev = dev_desc["bcdDevice"]

    lines.append(f"USB Device Report: {vid:04X}:{pid:04X}")
    lines.append("=" * 60)
    lines.append(f"Host OS             : {platform.platform()}")
    lines.append(f"Location / Path     : {location}")
    lines.append(f"Negotiated Speed    : {speed_str}")
    if extra_lines:
        lines.extend(extra_lines)
    lines.append("")
    lines.append("Device Descriptor:")
    lines.append(f"  Raw Bytes          : {dev_desc['raw'].hex(' ')}")
    lines.append(f"  bcdUSB             : {bcd_usb >> 8}.{(bcd_usb >> 4) & 0xF}{bcd_usb & 0xF}")
    lines.append(f"  bDeviceClass       : {fmt_class(dev_desc['bDeviceClass'])}")
    lines.append(f"  bDeviceSubClass    : 0x{dev_desc['bDeviceSubClass']:02X}")
    lines.append(f"  bDeviceProtocol    : 0x{dev_desc['bDeviceProtocol']:02X}")
    lines.append(f"  bMaxPacketSize0    : {dev_desc['bMaxPacketSize0']}")
    lines.append(f"  idVendor           : 0x{vid:04X}")
    lines.append(f"  idProduct          : 0x{pid:04X}")
    lines.append(f"  bcdDevice          : {bcd_dev >> 8}.{(bcd_dev >> 4) & 0xF}{bcd_dev & 0xF}")
    for field in ("iManufacturer", "iProduct", "iSerialNumber"):
        idx = dev_desc[field]
        s = get_string_fn(idx) if idx else ""
        lines.append(f"  {field:<18} : {idx} {repr(s) if idx else ''}")
    lines.append(f"  bNumConfigurations : {dev_desc['bNumConfigurations']}")

    for idx, cfg_raw in enumerate(configs):
        lines.append("")
        lines.append(f"Configuration [{idx}] Raw ({len(cfg_raw)} bytes):")
        lines.append(f"  {cfg_raw.hex(' ')}")
        lines.extend(format_config_descriptor(cfg_raw, get_string_fn))

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Windows SetupAPI + Hub IOCTL backend (read-only, no WinUSB required)
# ---------------------------------------------------------------------------

def probe_windows_hub_ioctl(target_vid: int, target_pid: int) -> Optional[str]:
    if sys.platform != "win32":
        return None

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InterfaceClassGuid", GUID),
            ("Flags", wintypes.DWORD),
            ("Reserved", ctypes.POINTER(wintypes.ULONG)),
        ]

    class USB_NODE_INFORMATION(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("NodeType", wintypes.DWORD),
            ("HubDescriptor", ctypes.c_ubyte * 71),
            ("HubIsBusPowered", ctypes.c_ubyte),
        ]

    class USB_DEVICE_DESCRIPTOR(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("bLength", ctypes.c_ubyte),
            ("bDescriptorType", ctypes.c_ubyte),
            ("bcdUSB", ctypes.c_ushort),
            ("bDeviceClass", ctypes.c_ubyte),
            ("bDeviceSubClass", ctypes.c_ubyte),
            ("bDeviceProtocol", ctypes.c_ubyte),
            ("bMaxPacketSize0", ctypes.c_ubyte),
            ("idVendor", ctypes.c_ushort),
            ("idProduct", ctypes.c_ushort),
            ("bcdDevice", ctypes.c_ushort),
            ("iManufacturer", ctypes.c_ubyte),
            ("iProduct", ctypes.c_ubyte),
            ("iSerialNumber", ctypes.c_ubyte),
            ("bNumConfigurations", ctypes.c_ubyte),
        ]

    class USB_NODE_CONNECTION_INFORMATION_EX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("ConnectionIndex", wintypes.ULONG),
            ("DeviceDescriptor", USB_DEVICE_DESCRIPTOR),
            ("CurrentConfigurationValue", ctypes.c_ubyte),
            ("Speed", ctypes.c_ubyte),
            ("DeviceIsHub", ctypes.c_ubyte),
            ("DeviceAddress", ctypes.c_ushort),
            ("NumberOfOpenPipes", wintypes.ULONG),
            ("ConnectionStatus", wintypes.ULONG),
        ]

    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(GUID),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE

    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(GUID),
        wintypes.DWORD,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL

    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.DeviceIoControl.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    DIGCF_PRESENT = 0x02
    DIGCF_DEVICEINTERFACE = 0x10
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_WRITE = 0x02
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    IOCTL_USB_GET_NODE_INFORMATION = 0x00220408
    IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION = 0x00220410
    IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX = 0x00220448
    IOCTL_USB_GET_NODE_CONNECTION_DRIVERKEY_NAME = 0x00220420

    # GUID_DEVINTERFACE_USB_HUB = {f18a0e88-c30c-11d0-8815-00a0c906bed8}
    hub_guid = GUID(
        0xF18A0E88,
        0xC30C,
        0x11D0,
        (ctypes.c_ubyte * 8)(0x88, 0x15, 0x00, 0xA0, 0xC9, 0x06, 0xBE, 0xD8),
    )

    def get_descriptor(hub_handle, port: int, desc_type: int, desc_index: int, lang_id: int, length: int) -> bytes:
        buf_size = 12 + length
        buf = ctypes.create_string_buffer(buf_size)
        struct.pack_into("<IBBHHH", buf, 0, port, 0x80, 0x06, (desc_type << 8) | desc_index, lang_id, length)
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            hub_handle,
            IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION,
            buf,
            buf_size,
            buf,
            buf_size,
            ctypes.byref(returned),
            None,
        )
        if not ok or returned.value <= 12:
            return b""
        return buf.raw[12 : returned.value]

    def get_node_driver_key(hub_handle, port: int) -> str:
        buf = ctypes.create_string_buffer(1024)
        struct.pack_into("<I", buf, 0, port)
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            hub_handle,
            IOCTL_USB_GET_NODE_CONNECTION_DRIVERKEY_NAME,
            buf,
            len(buf),
            buf,
            len(buf),
            ctypes.byref(returned),
            None,
        )
        if not ok or returned.value <= 8:
            return ""
        actual_len = struct.unpack_from("<I", buf.raw, 4)[0]
        raw_str = buf.raw[8 : min(returned.value, 8 + actual_len)]
        return raw_str.decode("utf-16le", errors="ignore").rstrip("\x00")

    def get_num_ports(hub_handle) -> int:
        info = USB_NODE_INFORMATION()
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            hub_handle,
            IOCTL_USB_GET_NODE_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
            None,
        )
        if not ok:
            return 16
        # HubDescriptor.bNumberOfPorts is byte index 2
        return max(int(info.HubDescriptor[2]), 1)

    hdevinfo = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(hub_guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if hdevinfo == INVALID_HANDLE_VALUE:
        raise OSError(f"SetupDiGetClassDevsW failed: {ctypes.get_last_error()}")

    try:
        idx = 0
        while True:
            ifdata = SP_DEVICE_INTERFACE_DATA()
            ifdata.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
            if not setupapi.SetupDiEnumDeviceInterfaces(
                hdevinfo, None, ctypes.byref(hub_guid), idx, ctypes.byref(ifdata)
            ):
                break
            idx += 1

            req_size = wintypes.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdevinfo, ctypes.byref(ifdata), None, 0, ctypes.byref(req_size), None
            )
            if req_size.value == 0:
                continue

            detail_buf = ctypes.create_string_buffer(req_size.value)
            cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            struct.pack_into("<I", detail_buf, 0, cb_size)
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdevinfo, ctypes.byref(ifdata), detail_buf, req_size.value, None, None
            ):
                continue
            hub_path = detail_buf.raw[4 : req_size.value].decode("utf-16le", errors="ignore").rstrip("\x00")

            hub_handle = kernel32.CreateFileW(
                hub_path, GENERIC_WRITE, FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
            )
            if hub_handle == INVALID_HANDLE_VALUE:
                continue

            try:
                num_ports = get_num_ports(hub_handle)
                for port in range(1, num_ports + 1):
                    # Allow room for up to 32 pipe entries (32 * 11 = 352 bytes)
                    conn_size = ctypes.sizeof(USB_NODE_CONNECTION_INFORMATION_EX) + 352
                    conn_buf = ctypes.create_string_buffer(conn_size)
                    struct.pack_into("<I", conn_buf, 0, port)
                    returned = wintypes.DWORD(0)
                    ok = kernel32.DeviceIoControl(
                        hub_handle,
                        IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX,
                        conn_buf,
                        conn_size,
                        conn_buf,
                        conn_size,
                        ctypes.byref(returned),
                        None,
                    )
                    if not ok:
                        continue
                    conn = USB_NODE_CONNECTION_INFORMATION_EX.from_buffer_copy(
                        conn_buf.raw[: ctypes.sizeof(USB_NODE_CONNECTION_INFORMATION_EX)]
                    )
                    if conn.ConnectionStatus != 1:  # DeviceConnected
                        continue
                    vid = conn.DeviceDescriptor.idVendor
                    pid = conn.DeviceDescriptor.idProduct
                    if vid != target_vid or pid != target_pid:
                        continue

                    raw_dev = bytes(conn_buf.raw[4:22])
                    dev_desc = parse_device_descriptor(raw_dev)
                    # Also attempt direct descriptor read from node connection
                    direct_dev = get_descriptor(hub_handle, port, USB_DESC_DEVICE, 0, 0, 18)
                    if len(direct_dev) >= 18:
                        dev_desc = parse_device_descriptor(direct_dev)

                    # Read supported language IDs
                    lang_raw = get_descriptor(hub_handle, port, USB_DESC_STRING, 0, 0, 255)
                    lang_ids = []
                    if len(lang_raw) >= 4 and lang_raw[1] == USB_DESC_STRING:
                        for off in range(2, min(lang_raw[0], len(lang_raw)) - 1, 2):
                            lang_ids.append(struct.unpack_from("<H", lang_raw, off)[0])
                    lang_id = lang_ids[0] if lang_ids else 0x0409

                    str_cache: dict[int, str] = {}

                    def get_string(sidx: int) -> str:
                        if sidx == 0:
                            return ""
                        if sidx not in str_cache:
                            sraw = get_descriptor(hub_handle, port, USB_DESC_STRING, sidx, lang_id, 255)
                            str_cache[sidx] = decode_string_descriptor(sraw)
                        return str_cache[sidx]

                    configs: list[bytes] = []
                    for cidx in range(dev_desc["bNumConfigurations"]):
                        hdr = get_descriptor(hub_handle, port, USB_DESC_CONFIGURATION, cidx, 0, 9)
                        if len(hdr) >= 4:
                            total_len = struct.unpack_from("<H", hdr, 2)[0]
                            full_cfg = get_descriptor(hub_handle, port, USB_DESC_CONFIGURATION, cidx, 0, total_len)
                            configs.append(full_cfg if full_cfg else hdr)
                        else:
                            configs.append(hdr)

                    extra = [
                        f"Hub Port            : Port #{port}",
                        f"USB Device Address  : {conn.DeviceAddress}",
                        f"Current Config Val  : {conn.CurrentConfigurationValue}",
                        f"NumberOfOpenPipes   : {conn.NumberOfOpenPipes}",
                        f"Supported LangIDs   : {', '.join(f'0x{l:04X}' for l in lang_ids) if lang_ids else 'unavailable'}",
                        f"Driver Key Name     : {get_node_driver_key(hub_handle, port) or '(none bound)'}",
                        "Enumeration Method  : Windows Hub IOCTL (read-only)",
                    ]

                    # Optional Device Qualifier (USB 2.0) / BOS descriptor (USB 2.1+)
                    dq = get_descriptor(hub_handle, port, USB_DESC_DEVICE_QUALIFIER, 0, 0, 10)
                    if dq:
                        extra.append(f"Device Qualifier    : {dq.hex(' ')}")
                    if dev_desc["bcdUSB"] >= 0x0201:
                        bos_hdr = get_descriptor(hub_handle, port, USB_DESC_BOS, 0, 0, 5)
                        if len(bos_hdr) >= 4:
                            bos_len = struct.unpack_from("<H", bos_hdr, 2)[0]
                            bos = get_descriptor(hub_handle, port, USB_DESC_BOS, 0, 0, bos_len)
                            extra.append(f"BOS Descriptor      : {bos.hex(' ') if bos else bos_hdr.hex(' ')}")

                    speed_str = SPEED_NAMES.get(conn.Speed, f"Unknown ({conn.Speed})")
                    return format_device_report(dev_desc, speed_str, hub_path, get_string, configs, extra)
            finally:
                kernel32.CloseHandle(hub_handle)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdevinfo)

    return None


# ---------------------------------------------------------------------------
# Cross-platform PyUSB / libusb fallback
# ---------------------------------------------------------------------------

def probe_pyusb(target_vid: int, target_pid: int) -> Optional[str]:
    try:
        import usb.core
        import usb.util
    except ImportError:
        return None

    dev = usb.core.find(idVendor=target_vid, idProduct=target_pid)
    if dev is None:
        return None

    speed_map = {1: 0, 2: 1, 3: 2, 4: 3, 5: 3}
    speed_attr = getattr(dev, "speed", None)
    speed_str = SPEED_NAMES.get(speed_map.get(speed_attr, -1), f"libusb speed={speed_attr}")

    dev_desc = {
        "bcdUSB": dev.bcdUSB,
        "bDeviceClass": dev.bDeviceClass,
        "bDeviceSubClass": dev.bDeviceSubClass,
        "bDeviceProtocol": dev.bDeviceProtocol,
        "bMaxPacketSize0": dev.bMaxPacketSize0,
        "idVendor": dev.idVendor,
        "idProduct": dev.idProduct,
        "bcdDevice": dev.bcdDevice,
        "iManufacturer": dev.iManufacturer,
        "iProduct": dev.iProduct,
        "iSerialNumber": dev.iSerialNumber,
        "bNumConfigurations": dev.bNumConfigurations,
        "raw": bytes(
            struct.pack(
                "<BBHBBBBHHHBBBB",
                18,
                USB_DESC_DEVICE,
                dev.bcdUSB,
                dev.bDeviceClass,
                dev.bDeviceSubClass,
                dev.bDeviceProtocol,
                dev.bMaxPacketSize0,
                dev.idVendor,
                dev.idProduct,
                dev.bcdDevice,
                dev.iManufacturer,
                dev.iProduct,
                dev.iSerialNumber,
                dev.bNumConfigurations,
            )
        ),
    }

    def get_string(idx: int) -> str:
        if idx == 0:
            return ""
        try:
            return usb.util.get_string(dev, idx) or ""
        except Exception as exc:
            return f"<unreadable: {exc}>"

    configs: list[bytes] = []
    for cfg in dev:
        try:
            raw_cfg = bytes(dev.ctrl_transfer(0x80, 0x06, (USB_DESC_CONFIGURATION << 8) | (cfg.index), 0, cfg.wTotalLength))
            configs.append(raw_cfg)
        except Exception:
            configs.append(b"")

    location = f"bus={getattr(dev, 'bus', '?')} address={getattr(dev, 'address', '?')}"
    return format_device_report(
        dev_desc, speed_str, location, get_string, configs, ["Enumeration Method  : PyUSB / libusb"]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only USB descriptor dumper.")
    parser.add_argument("--vid", type=lambda x: int(x, 16), default=DEFAULT_VID, help="USB VID in hex (default: 23e2)")
    parser.add_argument("--pid", type=lambda x: int(x, 16), default=DEFAULT_PID, help="USB PID in hex (default: 2b02)")
    parser.add_argument("--out", type=str, default=None, help="Optional output file path")
    args = parser.parse_args()

    report: Optional[str] = None
    if sys.platform == "win32":
        report = probe_windows_hub_ioctl(args.vid, args.pid)
    if report is None:
        report = probe_pyusb(args.vid, args.pid)

    if report is None:
        print(f"Device {args.vid:04X}:{args.pid:04X} not found (or requires WinUSB/libusb backend).", file=sys.stderr)
        return 1

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
