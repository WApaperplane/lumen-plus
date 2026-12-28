#!/usr/bin/env python3
"""Host + bare-metal AArch64 QEMU test suite for Track-A BULB.TXT bridge."""
from __future__ import annotations

import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from mods.bulb_bridge.build_bridge import LOAD_VA, build_bridge  # noqa: E402

HAS_CC = bool(shutil.which("cc") or shutil.which("clang"))
HAS_CLANG = bool(shutil.which("clang") and shutil.which("ld.lld"))
HAS_QEMU = bool(shutil.which("qemu-system-aarch64"))


def make_lmod_blob(name: str, load_va: int, payload: bytes, *, flags: int = 1, bss: int = 0) -> bytes:
    """Construct a valid 64-byte LMOD v1 image for host/QEMU testing."""
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(64)
    hdr[0:4] = b"LMOD"
    struct.pack_into("<HH", hdr, 4, 1, flags)
    struct.pack_into("<HH", hdr, 8, 0x0374, 0)
    struct.pack_into("<I", hdr, 12, 1)  # min_api
    struct.pack_into("<Q", hdr, 16, load_va)
    struct.pack_into("<I", hdr, 24, 0)  # entry_off
    struct.pack_into("<I", hdr, 28, len(payload))
    struct.pack_into("<I", hdr, 32, bss)
    struct.pack_into("<I", hdr, 36, crc)
    raw_name = name.encode("ascii")[:15]
    hdr[40 : 40 + len(raw_name)] = raw_name
    return bytes(hdr) + payload


HOST_HARNESS = r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define BULB_BRIDGE_HOST 1
#include "bulb_bridge.c"

static u8 g_state[0x17000] __attribute__((aligned(4096)));
static u8 g_slot4[262144] __attribute__((aligned(4096)));
static u8 g_file_slot0[4096];
static u32 g_len_slot0 = 0;
static u8 g_file_slot1[4096];
static u32 g_len_slot1 = 0;
static u32 g_target_word = 0x11223344u;
static int g_exec_rc = 0;
static int g_exec_calls = 0;
static int g_patch_before_fail = 0;

struct mock_fh {
    const u8 *buf;
    u32 len;
    u32 pos;
    int open;
};
static struct mock_fh g_fhs[4];

static int m_getmount(u32 drv, u64 *m) {
    if (drv == 0 && g_len_slot0 > 0) { *m = 0x1001ULL; return 0; }
    if (drv == 1 && g_len_slot1 > 0) { *m = 0x1002ULL; return 0; }
    *m = 0;
    return 1;
}
static int m_open(u64 m, u64 *f, const char *path, u32 acc, u32 disp, void *opt) {
    (void)acc; (void)disp; (void)opt;
    if (strcmp(path, "\\LUMIX\\LUMEN.LMD") != 0) return 1;
    for (int i = 0; i < 4; i++) {
        if (!g_fhs[i].open) {
            g_fhs[i].buf = (m == 0x1001ULL) ? g_file_slot0 : g_file_slot1;
            g_fhs[i].len = (m == 0x1001ULL) ? g_len_slot0 : g_len_slot1;
            g_fhs[i].pos = 0;
            g_fhs[i].open = 1;
            *f = (u64)(i + 1);
            return 0;
        }
    }
    return 2;
}
static int m_getsize(u64 f, u64 *sz) {
    if (f < 1 || f > 4 || !g_fhs[f - 1].open) return 1;
    *sz = g_fhs[f - 1].len;
    return 0;
}
static int m_read(u64 f, void *dst, u32 len, u32 *got, u32 opt, void *opt2) {
    (void)opt; (void)opt2;
    if (f < 1 || f > 4 || !g_fhs[f - 1].open) return 1;
    struct mock_fh *h = &g_fhs[f - 1];
    u32 avail = h->len - h->pos;
    u32 n = (len < avail) ? len : avail;
    memcpy(dst, h->buf + h->pos, n);
    h->pos += n;
    *got = n;
    return 0;
}
static int m_write(u64 f, const void *src, u32 len, u32 *written, u32 opt, void *opt2) {
    (void)f; (void)src; (void)opt; (void)opt2;
    *written = len;
    return 0;
}
static int m_close(u64 f, u64 opt) {
    (void)opt;
    if (f >= 1 && f <= 4) g_fhs[f - 1].open = 0;
    return 0;
}
static int m_exec(u64 entry_va, const struct lmod_api *api) {
    (void)entry_va;
    g_exec_calls++;
    assert(api->api_ver == 1u);
    assert(api->fw_ver == LMOD_TARGET_FW);
    if (g_patch_before_fail) {
        assert(api->patch_u32((u64)(uintptr_t)&g_target_word, 0x11223344u, 0xAABBCCDDu) == 0);
        assert(g_target_word == 0xAABBCCDDu);
    }
    return g_exec_rc;
}

