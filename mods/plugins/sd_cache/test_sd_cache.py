#!/usr/bin/env python3
"""Host functional, negative, end-to-end Core lifecycle, and build-audit test suite for SDCACHE.LMD."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from mods.plugins.sd_cache.build_plugin import build_sdcache_lmd  # noqa: E402

HAS_CC = bool(shutil.which("cc") or shutil.which("clang"))
HAS_CLANG = bool(shutil.which("clang") and shutil.which("ld.lld"))

HOST_TEST_C = r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define SDCACHE_HOST 1
#include "sd_cache.c"

/* Virtual backing SD filesystem (dual-volume aware: vol + path) */
#define MAX_VFILES 16
struct vfile {
    int used;
    int deleted;
    u64 vol;
    char path[64];
    u8 data[128 * 1024];
    u32 size;
    u32 write_calls;
};
static struct vfile g_vfiles[MAX_VFILES];
static int g_inject_write_fail = 0;

struct vhandle {
    int open;
    int vf_idx;
    u32 pos;
};
static struct vhandle g_vh[16];

static int find_vfile(u64 vol, const char *path) {
    for (int i = 0; i < MAX_VFILES; i++)
        if (g_vfiles[i].used && !g_vfiles[i].deleted &&
            g_vfiles[i].vol == vol && sdc_path_eq(g_vfiles[i].path, path))
            return i;
    return -1;
}

static u64 mock_open(u64 vol, u64 *fh, const char *path, u32 mode, u32 flag, void *opt) {
    (void)flag; (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int idx = find_vfile(vol, path);
    if (mode & 1u) {
        if (idx < 0) {
            for (int i = 0; i < MAX_VFILES; i++) {
                if (!g_vfiles[i].used || g_vfiles[i].deleted) {
                    idx = i;
                    memset(&g_vfiles[i], 0, sizeof(g_vfiles[i]));
                    g_vfiles[i].used = 1;
                    g_vfiles[i].vol = vol;
                    strncpy(g_vfiles[i].path, path, sizeof(g_vfiles[i].path) - 1);
                    break;
                }
            }
        } else {
            g_vfiles[idx].size = 0;
            g_vfiles[idx].write_calls = 0;
        }
    }
    if (idx < 0) return 0xA402ULL;
    for (int h = 0; h < 16; h++) {
        if (!g_vh[h].open) {
            g_vh[h].open = 1;
            g_vh[h].vf_idx = idx;
            g_vh[h].pos = 0;
            *fh = 0x100ULL + (u64)h;
            return 0ULL;
        }
    }
    return 0xA403ULL;
}

static u64 mock_write(u64 fh, const void *buf, u32 len, u32 *wrote, u32 flag, void *opt) {
    (void)flag; (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    if (g_inject_write_fail) {
        if (wrote) *wrote = 0u;
        return 0xA401ULL;
    }
    int h = (int)(fh - 0x100ULL);
    assert(h >= 0 && h < 16 && g_vh[h].open);
    struct vfile *vf = &g_vfiles[g_vh[h].vf_idx];
    assert(g_vh[h].pos + len <= sizeof(vf->data));
    memcpy(vf->data + g_vh[h].pos, buf, len);
    g_vh[h].pos += len;
    if (g_vh[h].pos > vf->size) vf->size = g_vh[h].pos;
    vf->write_calls++;
    if (wrote) *wrote = len;
    return 0ULL;
}

static u64 mock_read(u64 fh, void *buf, u32 len, u32 *got, u32 flag, void *opt) {
    (void)flag; (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int h = (int)(fh - 0x100ULL);
    assert(h >= 0 && h < 16 && g_vh[h].open);
    struct vfile *vf = &g_vfiles[g_vh[h].vf_idx];
    u32 avail = (g_vh[h].pos < vf->size) ? (vf->size - g_vh[h].pos) : 0u;
    u32 n = (len < avail) ? len : avail;
    memcpy(buf, vf->data + g_vh[h].pos, n);
    g_vh[h].pos += n;
    if (got) *got = n;
    return 0ULL;
}

static u64 mock_seek(u64 fh, i64 off, u32 whence, u32 flag, void *opt) {
    (void)flag; (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int h = (int)(fh - 0x100ULL);
    assert(h >= 0 && h < 16 && g_vh[h].open);
    struct vfile *vf = &g_vfiles[g_vh[h].vf_idx];
    i64 base = (whence == 0u) ? 0 : (whence == 1u) ? (i64)g_vh[h].pos : (i64)vf->size;
    i64 np = base + off;
    if (np < 0) np = 0;
    g_vh[h].pos = (u32)np;
    return 0ULL;
}

static u64 mock_getpos(u64 fh, u64 *pos, void *opt) {
    (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int h = (int)(fh - 0x100ULL);
    assert(h >= 0 && h < 16 && g_vh[h].open);
    *pos = g_vh[h].pos;
    return 0ULL;
}

static u64 mock_getsize(u64 fh, u64 *sz) {
    assert(g_sdc_host_lock_depth == 0u);
    int h = (int)(fh - 0x100ULL);
    assert(h >= 0 && h < 16 && g_vh[h].open);
    *sz = g_vfiles[g_vh[h].vf_idx].size;
    return 0ULL;
}

static u64 mock_close(u64 fh, void *opt) {
    (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int h = (int)(fh - 0x100ULL);
    assert(h >= 0 && h < 16 && g_vh[h].open);
    g_vh[h].open = 0;
    return 0ULL;
}

static u64 mock_delete(u64 vol, const char *path, void *opt) {
    (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int idx = find_vfile(vol, path);
    if (idx < 0) return 0xA402ULL;
    g_vfiles[idx].deleted = 1;
    return 0ULL;
}

static u64 mock_rename(u64 vol, const char *oldp, const char *newp, void *opt) {
    (void)opt;
    assert(g_sdc_host_lock_depth == 0u);
    int idx = find_vfile(vol, oldp);
    if (idx < 0) return 0xA402ULL;
    strncpy(g_vfiles[idx].path, newp, sizeof(g_vfiles[idx].path) - 1);
    return 0ULL;
}

static u64 mock_scan(u64 a, u64 b, u64 c, u64 d) {
    (void)a; (void)b; (void)c; (void)d;
    return 0ULL;
}

static int g_slab_allocs = 0;
static int g_slab_frees = 0;
static u32 g_last_owner = 99u;
static u8 g_fake_pool[256 * 1024];

static int mock_slab_alloc(u32 owner, u64 size, u64 *out_va, u64 *out_id) {
    (void)size;
    assert(g_sdc_host_lock_depth == 0u);
    g_slab_allocs++;
    g_last_owner = owner;
    *out_va = (u64)(uintptr_t)g_fake_pool;
    *out_id = 0x55AA0001ULL;
    return 0;
}
static int mock_slab_free(u32 owner, u64 id) {
    assert(g_sdc_host_lock_depth == 0u);
    assert(id == 0x55AA0001ULL && owner == g_last_owner);
    g_slab_frees++;
    return 0;
}
static int mock_kv_set(const char *ns, const char *k, u32 v) { (void)ns; (void)k; (void)v; return 0; }
static int mock_kv_flush(void) { return 0; }

static struct sdc_state *g_yield_sc = NULL;
static u32 g_yield_calls = 0u;
static u32 g_yield_clear_after = 0xFFFFFFFFu;

static void mock_busy_yield(u32 spin) {
    (void)spin;
    assert(g_sdc_host_lock_depth == 0u);
    g_yield_calls++;
    if (g_yield_sc && g_yield_calls >= g_yield_clear_after)
        g_yield_sc->flush_io_busy = 0u;
}

static void init_compact_pool(struct sdc_state *sc, u32 blocks, u32 blk_sz, u32 stage_sz) {
    memset(sc, 0, sizeof(*sc));
    sc->owner_slot = 3u;
    sc->flushing_idx = SDC_MAX_SLOTS;
    for (u32 i = 0; i < SDC_MAX_SLOTS; i++) {
        sc->slots[i].head_blk = SDC_BLOCK_NONE;
        sc->slots[i].tail_blk = SDC_BLOCK_NONE;
    }
    sc->pool_base = g_fake_pool;
    sc->stage_buf = g_fake_pool;
    sc->stage_cap = stage_sz;
    sc->spill_buf = g_fake_pool + stage_sz;
    sc->spill_cap = stage_sz;
    sc->blk_base = g_fake_pool + stage_sz * 2u;
    sc->blk_size = blk_sz;
    sc->blk_total = blocks;
    sc->chunk_opt = 1u;
    sc->hooks_ok = 1u;
    sc->mode = MODE_64MB;
    sc->enabled = 1u;
    pool_reset_locked(sc);
}

static int mock_verify_fail(u32 comp_id, const struct s5m2_insn_fp *fps, u32 count) {
    (void)comp_id; (void)fps;
    assert(count == 10u);
    return -101;
}
static int mock_verify_ok(u32 comp_id, const struct s5m2_insn_fp *fps, u32 count) {
    (void)comp_id; (void)fps;
    assert(count == 10u);
    return 0;
}
static int mock_hook_inline_ok(u64 target_va, void *handler, u32 *out_h, void **out_next) {
    (void)target_va; (void)handler;
    if (out_h) *out_h = 1u;
    if (out_next) *out_next = (void *)0;
    return 0;
}
static int mock_hook_bl_ok(u64 target_va, void *handler, u32 *out_h, void **out_next) {
    (void)target_va; (void)handler;
    if (out_h) *out_h = 2u;
    if (out_next) *out_next = (void *)mock_scan;
    return 0;
}
static s5m2_deinit_ex_fn g_registered_deinit_ex = NULL;
static int mock_reg_deinit_ex(s5m2_deinit_ex_fn fn) { g_registered_deinit_ex = fn; return 0; }
static void *calloc_host_wrap(u64 sz, u32 flags) { (void)flags; return calloc(1u, (size_t)sz); }
static int free_host_wrap(void *p) { free(p); return 0; }
static int mock_kv_get_mode64(const char *ns, const char *k, u32 *v) {
    (void)ns;
    if (strcmp(k, "mode") == 0) { *v = MODE_64MB; return 0; }
    if (strcmp(k, "chunk") == 0) { *v = 1u; return 0; }
    return -1;
}
static void mock_log_line(const char *m) { (void)m; }

int main(void) {
    static struct sdc_state sc;
    static struct s5m2_core_api api;
    memset(&api, 0, sizeof(api));
    api.magic = S5M2_CORE_API_MAGIC;
    api.api_ver = 12u;
    api.smu_slab_alloc = mock_slab_alloc;
    api.smu_slab_free = mock_slab_free;
    api.kv_set_u32_ns = mock_kv_set;
    api.kv_flush = mock_kv_flush;
    api.verify_fingerprints = mock_verify_fail;
    g_api = &api;
    g_sc = &sc;
    g_sdc_host_busy_yield = mock_busy_yield;
    g_yield_sc = &sc;

    /* 0. Fail-closed on fingerprint mismatch */
    assert(sdc_install_hooks() == -101);

    next_open = (void *)mock_open;
    next_close = (void *)mock_close;
    next_read = (void *)mock_read;
    next_write = (void *)mock_write;
    next_seek = (void *)mock_seek;
    next_getpos = (void *)mock_getpos;
    next_rename = (void *)mock_rename;
    next_delete = (void *)mock_delete;
    next_getsize = (void *)mock_getsize;
    next_scan = (void *)mock_scan;

    /* 1. Strict path filter checks */
    assert(sdc_is_dcim_photo("\\DCIM\\100_PANA\\P1000001.RW2") == 1);
    assert(sdc_is_dcim_photo("A:\\dcim\\101_pana\\p1000002.jpg") == 1);
    assert(sdc_is_dcim_photo("\\DCIM\\100_PANA\\P1000003.MOV") == 0);
    assert(sdc_is_dcim_photo("\\DCIM\\100_PANA\\P1000004.MP4") == 0);
    assert(sdc_is_dcim_photo("\\LUMIX\\UD_A.BIN") == 0);
    assert(sdc_is_dcim_photo("\\PRIVATE\\PANA_GRP\\CONTENTS.B00") == 0);

    /* 2. Burst write coalescing + seek patch + synchronous write-through on close
     *    + Read-After-Write + P0-1 reader pinning across OFF / mode-switch / unload */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    sc.slab_id = 0x55AA0001ULL;
    g_last_owner = 3u;
    u8 expected[32768];
    for (u32 i = 0; i < sizeof(expected); i++) expected[i] = (u8)((i * 37u + 11u) & 0xFFu);

    u64 fh = 0ULL;
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000001.RW2", 1u, 1u, NULL) == 0ULL);
    assert(sdc_owns_wr(fh, NULL) == 1);
    for (u32 off = 0; off < sizeof(expected); off += 1024u) {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected + off, 1024u, &w, 0u, NULL) == 0ULL && w == 1024u);
    }
    expected[16] = 0xDE; expected[17] = 0xAD; expected[18] = 0xBE; expected[19] = 0xEF;
    assert(hook_dfs_seek(fh, 16, 0u, 0u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected + 16, 4u, &w, 0u, NULL) == 0ULL && w == 4u);
    }
    /* While open for write, not yet on backing SD */
    assert(find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000001.RW2") == -1);
    /* Synchronous coalesced flush happens BEFORE DFS_Close returns 0 */
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    assert(sc.photos_buffered == 1u && sc.photos_flushed == 1u && sc.bytes_flushed == sizeof(expected));
    int vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000001.RW2");
    assert(vidx >= 0 && g_vfiles[vidx].size == sizeof(expected));
    assert(g_vfiles[vidx].write_calls == 2u);
    assert(memcmp(g_vfiles[vidx].data, expected, sizeof(expected)) == 0);

    u16 hud[32]; u32 dot = 0, txt = 0;
    assert(osd_format_hud(hud, 32u, &dot, &txt) == 0); /* Idle HUD hidden after close */

    /* Read-After-Write RAM hit on retained SLOT_FLUSHED */
    u64 rfh = 0ULL;
    assert(hook_dfs_open(1ULL, &rfh, "\\DCIM\\100_PANA\\P1000001.RW2", 0u, 2u, NULL) == 0ULL);
    assert(sdc_owns_rd(rfh, NULL) == 1 && sc.ram_read_hits == 1u);
    u64 rsz = 0ULL;
    assert(hook_dfs_getsize(rfh, &rsz) == 0ULL && rsz == sizeof(expected));
    assert(sc.blk_used == 8u);

    /* P0-1: Already flushed to SD, but playback reader rfh is STILL open ->
     * MUST refuse MODE_OFF, MUST refuse mode switch (MODE_128MB), MUST refuse UNLOAD! */
    assert(sdc_apply_mode(MODE_OFF) < 0);
    assert(g_slab_frees == 0 && sc.slab_id == 0x55AA0001ULL && sc.blk_used == 8u);
    assert(sc.pool_base != NULL && sc.blk_base != NULL && sc.mode == MODE_64MB && sc.enabled == 1u);

    assert(sdc_apply_mode(MODE_128MB) < 0);
    assert(g_slab_frees == 0 && g_slab_allocs == 0 && sc.slab_id == 0x55AA0001ULL && sc.blk_used == 8u);
    assert(sc.pool_base != NULL && sc.blk_base != NULL && sc.mode == MODE_64MB && sc.enabled == 1u);

    assert(sdc_deinit_ex(S5M2_DEINIT_UNLOAD) < 0);
    assert(g_slab_frees == 0 && sc.slab_id == 0x55AA0001ULL && sc.stopping == 0u);

    /* Seek and read exact bytes while reader stayed pinned */
    {
        u8 patch_check[4];
        u32 got = 0u;
        assert(hook_dfs_seek(rfh, 16, 0u, 0u, NULL) == 0ULL);
        assert(hook_dfs_read(rfh, patch_check, 4u, &got, 0u, NULL) == 0ULL && got == 4u);
        assert(memcmp(patch_check, expected + 16, 4u) == 0);
        assert(hook_dfs_seek(rfh, 0, 0u, 0u, NULL) == 0ULL);
        u8 rbuf[32768];
        assert(hook_dfs_read(rfh, rbuf, sizeof(rbuf), &got, 0u, NULL) == 0ULL && got == sizeof(expected));
        assert(memcmp(rbuf, expected, sizeof(expected)) == 0);
    }
    /* Close reader -> blocks unpin -> retry mode switch & OFF succeed */
    assert(hook_dfs_close(rfh, NULL) == 0ULL);
    assert(sc.blk_used == 0u);
    assert(sdc_apply_mode(MODE_128MB) == 0);
    assert(g_slab_frees == 1 && g_slab_allocs == 1 && sc.mode == MODE_128MB && sc.enabled == 1u);
    assert(sdc_apply_mode(MODE_OFF) == 0);
    assert(g_slab_frees == 2 && sc.slab_id == 0ULL && sc.pool_base == NULL && sc.blk_base == NULL);

    /* 3. LRU eviction of clean SLOT_FLUSHED + Seamless Spill-to-SD when active write exceeds RAM pool */
    init_compact_pool(&sc, 3u, 4096u, 8192u); /* only 12 KiB RAM pool */
    assert(sc.spill_buf >= sc.stage_buf + sc.stage_cap);
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000007.JPG", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 8192u, &w, 0u, NULL) == 0ULL && w == 8192u);
        assert(hook_dfs_close(fh, NULL) == 0ULL);
    }
    assert(sc.blk_used == 2u); /* retained as Read-After-Write cache */
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000008.JPG", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        /* Writing 8192 bytes evicts P1000007 clean cache instead of spilling! */
        assert(hook_dfs_write(fh, expected + 4096u, 8192u, &w, 0u, NULL) == 0ULL && w == 8192u);
        assert(hook_dfs_close(fh, NULL) == 0ULL);
    }
    assert(sc.photos_spilled == 0u);
    vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000007.JPG");
    assert(vidx >= 0 && g_vfiles[vidx].size == 8192u && memcmp(g_vfiles[vidx].data, expected, 8192u) == 0);
    vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000008.JPG");
    assert(vidx >= 0 && g_vfiles[vidx].size == 8192u && memcmp(g_vfiles[vidx].data, expected + 4096u, 8192u) == 0);

    /* Single photo larger than 12 KiB pool spills seamlessly */
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000009.JPG", 1u, 1u, NULL) == 0ULL);
    for (u32 off = 0; off < 20480u; off += 4096u) {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected + off, 4096u, &w, 0u, NULL) == 0ULL && w == 4096u);
    }
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    assert(sc.photos_spilled == 1u && sc.blk_used == 0u);
    vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000009.JPG");
    assert(vidx >= 0 && g_vfiles[vidx].size == 20480u);
    assert(memcmp(g_vfiles[vidx].data, expected, 20480u) == 0);

    /* 4. Strong consistency on DFS_Delete & DFS_Rename (evicts Read-After-Write cache) */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000010.JPG", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 4096u, &w, 0u, NULL) == 0ULL);
    }
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    assert(sc.blk_used == 1u);
    assert(hook_dfs_delete(1ULL, "\\DCIM\\100_PANA\\P1000010.JPG", NULL) == 0ULL);
    assert(find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000010.JPG") == -1);
    assert(sc.blk_used == 0u);
    {
        u64 missing_fh = 0ULL;
        assert(hook_dfs_open(1ULL, &missing_fh, "\\DCIM\\100_PANA\\P1000010.JPG", 0u, 2u, NULL) == 0xA402ULL);
    }
    /* Rename invalidates old RAM cache entry */
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000011.JPG", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 4096u, &w, 0u, NULL) == 0ULL);
    }
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    assert(hook_dfs_rename(1ULL, "\\DCIM\\100_PANA\\P1000011.JPG", "\\DCIM\\100_PANA\\P1000012.JPG", NULL) == 0ULL);
    assert(sc.blk_used == 0u);
    {
        u64 missing_fh = 0ULL;
        assert(hook_dfs_open(1ULL, &missing_fh, "\\DCIM\\100_PANA\\P1000011.JPG", 0u, 2u, NULL) == 0xA402ULL);
    }

    /* 5. Video file bypasses cache completely */
    u64 mfh = 0ULL;
    assert(hook_dfs_open(1ULL, &mfh, "\\DCIM\\100_PANA\\P1000099.MOV", 1u, 1u, NULL) == 0ULL);
    assert(sdc_owns_wr(mfh, NULL) == 0);
    assert(hook_dfs_close(mfh, NULL) == 0ULL);

    /* 6. P0-3 Fault Injection: IDLE vs BUSY vs ERR, bounded wait without holding lock,
     *    busy-then-recover, persistent busy timeout & exact file content check */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    assert(sdc_flush_step_ex(NULL) == SDC_FLUSH_IDLE);

    /* 6a. Busy-then-recover during hook_dfs_close */
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000020.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 16384u, &w, 0u, NULL) == 0ULL);
    }
    sc.flush_io_busy = 1u;
    assert(sdc_flush_step_ex(NULL) == SDC_FLUSH_BUSY);
    g_yield_calls = 0u;
    g_yield_clear_after = 3u;
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    assert(g_yield_calls == 3u && sc.flush_io_busy == 0u && sc.photos_flushed == 1u);
    vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000020.RW2");
    assert(vidx >= 0 && g_vfiles[vidx].size == 16384u && memcmp(g_vfiles[vidx].data, expected, 16384u) == 0);

    /* 6b. Busy-then-recover during sdc_deinit_ex(PRE_FLUSH) on queued slot */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000025.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected + 4096u, 16384u, &w, 0u, NULL) == 0ULL);
    }
    /* Simulate a queued slot entering PRE_FLUSH while another I/O temporarily holds stage_buf */
    sc.slots[0].state = SLOT_QUEUED;
    sc.flush_io_busy = 1u;
    assert(sdc_flush_step_ex(NULL) == SDC_FLUSH_BUSY);
    g_yield_calls = 0u;
    g_yield_clear_after = 4u;
    assert(sdc_deinit_ex(S5M2_DEINIT_PRE_FLUSH) == 0);
    assert(g_yield_calls == 4u && sdc_pending_count() == 0u && sc.photos_flushed == 1u);
    vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000025.RW2");
    assert(vidx >= 0 && g_vfiles[vidx].size == 16384u && memcmp(g_vfiles[vidx].data, expected + 4096u, 16384u) == 0);

    /* 6c. Persistent busy MUST terminate boundedly, never deadlock, and propagate timeout error */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000026.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 16384u, &w, 0u, NULL) == 0ULL);
    }
    sc.slots[0].state = SLOT_QUEUED;
    sc.flush_io_busy = 1u;
    g_yield_calls = 0u;
    g_yield_clear_after = 0xFFFFFFFFu; /* stays busy forever */
    assert(sdc_deinit_ex(S5M2_DEINIT_PRE_FLUSH) == SDC_FLUSH_TIMEOUT);
    assert(g_yield_calls == SDC_FLUSH_BUSY_MAX_SPINS && g_sdc_host_lock_depth == 0u);
    assert(sdc_pending_count() == 1u && sc.photos_flushed == 0u && sc.flush_errors == 1u);
    assert(osd_on_action(2u, S5M2_OSD_ACT_TOGGLE) == -1);
    /* Also verify hook_dfs_close propagates timeout and falls back to sync write-through */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000027.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 8192u, &w, 0u, NULL) == 0ULL);
    }
    sc.flush_io_busy = 1u;
    g_yield_calls = 0u;
    assert(hook_dfs_close(fh, NULL) == 0xA403ULL);
    assert(g_yield_calls == SDC_FLUSH_BUSY_MAX_SPINS && sc.enabled == 0u && sc.fallback_active == 1u);
    assert(sc.blk_used == 0u && find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000027.RW2") == -1);

    /* 7. P0-2 Fault Injection: Unsafe async close-ack disabled; SD write failure returns error
     *    directly from DFS_Close, falls back to direct sync write-through, and recovers cleanly */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000021.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 16384u, &w, 0u, NULL) == 0ULL);
    }
    g_inject_write_fail = 1;
    assert(hook_dfs_close(fh, NULL) == 0xA401ULL); /* NO false 0 ack! */
    assert(sc.flush_errors == 1u && sc.photos_flushed == 0u && sc.blk_used == 0u);
    assert(sc.enabled == 0u && sc.fallback_active == 1u);
    assert(osd_format_hud(hud, 32u, &dot, &txt) == 1 && hud[0] == 'S' && hud[3] == 'E');

    /* Subsequent writes while disabled bypass cache (sync pass-through) and fail immediately */
    {
        u64 pfh = 0ULL; u32 w = 0u;
        assert(hook_dfs_open(1ULL, &pfh, "\\DCIM\\100_PANA\\P1000022.RW2", 1u, 1u, NULL) == 0ULL);
        assert(sdc_owns_wr(pfh, NULL) == 0);
        assert(hook_dfs_write(pfh, expected, 4096u, &w, 0u, NULL) == 0xA401ULL);
        assert(hook_dfs_close(pfh, NULL) == 0ULL);
    }
    /* Recover SD -> direct sync write-through works immediately; OSD action re-enables cache */
    g_inject_write_fail = 0;
    {
        u64 pfh = 0ULL; u32 w = 0u;
        assert(hook_dfs_open(1ULL, &pfh, "\\DCIM\\100_PANA\\P1000022.RW2", 1u, 1u, NULL) == 0ULL);
        assert(hook_dfs_write(pfh, expected, 4096u, &w, 0u, NULL) == 0ULL && w == 4096u);
        assert(hook_dfs_close(pfh, NULL) == 0ULL);
        vidx = find_vfile(1ULL, "\\DCIM\\100_PANA\\P1000022.RW2");
        assert(vidx >= 0 && g_vfiles[vidx].size == 4096u && memcmp(g_vfiles[vidx].data, expected, 4096u) == 0);
    }
    assert(osd_on_action(2u, S5M2_OSD_ACT_TOGGLE) == 0);
    assert(sc.enabled == 1u && sc.fallback_active == 0u && osd_format_hud(hud, 32u, &dot, &txt) == 0);

    /* Persistent error across PRE_FLUSH -> POWER_OFF MUST report error and still free slab cleanly */
    sc.slab_id = 0x55AA0001ULL;
    g_last_owner = 3u;
    g_slab_frees = 0;
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000023.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 16384u, &w, 0u, NULL) == 0ULL);
    }
    sc.slots[0].state = SLOT_QUEUED; /* simulate queued slot before PRE_FLUSH */
    g_inject_write_fail = 1;
    assert(sdc_deinit_ex(S5M2_DEINIT_PRE_FLUSH) == SDC_FLUSH_ERR);
    assert(sc.slots[0].state == SLOT_ERROR && sc.blk_used == 4u);
    assert(sdc_deinit_ex(S5M2_DEINIT_POWER_OFF) == -1);
    assert(sc.stopping == 1u && sc.blk_used == 0u && sc.slab_id == 0ULL && g_slab_frees == 1);
    g_inject_write_fail = 0;

    /* 8. Dual-card identical path MUST NOT cross-read */
    init_compact_pool(&sc, 16u, 4096u, 16384u);
    u8 vol2_bytes[4096];
    memset(vol2_bytes, 0x5Cu, sizeof(vol2_bytes));
    {
        u64 v2fh = 0ULL; u32 w = 0u;
        assert(mock_open(2ULL, &v2fh, "\\DCIM\\100_PANA\\P1000030.RW2", 1u, 1u, NULL) == 0ULL);
        assert(mock_write(v2fh, vol2_bytes, sizeof(vol2_bytes), &w, 0u, NULL) == 0ULL);
        assert(mock_close(v2fh, NULL) == 0ULL);
    }
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\P1000030.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, 4096u, &w, 0u, NULL) == 0ULL);
    }
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    {
        u64 r2 = 0ULL; u8 out2[4096]; u32 got2 = 0u;
        assert(hook_dfs_open(2ULL, &r2, "\\DCIM\\100_PANA\\P1000030.RW2", 0u, 2u, NULL) == 0ULL);
        assert(sdc_owns_rd(r2, NULL) == 0);
        assert(hook_dfs_read(r2, out2, sizeof(out2), &got2, 0u, NULL) == 0ULL && got2 == sizeof(out2));
        assert(memcmp(out2, vol2_bytes, sizeof(out2)) == 0);
        assert(hook_dfs_close(r2, NULL) == 0ULL);
    }

    /* 9. ABI v12 slab lifecycle via sdc_init_with_api & explicit owner_slot tracking */
    memset(&sc, 0, sizeof(sc));
    g_slab_allocs = 0;
    g_slab_frees = 0;
    api.owner_slot = 3u;
    api.heap_alloc = (void *(*)(u64, u32))calloc_host_wrap;
    api.heap_free = (int (*)(void *))free_host_wrap;
    api.verify_fingerprints = mock_verify_ok;
    api.hook_inline = mock_hook_inline_ok;
    api.hook_bl = mock_hook_bl_ok;
    api.register_deinit_ex = mock_reg_deinit_ex;
    api.kv_get_u32_ns = mock_kv_get_mode64;
    api.log_line = mock_log_line;
    assert(sdc_init_with_api(&api) == 0);
    assert(g_slab_allocs == 1 && g_last_owner == 3u && g_sc->enabled == 1u && g_sc->mode == MODE_64MB);
    assert(g_registered_deinit_ex == sdc_deinit_ex);
    assert(sdc_deinit_ex(S5M2_DEINIT_UNLOAD) == 0);
    assert(g_slab_frees == 1 && g_sc->enabled == 0u && g_sc->slab_id == 0ULL);
    api.heap_free(g_sc);
    g_sc = NULL;

    printf("SDCache host test OK\n");
    return 0;
}
"""


