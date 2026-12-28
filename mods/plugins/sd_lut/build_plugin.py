#!/usr/bin/env python3
"""Build SDLUT.LMD (LMOD v2 --reloc, Metol-style unlimited on-demand SD LUT)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from tools.packaging.build_lmod import build as lmod_build  # noqa: E402

TARGET_FW = 0x0374


def build_sdlut_lmd(out: Path, *, reloc: bool = True, slot: int = 12) -> Path:
    src = Path(__file__).resolve().parent / "sd_lut.c"
    out.parent.mkdir(parents=True, exist_ok=True)
    lmod_build(
        src,
        "SDLUT",
        None if reloc else slot,
        out,
        TARGET_FW,
        None,
        reloc=reloc,
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Build SDLUT.LMD plugin")
    ap.add_argument(
        "--out",
        type=Path,
        default=ROOT / "work/build/plugins/SDLUT.LMD",
        help="Output .LMD path",
    )
    args = ap.parse_args()
    build_sdlut_lmd(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