static void build_test_lmod(u8 *out, u32 *out_len, u8 payload_byte) {
    u8 body[64];
    memset(body, payload_byte, sizeof(body));
    u32 crc = ~lmod_crc32_update(~0u, body, sizeof(body));
    memset(out, 0, 64);
    memcpy(out, "LMOD", 4);
    out[4] = 1; out[6] = LMOD_FLAG_AUTO_RUN;
    out[8] = 0x74; out[9] = 0x03;
    out[12] = 1;
    u64 va = (u64)(uintptr_t)g_slot4;
    memcpy(out + 16, &va, 8);
    u32 csz = sizeof(body);
    memcpy(out + 28, &csz, 4);
    memcpy(out + 36, &crc, 4);
    memcpy(out + 40, "LUMEN", 6);
    memcpy(out + 64, body, sizeof(body));
    *out_len = 64 + sizeof(body);
}

static void reset_env(struct bulb_host_env *env) {
    memset(g_state, 0, sizeof(g_state));
    memset(g_slot4, 0, sizeof(g_slot4));
    memset(g_fhs, 0, sizeof(g_fhs));
    g_len_slot0 = 0;
    g_len_slot1 = 0;
    g_exec_calls = 0;
    g_exec_rc = 0;
    g_patch_before_fail = 0;
    g_target_word = 0x11223344u;
    env->state_mem = g_state;
    env->slot4_mem = g_slot4;
    env->slot4_va = (u64)(uintptr_t)g_slot4;
    env->anchor_word = 0x794233E1u;
    env->gpio_playback = 0xFFu;
    env->gpio_shutter = 0xFFu;
    env->getmount = m_getmount;
    env->open = m_open;
    env->read = m_read;
    env->write = m_write;
    env->close = m_close;
    env->getsize = m_getsize;
    env->exec_entry = m_exec;
    g_env = env;
}