HOST_E2E_CORE_TEST_C = r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define S5M2_CORE_HOST_TEST 1
#define S5M2_UI_HOST_TEST 1
#define SDCACHE_HOST 1

#include "core_api.h"
#include "s5m2_code_arena.h"
#include "s5m2_hook.h"
#include "s5m2_heap.h"
#include "s5m2_ui_state.h"

/* Host backing state for real core_main.c */
static struct s5m2_core_ledger g_host_ledger;
static struct s5m2_heap_state g_host_heap;
static struct s5m2_core_rt g_host_rt;
static struct s5m2_hook_state g_host_hook;
static struct s5m2_ui_state g_host_ui;
static u32 host_stage1_state[0x140 / 4];
static u32 host_tramp_removed = 0u;

static u8 g_code_page[4096] __attribute__((aligned(4096)));
static u8 g_cave_page[4096] __attribute__((aligned(4096)));
static u8 g_tramp_pool[S5M2_HOOK_TRAMP_SIZE] __attribute__((aligned(4096)));

#define FAKE_HEAP_PA 0x430000000ULL
static u8 g_heap_dram[S5M2_HEAP_SLAB_SIZE] __attribute__((aligned(64)));
static u8 g_sdc_dram[256 * 1024] __attribute__((aligned(64)));
static u64 g_heap_smu_id = 0ULL;
static u64 g_sdc_smu_id = 0ULL;
static u32 g_smu_live_slabs = 0u;
static u32 g_core_lock_depth = 0u;

