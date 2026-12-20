#!/usr/bin/env python3
"""Pure-Python extractor for GTMEDIA HD TV Mate firmware (`dvb-usb-hdtvmate.fw`).

Ports `ref/cxd28xx/utils/extract_firmware_hdtvmate.c` to Python with zero
external dependencies. Accepts either:
  - an extracted `liba3_phy_sony.so` (ELF64), or
  - an Android `.apk` / `.xapk` / `.zip` containing `liba3_phy_sony.so`
    (including split APK bundles nested inside `.xapk`).

Usage:
  python tools/extract_fw.py --self-test
  python tools/extract_fw.py firmware/HDTVPlayer.apk --out firmware/dvb-usb-hdtvmate.fw
  python tools/extract_fw.py firmware/liba3_phy_sony.so --out firmware/dvb-usb-hdtvmate.fw
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import struct
import sys
import zipfile
from typing import Optional

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
PT_LOAD = 1
SHT_SYMTAB = 2
SHT_DYNSYM = 11

TARGET_SYMBOL = b"brFirmware_codes"
TARGET_LIB_NAME = "liba3_phy_sony.so"


def _read_cstr(table: bytes, offset: int) -> bytes:
    end = table.find(b"\x00", offset)
    return table[offset:] if end < 0 else table[offset:end]


def _va_to_offset(elf: bytes, e_phoff: int, e_phentsize: int, e_phnum: int, va: int, size: int) -> Optional[int]:
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, _p_flags, p_offset, p_vaddr, _p_paddr, p_filesz, p_memsz, _p_align = struct.unpack_from(
            "<IIQQQQQQ", elf, off
        )
        if p_type != PT_LOAD:
            continue
        if va >= p_vaddr and va + size <= p_vaddr + p_memsz:
            rel = va - p_vaddr
            if rel + size > p_filesz:
                return None  # BSS (unbacked)
            return p_offset + rel
    return None


def extract_symbol_from_elf64(elf: bytes, symbol_name: bytes = TARGET_SYMBOL) -> bytes:
    if len(elf) < 64 or elf[:4] != ELF_MAGIC or elf[4] != ELFCLASS64:
        raise ValueError("Input is not a valid ELF64 file.")
    if elf[5] != 1:
        raise ValueError("Only little-endian ELF64 is supported.")

    (
        _e_type,
        _e_machine,
        _e_version,
        _e_entry,
        e_phoff,
        e_shoff,
        _e_flags,
        _e_ehsize,
        e_phentsize,
        e_phnum,
        e_shentsize,
        e_shnum,
        e_shstrndx,
    ) = struct.unpack_from("<HHIQQQIHHHHHH", elf, 16)

    if e_shoff == 0 or e_shnum == 0:
        raise ValueError("ELF64 has no section headers.")

    def sh_entry(idx: int):
        return struct.unpack_from("<IIQQQQIIQQ", elf, e_shoff + idx * e_shentsize)

    shstr_hdr = sh_entry(e_shstrndx)
    shstr_off, shstr_size = shstr_hdr[4], shstr_hdr[5]
    shstrtab = elf[shstr_off : shstr_off + shstr_size]

    symtab_hdr = None
    dynsym_hdr = None
    for i in range(e_shnum):
        hdr = sh_entry(i)
        sh_name, sh_type = hdr[0], hdr[1]
        name = _read_cstr(shstrtab, sh_name)
        if sh_type == SHT_SYMTAB and name == b".symtab":
            symtab_hdr = hdr
        elif sh_type == SHT_DYNSYM and name == b".dynsym":
            dynsym_hdr = hdr

    use_hdr = symtab_hdr or dynsym_hdr
    if use_hdr is None:
        raise ValueError("No .symtab or .dynsym section found in ELF64.")

    sym_off, sym_size, sym_link, sym_entsize = use_hdr[4], use_hdr[5], use_hdr[6], use_hdr[9]
    if sym_entsize < 24:
        sym_entsize = 24
    str_hdr = sh_entry(sym_link)
    strtab = elf[str_hdr[4] : str_hdr[4] + str_hdr[5]]

    nsyms = sym_size // sym_entsize
    for i in range(nsyms):
        soff = sym_off + i * sym_entsize
        st_name, _st_info, _st_other, _st_shndx, st_value, st_size = struct.unpack_from("<IBBHQQ", elf, soff)
        if _read_cstr(strtab, st_name) != symbol_name:
            continue
        if st_size == 0:
            raise ValueError(f"Symbol {symbol_name.decode()} has zero size.")
        file_off = _va_to_offset(elf, e_phoff, e_phentsize, e_phnum, st_value, st_size)
        if file_off is None:
            raise ValueError(f"Could not resolve VA 0x{st_value:X} for {symbol_name.decode()}.")
        return elf[file_off : file_off + st_size]

    raise LookupError(f"Symbol {symbol_name.decode()} not found in {nsyms} symbols.")


def _find_so_in_zip(zf: zipfile.ZipFile, depth: int = 0) -> list[tuple[str, bytes]]:
    matches: list[tuple[str, bytes]] = []
    for info in zf.infolist():
        lower = info.filename.lower()
        if lower.endswith(TARGET_LIB_NAME):
            matches.append((info.filename, zf.read(info)))
        elif depth < 2 and lower.endswith(".apk"):
            try:
                inner_bytes = zf.read(info)
                with zipfile.ZipFile(io.BytesIO(inner_bytes)) as inner_zf:
                    for sub_name, sub_data in _find_so_in_zip(inner_zf, depth + 1):
                        matches.append((f"{info.filename}!/{sub_name}", sub_data))
            except zipfile.BadZipFile:
                continue
    return matches


def load_elf_bytes(input_path: str) -> tuple[str, bytes]:
    with open(input_path, "rb") as f:
        raw = f.read()
    if raw[:4] == ELF_MAGIC:
        return input_path, raw
    if raw[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            matches = _find_so_in_zip(zf)
        if not matches:
            raise FileNotFoundError(f"{TARGET_LIB_NAME} not found inside {input_path}.")
        # Prefer arm64-v8a / 64-bit ELF entry
        for name, data in matches:
            if len(data) >= 5 and data[:4] == ELF_MAGIC and data[4] == ELFCLASS64:
                return name, data
        raise ValueError(f"Found {len(matches)} copy(ies) of {TARGET_LIB_NAME}, none are ELF64.")
    raise ValueError(f"Unrecognized file type (expected ELF64 or APK/XAPK/ZIP): {input_path}")


def _build_synthetic_elf64(sym_name: bytes, payload: bytes) -> bytes:
    """Build a minimal valid ELF64 with one PT_LOAD, .dynsym, .dynstr, and .shstrtab."""
    va_base = 0x1000
    data_off = 0x100
    strtab = b"\x00" + sym_name + b"\x00"
    sym_entry = struct.pack("<IBBHQQ", 1, 0x11, 0, 1, va_base + data_off, len(payload))
    undef_sym = b"\x00" * 24
    dynsym = undef_sym + sym_entry
    shstrtab = b"\x00.dynsym\x00.dynstr\x00.shstrtab\x00"

    buf = bytearray(data_off)
    buf.extend(payload)
    dynsym_off = len(buf)
    buf.extend(dynsym)
    dynstr_off = len(buf)
    buf.extend(strtab)
    shstr_off = len(buf)
    buf.extend(shstrtab)
    shoff = len(buf)

    # Section headers: NULL, .dynsym, .dynstr, .shstrtab
    def make_sh(name, stype, flags, addr, off, size, link, info, align, entsize):
        return struct.pack("<IIQQQQIIQQ", name, stype, flags, addr, off, size, link, info, align, entsize)

    buf.extend(make_sh(0, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    buf.extend(make_sh(1, SHT_DYNSYM, 0, 0, dynsym_off, len(dynsym), 2, 1, 8, 24))
    buf.extend(make_sh(9, 3, 0, 0, dynstr_off, len(strtab), 0, 0, 1, 0))
    buf.extend(make_sh(17, 3, 0, 0, shstr_off, len(shstrtab), 0, 0, 1, 0))

    # Program header: PT_LOAD covering payload
    ph = struct.pack("<IIQQQQQQ", PT_LOAD, 4, 0, va_base, va_base, shoff, shoff, 0x1000)
    buf[64 : 64 + len(ph)] = ph

    # ELF64 header
    eh = bytearray(64)
    eh[0:4] = ELF_MAGIC
    eh[4] = ELFCLASS64
    eh[5] = 1  # little-endian
    eh[6] = 1  # EV_CURRENT
    struct.pack_into("<HHIQQQIHHHHHH", eh, 16, 3, 183, 1, 0, 64, shoff, 0, 64, 56, 1, 64, 4, 3)
    buf[0:64] = eh
    return bytes(buf)


def run_self_test() -> int:
    sample_fw = bytes([0x03, 0x00, 0x00, 0x01, 0x00, 0x00, 0x04, 0xDE, 0xAD, 0xBE, 0xEF])
    elf = _build_synthetic_elf64(TARGET_SYMBOL, sample_fw)
    extracted = extract_symbol_from_elf64(elf)
    assert extracted == sample_fw

    # Test nested XAPK -> split APK -> lib/arm64-v8a/liba3_phy_sony.so
    inner_apk = io.BytesIO()
    with zipfile.ZipFile(inner_apk, "w") as izf:
        izf.writestr(f"lib/arm64-v8a/{TARGET_LIB_NAME}", elf)
    outer_xapk = io.BytesIO()
    with zipfile.ZipFile(outer_xapk, "w") as ozf:
        ozf.writestr("config.arm64_v8a.apk", inner_apk.getvalue())
    with zipfile.ZipFile(io.BytesIO(outer_xapk.getvalue())) as zf:
        matches = _find_so_in_zip(zf)
    assert len(matches) == 1
    assert extract_symbol_from_elf64(matches[0][1]) == sample_fw

    print("SELF-TEST PASSED (ELF64 brFirmware_codes + nested XAPK extraction).")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Extract dvb-usb-hdtvmate.fw from HDTV Player APK or liba3_phy_sony.so")
    ap.add_argument("input", nargs="?", help="Path to .apk, .xapk, or liba3_phy_sony.so")
    ap.add_argument("--out", default=os.path.join("firmware", "dvb-usb-hdtvmate.fw"), help="Output firmware path")
    ap.add_argument("--self-test", action="store_true", help="Run offline extractor unit test")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()
    if not args.input:
        ap.print_help()
        return 1

    src_name, elf = load_elf_bytes(args.input)
    fw = extract_symbol_from_elf64(elf)

    # Validate IT930x scatter block framing via poc_tuner if present
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import poc_tuner
        blocks = poc_tuner.parse_firmware_blocks(fw)
        block_info = f"{len(blocks)} valid IT930x scatter blocks"
    except Exception as exc:
        block_info = f"warning: scatter validation failed ({exc})"

    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "wb") as f:
        f.write(fw)

    sha256 = hashlib.sha256(fw).hexdigest()
    print(f"Source   : {src_name}")
    print(f"Output   : {args.out} ({len(fw)} bytes, {block_info})")
    print(f"SHA-256  : {sha256}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
