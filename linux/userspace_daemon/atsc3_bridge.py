#!/usr/bin/env python3
"""ATSC 3.0 ALP-div-TS -> ROUTE/DASH, LLS, PCAP, and UDP/multicast relay bridge.

Pure Python stdlib module layered on top of `tools/poc_tuner.py`.
Handles:
  - A/331 LLS tables (`0x01` SLT, `0x02` RRT, `0x03` SystemTime, `0x04` AEAT,
    `0x05` OnscreenMessageNotification, `0x06` CDT, `0xFE` multi-table gzip) with structured JSON parsers
  - A/330 ALP-LLS LMT (`0x01`) multicast IP -> PLP ID mapping + IPv4/IPv6 UDP dispatch
  - A/331 ROUTE/LCT (RFC 5651) packet parsing & byte-range object reassembly
    (`EXT_FDT` 0xC0, `EXT_TOL24` 0xC2, `EXT_TOL48` 0x43, half-word `h_flag`, 32-bit `start_offset`)
  - OMA-BCAST ESG XML fragment parsing (`<Service>`, `<Content>`, `<ScheduleEvent>`) -> XMLTV merge
  - Lightweight MMT/MMTP packet header detection & stats (`slsProtocol=2`)
  - EFDT (`<FDT-Instance>`) / S-TSID / multipart MIME metadata extraction
  - Live `DLT_RAW` (101) pcap streaming (pipe directly to Wireshark/tshark)
  - Optional UDP unicast relay (loopback-safe default) or TTL=1 multicast relay

Usage (offline inspection of a captured ALP-div-TS file):
  python linux/userspace_daemon/atsc3_bridge.py --self-test
  python linux/userspace_daemon/atsc3_bridge.py --input docs/captures/capture_atsc3_rf14.ts
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass, field
from email import policy as email_policy
from email.parser import BytesParser
import gzip
import os
import re
import socket
import struct
import sys
import threading
import time
from typing import Callable, Optional
import xml.etree.ElementTree as ET

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_TOOLS_DIR = os.path.join(_REPO_ROOT, "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

import poc_tuner as core  # noqa: E402

PCAP_MAGIC_US = 0xA1B2C3D4
PCAP_LINKTYPE_RAW_IP = 101

MAX_CACHE_BYTES_DEFAULT = 32 * 1024 * 1024  # 32 MiB cap
MAX_OBJECTS_DEFAULT = 256
MAX_SINGLE_OBJ_BYTES = 8 * 1024 * 1024      # 8 MiB per object

LLS_TABLE_NAMES = {
    0x01: "slt",
    0x02: "rrt",
    0x03: "system_time",
    0x04: "aeat",
    0x05: "onscreen_msg",
    0x06: "cdt",
    0xFE: "multi",
}


# ---------------------------------------------------------------------------
# PCAP (DLT_RAW = 101) framing helpers
# ---------------------------------------------------------------------------

def pcap_global_header(snaplen: int = 65535) -> bytes:
    """Return 24-byte libpcap global header (little-endian, microsecond, RAW IP)."""
    return struct.pack("<IHHiIII", PCAP_MAGIC_US, 2, 4, 0, 0, snaplen, PCAP_LINKTYPE_RAW_IP)


def pcap_packet_record(ipv4_bytes: bytes, ts: Optional[float] = None) -> bytes:
    if ts is None:
        ts = time.time()
    sec = int(ts)
    usec = int((ts - sec) * 1_000_000)
    n = len(ipv4_bytes)
    return struct.pack("<IIII", sec, usec, n, n) + ipv4_bytes


# ---------------------------------------------------------------------------
# LCT / ROUTE (RFC 5651 + ATSC A/331) parser
# ---------------------------------------------------------------------------

@dataclass
class LctPacket:
    cci: int
    tsi: int
    toi: int
    codepoint: int
    psi: int
    close_session: bool
    close_object: bool
    fdt_id: Optional[int]
    tol: Optional[int]
    start_offset: int
    payload: bytes


def parse_lct_packet(udp_payload: bytes) -> Optional[LctPacket]:
    """Parse an ATSC 3.0 ROUTE/LCT UDP payload (returns None if not V=1 LCT)."""
    if len(udp_payload) < 16:
        return None
    b0, b1, hdr_words, cp = udp_payload[0], udp_payload[1], udp_payload[2], udp_payload[3]
    version = (b0 >> 4) & 0x0F
    if version != 1:
        return None
    c_flag = (b0 >> 2) & 0x03
    psi = b0 & 0x03
    s_flag = (b1 >> 7) & 0x01
    o_flag = (b1 >> 5) & 0x03
    h_flag = (b1 >> 4) & 0x01
    close_session = bool((b1 >> 1) & 0x01)
    close_object = bool(b1 & 0x01)

    hdr_len = hdr_words * 4
    if hdr_len < 4 or hdr_len > len(udp_payload):
        return None

    pos = 4
    cci_len = {0: 4, 1: 8, 2: 12, 3: 16}[c_flag]
    if pos + cci_len > hdr_len:
        return None
    cci = int.from_bytes(udp_payload[pos : pos + cci_len], "big")
    pos += cci_len

    tsi_len = (4 if s_flag else 0) + (2 if h_flag else 0)
    if pos + tsi_len > hdr_len:
        return None
    tsi = int.from_bytes(udp_payload[pos : pos + tsi_len], "big") if tsi_len else 0
    pos += tsi_len

    toi_len = ({0: 0, 1: 4, 2: 8, 3: 12}[o_flag]) + (2 if h_flag else 0)
    if pos + toi_len > hdr_len:
        return None
    toi = int.from_bytes(udp_payload[pos : pos + toi_len], "big") if toi_len else 0
    pos += toi_len

    # Header extensions (RFC 5651 §5.1.2)
    fdt_id: Optional[int] = None
    tol: Optional[int] = None
    while pos + 4 <= hdr_len:
        het = udp_payload[pos]
        if het >= 128:
            ext_val = int.from_bytes(udp_payload[pos + 1 : pos + 4], "big")
            if het == 0xC0:  # EXT_FDT (24-bit)
                fdt_id = ext_val
            elif het == 0xC2:  # EXT_TOL24 (24-bit total object length)
                tol = ext_val
            pos += 4
        else:
            hel = udp_payload[pos + 1]
            ext_bytes = hel * 4
            if ext_bytes < 4 or pos + ext_bytes > hdr_len:
                break
            if het == 0x43 and ext_bytes >= 8:  # EXT_TOL48
                tol = int.from_bytes(udp_payload[pos + 2 : pos + 8], "big")
            pos += ext_bytes

    # A/331 ROUTE payload starts with 32-bit start_offset
    if hdr_len + 4 > len(udp_payload):
        return None
    start_offset = struct.unpack_from(">I", udp_payload, hdr_len)[0]
    payload = udp_payload[hdr_len + 4 :]

    return LctPacket(
        cci=cci,
        tsi=tsi,
        toi=toi,
        codepoint=cp,
        psi=psi,
        close_session=close_session,
        close_object=close_object,
        fdt_id=fdt_id,
        tol=tol,
        start_offset=start_offset,
        payload=payload,
    )


# ---------------------------------------------------------------------------
# LMT (A/330 Table 6.2) & Route FDT/Multipart helpers
# ---------------------------------------------------------------------------

def parse_lmt_mappings(payload: bytes) -> dict[str, int]:
    """Extract dst_ip -> plp_id mapping from ALP-LLS LMT payload (after 5-byte sig hdr)."""
    mapping: dict[str, int] = {}
    if len(payload) < 3:
        return mapping
    num_plps = ((payload[0] >> 2) & 0x3F) + 1
    pos = 1
    for _ in range(num_plps):
        if pos + 2 > len(payload):
            break
        plp_id = (payload[pos] >> 2) & 0x3F
        num_mc = payload[pos + 1]
        pos += 2
        for _ in range(num_mc):
            if pos + 8 > len(payload):
                return mapping
            # A/330 Table 6.2: src_ip(4) + dst_ip(4) + src_port(2) + dst_port(2) + flags(1)
            dst_ip = socket.inet_ntoa(payload[pos + 4 : pos + 8])
            mapping[dst_ip] = plp_id
            if pos + 13 > len(payload):
                return mapping
            flags = payload[pos + 12]
            pos += 13
            # Optional SID_flag (bit 7 = 0x80 -> 1 byte) and compressed_flag (bit 6 = 0x40 -> 1 byte context_id)
            if flags & 0x80:
                pos += 1
            if flags & 0x40:
                pos += 1
    return mapping


def _guess_content_type(name: str, data: bytes) -> str:
    lower = name.lower()
    if lower.endswith(".mpd"):
        return "application/dash+xml"
    if lower.endswith(".m4s") or lower.endswith(".mp4"):
        return "video/mp4"
    if lower.endswith(".xml") or data.lstrip()[:5] == b"<?xml":
        return "application/xml; charset=utf-8"
    if data.startswith(b"Content-Type:") or data.startswith(b"MIME-Version:"):
        return "multipart/related; charset=utf-8"
    if data[:2] == b"\x1f\x8b":
        return "application/gzip"
    return "application/octet-stream"


def _parse_fdt_locations(xml_bytes: bytes) -> dict[int, str]:
    locs: dict[int, str] = {}
    try:
        root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
    except ET.ParseError:
        return locs
    for elem in root.iter():
        if elem.tag.endswith("File"):
            toi_s = elem.attrib.get("TOI")
            loc = elem.attrib.get("Content-Location")
            if toi_s and loc:
                try:
                    locs[int(toi_s)] = loc
                except ValueError:
                    pass
    return locs


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ranges.sort()
    merged = [ranges[0]]
    for s, e in ranges[1:]:
        ls, le = merged[-1]
        if s <= le:
            merged[-1] = (ls, max(le, e))
        else:
            merged.append((s, e))
    return merged


def unpack_multipart_sls(raw: bytes, _depth: int = 0) -> dict[str, tuple[bytes, str]]:
    """Recursively unpack ATSC 3.0 multipart/related or multipart/signed SLS."""
    if _depth > 3 or not raw:
        return {}
    head = raw[:256]
    if b"multipart/" not in head.lower() and b"MIME-Version:" not in head:
        return {}
    try:
        msg = BytesParser(policy=email_policy.default).parsebytes(raw)
    except Exception:
        return {}
    if not msg.is_multipart():
        return {}
    parts: dict[str, tuple[bytes, str]] = {}
    for part in msg.iter_parts():
        ctype = part.get_content_type() or "application/octet-stream"
        payload = part.get_payload(decode=True)
        if not payload:
            # Handle nested multipart/related inside multipart/signed
            raw_part = part.as_bytes()
            if ctype.startswith("multipart/"):
                parts.update(unpack_multipart_sls(raw_part, _depth + 1))
            continue
        if ctype.startswith("multipart/"):
            parts.update(unpack_multipart_sls(part.as_bytes(), _depth + 1))
            continue
        loc = part.get("Content-Location") or part.get_filename() or ""
        if not loc:
            if "route-s-tsid" in ctype:
                loc = "stsid.xml"
            elif "route-usd" in ctype:
                loc = "usbd.xml"
            elif "dash+xml" in ctype:
                loc = "manifest.mpd"
            elif "held" in ctype:
                loc = "held.xml"
            elif "mbms-envelope" in ctype:
                loc = "envelope.xml"
            else:
                loc = f"part_{len(parts)}.bin"
        parts[loc] = (payload, ctype)
    return parts


def parse_stsid_tsi_map(xml_bytes: bytes) -> dict[int, dict]:
    """Extract TSI -> metadata (content_type, fdt_locations) from S-TSID XML."""
    out: dict[int, dict] = {}
    try:
        root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
    except ET.ParseError:
        return out
    for elem in root.iter():
        if not elem.tag.endswith("LS"):
            continue
        tsi_s = elem.attrib.get("tsi")
        if not tsi_s:
            continue
        try:
            tsi = int(tsi_s)
        except ValueError:
            continue
        ctype = ""
        files: list[str] = []
        for ch in elem.iter():
            if ch.tag.endswith("Payload"):
                if ch.attrib.get("contentType"):
                    ctype = ch.attrib["contentType"]
            elif ch.tag.endswith("EFDT") or ch.tag.endswith("File"):
                cl = ch.attrib.get("Content-Location")
                if cl:
                    files.append(cl)
        out[tsi] = {"content_type": ctype, "files": files}
    return out


# ---------------------------------------------------------------------------
# Reassembled ROUTE Object
# ---------------------------------------------------------------------------

@dataclass
class RouteObject:
    dst_key: str
    dst_ip: str
    dst_port: int
    tsi: int
    toi: int
    tol: Optional[int] = None
    codepoint: int = 0
    content_location: Optional[str] = None
    data: bytearray = field(default_factory=bytearray)
    ranges: list[tuple[int, int]] = field(default_factory=list)
    packets: int = 0
    complete: bool = False
    updated_at: float = field(default_factory=time.time)

    def add_chunk(self, offset: int, chunk: bytes, tol: Optional[int], close_obj: bool) -> bool:
        """Write chunk at offset; returns True on transition to complete."""
        if tol is not None and (self.tol is None or tol > self.tol):
            self.tol = tol
        end = offset + len(chunk)
        if end > MAX_SINGLE_OBJ_BYTES:
            return False
        if end > len(self.data):
            self.data.extend(b"\x00" * (end - len(self.data)))
        self.data[offset:end] = chunk
        self.ranges = _merge_ranges(self.ranges + [(offset, end)])
        self.packets += 1
        self.updated_at = time.time()

        was_complete = self.complete
        if self.tol is not None and len(self.ranges) == 1 and self.ranges[0][0] == 0 and self.ranges[0][1] >= self.tol:
            if len(self.data) > self.tol:
                del self.data[self.tol :]
            self.complete = True
        elif close_obj and len(self.ranges) == 1 and self.ranges[0][0] == 0:
            self.complete = True
        return (not was_complete) and self.complete

    @property
    def bytes_received(self) -> int:
        return sum(e - s for s, e in self.ranges)

    @property
    def display_name(self) -> str:
        if self.content_location:
            return self.content_location
        if self.tsi == 0 and self.toi == 0:
            return f"fdt_tsi0_toi0.xml"
        return f"tsi{self.tsi}_toi{self.toi}.bin"

    def to_summary(self) -> dict:
        return {
            "dst": self.dst_key,
            "tsi": self.tsi,
            "toi": self.toi,
            "name": self.display_name,
            "tol": self.tol,
            "received": self.bytes_received,
            "packets": self.packets,
            "complete": self.complete,
            "content_type": _guess_content_type(self.display_name, bytes(self.data[:64])),
        }


# ---------------------------------------------------------------------------
# Optional UDP / Multicast Relay
# ---------------------------------------------------------------------------

class UdpRelay:
    """Relays decapsulated ATSC 3.0 UDP payloads (unicast target or TTL=1 multicast)."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.multicast_mode = (target.lower() == "multicast")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.dst_host = ""
        self.dst_port = 0
        self.packets_sent = 0
        self.bytes_sent = 0

        if self.multicast_mode:
            # Strict local-subnet TTL=1 so relayed traffic never escapes the LAN
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("B", 1))
        else:
            host_s, port_s = target.rsplit(":", 1)
            self.dst_host = host_s.strip("[]")
            self.dst_port = int(port_s)

    def send(self, dst_ip: str, dst_port: int, payload: bytes) -> None:
        try:
            if self.multicast_mode:
                self.sock.sendto(payload, (dst_ip, dst_port))
            else:
                self.sock.sendto(payload, (self.dst_host, self.dst_port))
            self.packets_sent += 1
            self.bytes_sent += len(payload)
        except OSError:
            pass

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Structured LLS parsers (SystemTime 0x04, RRT 0x03, AEAT 0x05), MMTP, & ESG
# ---------------------------------------------------------------------------

