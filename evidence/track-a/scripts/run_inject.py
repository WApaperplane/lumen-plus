#!/usr/bin/env python3
"""Track-A G3/G4: boot stock V3.7, load BULB.TXT into RAM via upstream GDB stub,
invoke it on an RTOS vCPU, capture LMOD/Core state, restore vCPU context.
No NAND write, no emulator source modification.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader

REPO = Path('/root/s5m2-v37')
PROJECT = Path('/mnt/e/S5M2/lumen-plus')
sys.path.insert(0, str(REPO / 'emulator/tools'))
from camera_menu import CameraMenu, Screen  # noqa: E402
cu = SourceFileLoader('cui', str(REPO / 'emulator/tests/camera-ui.py')).load_module()

PA_OFF = 0x300000000
BULB_VA = 0x1C4400000
BULB_PA = BULB_VA + PA_OFF
PARK_VA = 0x1C4410000
PARK_PA = PARK_VA + PA_OFF
STACK_TOP = 0x1C4BFFFF0
STATE_PA = 0x402900000
STATE_SIZE = 0x17000
SLOT4_PA = 0x402A00000
LEDGER_PA = 0x402A40000
ANCHOR_PA = 0x11CA36000 + 0x4FE84C + PA_OFF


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

    def _read_pkt_raw(self, timeout=10):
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
            if ch == b'\x03':
                return '\x03'
            if ch == b'$':
                break
        while True:
            ch = self.s.recv(1)
            if not ch:
                raise ConnectionError('GDB EOF')
            if ch == b'#':
                break
            buf += ch
        csum = self.s.recv(2)
        if int(csum, 16) != (sum(buf) & 0xFF):
            self.s.sendall(b'-')
            raise RuntimeError('bad checksum')
        self.s.sendall(b'+')
        txt = buf.decode('latin1')
        self.transcript.append(('recv', txt[:300]))
        return txt

    def send_packet(self, payload: str):
        data = payload.encode('latin1')
        csum = sum(data) & 0xFF
        self.transcript.append(('send', payload[:300]))
        self.s.sendall(b'$' + data + f'#{csum:02x}'.encode())

    def cmd(self, payload: str, timeout=15) -> str:
        self.send_packet(payload)
        return self._read_pkt_raw(timeout)

    def send_mem(self, pa: int, data: bytes, chunk: int = 256):
        for off in range(0, len(data), chunk):
            part = data[off:off + chunk]
            r = self.cmd(f'M{pa + off:x},{len(part):x}:{part.hex()}')
            if r != 'OK':
                raise RuntimeError(f'M write failed at {pa + off:#x}: {r!r}')

    def read_mem(self, pa: int, size: int, chunk: int = 1024) -> bytes:
        out = bytearray()
        for off in range(0, size, chunk):
            n = min(chunk, size - off)
            r = self.cmd(f'm{pa + off:x},{n:x}')
            if r.startswith('E') or len(r) != n * 2:
                raise RuntimeError(f'm read failed at {pa + off:#x}: {r[:40]!r} len={len(r)}')
            out += bytes.fromhex(r)
        return bytes(out)

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def parse_regs(g: str):
    raw = bytes.fromhex(g)
    if len(raw) != 268:
        raise ValueError(f'unexpected g length {len(raw)}')
    q = struct.unpack('<31Q', raw[:248])
    sp, pc = struct.unpack_from('<QQ', raw, 248)
    cpsr = struct.unpack_from('<I', raw, 264)[0]
    return list(q), sp, pc, cpsr


def reg_line(regs, sp, pc, cpsr):
    return f'pc={pc:#x} sp={sp:#x} cpsr={cpsr:#x} x0={regs[0]:#x} x1={regs[1]:#x} x29={regs[29]:#x} x30={regs[30]:#x}'


def disasm_at(pa: int, data: bytes):
    try:
        import capstone
        md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_LITTLE_ENDIAN)
        return '; '.join(f'{i.address:#x}: {i.mnemonic} {i.op_str}' for i in md.disasm(data, pa))
    except Exception as exc:
        return f'disasm unavailable: {exc}; raw={data.hex()}'


def wait_log(path: Path, needle: str, timeout: float):
    dl = time.monotonic() + timeout
    while time.monotonic() < dl:
        if path.exists() and needle in path.read_text(errors='replace'):
            return
        time.sleep(0.25)
    raise TimeoutError(needle)


def state_view(raw: bytes):
    # struct lmod_state: magic,ver,done,busy,calls,attempts,last_rc,flags then counts...
    magic, ver, done, busy, calls, attempts, last_rc, flags = struct.unpack_from('<8I', raw, 0)
    loaded_count, rollback_used, mod_tag, load_size = struct.unpack_from('<4I', raw, 0x20)
    logtxt = raw[0x30:0x120].split(b'\0', 1)[0].decode('latin1', 'replace')
    consec, last_mount_rc, active_drive, probe_rc = struct.unpack_from('<4I', raw, 0x120)
    return dict(magic=hex(magic), ver=ver, done=done, busy=busy, calls=calls,
                attempts=attempts, last_rc=last_rc,
                last_rc_signed=struct.unpack_from('<i', raw, 0x18)[0],
                flags=hex(flags), loaded_count=loaded_count, rollback_used=rollback_used,
                mod_tag=hex(mod_tag), load_size=load_size, log=logtxt,
                consecutive_fail=consec, last_mount_rc=last_mount_rc,
                active_drive=active_drive, probe_rc=probe_rc)


def pmem_via_qmp(qmp: QMP, out: Path, pa: int, size: int, name: str) -> bytes:
    f = out / f'{name}.bin'
    qmp.cmd('pmemsave', val=pa, size=size, filename=str(f))
    return f.read_bytes()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--card', type=Path, required=True)
    ap.add_argument('--bulb', type=Path, default=PROJECT / 'work/build/sd_photo_pack/BULB.TXT')
    ap.add_argument('--boot-timeout', type=int, default=240)
    ap.add_argument('--cpu-tid', default=None, help='override GDB thread id, e.g. 03')
    ap.add_argument('--call-only', action='store_true', help='stop after call/restore')
    args = ap.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    for n in ('qmp.sock', 'gdb.sock'):
        try:
            (out / n).unlink()
        except FileNotFoundError:
            pass
    qmp_path, gdb_path, qemu_log = out / 'qmp.sock', out / 'gdb.sock', out / 'qemu.log'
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
    bulb = args.bulb.read_bytes()
    result = {'phases': [], 'bulb_len': len(bulb)}
    logf = (out / 'driver.log').open('w', buffering=1)
    def log(*a):
        s = ' '.join(str(x) for x in a)
        print(s, flush=True)
        logf.write(s + '\n')
    with qemu_log.open('wb') as qlog:
        p = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                             stdout=qlog, stderr=subprocess.STDOUT, start_new_session=True)
        qmp = rsp = None
        try:
            dl = time.monotonic() + args.boot_timeout
            while True:
                if p.poll() is not None:
                    raise RuntimeError(f'QEMU exited early rc={p.returncode}')
                if qmp_path.exists():
                    try:
                        qmp = QMP(qmp_path)
                        break
                    except (ConnectionRefusedError, FileNotFoundError):
                        pass
                if time.monotonic() > dl:
                    raise TimeoutError('QMP connect')
                time.sleep(0.2)
            cam = cu.Camera(qmp.f, out, 40)
            menu = CameraMenu(cam.command, out / 'current.ppm')
            log('QMP connected; completing stock first-run setup')
            cu.complete_first_setup(cam, args.boot_timeout, clock_prompt=True)
            time.sleep(3)
            log('stock standby OSD:', [hex(x) for x in cam.osd()])
            wait_log(qemu_log, 'CPU3 -> EL1h trampoline', 60)
            log('RTOS trampoline observed; connecting GDB')
            rsp = RSP(gdb_path, timeout=30)
            log('GDB ?:', rsp.cmd('?'))
            log('GDB qC:', rsp.cmd('qC'))
            tids = []
            info = rsp.cmd('qfThreadInfo')
            if info.startswith('m'):
                tids += info[1:].split(',')
                while True:
                    more = rsp.cmd('qsThreadInfo')
                    if more == 'l':
                        break
                    if more.startswith('m'):
                        tids += more[1:].split(',')
            log('threads:', tids)
            log('PhyMemMode:', rsp.cmd('Qqemu.PhyMemMode:1'))
            # Save all vCPU contexts and inspect idle candidates.
            contexts = {}
            for tid in tids:
                r = rsp.cmd(f'Hg{tid}')
                if r != 'OK':
                    log('Hg failed', tid, r); continue
                g = rsp.cmd('g')
                regs, sp, pc, cpsr = parse_regs(g)
                contexts[tid] = {'g': g, 'regs': regs, 'sp': sp, 'pc': pc, 'cpsr': cpsr}
                log(f'thread {tid}: {reg_line(regs, sp, pc, cpsr)}')
                if tid != '01':  # skip Linux CPU0; RTOS VAs are 0x1xxxx
                    if 0x100000000 <= pc < 0x200000000:
                        pa0 = pc + PA_OFF - 16
                        code = rsp.read_mem(pa0, 64)
                        log(f'  disasm around {pa0:#x}:', disasm_at(pa0, code))
            # pick RTOS vCPU with WFI-like idle loop, else prefer 03/02/04
            chosen = args.cpu_tid
            if not chosen:
                for tid in ('03', '02', '04'):
                    if tid not in contexts:
                        continue
                    ctx = contexts[tid]
                    try:
                        pa = ctx['pc'] + PA_OFF
                        code = rsp.read_mem(pa, 16)
                        insns = struct.unpack('<4I', code)
                        # WFI 0xd503207f or branch-to-self 0x14000000 present nearby
                        if any(x in (0xd503207f, 0xd503203f, 0x14000000) for x in insns):
                            chosen = tid
                            break
                    except Exception:
                        pass
                chosen = chosen or ('03' if '03' in contexts else '02')
            ctx = contexts[chosen]
            # IMPORTANT: the scan loop above leaves GDB on the last thread (04).
            # Explicitly select the chosen vCPU before writing any register.
            sel = rsp.cmd(f'Hg{chosen}')
            gsel = rsp.cmd('g')
            regs_sel, sp_sel, pc_sel, cpsr_sel = parse_regs(gsel)
            if (pc_sel, sp_sel, cpsr_sel) != (ctx['pc'], ctx['sp'], ctx['cpsr']):
                raise RuntimeError(f'Hg{chosen} selection mismatch: {reg_line(regs_sel, sp_sel, pc_sel, cpsr_sel)}')
            log('chosen vCPU thread:', chosen, reg_line(regs_sel, sp_sel, pc_sel, cpsr_sel), 'Hg=', sel)
            result['chosen_tid'] = chosen
            result['original'] = {'pc': ctx['pc'], 'sp': ctx['sp'], 'cpsr': ctx['cpsr'],
                                  'g_sha_len': len(ctx['g'])}
            # Anchor sanity check before touching state
            anchor = rsp.read_mem(ANCHOR_PA, 4)
            log('FW anchor word:', anchor.hex(), 'expected e1334279')
            if anchor != bytes.fromhex('e1334279'):
                raise RuntimeError('FW anchor mismatch')
            # Zero Tier-2 state
            log('zeroing LMOD state', hex(STATE_PA), hex(STATE_SIZE))
            zero = bytes(1024)
            for off in range(0, STATE_SIZE, len(zero)):
                rsp.send_mem(STATE_PA + off, zero[:min(len(zero), STATE_SIZE - off)], chunk=512)
            # Write BULB and parking thunk
            log('writing BULB.TXT to PA', hex(BULB_PA), 'len', len(bulb))
            rsp.send_mem(BULB_PA, bulb, chunk=256)
            back = rsp.read_mem(BULB_PA, len(bulb))
            if back != bulb:
                raise RuntimeError('BULB write verify failed')
            log('BULB RAM verify OK; sha256', __import__('hashlib').sha256(back).hexdigest())
            park = bytes.fromhex('7f2003d500000014')  # wfi; b .
            rsp.send_mem(PARK_PA, park)
            if rsp.read_mem(PARK_PA, len(park)) != park:
                raise RuntimeError('park thunk verify failed')
            # Set calling convention and return target.
            # ARM64 gdb reg nums: x0..x30=0..30, sp=31, pc=32, cpsr=33.
            for reg, val in ((0, len(bulb)), (1, 0), (29, 0), (30, PARK_VA),
                             (31, STACK_TOP), (32, BULB_VA)):
                r = rsp.cmd(f'P{reg:x}={struct.pack("<Q", val).hex()}')
                if r != 'OK':
                    raise RuntimeError(f'P{reg} failed: {r}')
            # Verify PC/SP before resuming
            g2 = rsp.cmd('g')
            regs2, sp2, pc2, cpsr2 = parse_regs(g2)
            log('armed context:', reg_line(regs2, sp2, pc2, cpsr2))
            result['armed'] = {'pc': pc2, 'sp': sp2, 'cpsr': cpsr2, 'lr': regs2[30], 'x0': regs2[0]}
            if pc2 != BULB_VA or sp2 != STACK_TOP:
                raise RuntimeError('register arming verify failed')
            # Resume via GDB, do not block waiting for reply
            rsp.send_packet('vCont;c')
            time.sleep(0.2)
            log('resumed; polling LMOD state')
            t0 = time.monotonic()
            st_raw = None
            last_log = None
            while time.monotonic() - t0 < 60:
                if p.poll() is not None:
                    raise RuntimeError(f'QEMU exited during call rc={p.returncode}')
                raw = pmem_via_qmp(qmp, out, STATE_PA, 0x140, 'lmod_state_poll')
                view = state_view(raw)
                lk = (view['magic'], view['done'], view['busy'], view['calls'], view['attempts'],
                      view['last_rc'], view['probe_rc'], view['log'])
                if lk != last_log:
                    log(f'state +{time.monotonic()-t0:.2f}s:', view)
                    last_log = lk
                if (view['magic'] == '0x5453444c' and view['busy'] == 0 and
                        view['calls'] >= 1 and (view['done'] == 1 or view['last_rc'] != 0)):
                    st_raw = raw
                    log(f'bridge completed after {time.monotonic()-t0:.2f}s')
                    break
                time.sleep(0.25)
            if st_raw is None:
                st_raw = pmem_via_qmp(qmp, out, STATE_PA, STATE_SIZE, 'lmod_state_final')
                log('state poll timeout:', state_view(st_raw))
            else:
                st_raw = pmem_via_qmp(qmp, out, STATE_PA, STATE_SIZE, 'lmod_state_final')
            result['lmod_state'] = state_view(st_raw)
            state_hex = st_raw[:0x200].hex()
            log('state first 0x120:', state_hex)
            # Capture slot4 header and core ledger
            slot4 = pmem_via_qmp(qmp, out, SLOT4_PA, 0x80, 'slot4_header')
            ledger = pmem_via_qmp(qmp, out, LEDGER_PA, 0x2000, 'core_ledger')
            result['slot4_magic'] = slot4[:16].hex()
            result['slot4_first_qword'] = hex(struct.unpack_from('<Q', slot4, 0)[0])
            result['ledger_magic'] = hex(struct.unpack_from('<I', ledger, 0)[0])
            log('slot4 first 64:', slot4[:64].hex())
            log('ledger first 64:', ledger[:64].hex())
            # Interrupt and restore vCPU context
            log('interrupting GDB to restore context')
            try:
                rsp.s.sendall(b'\x03')
                stop = rsp._read_pkt_raw(10)
                log('stop after interrupt:', stop[:200])
            except Exception as exc:
                log('interrupt read note:', exc)
            log('? after stop:', rsp.cmd('?'))
            r = rsp.cmd(f'Hg{chosen}')
            gh = rsp.cmd('g')
            regs3, sp3, pc3, cpsr3 = parse_regs(gh)
            log('parked context:', reg_line(regs3, sp3, pc3, cpsr3))
            result['parked'] = {'pc': pc3, 'sp': sp3, 'cpsr': cpsr3}
            # Restore full saved register set (G packet accepts 536 hex chars)
            restore = rsp.cmd('G' + ctx['g'])
            log('G restore:', restore)
            # verify restored
            g4 = rsp.cmd('g')
            regs4, sp4, pc4, cpsr4 = parse_regs(g4)
            log('restored context:', reg_line(regs4, sp4, pc4, cpsr4))
            result['restored'] = {'pc': pc4, 'sp': sp4, 'cpsr': cpsr4, 'match_pc': pc4 == ctx['pc']}
            rsp.send_packet('vCont;c')
            time.sleep(1.0)
            rsp.close(); rsp = None
            # Confirm camera UI still responds after restore
            time.sleep(2)
            cam.command('screendump', filename=str(out / 'after-call.ppm'), format='ppm')
            from PIL import Image
            Image.open(out / 'after-call.ppm').save(out / 'after-call.png')
            osd = cam.osd()
            log('post-call OSD:', [hex(x) for x in osd])
            result['post_call_osd'] = osd
            # Read CORE.LOG from virtual card after unmount/stop later? QEMU still holds card.
            qmp.cmd('quit')
            time.sleep(2)
            log('done')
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
            log('QEMU exit rc:', p.returncode)
            (out / 'result.json').write_text(json.dumps(result, indent=2))
            logf.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())


