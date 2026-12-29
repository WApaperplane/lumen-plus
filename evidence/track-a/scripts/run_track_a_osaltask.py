#!/usr/bin/env python3
"""Track-A G3/G4 via a REAL RTOS OSAL task context (TSK4302, Core 2).

Uses only upstream QEMU stock.raw boot + GDB RAM debug:
- sets a temporary GDB breakpoint at TSK4302 60Hz OSAL input-dispatch site
  0x11D0ABA10 (stock BL 0x97FFFCAC, documented in Lightbulb docs)
- saves that task context, redirects PC to RAM-loaded BULB.TXT at 0x1C4400000
  with the Stage-1 calling convention and a DAIF-masked parking thunk
- after BULB returns, restores the full original TSK4302 context and resumes
No NAND writes, no kernel-idle hijack, no shared source changes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_inject as ri

PA_OFF = ri.PA_OFF
BULB_VA = ri.BULB_VA
PARK_VA = ri.PARK_VA
STACK_TOP = ri.STACK_TOP
STATE_PA = ri.STATE_PA
STATE_SIZE = ri.STATE_SIZE
SLOT4_PA = ri.SLOT4_PA
LEDGER_PA = ri.LEDGER_PA
TSK4302_SITE_VA = 0x11D0ABA10
TSK4302_SITE_PA = TSK4302_SITE_VA + PA_OFF
STOCK_BL = 0x97FFFCAC
PARK = bytes.fromhex("df4f03d500000014")  # msr DAIFSet,#0xf ; b .


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--card", type=Path, required=True)
    ap.add_argument("--bulb", type=Path, default=ri.PROJECT / "work/build/sd_photo_pack/BULB.TXT")
    ap.add_argument("--boot-timeout", type=int, default=240)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--site-va", type=lambda s: int(s, 0), default=TSK4302_SITE_VA)
    ap.add_argument("--only-thread", default=None, help="require breakpoint hit on this GDB vCPU thread, e.g. 02")
    ap.add_argument("--skip-word-check", action="store_true")
    ap.add_argument("--prime-playback", action="store_true",
                    help="enter stock playback once to bring up SD DFS mount, then return standby")
    ap.add_argument("--keep-playback", action="store_true")
    args = ap.parse_args()
    site_va = args.site_va
    site_pa = site_va + PA_OFF
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    for n in ("qmp.sock", "gdb.sock"):
        try:
            (out / n).unlink()
        except FileNotFoundError:
            pass
    qmp_path, gdb_path, qemu_log = out / "qmp.sock", out / "gdb.sock", out / "qemu.log"
    cmd = [
        str(ri.REPO / "emulator/run.sh"), "--camera-ui", "--display", "none",
        "--boot-from-nand", "--nand-raw", str(ri.REPO / "work/review/stock.raw"),
        "--sd-image", str(args.card.resolve()),
        "--qemu-args", "-monitor", "none",
        "-qmp", f"unix:{qmp_path},server=on,wait=off",
        "-gdb", f"unix:{gdb_path},server=on,wait=off",
    ]
    env = dict(os.environ, S5M2_ALLOW_CUSTOM_BLOCK="1", S5M2_TIMEOUT="0",
               S5M2_LOG=str(out / "uart.log"), S5M2_RTOS_DELAY_MS="1500")
    bulb = args.bulb.read_bytes()
    result = {
        "mode": "GDB RAM debug in real RTOS task context",
        "task_site_va": hex(site_va),
        "bulb_sha256": hashlib.sha256(bulb).hexdigest(),
        "bulb_len": len(bulb),
    }
    logf = (out / "driver.log").open("w", buffering=1)

    def log(*a):
        s = " ".join(str(x) for x in a)
        print(s, flush=True)
        logf.write(s + "\n")

    with qemu_log.open("wb") as qlog:
        p = subprocess.Popen(cmd, cwd=ri.REPO, env=env, stdin=subprocess.DEVNULL,
                             stdout=qlog, stderr=subprocess.STDOUT, start_new_session=True)
        qmp = rsp = None
        try:
            dl = time.monotonic() + args.boot_timeout
            while True:
                if p.poll() is not None:
                    raise RuntimeError(f"QEMU early rc={p.returncode}")
                if qmp_path.exists():
                    try:
                        qmp = ri.QMP(qmp_path)
                        break
                    except (ConnectionRefusedError, FileNotFoundError):
                        pass
                if time.monotonic() > dl:
                    raise TimeoutError("QMP connect")
                time.sleep(0.2)
            cam = ri.cu.Camera(qmp.f, out, 40)
            log("QMP connected; completing first-run setup")
            ri.cu.complete_first_setup(cam, args.boot_timeout, clock_prompt=True)
            time.sleep(3)
            log("standby OSD:", [hex(x) for x in cam.osd()])
            ri.wait_log(qemu_log, "CPU3 -> EL1h trampoline", 60)
            time.sleep(1)
            if args.prime_playback:
                log("priming stock SD mount: waiting for playback button release")
                cam.wait("Playback button released",
                         lambda: cam.words(0x0D15101C, 1)[0] & 0x80
                         and not (cam.words(0x416D240F0, 1)[0] & 0x400000),
                         bool, seconds=120)
                cam.tap("backspace", .075)
                cam.wait("Firmware entered playback page 0x3001", cam.osd,
                         lambda words: words[2] == 0x3001, seconds=120)
                log("playback OSD:", [hex(x) for x in cam.osd()])
                time.sleep(2)
                if not args.keep_playback:
                    cam.tap("backspace", .075)
                    cam.wait("back to standby 0x1001", cam.osd,
                             lambda words: words[2] == 0x1001, seconds=120)
                    time.sleep(1)
                    log("returned standby OSD:", [hex(x) for x in cam.osd()])
                result["primed_playback"] = True
            pre_state = ri.pmem_via_qmp(qmp, out, STATE_PA, STATE_SIZE, "pre_state")
            pre_slot4 = ri.pmem_via_qmp(qmp, out, SLOT4_PA, 0x1000, "pre_slot4")
            pre_ledger = ri.pmem_via_qmp(qmp, out, LEDGER_PA, 0x2000, "pre_ledger")
            nz_state = sum(1 for b in pre_state if b)
            nz_slot = sum(1 for b in pre_slot4 if b)
            nz_led = sum(1 for b in pre_ledger if b)
            log(f"pre-call nonzero: state={nz_state} slot4[4k]={nz_slot} ledger[8k]={nz_led}")
            result["pre_nonzero"] = {"state": nz_state, "slot4_4k": nz_slot, "ledger_8k": nz_led}
            rsp = ri.RSP(gdb_path, timeout=30)
            log("GDB initial ?:", rsp.cmd("?"))
            log("PhyMemMode:", rsp.cmd("Qqemu.PhyMemMode:1"))
            w = rsp.read_mem(site_pa, 4)
            word = struct.unpack("<I", w)[0]
            log(f"break site {site_va:#x} word={word:#x}")
            if not args.skip_word_check and site_va == TSK4302_SITE_VA and word != STOCK_BL:
                raise RuntimeError("TSK4302 site does not match documented stock BL")
            log("Z0:", rsp.cmd(f"Z0,{site_va:x},4"))
            rsp.send_packet("vCont;c")
            hit = None
            hit_dl = time.monotonic() + 20.0
            while time.monotonic() < hit_dl:
                stop = rsp._read_pkt_raw(10)
                if not stop.startswith(("T05", "S05")):
                    raise RuntimeError(f"unexpected stop: {stop!r}")
                q = rsp.cmd("?")
                tid = q.split("thread:")[1].split(";")[0] if "thread:" in q else "03"
                rsp.cmd(f"Hg{tid}")
                og = rsp.cmd("g")
                oregs, osp, opc, ocpsr = ri.parse_regs(og)
                log(f"breakpoint hit thread={tid} pc={opc:#x} lr={oregs[30]:#x}")
                if opc != site_va:
                    raise RuntimeError(f"hit PC mismatch {opc:#x} expected {site_va:#x}")
                if args.only_thread and tid != args.only_thread:
                    # Step the hitting vCPU over the temporary breakpoint, reinsert, resume.
                    zr = rsp.cmd(f"z0,{site_va:x},4")
                    log("z0 step-over:", zr)
                    rsp.send_packet(f"vCont;s:{tid}")
                    try:
                        st2 = rsp._read_pkt_raw(10)
                        log("step-over stop:", st2[:80])
                    except Exception as e:
                        log("step-over note:", e)
                    rsp.cmd(f"Z0,{site_va:x},4")
                    rsp.send_packet("vCont;c")
                    continue
                hit = (tid, og, oregs, osp, opc, ocpsr)
                break
            if hit is None:
                raise RuntimeError("no qualifying breakpoint hit (thread filter/timeout)")
            tid, orig_g, regs, sp, pc, cpsr = hit
            log("captured context:", ri.reg_line(regs, sp, pc, cpsr), f"x18={regs[18]:#x}")
            log("remove breakpoint z0:", rsp.cmd(f"z0,{site_va:x},4"))
            result["orig_tid"] = tid
            result["orig"] = {
                "pc": pc, "sp": sp, "cpsr": cpsr, "x0": regs[0], "x1": regs[1],
                "x29": regs[29], "x30": regs[30], "x18": regs[18], "g": orig_g,
            }
            log("writing BULB.TXT to PA", hex(BULB_VA + PA_OFF), "len", len(bulb))
            rsp.send_mem(BULB_VA + PA_OFF, bulb, chunk=256)
            back = rsp.read_mem(BULB_VA + PA_OFF, len(bulb))
            if back != bulb:
                raise RuntimeError("BULB RAM write verify failed")
            log("BULB verify OK sha256", hashlib.sha256(back).hexdigest())
            rsp.send_mem(PARK_VA + PA_OFF, PARK)
            if rsp.read_mem(PARK_VA + PA_OFF, len(PARK)) != PARK:
                raise RuntimeError("park thunk verify failed")
            for reg, val in ((0, len(bulb)), (1, 0), (29, 0), (30, PARK_VA),
                             (31, STACK_TOP), (32, BULB_VA)):
                r = rsp.cmd(f"P{reg:x}={struct.pack('<Q', val).hex()}")
                if r != "OK":
                    raise RuntimeError(f"P{reg:x} failed {r!r}")
            g2 = rsp.cmd("g")
            regs2, sp2, pc2, cpsr2 = ri.parse_regs(g2)
            log("armed site-derived context:", ri.reg_line(regs2, sp2, pc2, cpsr2))
            if pc2 != BULB_VA or sp2 != STACK_TOP:
                raise RuntimeError("arm verify failed")
            result["armed"] = {"pc": pc2, "sp": sp2, "cpsr": cpsr2, "x30": regs2[30]}
            rsp.send_packet("vCont;c")
            log(f"resumed BULB inside RTOS task context (site {site_va:#x}); polling LMOD state")
            t0 = time.monotonic()
            st_raw = None
            last_log = None
            while time.monotonic() - t0 < args.timeout:
                if p.poll() is not None:
                    raise RuntimeError(f"QEMU exited rc={p.returncode}")
                raw = ri.pmem_via_qmp(qmp, out, STATE_PA, 0x140, "poll_state")
                v = ri.state_view(raw)
                lk = (v["magic"], v["done"], v["busy"], v["calls"], v["attempts"],
                      v["last_rc"], v["probe_rc"], v["log"])
                if lk != last_log:
                    log(f"state +{time.monotonic()-t0:.2f}s:", v)
                    last_log = lk
                if (v["magic"] == "0x5453444c" and v["busy"] == 0 and v["calls"] >= 1 and
                        (v["done"] == 1 or v["last_rc"] != 0)):
                    st_raw = raw
                    log(f"bridge completed after {time.monotonic()-t0:.2f}s")
                    break
                time.sleep(0.1)
            if st_raw is None:
                log("bridge poll timeout; capturing state for diagnosis")
                st_raw = ri.pmem_via_qmp(qmp, out, STATE_PA, STATE_SIZE, "state_timeout")
            else:
                st_raw = ri.pmem_via_qmp(qmp, out, STATE_PA, STATE_SIZE, "state_final")
            result["lmod_state"] = ri.state_view(st_raw)
            slot4 = ri.pmem_via_qmp(qmp, out, SLOT4_PA, 0x4000, "slot4_after")
            ledger = ri.pmem_via_qmp(qmp, out, LEDGER_PA, 0x8000, "ledger_after")
            result["slot4_first16_hex"] = slot4[:16].hex()
            result["slot4_first_qword"] = hex(struct.unpack_from("<Q", slot4, 0)[0])
            result["ledger_first_words"] = [hex(x) for x in struct.unpack_from("<8I", ledger, 0)]
            result["ledger_nonzero"] = sum(1 for b in ledger if b)
            log("slot4 first64:", slot4[:64].hex())
            log("ledger first64:", ledger[:64].hex())
            rsp.s.sendall(b"\x03")
            try:
                log("interrupt stop:", rsp._read_pkt_raw(10)[:200])
            except Exception as e:
                log("interrupt note:", e)
            log("? after interrupt:", rsp.cmd("?"))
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
                log(f"thread {t} after call:", ri.reg_line(rt, spt, pct, ct))
                if pct in (PARK_VA, PARK_VA + 4):
                    parked = (t, gt, rt, spt, pct, ct)
            if not parked:
                raise RuntimeError("no vCPU parked at PARK_VA; refusing to restore wrong context")
            ptid, pg, pregs, psp, ppc, pcpsr = parked
            log("parked thread:", ptid, ri.reg_line(pregs, psp, ppc, pcpsr))
            result["parked"] = {"tid": ptid, "pc": ppc, "sp": psp, "cpsr": pcpsr,
                                "x0": pregs[0], "x30": pregs[30]}
            rsp.cmd(f"Hg{ptid}")
            log("G restore full original TSK4302 context:", rsp.cmd("G" + orig_g))
            g4 = rsp.cmd("g")
            if g4 != orig_g:
                r4, s4, p4, c4 = ri.parse_regs(g4)
                log("restore mismatch:", ri.reg_line(r4, s4, p4, c4))
                raise RuntimeError("G restore mismatch")
            log("restored context verified identical to captured TSK4302 context")
            result["restored"] = {"tid": ptid, "match_full_g": True}
            rsp.send_packet("vCont;c")
            time.sleep(1.0)
            rsp.close()
            rsp = None
            time.sleep(2.0)
            cam.command("screendump", filename=str(out / "after-call.ppm"), format="ppm")
            from PIL import Image
            Image.open(out / "after-call.ppm").save(out / "after-call.png")
            osd = cam.osd()
            log("post-call OSD:", [hex(x) for x in osd])
            result["post_call_osd"] = osd
            qmp.cmd("quit")
            time.sleep(2)
            log("done")
        finally:
            if rsp:
                rsp.close()
            if qmp:
                try:
                    qmp.cmd("quit")
                except Exception:
                    pass
                qmp.close()
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=15)
                except Exception:
                    p.kill()
                    p.wait()
            log("QEMU exit rc:", p.returncode)
            result["qemu_rc"] = p.returncode
            (out / "result.json").write_text(json.dumps(result, indent=2))
            logf.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())