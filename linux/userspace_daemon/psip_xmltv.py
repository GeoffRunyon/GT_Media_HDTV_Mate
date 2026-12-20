#!/usr/bin/env python3
"""MPEG-TS PSI/PSIP reassembler, single-program PAT rewriter, and XMLTV EPG builder.

Handles:
  - Generic multi-packet PSI/PSIP section assembly (TEI/CC checks, PUSI pointer,
    back-to-back sections, 0xFF stuffing).
  - PAT (PID 0x0000, table 0x00) & PMT (table 0x02) parsing for program PID sets.
  - MPEG-2 CRC-32 single-program PAT packet synthesis for subchannel isolation.
  - ATSC A/65 MGT (0xC7), TVCT (0xC8), CVCT (0xC9), RRT (0xCA), EIT (0xCB),
    ETT (0xCC, event + channel), STT (0xCD), DCCT (0xD3), DCCSCT (0xD4),
    and SCTE-18 EAS (0xD8)
  - Multiple String Structure (MSS) with uncompressed modes and Annex C Huffman
    decompression (compression_type 0x01 / 0x02)
  - Descriptors: ISO-639 language (0x0A), AC-3 audio stream (0x81), caption service
    (0x86), content advisory / V-Chip (0x87), extended channel name (0xA0)
  - GPS-to-UTC XMLTV export (with live STT GPS_UTC_offset & ratings/subtitles)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import struct
import threading
from typing import Callable, Optional
import xml.sax.saxutils as saxutils
import zlib

try:
    from atsc_huffman import decode_atsc_huffman, encode_atsc_huffman_test
except ImportError:
    from .atsc_huffman import decode_atsc_huffman, encode_atsc_huffman_test  # type: ignore

TS_PKT = 188
GPS_EPOCH_UTC = datetime.datetime(1980, 1, 6, 0, 0, 0, tzinfo=datetime.timezone.utc)
DEFAULT_GPS_UTC_OFFSET_S = 18  # fallback before first STT (0xCD) arrives

_US_TV_RATINGS = {1: "TV-Y", 2: "TV-Y7", 3: "TV-G", 4: "TV-PG", 5: "TV-14", 6: "TV-MA"}
_US_MPAA_RATINGS = {1: "G", 2: "PG", 3: "PG-13", 4: "R", 5: "NC-17", 6: "X", 7: "NR"}
_AC3_BSMOD_LABELS = {
    0: "CM",  # Complete Main
    1: "ME",  # Music and Effects
    2: "VI",  # Visually Impaired (DVS)
    3: "HI",  # Hearing Impaired
    4: "D",   # Dialogue
    5: "C",   # Commentary
    6: "E",   # Emergency
    7: "VO",  # Voice Over
}


# ---------------------------------------------------------------------------
# MPEG-2 PSI CRC-32 (polynomial 0x04C11DB7, MSB-first, init 0xFFFFFFFF)
# ---------------------------------------------------------------------------

def mpeg2_crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


# ---------------------------------------------------------------------------
# Generic Multi-Packet PSI/PSIP Section Assembler
# ---------------------------------------------------------------------------

class TsSectionAssembler:
    """Reassembles complete PSI/PSIP sections for a single MPEG-TS PID."""

    def __init__(self, on_section: Callable[[bytes], None]) -> None:
        self.on_section = on_section
        self._buf = bytearray()
        self._expected: Optional[int] = None
        self._last_cc: Optional[int] = None

    def reset(self) -> None:
        self._buf.clear()
        self._expected = None
        self._last_cc = None

    def _consume_chunk(self, chunk: bytes) -> None:
        idx = 0
        n = len(chunk)
        while idx < n:
            if chunk[idx] == 0xFF:
                return
            if idx + 3 > n:
                self._buf = bytearray(chunk[idx:])
                self._expected = None
                return
            sec_len = ((chunk[idx + 1] & 0x0F) << 8) | chunk[idx + 2]
            total = 3 + sec_len
            if total > 4096 or total < 3:
                self._buf.clear()
                self._expected = None
                return
            if idx + total <= n:
                self.on_section(bytes(chunk[idx : idx + total]))
                idx += total
            else:
                self._buf = bytearray(chunk[idx:])
                self._expected = total
                return

    def feed_packet(self, pkt: bytes) -> None:
        if len(pkt) != TS_PKT or pkt[0] != 0x47:
            return
        if pkt[1] & 0x80:  # TEI
            self.reset()
            return
        afc = (pkt[3] >> 4) & 3
        if not (afc & 1):
            return
        cc = pkt[3] & 0x0F
        if self._last_cc is not None and ((self._last_cc + 1) & 0x0F) != cc:
            self._buf.clear()
            self._expected = None
        self._last_cc = cc

        pay_off = 4 + (1 + pkt[4] if afc == 3 else 0)
        if pay_off >= TS_PKT:
            return
        payload = pkt[pay_off:]
        pusi = bool(pkt[1] & 0x40)

        if pusi:
            ptr = payload[0]
            if 1 + ptr > len(payload):
                self._buf.clear()
                self._expected = None
                return
            if self._buf and ptr > 0:
                self._buf.extend(payload[1 : 1 + ptr])
                if self._expected is None and len(self._buf) >= 3:
                    self._expected = 3 + (((self._buf[1] & 0x0F) << 8) | self._buf[2])
                if self._expected is not None and len(self._buf) >= self._expected:
                    self.on_section(bytes(self._buf[: self._expected]))
                    self._buf.clear()
                    self._expected = None
            else:
                self._buf.clear()
                self._expected = None
            self._consume_chunk(payload[1 + ptr :])
        elif self._buf:
            self._buf.extend(payload)
            if self._expected is None and len(self._buf) >= 3:
                self._expected = 3 + (((self._buf[1] & 0x0F) << 8) | self._buf[2])
            if self._expected is not None and len(self._buf) >= self._expected:
                self.on_section(bytes(self._buf[: self._expected]))
                self._buf.clear()
                self._expected = None


# ---------------------------------------------------------------------------
# PAT / PMT Parsing & Single-Program PAT Synthesis
# ---------------------------------------------------------------------------

def parse_pat_section(sec: bytes) -> tuple[Optional[int], dict[int, int]]:
    """Parse PAT (table 0x00) -> (tsid, {program_number: pmt_pid})."""
    if len(sec) < 12 or sec[0] != 0x00:
        return None, {}
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec) or total < 12:
        return None, {}
    tsid = struct.unpack_from(">H", sec, 3)[0]
    progs: dict[int, int] = {}
    for off in range(8, total - 4, 4):
        prog_num, pmt_raw = struct.unpack_from(">HH", sec, off)
        if prog_num != 0:
            progs[prog_num] = pmt_raw & 0x1FFF
    return tsid, progs


def parse_pmt_details(sec: bytes) -> dict:
    """Parse PMT (table 0x02) with elementary stream types, languages, and descriptors."""
    if len(sec) < 16 or sec[0] != 0x02:
        return {}
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec) or total < 16:
        return {}
    prog_num = struct.unpack_from(">H", sec, 3)[0]
    pcr_pid = struct.unpack_from(">H", sec, 8)[0] & 0x1FFF
    prog_info_len = struct.unpack_from(">H", sec, 10)[0] & 0x0FFF
    off = 12 + prog_info_len
    end = total - 4
    pids: set[int] = set()
    video_streams: list[dict] = []
    audio_streams: list[dict] = []
    captions: list[dict] = parse_caption_service_descriptors(sec[12 : 12 + prog_info_len]) if prog_info_len else []
    if pcr_pid != 0x1FFF:
        pids.add(pcr_pid)
    while off + 5 <= end:
        stype = sec[off]
        elem_pid = struct.unpack_from(">H", sec, off + 1)[0] & 0x1FFF
        es_info_len = struct.unpack_from(">H", sec, off + 3)[0] & 0x0FFF
        descs = sec[off + 5 : min(end, off + 5 + es_info_len)]
        pids.add(elem_pid)
        if stype in (0x01, 0x02):
            video_streams.append({"pid": elem_pid, "stream_type": stype, "codec": "mpeg2"})
            captions.extend(parse_caption_service_descriptors(descs))
        elif stype == 0x1B:
            video_streams.append({"pid": elem_pid, "stream_type": stype, "codec": "h264"})
            captions.extend(parse_caption_service_descriptors(descs))
        elif stype in (0x81, 0x87, 0x0F, 0x11) or (stype == 0x06 and _has_ac3_descriptor(descs)):
            codec = "ac3"
            if stype == 0x87 or _has_descriptor_tag(descs, 0x7A):
                codec = "eac3"
            elif stype in (0x0F, 0x11):
                codec = "aac"
            lang, audio_type = parse_iso639_descriptor(descs)
            ac3_info = parse_ac3_descriptor(descs)
            audio_streams.append({
                "pid": elem_pid,
                "stream_type": stype,
                "codec": codec,
                "lang": lang or ac3_info.get("lang") or "und",
                "bsmod": ac3_info.get("bsmod"),
                "role": ac3_info.get("role") or ("VI" if audio_type == 3 else "HI" if audio_type == 2 else "CM"),
                "channels": ac3_info.get("channels"),
            })
        off += 5 + es_info_len
    return {
        "program_number": prog_num,
        "pcr_pid": pcr_pid,
        "pids": pids,
        "video": video_streams,
        "audio": audio_streams,
        "captions": captions,
    }


def parse_pmt_section(sec: bytes) -> tuple[Optional[int], Optional[int], set[int]]:
    """Parse PMT (table 0x02) -> (program_number, pcr_pid, elementary_pids)."""
    info = parse_pmt_details(sec)
    if not info:
        return None, None, set()
    return info["program_number"], info["pcr_pid"], info["pids"]


def _has_descriptor_tag(descs: bytes, tag: int) -> bool:
    p = 0
    while p + 2 <= len(descs):
        dtag, dlen = descs[p], descs[p + 1]
        if dtag == tag:
            return True
        p += 2 + dlen
    return False


def _has_ac3_descriptor(descs: bytes) -> bool:
    return any(_has_descriptor_tag(descs, t) for t in (0x6A, 0x7A, 0x81))


def parse_iso639_descriptor(descs: bytes) -> tuple[str, int]:
    p = 0
    while p + 2 <= len(descs):
        dtag, dlen = descs[p], descs[p + 1]
        body = descs[p + 2 : p + 2 + dlen]
        if dtag == 0x0A and len(body) >= 4:
            lang = body[0:3].decode("ascii", errors="ignore").lower()
            return lang, body[3]
        p += 2 + dlen
    return "", 0


def parse_ac3_descriptor(descs: bytes) -> dict:
    p = 0
    while p + 2 <= len(descs):
        dtag, dlen = descs[p], descs[p + 1]
        body = descs[p + 2 : p + 2 + dlen]
        if dtag == 0x81 and len(body) >= 3:
            sample_rate_code = (body[0] >> 5) & 0x07
            bsmod = (body[2] >> 5) & 0x07
            num_ch_code = (body[2] >> 1) & 0x0F
            ch_map = {0: "1+1", 1: "1.0", 2: "2.0", 3: "3.0", 4: "2/1", 5: "3/1", 6: "2/2", 7: "5.1"}
            return {
                "sample_rate_hz": {0: 48000, 1: 44100, 2: 32000}.get(sample_rate_code, 48000),
                "bsmod": bsmod,
                "role": _AC3_BSMOD_LABELS.get(bsmod, "CM"),
                "channels": ch_map.get(num_ch_code, f"code:{num_ch_code}"),
                "full_svc": bool(body[2] & 1),
            }
        p += 2 + dlen
    return {}


def parse_caption_service_descriptors(descs: bytes) -> list[dict]:
    out: list[dict] = []
    p = 0
    while p + 2 <= len(descs):
        dtag, dlen = descs[p], descs[p + 1]
        body = descs[p + 2 : p + 2 + dlen]
        if dtag == 0x86 and len(body) >= 1:
            num = body[0] & 0x1F
            q = 1
            for _ in range(num):
                if q + 6 > len(body):
                    break
                lang = body[q : q + 3].decode("ascii", errors="ignore").lower()
                b3 = body[q + 3]
                b4 = body[q + 4]
                digital_cc = bool(b3 & 0x80)
                entry = {
                    "lang": lang or "und",
                    "type": "cea708" if digital_cc else "cea608",
                    "service_number": (b3 & 0x3F) if digital_cc else ((b3 & 0x01) + 1),
                    "easy_reader": bool(b4 & 0x80),
                    "wide_aspect": bool(b4 & 0x40),
                }
                out.append(entry)
                q += 6
        p += 2 + dlen
    return out


def parse_extended_channel_name_desc(descs: bytes) -> str:
    p = 0
    while p + 2 <= len(descs):
        dtag, dlen = descs[p], descs[p + 1]
        body = descs[p + 2 : p + 2 + dlen]
        if dtag == 0xA0 and body:
            name = decode_mss(body)
            if name:
                return name
        p += 2 + dlen
    return ""


def parse_content_advisory_descriptors(descs: bytes) -> list[dict]:
    out: list[dict] = []
    p = 0
    while p + 2 <= len(descs):
        dtag, dlen = descs[p], descs[p + 1]
        body = descs[p + 2 : p + 2 + dlen]
        if dtag == 0x87 and len(body) >= 1:
            rcount = body[0] & 0x3F
            q = 1
            for _ in range(rcount):
                if q + 2 > len(body):
                    break
                region = body[q]
                rdims = body[q + 1]
                q += 2
                dims: list[tuple[int, int]] = []
                for _ in range(rdims):
                    if q + 2 > len(body):
                        break
                    dims.append((body[q], body[q + 1] & 0x0F))
                    q += 2
                desc_text = ""
                if q < len(body):
                    rd_len = body[q]
                    q += 1
                    if q + rd_len <= len(body):
                        desc_text = decode_mss(body[q : q + rd_len])
                    q += rd_len
                out.append({"region": region, "dims": dims, "desc": desc_text})
        p += 2 + dlen
    return out


def build_single_program_pat(tsid: int, program_number: int, pmt_pid: int, cc: int = 0) -> bytes:
    """Build a valid 188-byte MPEG-TS PAT packet listing only one program."""
    body = struct.pack(">HBBBHH", tsid & 0xFFFF, 0xC1, 0, 0, program_number & 0xFFFF, 0xE000 | (pmt_pid & 0x1FFF))
    sec_no_crc = struct.pack(">BH", 0x00, 0xB000 | (len(body) + 4)) + body
    crc = mpeg2_crc32(sec_no_crc)
    sec = sec_no_crc + struct.pack(">I", crc)

    pkt = bytearray(b"\xFF" * TS_PKT)
    pkt[0:5] = bytes([0x47, 0x40, 0x00, 0x10 | (cc & 0x0F), 0x00])  # PID 0x0000, PUSI=1, ptr=0
    pkt[5 : 5 + len(sec)] = sec
    return bytes(pkt)


# ---------------------------------------------------------------------------
# ATSC A/65 Multiple String Structure (MSS) & TVCT / MGT / EIT / ETT
# ---------------------------------------------------------------------------

def decode_mss(data: bytes) -> str:
    """Decode ATSC A/65 Multiple String Structure (uncompressed + Annex C Huffman)."""
    if not data:
        return ""
    num_strings = data[0]
    pos = 1
    for _ in range(num_strings):
        if pos + 4 > len(data):
            break
        _lang = data[pos : pos + 3]
        num_segs = data[pos + 3]
        pos += 4
        parts: list[str] = []
        for _ in range(num_segs):
            if pos + 3 > len(data):
                break
            comp_type = data[pos]
            mode = data[pos + 1]
            nbytes = data[pos + 2]
            pos += 3
            seg = data[pos : pos + nbytes]
            pos += nbytes
            if comp_type in (0x01, 0x02):
                parts.append(decode_atsc_huffman(seg, comp_type))
                continue
            if comp_type != 0x00:
                continue
            if mode == 0x3F:
                parts.append(seg.decode("utf-16be", errors="replace"))
            elif mode == 0x00:
                parts.append(seg.decode("latin-1", errors="replace"))
            else:
                parts.append(
                    bytes([mode]).decode("latin-1", errors="replace") + seg.decode("latin-1", errors="replace")
                    if mode < 0x20
                    else seg.decode("utf-8", errors="replace")
                )
        text = "".join(parts).strip()
        if text:
            return text
    return ""


def _parse_vct_section(sec: bytes, table_id: int) -> tuple[int, int, list[dict]]:
    if len(sec) < 14 or sec[0] != table_id:
        return 0, 0, []
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec) or total < 14:
        return 0, 0, []
    sec_num = sec[6]
    last_sec_num = sec[7]
    num_ch = sec[9]
    body_end = total - 4
    p = 10
    channels: list[dict] = []
    for _ in range(num_ch):
        if p + 32 > body_end:
            break
        short_name = sec[p : p + 14].decode("utf-16be", errors="replace").rstrip("\x00").strip()
        w = struct.unpack_from(">I", sec, p + 14)[0]
        maj = (w >> 18) & 0x3FF
        mn = (w >> 8) & 0x3FF
        prog = struct.unpack_from(">H", sec, p + 24)[0]
        hidden = bool(sec[p + 26] & 0x10)
        svc_type = sec[p + 27] & 0x3F
        source_id = struct.unpack_from(">H", sec, p + 28)[0]
        desc_len = struct.unpack_from(">H", sec, p + 30)[0] & 0x3FF
        descs = sec[p + 32 : min(body_end, p + 32 + desc_len)]
        long_name = parse_extended_channel_name_desc(descs)
        captions = parse_caption_service_descriptors(descs)
        if maj > 0 and not hidden:
            channels.append({
                "guide_number": f"{maj}.{mn}",
                "guide_name": short_name or f"CH {maj}.{mn}",
                "long_name": long_name or short_name or f"CH {maj}.{mn}",
                "program": prog,
                "source_id": source_id,
                "service_type": svc_type,
                "captions": captions,
                "vct_type": "CVCT" if table_id == 0xC9 else "TVCT",
                "protected": False,
            })
        p += 32 + desc_len
    return sec_num, last_sec_num, channels


def parse_tvct_section_full(sec: bytes) -> tuple[int, int, list[dict]]:
    """Parse one complete A/65 TVCT (0xC8) section including source_id & descriptors."""
    return _parse_vct_section(sec, 0xC8)


def parse_cvct_section_full(sec: bytes) -> tuple[int, int, list[dict]]:
    """Parse one complete A/65 CVCT (0xC9) cable virtual channel table section."""
    return _parse_vct_section(sec, 0xC9)


def parse_stt_section(sec: bytes) -> Optional[dict]:
    """Parse A/65 STT (0xCD) -> system time, GPS_UTC_offset, and DST flags."""
    if len(sec) < 20 or sec[0] != 0xCD:
        return None
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec) or total < 20:
        return None
    sys_time = struct.unpack_from(">I", sec, 9)[0]
    gps_utc_offset = sec[13]
    ds_word = struct.unpack_from(">H", sec, 14)[0]
    utc_dt = GPS_EPOCH_UTC + datetime.timedelta(seconds=sys_time - gps_utc_offset)
    return {
        "system_time_gps": sys_time,
        "gps_utc_offset_s": gps_utc_offset,
        "ds_status": bool(ds_word & 0x8000),
        "ds_day_of_month": (ds_word >> 8) & 0x1F,
        "ds_hour": ds_word & 0xFF,
        "utc": utc_dt.isoformat(),
    }


def parse_rrt_section(sec: bytes) -> Optional[dict]:
    """Parse A/65 RRT (0xCA) rating region table."""
    if len(sec) < 16 or sec[0] != 0xCA:
        return None
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return None
    end = total - 4
    region = sec[4]
    rrn_len = sec[9]
    p = 10
    if p + rrn_len + 1 > end:
        return None
    region_name = decode_mss(sec[p : p + rrn_len])
    p += rrn_len
    dims_def = sec[p]
    p += 1
    dims: list[dict] = []
    for _ in range(dims_def):
        if p >= end:
            break
        dn_len = sec[p]
        p += 1
        if p + dn_len + 1 > end:
            break
        dname = decode_mss(sec[p : p + dn_len])
        p += dn_len
        graduated = bool(sec[p] & 0x10)
        vals_def = sec[p] & 0x0F
        p += 1
        vals: list[dict] = []
        for _ in range(vals_def):
            if p >= end:
                break
            al = sec[p]
            p += 1
            if p + al >= end:
                break
            abbr = decode_mss(sec[p : p + al])
            p += al
            fl = sec[p]
            p += 1
            if p + fl > end:
                break
            full = decode_mss(sec[p : p + fl])
            p += fl
            vals.append({"abbr": abbr, "full": full})
        dims.append({"name": dname, "graduated": graduated, "values": vals})
    return {"region": region, "name": region_name, "dimensions": dims}


def parse_dcct_section(sec: bytes, gps_utc_offset_s: int = DEFAULT_GPS_UTC_OFFSET_S) -> Optional[dict]:
    """Parse A/65 DCCT (0xD3) Direct Channel Change Table."""
    if len(sec) < 16 or sec[0] != 0xD3:
        return None
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return None
    end = total - 4
    dcc_id = sec[4]
    test_count = sec[9]
    p = 10
    tests: list[dict] = []
    for _ in range(test_count):
        if p + 15 > end:
            break
        context = bool(sec[p] & 0x80)
        from_w = (sec[p] << 16) | (sec[p + 1] << 8) | sec[p + 2]
        from_major = (from_w >> 10) & 0x3FF
        from_minor = from_w & 0x3FF
        to_w = (sec[p + 3] << 16) | (sec[p + 4] << 8) | sec[p + 5]
        to_major = (to_w >> 10) & 0x3FF
        to_minor = to_w & 0x3FF
        start_gps = struct.unpack_from(">I", sec, p + 6)[0]
        end_gps = struct.unpack_from(">I", sec, p + 10)[0]
        term_count = sec[p + 14]
        p += 15
        terms: list[dict] = []
        for _ in range(term_count):
            if p + 11 > end:
                break
            sel_type = sec[p]
            sel_id = int.from_bytes(sec[p + 1 : p + 9], "big")
            td_len = struct.unpack_from(">H", sec, p + 9)[0] & 0x03FF
            p += 11 + td_len
            terms.append({"selection_type": sel_type, "selection_id": sel_id})
        if p + 2 > end:
            break
        d_len = struct.unpack_from(">H", sec, p)[0] & 0x03FF
        p += 2 + d_len
        tests.append({
            "context": "time_of_day" if context else "channel_redirect",
            "from": f"{from_major}.{from_minor}",
            "to": f"{to_major}.{to_minor}",
            "start_utc": (GPS_EPOCH_UTC + datetime.timedelta(seconds=start_gps - gps_utc_offset_s)).isoformat() if start_gps else None,
            "end_utc": (GPS_EPOCH_UTC + datetime.timedelta(seconds=end_gps - gps_utc_offset_s)).isoformat() if end_gps else None,
            "terms": terms,
        })
    return {"dcc_id": dcc_id, "tests": tests}


def parse_dccsct_section(sec: bytes) -> Optional[dict]:
    """Parse A/65 DCCSCT (0xD4) Direct Channel Change Selection Code Table."""
    if len(sec) < 15 or sec[0] != 0xD4:
        return None
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return None
    end = total - 4
    updates_defined = sec[9]
    p = 10
    updates: list[dict] = []
    for _ in range(updates_defined):
        if p + 4 > end:
            break
        update_type = sec[p]
        data_len = sec[p + 1]
        p += 2
        if p + data_len + 2 > end:
            break
        body = sec[p : p + data_len]
        p += data_len
        entry: dict = {"update_type": update_type}
        if update_type == 0x01 and len(body) >= 2:  # genre category
            entry["genre_code"] = body[0]
            entry["genre_name"] = decode_mss(body[1:])
        elif update_type == 0x02 and len(body) >= 3:  # state
            entry["state_code"] = body[0]
            entry["state_name"] = decode_mss(body[1:])
        elif update_type == 0x03 and len(body) >= 4:  # county
            entry["state_code"] = body[0]
            entry["county_code"] = ((body[1] & 0x03) << 8) | body[2]
            entry["county_name"] = decode_mss(body[3:])
        desc_len = struct.unpack_from(">H", sec, p)[0] & 0x03FF
        p += 2 + desc_len
        updates.append(entry)
    return {"updates": updates}


def parse_eas_section(sec: bytes, gps_utc_offset_s: int = DEFAULT_GPS_UTC_OFFSET_S) -> Optional[dict]:
    """Parse SCTE-18 / A/65 EAS (0xD8) Emergency Alert System message."""
    if len(sec) < 28 or sec[0] != 0xD8:
        return None
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return None
    end = total - 4
    eas_event_id = struct.unpack_from(">H", sec, 9)[0]
    originator = sec[11:14].decode("ascii", errors="replace").strip()
    ec_len = sec[14]
    p = 15
    if p + ec_len + 1 > end:
        return None
    event_code = sec[p : p + ec_len].decode("ascii", errors="replace").strip()
    p += ec_len
    nat_len = sec[p]
    p += 1
    if p + nat_len + 16 > end:
        return None
    nature = decode_mss(sec[p : p + nat_len])
    p += nat_len
    time_rem = sec[p]
    start_gps = struct.unpack_from(">I", sec, p + 1)[0]
    dur_min = struct.unpack_from(">H", sec, p + 5)[0]
    priority = sec[p + 8] & 0x0F
    details_oob = struct.unpack_from(">H", sec, p + 9)[0]
    mm_word = struct.unpack_from(">I", sec, p + 11)[0]
    details_major = (mm_word >> 16) & 0x3FF
    details_minor = mm_word & 0x3FF
    audio_oob = struct.unpack_from(">H", sec, p + 15)[0]
    p += 17
    alert_text = ""
    if p + 2 <= end:
        at_len = struct.unpack_from(">H", sec, p)[0]
        p += 2
        if p + at_len <= end:
            alert_text = decode_mss(sec[p : p + at_len])
    start_utc = (
        (GPS_EPOCH_UTC + datetime.timedelta(seconds=start_gps - gps_utc_offset_s)).isoformat()
        if start_gps > 0
        else None
    )
    return {
        "event_id": eas_event_id,
        "originator": originator,
        "event_code": event_code,
        "nature": nature,
        "priority": priority,
        "time_remaining_s": time_rem,
        "start_utc": start_utc,
        "duration_min": dur_min,
        "details_oob_source_id": details_oob,
        "details_channel": f"{details_major}.{details_minor}" if details_major else None,
        "audio_oob_source_id": audio_oob,
        "alert_text": alert_text,
    }


def format_content_advisory(advisories: list[dict], rrts: dict[int, dict]) -> list[str]:
    """Convert Content Advisory descriptor entries into human-readable V-Chip labels."""
    labels: list[str] = []
    for adv in advisories:
        region = adv["region"]
        rrt = rrts.get(region)
        if rrt:
            parts: list[str] = []
            for dim_idx, val_idx in adv["dims"]:
                if dim_idx < len(rrt["dimensions"]):
                    d = rrt["dimensions"][dim_idx]
                    if val_idx < len(d["values"]) and d["values"][val_idx]["abbr"]:
                        parts.append(d["values"][val_idx]["abbr"])
            if parts:
                labels.append("-".join(parts))
                continue
        if adv.get("desc"):
            labels.append(adv["desc"])
        elif region == 0x01:
            tv_base = ""
            flags: list[str] = []
            mpaa = ""
            for dim_idx, val_idx in adv["dims"]:
                if dim_idx == 0 and val_idx in _US_TV_RATINGS:
                    tv_base = _US_TV_RATINGS[val_idx]
                elif dim_idx == 1 and val_idx:
                    flags.append("D")
                elif dim_idx == 2 and val_idx:
                    flags.append("L")
                elif dim_idx == 3 and val_idx:
                    flags.append("S")
                elif dim_idx == 4 and val_idx:
                    flags.append("V")
                elif dim_idx == 5 and val_idx:
                    mpaa = _US_MPAA_RATINGS.get(val_idx, "")
                elif dim_idx == 6 and val_idx:
                    flags.append("FV")
            if tv_base:
                labels.append(tv_base + ("" if not flags else ("-" + "".join(flags))))
            elif mpaa:
                labels.append(f"MPAA-{mpaa}")
    return labels


def parse_mgt_section(sec: bytes) -> tuple[set[int], set[int]]:
    """Parse A/65 MGT (0xC7) -> (eit_pids, ett_pids)."""
    if len(sec) < 15 or sec[0] != 0xC7:
        return set(), set()
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return set(), set()
    tables_defined = struct.unpack_from(">H", sec, 9)[0]
    p = 11
    end = total - 4
    eit_pids: set[int] = set()
    ett_pids: set[int] = set()
    for _ in range(tables_defined):
        if p + 11 > end:
            break
        table_type = struct.unpack_from(">H", sec, p)[0]
        t_pid = struct.unpack_from(">H", sec, p + 2)[0] & 0x1FFF
        t_desc_len = struct.unpack_from(">H", sec, p + 9)[0] & 0x0FFF
        if 0x0100 <= table_type <= 0x017F:
            eit_pids.add(t_pid)
        elif 0x0200 <= table_type <= 0x027F or table_type == 0x0004:
            ett_pids.add(t_pid)
        p += 11 + t_desc_len
    return eit_pids, ett_pids


def parse_eit_section(sec: bytes, gps_utc_offset_s: int = DEFAULT_GPS_UTC_OFFSET_S) -> tuple[int, list[dict]]:
    """Parse A/65 EIT (0xCB) -> (source_id, list of event dicts with ratings/captions)."""
    if len(sec) < 14 or sec[0] != 0xCB:
        return 0, []
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return 0, []
    source_id = struct.unpack_from(">H", sec, 3)[0]
    num_events = sec[9]
    p = 10
    end = total - 4
    events: list[dict] = []
    for _ in range(num_events):
        if p + 12 > end:
            break
        event_id = struct.unpack_from(">H", sec, p)[0] & 0x3FFF
        start_gps = struct.unpack_from(">I", sec, p + 2)[0]
        dur_raw = ((sec[p + 6] & 0x0F) << 16) | (sec[p + 7] << 8) | sec[p + 8]
        title_len = sec[p + 9]
        p += 10
        if p + title_len + 2 > end:
            break
        title = decode_mss(sec[p : p + title_len])
        p += title_len
        desc_len = struct.unpack_from(">H", sec, p)[0] & 0x0FFF
        descs = sec[p + 2 : min(end, p + 2 + desc_len)]
        p += 2 + desc_len
        advisories = parse_content_advisory_descriptors(descs)
        captions = parse_caption_service_descriptors(descs)
        if start_gps > 0 and dur_raw > 0:
            events.append({
                "source_id": source_id,
                "event_id": event_id,
                "start_utc": (GPS_EPOCH_UTC + datetime.timedelta(seconds=start_gps - gps_utc_offset_s)),
                "duration_s": dur_raw,
                "title": title or "(Untitled)",
                "advisories": advisories,
                "captions": captions,
            })
    return source_id, events


def parse_ett_section(sec: bytes) -> Optional[tuple[str, int, int, str]]:
    """Parse A/65 ETT (0xCC) -> (kind 'event'|'channel', source_id, event_id, text) or None."""
    if len(sec) < 17 or sec[0] != 0xCC:
        return None
    sec_len = ((sec[1] & 0x0F) << 8) | sec[2]
    total = 3 + sec_len
    if total > len(sec):
        return None
    etm_id = struct.unpack_from(">I", sec, 9)[0]
    kind_bits = etm_id & 0x03
    if kind_bits not in (0x00, 0x02):
        return None
    source_id = (etm_id >> 16) & 0xFFFF
    event_id = (etm_id >> 2) & 0x3FFF
    text = decode_mss(sec[13 : total - 4])
    if not text:
        return None
    return ("channel" if kind_bits == 0x00 else "event"), source_id, event_id, text


# ---------------------------------------------------------------------------
# Rolling Program Info + XMLTV EPG Store
# ---------------------------------------------------------------------------

@dataclass
class ProgramMap:
    tsid: int = 0
    programs: dict[int, int] = field(default_factory=dict)           # prog_num -> pmt_pid
    pmt_pids: dict[int, tuple[int, set[int]]] = field(default_factory=dict)  # prog_num -> (pcr_pid, elem_pids)
    pmt_details: dict[int, dict] = field(default_factory=dict)       # prog_num -> video/audio/caption metadata
    channels_by_source: dict[int, dict] = field(default_factory=dict)


class EpgCollector:
    """Thread-safe live PAT/PMT/TVCT/CVCT/MGT/RRT/EIT/ETT/STT/EAS collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.channels: dict[str, dict] = {}                  # guide_number -> channel metadata
        self._source_to_guide: dict[tuple[int, int], str] = {}  # (tsid, source_id) -> guide_number
        self._events: dict[tuple[int, int, int], dict] = {}  # (tsid, source_id, event_id) -> event
        self._descs: dict[tuple[int, int, int], str] = {}    # (tsid, source_id, event_id) -> desc
        self._channel_descs: dict[tuple[int, int], str] = {} # (tsid, source_id) -> channel ETT
        self._rrts: dict[int, dict] = {}                     # rating_region -> RRT table
        self._stt: Optional[dict] = None
        self._gps_utc_offset_s: int = DEFAULT_GPS_UTC_OFFSET_S
        self._alerts: list[dict] = []
        self._dccts: dict[int, dict] = {}
        self._dccscts: list[dict] = []
        self._reset_stream_state()

    def _reset_stream_state(self) -> None:
        self._current_tsid: int = 0
        self._pmap = ProgramMap()
        self._eit_pids: set[int] = set()
        self._ett_pids: set[int] = set()
        self._assemblers: dict[int, TsSectionAssembler] = {
            0x0000: TsSectionAssembler(self._on_pat),
            0x1FFB: TsSectionAssembler(self._on_psip_base),
            0x1FFC: TsSectionAssembler(self._on_psip_base),  # optional SCTE-18 EAS PID
        }
        self._pmt_pid_to_prog: dict[int, int] = {}

    def begin_tune(self) -> None:
        with self._lock:
            self._reset_stream_state()

    def get_program_pids(self, program_number: int) -> Optional[tuple[int, int, set[int]]]:
        """Return (tsid, pmt_pid, full_pid_set) for a program once PAT+PMT are seen."""
        with self._lock:
            pmt_pid = self._pmap.programs.get(program_number)
            if pmt_pid is None or program_number not in self._pmap.pmt_pids:
                return None
            _pcr, elem_pids = self._pmap.pmt_pids[program_number]
            return self._pmap.tsid, pmt_pid, {0x0000, 0x1FFB, pmt_pid, *elem_pids}

    def get_current_pmap(self) -> tuple[int, dict[int, int]]:
        with self._lock:
            return self._pmap.tsid, dict(self._pmap.programs)

    def get_alerts(self) -> list[dict]:
        with self._lock:
            return list(self._alerts)

    def get_psip_metadata(self) -> dict:
        with self._lock:
            return {
                "stt": self._stt,
                "gps_utc_offset_s": self._gps_utc_offset_s,
                "rrts": {str(k): v for k, v in self._rrts.items()},
                "dccts": {str(k): v for k, v in self._dccts.items()},
                "dccscts": list(self._dccscts),
                "alerts": list(self._alerts),
                "programs": {
                    str(k): {
                        "video": v.get("video", []),
                        "audio": v.get("audio", []),
                        "captions": v.get("captions", []),
                    }
                    for k, v in self._pmap.pmt_details.items()
                },
                "channel_descriptions": {
                    self._source_to_guide.get(k, f"{k[0]}:{k[1]}"): txt
                    for k, txt in self._channel_descs.items()
                },
            }

    def _on_pat(self, sec: bytes) -> None:
        tsid, progs = parse_pat_section(sec)
        if tsid is None or not progs:
            return
        self._current_tsid = tsid
        self._pmap.tsid = tsid
        self._pmap.programs.update(progs)
        for prog_num, pmt_pid in progs.items():
            if pmt_pid not in self._assemblers:
                self._assemblers[pmt_pid] = TsSectionAssembler(self._on_pmt)
            self._pmt_pid_to_prog[pmt_pid] = prog_num

    def _on_pmt(self, sec: bytes) -> None:
        info = parse_pmt_details(sec)
        if info:
            prog_num = info["program_number"]
            self._pmap.pmt_pids[prog_num] = (info["pcr_pid"] or 0x1FFF, info["pids"])
            self._pmap.pmt_details[prog_num] = info

    def _on_psip_base(self, sec: bytes) -> None:
        if not sec:
            return
        tid = sec[0]
        if tid in (0xC8, 0xC9):
            _snum, _lsnum, chans = _parse_vct_section(sec, tid)
            for ch in chans:
                gn = ch["guide_number"]
                self.channels[gn] = ch
                if self._current_tsid and ch.get("source_id"):
                    self._source_to_guide[(self._current_tsid, ch["source_id"])] = gn
                elif ch.get("source_id"):
                    self._source_to_guide[(0, ch["source_id"])] = gn
        elif tid == 0xC7:
            eits, etts = parse_mgt_section(sec)
            for pid in eits:
                if pid not in self._eit_pids:
                    self._eit_pids.add(pid)
                    self._assemblers[pid] = TsSectionAssembler(self._on_eit)
            for pid in etts:
                if pid not in self._ett_pids:
                    self._ett_pids.add(pid)
                    self._assemblers[pid] = TsSectionAssembler(self._on_ett)
        elif tid == 0xCA:
            rrt = parse_rrt_section(sec)
            if rrt:
                self._rrts[rrt["region"]] = rrt
        elif tid == 0xCD:
            stt = parse_stt_section(sec)
            if stt:
                self._stt = stt
                if stt["gps_utc_offset_s"] > 0:
                    self._gps_utc_offset_s = stt["gps_utc_offset_s"]
        elif tid == 0xD3:
            dcct = parse_dcct_section(sec, self._gps_utc_offset_s)
            if dcct:
                self._dccts[dcct["dcc_id"]] = dcct
        elif tid == 0xD4:
            dccsct = parse_dccsct_section(sec)
            if dccsct:
                self._dccscts.append(dccsct)
                if len(self._dccscts) > 20:
                    self._dccscts = self._dccscts[-20:]
        elif tid == 0xD8:
            eas = parse_eas_section(sec, self._gps_utc_offset_s)
            if eas:
                self._alerts.append(eas)
                if len(self._alerts) > 50:
                    self._alerts = self._alerts[-50:]

    def _on_eit(self, sec: bytes) -> None:
        src_id, events = parse_eit_section(sec, self._gps_utc_offset_s)
        tsid = self._current_tsid
        for ev in events:
            key = (tsid, src_id, ev["event_id"])
            self._events[key] = ev
        if len(self._events) > 5000:
            for old_k in list(self._events.keys())[:1000]:
                self._events.pop(old_k, None)

    def _on_ett(self, sec: bytes) -> None:
        res = parse_ett_section(sec)
        if res is None:
            return
        kind, src_id, ev_id, text = res
        if kind == "channel":
            self._channel_descs[(self._current_tsid, src_id)] = text
        else:
            self._descs[(self._current_tsid, src_id, ev_id)] = text
            if len(self._descs) > 5000:
                for old_k in list(self._descs.keys())[:1000]:
                    self._descs.pop(old_k, None)

    def feed_ts(self, aligned_ts: bytes) -> None:
        if not aligned_ts:
            return
        with self._lock:
            assemblers = self._assemblers
            for pos in range(0, len(aligned_ts) - TS_PKT + 1, TS_PKT):
                pkt = aligned_ts[pos : pos + TS_PKT]
                if pkt[0] != 0x47:
                    continue
                pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
                asm = assemblers.get(pid)
                if asm is not None:
                    asm.feed_packet(pkt)

    def get_stats(self) -> dict:
        with self._lock:
            return {
                "tsid": f"0x{self._current_tsid:04X}" if self._current_tsid else None,
                "channels": len(self.channels),
                "programs_pat": len(self._pmap.programs),
                "programs_pmt": len(self._pmap.pmt_pids),
                "eit_pids": sorted(self._eit_pids),
                "ett_pids": sorted(self._ett_pids),
                "events": len(self._events),
                "descriptions": len(self._descs),
                "channel_descriptions": len(self._channel_descs),
                "rrts": sorted(self._rrts.keys()),
                "gps_utc_offset_s": self._gps_utc_offset_s,
                "stt_utc": self._stt["utc"] if self._stt else None,
                "dccts": sorted(self._dccts.keys()),
                "dccscts": len(self._dccscts),
                "eas_alerts": len(self._alerts),
            }

    def export_xmltv(
        self,
        extra_lineup: Optional[list[dict]] = None,
        extra_programmes: Optional[list[dict]] = None,
    ) -> str:
        with self._lock:
            ch_map = dict(self.channels)
            if extra_lineup:
                for entry in extra_lineup:
                    gn = str(entry["guide_number"])
                    ch_map.setdefault(gn, {
                        "guide_number": gn,
                        "guide_name": entry["guide_name"],
                        "source_id": entry.get("source_id", 0),
                    })

            lines = [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<!DOCTYPE tv SYSTEM "xmltv.dtd">',
                '<tv generator-info-name="gtmedia-hdtv-mate-daemon">',
            ]
            for gn in sorted(ch_map, key=lambda x: [int(p) if p.isdigit() else 999 for p in x.split(".")]):
                c = ch_map[gn]
                esc_id = saxutils.quoteattr(gn)
                esc_name = saxutils.escape(f"{gn} {c['guide_name']}")
                lines.append(f'  <channel id={esc_id}>')
                lines.append(f'    <display-name>{esc_name}</display-name>')
                lines.append(f'    <display-name>{saxutils.escape(c["guide_name"])}</display-name>')
                long_name = c.get("long_name")
                if long_name and long_name != c["guide_name"]:
                    lines.append(f'    <display-name>{saxutils.escape(long_name)}</display-name>')
                lines.append('  </channel>')

            fmt = "%Y%m%d%H%M%S +0000"
            sorted_evs = sorted(self._events.items(), key=lambda kv: kv[1]["start_utc"])
            for key, ev in sorted_evs:
                tsid, src_id, _ev_id = key
                gn = self._source_to_guide.get((tsid, src_id)) or self._source_to_guide.get((0, src_id))
                if not gn:
                    continue
                start_s = ev["start_utc"].strftime(fmt)
                stop_s = (ev["start_utc"] + datetime.timedelta(seconds=ev["duration_s"])).strftime(fmt)
                desc = self._descs.get(key)
                lines.append(f'  <programme start="{start_s}" stop="{stop_s}" channel={saxutils.quoteattr(gn)}>')
                lines.append(f'    <title lang="en">{saxutils.escape(ev["title"])}</title>')
                if desc:
                    lines.append(f'    <desc lang="en">{saxutils.escape(desc)}</desc>')
                for rating_lbl in format_content_advisory(ev.get("advisories", []), self._rrts):
                    lines.append(f'    <rating system="VCHIP"><value>{saxutils.escape(rating_lbl)}</value></rating>')
                if ev.get("captions"):
                    has_708 = any(cap.get("type") == "cea708" for cap in ev["captions"])
                    lines.append(f'    <subtitles type="{"onscreen" if has_708 else "teletext"}"/>')
                lines.append('  </programme>')
            if extra_programmes:
                for ep in extra_programmes:
                    try:
                        dt = datetime.datetime.fromisoformat(str(ep["start_iso"]).replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=datetime.timezone.utc)
                        start_s = dt.strftime(fmt)
                        stop_s = (dt + datetime.timedelta(seconds=int(ep.get("duration_s", 1800)))).strftime(fmt)
                    except (KeyError, ValueError):
                        continue
                    lines.append(f'  <programme start="{start_s}" stop="{stop_s}" channel={saxutils.quoteattr(str(ep["channel_id"]))}>')
                    lines.append(f'    <title lang="en">{saxutils.escape(str(ep["title"]))}</title>')
                    if ep.get("desc"):
                        lines.append(f'    <desc lang="en">{saxutils.escape(str(ep["desc"]))}</desc>')
                    if ep.get("rating"):
                        lines.append(f'    <rating system="ATSC3"><value>{saxutils.escape(str(ep["rating"]))}</value></rating>')
                    lines.append('  </programme>')
            lines.append("</tv>")
            return "\n".join(lines) + "\n"