static int host_core_guarded_target(u64 va, u32 len) {
    u64 lo = (u64)(uintptr_t)g_code_page;
    return va >= lo && (va + len) <= lo + sizeof(g_code_page);
}
static int host_smu_is_ready(void) { return 1; }
static u64 host_smu_alloc(u32 size, u32 attr, u32 loc) {
    (void)attr; (void)loc;
    assert(g_core_lock_depth == 0u);
    if (size == S5M2_HEAP_SLAB_SIZE) {
        g_heap_smu_id = 0x22000001ULL;
        g_smu_live_slabs++;
        return g_heap_smu_id;
    }
    g_sdc_smu_id = 0x33000001ULL;
    g_smu_live_slabs++;
    return g_sdc_smu_id;
}
static i64 host_smu_release(u64 id) {
    assert(g_core_lock_depth == 0u);
    if (id == g_heap_smu_id && id != 0ULL) {
        g_heap_smu_id = 0ULL;
        g_smu_live_slabs--;
        return 0;
    }
    if (id == g_sdc_smu_id && id != 0ULL) {
        g_sdc_smu_id = 0ULL;
        g_smu_live_slabs--;
        return 0;
    }
    return -1;
}
static u32 host_smu_is_valid(u64 id) {
    return (id != 0ULL && (id == g_heap_smu_id || id == g_sdc_smu_id)) ? 1u : 0u;
}
static u64 host_smu_get_pa(u64 id) {
    if (id == g_heap_smu_id) return FAKE_HEAP_PA;
    if (id == g_sdc_smu_id) return FAKE_HEAP_PA + 0x10000000ULL;
    return 0ULL;
}
static u64 host_smu_get_size(u64 id) {
    if (id == g_heap_smu_id) return S5M2_HEAP_SLAB_SIZE;
    if (id == g_sdc_smu_id) return 256ULL * 1024ULL * 1024ULL;
    return 0ULL;
}
static u64 host_smu_pa_to_cached_va(u64 pa, u32 warn) {
    (void)warn;
    if (pa == FAKE_HEAP_PA) return (u64)(uintptr_t)g_heap_dram;
    return (u64)(uintptr_t)g_sdc_dram;
}
static int host_smu_validate_va_pa(u64 va, u64 pa, u64 size) {
    (void)size;
    if (pa == FAKE_HEAP_PA) return va == (u64)(uintptr_t)g_heap_dram;
    return va == (u64)(uintptr_t)g_sdc_dram;
}
static u32 host_smu_lock(void) { g_core_lock_depth++; return 0x77u; }
static void host_smu_unlock(u32 tok) { assert(tok == 0x77u && g_core_lock_depth > 0u); g_core_lock_depth--; }
static int host_get_component_range(u32 comp_id, u64 *out_base, u32 *out_size) {
    (void)comp_id;
    *out_base = (u64)(uintptr_t)g_code_page;
    *out_size = sizeof(g_code_page);
    return 0;
}
static int host_verify_fingerprints(struct s5m2_hook_state *hk, u32 comp_id,
                                    const struct s5m2_insn_fp *fps, u32 count) {
    (void)hk; (void)comp_id; (void)fps;
    assert(count == 10u);
    return 0;
}

