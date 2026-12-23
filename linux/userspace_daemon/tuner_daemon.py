#!/usr/bin/env python3
"""Cross-platform HDHomeRun-compatible HTTP & IPTV bridge daemon for GTMEDIA HD TV Mate.

Features:
  - HDHomeRun HTTP API (`/discover.json`, `/lineup_status.json`, `/lineup.json`,
    `POST /lineup.post?scan=start`) + UDP Discovery responder (port 65001)
  - M3U IPTV playlist (`/lineup.m3u`, `/playlist.m3u8`)
  - Live ATSC 1.0 PSIP MGT/TVCT/EIT/ETT -> XMLTV guide (`/epg.xml`, `/api/epg-scan`)
  - Hardware 64-entry IT930x PID filter + single-program PAT rewriting on `/auto/v<ch>`
    (use `?full=1` to stream the full RF multiplex)
  - Same-RF multi-client fan-out (multiple viewers on different subchannels of one RF
    frequency share a single tuner pump with union hardware PID filtering)
  - Automatic USB unplug/replug recovery (re-opens, reloads firmware on cold boot, re-tunes)
  - ATSC 3.0 live bridge (`/atsc3/bridge`, `/atsc3/status.json`, `/atsc3/services.json`,
    `/atsc3/lls.xml`, `/atsc3/files/<ip>/<name>`, `/atsc3/pcap`, `/atsc3/player`)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import gzip
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import signal
import struct
import sys
import threading
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_TOOLS_DIR = os.path.join(_REPO_ROOT, "tools")
for _p in (_TOOLS_DIR, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import poc_tuner as core  # noqa: E402
import atsc3_bridge as a3bridge  # noqa: E402
import hdhr_discovery as hdhr_udp  # noqa: E402
import psip_xmltv as psip  # noqa: E402

TS_PKT = core.TS_PKT_SIZE
STREAM_CHUNK_SIZE = core.URB_BUF_SIZE


# ---------------------------------------------------------------------------
# TS Alignment & Lineup Extractors (TVCT + SLT)
# ---------------------------------------------------------------------------

def align_ts_offset(buf: bytes) -> int:
    """Return byte offset of first verified 3x 0x47 sync boundary (stride 188)."""
    end = len(buf)
    if end < TS_PKT:
        return -1
    for i in range(0, min(end - TS_PKT + 1, TS_PKT * 4)):
        if buf[i] != 0x47:
            continue
        if i + TS_PKT * 2 < end:
            if buf[i + TS_PKT] == 0x47 and buf[i + TS_PKT * 2] == 0x47:
                return i
        elif i + TS_PKT == end:
            return i
    return -1


def parse_atsc1_tvct(ts_data: bytes) -> list[dict]:
    """Reassemble multi-packet / multi-section PSIP TVCT (PID 0x1FFB, table 0xC8)."""
    off = align_ts_offset(ts_data)
    if off < 0:
        return []
    sections: dict[int, list[dict]] = {}
    done_flag = [False]

    def _on_sec(sec: bytes) -> None:
        if done_flag[0] or not sec or sec[0] != 0xC8:
            return
        snum, lsnum, chans = psip.parse_tvct_section_full(sec)
        sections[snum] = chans
        if len(sections) >= lsnum + 1 and all(i in sections for i in range(lsnum + 1)):
            done_flag[0] = True

    asm = psip.TsSectionAssembler(_on_sec)
    for pos in range(off, len(ts_data) - TS_PKT + 1, TS_PKT):
        pkt = ts_data[pos : pos + TS_PKT]
        if pkt[0] != 0x47:
            continue
        if (((pkt[1] & 0x1F) << 8) | pkt[2]) == 0x1FFB:
            asm.feed_packet(pkt)
            if done_flag[0]:
                break

    out: list[dict] = []
    seen: set[str] = set()
    for snum in sorted(sections):
        for ch in sections[snum]:
            gn = ch["guide_number"]
            if gn not in seen:
                seen.add(gn)
                out.append(ch)
    return out


def parse_atsc3_slt_xml(xml_text: str) -> list[dict]:
    out: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for elem in root.iter():
        if not elem.tag.endswith("Service"):
            continue
        maj = elem.attrib.get("majorChannelNo")
        mn = elem.attrib.get("minorChannelNo")
        name = elem.attrib.get("shortServiceName", "")
        if not maj or not mn:
            continue
        out.append({
            "guide_number": f"{maj}.{mn}",
            "guide_name": name or f"CH {maj}.{mn}",
            "program": int(elem.attrib.get("serviceId", "0") or "0"),
            "protected": elem.attrib.get("protected", "false").lower() == "true",
        })
    return out


class SltCaptureParser(core.AlpParser):
    def __init__(self) -> None:
        super().__init__()
        self.slt_xmls: list[str] = []

    def _parse_lls_udp(self, udp_payload: bytes) -> None:
        if len(udp_payload) >= 4:
            tid = udp_payload[0]
            if tid == 0xFE:
                ntables = udp_payload[3]
                pos = 4
                for _ in range(ntables):
                    if pos + 5 > len(udp_payload):
                        break
                    stid = udp_payload[pos]
                    slen = struct.unpack_from(">H", udp_payload, pos + 3)[0]
                    pos += 5
                    sub = udp_payload[pos : pos + slen]
                    pos += slen
                    if stid in (0x01, 0x02) and sub[:2] == b"\x1f\x8b":
                        try:
                            xml = gzip.decompress(sub).decode("utf-8", errors="replace")
                            if "<SLT" in xml:
                                self.slt_xmls.append(xml)
                        except Exception:
                            pass
            elif tid in (0x01, 0x02):
                body = udp_payload[4:]
                try:
                    raw = gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
                    xml = raw.decode("utf-8", errors="replace")
                    if "<SLT" in xml:
                        self.slt_xmls.append(xml)
                except Exception:
                    pass
        super()._parse_lls_udp(udp_payload)


def parse_atsc3_slt_from_ts(ts_data: bytes) -> list[dict]:
    parser = SltCaptureParser()
    decap = core.AlpDivTsDecap(parser)
    decap.feed_raw(ts_data)
    for xml in parser.slt_xmls:
        chans = parse_atsc3_slt_xml(xml)
        if chans:
            return chans
    return []


# ---------------------------------------------------------------------------
# Lineup Persistence & Formatting
# ---------------------------------------------------------------------------

def load_lineup(path: str) -> list[dict]:
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_lineup(path: str, entries: list[dict]) -> None:
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
    os.replace(tmp, path)


def format_hdhr_lineup(entries: list[dict], base_url: str) -> list[dict]:
    out = []
    for e in entries:
        gnum = str(e["guide_number"])
        item = {
            "GuideNumber": gnum,
            "GuideName": e["guide_name"],
            "URL": f"{base_url}/auto/v{gnum}",
        }
        if e.get("protected"):
            item["DRM"] = 1
        out.append(item)
    return out


def format_m3u(entries: list[dict], base_url: str) -> str:
    lines = [f'#EXTM3U url-tvg="{base_url}/epg.xml"']
    for e in entries:
        gnum = str(e["guide_number"])
        gname = e["guide_name"]
        std = e.get("standard", "atsc1").upper()
        tag = " [DRM]" if e.get("protected") else ""
        lines.append(
            f'#EXTINF:-1 tvg-id="{gnum}" tvg-chno="{gnum}" group-title="{std}",{gnum} {gname}{tag}'
        )
        lines.append(f"{base_url}/auto/v{gnum}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Client Subscriber (bounded queue for same-RF fan-out + PID filtering)
# ---------------------------------------------------------------------------

@dataclass
class StreamSubscriber:
    sub_id: int
    label: str
    program_number: Optional[int] = None   # None -> full mux pass-through
    pump_gen: int = 0
    queue: "queue.Queue[Optional[bytes]]" = field(default_factory=lambda: queue.Queue(maxsize=96))
    resolved_pids: Optional[set[int]] = None
    pat_tsid: int = 0
    pmt_pid: int = 0
    pat_cc: int = 0
    bytes_sent: int = 0
    dropped_chunks: int = 0
    closed: bool = False
    _pat_pkt: Optional[bytes] = None

    def push(self, chunk: bytes) -> None:
        if self.closed or not chunk:
            return
        try:
            self.queue.put_nowait(chunk)
        except queue.Full:
            self.dropped_chunks += 1

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                try:
                    self.queue.get_nowait()
                    self.queue.put_nowait(None)
                except Exception:
                    pass

    def filter_ts(self, aligned_ts: bytes) -> bytes:
        """Return single-program rewritten-PAT MPEG-TS (or full mux if program_number is None)."""
        if self.program_number is None:
            return aligned_ts
        if self.resolved_pids is None:
            return b""
        out = bytearray()
        allowed = self.resolved_pids
        for pos in range(0, len(aligned_ts) - TS_PKT + 1, TS_PKT):
            pkt = aligned_ts[pos : pos + TS_PKT]
            if pkt[0] != 0x47:
                continue
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid == 0x0000:
                if self.pmt_pid:
                    out.extend(psip.build_single_program_pat(self.pat_tsid, self.program_number, self.pmt_pid, self.pat_cc))
                    self.pat_cc = (self.pat_cc + 1) & 0x0F
            elif pid in allowed:
                out.extend(pkt)
        return bytes(out)


# ---------------------------------------------------------------------------
# Hardware Controller (Single Reader Pump + Same-RF Fan-Out + HW PID Filter
# + USB Unplug/Replug Auto-Recovery)
# ---------------------------------------------------------------------------

class TunerController:
    def __init__(
        self,
        vid: int,
        pid: int,
        fw_path: Optional[str],
        lineup_path: str,
        device_id: str,
        friendly_name: str,
        mock_ts: Optional[str] = None,
        atsc3_udp_relay: Optional[str] = None,
        offline_atsc3: Optional[str] = None,
        enable_hw_pid_filter: bool = True,
    ) -> None:
        self.vid = vid
        self.pid = pid
        self.fw_path = fw_path
        self.lineup_path = lineup_path
        self.device_id = device_id
        self.friendly_name = friendly_name
        self.mock_ts = mock_ts
        self.default_udp_relay = atsc3_udp_relay
        self.enable_hw_pid_filter = enable_hw_pid_filter

        self._hw_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_sub_id = 1
        self._subscribers: dict[int, StreamSubscriber] = {}
        self._pump_thread: Optional[threading.Thread] = None
        self._pump_gen = 0
        self._pump_stop = threading.Event()
        self._scan_thread: Optional[threading.Thread] = None
        self._transition_lock = threading.Lock()
        self._hw_filter_active = False
        self._hw_filter_pids: Optional[set[int]] = None
        self._hw_filter_dirty = False
        self.reconnect_count = 0

        self.dev = None
        self.bridge: Optional[core.IT930xBridge] = None
        self.tuner: Optional[core.CXD2878Tuner] = None
        self.fw_version = "mock" if mock_ts else "uninitialized"
        self.chip_id: Optional[int] = None

        self.lineup: list[dict] = load_lineup(lineup_path)
        self.scan_in_progress = False
        self.epg_scan_in_progress = False
        self.auto_scan_triggered = False
        self.last_scan_hits = 0

        self.active_mode: Optional[str] = None
        self.active_freq_hz: Optional[int] = None
        self.active_plp: Optional[int] = None
        self.active_label: Optional[str] = None
        self.last_status: dict = {}
        self.bytes_streamed = 0

        self.epg = psip.EpgCollector()
        self.atsc3 = a3bridge.Atsc3BridgeSession(udp_relay_target=atsc3_udp_relay)
        if offline_atsc3 and os.path.isfile(offline_atsc3):
            with open(offline_atsc3, "rb") as f:
                while True:
                    c = f.read(STREAM_CHUNK_SIZE)
                    if not c:
                        break
                    self.atsc3.feed_raw_ts(c)

    def _close_hw_locked(self) -> None:
        if self.bridge is not None:
            try:
                self.bridge.close()
            except Exception:
                pass
        self.bridge = None
        self.tuner = None
        self.dev = None
        self._hw_filter_active = False
        self._hw_filter_pids = None

    def _ensure_open_locked(self) -> tuple[core.IT930xBridge, core.CXD2878Tuner]:
        if self.mock_ts:
            raise RuntimeError("Mock mode has no USB hardware.")
        if self.bridge is not None and self.tuner is not None:
            return self.bridge, self.tuner
        dev, usb_core, usb_util = core.open_usb_device(self.vid, self.pid)
        bridge = core.IT930xBridge(dev, usb_core, usb_util)
        tuner = core.CXD2878Tuner(bridge)
        try:
            ver = bridge.hw_init(fw_path=self.fw_path)
            chip_id = tuner.init()
        except Exception:
            bridge.close()
            raise
        self.dev = dev
        self.bridge = bridge
        self.tuner = tuner
        self.fw_version = bridge.fmt_fw_version(ver)
        self.chip_id = chip_id
        self._hw_filter_active = False
        self._hw_filter_pids = None
        return bridge, tuner

    def close(self) -> None:
        self.request_stop()
        self.atsc3.close()
        with self._hw_lock:
            self._close_hw_locked()

    def _stop_pump_locked(self) -> None:
        """Caller must hold _state_lock."""
        self._pump_gen += 1
        self._pump_stop.set()
        for sub in list(self._subscribers.values()):
            sub.close()
        self._subscribers.clear()
        self.active_label = None
        self.active_mode = None
        self.active_freq_hz = None
        self.active_plp = None

    def request_stop(self) -> None:
        with self._transition_lock:
            with self._state_lock:
                self._stop_pump_locked()
                th = self._pump_thread
                self._pump_thread = None
            if th is not None and th.is_alive() and th is not threading.current_thread():
                th.join(timeout=8.0)

    def reset_atsc3_bridge(self, udp_relay_target: Optional[str] = None) -> None:
        with self._state_lock:
            old = self.atsc3
            relay = udp_relay_target if udp_relay_target is not None else self.default_udp_relay
            self.atsc3 = a3bridge.Atsc3BridgeSession(udp_relay_target=relay)
        old.close()

    def find_channel(self, guide_number: str) -> Optional[dict]:
        with self._state_lock:
            for e in self.lineup:
                if str(e.get("guide_number")) == guide_number:
                    return dict(e)
        return None

    def get_lineup_copy(self) -> list[dict]:
        with self._state_lock:
            return [dict(e) for e in self.lineup]

    def get_status(self) -> dict:
        with self._state_lock:
            subs = [
                {
                    "id": s.sub_id,
                    "label": s.label,
                    "program": s.program_number,
                    "pids": sorted(s.resolved_pids) if s.resolved_pids else None,
                    "bytes_sent": s.bytes_sent,
                    "dropped_chunks": s.dropped_chunks,
                }
                for s in self._subscribers.values()
            ]
            return {
                "device_id": self.device_id,
                "friendly_name": self.friendly_name,
                "fw_version": self.fw_version,
                "chip_id": f"0x{self.chip_id:03X}" if self.chip_id is not None else None,
                "scan_in_progress": self.scan_in_progress,
                "epg_scan_in_progress": self.epg_scan_in_progress,
                "auto_scan_triggered": self.auto_scan_triggered,
                "lineup_count": len(self.lineup),
                "active_mode": self.active_mode,
                "active_freq_hz": self.active_freq_hz,
                "active_plp": self.active_plp,
                "active_label": self.active_label,
                "active_clients": len(subs),
                "subscribers": subs,
                "hw_pid_filter": {
                    "enabled": self.enable_hw_pid_filter,
                    "active": self._hw_filter_active,
                    "pids": sorted(self._hw_filter_pids) if self._hw_filter_pids else None,
                },
                "reconnect_count": self.reconnect_count,
                "bytes_streamed": self.bytes_streamed,
                "signal": dict(self.last_status),
                "epg": self.epg.get_stats(),
                "mock": bool(self.mock_ts),
            }

    # --- Subscription & Same-RF Fan-Out ---

    def _compute_union_pids_locked(self) -> Optional[set[int]]:
        """Caller holds _state_lock. Returns None for pass-all."""
        if not self._subscribers or self.active_mode != "atsc1":
            return None
        union: set[int] = {0x0000, 0x1FFB}
        for sub in self._subscribers.values():
            if sub.program_number is None:
                return None
            if sub.resolved_pids is None:
                return None  # wait until all subscribers resolve PAT/PMT
            union.update(sub.resolved_pids)
        # Keep EPG tables flowing while watching ATSC 1.0
        epg_stats = self.epg.get_stats()
        union.update(epg_stats.get("eit_pids", []))
        union.update(epg_stats.get("ett_pids", []))
        if len(union) > core.IT930xBridge.PID_FILTER_MAX:
            return None
        return union

    def subscribe(
        self,
        mode: str,
        freq_hz: int,
        plp: Optional[int],
        label: str,
        program_number: Optional[int] = None,
    ) -> tuple[StreamSubscriber, bool]:
        """Attach client to live RF pump (same-RF shares without re-tune!)."""
        with self._transition_lock:
            need_new_pump = False
            old_thread: Optional[threading.Thread] = None
            with self._state_lock:
                same_rf = (
                    self._pump_thread is not None
                    and self._pump_thread.is_alive()
                    and not self._pump_stop.is_set()
                    and self.active_mode == mode
                    and self.active_freq_hz == freq_hz
                    and self.active_plp == plp
                    and not self.scan_in_progress
                    and not self.epg_scan_in_progress
                )
                if not same_rf:
                    old_thread = self._pump_thread
                    self._stop_pump_locked()
                    self._pump_stop = threading.Event()
                    self.active_mode = mode
                    self.active_freq_hz = freq_hz
                    self.active_plp = plp
                    self.active_label = label
                    self.last_status = {}
                    need_new_pump = True

                gen = self._pump_gen
                sub = StreamSubscriber(
                    sub_id=self._next_sub_id,
                    label=label,
                    program_number=program_number,
                    pump_gen=gen,
                )
                self._next_sub_id += 1
                if same_rf and mode == "atsc1" and program_number is not None:
                    resolved = self.epg.get_program_pids(program_number)
                    if resolved is not None:
                        sub.pat_tsid, sub.pmt_pid, sub.resolved_pids = resolved
                self._subscribers[sub.sub_id] = sub
                self._hw_filter_dirty = True
                stop_ev = self._pump_stop

            if need_new_pump:
                # Wait long enough for an in-flight ATSC 3.0 <-> 1.0 tune/lock loop to release _hw_lock
                if old_thread is not None and old_thread.is_alive():
                    old_thread.join(timeout=8.0)
                th = threading.Thread(
                    target=self._pump_loop,
                    args=(gen, stop_ev, mode, freq_hz, plp),
                    daemon=True,
                )
                with self._state_lock:
                    if self._pump_gen == gen and not stop_ev.is_set():
                        self._pump_thread = th
                        th.start()
            return sub, same_rf

    def unsubscribe(self, sub: StreamSubscriber) -> None:
        sub.close()
        stop_th: Optional[threading.Thread] = None
        with self._state_lock:
            # Ignore stale subscribers from superseded pump generations (e.g. old ATSC 3.0 _drain thread)
            if sub.pump_gen != self._pump_gen:
                return
            self._subscribers.pop(sub.sub_id, None)
            self._hw_filter_dirty = True
            if not self._subscribers and self._pump_thread is not None:
                # Last active client of current generation disconnected -> stop pump cleanly
                self._pump_gen += 1
                self._pump_stop.set()
                stop_th = self._pump_thread
                self._pump_thread = None
                self.active_label = None
                self.active_mode = None
                self.active_freq_hz = None
                self.active_plp = None
        if stop_th is not None and stop_th.is_alive() and stop_th is not threading.current_thread():
            stop_th.join(timeout=3.0)

    def _apply_hw_filter_if_needed(self, bridge: core.IT930xBridge) -> None:
        if not self.enable_hw_pid_filter:
            return
        with self._state_lock:
            if not self._hw_filter_dirty:
                return
            target = self._compute_union_pids_locked()
            self._hw_filter_dirty = False
            if target == self._hw_filter_pids:
                return
        try:
            active = bridge.pid_filter_program(target)
            with self._state_lock:
                self._hw_filter_active = active
                self._hw_filter_pids = set(target) if (active and target is not None) else None
        except Exception as exc:
            print(f"[PIDFilter] Failed to update hardware filter: {exc}", file=sys.stderr, flush=True)

    def _pump_loop(self, gen: int, stop_ev: threading.Event, mode: str, freq_hz: int, plp: Optional[int]) -> None:
        if self.mock_ts:
            self._pump_mock(gen, stop_ev, mode)
            return

        if mode == "atsc1":
            self.epg.begin_tune()

        carry = bytearray()
        synced = False
        tuned_once = False
        last_poll = time.monotonic()

        while not stop_ev.is_set():
            with self._state_lock:
                if self._pump_gen != gen or not self._subscribers:
                    break
            try:
                with self._hw_lock:
                    need_tune = (self.bridge is None or not tuned_once)
                    bridge, tuner = self._ensure_open_locked()
                    if need_tune:
                        if tuned_once:
                            self.reconnect_count += 1
                            print(f"[USB] Reconnected! Re-tuning {mode.upper()} {freq_hz} Hz", flush=True)
                        if mode == "atsc1":
                            tuner.tune_atsc1(freq_hz)
                        else:
                            tuner.tune_atsc3(freq_hz, plp=plp, bw_mhz=6)
                        deadline = time.monotonic() + 8.0
                        locked = False
                        while time.monotonic() < deadline and not stop_ev.is_set():
                            st = tuner.read_status(freq_hz)
                            with self._state_lock:
                                self.last_status = st
                            if st.get("locked"):
                                locked = True
                                break
                            time.sleep(0.35)
                        if not locked:
                            print(
                                f"[Pump] Failed to lock {mode.upper()} {freq_hz} Hz "
                                f"(stop={stop_ev.is_set()}, last={self.last_status})",
                                file=sys.stderr,
                                flush=True,
                            )
                            break
                        bridge.stage_ts_port_cfg()
                        bridge.pid_filter_set_mode(False)
                        bridge.flush_ts_fifo()
                        with self._state_lock:
                            self._hw_filter_active = False
                            self._hw_filter_pids = None
                            self._hw_filter_dirty = True
                        carry.clear()
                        synced = False
                        tuned_once = True

                    self._apply_hw_filter_if_needed(bridge)
                    chunk = bridge.read_ts_chunk(timeout_ms=1000)

                    if not chunk:
                        if time.monotonic() - last_poll > 2.0:
                            st = tuner.read_status(freq_hz)
                            with self._state_lock:
                                self.last_status = st
                            last_poll = time.monotonic()
                        continue

                buf = bytes(carry) + chunk
                if not synced:
                    off = align_ts_offset(buf)
                    if off < 0:
                        carry = bytearray(buf[-(TS_PKT * 3) :])
                        continue
                    buf = buf[off:]
                    synced = True

                rem = len(buf) % TS_PKT
                aligned = buf[: len(buf) - rem] if rem else buf
                carry = bytearray(buf[len(buf) - rem :]) if rem else bytearray()
                if not aligned:
                    continue

                if mode == "atsc1":
                    self.epg.feed_ts(aligned)
                else:
                    self.atsc3.feed_raw_ts(aligned)

                with self._state_lock:
                    subs = list(self._subscribers.values())
                    for sub in subs:
                        if mode == "atsc1" and sub.program_number is not None and sub.resolved_pids is None:
                            resolved = self.epg.get_program_pids(sub.program_number)
                            if resolved is not None:
                                sub.pat_tsid, sub.pmt_pid, sub.resolved_pids = resolved
                                self._hw_filter_dirty = True

                for sub in subs:
                    payload = sub.filter_ts(aligned) if mode == "atsc1" else aligned
                    if payload:
                        sub.push(payload)
                        sub.bytes_sent += len(payload)
                        with self._state_lock:
                            self.bytes_streamed += len(payload)

            except Exception as exc:
                # USB disconnect / unplug recovery path
                if stop_ev.is_set():
                    break
                print(f"[USB] Stream error ({exc}); attempting reconnect...", file=sys.stderr, flush=True)
                with self._hw_lock:
                    self._close_hw_locked()
                time.sleep(1.0)

        with self._state_lock:
            for sub in list(self._subscribers.values()):
                sub.close()

    def _pump_mock(self, gen: int, stop_ev: threading.Event, mode: str) -> None:
        assert self.mock_ts is not None
        data = open(self.mock_ts, "rb").read()
        off = align_ts_offset(data)
        if off > 0:
            data = data[off:]
        if mode == "atsc1":
            self.epg.begin_tune()
            self.epg.feed_ts(data)
        pos = 0
        while not stop_ev.is_set():
            with self._state_lock:
                if self._pump_gen != gen or not self._subscribers:
                    break
            chunk = data[pos : pos + TS_PKT * 64]
            if not chunk:
                pos = 0
                continue
            pos += len(chunk)
            if mode == "atsc1":
                self.epg.feed_ts(chunk)
            else:
                self.atsc3.feed_raw_ts(chunk)
            with self._state_lock:
                subs = list(self._subscribers.values())
                for sub in subs:
                    if mode == "atsc1" and sub.program_number is not None and sub.resolved_pids is None:
                        resolved = self.epg.get_program_pids(sub.program_number)
                        if resolved is not None:
                            sub.pat_tsid, sub.pmt_pid, sub.resolved_pids = resolved
            for sub in subs:
                payload = sub.filter_ts(chunk) if mode == "atsc1" else chunk
                if payload:
                    sub.push(payload)
                    sub.bytes_sent += len(payload)
                    with self._state_lock:
                        self.bytes_streamed += len(payload)
            time.sleep(0.005)

    def stream_subscriber_to(self, sub: StreamSubscriber, wfile, on_start=None) -> int:
        sent = 0
        started = False
        try:
            while not sub.closed:
                try:
                    chunk = sub.queue.get(timeout=2.0)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                if not started:
                    started = True
                    if on_start:
                        on_start()
                wfile.write(chunk)
                wfile.flush()
                sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.unsubscribe(sub)
        return sent

    def start_atsc3_bridge(
        self,
        freq_hz: int,
        plp: Optional[int] = None,
        udp_relay: Optional[str] = None,
        keep_if_active: bool = False,
    ) -> None:
        if keep_if_active:
            with self._state_lock:
                if (
                    self._pump_thread is not None
                    and self._pump_thread.is_alive()
                    and not self._pump_stop.is_set()
                    and self.active_mode == "atsc3"
                    and self.active_freq_hz == freq_hz
                    and self.active_plp == plp
                ):
                    return
        self.reset_atsc3_bridge(udp_relay_target=udp_relay)
        sub, _shared = self.subscribe("atsc3", freq_hz, plp, f"atsc3-bridge:{freq_hz}", program_number=None)

        def _drain():
            try:
                while not sub.closed:
                    try:
                        c = sub.queue.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    if c is None:
                        break
            finally:
                self.unsubscribe(sub)

        threading.Thread(target=_drain, daemon=True).start()

    # --- Channel & EPG Scans ---

    def start_scan(self, channel_spec: str = "2-36", mode_opt: str = "both", dwell_s: float = 2.5) -> bool:
        with self._state_lock:
            if self.scan_in_progress or self.epg_scan_in_progress:
                return False
            self._stop_pump_locked()
            self.scan_in_progress = True
            self.active_label = f"scan:{channel_spec}"
        th = threading.Thread(target=self._run_scan, args=(channel_spec, mode_opt, dwell_s), daemon=True)
        self._scan_thread = th
        th.start()
        return True

    def _run_scan(self, channel_spec: str, mode_opt: str, dwell_s: float) -> None:
        channels = core.parse_channel_spec(channel_spec)
        modes = ["atsc1", "atsc3"] if mode_opt == "both" else [mode_opt]
        new_lineup: list[dict] = []
        try:
            if self.mock_ts:
                data = open(self.mock_ts, "rb").read()
                self.epg.begin_tune()
                self.epg.feed_ts(data)
                for ch in parse_atsc1_tvct(data):
                    new_lineup.append({**ch, "rf_channel": 31, "freq_hz": 575_000_000, "standard": "atsc1", "plp": None})
            else:
                with self._hw_lock:
                    bridge, tuner = self._ensure_open_locked()
                    for mode in modes:
                        for ch in channels:
                            freq = core.na_channel_freq_hz(ch)
                            if mode == "atsc1":
                                tuner.tune_atsc1(freq)
                            else:
                                tuner.tune_atsc3(freq, plp=None, bw_mhz=6)
                            t0 = time.monotonic()
                            deadline = t0 + dwell_s
                            st = None
                            time.sleep(0.35)
                            while True:
                                st = tuner.read_status(freq)
                                elapsed = time.monotonic() - t0
                                if st["locked"]:
                                    break
                                if mode == "atsc3" and st["unlockdetected"] == 1 and elapsed >= 0.9:
                                    break
                                if mode == "atsc1" and st["unlockdetected"] == 1 and st["syncstat"] == 0 and elapsed >= 0.9:
                                    break
                                if time.monotonic() >= deadline:
                                    break
                                time.sleep(0.25)
                            if not st or not st["locked"]:
                                continue
                            bridge.stage_ts_port_cfg()
                            bridge.pid_filter_set_mode(False)
                            bridge.flush_ts_fifo()
                            sample = bytearray()
                            cap_end = time.monotonic() + (1.8 if mode == "atsc1" else 3.0)
                            while time.monotonic() < cap_end and len(sample) < 4 * 1024 * 1024:
                                chunk = bridge.read_ts_chunk(timeout_ms=500)
                                if chunk:
                                    sample.extend(chunk)
                            if mode == "atsc1":
                                off = align_ts_offset(bytes(sample))
                                if off >= 0:
                                    aligned = bytes(sample[off:])
                                    rem = len(aligned) % TS_PKT
                                    if rem:
                                        aligned = aligned[:-rem]
                                    self.epg.begin_tune()
                                    self.epg.feed_ts(aligned)
                                discovered = parse_atsc1_tvct(bytes(sample))
                                if not discovered:
                                    discovered = [{"guide_number": f"{ch}.0", "guide_name": f"RF{ch}", "program": 0, "source_id": 0, "protected": False}]
                                for svc in discovered:
                                    new_lineup.append({**svc, "rf_channel": ch, "freq_hz": freq, "standard": "atsc1", "plp": None})
                            else:
                                discovered = parse_atsc3_slt_from_ts(bytes(sample))
                                if not discovered:
                                    discovered = [{"guide_number": f"{ch}.300", "guide_name": f"ATSC3-RF{ch}", "program": 0, "protected": False}]
                                for svc in discovered:
                                    gnum = svc["guide_number"]
                                    if any(x["guide_number"] == gnum for x in new_lineup):
                                        gnum = f"1{gnum}" if not gnum.startswith("1") else f"{gnum}.3"
                                    new_lineup.append({**svc, "guide_number": gnum, "rf_channel": ch, "freq_hz": freq, "standard": "atsc3", "plp": 0})
            if new_lineup:
                save_lineup(self.lineup_path, new_lineup)
                with self._state_lock:
                    self.lineup = new_lineup
                    self.last_scan_hits = len(new_lineup)
        except Exception as exc:
            print(f"[Scan] Error: {exc}", file=sys.stderr, flush=True)
        finally:
            with self._state_lock:
                self.scan_in_progress = False
                if self.active_label == f"scan:{channel_spec}":
                    self.active_label = None

    def start_epg_scan(self, dwell_s: float = 3.0) -> bool:
        with self._state_lock:
            if self.scan_in_progress or self.epg_scan_in_progress:
                return False
            self._stop_pump_locked()
            self.epg_scan_in_progress = True
            self.active_label = "epg-scan"
        threading.Thread(target=self._run_epg_scan, args=(dwell_s,), daemon=True).start()
        return True

    def _run_epg_scan(self, dwell_s: float) -> None:
        freqs = sorted({int(e["freq_hz"]) for e in self.get_lineup_copy() if e.get("standard") == "atsc1"})
        try:
            with self._hw_lock:
                bridge, tuner = self._ensure_open_locked()
                for freq in freqs:
                    tuner.tune_atsc1(freq)
                    deadline = time.monotonic() + 5.0
                    locked = False
                    while time.monotonic() < deadline:
                        if tuner.read_status(freq).get("locked"):
                            locked = True
                            break
                        time.sleep(0.3)
                    if not locked:
                        continue
                    bridge.stage_ts_port_cfg()
                    bridge.pid_filter_set_mode(False)
                    bridge.flush_ts_fifo()
                    self.epg.begin_tune()
                    t_end = time.monotonic() + dwell_s
                    carry = bytearray()
                    synced = False
                    while time.monotonic() < t_end:
                        c = bridge.read_ts_chunk(timeout_ms=500)
                        if not c:
                            continue
                        buf = bytes(carry) + c
                        if not synced:
                            off = align_ts_offset(buf)
                            if off < 0:
                                carry = bytearray(buf[-(TS_PKT * 3) :])
                                continue
                            buf = buf[off:]
                            synced = True
                        rem = len(buf) % TS_PKT
                        aligned = buf[: len(buf) - rem] if rem else buf
                        carry = bytearray(buf[len(buf) - rem :]) if rem else bytearray()
                        if aligned:
                            self.epg.feed_ts(aligned)
        except Exception as exc:
            print(f"[EPG] Error: {exc}", file=sys.stderr, flush=True)
        finally:
            with self._state_lock:
                self.epg_scan_in_progress = False
                if self.active_label == "epg-scan":
                    self.active_label = None


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------

def make_handler(ctrl: TunerController, scan_channels: str, scan_mode: str, scan_dwell: float):
    class DaemonHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(f"[HTTP] {self.address_string()} - {fmt % args}\n")
            sys.stderr.flush()

        def _base_url(self) -> str:
            host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_address[1]}"
            return f"http://{host}"

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj, status: int = 200) -> None:
            self._send_bytes(status, "application/json", json.dumps(obj, indent=2).encode("utf-8"))

        def _stream_headers(self, content_type: str = "video/mp2t") -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/lineup.post":
                action = (qs.get("scan") or [""])[0]
                if action == "start":
                    started = ctrl.start_scan(scan_channels, scan_mode, scan_dwell)
                    self._send_json({"scan_started": started}, 200 if started else 409)
                    return
                if action == "abort":
                    ctrl.request_stop()
                    self._send_json({"aborted": True})
                    return
            if parsed.path == "/api/epg-scan":
                started = ctrl.start_epg_scan()
                self._send_json({"epg_scan_started": started}, 200 if started else 409)
                return
            self._send_json({"error": "Not found"}, 404)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            base_url = self._base_url()

            if path == "/":
                st = ctrl.get_status()
                html = (
                    "<!doctype html><html><head><title>GTMEDIA HD TV Mate Daemon</title></head>"
                    "<body style='font-family:sans-serif;max-width:760px;margin:2rem auto;'>"
                    f"<h1>{st['friendly_name']}</h1>"
                    f"<p>FW: <code>{st['fw_version']}</code> | Chip: <code>{st['chip_id']}</code> | "
                    f"Channels: <b>{st['lineup_count']}</b> | Active clients: <b>{st['active_clients']}</b></p>"
                    "<ul>"
                    "<li><a href='/discover.json'>/discover.json</a> (HDHomeRun discovery)</li>"
                    "<li><a href='/lineup_status.json'>/lineup_status.json</a></li>"
                    "<li><a href='/lineup.json'>/lineup.json</a></li>"
                    "<li><a href='/lineup.m3u'>/lineup.m3u</a> (VLC / Kodi / Jellyfin IPTV)</li>"
                    "<li><a href='/epg.xml'>/epg.xml</a> (XMLTV EPG guide; trigger <code>/api/epg-scan</code>)</li>"
                    "<li><a href='/status.json'>/status.json</a> (live lock, PID filter, fan-out clients)</li>"
                    "<li><a href='/atsc3/player'>/atsc3/player</a> (ATSC 3.0 SLS / ROUTE/DASH browser)</li>"
                    "<li><a href='/atsc3/status.json'>/atsc3/status.json</a> | <a href='/atsc3/services.json'>/atsc3/services.json</a> | <a href='/atsc3/lls.xml'>/atsc3/lls.xml</a></li>"
                    "</ul>"
                    "<p>Subchannel PID-filtered stream: <code>/auto/v15.4</code> (add <code>?full=1</code> for full mux)</p>"
                    "</body></html>"
                )
                self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
                return

            if path == "/discover.json":
                st = ctrl.get_status()
                self._send_json({
                    "FriendlyName": st["friendly_name"],
                    "Manufacturer": "GTMEDIA Open Driver",
                    "ModelNumber": "HDTV-MATE-23E2-2B02",
                    "FirmwareName": "it930x-cxd2878-userspace",
                    "FirmwareVersion": st["fw_version"],
                    "DeviceID": st["device_id"],
                    "DeviceAuth": "gtmedia-open",
                    "BaseURL": base_url,
                    "LineupURL": f"{base_url}/lineup.json",
                    "TunerCount": 1,
                })
                return

            if path == "/lineup_status.json":
                st = ctrl.get_status()
                self._send_json({
                    "ScanInProgress": 1 if st["scan_in_progress"] else 0,
                    "ScanPossible": 1,
                    "Source": "Antenna",
                    "SourceList": ["Antenna"],
                })
                return

            if path == "/lineup.json":
                self._send_json(format_hdhr_lineup(ctrl.get_lineup_copy(), base_url))
                return

            if path in ("/lineup.post", "/api/epg-scan"):
                self.do_POST()
                return

            if path in ("/lineup.m3u", "/playlist.m3u8"):
                m3u = format_m3u(ctrl.get_lineup_copy(), base_url)
                self._send_bytes(200, "audio/x-mpegurl; charset=utf-8", m3u.encode("utf-8"))
                return

            if path in ("/epg.xml", "/xmltv.xml"):
                xml = ctrl.epg.export_xmltv(
                    extra_lineup=ctrl.get_lineup_copy(),
                    extra_programmes=ctrl.atsc3.get_esg_programmes(),
                )
                self._send_bytes(200, "application/xml; charset=utf-8", xml.encode("utf-8"))
                return

            if path == "/api/psip.json":
                self._send_json(ctrl.epg.get_psip_metadata())
                return

            if path == "/api/alerts.json":
                self._send_json({
                    "alerts": ctrl.epg.get_alerts() + ctrl.atsc3.get_aeat_alerts(),
                    "atsc1_eas": ctrl.epg.get_alerts(),
                    "atsc3_aeat": ctrl.atsc3.get_aeat_alerts(),
                })
                return

            if path == "/status.json":
                self._send_json(ctrl.get_status())
                return

            if path == "/api/stop":
                ctrl.request_stop()
                self._send_json({"stopped": True})
                return

            if path == "/atsc3/player":
                svcs = ctrl.atsc3.get_services()
                rows = []
                for s in svcs:
                    ip = s.get("dst_ip") or ""
                    part_links = " ".join(
                        f"<a href='/atsc3/files/{ip}/{p}'>{p}</a>" for p in s.get("sls_parts", [])
                    )
                    drm = "DRM" if s.get("protected") else "Clear"
                    rows.append(
                        f"<tr><td>{s.get('major')}.{s.get('minor')}</td><td>{s.get('name')}</td>"
                        f"<td>PLP {s.get('plp')}</td><td>{drm}</td><td>{part_links or '—'}</td></tr>"
                    )
                html = (
                    "<!doctype html><html><head><title>ATSC 3.0 Bridge</title></head>"
                    "<body style='font-family:sans-serif;max-width:900px;margin:2rem auto;'>"
                    "<h1>ATSC 3.0 Live ROUTE/SLS Browser</h1>"
                    "<p><a href='/atsc3/services.json'>services.json</a> | <a href='/atsc3/lls.xml'>SLT XML</a> | "
                    "<a href='/atsc3/status.json'>status.json</a></p>"
                    "<table border='1' cellpadding='6' cellspacing='0'>"
                    "<tr><th>Ch</th><th>Name</th><th>PLP</th><th>DRM</th><th>SLS / Manifest Parts</th></tr>"
                    + "".join(rows)
                    + "</table></body></html>"
                )
                self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
                return

            if path == "/atsc3/status.json":
                self._send_json(ctrl.atsc3.get_status())
                return

            if path == "/atsc3/services.json":
                self._send_json(ctrl.atsc3.get_services())
                return

            if path == "/atsc3/lls.json":
                self._send_json(ctrl.atsc3.get_lls_parsed())
                return

            if path == "/atsc3/l1.json":
                with ctrl._hw_lock:
                    if ctrl.tuner is None or ctrl.active_mode != "atsc3":
                        self._send_json({"error": "Not currently tuned to an ATSC 3.0 frequency"}, 409)
                        return
                    self._send_json(ctrl.tuner.read_atsc3_l1_diagnostics())
                return

            if path == "/atsc3/lls.xml":
                table = (qs.get("table") or ["slt"])[0]
                xml = ctrl.atsc3.get_lls_xml(table)
                if not xml:
                    self._send_json({"error": f"LLS table '{table}' not yet received"}, 404)
                    return
                self._send_bytes(200, "application/xml; charset=utf-8", xml.encode("utf-8"))
                return

            if path.startswith("/atsc3/files/"):
                rest = path[len("/atsc3/files/") :]
                if "/" not in rest:
                    self._send_json({"error": "Usage: /atsc3/files/<dst_ip>/<name>"}, 400)
                    return
                dst_ip, obj_name = rest.split("/", 1)
                found = ctrl.atsc3.get_file(dst_ip, obj_name)
                if not found:
                    self._send_json({"error": f"Object {obj_name} for {dst_ip} not found"}, 404)
                    return
                body, ctype = found
                self._send_bytes(200, ctype, body)
                return

            if path == "/atsc3/resolve":
                ch = (qs.get("ch") or [""])[0].strip()
                entry = ctrl.find_channel(ch) if ch else None
                if not entry or entry.get("standard") != "atsc3":
                    self._send_json({"standard": "atsc1", "channel": ch})
                    return
                freq_hz = int(entry["freq_hz"])
                plp = entry.get("plp")
                ctrl.start_atsc3_bridge(freq_hz, plp=plp, keep_if_active=True)
                svcs = ctrl.atsc3.get_services()
                prog = entry.get("program")
                matched = None
                for s in svcs:
                    mm = f"{s.get('major')}.{s.get('minor')}" if s.get("major") is not None else ""
                    if mm == ch or (prog is not None and s.get("service_id") == prog):
                        matched = s
                        break
                mpd_rel = matched.get("mpd_url") if matched else None
                mpd_full = f"{base_url}{mpd_rel}" if mpd_rel else None
                self._send_json({
                    "standard": "atsc3",
                    "channel": ch,
                    "name": entry.get("guide_name") or (matched.get("name") if matched else ch),
                    "freq_hz": freq_hz,
                    "plp": matched.get("plp") if matched else plp,
                    "protected": bool(entry.get("protected") or (matched.get("protected") if matched else False)),
                    "mpd_url": mpd_full,
                    "ready": bool(mpd_full),
                })
                return

            if path == "/atsc3/bridge":
                freq_s = (qs.get("freq") or [None])[0]
                plp_s = (qs.get("plp") or [None])[0]
                udp_relay = (qs.get("udp") or [None])[0]
                if not freq_s:
                    self._send_json({"error": "Usage: /atsc3/bridge?freq=<Hz>[&plp=0..63][&udp=host:port|multicast]"}, 400)
                    return
                freq_hz = int(freq_s)
                plp = int(plp_s) if plp_s is not None else None
                ctrl.start_atsc3_bridge(freq_hz, plp=plp, udp_relay=udp_relay)
                self._send_json({"started": True, "freq_hz": freq_hz, "plp": plp, "udp_relay": udp_relay})
                return

            if path == "/atsc3/pcap":
                freq_s = (qs.get("freq") or [None])[0]
                plp_s = (qs.get("plp") or [None])[0]
                if not freq_s:
                    self._send_json({"error": "Usage: /atsc3/pcap?freq=<Hz>[&plp=0..63]"}, 400)
                    return
                freq_hz = int(freq_s)
                plp = int(plp_s) if plp_s is not None else None
                ctrl.reset_atsc3_bridge()
                sink_lock = threading.Lock()
                sub, _shared = ctrl.subscribe("atsc3", freq_hz, plp, f"atsc3-pcap:{freq_hz}", program_number=None)
                started = [False]

                def _write_pcap(rec: bytes) -> None:
                    if not started[0]:
                        return
                    with sink_lock:
                        self.wfile.write(rec)
                        self.wfile.flush()

                def _begin_pcap() -> None:
                    started[0] = True
                    self._stream_headers("application/vnd.tcpdump.pcap")
                    with sink_lock:
                        self.wfile.write(a3bridge.pcap_global_header())
                        self.wfile.flush()
                    ctrl.atsc3.add_pcap_sink(_write_pcap)

                try:
                    class _Discard:
                        def write(self, _b): pass
                        def flush(self): pass
                    ctrl.stream_subscriber_to(sub, _Discard(), on_start=_begin_pcap)
                finally:
                    ctrl.atsc3.remove_pcap_sink(_write_pcap)
                if not started[0]:
                    self._send_json({"error": f"Failed to lock ATSC3 at {freq_hz} Hz"}, 503)
                return

            if path.startswith("/auto/v"):
                gnum = path[len("/auto/v") :]
                entry = ctrl.find_channel(gnum)
                if not entry:
                    self._send_json({"error": f"Unknown virtual channel {gnum}"}, 404)
                    return
                full_mux = (qs.get("full") or ["0"])[0] == "1"
                mode = entry.get("standard", "atsc1")
                prog = None if (full_mux or mode != "atsc1" or not entry.get("program")) else int(entry["program"])
                sub, _shared = ctrl.subscribe(
                    mode,
                    int(entry["freq_hz"]),
                    entry.get("plp"),
                    f"auto:v{gnum}" + (":full" if full_mux else ""),
                    program_number=prog,
                )
                started = [False]

                def _begin() -> None:
                    started[0] = True
                    self._stream_headers()

                ctrl.stream_subscriber_to(sub, self.wfile, on_start=_begin)
                if not started[0]:
                    self._send_json({"error": f"Failed to lock {mode.upper()} at {entry['freq_hz']} Hz"}, 503)
                return

            if path == "/tune":
                freq_s = (qs.get("freq") or [None])[0]
                mode = (qs.get("mode") or ["atsc1"])[0].lower()
                plp_s = (qs.get("plp") or [None])[0]
                prog_s = (qs.get("program") or [None])[0]
                if not freq_s or mode not in ("atsc1", "atsc3"):
                    self._send_json({"error": "Usage: /tune?freq=<Hz>&mode=<atsc1|atsc3>[&plp=0..63][&program=N]"}, 400)
                    return
                freq_hz = int(freq_s)
                plp = int(plp_s) if plp_s is not None else None
                prog = int(prog_s) if (prog_s is not None and mode == "atsc1") else None
                sub, _shared = ctrl.subscribe(mode, freq_hz, plp, f"tune:{mode}:{freq_hz}", program_number=prog)
                started = [False]

                def _begin() -> None:
                    started[0] = True
                    self._stream_headers()

                ctrl.stream_subscriber_to(sub, self.wfile, on_start=_begin)
                if not started[0]:
                    self._send_json({"error": f"Failed to lock {mode.upper()} at {freq_hz} Hz"}, 503)
                return

            self._send_json({"error": "Not found"}, 404)

    return DaemonHandler


# ---------------------------------------------------------------------------
# Offline Self-Test
# ---------------------------------------------------------------------------

def run_self_test() -> int:
    import tempfile
    from urllib.request import urlopen

    assert align_ts_offset(b"\xAA" * 37 + (b"\x47\x00\x00\x10" + b"\x00" * 184) * 4) == 37

    def _mk_vct_entry(name: str, maj: int, mn: int, prog: int) -> bytes:
        e = bytearray(32)
        e[0:14] = name.encode("utf-16be")[:14].ljust(14, b"\x00")
        struct.pack_into(">I", e, 14, (0xF << 28) | ((maj & 0x3FF) << 18) | ((mn & 0x3FF) << 8))
        struct.pack_into(">H", e, 24, prog)
        return bytes(e)

    vct_entries = b"".join(_mk_vct_entry(f"CH{i}", 15, i, i + 2) for i in range(1, 7))
    vct_body = bytes([0x00, 0x00, 0xC1, 0x00, 0x00, 0x00, 6]) + vct_entries + b"\x00\x00\x00\x00\x00\x00"
    vct_sec = struct.pack(">BH", 0xC8, 0xF000 | len(vct_body)) + vct_body
    pkt1 = bytearray(b"\xFF" * TS_PKT)
    pkt1[0:5] = bytes([0x47, 0x5F, 0xFB, 0x10, 0x00])
    pkt1[5:TS_PKT] = vct_sec[: TS_PKT - 5]
    pkt2 = bytearray(b"\xFF" * TS_PKT)
    pkt2[0:4] = bytes([0x47, 0x1F, 0xFB, 0x11])
    rem = vct_sec[TS_PKT - 5 :]
    pkt2[4 : 4 + len(rem)] = rem
    pkt3 = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xFF" * (TS_PKT - 4)
    assert [c["guide_number"] for c in parse_atsc1_tvct(bytes(pkt1) + bytes(pkt2) + pkt3)] == [
        "15.1", "15.2", "15.3", "15.4", "15.5", "15.6"
    ]

    # Fan-out + single-program filtering using mock PAT/PMT/ES packets
    def _sec_pkt(pid: int, sec: bytes, cc: int = 0) -> bytes:
        p = bytearray(b"\xFF" * TS_PKT)
        p[0:5] = bytes([0x47, 0x40 | ((pid >> 8) & 0x1F), pid & 0xFF, 0x10 | (cc & 0x0F), 0x00])
        p[5 : 5 + len(sec)] = sec
        return bytes(p)

    def _pmt_sec(prog: int, es_pid: int) -> bytes:
        body = struct.pack(">HBBBH H BHH".replace(" ", ""), prog, 0xC1, 0, 0, 0xE000 | es_pid, 0xF000, 0x02, 0xE000 | es_pid, 0xF000)
        head = struct.pack(">BH", 0x02, 0xB000 | (len(body) + 4)) + body
        return head + struct.pack(">I", psip.mpeg2_crc32(head))

    pat_b = struct.pack(">HBBBHHHH", 0x0BDB, 0xC1, 0, 0, 3, 0xE030, 5, 0xE050)
    pat_h = struct.pack(">BH", 0x00, 0xB000 | (len(pat_b) + 4)) + pat_b
    pat_p = _sec_pkt(0x0000, pat_h + struct.pack(">I", psip.mpeg2_crc32(pat_h)))
    pmt3 = _sec_pkt(0x0030, _pmt_sec(3, 0x0031))
    pmt5 = _sec_pkt(0x0050, _pmt_sec(5, 0x0051))
    es3 = bytes([0x47, 0x00, 0x31, 0x10]) + b"\x11" * 184
    es5 = bytes([0x47, 0x00, 0x51, 0x10]) + b"\x22" * 184
    mock_stream = (pat_p + pmt3 + pmt5 + es3 + es5) * 4

    with tempfile.TemporaryDirectory() as td:
        ts_path = os.path.join(td, "mock.ts")
        lineup_path = os.path.join(td, "lineup.json")
        with open(ts_path, "wb") as f:
            f.write(mock_stream)
        save_lineup(lineup_path, [
            {"guide_number": "15.1", "guide_name": "WHRO-HD", "program": 3, "rf_channel": 31, "freq_hz": 575_000_000, "standard": "atsc1", "plp": None},
            {"guide_number": "15.4", "guide_name": "Create", "program": 5, "rf_channel": 31, "freq_hz": 575_000_000, "standard": "atsc1", "plp": None},
        ])
        ctrl = TunerController(core.DEFAULT_VID, core.DEFAULT_PID, None, lineup_path, "23E22B02", "GTMEDIA HD TV Mate", mock_ts=ts_path, enable_hw_pid_filter=False)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctrl, "31", "atsc1", 1.0))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            res = {}
            def _fetch(gn: str):
                with urlopen(f"http://127.0.0.1:{port}/auto/v{gn}", timeout=5) as r:
                    res[gn] = r.read(188 * 12)
            t1 = threading.Thread(target=_fetch, args=("15.1",))
            t2 = threading.Thread(target=_fetch, args=("15.4",))
            t1.start(); t2.start(); t1.join(); t2.join()
            pids_15_1 = {((res["15.1"][i + 1] & 0x1F) << 8) | res["15.1"][i + 2] for i in range(0, len(res["15.1"]), 188)}
            pids_15_4 = {((res["15.4"][i + 1] & 0x1F) << 8) | res["15.4"][i + 2] for i in range(0, len(res["15.4"]), 188)}
            assert 0x0031 in pids_15_1 and 0x0051 not in pids_15_1, pids_15_1
            assert 0x0051 in pids_15_4 and 0x0031 not in pids_15_4, pids_15_4
            epg_xml = urlopen(f"http://127.0.0.1:{port}/epg.xml", timeout=5).read().decode()
            assert "<tv " in epg_xml and 'id="15.4"' in epg_xml
            m3u = urlopen(f"http://127.0.0.1:{port}/lineup.m3u", timeout=5).read().decode()
            assert "url-tvg=" in m3u

            # Rapid ATSC 3.0 <-> ATSC 1.0 switch stress test: stale _drain thread must not kill new pump
            for i in range(6):
                stale_sub, _ = ctrl.subscribe("atsc3", 473_000_000, 0, f"atsc3-stress:{i}", None)
                live_sub, _ = ctrl.subscribe("atsc1", 575_000_000, None, "auto:v15.1", 5)
                ctrl.unsubscribe(stale_sub)  # must be ignored (stale pump_gen)
                chunk = live_sub.queue.get(timeout=3.0)
                assert chunk and len(chunk) >= 188, f"iteration {i}: pump killed by stale unsubscribe!"
                ctrl.unsubscribe(live_sub)
        finally:
            ctrl.close()
            srv.shutdown()
            srv.server_close()

    print("DAEMON SELF-TEST PASSED (TVCT multi-pkt, fan-out PID filter, PAT rewrite, XMLTV, M3U, rapid switch).")
    return 0


def main() -> int:
    if getattr(sys, "frozen", False):
        _exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        _parent = os.path.dirname(_exe_dir)
        _app_root = _parent if (
            os.path.isdir(os.path.join(_parent, "windows"))
            or os.path.isdir(os.path.join(_parent, "firmware"))
        ) else _exe_dir
        default_fw = os.path.join(_app_root, "firmware", "dvb-usb-hdtvmate.fw")
        default_lineup = os.path.join(_app_root, "windows", "winusb_service", "lineup.json")
    else:
        default_fw = "/lib/firmware/dvb-usb-hdtvmate.fw" if sys.platform != "win32" else os.path.join(_REPO_ROOT, "firmware", "dvb-usb-hdtvmate.fw")
        default_lineup = os.path.join(_HERE, "lineup.json")

    ap = argparse.ArgumentParser(description="GTMEDIA HD TV Mate HDHomeRun/IPTV/EPG/ATSC3 daemon")
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1; 0.0.0.0 for LAN)")
    ap.add_argument("--port", type=int, default=5004, help="HTTP listen port (default: 5004)")
    ap.add_argument("--hdhr-udp-port", type=int, default=hdhr_udp.HDHR_DISCOVER_UDP_PORT, help="HDHomeRun UDP discovery port (default: 65001)")
    ap.add_argument("--no-hdhr-udp", action="store_true", help="Disable HDHomeRun UDP discovery responder")
    ap.add_argument("--no-hw-pid-filter", action="store_true", help="Disable IT930x hardware PID filter (use software only)")
    ap.add_argument("--vid", type=lambda x: int(x, 16), default=core.DEFAULT_VID, help="USB VID hex")
    ap.add_argument("--pid", type=lambda x: int(x, 16), default=core.DEFAULT_PID, help="USB PID hex")
    ap.add_argument("--fw", default=default_fw, help="IT930x firmware path")
    ap.add_argument("--lineup", default=default_lineup, help="Lineup JSON path")
    ap.add_argument("--device-id", default="23E22B02", help="HDHomeRun DeviceID hex")
    ap.add_argument("--name", default="GTMEDIA HD TV Mate", help="HDHomeRun FriendlyName")
    ap.add_argument("--scan-channels", default="2-36", help="Channels for /lineup.post?scan=start")
    ap.add_argument("--scan-mode", choices=("both", "atsc1", "atsc3"), default="both", help="Scan mode")
    ap.add_argument("--scan-dwell", type=float, default=2.5, help="Scan dwell seconds per channel")
    ap.add_argument("--scan-on-start", action="store_true", help="Trigger RF scan immediately at startup")
    ap.add_argument("--no-auto-scan", action="store_true", help="Disable automatic first-run scan when lineup.json is missing/empty")
    ap.add_argument("--mock-ts", default=None, help="Serve a local MPEG-TS file instead of USB hardware")
    ap.add_argument("--atsc3-udp-relay", default=None, help="Default ATSC 3.0 UDP relay (host:port or 'multicast')")
    ap.add_argument("--offline-atsc3", default=None, help="Preload an ALP-div-TS capture into /atsc3/*")
    ap.add_argument("--self-test", action="store_true", help="Run offline daemon self-test and exit")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()

    ctrl = TunerController(
        vid=args.vid,
        pid=args.pid,
        fw_path=args.fw if (args.fw and os.path.isfile(args.fw)) else None,
        lineup_path=args.lineup,
        device_id=args.device_id,
        friendly_name=args.name,
        mock_ts=args.mock_ts,
        atsc3_udp_relay=args.atsc3_udp_relay,
        offline_atsc3=args.offline_atsc3,
        enable_hw_pid_filter=not args.no_hw_pid_filter,
    )
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(ctrl, args.scan_channels, args.scan_mode, args.scan_dwell))
    srv.daemon_threads = True

    disc_srv: Optional[hdhr_udp.HdhrDiscoveryServer] = None
    if not args.no_hdhr_udp:
        disc_srv = hdhr_udp.HdhrDiscoveryServer(args.device_id, args.port, bind_host=args.host, udp_port=args.hdhr_udp_port)
        if disc_srv.start():
            print(f"[HDHR-UDP] Listening on {args.host}:{args.hdhr_udp_port}", flush=True)
        else:
            print(f"[HDHR-UDP] Warning: could not bind UDP port {args.hdhr_udp_port}", file=sys.stderr, flush=True)

    def _shutdown(signum, _frame):
        print(f"\n[Daemon] Caught signal {signum}, shutting down...", flush=True)
        if disc_srv:
            disc_srv.stop()
        ctrl.close()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    if args.scan_on_start:
        ctrl.start_scan(args.scan_channels, args.scan_mode, args.scan_dwell)
    elif (
        not args.no_auto_scan
        and not args.mock_ts
        and not args.offline_atsc3
        and (not os.path.isfile(args.lineup) or len(ctrl.get_lineup_copy()) == 0)
    ):
        print(
            f"[Daemon] No lineup found at {args.lineup}; starting first-run RF scan ({args.scan_channels})...",
            flush=True,
        )
        ctrl.auto_scan_triggered = ctrl.start_scan(args.scan_channels, args.scan_mode, args.scan_dwell)

    print(f"[Daemon] Listening on http://{args.host}:{args.port} (fw={ctrl.fw_path or 'none'}, lineup={args.lineup})", flush=True)
    try:
        srv.serve_forever()
    finally:
        if disc_srv:
            disc_srv.stop()
        ctrl.close()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