int main(void) {
    struct bulb_host_env env;
    struct lmod_state *st = (struct lmod_state *)g_state;

    /* 1. Wrong firmware anchor must fail closed with ZERO writes to state_mem */
    reset_env(&env);
    env.anchor_word = 0xDEADBEEFu;
    assert(bulb_bridge_entry(4096, 0) == (int)RC_BAD_ANCHOR);
    assert(st->magic == 0u && st->last_rc == 0u && g_exec_calls == 0);

    /* 1b. Non-Slot-4 load_va (e.g. Slot 0) must be rejected */
    reset_env(&env);
    build_test_lmod(g_file_slot0, &g_len_slot0, 0x5Au);
    {
        u64 slot0_va = LMOD_BASE06 + 0x1690B0ULL;
        memcpy(g_file_slot0 + 16, &slot0_va, 8);
    }
    assert(bulb_bridge_entry(4096, 0) == (int)RC_HDR_BAD);
    assert(g_exec_calls == 0);

    /* 2. Playback safe-key bypass */
    reset_env(&env);
    build_test_lmod(g_file_slot0, &g_len_slot0, 0x5Au);
    env.gpio_playback = 0x7Fu; /* bit 7 low = pressed */
    assert(bulb_bridge_entry(4096, 0) == (int)RC_SAFE_KEY);
    assert(st->last_rc == RC_SAFE_KEY && g_exec_calls == 0);

    /* 3. Slot 1 empty -> automatic fallback to Slot 2 + Phase-2 re-entry */
    reset_env(&env);
    build_test_lmod(g_file_slot1, &g_len_slot1, 0xA5u);
    assert(bulb_bridge_entry(4096, 0) == (int)RC_OK);
    assert(st->active_drive == 1u && st->done == 1u && g_exec_calls == 1);
    assert((st->flags & BRIDGE_FLAG_RAM) != 0u);
    assert(g_slot4[0] == 0xA5u);
    /* Phase-2 re-entry with identical header succeeds without clobbering */
    assert(bulb_bridge_entry(4096, 0) == (int)RC_OK);
    assert(g_exec_calls == 2);
    /* Phase-2 re-entry with modified header rejected as RC_SLOT_BUSY */
    g_file_slot1[40] = 'X';
    assert(bulb_bridge_entry(4096, 0) == (int)RC_SLOT_BUSY);
    assert(g_exec_calls == 2);

    /* 4. CRC mismatch wipes target slot */
    reset_env(&env);
    build_test_lmod(g_file_slot0, &g_len_slot0, 0x33u);
    g_file_slot0[70] ^= 0x01u;
    assert(bulb_bridge_entry(4096, 0) == (int)RC_CRC_BAD);
    assert(g_slot4[0] == 0u && g_exec_calls == 0);

    /* 5. mod_main failure rolls back patches & increments consecutive_fail -> BootGuard */
    reset_env(&env);
    build_test_lmod(g_file_slot0, &g_len_slot0, 0x77u);
    g_patch_before_fail = 1;
    g_exec_rc = -9;
    assert(bulb_bridge_entry(4096, 0) == (int)RC_RUN_FAIL);
    assert(g_target_word == 0x11223344u); /* rolled back */
    assert(st->consecutive_fail == 1u);
    st->done = 0u;
    assert(bulb_bridge_entry(4096, 0) == (int)RC_RUN_FAIL);
    assert(st->consecutive_fail == 2u);
    st->done = 0u;
    assert(bulb_bridge_entry(4096, 0) == (int)RC_SAFE_MODE);

    printf("BulbBridge host test OK\n");
    return 0;
}
"""

QEMU_START_S = r"""
.section .text.boot
.global _start
_start:
    ldr x0, =__stack_top
    mov sp, x0
    bl qemu_main
1:  wfi
    b 1b
"""

QEMU_LDS = r"""
ENTRY(_start)
SECTIONS {
    . = 0x40080000;
    .text : {
        KEEP(*(.text.boot))
        *(.text .text.*)
    }
    .rodata : ALIGN(16) { *(.rodata .rodata.*) }
    .data   : ALIGN(16) { *(.data .data.*) }
    .bss (NOLOAD) : ALIGN(16) {
        *(.bss .bss.*)
        *(COMMON)
    }
    . = ALIGN(4096);
    . += 0x10000;
    __stack_top = .;
}
"""

# Minimal real AArch64 LMOD payload: calls api->log_line("lmod_ok"), patches a word, returns 0
QEMU_MOD_C = r"""
#include "lmod_api.h"
static const char k_msg[] = "lmod_ok";
__attribute__((section(".text.entry")))
int mod_main(const struct lmod_api *api) {
    if (!api || api->api_ver != 1u || api->fw_ver != LMOD_TARGET_FW)
        return -1;
    api->log_line(k_msg);
    if (api->scratch_va && api->scratch_size >= 16u) {
        *(volatile u32 *)api->scratch_va = 0x51454D55u; /* "QEMU" */
    }
    return 0;
}
"""

QEMU_HARNESS_C = r"""
#define BULB_BRIDGE_HOST 1
#include "bulb_bridge.c"
#include "lmod_blob.h"

#define UART0_DR   (*(volatile u32 *)0x09000000ULL)
#define PSCI_OFF   0x84000008u

static void uart_puts(const char *s) {
    while (*s) UART0_DR = (u32)(u8)*s++;
}
static void psci_shutdown(void) {
    register u64 x0 __asm__("x0") = PSCI_OFF;
    __asm__ volatile("hvc #0" : "+r"(x0) :: "memory");
    for (;;) __asm__ volatile("wfi");
}

static u8 g_state[0x17000] __attribute__((aligned(4096)));
static u8 g_slot4[262144] __attribute__((aligned(4096)));
static u32 g_pos = 0;

