#!/usr/bin/env python3
"""Build AFPRO.LMD (LMOD v2 --reloc) with auto-generated precision AF templates."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from mods.plugins.af_pro.af_pro_templates import generate_header  # noqa: E402
from tools.packaging.build_lmod import build as lmod_build  # noqa: E402

TARGET_FW = 0x0374


def build_afpro_lmd(out: Path, *, reloc: bool = True, slot: int = 13) -> Path:
    here = Path(__file__).resolve().parent
    generate_header(here / "af_pro_blobs.h")
    src = here / "af_pro.c"
    out.parent.mkdir(parents=True, exist_ok=True)
    lmod_build(
        src,
        "AFPRO",
        None if reloc else slot,
        out,
        TARGET_FW,
        None,
        reloc=reloc,
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Build AFPRO.LMD plugin")
    ap.add_argument(
        "--out",
        type=Path,
        default=ROOT / "work/build/plugins/AFPRO.LMD",
        help="Output .LMD path",
    )
    args = ap.parse_args()
    build_afpro_lmd(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
