#!/usr/bin/env python3
"""Track-A G1: stock baseline boot with independent virtual SD + QMP/GDB endpoints."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader

REPO = Path('/root/s5m2-v37')
PROJECT = Path('/mnt/e/S5M2/lumen-plus')
sys.path.insert(0, str(REPO / 'emulator/tools'))
from camera_menu import CameraMenu, Screen  # noqa: E402
cu = SourceFileLoader('cui', str(REPO / 'emulator/tests/camera-ui.py')).load_module()


def ppm_to_png(ppm: Path, png: Path):
    from PIL import Image
    Image.open(ppm).save(png)


def pmem(cam, out: Path, pa: int, size: int, name: str) -> bytes:
    p = out / f'_{name}.bin'
    cam.command('pmemsave', val=pa, size=size, filename=str(p))
    return p.read_bytes()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--card', type=Path, required=True)
    ap.add_argument('--boot-timeout', type=int, default=240)
    args = ap.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    for n in ('qmp.sock', 'gdb.sock'):
        try:
            (out / n).unlink()
        except FileNotFoundError:
            pass
    qmp_path = out / 'qmp.sock'
    gdb_path = out / 'gdb.sock'
    cmd = [
        str(REPO / 'emulator/run.sh'), '--camera-ui', '--display', 'none',
        '--boot-from-nand', '--nand-raw', str(REPO / 'work/review/stock.raw'),
        '--sd-image', str(args.card.resolve()),
        '--qemu-args', '-monitor', 'none',
        '-qmp', f'unix:{qmp_path},server=on,wait=off',
        '-gdb', f'unix:{gdb_path},server=on,wait=off',
    ]
    env = dict(os.environ, S5M2_ALLOW_CUSTOM_BLOCK='1', S5M2_TIMEOUT='0',
               S5M2_LOG=str(out / 'uart.log'), S5M2_RTOS_DELAY_MS='1500')
    print('launch:', ' '.join(cmd), flush=True)
    with (out / 'qemu.log').open('wb') as log:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        cam = None
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(20)
                deadline = time.monotonic() + args.boot_timeout
                while True:
                    if p.poll() is not None:
                        raise RuntimeError(f'QEMU exited early rc={p.returncode}')
                    try:
                        sock.connect(str(qmp_path))
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError('QMP connect timeout')
                        time.sleep(0.2)
                with sock.makefile('rwb', buffering=0) as stream:
                    greeting = stream.readline()
                    print('QMP greeting:', greeting.decode(errors='replace').strip(), flush=True)
                    cam = cu.Camera(stream, out, 35)
                    cam.command('qmp_capabilities')
                    menu = CameraMenu(cam.command, out / 'current.ppm')
                    # Use upstream camera-ui first-setup state machine; it waits for
                    # the actual OSD pages and key-scan release before sending input.
                    cu.complete_first_setup(cam, args.boot_timeout, clock_prompt=True)
                    time.sleep(3)
                    cam.command('screendump', filename=str(out / '00-stock-standby.ppm'), format='ppm')
                    ppm_to_png(out / '00-stock-standby.ppm', out / '00-stock-standby.png')
                    print('standby OSD:', [hex(x) for x in cam.osd()], flush=True)
                    # Open OEM menu with MENU/SET
                    cam.tap('ret', 0.08)
                    time.sleep(1.5)
                    cam.command('screendump', filename=str(out / '01-stock-oem-menu.ppm'), format='ppm')
                    ppm_to_png(out / '01-stock-oem-menu.ppm', out / '01-stock-oem-menu.png')
                    print('menu OSD:', [hex(x) for x in cam.osd()], flush=True)
                    # Confirm no Track-A / Lumen state is present in RAM.
                    st = pmem(cam, out, 0x402900000, 0x140, 'lmod_state')
                    ledger = pmem(cam, out, 0x402a40000, 0x140, 'core_ledger')
                    print('lmod magic/first words:', [hex(x) for x in __import__('struct').unpack_from('<5I', st, 0)], flush=True)
                    print('ledger magic/first words:', [hex(x) for x in __import__('struct').unpack_from('<5I', ledger, 0)], flush=True)
                    try:
                        print('HMP info cpus:\n', cam.command('human-monitor-command', **{'command-line': 'info cpus'}), flush=True)
                        print('HMP registers cpu1:\n', cam.command('human-monitor-command', **{'command-line': 'info registers -a'})[:6000], flush=True)
                    except Exception as exc:
                        print('HMP diagnostic failed:', exc, flush=True)
                    print('GDB socket exists:', gdb_path.exists(), flush=True)
                    cam.command('quit')
                    time.sleep(2)
        finally:
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
                try:
                    p.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
            print('QEMU exit rc:', p.returncode, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())