#include "core_main.c"

/* Hook site wrappers redirecting to real DFS stubs */
static int g_e2e_write_fail = 0;
struct e2e_file { int used; char path[64]; u8 data[64 * 1024]; u32 size; };
static struct e2e_file g_e2e_files[4];
struct e2e_handle { int open; int fidx; u32 pos; };
static struct e2e_handle g_e2e_h[8];

static int e2e_find(const char *path) {
    for (int i = 0; i < 4; i++)
        if (g_e2e_files[i].used && strcasecmp(g_e2e_files[i].path, path) == 0)
            return i;
    return -1;
}
static u64 e2e_open(u64 vol, u64 *fh, const char *path, u32 mode, u32 flag, void *opt) {
    (void)vol; (void)flag; (void)opt;
    int idx = e2e_find(path);
    if (mode & 1u) {
        if (idx < 0) {
            for (int i = 0; i < 4; i++) {
                if (!g_e2e_files[i].used) {
                    idx = i;
                    memset(&g_e2e_files[i], 0, sizeof(g_e2e_files[i]));
                    g_e2e_files[i].used = 1;
                    strncpy(g_e2e_files[i].path, path, sizeof(g_e2e_files[i].path) - 1);
                    break;
                }
            }
        } else {
            g_e2e_files[idx].size = 0u;
        }
    }
    if (idx < 0) return 0xA402ULL;
    for (int h = 0; h < 8; h++) {
        if (!g_e2e_h[h].open) {
            g_e2e_h[h].open = 1;
            g_e2e_h[h].fidx = idx;
            g_e2e_h[h].pos = 0u;
            *fh = 0x200ULL + (u64)h;
            return 0ULL;
        }
    }
    return 0xA403ULL;
}
static u64 e2e_write(u64 fh, const void *buf, u32 len, u32 *wrote, u32 flag, void *opt) {
    (void)flag; (void)opt;
    if (g_e2e_write_fail) { if (wrote) *wrote = 0u; return 0xA401ULL; }
    int h = (int)(fh - 0x200ULL);
    assert(h >= 0 && h < 8 && g_e2e_h[h].open);
    struct e2e_file *f = &g_e2e_files[g_e2e_h[h].fidx];
    memcpy(f->data + g_e2e_h[h].pos, buf, len);
    g_e2e_h[h].pos += len;
    if (g_e2e_h[h].pos > f->size) f->size = g_e2e_h[h].pos;
    if (wrote) *wrote = len;
    return 0ULL;
}
static u64 e2e_read(u64 fh, void *buf, u32 len, u32 *got, u32 flag, void *opt) {
    (void)flag; (void)opt;
    int h = (int)(fh - 0x200ULL);
    struct e2e_file *f = &g_e2e_files[g_e2e_h[h].fidx];
    u32 avail = (g_e2e_h[h].pos < f->size) ? (f->size - g_e2e_h[h].pos) : 0u;
    u32 n = (len < avail) ? len : avail;
    memcpy(buf, f->data + g_e2e_h[h].pos, n);
    g_e2e_h[h].pos += n;
    if (got) *got = n;
    return 0ULL;
}
static u64 e2e_seek(u64 fh, i64 off, u32 whence, u32 flag, void *opt) {
    (void)flag; (void)opt;
    int h = (int)(fh - 0x200ULL);
    struct e2e_file *f = &g_e2e_files[g_e2e_h[h].fidx];
    i64 base = (whence == 0u) ? 0 : (whence == 1u) ? (i64)g_e2e_h[h].pos : (i64)f->size;
    i64 np = base + off;
    g_e2e_h[h].pos = (np < 0) ? 0u : (u32)np;
    return 0ULL;
}
static u64 e2e_getpos(u64 fh, u64 *pos, void *opt) { (void)opt; *pos = g_e2e_h[(int)(fh - 0x200ULL)].pos; return 0ULL; }
static u64 e2e_getsize(u64 fh, u64 *sz) { *sz = g_e2e_files[g_e2e_h[(int)(fh - 0x200ULL)].fidx].size; return 0ULL; }
static u64 e2e_close(u64 fh, void *opt) { (void)opt; g_e2e_h[(int)(fh - 0x200ULL)].open = 0; return 0ULL; }
static u64 e2e_delete(u64 vol, const char *p, void *opt) { (void)vol; (void)p; (void)opt; return 0ULL; }
static u64 e2e_rename(u64 vol, const char *o, const char *n, void *opt) { (void)vol; (void)o; (void)n; (void)opt; return 0ULL; }
static u64 e2e_scan(u64 a, u64 b, u64 c, u64 d) { (void)a; (void)b; (void)c; (void)d; return 0ULL; }

