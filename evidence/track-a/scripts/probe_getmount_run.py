#!/usr/bin/env python3
"""Probe DFS_GetMountHandle drives 0..7 in standby and playback via GDB RAM debug."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_inject as ri  # noqa: E402

REPO = ri.REPO
PROJECT = ri.PROJECT
PA_OFF = ri.PA_OFF
PARK_VA = ri.PARK_VA
PARK_PA = ri.PARK_PA
STACK_TOP = ri.STACK_TOP
PROBE_VA = 0x1C4500000
PROBE_PA = PROBE_VA + PA_OFF
SCRATCH_VA = 0x1C4600000
SCRATCH_PA = SCRATCH_VA + PA_OFF


def arm(rsp: ri.RSP, pc: int, x0: int, x30: int = PARK_VA):
    for reg, val in ((0, x0), (1, 0), (29, 0), (30, x30), (31, STACK_TOP), (32, pc)):
        r = rsp.cmd(f'P{reg:x}={struct.pack("<Q", val).hex()}')
        if r != 'OK':
            raise RuntimeError(f'P{reg} failed: {r}')
    g = rsp.cmd('g')
    regs, sp, pc2, cpsr = ri.parse_regs(g)
    return pc2, sp


def stop_and_read(rsp: ri.RSP, qmp: ri.QMP, out: Path, label: str, orig_hex: str, tid: str):
    rsp.s.sendall(b'\x03')
    try:
        t = rsp._read_pkt_raw(10)
    except Exception as exc:
        print(f'[{label}] interrupt packet note: {exc}', flush=True)
        t = ''
    try:
        print(f'[{label}] stop:', rsp.cmd('?')[:120], flush=True)
    except Exception as exc:
        print(f'[{label}] ? note: {exc}', flush=True)
    r = rsp.cmd(f'Hg{tid}')
    g = rsp.cmd('g')
    regs, sp, pc, cpsr = ri.parse_regs(g)
    print(f'[{label}] cpu{tid} at {ri.reg_line(regs, sp, pc, cpsr)}', flush=True)
    raw = ri.pmem_via_qmp(qmp, out, SCRATCH_PA, 8 * 3 * 8, f'scratch_{label}')
    vals = struct.unpack('<24Q', raw)
    rows = []
    for d in range(8):
        rc, handle, tag = vals[d * 3:d * 3 + 3]
        print(f'[{label}] drive {d}: rc={rc} handle={handle:#x} tag={tag:#x}', flush=True)
        rows.append((d, rc, handle, tag))
    # Restore only when this vCPU is at our parking thunk; otherwise leave a clear note.
    if pc in (PARK_VA, PARK_VA + 4):
        print(f'[{label}] restoring original vCPU context:', rsp.cmd('G' + orig_hex), flush=True)
        restored = True
    else:
        print(f'[{label}] NOT restoring: cpu03 PC={pc:#x} != park {PARK_VA:#x}', flush=True)
        restored = False
    rsp.send_packet('vCont;c')
    return rows, restored, (pc, sp, cpsr)


def run_probe(rsp: ri.RSP, qmp: ri.QMP, out: Path, label: str, orig_hex: str, tid: str):
    # zero scratch then arm probe
    rsp.cmd('Qqemu.PhyMemMode:1')
    zero = bytes(256)
    rsp.send_mem(SCRATCH_PA, zero, 128)
    pc, sp = arm(rsp, PROBE_VA, SCRATCH_VA)
    print(f'[{label}] armed probe pc={pc:#x} sp={sp:#x}', flush=True)
    rsp.send_packet('vCont;c')
    time.sleep(2.5)
    return stop_and_read(rsp, qmp, out, label, orig_hex, tid)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--card', type=Path, required=True)
    ap.add_argument('--boot-timeout', type=int, default=240)
    ap.add_argument('--cpu-tid', default='02')
    args = ap.parse_args()
    tid = args.cpu_tid
    out = args.out.resolve(); out.mkdir(parents=True, exist_ok=True)
    for n in ('qmp.sock', 'gdb.sock'):
        try: (out / n).unlink()
        except FileNotFoundError: pass
    qmp_path, gdb_path, qemu_log = out / 'qmp.sock', out / 'gdb.sock', out / 'qemu.log'
    cmd = [str(REPO / 'emulator/run.sh'), '--camera-ui', '--display', 'none',
           '--boot-from-nand', '--nand-raw', str(REPO / 'work/review/stock.raw'),
           '--sd-image', str(args.card.resolve()),
           '--qemu-args', '-monitor', 'none',
           '-qmp', f'unix:{qmp_path},server=on,wait=off',
           '-gdb', f'unix:{gdb_path},server=on,wait=off']
    env = dict(os.environ, S5M2_ALLOW_CUSTOM_BLOCK='1', S5M2_TIMEOUT='0',
               S5M2_LOG=str(out / 'uart.log'), S5M2_RTOS_DELAY_MS='1500')
    probe = (PROJECT / 'evidence/track-a/artifacts/PROBE.TXT').read_bytes()
    with qemu_log.open('wb') as qlog:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                             stdout=qlog, stderr=subprocess.STDOUT, start_new_session=True)
        qmp = rsp = None
        try:
            dl = time.monotonic() + args.boot_timeout
            while True:
                if p.poll() is not None: raise RuntimeError(f'QEMU early rc={p.returncode}')
                if qmp_path.exists():
                    try: qmp = ri.QMP(qmp_path); break
                    except (ConnectionRefusedError, FileNotFoundError): pass
                if time.monotonic() > dl: raise TimeoutError('QMP')
                time.sleep(0.2)
            cam = ri.cu.Camera(qmp.f, out, 40)
            ri.cu.complete_first_setup(cam, args.boot_timeout, clock_prompt=True)
            time.sleep(3)
            ri.wait_log(qemu_log, 'CPU3 -> EL1h trampoline', 60)
            print('standby OSD:', [hex(x) for x in cam.osd()], flush=True)
            rsp = ri.RSP(gdb_path, timeout=30)
            print('GDB ?:', rsp.cmd('?'))
            print('threads:', rsp.cmd('qfThreadInfo'))
            print('PhyMemMode:', rsp.cmd('Qqemu.PhyMemMode:1'))
            # Pick an RTOS vCPU currently in its idle loop (PC 0x11d5d9b78).
            idle_pc = 0x11d5d9b78
            for attempt in range(80):
                rsp.cmd(f'Hg{tid}')
                g0 = rsp.cmd('g')
                r0, sp0, pc0, c0 = ri.parse_regs(g0)
                if pc0 == idle_pc:
                    break
                print(f'wait {tid} idle pc={pc0:#x}', flush=True)
                rsp.send_packet('vCont;c'); time.sleep(0.2)
                rsp.s.sendall(b'')
                try: rsp._read_pkt_raw(10)
                except Exception: pass
                rsp.cmd('?')
            else:
                raise RuntimeError(f'vCPU {tid} never reached idle loop')
            orig_hex = g0
            regs, sp, pc, cpsr = ri.parse_regs(orig_hex)
            print(f'saved CPU{tid}:', ri.reg_line(regs, sp, pc, cpsr), flush=True)
            # Dump decompressed FW window around DFS functions for analysis.
            qmp.cmd('pmemsave', val=0x41CE50000, size=0x100000, filename=str(out / 'fw_dfs_window.bin'))
            rsp.send_mem(PROBE_PA, probe, 256)
            if rsp.read_mem(PROBE_PA, len(probe)) != probe:
                raise RuntimeError('probe write verify failed')
            park = bytes.fromhex('7f2003d500000014')
            rsp.send_mem(PARK_PA, park)
            print('--- standby probe ---', flush=True)
            rows1, ok1, st1 = run_probe(rsp, qmp, out, 'standby', orig_hex, tid)
            # Enter playback (backspace) with real SD card; upstream flow.
            time.sleep(1.0)
            cam.command('screendump', filename=str(out / 'before-playback.ppm'), format='ppm')
            # wait playback key release (GPIO bit and debounce)
            for _ in range(100):
                w = cam.words(0x416D240F0, 1)[0]
                if not (w & 0x400000):
                    break
                time.sleep(0.1)
            cam.tap('backspace', 0.08)
            time.sleep(5.0)
            cam.command('screendump', filename=str(out / 'playback.ppm'), format='ppm')
            print('playback OSD:', [hex(x) for x in cam.osd()], flush=True)
            # Re-arm probe for playback state (GDB is currently running).
            print('--- playback probe ---', flush=True)
            # wait for cpu03 to settle; interrupt first to select CPU03 then arm.
            rsp.s.sendall(b'\x03')
            try: rsp._read_pkt_raw(10)
            except Exception as exc: print('pre-playback interrupt note:', exc)
            rsp.cmd('?')
            # Re-select an idle vCPU for the playback probe.
            for attempt in range(80):
                rsp.cmd(f'Hg{tid}')
                g = rsp.cmd('g')
                regs2, sp2, pc2, cpsr2 = ri.parse_regs(g)
                if pc2 == idle_pc:
                    break
                print(f'wait {tid} idle-before-playback pc={pc2:#x}', flush=True)
                rsp.send_packet('vCont;c'); time.sleep(0.2)
                rsp.s.sendall(b'')
                try: rsp._read_pkt_raw(10)
                except Exception: pass
                rsp.cmd('?')
            else:
                raise RuntimeError(f'vCPU {tid} never idle before playback')
            print(f'pre-playback CPU{tid}:', ri.reg_line(regs2, sp2, pc2, cpsr2), flush=True)
            orig_hex = g
            rows2, ok2, st2 = run_probe(rsp, qmp, out, 'playback', orig_hex, tid)
            qmp.cmd('quit')
            time.sleep(2)
        finally:
            if rsp: rsp.close()
            if qmp:
                try: qmp.cmd('quit')
                except Exception: pass
                qmp.close()
            if p.poll() is None:
                try: p.terminate(); p.wait(timeout=15)
                except Exception: p.kill(); p.wait()
            print('QEMU rc:', p.returncode, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