def run_self_test() -> int:
    # 1. Single-program PAT build & round-trip parse + CRC sanity
    pat_pkt = build_single_program_pat(tsid=0x0BDB, program_number=5, pmt_pid=0x0050, cc=3)
    assert len(pat_pkt) == 188 and pat_pkt[0] == 0x47 and (pat_pkt[3] & 0x0F) == 3
    sec_len = ((pat_pkt[6] & 0x0F) << 8) | pat_pkt[7]
    sec = pat_pkt[5 : 5 + 3 + sec_len]
    assert mpeg2_crc32(sec) == 0, "PAT CRC-32 check failed"
    tsid, progs = parse_pat_section(sec)
    assert tsid == 0x0BDB and progs == {5: 0x0050}

    # 2. MSS decode checks (uncompressed + Huffman C.5 / C.7)
    mss = bytes([1]) + b"eng" + bytes([1, 0x00, 0x00, 5]) + b"Hello"
    assert decode_mss(mss) == "Hello"
    for ctype, sample in ((0x01, "Evening News"), (0x02, "Local weather and traffic report.")):
        enc = encode_atsc_huffman_test(sample, ctype)
        mss_h = bytes([1]) + b"eng" + bytes([1, ctype, 0x00, len(enc)]) + enc
        got = decode_mss(mss_h)
        assert got == sample, f"Huffman {ctype} mismatch: {got!r} != {sample!r}"

    # 3. STT (0xCD) parse check
    stt_sec = bytearray(20)
    stt_sec[0] = 0xCD
    stt_sec[1:3] = struct.pack(">H", 0xB000 | 17)
    struct.pack_into(">I", stt_sec, 9, 1_481_900_000)
    stt_sec[13] = 18
    struct.pack_into(">H", stt_sec, 14, 0x8000 | (1 << 8) | 2)
    stt = parse_stt_section(bytes(stt_sec))
    assert stt and stt["gps_utc_offset_s"] == 18 and stt["ds_status"] is True

    # 4. EPG collector XMLTV export + ratings + captions + EAS check
    col = EpgCollector()
    col._current_tsid = 0x0BDB
    col.channels["15.4"] = {"guide_number": "15.4", "guide_name": "Create", "long_name": "WHRO Create", "source_id": 4}
    col._source_to_guide[(0x0BDB, 4)] = "15.4"
    col._events[(0x0BDB, 4, 99)] = {
        "source_id": 4,
        "event_id": 99,
        "start_utc": datetime.datetime(2026, 12, 20, 4, 0, 0, tzinfo=datetime.timezone.utc),
        "duration_s": 1800,
        "title": "Test Show",
        "advisories": [{"region": 1, "dims": [(0, 4), (4, 1)], "desc": ""}],
        "captions": [{"lang": "eng", "type": "cea708", "service_number": 1}],
    }
    col._descs[(0x0BDB, 4, 99)] = "Sample description"
    xml = col.export_xmltv()
    assert 'id="15.4"' in xml and "WHRO Create" in xml and "<value>TV-PG-V</value>" in xml
    assert '<subtitles type="onscreen"/>' in xml

    # 5. SCTE-18 EAS (0xD8) parse check
    nat_mss = bytes([1]) + b"eng" + bytes([1, 0x00, 0x00, 7]) + b"Tornado"
    txt_mss = bytes([1]) + b"eng" + bytes([1, 0x00, 0x00, 12]) + b"Take shelter"
    eas_body = (
        struct.pack(">HBBB", 0, 0xC1, 0, 0)
        + bytes([0x00])
        + struct.pack(">H", 42)
        + b"WXR"
        + bytes([3]) + b"TOR"
        + bytes([len(nat_mss)]) + nat_mss
        + struct.pack(">BIHHH", 60, 0, 30, 15, 0)
        + struct.pack(">I", (15 << 16) | 1)
        + struct.pack(">H", 0)
        + struct.pack(">H", len(txt_mss)) + txt_mss
    )
    eas_sec = struct.pack(">BH", 0xD8, 0xB000 | (len(eas_body) + 4)) + eas_body + b"\x00\x00\x00\x00"
    eas = parse_eas_section(eas_sec)
    assert eas and eas["event_code"] == "TOR" and eas["priority"] == 15 and eas["details_channel"] == "15.1", eas

    # 6. DCCT (0xD3) + DCCSCT (0xD4) parse checks
    dcct_body = (
        struct.pack(">HBBB", 7, 0xC1, 0, 0)  # dcc_id = 7
        + bytes([0x00, 1])                   # protocol_version=0, test_count=1
        + struct.pack(">I", (0 << 23) | (15 << 10) | 1)[1:4]
        + struct.pack(">I", (15 << 10) | 4)[1:4]
        + struct.pack(">IIBH", 1_481_900_000, 1_481_900_600, 0, 0)
        + b"\x00\x00"  # descriptors_length = 0
    )
    dcct_sec = struct.pack(">BH", 0xD3, 0xB000 | (len(dcct_body) + 4)) + dcct_body + b"\x00\x00\x00\x00"
    dcct = parse_dcct_section(dcct_sec)
    assert dcct and dcct["dcc_id"] == 7 and len(dcct["tests"]) == 1 and dcct["tests"][0]["from"] == "15.1" and dcct["tests"][0]["to"] == "15.4", dcct

    g_mss = bytes([1]) + b"eng" + bytes([1, 0x00, 0x00, 4]) + b"News"
    upd_data = bytes([0x20]) + g_mss
    dccsct_body = (
        struct.pack(">HBBB", 0, 0xC1, 0, 0)
        + bytes([0x00, 1])
        + bytes([0x01, len(upd_data)]) + upd_data
        + b"\x00\x00"  # update descriptors_length
        + b"\x00\x00"  # table descriptors_length
    )
    dccsct_sec = struct.pack(">BH", 0xD4, 0xB000 | (len(dccsct_body) + 4)) + dccsct_body + b"\x00\x00\x00\x00"
    dccsct = parse_dccsct_section(dccsct_sec)
    assert dccsct and dccsct["updates"][0]["genre_name"] == "News", dccsct

    print("PSIP/XMLTV SELF-TEST PASSED (PAT CRC-32, MSS+Huffman C5/C7, STT, RRT/V-Chip, DCCT/DCCSCT, EAS, XMLTV).")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_self_test())