static int e2e_hook_inline(u64 target_va, void *handler, u32 *out_handle, void **out_next) {
    /* Map each stock VA onto distinct offsets in g_code_page so real s5m2_hook_install runs! */
    static const u32 offs[9] = { 0x100, 0x120, 0x140, 0x160, 0x180, 0x1A0, 0x1C0, 0x1E0, 0x200 };
    u32 off = 0x100u;
    if (target_va == 0x11CF325D0ULL) off = offs[0];
    else if (target_va == 0x11CF32750ULL) off = offs[1];
    else if (target_va == 0x11CF32880ULL) off = offs[2];
    else if (target_va == 0x11CF32A40ULL) off = offs[3];
    else if (target_va == 0x11CF32C10ULL) off = offs[4];
    else if (target_va == 0x11CF32D60ULL) off = offs[5];
    else if (target_va == 0x11CF32E80ULL) off = offs[6];
    else if (target_va == 0x11CF32FE0ULL) off = offs[7];
    else off = offs[8];
    int rc = api_hook_inline((u64)(uintptr_t)(g_code_page + off), handler, out_handle, out_next);
    if (target_va == 0x11CF325D0ULL) *out_next = (void *)e2e_open;
    else if (target_va == 0x11CF32750ULL) *out_next = (void *)e2e_close;
    else if (target_va == 0x11CF32880ULL) *out_next = (void *)e2e_read;
    else if (target_va == 0x11CF32A40ULL) *out_next = (void *)e2e_write;
    else if (target_va == 0x11CF32C10ULL) *out_next = (void *)e2e_seek;
    else if (target_va == 0x11CF32D60ULL) *out_next = (void *)e2e_getpos;
    else if (target_va == 0x11CF32E80ULL) *out_next = (void *)e2e_rename;
    else if (target_va == 0x11CF32FE0ULL) *out_next = (void *)e2e_delete;
    else *out_next = (void *)e2e_getsize;
    return rc;
}
static int e2e_hook_bl(u64 bl_va, void *handler, u32 *out_handle, void **out_next) {
    (void)bl_va;
    int rc = api_hook_bl((u64)(uintptr_t)(g_code_page + 0x240u), handler, out_handle, out_next);
    *out_next = (void *)e2e_scan;
    return rc;
}
static int e2e_kv_get(const char *ns, const char *k, u32 *v) {
    (void)ns;
    if (strcmp(k, "mode") == 0) { *v = 1u; return 0; }
    if (strcmp(k, "chunk") == 0) { *v = 1u; return 0; }
    return -1;
}
static int e2e_kv_set(const char *ns, const char *k, u32 v) { (void)ns; (void)k; (void)v; return 0; }
static int e2e_kv_flush(void) { return 0; }
static void e2e_log(const char *msg) { (void)msg; }