def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_lls_system_time(xml_text: str) -> Optional[dict]:
    """Parse A/331 LLS SystemTime (0x04) XML."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    if _local_tag(root.tag) != "SystemTime":
        return None
    a = root.attrib
    return {
        "current_utc_offset_s": int(a["currentUtcOffset"]) if a.get("currentUtcOffset", "").lstrip("-").isdigit() else None,
        "ptp_prepend": int(a["ptpPrepend"]) if a.get("ptpPrepend", "").isdigit() else None,
        "leap59": a.get("leap59", "false").lower() == "true",
        "leap61": a.get("leap61", "false").lower() == "true",
        "utc_local_offset": a.get("utcLocalOffset"),
        "ds_status": a.get("dsStatus", "false").lower() == "true",
        "ds_day_of_month": int(a["dsDayOfMonth"]) if a.get("dsDayOfMonth", "").isdigit() else None,
        "ds_hour": int(a["dsHour"]) if a.get("dsHour", "").isdigit() else None,
        "time_source": a.get("timeSource"),
    }


def parse_lls_rrt(xml_text: str) -> list[dict]:
    """Parse A/331 LLS RRT (0x03) XML."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    regions: list[dict] = []
    for elem in root.iter():
        if _local_tag(elem.tag) != "RatingRegion":
            continue
        rname = ""
        dims: list[dict] = []
        for ch in elem:
            lt = _local_tag(ch.tag)
            if lt == "Name" and ch.text:
                rname = ch.text.strip()
            elif lt == "RatingDimension":
                dname = ch.attrib.get("name", "")
                vals = [
                    {
                        "abbr": v.attrib.get("abbrValue", ""),
                        "full": v.attrib.get("value", "") or (v.text or "").strip(),
                    }
                    for v in ch
                    if _local_tag(v.tag) == "RatingValue"
                ]
                dims.append({"name": dname, "values": vals})
        regions.append({"region": elem.attrib.get("ratingRegion"), "name": rname, "dimensions": dims})
    return regions


