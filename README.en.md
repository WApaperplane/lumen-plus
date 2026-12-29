# LUMEN-Plus — Photo-Centric Lumen Fork for Panasonic LUMIX S5M2 V3.7

[简体中文](README.md) | **English**

An independent S5M2 V3.7 fork of [catf1shi/lumen](https://github.com/catf1shi/lumen), keeping the L1/L2/L3 hot-loading stack, OpenVG/FDL in-camera menu, and SD A/B KV architecture. Lumen-Plus focuses on stills-first additions: on-demand SD-card LUTs (`SDLUT`), burst RAM caching (`SDCACHE`), small-aperture accurate AF (`AFPRO`), and the NAND-free Track-A RAM bridge (`BULB.TXT`).

> [!WARNING]
> Experimental research repository. Flashing or running modified firmware carries real brick risk; anti-brick and SD recovery tooling has not been fully verified on real hardware. No proprietary Panasonic firmware, keys, EEPROM dumps, or prebuilt decrypted artifacts are included.

## Current Status (2026-12-29)

**Track-A QEMU end-to-end validation is complete (final run8, three modes):**

- Full path: `BULB.TXT → LMOD → LUMEN.LMD → SDLUT.LMD`, using the stock RTOS-context RAM debug entry (GDB injection); no NAND writes.
- All modes `main / nosdlut / restock` returned `rc=0` and `qemu_rc=0`, with no residual QEMU process; the disposable NAND copy and stock `stock.raw` SHA-256 stayed unchanged before/after each run.
- Gates passed: LMOD load/return code, Fn binding `DISP. Lumen`, Lumen menu, SDLUT enable `IDENT.CUBE`, switch `SWAPRB.CUBE`, corrupt `BROKEN.CUBE` rejected while preserving the active LUT, disable back to Stock, core stays healthy without `SDLUT.LMD`, and cold reboot restores stock.
- Scope boundary: this entry is neither Service Mode op `0x66` nor a host/baremetal mock, and no real camera or physical card was used. The QEMU ISP does not implement real image processing; validation covers active LUT buffers, internal parameters, OEM GS live view, and UI state only — **not real ISP imaging**.
- Archived evidence: [REPORT.md](evidence/track-a/REPORT.md) · [MATRIX.md](evidence/track-a/MATRIX.md) · [run8](evidence/track-a/final/run8/COMMANDS.md) · [REVIEW.md](evidence/track-a/REVIEW.md)

## Modules & Status

| Module | Purpose | Status |
|---|---|---|
| `BULB.TXT` / `mods/bulb_bridge/` | Track-A RAM-only bridge: build Tier-2 state and launch `LUMEN.LMD` | QEMU Track-A passed; not hardware-verified |
| Core `LUMEN.LMD` (Core ABI v12) | L2 runtime: four-category menu, Fn/My Menu, Mods, A/B KV, Guarded Setting | Loaded and run in Track-A; upstream plugin system retained |
| `SDLUT.LMD` | On-demand SD-card `.cube`/`.cub` reader under `\LUTS\` (up to 32 dirs / 1,024 files), atomic double-buffered switching, < 600 KiB resident | QEMU Track-A verified enable/switch/reject/disable; real ISP output not verified |
| `SDCACHE.LMD` | 64/128 MiB SMU dynamic burst RAM cache, synchronous aggregate write-through, viewfinder HUD | Implemented with host unit tests; QEMU burst stress and hardware testing pending |
| `AFPRO.LMD` | Port of S5M2 V3.7 PDAF-F18 and the 660 B four-module accurate-AF stack into the plugin system | Implemented with offline calibration tooling; hardware effect unverified |
| Upstream Lumen plugins & tools | `PS_MGR`, `CINEA2`, `LOGC3` (source/scripts only), `LITE60`, `ISPCLEAN`, `FLSHFST`, `SHUTTER`, `DUALFMT`, etc. | See [mods/README.md](mods/README.md) and [docs/README.md](docs/README.md) |

## Repository Layout

- `mods/bulb_bridge/`, `mods/plugins/` — Track-A bridge, L3 plugin sources, build and test scripts
- `mods/sd_loader/` — L1/L2 core runtime and shared headers
- `evidence/track-a/` — plan, reports, matrix, driver scripts, patches, run8 logs and screenshots
- `ROADMAP_LUMEN_PLUS.md` — architecture decisions, priorities, and verification gates
- `s5m2-emulator/`, `tools/`, `docs/` — QEMU submodule, upstream toolchain, and reverse-engineering docs

## Testing & Reproduction

Track-A driver and helper scripts live in `evidence/track-a/scripts/`; final commands and artifact manifests are in `evidence/track-a/final/run8/`. Regular unit tests and build entry points are documented in `AGENTS.md` and each module README. Track-A uses a disposable NAND copy and a separate virtual SD card, never a real camera or physical card.

## Boundaries

- This is a stills-first research fork, not a stable release. Run QEMU, cold-boot, and recovery checks yourself before any real-camera use.
- Track-A results cover only the “stock RTOS-context RAM entry + virtual SD card + QEMU-emulated ISP state” path; host/baremetal mocks or test color bars do not count as end-to-end validation or real ISP image quality.
- Track-A performed no NAND writes and did not modify signature verification or keys. Real-camera and physical-card validation must be done separately.

## Credits

Architecture based on [catf1shi/lumen](https://github.com/catf1shi/lumen); design references include [LumiMod/Luminol](https://github.com/LumiMod/Luminol), [LoredCast/lightbulb](https://github.com/LoredCast/lightbulb), and [doubleloves/lumix-s5m2x-research](https://github.com/doubleloves/lumix-s5m2x-research). See upstream docs for the full tool and credit list.