#include "sd_cache.c"

static void wr_le32(u8 *p, u32 v) {
    p[0] = (u8)(v & 0xFFu); p[1] = (u8)((v >> 8) & 0xFFu);
    p[2] = (u8)((v >> 16) & 0xFFu); p[3] = (u8)((v >> 24) & 0xFFu);
}

static void setup_core_runtime(void) {
    memset(&g_host_ledger, 0, sizeof(g_host_ledger));
    memset(&g_host_heap, 0, sizeof(g_host_heap));
    memset(&g_host_rt, 0, sizeof(g_host_rt));
    memset(&g_host_hook, 0, sizeof(g_host_hook));
    memset(&g_host_ui, 0, sizeof(g_host_ui));
    memset(host_stage1_state, 0, sizeof(host_stage1_state));
    memset(g_code_page, 0, sizeof(g_code_page));
    memset(g_cave_page, 0, sizeof(g_cave_page));
    memset(g_tramp_pool, 0, sizeof(g_tramp_pool));
    memset(g_e2e_files, 0, sizeof(g_e2e_files));
    memset(g_e2e_h, 0, sizeof(g_e2e_h));
    g_heap_smu_id = 0ULL;
    g_sdc_smu_id = 0ULL;
    g_smu_live_slabs = 0u;
    host_tramp_removed = 0u;
    g_e2e_write_fail = 0;

    s_ledger = &g_host_ledger;
    s_heap = &g_host_heap;
    s_rt = &g_host_rt;
    s_hook = &g_host_hook;
    s_ui = &g_host_ui;

    s_ledger->magic = S5M2_LEDGER_MAGIC;
    s_rt->magic = S5M2_CORE_RT_MAGIC;
    s_rt->ver = S5M2_CORE_RT_VER;
    s5m2_arena_init(&s_rt->arena);
    s_ui->magic = S5M2_UI_MAGIC;
    host_stage1_state[0] = STAGE1_MAGIC_LMOD;
    host_stage1_state[0x08u / 4u] = 1u;

    /* Prepare hookable code_page + cave_page */
    for (u32 off = 0x100u; off <= 0x200u; off += 0x20u)
        wr_le32(g_code_page + off, 0xD10943FFu); /* sub sp, sp, #... (relocatable) */
    wr_le32(g_code_page + 0x240u, 0x94000010u); /* bl +0x40 */
    wr_le32(g_cave_page, S5M2_CAVE_GUARD_INSN);

    k_hook_ops.tramp_pool_va = (u64)(uintptr_t)g_tramp_pool;
    struct s5m2_cave_region reg = {
        .guard_va = (u64)(uintptr_t)g_cave_page,
        .base_va = (u64)(uintptr_t)(g_cave_page + 0x10u),
        .size = 2048u,
        .reserved = 0u,
    };
    s5m2_hook_init_with_caves(s_hook, &k_hook_ops, &reg, 1u);
    (void)s5m2_heap_attach(s_heap, &k_smu_heap_ops);

    s_core_api.hook_inline = e2e_hook_inline;
    s_core_api.hook_bl = e2e_hook_bl;
    s_core_api.kv_get_u32_ns = e2e_kv_get;
    s_core_api.kv_set_u32_ns = e2e_kv_set;
    s_core_api.kv_flush = e2e_kv_flush;
    s_core_api.log_line = e2e_log;
    s_current_owner = 3u;
    s_current_name = "SDCACHE.LMD";
    s_core_api.owner_slot = 3u;
    s_core_api.magic = S5M2_CORE_API_MAGIC;
    s_core_api.api_ver = S5M2_CORE_API_VER;
}

