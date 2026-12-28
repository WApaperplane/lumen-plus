#!/usr/bin/env python3
"""Build & audit Track-A RAM-only Service Mode bridge (BULB.TXT) for Lumen-Plus.

Compiles mods/bulb_bridge/bulb_bridge.c into a flat AArch64 binary linked at
0x1C4400000 (offset 0 == bulb_bridge_entry), enforces zero .data/.bss, and runs
Capstone instruction auditing (zero FP/SIMD/LSE, zero forbidden ops).
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.packaging.build_lmod import audit_instructions  # noqa: E402

LOAD_VA = 0x1C4400000
MAX_SIZE = 0x10000


def build_bridge(out_path: Path) -> bytes:
    clang = shutil.which("clang")
    lld = shutil.which("ld.lld")
    objcopy = shutil.which("llvm-objcopy") or shutil.which("objcopy")
    readelf = shutil.which("llvm-readelf") or shutil.which("readelf")
    if not clang or not lld or not objcopy:
        raise RuntimeError("Missing clang, ld.lld, or objcopy")

    src = Path(__file__).resolve().parent / "bulb_bridge.c"
    ld_script = Path(__file__).resolve().parent / "bulb_bridge.ld"

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        obj = td_p / "bulb_bridge.o"
        elf = td_p / "bulb_bridge.elf"
        raw = td_p / "BULB.TXT"

        subprocess.run(
            [
                clang,
                "--target=aarch64-none-elf",
                "-march=armv8-a+nofp+nosimd",
                "-mgeneral-regs-only",
                "-mstrict-align",
                "-mno-outline-atomics",
                "-ffreestanding",
                "-fno-builtin",
                "-fno-stack-protector",
                "-fno-asynchronous-unwind-tables",
                "-fno-unwind-tables",
                "-Os",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-c",
                str(src),
                "-o",
                str(obj),
            ],
            check=True,
        )

        subprocess.run(
            [
                lld,
                "-T",
                str(ld_script),
                "--gc-sections",
                "-nostdlib",
                str(obj),
                "-o",
                str(elf),
            ],
            check=True,
        )

        if readelf:
            sec = subprocess.run(
                [readelf, "-S", "-W", str(elf)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            for bad in (" .data ", " .bss "):
                if bad in sec:
                    raise RuntimeError(f"Forbidden mutable section {bad.strip()} in bulb_bridge.elf")

            syms = subprocess.run(
                [readelf, "-s", "-W", str(elf)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            entry_ok = False
            for line in syms.splitlines():
                parts = line.split()
                if len(parts) >= 8 and parts[-1] == "bulb_bridge_entry":
                    addr = int(parts[1], 16)
                    if addr != LOAD_VA:
                        raise RuntimeError(
                            f"bulb_bridge_entry at {addr:#x}, expected {LOAD_VA:#x}"
                        )
                    entry_ok = True
            if not entry_ok:
                raise RuntimeError("bulb_bridge_entry symbol not found")

        subprocess.run(
            [objcopy, "-O", "binary", str(elf), str(raw)],
            check=True,
        )
        payload = raw.read_bytes()

        if len(payload) == 0 or len(payload) > MAX_SIZE:
            raise RuntimeError(f"Unexpected bridge size: {len(payload)} bytes")

        # Audit .text range via Capstone (get .text size from readelf if available)
        text_size = len(payload)
        if readelf:
            sec = subprocess.run(
                [readelf, "-S", "-W", str(elf)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            for line in sec.splitlines():
                if " .text " in line:
                    parts = line.split()
                    idx = parts.index(".text")
                    # [Nr] Name Type Address Off Size ...
                    text_size = int(parts[idx + 4], 16)
                    break

        audit_instructions(payload, LOAD_VA, [(0, text_size)])

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(payload)
        return payload


def main() -> int:
    ap = argparse.ArgumentParser(description="Build Track-A BULB.TXT bridge for Lumen-Plus")
    ap.add_argument(
        "--out",
        type=Path,
        default=ROOT / "work/build/bulb_bridge/BULB.TXT",
        help="Output flat binary path (default: work/build/bulb_bridge/BULB.TXT)",
    )
    args = ap.parse_args()
    data = build_bridge(args.out)
    sha = hashlib.sha256(data).hexdigest()[:16]
    print(f"wrote {args.out} ({len(data)} bytes, entry={LOAD_VA:#x}, sha256={sha}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
