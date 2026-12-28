#!/usr/bin/env python3
"""Offline S5M2X V2.7 -> S5M2 V3.7 anchor porter for AFPRO.LMD.

Scans a local S5M2 V3.7 RTOS image (06_compress_pr_raw.bin or rtdump.bin) using
unique AArch64 instruction-window fingerprints (requiring hits == 1 per module)
and writes a CRC32-protected binary anchor file (\\LUMIX\\AFPRO.CFG) for AFPRO.LMD.
"""
from __future__ import annotations

import argparse
import struct
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path

CFG_MAGIC = 0x52504641  # "AFPR"
CFG_VER = 1
BASE06_DEFAULT = 0x11CA36000

# Module IDs (bit positions)
MOD_PDAF_F18 = 0
MOD_CELL_HYST = 1
MOD_MOV_LOCK = 2
MOD_SLOT_HYST = 3

# Binary layout: header (16 B) + 4 x entry (32 B) = 144 B
# header: <IIII (magic, ver, fw_ver, crc32_of_entries)
# entry : <QQQII (seam_va, ret1_va, ret2_or_page_va, orig_insn, flags)
#   flags bit 0 = valid


@dataclass
class AfAnchor:
    seam_va: int = 0
    ret1_va: int = 0
    ret2_or_page_va: int = 0
    orig_insn: int = 0
    valid: int = 0


def pack_cfg(anchors: list[AfAnchor], fw_ver: int = 0x0374) -> bytes:
    assert len(anchors) == 4
    body = bytearray()
    for a in anchors:
        body += struct.pack(
            "<QQQII",
            a.seam_va,
            a.ret1_va,
            a.ret2_or_page_va,
            a.orig_insn,
            1 if a.valid else 0,
        )
    crc = zlib.crc32(body) & 0xFFFFFFFF
    hdr = struct.pack("<IIII", CFG_MAGIC, CFG_VER, fw_ver, crc)
    return hdr + bytes(body)


def unpack_cfg(data: bytes) -> list[AfAnchor]:
    if len(data) != 16 + 4 * 32:
        raise ValueError("Bad AFPRO.CFG length")
    magic, ver, _fw, crc = struct.unpack_from("<IIII", data, 0)
    if magic != CFG_MAGIC or ver != CFG_VER:
        raise ValueError("Bad AFPRO.CFG magic/version")
    body = data[16:]
    if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
        raise ValueError("Bad AFPRO.CFG CRC32")
    out = []
    for i in range(4):
        s, r1, r2, orig, fl = struct.unpack_from("<QQQII", body, i * 32)
        out.append(AfAnchor(s, r1, r2, orig, fl & 1))
    return out


def scan_masked(buf: bytes, pattern: list[tuple[int, int]], start: int = 0, end: int | None = None) -> list[int]:
    """Return all 4-byte-aligned offsets matching (expected, mask) sequence."""
    if end is None or end > len(buf):
        end = len(buf)
    plen = len(pattern)
    if plen == 0 or end - start < plen * 4:
        return []
    hits: list[int] = []
    w0, m0 = pattern[0]
    limit = end - plen * 4
    for off in range(start & ~3, limit + 1, 4):
        v0 = struct.unpack_from("<I", buf, off)[0]
        if (v0 & m0) != w0:
            continue
        ok = True
        for k in range(1, plen):
            vk = struct.unpack_from("<I", buf, off + k * 4)[0]
            wk, mk = pattern[k]
            if (vk & mk) != wk:
                ok = False
                break
        if ok:
            hits.append(off)
    return hits


