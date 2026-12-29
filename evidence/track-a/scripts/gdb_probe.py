#!/usr/bin/env python3
"""Probe QEMU's upstream GDB stub (threads, registers, PhyMemMode)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import time

REPO = Path('/root/s5m2-v37')


class QMP:
    def __init__(self, path: Path, timeout=20):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(timeout)
        self.s.connect(str(path))
        self.f = self.s.makefile('rwb', buffering=0)
        self.greeting = self.f.readline()
        self.cmd('qmp_capabilities')

    def cmd(self, name, **args):
        self.f.write(json.dumps({'execute': name, 'arguments': args}).encode() + b'\n')
        while True:
            line = self.f.readline()
            if not line:
                raise ConnectionError('QMP EOF')
            obj = json.loads(line)
            if 'return' in obj:
                return obj['return']
            if 'error' in obj:
                raise RuntimeError(f'{name}: {obj["error"]}')

    def close(self):
        try:
            self.f.close()
        finally:
            self.s.close()


class RSP:
    def __init__(self, path: Path, timeout=20):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(timeout)
        self.s.connect(str(path))
        self.transcript = []

    def _recv_packet(self, timeout=20):
        self.s.settimeout(timeout)
        buf = b''
        while True:
            ch = self.s.recv(1)
            if not ch:
                raise ConnectionError('GDB EOF')
            if ch == b'+':
                continue
            if ch == b'-':
                raise RuntimeError('GDB NACK')
            if ch == b'$':
                break
            if ch == b'\x03':
                return '\x03'
            # ignore stray bytes (e.g. stop notifications)
        while True:
            ch = self.s.recv(1)
            if not ch:
                raise ConnectionError('GDB EOF in packet')
            if ch == b'#':
                break
            buf += ch
        csum = self.s.recv(2)
        calc = sum(buf) & 0xFF
        try:
            got = int(csum, 16)
        except ValueError:
            got = -1
        self.s.sendall(b'+' if got == calc else b'-')
        txt = buf.decode('latin1')
        self.transcript.append(('recv', txt[:200] + ('...' if len(txt) > 200 else '')))
        if got != calc:
            raise RuntimeError(f'bad checksum {csum!r} want {calc:02x}')
        return txt

    def cmd(self, payload: str, timeout=20, allow_empty=False) -> str:
        data = payload.encode('latin1')
        csum = sum(data) & 0xFF
        self.transcript.append(('send', payload[:200] + ('...' if len(payload) > 200 else '')))
        self.s.sendall(b'$' + data + f'#{csum:02x}'.encode())
        # Consume ack if present, then reply packet.
        self.s.settimeout(timeout)
        while True:
            ch = self.s.recv(1)
            if not ch:
                raise ConnectionError('GDB EOF')
            if ch == b'+':
                continue
            if ch == b'-':
                raise RuntimeError('GDB NACK on command')
            if ch == b'$':
                buf = b''
                while True:
                    c = self.s.recv(1)
                    if c == b'#':
                        break
                    buf += c
                got = self.s.recv(2)
                calc = sum(buf) & 0xFF
                self.s.sendall(b'+' if int(got, 16) == calc else b'-')
                txt = buf.decode('latin1')
                self.transcript.append(('reply', txt[:200] + ('...' if len(txt) > 200 else '')))
                return txt
            if ch == b'\x03':
                return '\x03'
            if allow_empty:
                return ''

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def wait_log(path: Path, needle: str, timeout: float):
    dl = time.monotonic() + timeout
    while time.monotonic() < dl:
        if path.exists() and needle in path.read_text(errors='replace'):
            return time.monotonic()
        time.sleep(0.25)
    raise TimeoutError(needle)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--card', type=Path, required=True)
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
    qemu_log = out / 'qemu.log'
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
    with qemu_log.open('wb') as log:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        qmp = None
        rsp = None
        rc = 1
        try:
            # Wait for QMP socket and RTOS trampoline log.
            dl = time.monotonic() + 60
            while True:
                if p.poll() is not None:
                    raise RuntimeError(f'QEMU exited rc={p.returncode}')
                if qmp_path.exists():
                    try:
                        qmp = QMP(qmp_path)
                        break
                    except (ConnectionRefusedError, FileNotFoundError):
                        pass
                if time.monotonic() > dl:
                    raise TimeoutError('QMP')
                time.sleep(0.2)
            print('QMP connected; waiting RTOS trampoline...', flush=True)
            wait_log(qemu_log, 'CPU3 -> EL1h trampoline', 120)
            # Let RTOS finish init and UI reach standby/first dialog.
            time.sleep(12)
            rsp = RSP(gdb_path, timeout=30)
            print('GDB connected', flush=True)
            # QEMU may have an unsolicited stop packet; ask '?' first.
            print('stop reply:', rsp.cmd('?')[:300], flush=True)
            print('current thread:', rsp.cmd('qC'), flush=True)
            tids = []
            info = rsp.cmd('qfThreadInfo')
            print('threads:', info, flush=True)
            if info.startswith('m'):
                tids.extend(info[1:].split(','))
                while True:
                    more = rsp.cmd('qsThreadInfo')
                    if more == 'l':
                        break
                    if more.startswith('m'):
                        tids.extend(more[1:].split(','))
            print('thread ids:', tids, flush=True)
            print('PhyMemMode:', rsp.cmd('Qqemu.PhyMemMode:1'), flush=True)
            # Read a known zero/unused region and test write/read/restore.
            orig_hex = rsp.cmd('m4c4400000,40')
            print('orig @0x4C4400000 len:', len(orig_hex), orig_hex[:32], flush=True)
            pattern = bytes(range(16)).hex()
            print('write test:', rsp.cmd(f'M4c4400000,10:{pattern}'), flush=True)
            back = rsp.cmd('m4c4400000,10')
            print('readback:', back, 'match=', back == pattern, flush=True)
            print('restore test:', rsp.cmd(f'M4c4400000,10:{orig_hex[:32]}'), flush=True)
            for tid in tids:
                try:
                    print(f'Hg {tid}:', rsp.cmd(f'Hg{tid}'), flush=True)
                    g = rsp.cmd('g')
                    print(f'  tid={tid} g_len={len(g)}', flush=True)
                    if len(g) >= 34 * 8 * 2:
                        raw = bytes.fromhex(g[:34 * 16])
                        regs = struct.unpack('<34Q', raw)
                        print(f'  x0={regs[0]:#x} x1={regs[1]:#x} x29={regs[29]:#x} x30={regs[30]:#x} sp={regs[31]:#x} pc={regs[32]:#x} cpsr={regs[33]:#x}', flush=True)
                except Exception as exc:
                    print(f'  tid={tid} error: {exc}', flush=True)
            # Leave VM running if it was stopped, then close and quit.
            try:
                print('vCont;c:', rsp.cmd('vCont;c', timeout=1, allow_empty=True), flush=True)
            except Exception as exc:
                print('vCont note:', exc, flush=True)
            rc = 0
        finally:
            if rsp:
                rsp.close()
            if qmp:
                try:
                    qmp.cmd('quit')
                except Exception:
                    pass
                qmp.close()
            if p.poll() is None:
                try:
                    p.terminate(); p.wait(timeout=15)
                except Exception:
                    p.kill(); p.wait()
            print('QEMU rc:', p.returncode, flush=True)
    return rc


if __name__ == '__main__':
    raise SystemExit(main())