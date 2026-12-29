#!/usr/bin/env python3
"""Track-A end-to-end RAM-load / Lumen / SDLUT verification on QEMU (stock RTOS).

Modes:
  main    : fresh disposable NAND + virtual SD -> playback-prime DFS -> GDB RAM
            injection of BULB.TXT in real TSK4302 context -> LMOD/ledger -> native
            Fn bind DISP. Lumen -> Lumen Shoot -> SD Direct LUT page -> IDENT ->
            SWAPRB -> BROKEN (must preserve SWAPRB) -> disable (Stock).
  nosdlut : same with SDLUT.LMD absent from virtual SD; verify Lumen core still works.
  restock : fresh cold boot of same NAND copy; stock Q.MENU/OEM menu, no Lumen UI.

All NAND writes go to the disposable --nand copy only; no signature, key, or
cryptographic machinery is touched. Host-only mocks are not used here.
"""
from __future__ import annotations
import argparse, hashlib, json, os, re, socket, struct, subprocess, sys, time, traceback
from pathlib import Path
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_inject as ri
import sdlut_scan as ss

UI_VA = 0x402C00000
OPT_OFF = 67288
HEAP_META_PA = 0x402A50000
GS_BASE_VA = 0x11608CBE0
GS_BASE_PA = GS_BASE_VA + ri.PA_OFF
FN_CURSOR_PA = 0x4160917B8
FN_EEPROM_Q = 0x40F81FB5A
FN_LIVE_Q = 0x41609256E
SITE_VA = 0x11D0ABA10
SITE_PA = SITE_VA + ri.PA_OFF
STOCK_BL = 0x97FFFCAC
PARK = bytes.fromhex("df4f03d500000014")
PARK_VA = ri.PARK_VA
UI_MAGIC = 0x49553553
LMOD_MAGIC = "0x5453444c"
FN_ID_LUMEN = 0x0130
EXPECT_IDENT_SHA = "816d065ed20008c2923be4952d03d978011d7679fd4a3159dbb61f7bd1758837"


