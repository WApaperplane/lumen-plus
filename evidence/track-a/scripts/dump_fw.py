#!/usr/bin/env python3
"""Dump decompressed RTOS FW pages for static analysis (RAM debug, no NAND writes)."""
import sys, time, subprocess, os, struct
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_inject as ri
out=Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
for n in ("qmp.sock","gdb.sock"):
    try: (out/n).unlink()
    except FileNotFoundError: pass
qmp_path, gdb_path, qemu_log = out/"qmp.sock", out/"gdb.sock", out/"qemu.log"
cmd=[str(ri.REPO/"emulator/run.sh"),"--camera-ui","--display","none","--boot-from-nand","--nand-raw",str(ri.REPO/"work/review/stock.raw"),"--sd-image",sys.argv[2],"--qemu-args","-monitor","none","-qmp",f"unix:{qmp_path},server=on,wait=off"]
env=dict(os.environ,S5M2_ALLOW_CUSTOM_BLOCK="1",S5M2_TIMEOUT="0",S5M2_LOG=str(out/"uart.log"),S5M2_RTOS_DELAY_MS="1500")
with qemu_log.open("wb") as ql:
    p=subprocess.Popen(cmd,cwd=ri.REPO,env=env,stdin=subprocess.DEVNULL,stdout=ql,stderr=subprocess.STDOUT,start_new_session=True)
    qmp=None
    try:
        dl=time.monotonic()+180
        while True:
            if p.poll() is not None: raise RuntimeError(f"early rc={p.returncode}")
            if qmp_path.exists():
                try: qmp=ri.QMP(qmp_path); break
                except (ConnectionRefusedError, FileNotFoundError): pass
            if time.monotonic()>dl: raise TimeoutError("qmp")
            time.sleep(.2)
        ri.wait_log(qemu_log,"CPU3 -> EL1h trampoline",90)
        time.sleep(2)
        def dump(pa,size,name):
            qmp.cmd("pmemsave",val=pa,size=size,filename=str(out/name))
            return (out/name).read_bytes()
        for pa,size,name in [(0x41CB20000,0x40000,"fw_cb20000.bin"),(0x41CF30000,0x10000,"fw_cf30000.bin"),(0x41CE40000,0x10000,"fw_ce40000.bin")]:
            dump(pa,size,name)
        # dereference pointers around DFS globals
        w=dump(0x41CF34000,0x1000,"fw_cf34000.bin")
        q=struct.unpack_from("<Q",w,0x320)[0]
        print("global ptr @11cf34320 =",hex(q))
        if 0x400000000<=q<0x420000000:
            print("deref:",dump(q,0x40,"deref.bin").hex())
        sq=struct.unpack_from("<Q",w,0x318)[0]
        print("qword @11cf34318 =",hex(sq),"@328=",hex(struct.unpack_from("<Q",w,0x328)[0]))
    finally:
        if qmp:
            try: qmp.cmd("quit")
            except Exception: pass
            qmp.close()
        if p.poll() is None:
            try: p.terminate(); p.wait(timeout=15)
            except Exception: p.kill(); p.wait()
        print("QEMU rc",p.returncode)
