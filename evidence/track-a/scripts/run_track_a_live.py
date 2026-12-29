#!/usr/bin/env python3
"""Track-A interactive harness: stock boot -> prime SD via playback -> GDB BULB load ->
restore TSK4302 -> local Unix-socket control for menu/screenshot/LUT experiments."""
from __future__ import annotations
import argparse, hashlib, json, os, socket, struct, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_inject as ri

PA_OFF = ri.PA_OFF; BULB_VA = ri.BULB_VA; PARK_VA = ri.PARK_VA; STACK_TOP = ri.STACK_TOP
STATE_PA = ri.STATE_PA; STATE_SIZE = ri.STATE_SIZE; SLOT4_PA = ri.SLOT4_PA; LEDGER_PA = ri.LEDGER_PA
HEAP_META_PA = 0x402A50000
SITE_VA = 0x11D0ABA10; SITE_PA = SITE_VA + PA_OFF; STOCK_BL = 0x97FFFCAC
PARK = bytes.fromhex("df4f03d500000014")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--card", type=Path, required=True)
    ap.add_argument("--nand", type=Path, required=True)
    ap.add_argument("--bulb", type=Path, default=ri.PROJECT / "work/build/sd_photo_pack/BULB.TXT")
    ap.add_argument("--boot-timeout", type=int, default=240)
    ap.add_argument("--no-prime", action="store_true")
    args = ap.parse_args()
    out = args.out.resolve(); out.mkdir(parents=True, exist_ok=True)
    for n in ("qmp.sock", "gdb.sock", "ctrl.sock"):
        try: (out / n).unlink()
        except FileNotFoundError: pass
    qp, gp, ql = out / "qmp.sock", out / "gdb.sock", out / "qemu.log"
    cmd = [str(ri.REPO / "emulator/run.sh"), "--camera-ui", "--display", "none",
           "--boot-from-nand", "--nand-raw", str(args.nand.resolve()),
           "--sd-image", str(args.card.resolve()),
           "--qemu-args", "-monitor", "none",
           "-qmp", f"unix:{qp},server=on,wait=off",
           "-gdb", f"unix:{gp},server=on,wait=off"]
    env = dict(os.environ, S5M2_ALLOW_CUSTOM_BLOCK="1", S5M2_TIMEOUT="0",
               S5M2_LOG=str(out / "uart.log"), S5M2_RTOS_DELAY_MS="1500")
    bulb = args.bulb.read_bytes()
    logf = (out / "driver.log").open("w", buffering=1)
    def log(*a):
        s = " ".join(str(x) for x in a); print(s, flush=True); logf.write(s + "\n")
    res = {"bulb_sha256": hashlib.sha256(bulb).hexdigest(), "bulb_len": len(bulb)}
    with ql.open("wb") as qlog:
        p = subprocess.Popen(cmd, cwd=ri.REPO, env=env, stdin=subprocess.DEVNULL,
                             stdout=qlog, stderr=subprocess.STDOUT, start_new_session=True)
        qmp = rsp = None; srv = None
        try:
            dl = time.monotonic() + args.boot_timeout
            while True:
                if p.poll() is not None: raise RuntimeError(f"QEMU early rc={p.returncode}")
                if qp.exists():
                    try: qmp = ri.QMP(qp); break
                    except (ConnectionRefusedError, FileNotFoundError): pass
                if time.monotonic() > dl: raise TimeoutError("QMP connect")
                time.sleep(0.2)
            cam = ri.cu.Camera(qmp.f, out, 40)
            log("setup")
            ri.cu.complete_first_setup(cam, args.boot_timeout, clock_prompt=True)
            time.sleep(2)
            log("standby OSD:", [hex(x) for x in cam.osd()])
            ri.wait_log(ql, "CPU3 -> EL1h trampoline", 60); time.sleep(1)
            if not args.no_prime:
                log("prime playback")
                cam.wait("Playback button released",
                         lambda: cam.words(0x0D15101C, 1)[0] & 0x80
                         and not (cam.words(0x416D240F0, 1)[0] & 0x400000), bool, seconds=120)
                cam.tap("backspace", .075)
                cam.wait("playback page 0x3001", cam.osd, lambda w: w[2] == 0x3001, seconds=120)
                cam.wait("photo_playing", cam.lcd, lambda d: bool(d) and ri.cu.photo_playing(d), seconds=120)
                log("photo playing")
                cam.wait("Playback button released 2",
                         lambda: cam.words(0x0D15101C, 1)[0] & 0x80
                         and not (cam.words(0x416D240F0, 1)[0] & 0x400000), bool, seconds=60)
                cam.tap("backspace", .075)
                cam.wait("standby page 0x1001", cam.osd, lambda w: w[2] == 0x1001, seconds=120)
                time.sleep(3)
                log("back standby OSD:", [hex(x) for x in cam.osd()])
            pre = {k: sum(1 for b in ri.pmem_via_qmp(qmp, out, pa, sz, f"pre_{k}") if b)
                   for k, pa, sz in (("state", STATE_PA, STATE_SIZE), ("slot4", SLOT4_PA, 0x1000), ("ledger", LEDGER_PA, 0x2000))}
            log("pre nonzero", pre)
            rsp = ri.RSP(gp, timeout=30); log("GDB ?", rsp.cmd("?")); log("Phy", rsp.cmd("Qqemu.PhyMemMode:1"))
            w = struct.unpack("<I", rsp.read_mem(SITE_PA, 4))[0]
            if w != STOCK_BL: raise RuntimeError(f"site word {w:#x}")
            log("Z0", rsp.cmd(f"Z0,{SITE_VA:x},4")); rsp.send_packet("vCont;c")
            stop = rsp._read_pkt_raw(20)
            log("stop", stop[:100])
            q = rsp.cmd("?"); tid = q.split("thread:")[1].split(";")[0] if "thread:" in q else "04"
            rsp.cmd(f"Hg{tid}"); orig_g = rsp.cmd("g")
            regs, sp, pc, cpsr = ri.parse_regs(orig_g)
            log("captured", tid, ri.reg_line(regs, sp, pc, cpsr), f"x18={regs[18]:#x}")
            if pc != SITE_VA: raise RuntimeError(f"pc {pc:#x}")
            log("z0", rsp.cmd(f"z0,{SITE_VA:x},4"))
            rsp.send_mem(BULB_VA + PA_OFF, bulb, chunk=256)
            if rsp.read_mem(BULB_VA + PA_OFF, len(bulb)) != bulb: raise RuntimeError("bulb verify")
            rsp.send_mem(PARK_VA + PA_OFF, PARK)
            for reg, val in ((0, len(bulb)), (1, 0), (29, 0), (30, PARK_VA), (31, STACK_TOP), (32, BULB_VA)):
                if rsp.cmd(f"P{reg:x}={struct.pack('<Q', val).hex()}") != "OK": raise RuntimeError("P fail")
            rsp.send_packet("vCont;c")
            t0 = time.monotonic(); final = None
            while time.monotonic() - t0 < 60:
                if p.poll() is not None: raise RuntimeError(f"QEMU exited {p.returncode}")
                raw = ri.pmem_via_qmp(qmp, out, STATE_PA, STATE_SIZE, "state_poll")
                v = ri.state_view(raw)
                if v["magic"] == "0x5453444c" and v["busy"] == 0 and v["calls"] >= 1 and (v["done"] == 1 or v["last_rc"] != 0):
                    final = raw; break
                time.sleep(0.15)
            if final is None: raise RuntimeError("bridge timeout")
            v = ri.state_view(final); log("LMOD", json.dumps(v))
            slot4 = ri.pmem_via_qmp(qmp, out, SLOT4_PA, 0x4000, "slot4_after")
            ledger = ri.pmem_via_qmp(qmp, out, LEDGER_PA, 0x8000, "ledger_after")
            heapm = ri.pmem_via_qmp(qmp, out, HEAP_META_PA, 20480, "heap_meta_after")
            res.update(lmod=v, slot4_sha=hashlib.sha256(slot4).hexdigest(), ledger_sha=hashlib.sha256(ledger).hexdigest(),
                       heap_nz=sum(1 for b in heapm if b))
            log("slot4 first64", slot4[:64].hex()); log("ledger first160", ledger[:160])
            # stop all and find parked
            rsp.s.sendall(b"\x03"); stop2 = rsp._read_pkt_raw(10); log("interrupt stop", stop2[:60])
            log("z0 after hit", rsp.cmd("z0," + f"{SITE_VA:x},4"))
            tids = []
            info = rsp.cmd("qfThreadInfo")
            if info.startswith("m"):
                tids += info[1:].split(",")
                while True:
                    more = rsp.cmd("qsThreadInfo")
                    if more == "l": break
                    if more.startswith("m"): tids += more[1:].split(",")
            parked = None
            for t in tids:
                rsp.cmd(f"Hg{t}"); gt = rsp.cmd("g"); rt, spt, pct, ct = ri.parse_regs(gt)
                if pct in (PARK_VA, PARK_VA + 4): parked = (t, gt, rt, spt, pct, ct)
            if not parked: raise RuntimeError("no parked")
            ptid, pg, pregs, psp, ppc, pcpsr = parked
            log("parked", ptid, hex(ppc))
            rsp.cmd(f"Hg{tid}"); log("G restore", rsp.cmd("G" + orig_g))
            rsp.cmd("Hg" + tid)
            rr, ssp, ppc2, cc = ri.parse_regs(rsp.cmd("g"))
            log("restored match", rsp.cmd("g") == orig_g, hex(ppc2))
            rsp.send_packet("vCont;c"); time.sleep(1)
            rsp.close(); rsp = None
            log("post OSD", [hex(x) for x in cam.osd()])
            # interactive control server
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(out / "ctrl.sock")); srv.listen(1); srv.settimeout(3600)
            log("CTRL_READY", str(out / "ctrl.sock"))
            def state():
                ui = cam.words(0x402C00000, 80)
                opt = cam.words(0x402C00000 + 67288, 8)
                return {"ui_open": ui[4], "magic": hex(ui[0]), "ver": ui[1], "pane": ui[8], "tab": ui[9],
                        "row": ui[10], "scroll": ui[11], "opt": opt, "osd": cam.osd()}
            while True:
                conn, _ = srv.accept(); conn.settimeout(600)
                f = conn.makefile("rwb", buffering=0)
                try:
                    while True:
                        line = f.readline()
                        if not line: break
                        req = json.loads(line)
                        op = req.get("op")
                        if op == "state": ret = state()
                        elif op == "tap":
                            cam.tap(req["key"], req.get("dur", 0.085)); time.sleep(req.get("sleep", 0.6)); ret = state()
                        elif op == "wait":
                            cam.wait(req.get("label", "wait"), cam.osd,
                                     lambda w, x=req["page"]: w[2] == x, seconds=req.get("seconds", 30)); ret = state()
                        elif op == "shot":
                            ppm = out / f"{req['name']}.ppm"
                            cam.command("screendump", filename=str(ppm), format="ppm")
                            png = out / f"{req['name']}.png"
                            from PIL import Image
                            Image.open(ppm).save(png); ret = {"png": str(png), "state": state()}
                        elif op == "pmem":
                            b = ri.pmem_via_qmp(qmp, out, req["pa"], req["size"], req["name"])
                            ret = {"len": len(b), "sha256": hashlib.sha256(b).hexdigest()}
                        elif op == "exec":
                            ret = req.get("ret")
                        elif op == "quit":
                            f.write((json.dumps({"ok": True}) + "\n").encode()); break
                        else: ret = {"error": "unknown op"}
                        f.write((json.dumps({"ok": True, "ret": ret}) + "\n").encode())
                finally:
                    try: conn.close()
                    except Exception: pass
                if req.get("op") == "quit": break
            res["done"] = True
        finally:
            if rsp: rsp.close()
            if srv: srv.close()
            if qmp:
                try: qmp.cmd("quit")
                except Exception: pass
                qmp.close()
            if p.poll() is None:
                p.terminate()
                try: p.wait(timeout=10)
                except Exception: p.kill(); p.wait()
            log("QEMU rc", p.returncode)
            (out / "result.json").write_text(json.dumps(res, indent=2))
    return 0

if __name__ == "__main__":
    sys.exit(main())