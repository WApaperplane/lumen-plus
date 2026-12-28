#!/usr/bin/env python3
"""Build SDCACHE.LMD (LMOD v2 --reloc, Core ABI v12)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from tools.packaging.build_lmod import build as lmod_build  # noqa: E402

TARGET_FW = 0x0374


def build_sdcache_lmd(out: Path, *, reloc: bool = True, slot: int = 11) -> Path:
    src = Path(__file__).resolve().parent / "sd_cache.c"
    out.parent.mkdir(parents=True, exist_ok=True)
    lmod_build(
        src,
        "SDCACHE",
        None if reloc else slot,
        out,
        TARGET_FW,
        None,
        reloc=reloc,
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Build SDCACHE.LMD plugin")
    ap.add_argument(
        "--out",
        type=Path,
        default=ROOT / "work/build/plugins/SDCACHE.LMD",
        help="Output .LMD path",
    )
    args = ap.parse_args()
    build_sdcache_lmd(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