int main(void) {
    u8 expected[8192];
    for (u32 i = 0; i < sizeof(expected); i++) expected[i] = (u8)((i * 29u + 7u) & 0xFFu);

    /* Case 1: End-to-End Unload deferral while playback rfh is open + full cleanup after close */
    setup_core_runtime();
    assert(s5m2_arena_alloc(&s_rt->arena, 3u, 16384u) != 0ULL);
    assert(sdc_init_with_api(&s_core_api) == 0);
    /* Force compact stage/blk geometry inside g_sdc_dram */
    g_sc->stage_buf = g_sdc_dram;
    g_sc->stage_cap = 16384u;
    g_sc->spill_buf = g_sdc_dram + 16384u;
    g_sc->spill_cap = 16384u;
    g_sc->blk_base = g_sdc_dram + 32768u;
    g_sc->blk_size = 4096u;
    g_sc->blk_total = 16u;
    pool_reset_locked(g_sc);

    assert(s_heap->active_blocks == 1u && s_hook->active_nodes == 10u && g_smu_live_slabs == 2u);
    u64 fh = 0ULL, rfh = 0ULL;
    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\E2E00001.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, sizeof(expected), &w, 0u, NULL) == 0ULL);
    }
    assert(hook_dfs_close(fh, NULL) == 0ULL);
    assert(hook_dfs_open(1ULL, &rfh, "\\DCIM\\100_PANA\\E2E00001.RW2", 0u, 2u, NULL) == 0ULL);

    /* Real core_unload_owner MUST defer unload while rfh is open */
    assert(core_unload_owner(3u, S5M2_DEINIT_UNLOAD) < 0);
    assert(s_rt->unload_deferred == 1u && s_rt->deinit[3].active == 1u);
    assert(s_hook->active_nodes == 10u && s_heap->active_blocks == 1u && s_rt->slabs[0].active == 1u);
    assert(g_smu_live_slabs == 2u && s_rt->arena.active_blocks == 1u);

    /* Playback reader can still seek & read exact bytes while unload was deferred */
    {
        u8 rbuf[8192]; u32 got = 0u;
        assert(hook_dfs_seek(rfh, 512, 0u, 0u, NULL) == 0ULL);
        assert(hook_dfs_read(rfh, rbuf, 256u, &got, 0u, NULL) == 0ULL && got == 256u);
        assert(memcmp(rbuf, expected + 512, 256u) == 0);
    }
    assert(hook_dfs_close(rfh, NULL) == 0ULL);
    /* Retry real core_unload_owner -> full cleanup of hooks, heap, SMU slab, arena! */
    assert(core_unload_owner(3u, S5M2_DEINIT_UNLOAD) == 0);
    assert(s_rt->deinit[3].active == 0u && s_hook->active_nodes == 0u);
    assert(s_heap->active_blocks == 0u && s_rt->slabs[0].active == 0u);
    assert(g_smu_live_slabs == 0u && s_rt->arena.active_blocks == 0u);

    /* Case 2: End-to-End Unload with persistent SD error -> defers, recovers, then cleans up */
    setup_core_runtime();
    assert(s5m2_arena_alloc(&s_rt->arena, 3u, 16384u) != 0ULL);
    assert(sdc_init_with_api(&s_core_api) == 0);
    g_sc->stage_buf = g_sdc_dram;
    g_sc->stage_cap = 16384u;
    g_sc->spill_buf = g_sdc_dram + 16384u;
    g_sc->spill_cap = 16384u;
    g_sc->blk_base = g_sdc_dram + 32768u;
    g_sc->blk_size = 4096u;
    g_sc->blk_total = 16u;
    pool_reset_locked(g_sc);

    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\E2E00002.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, sizeof(expected), &w, 0u, NULL) == 0ULL);
    }
    g_sc->slots[0].state = SLOT_QUEUED;
    g_e2e_write_fail = 1;
    assert(core_unload_owner(3u, S5M2_DEINIT_UNLOAD) == SDC_FLUSH_ERR);
    assert(s_rt->unload_deferred == 1u && s_rt->deinit[3].active == 1u);
    assert(s_heap->active_blocks == 1u && g_smu_live_slabs == 2u && s_hook->active_nodes == 10u);

    g_e2e_write_fail = 0;
    assert(core_unload_owner(3u, S5M2_DEINIT_UNLOAD) == 0);
    int fidx = e2e_find("\\DCIM\\100_PANA\\E2E00002.RW2");
    assert(fidx >= 0 && g_e2e_files[fidx].size == sizeof(expected));
    assert(memcmp(g_e2e_files[fidx].data, expected, sizeof(expected)) == 0);
    assert(s_heap->active_blocks == 0u && g_smu_live_slabs == 0u && s_hook->active_nodes == 0u);

    /* Case 3: End-to-End PRE_FLUSH + POWER_OFF under persistent SD error */
    setup_core_runtime();
    assert(s5m2_arena_alloc(&s_rt->arena, 3u, 16384u) != 0ULL);
    assert(sdc_init_with_api(&s_core_api) == 0);
    g_sc->stage_buf = g_sdc_dram;
    g_sc->stage_cap = 16384u;
    g_sc->spill_buf = g_sdc_dram + 16384u;
    g_sc->spill_cap = 16384u;
    g_sc->blk_base = g_sdc_dram + 32768u;
    g_sc->blk_size = 4096u;
    g_sc->blk_total = 16u;
    pool_reset_locked(g_sc);

    assert(hook_dfs_open(1ULL, &fh, "\\DCIM\\100_PANA\\E2E00003.RW2", 1u, 1u, NULL) == 0ULL);
    {
        u32 w = 0u;
        assert(hook_dfs_write(fh, expected, sizeof(expected), &w, 0u, NULL) == 0ULL);
    }
    g_sc->slots[0].state = SLOT_QUEUED;
    g_e2e_write_fail = 1;
    core_on_preflush_c();
    assert(s_rt->pwroff_deinit_errs == 1u && s_ledger->pwroff_deinit_errs == 1u);
    assert(s_rt->deinit[3].last_rc == SDC_FLUSH_ERR);

    core_on_poweroff_c(1u);
    /* Terminal poweroff MUST record error AND cleanly reclaim heap, SMU slabs, hooks, arena, state */
    assert(s_rt->magic == 0u && s_heap->magic == 0u && s_hook->magic == 0u);
    assert(s_hook->active_nodes == 0u && s_rt->slabs[0].active == 0u && g_smu_live_slabs == 0u);
    assert(s_ledger->heap_active_blocks == 0u && s_ledger->pwroff_deinit_errs == 2u);
    assert(host_stage1_state[0x08u / 4u] == 0u && host_tramp_removed == 3u);

    printf("SDCache E2E Core test OK\n");
    return 0;
}
"""


class SdCacheTests(unittest.TestCase):
    @unittest.skipUnless(HAS_CLANG, "clang and ld.lld required")
    def test_build_and_capstone_audit_sdcache_lmd(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "SDCACHE.LMD"
            build_sdcache_lmd(out)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 2048)

    @unittest.skipUnless(HAS_CC, "C compiler required")
    def test_host_coalesce_raw_spill_delete_and_hud(self):
        cc = shutil.which("cc") or shutil.which("clang")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "test_sdc.c"
            exe = td_p / "test_sdc"
            src.write_text(HOST_TEST_C, encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-int-conversion",
                    "-I",
                    str(ROOT / "mods/plugins/sd_cache"),
                    "-I",
                    str(ROOT / "mods/sd_loader"),
                    str(src),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("SDCache host test OK", res.stdout)

    @unittest.skipUnless(HAS_CC, "C compiler required")
    def test_e2e_core_unload_preflush_and_poweroff_cleanup(self):
        cc = shutil.which("clang") or shutil.which("cc")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "test_sdc_e2e.c"
            exe = td_p / "test_sdc_e2e"
            src.write_text(HOST_E2E_CORE_TEST_C, encoding="utf-8")
            subprocess.run(
                [
                    cc,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-int-conversion",
                    "-Wno-unused-function",
                    "-Wno-attributes",
                    "-falign-functions=16",
                    "-I",
                    str(ROOT / "mods/plugins/sd_cache"),
                    "-I",
                    str(ROOT / "mods/sd_loader"),
                    str(src),
                    "-o",
                    str(exe),
                ],
                check=True,
            )
            res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("SDCache E2E Core test OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