def parse_lls_aeat(xml_text: str) -> list[dict]:
    """Parse A/331 LLS AEAT (0x05) Advanced Emergency Alerting XML."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    alerts: list[dict] = []
    for aea in root.iter():
        if _local_tag(aea.tag) != "AEA":
            continue
        header_text = ""
        aea_text = ""
        effective = None
        expires = None
        event_code = None
        media_urls: list[str] = []
        for sub in aea.iter():
            lt = _local_tag(sub.tag)
            if lt == "Header":
                effective = sub.attrib.get("effective")
                expires = sub.attrib.get("expires")
                header_text = (sub.text or "").strip()
            elif lt == "EventCode" and sub.text:
                event_code = sub.text.strip()
            elif lt == "AEAText" and sub.text and not aea_text:
                aea_text = sub.text.strip()
            elif lt == "Media" and sub.attrib.get("url"):
                media_urls.append(sub.attrib["url"])
        alerts.append({
            "standard": "atsc3-aeat",
            "aea_id": aea.attrib.get("aeaId"),
            "issuer": aea.attrib.get("issuer"),
            "audience": aea.attrib.get("audience"),
            "aea_type": aea.attrib.get("aeaType"),
            "priority": int(aea.attrib["priority"]) if aea.attrib.get("priority", "").isdigit() else None,
            "wakeup": aea.attrib.get("wakeup", "false").lower() == "true",
            "event_code": event_code,
            "effective": effective,
            "expires": expires,
            "header": header_text,
            "text": aea_text,
            "media_urls": media_urls,
        })
    return alerts


def parse_mmtp_header(udp_payload: bytes) -> Optional[dict]:
    """Lightweight RFC/ISO 23008-1 MMTP packet header detector (V=0)."""
    if len(udp_payload) < 16:
        return None
    b0 = udp_payload[0]
    version = (b0 >> 6) & 0x03
    if version != 0:
        return None
    pkt_type = udp_payload[1] & 0x3F
    if pkt_type not in (0x00, 0x02):
        return None
    packet_id = struct.unpack_from(">H", udp_payload, 2)[0]
    timestamp = struct.unpack_from(">I", udp_payload, 4)[0]
    seq_num = struct.unpack_from(">I", udp_payload, 8)[0]
    return {"packet_type": pkt_type, "packet_id": packet_id, "timestamp": timestamp, "sequence_number": seq_num}


def parse_esg_xml(xml_text: str) -> dict:
    """Extract OMA-BCAST ESG Service/Content/ScheduleEvent fragments."""
    services: dict[str, str] = {}
    contents: dict[str, dict] = {}
    schedules: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {"services": services, "contents": contents, "schedules": schedules}
    for elem in root.iter():
        lt = _local_tag(elem.tag)
        if lt == "Service":
            sid = elem.attrib.get("id") or elem.attrib.get("globalServiceID") or ""
            name = ""
            for ch in elem.iter():
                if _local_tag(ch.tag) == "Name" and ch.text:
                    name = ch.text.strip()
                    break
            if sid and name:
                services[sid] = name
        elif lt == "Content":
            cid = elem.attrib.get("id") or elem.attrib.get("globalContentID") or ""
            title = ""
            desc = ""
            rating = ""
            for ch in elem.iter():
                clt = _local_tag(ch.tag)
                if clt == "Name" and ch.text and not title:
                    title = ch.text.strip()
                elif clt == "Description" and ch.text and not desc:
                    desc = ch.text.strip()
                elif clt == "ParentalRating" and ch.text and not rating:
                    rating = ch.text.strip()
            if cid and title:
                contents[cid] = {"title": title, "desc": desc, "rating": rating}
        elif lt == "ScheduleEvent":
            sref = elem.attrib.get("serviceIDRef") or ""
            cref = elem.attrib.get("contentIDRef") or ""
            start_s = ""
            dur_s = ""
            for ch in elem.iter():
                clt = _local_tag(ch.tag)
                if clt == "StartTime" and ch.text:
                    start_s = ch.text.strip()
                elif clt == "Duration" and ch.text:
                    dur_s = ch.text.strip()
            if sref and cref and start_s:
                schedules.append({"service_ref": sref, "content_ref": cref, "start_iso": start_s, "duration_iso": dur_s})
    return {"services": services, "contents": contents, "schedules": schedules}


def _parse_iso_duration_s(dur_iso: str) -> int:
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", dur_iso or "")
    if not m:
        return 1800
    return max(60, int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0))


def _strip_ipv6_ext_headers(pkt: bytes) -> tuple[int, int]:
    """Return (next_header, payload_offset) after IPv6 fixed + extension headers."""
    if len(pkt) < 40:
        return 0, len(pkt)
    nh = pkt[6]
    off = 40
    for _ in range(8):
        if nh in (0, 43, 60):
            if off + 2 > len(pkt):
                return 0, len(pkt)
            nh = pkt[off]
            off += (pkt[off + 1] + 1) * 8
        elif nh == 44:
            if off + 8 > len(pkt):
                return 0, len(pkt)
            nh = pkt[off]
            off += 8
        elif nh == 51:
            if off + 2 > len(pkt):
                return 0, len(pkt)
            nh = pkt[off]
            off += (pkt[off + 1] + 2) * 4
        else:
            break
    return nh, off


# ---------------------------------------------------------------------------
# Main ATSC 3.0 Live Bridge Session
# ---------------------------------------------------------------------------

class Atsc3BridgeSession:
    """Stateful ALP-div-TS decoder producing LLS XML, LMT, ROUTE objects, PCAP, and UDP relay."""

    def __init__(
        self,
        max_cache_bytes: int = MAX_CACHE_BYTES_DEFAULT,
        max_objects: int = MAX_OBJECTS_DEFAULT,
        udp_relay_target: Optional[str] = None,
    ) -> None:
        self._lock = threading.Lock()
        self.max_cache_bytes = max_cache_bytes
        self.max_objects = max_objects

        self.lls_xml: dict[str, str] = {}
        self.lls_parsed: dict[str, object] = {}
        self.slt_services: list[dict] = []
        self.aeat_alerts: list[dict] = []
        self.esg_services: dict[str, str] = {}
        self.esg_contents: dict[str, dict] = {}
        self.esg_schedules: list[dict] = []
        self.lmt_ip_to_plp: dict[str, int] = {}
        self.dst_to_toi_names: dict[str, dict[int, str]] = {}
        self.sls_parts: dict[str, dict[str, tuple[bytes, str]]] = {}
        self.stsid_tsi: dict[str, dict[int, dict]] = {}
        self.objects: OrderedDict[tuple[str, int, int], RouteObject] = OrderedDict()
        self.cache_bytes = 0

        self.ipv4_packets = 0
        self.ipv6_packets = 0
        self.lct_packets = 0
        self.mmt_packets = 0
        self.mmt_packet_ids: dict[int, int] = {}
        self.completed_objects = 0

        self._pcap_sinks: list[Callable[[bytes], None]] = []
        self._relay: Optional[UdpRelay] = UdpRelay(udp_relay_target) if udp_relay_target else None

        self._parser = _BridgeAlpParser(self)
        self._decap = core.AlpDivTsDecap(self._parser)

    def close(self) -> None:
        with self._lock:
            if self._relay is not None:
                self._relay.close()
                self._relay = None
            self._pcap_sinks.clear()

    def add_pcap_sink(self, fn: Callable[[bytes], None]) -> None:
        with self._lock:
            self._pcap_sinks.append(fn)

    def remove_pcap_sink(self, fn: Callable[[bytes], None]) -> None:
        with self._lock:
            try:
                self._pcap_sinks.remove(fn)
            except ValueError:
                pass

    def feed_raw_ts(self, buf: bytes) -> None:
        self._decap.feed_raw(buf)

    # --- Internal callbacks invoked by _BridgeAlpParser ---

    def _on_lmt(self, payload: bytes) -> None:
        parsed = parse_lmt_mappings(payload)
        if parsed:
            with self._lock:
                self.lmt_ip_to_plp.update(parsed)

    def _on_ipv4(self, ip_pkt: bytes) -> None:
        if len(ip_pkt) < 20:
            return
        ver = ip_pkt[0] >> 4
        if ver == 6:
            self._on_ipv6(ip_pkt)
            return
        if ver != 4:
            return
        ipv4_pkt = ip_pkt
        ihl = (ipv4_pkt[0] & 0x0F) * 4
        total_len = struct.unpack_from(">H", ipv4_pkt, 2)[0]
        if 20 <= total_len <= len(ipv4_pkt):
            ipv4_pkt = ipv4_pkt[:total_len]

        with self._lock:
            self.ipv4_packets += 1
            sinks = list(self._pcap_sinks)
            relay = self._relay

        if sinks:
            rec = pcap_packet_record(ipv4_pkt)
            for fn in sinks:
                try:
                    fn(rec)
                except Exception:
                    pass

        if len(ipv4_pkt) < ihl + 8 or ipv4_pkt[9] != 17:
            return
        dst_ip = socket.inet_ntoa(ipv4_pkt[16:20])
        dst_port = struct.unpack_from(">H", ipv4_pkt, ihl + 2)[0]
        udp_len = struct.unpack_from(">H", ipv4_pkt, ihl + 4)[0]
        udp_end = ihl + udp_len if (udp_len >= 8 and ihl + udp_len <= len(ipv4_pkt)) else len(ipv4_pkt)
        udp_payload = ipv4_pkt[ihl + 8 : udp_end]

        if relay is not None:
            relay.send(dst_ip, dst_port, udp_payload)

        if dst_ip == "224.0.23.60" and dst_port == 4937:
            self._handle_lls_udp(udp_payload)
        else:
            self._handle_route_udp(dst_ip, dst_port, udp_payload)

    def _on_ipv6(self, ipv6_pkt: bytes) -> None:
        if len(ipv6_pkt) < 48 or (ipv6_pkt[0] >> 4) != 6:
            return
        with self._lock:
            self.ipv6_packets += 1
            sinks = list(self._pcap_sinks)
        if sinks:
            rec = pcap_packet_record(ipv6_pkt)
            for fn in sinks:
                try:
                    fn(rec)
                except Exception:
                    pass
        nh, off = _strip_ipv6_ext_headers(ipv6_pkt)
        if nh != 17 or off + 8 > len(ipv6_pkt):
            return
        dst_ip = socket.inet_ntop(socket.AF_INET6, ipv6_pkt[24:40])
        dst_port = struct.unpack_from(">H", ipv6_pkt, off + 2)[0]
        udp_len = struct.unpack_from(">H", ipv6_pkt, off + 4)[0]
        udp_end = off + udp_len if (udp_len >= 8 and off + udp_len <= len(ipv6_pkt)) else len(ipv6_pkt)
        udp_payload = ipv6_pkt[off + 8 : udp_end]
        if dst_port == 4937:
            self._handle_lls_udp(udp_payload)
        else:
            self._handle_route_udp(dst_ip, dst_port, udp_payload)

    def _store_lls_xml(self, tid: int, raw: bytes) -> None:
        try:
            text = (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode("utf-8", errors="replace")
        except Exception:
            return
        if "<" not in text:
            return
        key = LLS_TABLE_NAMES.get(tid, f"0x{tid:02x}")
        with self._lock:
            self.lls_xml[key] = text
            if tid == 0x01 and "<SLT" in text:
                services = []
                try:
                    root = ET.fromstring(text)
                    for elem in root.iter():
                        if not elem.tag.endswith("Service"):
                            continue
                        sig_ip = None
                        sig_port = None
                        sls_proto = None
                        for child in elem:
                            if child.tag.endswith("BroadcastSvcSignaling"):
                                sig_ip = child.attrib.get("slsDestinationIpAddress")
                                port_s = child.attrib.get("slsDestinationUdpPort")
                                sig_port = int(port_s) if port_s else None
                                sls_proto = child.attrib.get("slsProtocol")
                        services.append({
                            "service_id": int(elem.attrib.get("serviceId", "0") or "0"),
                            "major": elem.attrib.get("majorChannelNo"),
                            "minor": elem.attrib.get("minorChannelNo"),
                            "name": elem.attrib.get("shortServiceName", ""),
                            "protected": elem.attrib.get("protected", "false").lower() == "true",
                            "dst_ip": sig_ip,
                            "dst_port": sig_port,
                            "protocol": "MMT" if sls_proto == "2" else "ROUTE",
                            "category": elem.attrib.get("serviceCategory"),
                        })
                except ET.ParseError:
                    pass
                if services:
                    self.slt_services = services
            elif tid == 0x03:
                st = parse_lls_system_time(text)
                if st:
                    self.lls_parsed["system_time"] = st
            elif tid == 0x02:
                rrts = parse_lls_rrt(text)
                if rrts:
                    self.lls_parsed["rrt"] = rrts
            elif tid == 0x04:
                aeas = parse_lls_aeat(text)
                if aeas:
                    self.lls_parsed["aeat"] = aeas
                    self.aeat_alerts = aeas[-50:]

    def _handle_lls_udp(self, udp_payload: bytes) -> None:
        if len(udp_payload) < 5:
            return
        tid = udp_payload[0]
        if tid == 0xFE:
            # A/331 Table 6.2 MultiTable: [tid=0xFE, group_id, reserved, ver, num_tables]
            # followed by entries: [stid, ver, len_hi, len_lo, payload...]
            ntables = udp_payload[4]
            pos = 5
            for _ in range(ntables):
                if pos + 4 > len(udp_payload):
                    break
                stid = udp_payload[pos]
                slen = struct.unpack_from(">H", udp_payload, pos + 2)[0]
                pos += 4
                sub = udp_payload[pos : pos + slen]
                pos += slen
                self._store_lls_xml(stid, sub)
        else:
            self._store_lls_xml(tid, udp_payload[4:])

    def _evict_locked(self) -> None:
        while len(self.objects) > self.max_objects or self.cache_bytes > self.max_cache_bytes:
            if not self.objects:
                break
            _, old = self.objects.popitem(last=False)
            self.cache_bytes = max(0, self.cache_bytes - len(old.data))

    def _handle_route_udp(self, dst_ip: str, dst_port: int, udp_payload: bytes) -> None:
        pkt = parse_lct_packet(udp_payload)
        if pkt is None:
            mmt = parse_mmtp_header(udp_payload)
            if mmt is not None:
                with self._lock:
                    self.mmt_packets += 1
                    pid = mmt["packet_id"]
                    self.mmt_packet_ids[pid] = self.mmt_packet_ids.get(pid, 0) + 1
            return
        dst_key = f"{dst_ip}:{dst_port}"
        obj_key = (dst_key, pkt.tsi, pkt.toi)
        with self._lock:
            self.lct_packets += 1
            obj = self.objects.get(obj_key)
            if obj is None:
                obj = RouteObject(
                    dst_key=dst_key,
                    dst_ip=dst_ip,
                    dst_port=dst_port,
                    tsi=pkt.tsi,
                    toi=pkt.toi,
                    tol=pkt.tol,
                    codepoint=pkt.codepoint,
                    content_location=self.dst_to_toi_names.get(dst_ip, {}).get(pkt.toi),
                )
                self.objects[obj_key] = obj
            else:
                self.objects.move_to_end(obj_key)
            before_len = len(obj.data)
            became_complete = obj.add_chunk(pkt.start_offset, pkt.payload, pkt.tol, pkt.close_object)
            self.cache_bytes += max(0, len(obj.data) - before_len)

            if became_complete:
                self.completed_objects += 1
                raw = bytes(obj.data)
                if b"<FDT-Instance" in raw[:256]:
                    names = _parse_fdt_locations(raw)
                    if names:
                        tbl = self.dst_to_toi_names.setdefault(dst_ip, {})
                        tbl.update(names)
                        for (_, _tsi, _toi), existing in self.objects.items():
                            if existing.dst_ip == dst_ip and _toi in names:
                                existing.content_location = names[_toi]
                elif b"multipart/" in raw[:256].lower():
                    parts = unpack_multipart_sls(raw)
                    if parts:
                        slot = self.sls_parts.setdefault(dst_ip, {})
                        slot.update(parts)
                        for pname, (pbody, ptype) in parts.items():
                            if "route-s-tsid" in ptype or pname.lower().endswith("stsid.xml") or b"<S-TSID" in pbody[:256]:
                                tsi_map = parse_stsid_tsi_map(pbody)
                                if tsi_map:
                                    self.stsid_tsi[dst_ip] = tsi_map
                elif any(m in raw[:512] for m in (b"<ScheduleEvent", b"<Service", b"<Content")):
                    esg_text = raw.decode("utf-8", errors="ignore")
                    parsed_esg = parse_esg_xml(esg_text)
                    self.esg_services.update(parsed_esg["services"])
                    self.esg_contents.update(parsed_esg["contents"])
                    if parsed_esg["schedules"]:
                        self.esg_schedules.extend(parsed_esg["schedules"])
                        if len(self.esg_schedules) > 500:
                            self.esg_schedules = self.esg_schedules[-500:]
            self._evict_locked()

    # --- Public query methods for HTTP endpoints ---

    def get_services(self) -> list[dict]:
        with self._lock:
            out: list[dict] = []
            objs_by_ip: dict[str, list[dict]] = {}
            for obj in self.objects.values():
                objs_by_ip.setdefault(obj.dst_ip, []).append(obj.to_summary())
            for svc in self.slt_services:
                ip = svc.get("dst_ip") or ""
                parts_dict = self.sls_parts.get(ip, {})
                parts = list(parts_dict.keys())
                mpd = next(
                    (
                        n
                        for n, (b, ct) in parts_dict.items()
                        if n.lower().endswith(".mpd") or "dash+xml" in ct or b"<MPD" in b[:256]
                    ),
                    None,
                )
                out.append({
                    **svc,
                    "plp": self.lmt_ip_to_plp.get(ip),
                    "sls_parts": parts,
                    "mpd_url": f"/atsc3/files/{ip}/{mpd}" if mpd else None,
                    "tsi_map": self.stsid_tsi.get(ip, {}),
                    "objects": objs_by_ip.get(ip, []),
                })
            return out

    def get_sls_parts(self, dst_ip: str) -> dict[str, str]:
        with self._lock:
            return {name: ctype for name, (_b, ctype) in self.sls_parts.get(dst_ip, {}).items()}

    def get_lls_xml(self, table: str = "slt") -> Optional[str]:
        with self._lock:
            return self.lls_xml.get(table.lower())

    def get_lls_parsed(self) -> dict:
        with self._lock:
            return dict(self.lls_parsed)

    def get_aeat_alerts(self) -> list[dict]:
        with self._lock:
            return list(self.aeat_alerts)

    def get_esg_programmes(self) -> list[dict]:
        with self._lock:
            out: list[dict] = []
            for ev in self.esg_schedules:
                c = self.esg_contents.get(ev["content_ref"], {})
                if not c.get("title"):
                    continue
                sname = self.esg_services.get(ev["service_ref"], ev["service_ref"])
                out.append({
                    "channel_id": sname,
                    "title": c["title"],
                    "desc": c.get("desc", ""),
                    "rating": c.get("rating", ""),
                    "start_iso": ev["start_iso"],
                    "duration_s": _parse_iso_duration_s(ev.get("duration_iso", "")),
                })
            return out

    def get_file(self, dst_ip: str, name: str) -> Optional[tuple[bytes, str]]:
        with self._lock:
            # First check unpacked SLS parts (MPD, S-TSID, USBD, HELD, etc.)
            parts = self.sls_parts.get(dst_ip)
            if parts and name in parts:
                return parts[name]
            # Exact match on display_name, content_location, or tsi<N>_toi<M>
            target = None
            for obj in reversed(self.objects.values()):
                if obj.dst_ip != dst_ip:
                    continue
                if obj.display_name == name or obj.content_location == name or f"tsi{obj.tsi}_toi{obj.toi}" == name:
                    target = obj
                    break
            if target is None:
                return None
            data = bytes(target.data)
            ctype = _guess_content_type(target.display_name, data[:64])
            return data, ctype

    def get_status(self) -> dict:
        with self._lock:
            relay_info = None
            if self._relay is not None:
                relay_info = {
                    "target": self._relay.target,
                    "multicast": self._relay.multicast_mode,
                    "packets_sent": self._relay.packets_sent,
                    "bytes_sent": self._relay.bytes_sent,
                }
            return {
                "ipv4_packets": self.ipv4_packets,
                "ipv6_packets": self.ipv6_packets,
                "lct_packets": self.lct_packets,
                "mmt_packets": self.mmt_packets,
                "mmt_packet_ids": dict(sorted(self.mmt_packet_ids.items())[:16]),
                "objects_cached": len(self.objects),
                "objects_completed": self.completed_objects,
                "cache_bytes": self.cache_bytes,
                "lls_tables": sorted(self.lls_xml.keys()),
                "lls_parsed_tables": sorted(self.lls_parsed.keys()),
                "aeat_alert_count": len(self.aeat_alerts),
                "esg_services": len(self.esg_services),
                "esg_contents": len(self.esg_contents),
                "esg_schedules": len(self.esg_schedules),
                "slt_service_count": len(self.slt_services),
                "lmt_mappings": dict(self.lmt_ip_to_plp),
                "udp_relay": relay_info,
                "alp_ts": {
                    "raw_bytes_in": self._parser.stats.raw_bytes_in,
                    "ts_reassembled": self._parser.stats.ts_reassembled,
                    "ts_sync_miss": self._parser.stats.ts_sync_miss,
                    "ts_tei": self._parser.stats.ts_tei,
                    "alp_lls": self._parser.stats.type_lls,
                },
            }


class _BridgeAlpParser(core.AlpParser):
    def __init__(self, session: Atsc3BridgeSession) -> None:
        super().__init__()
        self._session = session

    def _dispatch(self, ptype: int, payload: bytes) -> None:
        if ptype == core.ALP_TYPE_IPV4:
            self._session._on_ipv4(payload)
        elif ptype == core.ALP_TYPE_LLS:
            if len(payload) > 5 and payload[0] == core.ALP_SIGTYPE_LMT:
                self._session._on_lmt(payload[5:])
        super()._dispatch(ptype, payload)


# ---------------------------------------------------------------------------
# Offline self-test & CLI inspection
# ---------------------------------------------------------------------------

def run_self_test() -> int:
    # 1. PCAP header checks
    gh = pcap_global_header()
    assert len(gh) == 24 and struct.unpack_from("<I", gh, 0)[0] == PCAP_MAGIC_US
    rec = pcap_packet_record(b"\x45" + b"\x00" * 19, ts=1000.25)
    assert len(rec) == 36 and struct.unpack_from("<II", rec, 0) == (1000, 250000)

    # 2. LCT packet parser + multi-chunk out-of-order ROUTE reassembly
    def make_lct(tsi: int, toi: int, tol: int, offset: int, body: bytes, close_obj: bool = False) -> bytes:
        b0 = 0x12  # V=1, C=0, PSI=2
        b1 = 0xA0 | (1 if close_obj else 0)  # S=1, O=1
        hdr = struct.pack(">BBBBIII", b0, b1, 5, 0x01, 0, tsi, toi)
        ext_tol = bytes([0xC2]) + tol.to_bytes(3, "big")
        return hdr + ext_tol + struct.pack(">I", offset) + body

    sess = Atsc3BridgeSession()
    mpd = b"<MPD>hello-atsc3-dash</MPD>"
    p2 = make_lct(10, 1, len(mpd), 10, mpd[10:], close_obj=True)
    p1 = make_lct(10, 1, len(mpd), 0, mpd[:10], close_obj=False)
    sess._handle_route_udp("239.2.43.1", 8000, p2)
    assert sess.completed_objects == 0
    sess._handle_route_udp("239.2.43.1", 8000, p1)
    assert sess.completed_objects == 1
    got = sess.get_file("239.2.43.1", "tsi10_toi1.bin")
    assert got is not None and got[0] == mpd

    # 3. Real FDT XML content-location binding
    fdt = b'<?xml version="1.0"?><FDT-Instance><File Content-Location="stream.mpd" TOI="1"/></FDT-Instance>'
    sess._handle_route_udp("239.2.43.1", 8000, make_lct(0, 0, len(fdt), 0, fdt, close_obj=True))
    assert sess.get_file("239.2.43.1", "stream.mpd")[0] == mpd

    # 4. LMT parse check (matches real RF14 capture header)
    lmt_body = bytes.fromhex(
        "0703040a021c14efff00ffc68b1f403f"
    )
    m = parse_lmt_mappings(lmt_body)
    assert m.get("239.255.0.255") == 0

    # 5. LLS SystemTime (0x04), RRT (0x03), AEAT (0x05), half-word LCT h_flag, MMTP, ESG
    st = parse_lls_system_time('<SystemTime currentUtcOffset="37" dsStatus="false" timeSource="NTP"/>')
    assert st and st["current_utc_offset_s"] == 37 and st["ds_status"] is False, st
    rrts = parse_lls_rrt('<RRT><RatingRegion ratingRegion="1"><Name>US</Name><RatingDimension name="Age"><RatingValue abbrValue="TV-PG" value="Parental Guidance"/></RatingDimension></RatingRegion></RRT>')
    assert rrts and rrts[0]["dimensions"][0]["values"][0]["abbr"] == "TV-PG", rrts
    aeas = parse_lls_aeat('<AEAT><AEA aeaId="A1" issuer="NWS" priority="2" wakeup="true"><Header effective="2026-12-20T18:00:00Z">Flood Warning</Header><AEAText>Move to higher ground</AEAText></AEA></AEAT>')
    assert aeas and aeas[0]["priority"] == 2 and aeas[0]["wakeup"] is True, aeas
    hw_lct = struct.pack(">BBBBIHHI", 0x10, 0x11, 3, 0x01, 0, 5, 9, 0) + b"hi"
    hw_p = parse_lct_packet(hw_lct)
    assert hw_p and hw_p.tsi == 5 and hw_p.toi == 9 and hw_p.payload == b"hi", hw_p
    mmtp = parse_mmtp_header(struct.pack(">BBHII", 0x00, 0x00, 0x0123, 1000, 7) + b"\x00\x00\x00\x00")
    assert mmtp and mmtp["packet_id"] == 0x0123 and mmtp["sequence_number"] == 7, mmtp
    esg = parse_esg_xml('<SG><Service id="s1"><Name>33.10</Name></Service><Content id="c1"><Name>Evening Show</Name><Description>Live</Description><ParentalRating>TV-14</ParentalRating></Content><ScheduleEvent serviceIDRef="s1" contentIDRef="c1"><StartTime>2026-12-20T20:00:00Z</StartTime><Duration>PT30M</Duration></ScheduleEvent></SG>')
    assert esg["services"]["s1"] == "33.10" and esg["contents"]["c1"]["title"] == "Evening Show" and _parse_iso_duration_s("PT30M") == 1800

    print("ATSC3 BRIDGE SELF-TEST PASSED (PCAP, LCT/ROUTE+h_flag, FDT, LMT, SystemTime, RRT, AEAT, MMTP, ESG).")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect ATSC 3.0 ALP-div-TS capture via ROUTE/LLS/LMT bridge")
    ap.add_argument("--input", help="Path to captured ALP-div-TS file")
    ap.add_argument("--pcap-out", help="Optional output path for decapsulated DLT_RAW .pcap")
    ap.add_argument("--self-test", action="store_true", help="Run offline unit test")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()
    if not args.input:
        ap.print_help()
        return 1

    sess = Atsc3BridgeSession()
    pcap_f = open(args.pcap_out, "wb") if args.pcap_out else None
    if pcap_f:
        pcap_f.write(pcap_global_header())
        sess.add_pcap_sink(pcap_f.write)
    try:
        with open(args.input, "rb") as f:
            while True:
                chunk = f.read(core.URB_BUF_SIZE)
                if not chunk:
                    break
                sess.feed_raw_ts(chunk)
    finally:
        if pcap_f:
            pcap_f.close()
        sess.close()

    import json
    print("=== Bridge Status ===")
    print(json.dumps(sess.get_status(), indent=2))
    print("\n=== Services & Reassembled ROUTE Objects ===")
    for svc in sess.get_services():
        print(
            f"  {svc['major']}.{svc['minor']} {svc['name']:<8} "
            f"PLP={svc['plp']} {svc['dst_ip']}:{svc['dst_port']} "
            f"DRM={svc['protected']} objects={len(svc['objects'])}"
        )
        for o in svc["objects"]:
            print(f"    - {o['name']} ({o['received']}/{o['tol']}B, complete={o['complete']}, {o['content_type']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
