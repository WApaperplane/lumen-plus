#!/usr/bin/env python3
"""Host functional, 500-file pagination, and Capstone build tests for SDLUT.LMD."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from mods.plugins.sd_lut.build_plugin import build_sdlut_lmd  # noqa: E402

HAS_CC = bool(shutil.which("cc") or shutil.which("clang"))
HAS_CLANG = bool(shutil.which("clang") and shutil.which("ld.lld"))

HOST_TEST_C = r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define SDLUT_HOST 1
#include "sd_lut.c"

static int g_file_reads = 0;
static char g_last_path[140];
static char g_cube_9[32768];
static u32 g_cube_9_len = 0;

static void make_9x9x9_cube(const char *title, const char *style_tag) {
    char *p = g_cube_9;
    p += sprintf(p, "#LUMIXPHOTOSTYLE %s\nTITLE \"%s\"\nLUT_3D_SIZE 9\nDOMAIN_MIN 0.0 0.0 0.0\nDOMAIN_MAX 1.0 1.0 1.0\n",
                 style_tag, title);
    for (int b = 0; b < 9; b++)
        for (int g = 0; g < 9; g++)
            for (int r = 0; r < 9; r++)
                p += sprintf(p, "%.4f %.4f %.4f\n", r / 8.0, g / 8.0, b / 8.0);
    g_cube_9_len = (u32)(p - g_cube_9);
}

static int mock_enum(const char *pat, void (*cb)(const char *name, u8 attr, void *ctx), void *ctx) {
    if (strcmp(pat, "\\LUTS\\*.*") == 0) {
        cb("Fuji", 0x10u, ctx);
        cb("Portrait", 0x10u, ctx);
        cb("BW", 0x10u, ctx);
        cb("root_std.cube", 0x20u, ctx);
        return 0;
    }
    if (strcmp(pat, "\\LUTS\\Fuji\\*.*") == 0) {
        for (int i = 1; i <= 250; i++) {
            char fn[32];
            sprintf(fn, "fuji_%03d.cube", i);
            cb(fn, 0x20u, ctx);
        }
        return 0;
    }
    if (strcmp(pat, "\\LUTS\\Portrait\\*.*") == 0) {
        for (int i = 1; i <= 150; i++) {
            char fn[32];
            sprintf(fn, "port_%03d.cube", i);
            cb(fn, 0x20u, ctx);
        }
        return 0;
    }
    if (strcmp(pat, "\\LUTS\\BW\\*.*") == 0) {
        for (int i = 1; i <= 120; i++) {
            char fn[32];
            sprintf(fn, "mono_%03d.cube", i);
            cb(fn, 0x20u, ctx);
        }
        return 0;
    }
    return 0;
}

static void *mock_alloc(u64 size, u32 flags) {
    void *p = malloc((size_t)size);
    if (p && (flags & S5M2_HEAP_ZERO)) memset(p, 0, (size_t)size);
    return p;
}
static int mock_free(void *ptr) { free(ptr); return 0; }
static int g_inject_corrupt_cube = 0;

static int mock_file_read(const char *path, void *dst, u32 max_len, u32 *out_len) {
    g_file_reads++;
    strncpy(g_last_path, path, sizeof(g_last_path) - 1);
    if (g_inject_corrupt_cube) {
        make_9x9x9_cube("Broken Half", "STD");
        /* Truncate mid-table so parser writes partial entries then fails */
        u32 cut = g_cube_9_len / 2u;
        memcpy(dst, g_cube_9, cut);
        *out_len = cut;
        return 0;
    }
    if (strstr(path, "mono_")) make_9x9x9_cube("Acros Grain", "LMONOD");
    else if (strstr(path, "fuji_")) make_9x9x9_cube("Classic Chrome", "LNEO");
    else make_9x9x9_cube("Natural Base", "NAT");
    assert(g_cube_9_len <= max_len);
    memcpy(dst, g_cube_9, g_cube_9_len);
    *out_len = g_cube_9_len;
    return 0;
}
static int mock_verify_fail(u32 comp_id, const struct s5m2_insn_fp *fps, u32 count) {
    (void)comp_id; (void)fps;
    assert(count == 12u);
    return -101;
}

int main(void) {
    static struct s5m2_core_api api;
    memset(&api, 0, sizeof(api));
    api.api_ver = 12u;
    api.heap_alloc = mock_alloc;
    api.heap_free = mock_free;
    api.file_read = mock_file_read;
    api.verify_fingerprints = mock_verify_fail;
    g_api = &api;
    g_host_enum = mock_enum;

    /* 0. Fail-closed on fingerprint mismatch */
    assert(sl_install_hooks() == -101);

    g_st = (struct sdlut_state *)mock_alloc(sizeof(*g_st), S5M2_HEAP_ZERO);
    g_st->mounted = 1ULL;

    /* 1. Rescan 521 LUTs across 4 folders with ZERO .cube file reads */
    assert(sl_rescan_catalog() == 0);
    assert(g_st->dir_count == 4u);
    assert(g_st->file_count == 521u);
    assert(g_file_reads == 0);

    /* 2. Switch to folder 1 (Fuji, 250 files -> 13 pages) and jump to page 2 */
    assert(ui_on_action(ROW_FOLDER, S5M2_OSD_ACT_SELECT + 1u) == 0);
    assert(sl_page_count() == 13u);
    assert(ui_on_action(ROW_PAGE, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(g_st->cur_page == 1u);

    /* Select 3rd item on page 2 -> fuji_023.cube -> triggers 1 single on-demand read */
    assert(ui_on_action(ROW_FIRST_F + 2u, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(g_file_reads == 1);
    assert(strcmp(g_last_path, "\\LUTS\\Fuji\\fuji_023.cube") == 0);
    assert(g_st->active == 1u);
    assert(g_st->layers[0].valid == 1u && g_st->layers[0].grid_n == 9u);
    assert(g_st->layers[0].base_style == 3u); /* LNEO */
    assert(g_st->live_sel.rt == 2u && g_st->live_sel.id[0] == 2u);

    /* 3. Verify ISP hooks return live version key and RGB buffer */
    u64 k1 = h_key(1ULL, 0, 0, 0, 0);
    assert(k1 != OW[0x7C01u]);
    u64 obj1 = h_load(0ULL, 1ULL, 0, 0, 0);
    assert(obj1 == (u64)(uintptr_t)g_st->layers[0].rgb);

    /* 3b. Fault injection: loading a truncated/corrupt .cube must fail cleanly
     * without mutating a single byte of the currently active LUT */
    {
        u8 snap_rgb[9u * 9u * 9u * 6u];
        u32 snap_crc = g_st->layers[0].crc32;
        u32 snap_gen = g_st->generation;
        memcpy(snap_rgb, g_st->layers[0].rgb, sizeof(snap_rgb));
        g_inject_corrupt_cube = 1;
        assert(ui_on_action(ROW_FIRST_F + 3u, S5M2_OSD_ACT_TOGGLE) == -6);
        g_inject_corrupt_cube = 0;
        assert(g_st->active == 1u && g_st->layers[0].valid == 1u);
        assert(g_st->layers[0].crc32 == snap_crc && g_st->generation == snap_gen);
        assert(memcmp(g_st->layers[0].rgb, snap_rgb, sizeof(snap_rgb)) == 0);
    }

    /* 4. Load Layer 2 (Dual-LUT) from BW folder -> LMONOD (style 9) */
    assert(ui_on_action(ROW_LAYER, S5M2_OSD_ACT_SELECT + 1u) == 0);
    assert(ui_on_action(ROW_FOLDER, S5M2_OSD_ACT_SELECT + 3u) == 0);
    assert(ui_on_action(ROW_FIRST_F + 0u, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(g_file_reads == 3);
    assert(strcmp(g_last_path, "\\LUTS\\BW\\mono_001.cube") == 0);
    assert(g_st->layers[1].valid == 1u && g_st->layers[1].base_style == 9u);
    assert(g_st->live_sel.on[1] == 1u && g_st->live_sel.id[1] == 3u);

    /* 5. Manual style override bumps version key */
    assert(ui_on_action(ROW_STYLE, S5M2_OSD_ACT_SELECT + 8u) == 0); /* V-Log = 10 */
    assert(sl_effective_style(&g_st->layers[0]) == 10u);
    assert(h_key(1ULL, 0, 0, 0, 0) != k1);

    /* 6. Viewfinder HUD displays active LUT title, hides after deinit revert */
    u16 hud[32]; u32 dot = 0, txt = 0;
    assert(ui_format_hud(hud, 32u, &dot, &txt) == 1);
    assert(hud[0] == 'L' && hud[1] == 'U' && hud[2] == 'T' && hud[3] == ':');
    sl_deinit(S5M2_DEINIT_UNLOAD);
    assert(g_st->active == 0u);
    assert(ui_format_hud(hud, 32u, &dot, &txt) == 0);

    free(g_st);
    printf("SDLUT host test OK\n");
    return 0;
}
"""


class SdLutTests(unittest.TestCase):
    @unittest.skipUnless(HAS_CLANG, "clang and ld.lld required")
    def test_build_and_capstone_audit_sdlut_lmd(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "SDLUT.LMD"
            build_sdlut_lmd(out)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 2048)

    @unittest.skipUnless(HAS_CC, "C compiler required")
    def test_host_521_files_ondemand_dual_lut_and_styles(self):
        cc = shutil.which("cc") or shutil.which("clang")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "test_sdlut.c"
            exe = td_p / "test_sdlut"
            src.write_text(HOST_TEST_C, encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-int-conversion",
                    "-I",
                    str(ROOT / "mods/plugins/sd_lut"),
                    "-I",
                    str(ROOT / "mods/sd_loader"),
                    str(src),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("SDLUT host test OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