def scan_af_anchors(buf: bytes, base_va: int = BASE06_DEFAULT) -> list[AfAnchor]:
    anchors = [AfAnchor() for _ in range(4)]

    # 1. PDAF-F18: ldrh w3, [x0, #0x5c26] == 0x79784C03
    f18_hits = scan_masked(buf, [(0x79784C03, 0xFFFFFFFF)])
    if len(f18_hits) == 1:
        off = f18_hits[0]
        anchors[MOD_PDAF_F18] = AfAnchor(
            seam_va=base_va + off,
            ret1_va=base_va + off + 4,
            ret2_or_page_va=0,
            orig_insn=0x79784C03,
            valid=1,
        )

    # 2. CellHyst: mov w1, #100 (0x52800C81) followed within 0x58 B by return
    # Signature window around 0x393bb8: mov w1,#100; ...; udiv (0x1AC10800 mask 0xFFE0FC00)
    ch_hits = scan_masked(
        buf,
        [
            (0x52800C81, 0xFFFFFFFF),  # mov w1, #100
            (0x1AC10800, 0xFFFFFC00),  # udiv w?, w?, w1
        ],
    )
    if len(ch_hits) == 1:
        off = ch_hits[0]
        seam_va = base_va + off
        anchors[MOD_CELL_HYST] = AfAnchor(
            seam_va=seam_va,
            ret1_va=seam_va + 0x58,
            ret2_or_page_va=seam_va & ~0xFFF,
            orig_insn=0x52800C81,
            valid=1,
        )

    # 3. MovLock: adrp x0, page (0x90000000 mask 0x9F00001F) right after out-of-box cmp
    ml_hits = scan_masked(
        buf,
        [
            (0xF9404BE0, 0xFFFFFFFF),  # ldr x0, [sp, #0x90] context marker
            (0x90000000, 0x9F00001F),  # adrp x0, ... (seam)
        ],
    )
    if len(ml_hits) == 1:
        off = ml_hits[0] + 4
        seam_va = base_va + off
        orig = struct.unpack_from("<I", buf, off)[0]
        anchors[MOD_MOV_LOCK] = AfAnchor(
            seam_va=seam_va,
            ret1_va=seam_va + 4,
            ret2_or_page_va=seam_va + 0x188,
            orig_insn=orig,
            valid=1,
        )

    # 4. SlotHyst: ldr x0, [x15, #0x6c8] == 0xF94365E0 followed by strb w6, [x0, #0x8e] == 0x39023806
    sh_hits = scan_masked(
        buf,
        [
            (0xF94365E0, 0xFFFFFFFF),  # ldr x0, [x15, #0x6c8]
            (0x39023806, 0xFFFFFFFF),  # strb w6, [x0, #0x8e]
        ],
    )
    if len(sh_hits) == 1:
        off = sh_hits[0]
        seam_va = base_va + off
        anchors[MOD_SLOT_HYST] = AfAnchor(
            seam_va=seam_va,
            ret1_va=seam_va + 4,
            ret2_or_page_va=0,
            orig_insn=0xF94365E0,
            valid=1,
        )

    return anchors


def selftest() -> int:
    buf = bytearray(0x40000)
    # Place synthetic unique signatures for all 4 modules
    struct.pack_into("<I", buf, 0x1000, 0x79784C03)
    struct.pack_into("<II", buf, 0x2000, 0x52800C81, 0x1AC10803)
    struct.pack_into("<II", buf, 0x3000, 0xF9404BE0, 0x90000000)
    struct.pack_into("<II", buf, 0x4000, 0xF94365E0, 0x39023806)

    anchors = scan_af_anchors(bytes(buf), BASE06_DEFAULT)
    assert all(a.valid == 1 for a in anchors), f"Expected 4/4 hits: {anchors}"
    raw = pack_cfg(anchors)
    parsed = unpack_cfg(raw)
    assert parsed == anchors

    # Duplicate signature must fail closed (valid == 0)
    struct.pack_into("<I", buf, 0x1800, 0x79784C03)
    anchors2 = scan_af_anchors(bytes(buf), BASE06_DEFAULT)
    assert anchors2[MOD_PDAF_F18].valid == 0
    assert anchors2[MOD_SLOT_HYST].valid == 1
    print("port_v27_to_v37 selftest OK (4/4 unique + duplicate rejection)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Port doubleloves AF-Pro anchors to S5M2 V3.7")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--bin", type=Path, help="Local 06_compress_pr_raw.bin or rtdump.bin")
    ap.add_argument("--base", type=lambda s: int(s, 0), default=BASE06_DEFAULT)
    ap.add_argument("--out", type=Path, help="Output AFPRO.CFG path")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.bin or not args.out:
        ap.error("--bin and --out are required (or use --selftest)")
    data = args.bin.read_bytes()
    anchors = scan_af_anchors(data, args.base)
    names = ["PDAF-F18", "CellHyst", "MovLock", "SlotHyst"]
    for name, a in zip(names, anchors):
        print(f"  {name:10s}: valid={a.valid} seam={a.seam_va:#x} orig={a.orig_insn:#010x}")
    cfg = pack_cfg(anchors)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(cfg)
    print(f"wrote {args.out} ({len(cfg)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
