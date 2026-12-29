#!/usr/bin/env python3
"""Sample RTOS vCPU PCs briefly to find a periodic Core 0 OSAL task context."""
import os, sys, time, json, subprocess
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_inject as ri

out = Path(sys.argv[1]).resolve(); out.mkdir(parents=True, exist_ok=True)
for n in ("qmp.sock", "gdb.sock"):
    try: (out / n).unlink()
    except FileNotFoundError: pass
qp, gp, ql = out/"qmp.sock", out/"gdb.sock", out/"qemu.log"
cmd = [str(ri.REPO/"emulator/run.sh"), "--camera-ui", "--display", "none",
       "--boot-from-nand", "--nand-raw", str(ri.REPO/"work/review/stock.raw"),
       "--sd-image", sys.argv[2], "--qemu-args", "-monitor", "none",
       "-qmp", f"unix:{qp},server=on,wait=off", "-gdb", f"unix:{gp},server=on,wait=off"]
env = dict(os.environ, S5M2_ALLOW_CUSTOM_BLOCK="1", S5M2_TIMEOUT="0",
           S5M2_LOG=str(out/"uart.log"), S5M2_RTOS_DELAY_MS="1500")
with ql.open("wb") as qlog:
    p = subprocess.Popen(cmd, cwd=ri.REPO, env=env, stdin=subprocess.DEVNULL,
                         stdout=qlog, stderr=subprocess.STDOUT, start_new_session=True)
    qmp = rsp = None
    try:
        while True:
            if p.poll() is not None: raise RuntimeError("early exit")
            if qp.exists():
                try: qmp = ri.QMP(qp); break
                except (ConnectionRefusedError, FileNotFoundError): pass
            time.sleep(.2)
        cam = ri.cu.Camera(qmp.f, out, 40)
        ri.cu.complete_first_setup(cam, 240, clock_prompt=True)
        time.sleep(3)
        ri.wait_log(ql, "CPU3 -> EL1h trampoline", 60); time.sleep(1)
        rsp = ri.RSP(gp, 30); rsp.cmd("?"); rsp.cmd("Qqemu.PhyMemMode:1")
        hist = {"02": {}, "03": {}, "04": {}, "01": {}}
        for i in range(60):
            # if running, interrupt; first iteration VM already stopped
            if i:
                rsp.s.sendall(b"\x03")
                try: rsp._read_pkt_raw(5)
                except Exception: pass
            for tid in ("02", "03", "04"):
                rsp.cmd(f"Hg{tid}"); g = rsp.cmd("g")
                r, sp, pc, c = ri.parse_regs(g)
                hist[tid][hex(pc)] = hist[tid].get(hex(pc), 0) + 1
            if i != 59:
                rsp.send_packet("vCont;c"); time.sleep(0.1)
        print(json.dumps(hist, indent=2))
        (out/"sample.json").write_text(json.dumps(hist, indent=2))
        rsp.send_packet("vCont;c"); time.sleep(.5); rsp.close(); rsp=None
        qmp.cmd("quit"); time.sleep(2)
    finally:
        if rsp: rsp.close()
        if qmp:
            try: qmp.cmd("quit")
            except Exception: pass
            qmp.close()
        if p.poll() is None:
            p.terminate()
            try: p.wait(timeout=10)
            except Exception: p.kill(); p.wait()
        print("QEMU rc", p.returncode)