static int q_getmount(u32 drv, u64 *m) {
    if (drv == 1u) { *m = 0x2002ULL; return 0; } /* force Slot 1 -> Slot 2 fallback */
    *m = 0ULL;
    return 1;
}
static int q_open(u64 m, u64 *f, const char *path, u32 acc, u32 disp, void *opt) {
    (void)m; (void)path; (void)acc; (void)disp; (void)opt;
    g_pos = 0;
    *f = 1ULL;
    return 0;
}
static int q_getsize(u64 f, u64 *sz) { (void)f; *sz = sizeof(k_lmod_blob); return 0; }
static int q_read(u64 f, void *dst, u32 len, u32 *got, u32 opt, void *opt2) {
    (void)f; (void)opt; (void)opt2;
    u32 avail = (u32)sizeof(k_lmod_blob) - g_pos;
    u32 n = (len < avail) ? len : avail;
    u8 *d = (u8 *)dst;
    for (u32 i = 0; i < n; i++) d[i] = k_lmod_blob[g_pos + i];
    g_pos += n;
    *got = n;
    return 0;
}
static int q_write(u64 f, const void *src, u32 len, u32 *written, u32 opt, void *opt2) {
    (void)f; (void)src; (void)opt; (void)opt2;
    *written = len;
    return 0;
}
static int q_close(u64 f, u64 opt) { (void)f; (void)opt; return 0; }
static int q_exec(u64 entry_va, const struct lmod_api *api) {
    __asm__ volatile("dsb ish\nic iallu\ndsb ish\nisb" ::: "memory");
    return ((lmod_entry_fn)entry_va)(api);
}

