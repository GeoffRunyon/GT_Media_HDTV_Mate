#!/usr/bin/env python3
"""Minimal Silicondust HDHomeRun UDP discovery responder (port 65001).

Allows Plex, Jellyfin, Kodi, Channels DVR, and `hdhomerun_config discover`
to auto-discover the GTMEDIA HD TV Mate HTTP daemon on the local network.
"""

from __future__ import annotations

import socket
import struct
import threading
from typing import Optional
import zlib

HDHR_DISCOVER_UDP_PORT = 65001
HDHR_TYPE_DISCOVER_REQ = 0x0002
HDHR_TYPE_DISCOVER_RPY = 0x0003

HDHR_TAG_DEVICE_TYPE = 0x01
HDHR_TAG_DEVICE_ID = 0x02
HDHR_TAG_TUNER_COUNT = 0x10
HDHR_TAG_BASE_URL = 0x2A
HDHR_TAG_LINEUP_URL = 0x27

HDHR_DEVICE_TYPE_TUNER = 0x00000001


def _tlv(tag: int, val: bytes) -> bytes:
    if len(val) > 127:
        raise ValueError("TLV > 127 bytes not supported")
    return bytes([tag, len(val)]) + val


def build_discover_reply(device_id_hex: str, tuner_count: int, base_url: str) -> bytes:
    dev_id_int = int(device_id_hex, 16) & 0xFFFFFFFF
    payload = (
        _tlv(HDHR_TAG_DEVICE_TYPE, struct.pack(">I", HDHR_DEVICE_TYPE_TUNER))
        + _tlv(HDHR_TAG_DEVICE_ID, struct.pack(">I", dev_id_int))
        + _tlv(HDHR_TAG_TUNER_COUNT, bytes([tuner_count & 0xFF]))
        + _tlv(HDHR_TAG_BASE_URL, base_url.encode("ascii"))
        + _tlv(HDHR_TAG_LINEUP_URL, f"{base_url}/lineup.json".encode("ascii"))
    )
    frame = struct.pack(">HH", HDHR_TYPE_DISCOVER_RPY, len(payload)) + payload
    # HDHomeRun uses standard IEEE 802.3 CRC-32 little-endian trailer
    crc = zlib.crc32(frame) & 0xFFFFFFFF
    return frame + struct.pack("<I", crc)


def build_discover_request() -> bytes:
    payload = _tlv(HDHR_TAG_DEVICE_TYPE, struct.pack(">I", HDHR_DEVICE_TYPE_TUNER))
    frame = struct.pack(">HH", HDHR_TYPE_DISCOVER_REQ, len(payload)) + payload
    crc = zlib.crc32(frame) & 0xFFFFFFFF
    return frame + struct.pack("<I", crc)


def _pick_local_ip_for(peer_ip: str, bind_host: str) -> str:
    if peer_ip.startswith("127.") or bind_host.startswith("127."):
        return "127.0.0.1"
    if bind_host not in ("0.0.0.0", ""):
        return bind_host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((peer_ip, 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class HdhrDiscoveryServer:
    def __init__(
        self,
        device_id_hex: str,
        http_port: int,
        bind_host: str = "127.0.0.1",
        udp_port: int = HDHR_DISCOVER_UDP_PORT,
        tuner_count: int = 1,
    ) -> None:
        self.device_id_hex = device_id_hex
        self.http_port = http_port
        self.bind_host = bind_host
        self.udp_port = udp_port
        self.tuner_count = tuner_count
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_host, self.udp_port))
            sock.settimeout(0.5)
        except OSError:
            return False
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(1500)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 8:
                continue
            ptype, plen = struct.unpack_from(">HH", data, 0)
            if ptype != HDHR_TYPE_DISCOVER_REQ or 4 + plen + 4 > len(data):
                continue
            frame = data[: 4 + plen]
            rx_crc = struct.unpack_from("<I", data, 4 + plen)[0]
            if (zlib.crc32(frame) & 0xFFFFFFFF) != rx_crc:
                continue
            local_ip = _pick_local_ip_for(addr[0], self.bind_host)
            base_url = f"http://{local_ip}:{self.http_port}"
            reply = build_discover_reply(self.device_id_hex, self.tuner_count, base_url)
            try:
                self._sock.sendto(reply, addr)
            except OSError:
                pass


def run_self_test() -> int:
    srv = HdhrDiscoveryServer("23E22B02", http_port=5004, bind_host="127.0.0.1", udp_port=0)
    assert srv.start()
    udp_port = srv._sock.getsockname()[1]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as c:
            c.settimeout(2.0)
            c.sendto(build_discover_request(), ("127.0.0.1", udp_port))
            rpy, _ = c.recvfrom(1500)
        ptype, plen = struct.unpack_from(">HH", rpy, 0)
        assert ptype == HDHR_TYPE_DISCOVER_RPY
        frame = rpy[: 4 + plen]
        assert (zlib.crc32(frame) & 0xFFFFFFFF) == struct.unpack_from("<I", rpy, 4 + plen)[0]
        assert b"http://127.0.0.1:5004/lineup.json" in frame
    finally:
        srv.stop()
    print("HDHR UDP DISCOVERY SELF-TEST PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_self_test())
