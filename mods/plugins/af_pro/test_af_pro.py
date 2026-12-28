#!/usr/bin/env python3
"""Host + Capstone + AArch64 relocation test suite for AFPRO.LMD."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from mods.plugins.af_pro.build_plugin import build_afpro_lmd  # noqa: E402
from mods.plugins.af_pro.port_v27_to_v37 import selftest as porter_selftest  # noqa: E402

HAS_CC = bool(shutil.which("cc") or shutil.which("clang"))
HAS_CLANG = bool(shutil.which("clang") and shutil.which("ld.lld"))

HOST_TEST_C = r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define AFPRO_HOST 1
#include "af_pro.c"

/* Simulated 06_compress_pr memory image (64 KiB) with seams & caves */
static u8 g_fw[65536] __attribute__((aligned(4096)));
static u32 g_cave_off = 0x8000u;

static u64 mock_cave_alloc(u32 size, u64 near_va) {
    (void)near_va;
    u32 aligned = (size + 15u) & ~15u;
    if (g_cave_off + aligned > sizeof(g_fw)) return 0ULL;
    u64 va = (u64)(uintptr_t)(g_fw + g_cave_off);
    g_cave_off += aligned;
    return va;
}
static int mock_cave_free(u64 va) {
    (void)va;
    return 0;
}
static int mock_patch_u32(u64 va, u32 expect, u32 new_val) {
    volatile u32 *p = (volatile u32 *)(uintptr_t)va;
    if (*p != expect) return -2;
    *p = new_val;
    return 0;
}
static void mock_flush(const void *va, u32 len) { (void)va; (void)len; }
static int mock_kv_set(const char *ns, const char *k, u32 v) { (void)ns; (void)k; (void)v; return 0; }
static int mock_kv_flush(void) { return 0; }

static void wr_le32(u8 *p, u32 v) {
    p[0] = (u8)v; p[1] = (u8)(v >> 8); p[2] = (u8)(v >> 16); p[3] = (u8)(v >> 24);
}
static void wr_le64(u8 *p, u64 v) {
    wr_le32(p, (u32)v); wr_le32(p + 4, (u32)(v >> 32));
}

int main(void) {
    static struct s5m2_core_api api;
    static struct af_state st;
    memset(&api, 0, sizeof(api));
    memset(&st, 0, sizeof(st));
    memset(g_fw, 0, sizeof(g_fw));

    api.api_ver = 12u;
    api.cave_alloc = mock_cave_alloc;
    api.cave_free = mock_cave_free;
    api.patch_u32 = mock_patch_u32;
    api.flush_icache = mock_flush;
    api.kv_set_u32_ns = mock_kv_set;
    api.kv_flush = mock_kv_flush;
    g_api = &api;
    g_af = &st;

    /* Place stock seam instructions in simulated 06_compress_pr */
    u64 f18_va = (u64)(uintptr_t)(g_fw + 0x1000u);
    u64 ch_va  = (u64)(uintptr_t)(g_fw + 0x2000u);
    u64 ml_va  = (u64)(uintptr_t)(g_fw + 0x3000u);
    u64 sh_va  = (u64)(uintptr_t)(g_fw + 0x4000u);
    *(u32 *)(uintptr_t)f18_va = 0x79784C03u;
    *(u32 *)(uintptr_t)ch_va  = 0x52800C81u;
    *(u32 *)(uintptr_t)ml_va  = 0x90000000u;
    *(u32 *)(uintptr_t)sh_va  = 0xF94365E0u;

    /* 1. Fallback runtime unique scan for PDAF-F18 */
    af_scan_f18_fallback((u64)(uintptr_t)g_fw, 0x6000u);
    assert(st.anchors[AF_MOD_F18].valid == 1u && st.anchors[AF_MOD_F18].seam_va == f18_va);

    /* Duplicate F18 word must fail closed */
    memset(&st, 0, sizeof(st));
    *(u32 *)(uintptr_t)(g_fw + 0x1200u) = 0x79784C03u;
    af_scan_f18_fallback((u64)(uintptr_t)g_fw, 0x6000u);
    assert(st.anchors[AF_MOD_F18].valid == 0u);
    *(u32 *)(uintptr_t)(g_fw + 0x1200u) = 0u;

    /* 2. Build CRC32-protected AFPRO.CFG for all 4 modules */
    u8 cfg[AF_CFG_SIZE];
    memset(cfg, 0, sizeof(cfg));
    wr_le32(cfg + 0, AF_CFG_MAGIC);
    wr_le32(cfg + 4, AF_CFG_VER);
    wr_le32(cfg + 8, LMOD_TARGET_FW);

    u64 seams[4] = { f18_va, ch_va, ml_va, sh_va };
    u64 ret1s[4] = { f18_va + 4, ch_va + 0x58, ml_va + 4, sh_va + 4 };
    u64 ret2s[4] = { 0ULL, ch_va & ~0xFFFULL, ml_va + 0x188, 0ULL };
    u32 origs[4] = { 0x79784C03u, 0x52800C81u, 0x90000000u, 0xF94365E0u };
    for (u32 i = 0; i < 4u; i++) {
        u8 *e = cfg + 16u + i * 32u;
        wr_le64(e + 0, seams[i]);
        wr_le64(e + 8, ret1s[i]);
        wr_le64(e + 16, ret2s[i]);
        wr_le32(e + 24, origs[i]);
        wr_le32(e + 28, 1u);
    }
    wr_le32(cfg + 12, af_crc32(cfg + 16, 4u * 32u));

    /* Bad CRC must fail closed */
    cfg[20] ^= 0x01u;
    assert(af_parse_cfg_bytes(cfg, sizeof(cfg)) == -3);
    cfg[20] ^= 0x01u;
    assert(af_parse_cfg_bytes(cfg, sizeof(cfg)) == 0);
    assert(st.valid_mask == 0xFu && st.cfg_loaded == 1u);

    /* 3. Toggle PDAF-F18 across F11 -> F18 -> Stock F8 */
    assert(af_on_action(0u, S5M2_OSD_ACT_SELECT + 1u) == 0); /* F11 */
    assert(*(u32 *)(uintptr_t)f18_va == (0x52800003u | (1100u << 5)));
    assert(af_on_action(0u, S5M2_OSD_ACT_SELECT + 3u) == 0); /* F18 */
    assert(*(u32 *)(uintptr_t)f18_va == 0x5280E103u);

    /* 4. Enable CellHyst, MovLock, SlotHyst -> dynamic cave + B/ADRP reloc */
    assert(af_on_action(1u, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(af_on_action(2u, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(af_on_action(3u, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(af_get_active_count() == 4u);
    /* Verify seams now contain unconditional B instructions (0x14xxxxxx / 0x17xxxxxx) */
    assert(((*(u32 *)(uintptr_t)ch_va) >> 26) == 0x05u);
    assert(((*(u32 *)(uintptr_t)ml_va) >> 26) == 0x05u);
    assert(((*(u32 *)(uintptr_t)sh_va) >> 26) == 0x05u);

    /* 5. Deinit rolls back every seam instruction cleanly to stock */
    af_deinit(S5M2_DEINIT_POWER_OFF);
    assert(af_get_active_count() == 0u);
    assert(*(u32 *)(uintptr_t)f18_va == 0x79784C03u);
    assert(*(u32 *)(uintptr_t)ch_va  == 0x52800C81u);
    assert(*(u32 *)(uintptr_t)ml_va  == 0x90000000u);
    assert(*(u32 *)(uintptr_t)sh_va  == 0xF94365E0u);

    printf("AFPro host test OK\n");
    return 0;
}
"""


class AfProTests(unittest.TestCase):
    def test_porter_selftest(self):
        self.assertEqual(porter_selftest(), 0)

    @unittest.skipUnless(HAS_CLANG, "clang and ld.lld required")
    def test_build_and_capstone_audit_afpro_lmd(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "AFPRO.LMD"
            build_afpro_lmd(out)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 2048)

    @unittest.skipUnless(HAS_CC, "C compiler required")
    def test_host_cfg_relocation_and_rollback(self):
        cc = shutil.which("cc") or shutil.which("clang")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "test_af.c"
            exe = td_p / "test_af"
            src.write_text(HOST_TEST_C, encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-int-conversion",
                    "-I",
                    str(ROOT / "mods/plugins/af_pro"),
                    "-I",
                    str(ROOT / "mods/sd_loader"),
                    str(src),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("AFPro host test OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