void qemu_main(void) {
    struct bulb_host_env env;
    struct lmod_state *st = (struct lmod_state *)g_state;
    u64 slot4_va = (u64)g_slot4;

    /* Patch load_va inside k_lmod_blob copy? No, k_lmod_blob is linked at slot4_va via ld */
    env.state_mem = g_state;
    env.slot4_mem = g_slot4;
    env.slot4_va = slot4_va;
    env.anchor_word = 0x794233E1u;
    env.gpio_playback = 0xFFu;
    env.gpio_shutter = 0xFFu;
    env.getmount = q_getmount;
    env.open = q_open;
    env.read = q_read;
    env.write = q_write;
    env.close = q_close;
    env.getsize = q_getsize;
    env.exec_entry = q_exec;
    g_env = &env;

    /* Fix up load_va in writable copy? Instead copy blob and patch header load_va+crc */
    int rc = bulb_bridge_entry(4096u, 0ULL);
    if (rc == 0 && st->active_drive == 1u &&
        *(volatile u32 *)(g_state + 0xA000u) == 0x51454D55u) {
        uart_puts("QEMU_BRIDGE_PASS\n");
    } else {
        uart_puts("QEMU_BRIDGE_FAIL\n");
    }
    psci_shutdown();
}
"""


class BulbBridgeTests(unittest.TestCase):
    @unittest.skipUnless(HAS_CLANG, "clang and ld.lld required")
    def test_build_and_capstone_audit_target_binary(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "BULB.TXT"
            data = build_bridge(out)
            self.assertGreater(len(data), 1024)
            self.assertLessEqual(len(data), 0x10000)

    @unittest.skipUnless(HAS_CC, "C compiler required")
    def test_host_state_machine_and_safety_guards(self):
        cc = shutil.which("cc") or shutil.which("clang")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "host_test.c"
            exe = td_p / "host_test"
            src.write_text(HOST_HARNESS, encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-int-conversion",
                    "-I",
                    str(ROOT / "mods/bulb_bridge"),
                    "-I",
                    str(ROOT / "mods/sd_loader"),
                    str(src),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("BulbBridge host test OK", res.stdout)

    @unittest.skipUnless(HAS_CLANG and HAS_QEMU, "clang, ld.lld, and qemu-system-aarch64 required")
    def test_baremetal_aarch64_qemu_end_to_end(self):
        clang = shutil.which("clang")
        lld = shutil.which("ld.lld")
        objcopy = shutil.which("llvm-objcopy") or shutil.which("objcopy")
        readelf = shutil.which("llvm-readelf") or shutil.which("readelf")

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1. Build real PIC AArch64 LMOD payload (no absolute addresses needed)
            mod_c = td_p / "mod.c"
            mod_o = td_p / "mod.o"
            mod_elf = td_p / "mod.elf"
            mod_bin = td_p / "mod.bin"
            mod_ld = td_p / "mod.ld"
            mod_c.write_text(QEMU_MOD_C, encoding="utf-8")
            mod_ld.write_text(
                "ENTRY(mod_main)\nSECTIONS { . = 0x0; .text : { KEEP(*(.text.entry)) *(.text*) } "
                ".rodata : ALIGN(8) { *(.rodata*) } /DISCARD/ : { *(.comment) *(.eh_frame*) } }\n",
                encoding="utf-8",
            )
            cflags = [
                "--target=aarch64-none-elf",
                "-march=armv8-a+nofp+nosimd",
                "-mgeneral-regs-only",
                "-mstrict-align",
                "-mno-outline-atomics",
                "-ffreestanding",
                "-fno-builtin",
                "-fno-stack-protector",
                "-Os",
            ]
            subprocess.run(
                [clang, *cflags, "-I", str(ROOT / "mods/sd_loader"), "-c", str(mod_c), "-o", str(mod_o)],
                check=True,
            )
            subprocess.run([lld, "-T", str(mod_ld), "-nostdlib", str(mod_o), "-o", str(mod_elf)], check=True)
            subprocess.run([objcopy, "-O", "binary", str(mod_elf), str(mod_bin)], check=True)
            mod_code = mod_bin.read_bytes()

            # 2. Two-pass link of QEMU harness so header load_va matches exact g_slot4 VA
            start_s = td_p / "start.S"
            harness_c = td_p / "harness.c"
            lds = td_p / "qemu.ld"
            blob_h = td_p / "lmod_blob.h"
            start_o = td_p / "start.o"
            harness_o = td_p / "harness.o"
            qemu_elf = td_p / "qemu.elf"

            start_s.write_text(QEMU_START_S, encoding="utf-8")
            harness_c.write_text(QEMU_HARNESS_C, encoding="utf-8")
            lds.write_text(QEMU_LDS, encoding="utf-8")
            subprocess.run([clang, "--target=aarch64-none-elf", "-c", str(start_s), "-o", str(start_o)], check=True)

            slot4_va = 0x400A0000
            for _ in range(2):
                blob = make_lmod_blob("LUMEN", slot4_va, mod_code)
                arr = ",".join(str(b) for b in blob)
                blob_h.write_text(f"static const u8 k_lmod_blob[{len(blob)}] = {{{arr}}};\n", encoding="utf-8")
                subprocess.run(
                    [
                        clang,
                        *cflags,
                        "-I",
                        str(td_p),
                        "-I",
                        str(ROOT / "mods/bulb_bridge"),
                        "-I",
                        str(ROOT / "mods/sd_loader"),
                        "-c",
                        str(harness_c),
                        "-o",
                        str(harness_o),
                    ],
                    check=True,
                )
                subprocess.run([lld, "-T", str(lds), "-nostdlib", str(start_o), str(harness_o), "-o", str(qemu_elf)], check=True)
                syms = subprocess.run([readelf, "-s", "-W", str(qemu_elf)], capture_output=True, text=True, check=True).stdout
                for line in syms.splitlines():
                    parts = line.split()
                    if len(parts) >= 8 and parts[-1] == "g_slot4":
                        slot4_va = int(parts[1], 16)
                        break

            # 3. Execute real AArch64 image in qemu-system-aarch64
            res = subprocess.run(
                [
                    "qemu-system-aarch64",
                    "-M",
                    "virt",
                    "-cpu",
                    "cortex-a53",
                    "-nographic",
                    "-monitor",
                    "none",
                    "-serial",
                    "stdio",
                    "-kernel",
                    str(qemu_elf),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            self.assertIn("QEMU_BRIDGE_PASS", res.stdout, f"QEMU stdout={res.stdout!r} stderr={res.stderr!r}")


if __name__ == "__main__":
    unittest.main()