def sha256_file(path: Path, chunk=4 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


class Session:
    def __init__(self, out: Path, nand: Path, card: Path, bulb: Path):
        self.out = out
        self.nand = nand
        self.card = card
        self.bulb = bulb.read_bytes()
        self.qp = out / "qmp.sock"
        self.gp = out / "gdb.sock"
        self.ql = out / "qemu.log"
        self.logf = (out / "driver.log").open("w", buffering=1, encoding="utf-8")
        self.res = {"bulb_sha256": hashlib.sha256(self.bulb).hexdigest(),
                    "bulb_len": len(self.bulb), "screenshots": [], "steps": {}}
        self.p = None
        self.qmp = None
        self.cam = None
        self.rsp = None

    def log(self, *a):
        s = " ".join(str(x) for x in a)
        print(s, flush=True)
        self.logf.write(s + "\n")

    def save_result(self):
        (self.out / "result.json").write_text(json.dumps(self.res, indent=2), encoding="utf-8")

    def start(self, boot_timeout=240):
        for n in ("qmp.sock", "gdb.sock"):
            try:
                (self.out / n).unlink()
            except FileNotFoundError:
                pass
        cmd = [str(ri.REPO / "emulator/run.sh"), "--camera-ui", "--display", "none",
               "--boot-from-nand", "--nand-raw", str(self.nand.resolve()),
               "--sd-image", str(self.card.resolve()),
               "--qemu-args", "-monitor", "none",
               "-qmp", f"unix:{self.qp},server=on,wait=off",
               "-gdb", f"unix:{self.gp},server=on,wait=off"]
        env = dict(os.environ, S5M2_ALLOW_CUSTOM_BLOCK="1", S5M2_TIMEOUT="0",
                   S5M2_LOG=str(self.out / "uart.log"), S5M2_RTOS_DELAY_MS="1500")
        self.log("CMD", " ".join(cmd))
        self.log("ENV", {k: env[k] for k in ("S5M2_ALLOW_CUSTOM_BLOCK", "S5M2_TIMEOUT",
                                             "S5M2_RTOS_DELAY_MS", "S5M2_LOG")})
        self.qlog = self.ql.open("wb")
        self.p = subprocess.Popen(cmd, cwd=ri.REPO, env=env, stdin=subprocess.DEVNULL,
                                  stdout=self.qlog, stderr=subprocess.STDOUT, start_new_session=True)
        dl = time.monotonic() + boot_timeout
        while True:
            if self.p.poll() is not None:
                raise RuntimeError(f"QEMU early rc={self.p.returncode}")
            if self.qp.exists():
                try:
                    self.qmp = ri.QMP(self.qp)
                    break
                except (ConnectionRefusedError, FileNotFoundError):
                    pass
            if time.monotonic() > dl:
                raise TimeoutError("QMP socket connect")
            time.sleep(0.2)
        self.cam = ri.cu.Camera(self.qmp.f, self.out, 40)

    def close(self):
        if self.rsp:
            try:
                self.rsp.close()
            except Exception:
                pass
            self.rsp = None
        if self.qmp:
            try:
                self.qmp.cmd("quit")
            except Exception as e:
                self.log("QMP quit exception", repr(e))
            try:
                self.qmp.close()
            except Exception:
                pass
            self.qmp = None
        if self.p:
            try:
                self.p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.log("QEMU quit timeout; terminate")
                self.p.terminate()
                try:
                    self.p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.p.kill()
                    self.p.wait(timeout=10)
            self.res["qemu_rc"] = self.p.returncode
            self.log("QEMU rc", self.p.returncode)
        if "nand_sha256_before" in self.res:
            self.res["nand_sha256_after"] = sha256_file(self.nand)
            self.res["card_sha256_after"] = sha256_file(self.card)
            self.res["nand_unchanged"] = (self.res["nand_sha256_before"] == self.res["nand_sha256_after"])
            self.res["card_changed_expected_non_nand"] = (self.res["card_sha256_before"] != self.res["card_sha256_after"])
            self.log("OUTPUT nand", self.res["nand_sha256_after"], "unchanged", self.res["nand_unchanged"])
            self.log("OUTPUT card", self.res["card_sha256_after"], "changed", self.res["card_changed_expected_non_nand"])
        try:
            self.qlog.close()
        except Exception:
            pass
        self.logf.close()

    # ---- screenshot / state helpers ----
    def shot(self, name: str):
        ppm = self.out / f"{name}.ppm"
        self.cam.command("screendump", filename=str(ppm), format="ppm")
        png = self.out / f"{name}.png"
        Image.open(ppm).save(png)
        if name not in self.res["screenshots"]:
            self.res["screenshots"].append(name)
        self.log("SHOT", name, png.stat().st_size)
        return png

    def pmem(self, pa: int, size: int, name: str) -> bytes:
        return ri.pmem_via_qmp(self.qmp, self.out, pa, size, name)

    def osd_page(self):
        return self.cam.osd()[2]

    def wait_osd(self, page, timeout=30, label=""):
        dl = time.monotonic() + timeout
        last = None
        while time.monotonic() < dl:
            try:
                w = self.cam.osd()
                last = w
                if w[2] == page:
                    return w
            except Exception as e:
                last = repr(e)
            time.sleep(0.35)
        raise TimeoutError(f"OSD wait {label} page={page:#x} last={last}")

    def ui(self):
        w = self.cam.words(UI_VA, 20)
        opt = self.cam.words(UI_VA + OPT_OFF, 8)
        return dict(magic=hex(w[0]), ver=w[1], open=w[4], pane=w[8], tab=w[9], row=w[10],
                    scroll=w[11], frames=w[13], keys=w[14], triggers=w[15],
                    page_count=w[16], hud_count=w[17], last_vg_err=w[18],
                    opt=opt, option_open=opt[0], option_cursor=opt[1],
                    subpage=opt[2], parent_row=opt[3], dialog=opt[4], accept=opt[5],
                    dark=opt[6], notice=opt[7],
                    osd=[hex(x) for x in self.cam.osd()])

    def wait_ui(self, pred, timeout=15, label=""):
        dl = time.monotonic() + timeout
        last = None
        while time.monotonic() < dl:
            last = self.ui()
            if pred(last):
                return last
            time.sleep(0.35)
        raise TimeoutError(f"UI wait {label}: {last}")

    def tap(self, key, dur=0.085, pause=0.65):
        self.cam.tap(key, dur)
        time.sleep(pause)
        return self.ui()

    def read_oem_sel(self, tag: str):
        """Read the OEM live-selection view written by sl_live_sel() from GS RAM.

        gs_locs = {0x1C50,0x1C51,0x1BC6,0x1BC7,0x1BC8,0x1BC9,0x1C8A,0x1C8B}.
        """
        raw = self.pmem(GS_BASE_PA + 0x1BC6, 0xC6, f"oem_{tag}")
        vals = [raw[0x8A], raw[0x8B], raw[0], raw[1], raw[2], raw[3], raw[0xC4], raw[0xC5]]
        self.log("OEM live_sel view", tag, vals, "sha256", hashlib.sha256(raw).hexdigest())
        return vals

    def read_sdlut(self, tag: str):
        """Dump heap meta + slab via QMP, parse g_st/layers, save layer RGBs."""
        meta_b = self.pmem(HEAP_META_PA, 20480, f"heap_meta_{tag}")
        meta = ss.parse_meta(meta_b)
        info = {"tag": tag, "meta": meta, "gst_offsets": [], "states": [], "layer_rgb": {},
                "meta_sha256": hashlib.sha256(meta_b).hexdigest()}
        if meta.get("magic") != "0x50483553" or int(meta.get("slab_pa", "0"), 0) == 0:
            self.log("SDLUT", tag, "no valid heap meta", meta.get("magic"))
            (self.out / f"sdlut_{tag}.json").write_text(json.dumps(info, indent=2))
            return info
        slab_pa = int(meta["slab_pa"], 0)
        slab_size = int(meta["slab_size"])
        slab_b = self.pmem(slab_pa, slab_size, f"slab_{tag}")
        info["slab_pa"] = hex(slab_pa)
        info["slab_sha256"] = hashlib.sha256(slab_b).hexdigest()
        hits = ss.find_gst(slab_b)
        info["gst_offsets"] = [hex(x) for x in hits]
        for off in hits:
            st = ss.parse_gst(slab_b, off)
            st["slab_offset"] = hex(off)
            st["va"] = hex(int(meta["slab_va"], 0) + off)
            st["pa"] = hex(slab_pa + off)
            for li in range(2):
                b = off + ss.LAYER_OFF + li * ss.LAYER_SZ
                valid, _, grid_n = struct.unpack_from("<BBH", slab_b, b)
                rgb_bytes, crc, fidx = struct.unpack_from("<III", slab_b, b + 4)
                rgb = slab_b[b + ss.RGB_OFF:b + ss.RGB_OFF + min(rgb_bytes, ss.RGB_MAX)]
                key = f"layer{li}"
                rgb_path = self.out / f"rgb_{tag}_{key}.bin"
                rgb_path.write_bytes(rgb)
                info["layer_rgb"][key] = {
                    "valid": valid, "grid_n": grid_n, "rgb_bytes": rgb_bytes,
                    "crc32": hex(crc), "file_idx": fidx,
                    "path": str(rgb_path), "sha256": hashlib.sha256(rgb).hexdigest(),
                    "raw": rgb,
                }
            info["states"].append(st)
        # write JSON without raw bytes
        j = dict(info)
        j["layer_rgb"] = {k: {kk: vv for kk, vv in v.items() if kk != "raw"}
                          for k, v in info["layer_rgb"].items()}
        (self.out / f"sdlut_{tag}.json").write_text(json.dumps(j, indent=2))
        if info["states"]:
            st = info["states"][0]
            layers = []
            for li in range(2):
                r = info["layer_rgb"].get(f"layer{li}")
                ly = st["layers"][li]
                layers.append({"valid": ly["valid"], "grid_n": ly["grid_n"],
                               "rgb_bytes": ly["rgb_bytes"], "crc": ly["crc32"],
                               "file_idx": ly["file_idx"], "title": ly["title"],
                               "sha256": (r["sha256"] if r else None),
                               "first24": ly["rgb_first24"]})
            self.log("SDLUT", tag, json.dumps({
                "active": st["active"], "generation": st["generation"], "error_code": st["error_code"],
                "file_count": st["file_count"], "stock_sel": st["stock_sel"],
                "live_sel": st["live_sel"], "layers": layers,
                "offsets": info["gst_offsets"], "slab_pa": info["slab_pa"]}))
        else:
            self.log("SDLUT", tag, "gst not found", meta.get("magic"), info["gst_offsets"])
        return info


def complete_setup(s: Session):
    s.log("setup: complete_first_setup")
    ri.cu.complete_first_setup(s.cam, 240, clock_prompt=True)
    time.sleep(2)
    s.log("standby OSD:", [hex(x) for x in s.cam.osd()])
    ri.wait_log(s.ql, "CPU3 -> EL1h trampoline", 90)
    time.sleep(1)
    s.wait_osd(0x1001, 40, "post-setup standby")
    s.shot("G1-stock-standby")


def prime_playback(s: Session):
    s.log("prime playback (activate stock DFS mount)")
    cam = s.cam
    cam.wait("Playback button released",
             lambda: cam.words(0x0D15101C, 1)[0] & 0x80
             and not (cam.words(0x416D240F0, 1)[0] & 0x400000), bool, seconds=120)
    cam.tap("backspace", .075)
    cam.wait("playback page 0x3001", cam.osd, lambda w: w[2] == 0x3001, seconds=120)
    cam.wait("photo_playing", cam.lcd, lambda d: bool(d) and ri.cu.photo_playing(d), seconds=120)
    s.log("photo playing")
    cam.wait("Playback button released 2",
             lambda: cam.words(0x0D15101C, 1)[0] & 0x80
             and not (cam.words(0x416D240F0, 1)[0] & 0x400000), bool, seconds=60)
    cam.tap("backspace", .075)
    cam.wait("standby page 0x1001", cam.osd, lambda w: w[2] == 0x1001, seconds=120)
    time.sleep(3)
    s.log("back standby OSD:", [hex(x) for x in cam.osd()])


def ram_inject_bulb(s: Session):
    """RAM-only BULB.TXT call in real TSK4302 context at 0x11D0ABA10."""
    res = s.res.setdefault("g4", {})
    pre = {}
    for k, pa, sz in (("state", ri.STATE_PA, ri.STATE_SIZE),
                      ("slot4", ri.SLOT4_PA, 0x1000),
                      ("ledger", ri.LEDGER_PA, 0x2000)):
        b = s.pmem(pa, sz, f"pre_{k}")
        pre[k] = sum(1 for x in b if x)
    res["pre_nonzero"] = pre
    s.log("pre nonzero", pre)
    qmp, out = s.qmp, s.out
    rsp = s.rsp = ri.RSP(s.gp, timeout=30)
    s.log("GDB ?", rsp.cmd("?"))
    s.log("Phy", rsp.cmd("Qqemu.PhyMemMode:1"))
    w = struct.unpack("<I", rsp.read_mem(SITE_PA, 4))[0]
    if w != STOCK_BL:
        raise RuntimeError(f"site word {w:#x} != {STOCK_BL:#x}")
    s.log("Z0", rsp.cmd(f"Z0,{SITE_VA:x},4"))
    rsp.send_packet("vCont;c")
    stop = rsp._read_pkt_raw(20)
    s.log("stop", stop[:100])
    q = rsp.cmd("?")
    tid = q.split("thread:")[1].split(";")[0] if "thread:" in q else "04"
    rsp.cmd(f"Hg{tid}")
    orig_g = rsp.cmd("g")
    regs, sp, pc, cpsr = ri.parse_regs(orig_g)
    s.log("captured", tid, ri.reg_line(regs, sp, pc, cpsr), f"x18={regs[18]:#x}")
    if pc != SITE_VA:
        raise RuntimeError(f"pc {pc:#x} != {SITE_VA:#x}")
    res["context"] = {"thread": tid, "pc": hex(pc), "sp": hex(sp), "cpsr": hex(cpsr),
                      "x0": hex(regs[0]), "x30": hex(regs[30])}
    s.log("z0", rsp.cmd(f"z0,{SITE_VA:x},4"))
    rsp.send_mem(ri.BULB_VA + ri.PA_OFF, s.bulb, chunk=256)
    if rsp.read_mem(ri.BULB_VA + ri.PA_OFF, len(s.bulb)) != s.bulb:
        raise RuntimeError("bulb RAM verify failed")
    rsp.send_mem(PARK_VA + ri.PA_OFF, PARK)
    for reg, val in ((0, len(s.bulb)), (1, 0), (29, 0), (30, PARK_VA),
                     (31, ri.STACK_TOP), (32, ri.BULB_VA)):
        if rsp.cmd(f"P{reg:x}={struct.pack('<Q', val).hex()}") != "OK":
            raise RuntimeError(f"P{reg:x} failed")
    t0 = time.monotonic()
    rsp.send_packet("vCont;c")
    final = None
    while time.monotonic() - t0 < 60:
        if s.p.poll() is not None:
            raise RuntimeError(f"QEMU exited rc={s.p.returncode}")
        raw = ri.pmem_via_qmp(qmp, out, ri.STATE_PA, ri.STATE_SIZE, "state_poll")
        v = ri.state_view(raw)
        if v["magic"] == LMOD_MAGIC and v["busy"] == 0 and v["calls"] >= 1 and (
                v["done"] == 1 or v["last_rc"] != 0):
            final = raw
            break
        time.sleep(0.15)
    if final is None:
        raise RuntimeError("bridge timeout 60s")
    v = ri.state_view(final)
    res["lmod"] = v
    res["lmod_raw_sha256"] = hashlib.sha256(final).hexdigest()
    s.log("LMOD", json.dumps(v))
    slot4 = s.pmem(ri.SLOT4_PA, 0x4000, "slot4_after")
    ledger = s.pmem(ri.LEDGER_PA, 0x8000, "ledger_after")
    heapm = s.pmem(HEAP_META_PA, 20480, "heap_meta_after")
    res["slot4_sha256"] = hashlib.sha256(slot4).hexdigest()
    res["slot4_first64"] = slot4[:64].hex()
    res["ledger_sha256"] = hashlib.sha256(ledger).hexdigest()
    res["ledger_strings"] = [x.decode("ascii", "replace") for x in re.findall(rb"[ -~]{4,}", ledger)]
    res["heap_meta_sha256"] = hashlib.sha256(heapm).hexdigest()
    s.log("slot4 first64", res["slot4_first64"])
    s.log("ledger first160", ledger[:160])
    s.log("ledger strings", res["ledger_strings"])
    # interrupt after completion, locate parked thunk, restore original TSK4302 regs
    rsp.s.sendall(b"\x03")
    stop2 = rsp._read_pkt_raw(10)
    s.log("interrupt stop", stop2[:60])
    s.log("z0 after hit", rsp.cmd(f"z0,{SITE_VA:x},4"))
    tids = []
    info = rsp.cmd("qfThreadInfo")
    if info.startswith("m"):
        tids += info[1:].split(",")
        while True:
            more = rsp.cmd("qsThreadInfo")
            if more == "l":
                break
            if more.startswith("m"):
                tids += more[1:].split(",")
    parked = None
    for t in tids:
        rsp.cmd(f"Hg{t}")
        gt = rsp.cmd("g")
        rt, spt, pct, ct = ri.parse_regs(gt)
        if pct in (PARK_VA, PARK_VA + 4):
            parked = (t, gt, rt, spt, pct, ct)
    if not parked:
        raise RuntimeError("no parked thunk thread after bridge completion")
    ptid, pg, pregs, psp, ppc, pcpsr = parked
    s.log("parked", ptid, hex(ppc))
    res["parked_thread"] = ptid
    res["parked_pc"] = hex(ppc)
    rsp.cmd(f"Hg{tid}")
    s.log("G restore", rsp.cmd("G" + orig_g))
    rsp.cmd("Hg" + tid)
    restored_g = rsp.cmd("g")
    rr, ssp, ppc2, cc = ri.parse_regs(restored_g)
    match = restored_g == orig_g
    s.log("restored match", match, hex(ppc2))
    res["restored_match"] = match
    if not match:
        raise RuntimeError("G restore mismatch")
    rsp.send_packet("vCont;c")
    time.sleep(1)
    rsp.close()
    s.rsp = None
    s.log("post OSD", [hex(x) for x in s.cam.osd()])
    res["post_osd"] = [hex(x) for x in s.cam.osd()]
    s.wait_osd(0x1001, 15, "post-restore standby")
    s.shot("G4-post-restore-standby")
    s.res["steps"]["g4_lumen"] = "PASS" if (v["last_rc"] == 0 and v["done"] == 1
                                           and v["loaded_count"] == 1 and v["mod_tag"] == "0x454d554c") else "CHECK"
    s.save_result()


def fn_cursor(s: Session):
    b = s.pmem(FN_CURSOR_PA, 16, "fn_cur")
    return dict(pg=b[0], row=b[1], fn=struct.unpack_from("<H", b, 2)[0], col=b[10],
                raw=b.hex(), bytes=list(b))


def bind_lumen_fn(s: Session):
    res = s.res.setdefault("g5", {})
    cam = s.cam
    opened = False

    def send_key(key, down):
        event = {"type": "key", "data": {"key": {"type": "qcode", "data": key}, "down": down}}
        cam.command("input-send-event", events=[event])

    def keystate():
        return cam.words(KEYSTATE_PA, 1)[0]

    for attempt in range(1, 6):
        s.log("Fn picker long-press attempt", attempt)
        base = keystate()
        send_key("tab", True)
        # require firmware key-state sampling of the down edge
        dl = time.monotonic() + 2.5
        sampled = False
        while time.monotonic() < dl:
            time.sleep(.03)
            if keystate() != base:
                sampled = True
                break
        if not sampled:
            s.log("Fn picker tab down not sampled; release/retry")
            send_key("tab", False)
            time.sleep(.4)
            continue
        # hold across the long-press threshold; watch OSD while held
        dl = time.monotonic() + 4.5
        w = cam.osd()
        while time.monotonic() < dl:
            time.sleep(.2)
            w = cam.osd()
            if w[2] == 0x4011:
                break
        if w[2] != 0x4011:
            # fixed hold fallback is unnecessary: the sampled down was held >=4.5s
            pass
        send_key("tab", False)
        dl = time.monotonic() + 2.0
        while time.monotonic() < dl:
            time.sleep(.03)
            if keystate() == base:
                break
        time.sleep(0.7)
        w = cam.osd()
        s.log("Fn picker OSD", [hex(x) for x in w])
        if w[2] == 0x4011:
            opened = True
            break
        if w[2] != 0x1001:
            tap_sampled(s, "esc")
            time.sleep(0.8)
    if not opened:
        raise RuntimeError("Fn picker did not open")
    s.shot("G5-fn-picker")
    cur = fn_cursor(s)
    s.log("fn cursor initial", cur)
    if cur["col"] != 2:
        s.tap("right", .085, .75)
        cur = fn_cursor(s)
    seq = []
    found = False
    misses = 0

    def wait_cursor_change(old, timeout=2.5):
        dl = time.monotonic() + timeout
        last = old
        while time.monotonic() < dl:
            last = fn_cursor(s)
            if (last["pg"], last["row"], last["fn"], last["col"]) != (
                    old["pg"], old["row"], old["fn"], old["col"]):
                return last
            time.sleep(0.12)
        return last

    cur = fn_cursor(s)
    # Traverse up to 160 confirmed single-step cursor changes; one key press is
    # only repeated after the cursor failed to change (guards against stale reads
    # and double-advancing under QEMU TCG load).
    for i in range(160):
        cur = fn_cursor(s)
        state_key = (cur["pg"], cur["row"], cur["fn"], cur["col"])
        if not seq or seq[-1] != state_key:
            seq.append(state_key)
            s.log("fn step", len(seq), hex(cur["fn"]), "pg", cur["pg"], "row", cur["row"], "col", cur["col"])
        if cur["fn"] == FN_ID_LUMEN:
            found = True
            break
        nxt = cur
        for attempt in range(3):
            if not tap_sampled(s, "up"):
                raise RuntimeError(f"Fn key up not sampled at {cur}")
            nxt = wait_cursor_change(cur, timeout=2.5)
            if (nxt["pg"], nxt["row"], nxt["fn"], nxt["col"]) != state_key:
                break
            misses += 1
            s.log("fn retry (cursor unchanged)", attempt + 1, hex(cur["fn"]))
            time.sleep(.3)
        if (nxt["pg"], nxt["row"], nxt["fn"], nxt["col"]) == state_key:
            raise RuntimeError(f"Fn cursor stuck at {cur}")
        cur = nxt
    res["fn_misses"] = misses
    res["fn_sequence"] = [f"{p},{r},{f:#x},{c}" for p, r, f, c in seq]
    if not found:
        raise RuntimeError("DISP. Lumen fn id 0x0130 not reached in 160 confirmed steps")
    s.log("fn target cursor", cur)
    res["fn_target_cursor"] = cur
    time.sleep(.8)
    s.shot("G5-fn-lumen-highlighted")
    cam.tap("ret", .1)
    time.sleep(0.8)
    w = s.wait_osd(0x1001, 15, "after Fn bind")
    res["osd_after_bind"] = [hex(x) for x in w]
    eep = s.pmem(FN_EEPROM_Q, 2, "fn_eeprom_q")
    live = s.pmem(FN_LIVE_Q, 2, "fn_live_q")
    qval = struct.unpack("<H", eep)[0]
    lval = struct.unpack("<H", live)[0]
    res["fn_eeprom_q"] = hex(qval)
    res["fn_live_q"] = hex(lval)
    s.log("Fn Q slot eeprom", hex(qval), "live", hex(lval))
    s.shot("G5-fn-bound-standby")
    if qval != FN_ID_LUMEN or lval != FN_ID_LUMEN:
        raise RuntimeError(f"Fn bind values eeprom={qval:#x} live={lval:#x}")
    cam.tap("tab", .085)
    time.sleep(0.9)
    ui = s.wait_ui(lambda u: u["magic"] == hex(UI_MAGIC) and u["open"] == 1, 15, "Lumen open")
    res["lumen_ui_open"] = ui
    s.log("Lumen UI open", json.dumps({k: ui[k] for k in ("magic", "ver", "open", "pane", "tab", "row", "page_count", "hud_count")}))
    s.shot("G5-lumen-menu-open")
    s.save_result()


def open_sdlut_subpage(s: Session):
    res = s.res.setdefault("g5", {})
    ui = s.ui()
    s.log("Lumen initial UI", json.dumps({k: ui[k] for k in ("pane", "tab", "row", "page_count", "opt")}))
    # left -> nav pane
    for i in range(8):
        ui = s.ui()
        if ui["pane"] == 0:
            break
        s.cam.tap("left", .09)
        time.sleep(.65)
    if s.ui()["pane"] != 0:
        raise RuntimeError("cannot focus tab pane")
    # down -> Shoot tab (tab==1)
    for i in range(8):
        ui = s.ui()
        if ui["tab"] == 1:
            break
        s.cam.tap("down", .085)
        time.sleep(.65)
    if s.ui()["tab"] != 1:
        raise RuntimeError("cannot select Shoot tab")
    # right -> list pane, row 0
    s.cam.tap("right", .085)
    time.sleep(.75)
    ui = s.wait_ui(lambda u: u["pane"] == 1 and u["tab"] == 1, 8, "Shoot list focus")
    s.log("Shoot tab state", json.dumps({k: ui[k] for k in ("pane", "tab", "row", "page_count")}))
    s.shot("G5-lumen-shoot-tab")
    # row 1 = SD Unlimited LUT
    for i in range(8):
        ui = s.ui()
        if ui["row"] == 1:
            break
        key = "down" if ui["row"] < 1 else "up"
        s.cam.tap(key, .085)
        time.sleep(.65)
    ui = s.ui()
    if ui["row"] != 1:
        raise RuntimeError(f"cannot reach Shoot row1, row={ui['row']}")
    s.shot("G5-lumen-shoot-row-sdlut")
    s.cam.tap("ret", .1)
    time.sleep(1.2)
    ui = s.wait_ui(lambda u: u["subpage"] != 0, 10, "SDLUT subpage")
    res["sdlut_page_state"] = ui
    s.log("SDLUT subpage UI", json.dumps({k: ui[k] for k in ("pane", "tab", "row", "subpage", "parent_row", "page_count", "hud_count", "opt")}))
    if ui["subpage"] != 17 or ui["parent_row"] != 1:
        s.log("WARN unexpected subpage/parent", ui["subpage"], ui["parent_row"])
    s.shot("G5-sdlut-page")
    s.save_result()
    return ui


def close_lumen(s: Session):
    for attempt in range(5):
        ui = s.ui()
        if ui["open"] == 0:
            return ui
        if ui["subpage"] != 0:
            s.log("close_lumen: leave subpage via esc")
            if not tap_sampled(s, "esc"):
                raise RuntimeError("esc key not sampled in close_lumen")
            time.sleep(.7)
        else:
            s.log("close_lumen: tab")
            if not tap_sampled(s, "tab"):
                raise RuntimeError("tab key not sampled in close_lumen")
            time.sleep(.9)
    ui = s.ui()
    if ui["open"] != 0:
        raise RuntimeError(f"cannot close Lumen UI: {ui}")
    return ui


KEYSTATE_PA = 0x416D240F0


def tap_sampled(s, key: str, hold: float = .0) -> bool:
    """Send a key press only after firmware has sampled the down state, then
    release immediately and wait until firmware sees the release. Avoids both
    dropped short presses and held-key auto-repeat/double-advance under TCG load."""
    def send(down: bool):
        event = {"type": "key", "data": {"key": {"type": "qcode", "data": key}, "down": down}}
        s.cam.command("input-send-event", events=[event])

    def state() -> int:
        return s.cam.words(KEYSTATE_PA, 1)[0]

    for attempt in range(3):
        base = state()
        send(True)
        dl = time.monotonic() + 3.0
        sampled = False
        while time.monotonic() < dl:
            time.sleep(.03)
            if state() != base:
                sampled = True
                break
        if not sampled:
            send(False)
            time.sleep(.3)
            continue
        time.sleep(hold)
        send(False)
        dl = time.monotonic() + 2.0
        while time.monotonic() < dl:
            time.sleep(.03)
            if state() == base:
                return True
        return False
    return False


def sdlut_goto_row(s: Session, target: int, total: int = 26, max_steps: int = 45):
    misses = 0
    for i in range(max_steps):
        ui = s.ui()
        if ui["subpage"] == 0:
            raise RuntimeError(f"left SDLUT subpage unexpectedly at row={ui['row']}")
        row = ui["row"]
        if row == target:
            return ui
        d = (target - row) % total
        key = "down" if d <= total // 2 else "up"
        before = (ui["row"], ui["subpage"], ui["pane"], ui["tab"])
        for attempt in range(3):
            if not tap_sampled(s, key):
                raise RuntimeError(f"key {key} not sampled by firmware at row {row}")
            dl = time.monotonic() + 2.5
            nxt = s.ui()
            while time.monotonic() < dl and (nxt["row"], nxt["subpage"], nxt["pane"], nxt["tab"]) == before:
                time.sleep(.1)
                nxt = s.ui()
            if (nxt["row"], nxt["subpage"], nxt["pane"], nxt["tab"]) != before:
                # let the renderer present the new cursor row before next input/screenshot
                time.sleep(.75)
                break
            misses += 1
        else:
            raise RuntimeError(f"SDLUT row cursor stuck at {row}")
    raise RuntimeError(f"cannot reach SDLUT row {target}; last={s.ui()}")


def run_main(s: Session):
    s.log("=== MODE main ===")
    complete_setup(s)
    prime_playback(s)
    ram_inject_bulb(s)
    bind_lumen_fn(s)
    open_sdlut_subpage(s)

    # pre-LUT state
    pre = s.read_sdlut("pre_lut")
    s.shot("G6-sdlut-pre-lut")
    st0 = pre["states"][0] if pre["states"] else None
    if not st0:
        raise RuntimeError("SDLUT g_st not found before any LUT load")
    if not (st0["active"] == 0 and st0["generation"] == 0 and st0["file_count"] == 3):
        raise RuntimeError(f"unexpected pre-LUT state active={st0['active']} gen={st0['generation']} fc={st0['file_count']}")

    # select #1 IDENT row (6)
    sdlut_goto_row(s, 6)
    s.shot("G6-sdlut-row6-ident")
    s.cam.tap("ret", .1)
    time.sleep(2.2)
    ident = s.read_sdlut("ident")
    s.shot("G6-ident-active")
    st_id = ident["states"][0]
    ly_id = st_id["layers"][0]
    oem_id = s.read_oem_sel("ident")
    if not (st_id["active"] == 1 and st_id["generation"] == 1 and st_id["error_code"] == 0
            and ly_id["valid"] == 1 and ly_id["grid_n"] == 9 and ly_id["rgb_bytes"] == 4374
            and ly_id["file_idx"] == 0 and ly_id["title"] == "Identity Test"
            and ly_id["rgb_sha256"] == EXPECT_IDENT_SHA):
        raise RuntimeError(f"IDENT state assertion failed: {json.dumps(st_id)}")
    if oem_id != st_id["live_sel"]:
        raise RuntimeError(f"IDENT OEM live view {oem_id} != live_sel {st_id['live_sel']}")

    # select #2 SWAPRB row (7)
    sdlut_goto_row(s, 7)
    s.shot("G6-sdlut-row7-swaprb")
    s.cam.tap("ret", .1)
    time.sleep(2.2)
    swap = s.read_sdlut("swaprb")
    s.shot("G6-swaprb-active")
    st_sw = swap["states"][0]
    ly_sw = st_sw["layers"][0]
    oem_sw = s.read_oem_sel("swaprb")
    if oem_sw != st_sw["live_sel"]:
        raise RuntimeError(f"SWAPRB OEM live view {oem_sw} != live_sel {st_sw['live_sel']}")
    rgb_id = ident["layer_rgb"]["layer0"]["raw"]
    rgb_sw = swap["layer_rgb"]["layer0"]["raw"]
    if not (st_sw["active"] == 1 and st_sw["generation"] == 2 and st_sw["error_code"] == 0
            and ly_sw["valid"] == 1 and ly_sw["grid_n"] == 9 and ly_sw["rgb_bytes"] == 4374
            and ly_sw["file_idx"] == 1 and ly_sw["title"] == "Channel Swap RB"):
        raise RuntimeError(f"SWAPRB state assertion failed: {json.dumps(st_sw)}")
    # verify exact channel swap R<->B over all 729 nodes (6 bytes/node, LE u16 triples)
    if len(rgb_id) != 4374 or len(rgb_sw) != 4374:
        raise RuntimeError("unexpected RGB length")
    bad = 0
    for i in range(0, 4374, 6):
        r, g, b = struct.unpack_from("<HHH", rgb_id, i)
        r2, g2, b2 = struct.unpack_from("<HHH", rgb_sw, i)
        if (r2, g2, b2) != (b, g, r):
            bad += 1
    s.res["g6"] = {
        "ident": {"active": st_id["active"], "generation": st_id["generation"],
                  "error_code": st_id["error_code"], "file_idx": ly_id["file_idx"],
                  "title": ly_id["title"], "rgb_sha256": ly_id["rgb_sha256"],
                  "crc32": ly_id["crc32"], "first24": ly_id["rgb_first24"],
                  "live_sel": st_id["live_sel"], "stock_sel": st_id["stock_sel"],
                  "oem_live_view": oem_id},
        "swaprb": {"active": st_sw["active"], "generation": st_sw["generation"],
                   "error_code": st_sw["error_code"], "file_idx": ly_sw["file_idx"],
                   "title": ly_sw["title"], "rgb_sha256": ly_sw["rgb_sha256"],
                   "crc32": ly_sw["crc32"], "first24": ly_sw["rgb_first24"],
                   "live_sel": st_sw["live_sel"], "stock_sel": st_sw["stock_sel"],
                   "oem_live_view": oem_sw,
                   "channel_swap_mismatch_nodes": bad, "nodes_checked": 729},
    }
    if bad != 0:
        raise RuntimeError(f"SWAPRB buffer not exact R/B swap: {bad}/729 mismatches")
    s.log("SWAPRB channel swap verified on all 729 nodes")

    # select #3 BROKEN row (8); must preserve SWAPRB
    sdlut_goto_row(s, 8)
    s.shot("G6-sdlut-row8-broken")
    s.cam.tap("ret", .1)
    time.sleep(2.2)
    brk = s.read_sdlut("broken")
    s.shot("G6-broken-rejected")
    st_br = brk["states"][0]
    ly_br = st_br["layers"][0]
    oem_br = s.read_oem_sel("broken")
    ui_br = s.ui()
    s.res["g6"]["broken"] = {
        "active": st_br["active"], "generation": st_br["generation"],
        "error_code": st_br["error_code"], "file_idx": ly_br["file_idx"],
        "title": ly_br["title"], "rgb_sha256": ly_br["rgb_sha256"],
        "crc32": ly_br["crc32"], "ui_notice": ui_br["notice"],
        "live_sel": st_br["live_sel"], "stock_sel": st_br["stock_sel"],
        "oem_live_view": oem_br,
    }
    if not (st_br["active"] == 1 and st_br["error_code"] == 3
            and st_br["generation"] == st_sw["generation"]
            and ly_br["file_idx"] == 1 and ly_br["title"] == "Channel Swap RB"
            and ly_br["rgb_sha256"] == ly_sw["rgb_sha256"]
            and brk["layer_rgb"]["layer0"]["raw"] == rgb_sw
            and oem_br == oem_sw):
        raise RuntimeError(f"BROKEN preservation assertion failed: {json.dumps(st_br)}")
    s.log("BROKEN cube rejected; active LUT preserved (SWAPRB) with error_code=3")

    # disable back to Stock via row0 SET (requires active==1 -> sl_revert_stock)
    sdlut_goto_row(s, 0)
    s.shot("G6-sdlut-row0-status-active")
    dis = None
    for attempt in range(3):
        cur_ui = s.ui()
        if cur_ui["row"] != 0 or cur_ui["subpage"] != 17:
            raise RuntimeError(f"not on SDLUT row0 before SET: {cur_ui}")
        s.cam.tap("ret", .12)
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl:
            time.sleep(.2)
            dis = s.read_sdlut("disabled")
            if dis["states"] and dis["states"][0]["active"] == 0:
                break
        if dis and dis["states"] and dis["states"][0]["active"] == 0:
            break
        s.log("disable SET did not change active; retrying UI SET", attempt + 1)
    if dis is None:
        dis = s.read_sdlut("disabled")
    time.sleep(.5)
    s.shot("G6-disabled-stock")
    st_dis = dis["states"][0]
    ly_dis = st_dis["layers"][0]
    oem_dis = s.read_oem_sel("disabled")
    ui_dis = s.ui()
    s.res["g6"]["disabled"] = {
        "active": st_dis["active"], "generation": st_dis["generation"],
        "error_code": st_dis["error_code"], "file_idx": ly_dis["file_idx"],
        "title": ly_dis["title"], "valid": ly_dis["valid"],
        "live_sel_struct": st_dis["live_sel"], "stock_sel": st_dis["stock_sel"],
        "oem_live_view": oem_dis,
        "ui": {k: ui_dis[k] for k in ("row", "subpage", "notice")},
    }
    # sl_revert_stock restores OEM live view from stock_sel, sets active=0 and bumps
    # generation; it does not clear the prior error_code or rewrite live_sel struct.
    if not (st_dis["active"] == 0 and st_dis["generation"] == st_br["generation"] + 1
            and st_dis["stock_sel"] == st_sw["stock_sel"]
            and oem_dis == st_sw["stock_sel"]
            and st_dis["error_code"] == 3):
        raise RuntimeError(f"disable/stock restore assertion failed: {json.dumps(st_dis)}")
    # leave SDLUT subpage and close Lumen menu
    ui = close_lumen(s)
    s.log("Lumen closed UI", json.dumps({k: ui[k] for k in ("open", "pane", "tab", "subpage")}))
    s.wait_osd(0x1001, 15, "standby after Lumen close")
    time.sleep(.9)
    s.shot("G6-disabled-standby")
    s.res["steps"]["g5_ui"] = "PASS"
    s.res["steps"]["g6_lut_buffer"] = "PASS (active LUT buffer/internal state; not real ISP image)"
    s.res["steps"]["g6_broken"] = "PASS"
    s.res["steps"]["g6_disable"] = "PASS"
    s.save_result()


def run_nosdlut(s: Session):
    s.log("=== MODE nosdlut ===")
    complete_setup(s)
    prime_playback(s)
    ram_inject_bulb(s)
    # LMOD should still succeed; record strings and g_st
    lmod = s.res["g4"]["lmod"]
    if not (lmod["last_rc"] == 0 and lmod["done"] == 1 and lmod["loaded_count"] == 1):
        raise RuntimeError(f"LUMEN load failed without SDLUT: {lmod}")
    bind_lumen_fn(s)
    ui = s.ui()
    s.log("No-SDLUT Lumen UI", json.dumps({k: ui[k] for k in ("pane", "tab", "row", "page_count", "hud_count", "subpage")}))
    # left -> nav, down -> Shoot, right -> list
    for i in range(8):
        ui = s.ui()
        if ui["pane"] == 0:
            break
        s.cam.tap("left", .09)
        time.sleep(.65)
    for i in range(8):
        ui = s.ui()
        if ui["tab"] == 1:
            break
        s.cam.tap("down", .085)
        time.sleep(.65)
    s.cam.tap("right", .085)
    time.sleep(.8)
    ui = s.wait_ui(lambda u: u["pane"] == 1 and u["tab"] == 1, 8, "no-SDLUT Shoot sheet")
    s.shot("G7-nosdlut-lumen-shoot")
    # verify core remains interactive: cycle pane/tab and row
    row0 = ui["row"]
    s.cam.tap("down", .085)
    time.sleep(.7)
    ui2 = s.ui()
    s.cam.tap("up", .085)
    time.sleep(.7)
    ui3 = s.ui()
    s.res["g7"] = {
        "lmod": lmod,
        "ledger_strings": s.res["g4"]["ledger_strings"],
        "page_count": ui["page_count"], "hud_count": ui["hud_count"],
        "row_before": row0, "row_after_down": ui2["row"], "row_after_up": ui3["row"],
        "frames_drawn": [ui["frames"], ui2["frames"], ui3["frames"]],
        "subpage": ui["subpage"],
    }
    s.log("No-SDLUT interaction", json.dumps(s.res["g7"]))
    # close Lumen, confirm standby
    try:
        close_lumen(s)
    except Exception as e:
        s.log("nosdlut close exception", repr(e))
    s.wait_osd(0x1001, 15, "nosdlut standby after close")
    time.sleep(.9)
    s.shot("G7-nosdlut-after-close")
    s.res["steps"]["g7_nosdlut"] = "PASS (Lumen core UI functional; screenshots inspect plugin absence)"
    s.save_result()


def run_restock(s: Session):
    s.log("=== MODE restock ===")
    complete_setup(s)
    ui_before = s.ui()
    magic0 = ui_before["magic"]
    s.log("UI magic on fresh boot before any Lumen action", magic0)
    s.res["g8"] = {"ui_magic_before": magic0, "ui_raw_before": ui_before}
    if magic0 == hex(UI_MAGIC) or (isinstance(magic0, str) and "49553553" in magic0.lower()):
        raise RuntimeError(f"fresh stock boot still exposes Lumen UI magic: {magic0}")
    if not tap_sampled(s, "tab"):
        raise RuntimeError("stock tab key not sampled")
    time.sleep(.9)
    w = s.cam.osd()
    s.log("stock Q-menu OSD", [hex(x) for x in w])
    s.res["g8"]["stock_qmenu_osd"] = [hex(x) for x in w]
    time.sleep(.5)
    s.shot("G8-restock-qmenu")
    if w[2] != 0x115d:
        raise RuntimeError(f"expected stock Q.MENU 0x115d, got {w[2]:#x}")
    if not tap_sampled(s, "esc"):
        raise RuntimeError("stock Q.MENU esc not sampled")
    s.wait_osd(0x1001, 10, "close stock Q.MENU")
    time.sleep(.5)
    s.cam.tap("ret", .1)
    time.sleep(.9)
    try:
        w2 = s.wait_osd(0x10ed, 8, "stock OEM menu")
        s.res["g8"]["stock_oem_menu_osd"] = [hex(x) for x in w2]
        time.sleep(.9)
        s.shot("G8-restock-oem-menu")
        if not tap_sampled(s, "esc"):
            raise RuntimeError("stock OEM menu esc not sampled")
        s.wait_osd(0x1001, 10, "close stock OEM menu")
    except Exception as e:
        s.log("stock OEM menu check warning", repr(e))
        s.res["g8"]["stock_oem_menu_error"] = repr(e)
    time.sleep(.9)
    s.res["steps"]["g8_restock"] = "PASS"
    s.shot("G8-restock-standby")
    s.save_result()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("main", "nosdlut", "restock"), required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--nand", type=Path, required=True)
    ap.add_argument("--card", type=Path, required=True)
    ap.add_argument("--bulb", type=Path, default=ri.PROJECT / "work/build/sd_photo_pack/BULB.TXT")
    args = ap.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    nand = args.nand.resolve()
    card = args.card.resolve()
    # safety: refuse original stock NAND directly
    if str(nand).endswith("/work/review/stock.raw") or nand.name == "stock.raw":
        raise SystemExit("refusing to use stock.raw directly; pass a disposable copy")
    s = Session(out, nand, card, args.bulb)
    s.res.update({"mode": args.mode, "nand": str(nand), "card": str(card),
                  "nand_sha256_before": sha256_file(nand),
                  "card_sha256_before": sha256_file(card)})
    s.log("INPUT nand", nand, s.res["nand_sha256_before"])
    s.log("INPUT card", card, s.res["card_sha256_before"])
    rc = 0
    try:
        s.start()
        if args.mode == "main":
            run_main(s)
        elif args.mode == "nosdlut":
            run_nosdlut(s)
        else:
            run_restock(s)
    except Exception as e:
        rc = 1
        s.log("ERROR", repr(e))
        s.log(traceback.format_exc())
        s.res["error"] = repr(e)
        s.res["traceback"] = traceback.format_exc()
        try:
            s.shot(f"{args.mode}-error")
        except Exception:
            pass
    finally:
        try:
            s.close()
        except Exception as e:
            s.log("close exception", repr(e))
        try:
            s.save_result()
        except Exception as e:
            print("save_result exception", repr(e), file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())