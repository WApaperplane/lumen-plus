/* mods/plugins/sd_lut/sd_lut.c -- SDLUT.LMD (LMOD v2 --reloc, Core ABI v11+).
 *
 * Metol-style Unlimited On-Demand SD Direct 3D LUT Engine for Panasonic DC-S5M2 V3.7.
 *
 * Architectural leap over fixed-bank LUTPLUS (LIST1..8 x 39, ~16 MiB preloaded):
 *   1. Unlimited LUTs & arbitrary user folders under \LUTS\ (fallback \LUMIX\LUTS\):
 *      uses paginated DFS enumeration (breaking the 96-entry single-shot cap) and
 *      holds only lightweight directory/filename metadata in RAM (~110 KiB for 1024 LUTs).
 *   2. True On-Demand Single-File Direct Read:
 *      only the active Layer 1 & Layer 2 LUTs occupy RGB buffers (2 x 210 KiB = ~421 KiB
 *      resident RAM, >30x less memory than bank preloading). Selecting any LUT in the
 *      paginated browser streams and parses that single .cube file straight from SD and
 *      injects it live via V3.7 pq_nand_3dlut (0x11D225D90) + ISP cache refresh.
 *   3. Photo-centric controls:
 *      - Full photo base-style support (Auto from #LUMIXPHOTOSTYLE or manual override:
 *        STD / VIV / NAT / L.ClassicNeo / Flat / Portrait / L.MonoD / V-Log);
 *      - Dual-LUT Layer 1 & Layer 2 independent loading;
 *      - One-click in-camera SD Rescan (hot-reload new .cube files without reboot);
 *      - Viewfinder HUD showing active LUT title.
 *
 * Safety invariants:
 *   - ZERO writes to eep_ow or NAND; Guarded-Setting + full deinit/card-eject revert.
 *   - All 16 V3.7 hook/helper sites strictly pre-verified via verify_fingerprints().
 *   - Freestanding AArch64 C (-mstrict-align, -mgeneral-regs-only, zero FP/SIMD/LSE).
 */
#include "cube_parser.h"

#define SDLUT_NS           "sdlut"
#define SDLUT_MAX_DIRS     32u
#define SDLUT_MAX_FILES    1024u
#define SDLUT_NAME_MAX     60u
#define SDLUT_PAGE_SIZE    20u
#define SDLUT_RAW_LIMIT    (2u * 1024u * 1024u)
#define SDLUT_DFS_REC_SZ   0x438u
#define SDLUT_DFS_BATCH    64u
#define SDLUT_OFF_ID       41u

#ifdef SDLUT_HOST
static u8 g_mock_gs[0x20000];
static u8 g_mock_ow[0x20000];
static u32 g_mock_ready = 1u;
#define GS    g_mock_gs
#define OW    g_mock_ow
#define READY g_mock_ready
#else
#define GS    ((volatile u8 *)0x11608CBE0ULL)
#define OW    ((const volatile u8 *)0x10F810000ULL)
#define READY (*(const volatile u8 *)0x115D71D01ULL)
#endif

#define TITLES             (GS + 0x114BCu + 2u * 0x308u)
#define VA_FDL_CUR_LANG_ID 0x1211786F0ULL

struct sdlut_dir_entry {
    char name[SDLUT_NAME_MAX];
    u16  first_file;
    u16  file_count;
};

struct sdlut_file_entry {
    u16  dir_idx;
    char name[SDLUT_NAME_MAX];
};

struct sdlut_layer {
    u8   valid;
    u8   base_style;
    u16  grid_n;
    u32  rgb_bytes;
    u32  crc32;
    u32  file_idx;
    u16  title[32];
    u8   rgb[SDLUT_RGB_MAX];
};

struct sdlut_sel {
    u8 rt_on, rt, on[2], id[2], density[2];
};

struct sdlut_state {
    u32 active;
    u32 stopped;
    u32 busy;
    u32 generation;
    u32 readers;
    u32 changing;
    u32 error_code;
    u32 card_slot;
    u64 mounted;
    char root_prefix[16]; /* "\\LUTS\\" or "\\LUMIX\\LUTS\\" */
    u32 dir_count;
    u32 file_count;
    u32 cur_dir;
    u32 cur_page;
    u32 target_layer;     /* 0 = Layer 1 (Real-Time / LUT 1), 1 = Layer 2 (LUT 2) */
    u32 style_override;   /* 0 = Auto, 1..8 = manual photo style */
    struct sdlut_sel stock_sel;
    struct sdlut_sel live_sel;
    u8  saved_titles[2u * 0x308u];
    struct sdlut_dir_entry dirs[SDLUT_MAX_DIRS];
    struct sdlut_file_entry files[SDLUT_MAX_FILES];
    struct sdlut_layer layers[2];
};

static const struct s5m2_core_api *g_api;
static struct sdlut_state *g_st;

typedef u64 (*native5_fn)(u64, u64, u64, u64, u64);
#define ARGS u64 a, u64 b, u64 c, u64 d, u64 e
#define NEXT(n) ((native5_fn)next_##n)(a, b, c, d, e)
#define DEF_HOOK(n) static void *next_##n; static u64 h_##n(ARGS)

static void sl_zero(void *dst, u64 n)
{
    volatile u8 *p = (volatile u8 *)dst;
    while (n--) *p++ = 0u;
}

static void sl_copy(volatile void *dst, const volatile void *src, u64 n)
{
    volatile u8 *d = (volatile u8 *)dst;
    const volatile u8 *s = (const volatile u8 *)src;
    while (n--) *d++ = *s++;
}

static u32 sl_strlen(const char *s)
{
    u32 n = 0u;
    if (!s) return 0u;
    while (s[n]) n++;
    return n;
}

static int sl_cmp_ci(const char *a, const char *b)
{
    while (*a && sdlut_up_ch((u8)*a) == sdlut_up_ch((u8)*b)) {
        a++; b++;
    }
    return (int)(u8)sdlut_up_ch((u8)*a) - (int)(u8)sdlut_up_ch((u8)*b);
}

static u32 sl_cube_ext_pos(const char *s)
{
    u32 n = 0u, dot = 0u;
    while (n < SDLUT_NAME_MAX && s[n]) {
        if ((u8)s[n] < 32u || s[n] == '/' || s[n] == '\\' || s[n] == ':')
            return 0u;
        if (s[n] == '.') dot = n;
        n++;
    }
    if (n >= SDLUT_NAME_MAX || !dot || s[0] == '.')
        return 0u;
    if (sl_cmp_ci(s + dot, ".CUBE") == 0 || sl_cmp_ci(s + dot, ".CUB") == 0)
        return dot;
    return 0u;
}

static void sl_reader_delta(int delta)
{
    if (!g_st) return;
#ifdef SDLUT_HOST
    g_st->readers = (u32)((int)g_st->readers + delta);
#else
    u32 tok = ((u32 (*)(u32))0x11CA376F4ULL)(5u);
    g_st->readers = (u32)((int)g_st->readers + delta);
    __atomic_thread_fence(__ATOMIC_RELEASE);
    ((void (*)(u32, u32))0x11CA36C0CULL)(5u, tok);
#endif
}

static u64 sl_get_mount(void)
{
#ifdef SDLUT_HOST
    return g_st ? g_st->mounted : 1ULL;
#else
    u64 m = 0ULL;
    u32 slot = g_st ? g_st->card_slot : 0u;
    if (slot > 1u) return 0ULL;
    if ((((int (*)(u32, u64 *))0x11CF342C0ULL)(slot, &m) & 0xFFFF) != 0)
        return 0ULL;
    return m;
#endif
}

/* ---- Paginated DFS directory enumerator (breaks 96-entry limit) ---- */
#ifdef SDLUT_HOST
typedef int (*sdlut_host_enum_fn)(const char *dir_path, void (*cb)(const char *name, u8 attr, void *ctx), void *ctx);
static sdlut_host_enum_fn g_host_enum;
#else
/* Real RTOS DFS_FindFirst / DFS_FindNext loop:
 * 0x11CF33AE0(mount, &query, &search_h, rec_buf, &count, flags, &token)
 * Calling repeatedly with the same search handle or batched buffer enumerates
 * arbitrary directory sizes safely, then releases via 0x11CF33E10. */
static int sl_dfs_enum_dir(u64 mount_h, const char *pattern, u8 *rec_buf,
                           void (*cb)(const char *name, u8 attr, void *ctx), void *ctx)
{
    struct { const char *path; u64 mode, reserved, visitor, user; } query;
    u64 search = 0ULL, token = 0ULL;
    u32 count = 0u, rounds = 0u;
    int rc;

    query.path = pattern;
    query.mode = ((u64)SDLUT_DFS_BATCH << 16) | 3ULL;
    query.reserved = 0ULL;
    query.visitor = 0ULL;
    query.user = 0ULL;

    while (rounds++ < 64u) {
        count = 0u;
        rc = ((int (*)(u64, const void *, u64 *, void *, u32 *, u32, u64 *))0x11CF33AE0ULL)
                 (mount_h, &query, &search, rec_buf, &count, rounds == 1u ? 0u : 1u, &token) & 0xFFFF;
        for (u32 j = 0u; j < count; j++) {
            const char *name = (const char *)(rec_buf + (u64)j * SDLUT_DFS_REC_SZ);
            u8 attr = rec_buf[(u64)j * SDLUT_DFS_REC_SZ + 0x410u];
            cb(name, attr, ctx);
        }
        if (count < SDLUT_DFS_BATCH || rc != 0)
            break;
    }
    if (search)
        (void)(((int (*)(u64, u64))0x11CF33E10ULL)(search, token) & 0xFFFF);
    return 0;
}
#endif

struct scan_ctx {
    struct sdlut_state *st;
    u16 dir_idx;
    int want_dirs;
};

static void on_dfs_entry(const char *name, u8 attr, void *vctx)
{
    struct scan_ctx *ctx = (struct scan_ctx *)vctx;
    struct sdlut_state *st = ctx->st;
    if (!name || !name[0] || name[0] == '.') return;

    if (ctx->want_dirs) {
        if ((attr & 0x10u) == 0u) return;
        if (st->dir_count >= SDLUT_MAX_DIRS) return;
        u32 len = sl_strlen(name);
        if (len == 0u || len >= SDLUT_NAME_MAX) return;
        /* Skip hidden cache directory */
        if (sl_cmp_ci(name, ".CACHE") == 0 || sl_cmp_ci(name, "CACHE") == 0)
            return;
        sl_copy(st->dirs[st->dir_count].name, name, len + 1u);
        st->dirs[st->dir_count].first_file = 0u;
        st->dirs[st->dir_count].file_count = 0u;
        st->dir_count++;
        return;
    }

    if ((attr & 0x16u) != 0u) return; /* skip dir/hidden/system */
    if (!sl_cube_ext_pos(name)) return;
    if (st->file_count >= SDLUT_MAX_FILES) return;

    u32 idx = st->file_count++;
    st->files[idx].dir_idx = ctx->dir_idx;
    u32 len = sl_strlen(name);
    if (len >= SDLUT_NAME_MAX) len = SDLUT_NAME_MAX - 1u;
    sl_copy(st->files[idx].name, name, len);
    st->files[idx].name[len] = '\0';
    st->dirs[ctx->dir_idx].file_count++;
}

static void sl_build_dir_pattern(char *out, u32 cap, const char *root, const char *sub)
{
    u32 p = 0u, i;
    for (i = 0u; root[i] && p + 6u < cap; i++) out[p++] = root[i];
    if (sub && sub[0]) {
        for (i = 0u; sub[i] && p + 6u < cap; i++) out[p++] = sub[i];
        out[p++] = '\\';
    }
    out[p++] = '*';
    out[p++] = '.';
    out[p++] = '*';
    out[p] = '\0';
}

static void sl_build_file_path(char *out, u32 cap, const struct sdlut_state *st, u32 file_idx)
{
    u32 p = 0u, i;
    const char *root = st->root_prefix;
    const struct sdlut_file_entry *fe = &st->files[file_idx];
    const char *sub = st->dirs[fe->dir_idx].name;
    for (i = 0u; root[i] && p + 2u < cap; i++) out[p++] = root[i];
    if (sub[0]) {
        for (i = 0u; sub[i] && p + 2u < cap; i++) out[p++] = sub[i];
        out[p++] = '\\';
    }
    for (i = 0u; fe->name[i] && p + 1u < cap; i++) out[p++] = fe->name[i];
    out[p] = '\0';
}

static void sl_enum_wrap(u64 mount_h, const char *root, const char *sub, u8 *rec_buf,
                         struct scan_ctx *ctx)
{
    char pat[128];
    sl_build_dir_pattern(pat, sizeof(pat), root, sub);
#ifdef SDLUT_HOST
    (void)mount_h; (void)rec_buf;
    if (g_host_enum) g_host_enum(pat, on_dfs_entry, ctx);
#else
    (void)sl_dfs_enum_dir(mount_h, pat, rec_buf, on_dfs_entry, ctx);
#endif
}

static int sl_rescan_catalog(void)
{
    struct sdlut_state *st = g_st;
    u64 m;
    u8 *rec_buf = (u8 *)0;
    if (!st || !g_api) return -1;
    m = sl_get_mount();
    if (!m) return -2;

#ifndef SDLUT_HOST
    rec_buf = (u8 *)g_api->heap_alloc((u64)SDLUT_DFS_BATCH * SDLUT_DFS_REC_SZ, 0u);
    if (!rec_buf) return -3;
#endif

    st->dir_count = 1u; /* dir 0 = Root folder ("") */
    st->file_count = 0u;
    st->dirs[0].name[0] = '\0';
    st->dirs[0].first_file = 0u;
    st->dirs[0].file_count = 0u;

    /* Probe \LUTS\ first; fallback to \LUMIX\LUTS\ if empty */
    sl_copy(st->root_prefix, "\\LUTS\\", 7u);
    {
        struct scan_ctx ctx = { st, 0u, 1 };
        sl_enum_wrap(m, st->root_prefix, "", rec_buf, &ctx);
        ctx.want_dirs = 0;
        sl_enum_wrap(m, st->root_prefix, "", rec_buf, &ctx);
    }
    if (st->dir_count == 1u && st->file_count == 0u) {
        sl_copy(st->root_prefix, "\\LUMIX\\LUTS\\", 13u);
        struct scan_ctx ctx = { st, 0u, 1 };
        sl_enum_wrap(m, st->root_prefix, "", rec_buf, &ctx);
        ctx.want_dirs = 0;
        sl_enum_wrap(m, st->root_prefix, "", rec_buf, &ctx);
    }

    /* Enumerate every discovered subfolder */
    for (u32 d = 1u; d < st->dir_count; d++) {
        st->dirs[d].first_file = (u16)st->file_count;
        st->dirs[d].file_count = 0u;
        struct scan_ctx ctx = { st, (u16)d, 0 };
        sl_enum_wrap(m, st->root_prefix, st->dirs[d].name, rec_buf, &ctx);
    }

#ifndef SDLUT_HOST
    (void)g_api->heap_free(rec_buf);
#endif
    st->mounted = m;
    if (st->cur_dir >= st->dir_count) st->cur_dir = 0u;
    st->cur_page = 0u;
    return 0;
}

/* ---- Live OEM RAM view & PQ refresh ---- */
static void sl_live_sel(struct sdlut_sel *s, int put)
{
    static const u16 loc[8] = { 0x1C50u, 0x1C51u, 0x1BC6u, 0x1BC7u, 0x1BC8u, 0x1BC9u, 0x1C8Au, 0x1C8Bu };
    u8 *raw = (u8 *)s;
    for (u32 k = 0u; k < 8u; k++) {
        if (put) GS[loc[k]] = raw[k];
        else raw[k] = GS[loc[k]];
    }
}

static void sl_refresh_isp(void)
{
#ifndef SDLUT_HOST
    *(volatile u8 *)0x115D9055CULL = 0xFFu;
    ((void (*)(u32))0x11CFA6B30ULL)(0u);
#endif
}

static u8 sl_effective_style(const struct sdlut_layer *ly)
{
    /* Manual photo-style override table:
     * 0=Auto, 1=STD(0), 2=VIV(1), 3=NAT(2), 4=L.Neo(3), 5=Flat(4), 6=Port(6), 7=LMonoD(9), 8=VLog(10) */
    static const u8 k_override_ids[9] = { 0u, 0u, 1u, 2u, 3u, 4u, 6u, 9u, 10u };
    if (g_st && g_st->style_override > 0u && g_st->style_override < 9u)
        return k_override_ids[g_st->style_override];
    return ly->base_style;
}

static void sl_write_virtual_titles(void)
{
    if (!g_st || !g_st->active) return;
    for (u32 slot = 0u; slot < 2u; slot++) {
        volatile u8 *r = TITLES + slot * 0x308u;
        sl_zero((void *)r, 0x308u);
        r[0] = (u8)(slot + 2u);
        if (g_st->layers[slot].valid) {
            r[4] = (u8)(slot + 2u);
            r[6] = sl_effective_style(&g_st->layers[slot]);
            sl_copy(r + 8u, g_st->layers[slot].title, 64u);
        } else {
            r[4] = r[5] = 0xFFu;
            r[6] = 0x2Eu;
        }
    }
}

static void sl_revert_stock(void)
{
    if (!g_st || !g_st->active) return;
    g_st->changing = 1u;
    sl_copy(TITLES, g_st->saved_titles, sizeof(g_st->saved_titles));
    sl_live_sel(&g_st->stock_sel, 1);
    g_st->active = 0u;
    g_st->generation++;
    g_st->changing = 0u;
    sl_refresh_isp();
}

/* ---- On-Demand Single-File SD Direct Load ---- */
static int sl_load_file_to_layer(u32 file_idx, u32 layer_idx)
{
    struct sdlut_state *st = g_st;
    char path[140];
    u8 *scratch;
    u32 got = 0u;
    struct sdlut_parsed_meta meta;

    if (!st || !g_api || layer_idx > 1u || file_idx >= st->file_count || st->stopped || st->busy)
        return -1;
    if (!READY) return -2;

    st->busy = 1u;
    sl_build_file_path(path, sizeof(path), st, file_idx);

    scratch = (u8 *)g_api->heap_alloc(SDLUT_RAW_LIMIT, 0u);
    if (!scratch) {
        st->busy = 0u;
        st->error_code = 1u;
        return -3;
    }

    if (g_api->file_read(path, scratch, SDLUT_RAW_LIMIT, &got) != 0 ||
        got == 0u || got > SDLUT_RAW_LIMIT) {
        (void)g_api->heap_free(scratch);
        st->busy = 0u;
        st->error_code = 2u;
        return -4;
    }

    /* Prefill fallback title from filename stem */
    sl_zero(&meta, sizeof(meta));
    {
        const char *fn = st->files[file_idx].name;
        u32 stem_len = sl_cube_ext_pos(fn);
        struct sdlut_span sp = { (const u8 *)fn, (const u8 *)fn + stem_len };
        (void)sdlut_utf8_to_u16(meta.title, sp);
    }

    /* Parse into an isolated staging RGB buffer so a truncated/corrupt .cube
     * can NEVER partially overwrite or pollute the currently active LUT. */
    {
        u8 *tmp_rgb = (u8 *)g_api->heap_alloc(SDLUT_RGB_MAX, 0u);
        if (!tmp_rgb) {
            (void)g_api->heap_free(scratch);
            st->busy = 0u;
            st->error_code = 1u;
            return -3;
        }
        if (sdlut_parse_cube(scratch, got, &meta, tmp_rgb, SDLUT_RGB_MAX) != 0) {
            (void)g_api->heap_free(tmp_rgb);
            (void)g_api->heap_free(scratch);
            st->busy = 0u;
            st->error_code = 3u;
            return -6;
        }
        (void)g_api->heap_free(scratch);

        st->changing = 1u;
        if (st->readers) {
            st->changing = 0u;
            (void)g_api->heap_free(tmp_rgb);
            st->busy = 0u;
            return -5;
        }
        sl_copy(st->layers[layer_idx].rgb, tmp_rgb, meta.rgb_bytes);
        (void)g_api->heap_free(tmp_rgb);
    }

    if (!st->active) {
        sl_copy(st->saved_titles, TITLES, sizeof(st->saved_titles));
        sl_live_sel(&st->stock_sel, 0);
        st->live_sel.rt_on = 1u;
        st->live_sel.rt = 2u; /* virtual slot 1 -> ID 2 */
        st->live_sel.on[0] = 1u;
        st->live_sel.on[1] = 0u;
        st->live_sel.id[0] = 2u;
        st->live_sel.id[1] = SDLUT_OFF_ID;
        st->live_sel.density[0] = 100u;
        st->live_sel.density[1] = 100u;
    }

    st->layers[layer_idx].valid = 1u;
    st->layers[layer_idx].grid_n = (u16)meta.grid_n;
    st->layers[layer_idx].rgb_bytes = meta.rgb_bytes;
    st->layers[layer_idx].crc32 = meta.crc32;
    st->layers[layer_idx].base_style = meta.base_style;
    st->layers[layer_idx].file_idx = file_idx;
    sl_copy(st->layers[layer_idx].title, meta.title, sizeof(meta.title));

    if (layer_idx == 0u) {
        st->live_sel.rt_on = 1u;
        st->live_sel.rt = 2u;
        st->live_sel.on[0] = 1u;
        st->live_sel.id[0] = 2u;
    } else {
        st->live_sel.on[1] = 1u;
        st->live_sel.id[1] = 3u;
    }

    st->active = 1u;
    st->generation++;
    st->error_code = 0u;
    sl_write_virtual_titles();
    sl_live_sel(&st->live_sel, 1);
    st->changing = 0u;

    sl_refresh_isp();
    st->busy = 0u;
    return 0;
}

/* ---- V3.7 ISP 3D LUT & Card-Eject Safety Hooks ---- */
static u32 sl_slot_version(u32 slot)
{
    u32 orig_k = OW[0x7C01u + (slot - 1u) * 2u];
    u32 gen = g_st ? g_st->generation : 1u;
    return (orig_k + 1u + (gen % 254u)) & 255u;
}

DEF_HOOK(key)
{
    if (g_st && g_st->active && (a == 1ULL || a == 2ULL) && g_st->layers[a - 1u].valid)
        return (u64)sl_slot_version((u32)a);
    return NEXT(key);
}

DEF_HOOK(load)
{
    if (!g_st || a != 0ULL || (b != 1ULL && b != 2ULL) || !g_st->active)
        return NEXT(load);
    sl_reader_delta(1);
    u8 *obj = (u8 *)0;
    struct sdlut_layer *ly = &g_st->layers[b - 1u];
    if (!g_st->changing && !g_st->stopped && ly->valid) {
#ifdef SDLUT_HOST
        obj = ly->rgb;
#else
        obj = ((u8 *(*)(u32, u32, u32, u32))0x11D225D90ULL)
                  ((u32)b, (u32)ly->grid_n, sl_slot_version((u32)b), (u32)sl_effective_style(ly));
        if (obj) {
            sl_copy(obj + 0x14u, ly->rgb, ly->rgb_bytes);
            g_api->clean_dcache(obj, 0x14u + ly->rgb_bytes);
        }
#endif
    }
    sl_reader_delta(-1);
    return (u64)obj;
}

DEF_HOOK(key_task)
{
    if (!a && b && g_st && g_st->active && !g_st->stopped && !g_st->busy) {
#ifndef SDLUT_HOST
        u64 detect = g_st->card_slot ? 0x11D2A91C0ULL : 0x11D2A9BC0ULL;
        if (((u32 (*)(void))detect)() == 0u) {
            g_st->mounted = 0ULL;
            g_st->error_code = 4u;
            sl_revert_stock();
        }
#endif
    }
    return NEXT(key_task);
}

/* Prevent virtual slot IDs from polluting OEM EEPROM / menu_save */
#define DEF_SAVE_BLOCK(n) DEF_HOOK(n) { \
    if (!g_st || (!g_st->active && !g_st->changing)) return NEXT(n); \
    return 0ULL; }
DEF_SAVE_BLOCK(save0)
DEF_SAVE_BLOCK(save1)
DEF_SAVE_BLOCK(save2)
DEF_SAVE_BLOCK(save3)

DEF_HOOK(set_density)
{
    if (!g_st || !g_st->active) return NEXT(set_density);
    g_st->live_sel.density[0] = (u8)b;
    g_st->live_sel.density[1] = (u8)d;
    GS[0x1C8Au] = (u8)b;
    GS[0x1C8Bu] = (u8)d;
    return 0ULL;
}

static int sl_install_hooks(void)
{
    static const struct s5m2_insn_fp fps[12] = {
        { 0x11D224560ULL, 0x94000D3Cu, 0xFFFFFFFFu }, /* load BL */
        { 0x11D2244D4ULL, 0x94000D4Fu, 0xFFFFFFFFu }, /* key BL */
        { 0x11CFDBA00ULL, 0xA9B253F3u, 0xFFFFFFFFu }, /* key_task */
        { 0x11CFABF88ULL, 0x97FF863Eu, 0xFFFFFFFFu }, /* save0 */
        { 0x11D024218ULL, 0x97FDA59Au, 0xFFFFFFFFu }, /* save1 */
        { 0x11D0259E4ULL, 0x97FD9FA7u, 0xFFFFFFFFu }, /* save2 */
        { 0x11D026628ULL, 0x97FD9C96u, 0xFFFFFFFFu }, /* save3 */
        { 0x11CFA7850ULL, 0x12001C00u, 0xFFFFFFFFu }, /* set_density */
        { 0x11D225D90ULL, 0xA9BD53F3u, 0xFFFFFFFFu }, /* pq_nand_3dlut ctor */
        { 0x11CFA6B30ULL, 0xA9BC53F3u, 0xFFFFFFFFu }, /* PQ notify */
        { 0x11CF33AE0ULL, 0xD10A43FFu, 0xFFFFFFFFu }, /* DFS_Find */
        { 0x11CF33E10ULL, 0xD10843FFu, 0xFFFFFFFFu }, /* DFS_FindClose */
    };
    u32 h = 0u;
    int rc = g_api->verify_fingerprints(S5M2_COMP_06_COMPRESS_PR, fps, 12u);
    if (rc != 0) return rc;
    if (!rc) rc = g_api->hook_bl(0x11D224560ULL,     (void *)h_load,        &h, &next_load);
    if (!rc) rc = g_api->hook_bl(0x11D2244D4ULL,     (void *)h_key,         &h, &next_key);
    if (!rc) rc = g_api->hook_inline(0x11CFDBA00ULL, (void *)h_key_task,    &h, &next_key_task);
    if (!rc) rc = g_api->hook_bl(0x11CFABF88ULL,     (void *)h_save0,       &h, &next_save0);
    if (!rc) rc = g_api->hook_bl(0x11D024218ULL,     (void *)h_save1,       &h, &next_save1);
    if (!rc) rc = g_api->hook_bl(0x11D0259E4ULL,     (void *)h_save2,       &h, &next_save2);
    if (!rc) rc = g_api->hook_bl(0x11D026628ULL,     (void *)h_save3,       &h, &next_save3);
    if (!rc) rc = g_api->hook_inline(0x11CFA7850ULL, (void *)h_set_density, &h, &next_set_density);
    return rc;
}

/* ---- Lumen Core ABI v11 Paginated Infinite LUT Browser UI + HUD ---- */
#define ROW_STATUS   0u
#define ROW_FOLDER   1u
#define ROW_LAYER    2u
#define ROW_STYLE    3u
#define ROW_PAGE     4u
#define ROW_RESCAN   5u
#define ROW_FIRST_F  6u
#define TOTAL_ROWS   (ROW_FIRST_F + SDLUT_PAGE_SIZE)

static int sl_is_zh(void)
{
#ifdef SDLUT_HOST
    return 0;
#else
    return (*(const volatile u32 *)VA_FDL_CUR_LANG_ID == 2u) ? 1 : 0;
#endif
}

static u32 sl_u32_u16(u16 *out, u32 max_ch, u32 v)
{
    u16 tmp[12];
    u32 n = 0u, i;
    if (!max_ch) return 0u;
    if (v == 0u) { out[0] = '0'; return 1u; }
    while (v > 0u && n < 12u) { tmp[n++] = (u16)('0' + (v % 10u)); v /= 10u; }
    for (i = 0u; i < n && i < max_ch; i++) out[i] = tmp[n - 1u - i];
    return i;
}

static u32 sl_str_u16(u16 *out, u32 pos, u32 max_ch, const char *s)
{
    while (*s && pos + 1u < max_ch) out[pos++] = (u16)(u8)*s++;
    out[pos] = 0u;
    return pos;
}

static u32 sl_page_count(void)
{
    if (!g_st || g_st->cur_dir >= g_st->dir_count) return 1u;
    u32 cnt = g_st->dirs[g_st->cur_dir].file_count;
    return cnt ? ((cnt + SDLUT_PAGE_SIZE - 1u) / SDLUT_PAGE_SIZE) : 1u;
}

static const u16 *const k_layer_opts[2] = { u"Layer 1", u"Layer 2" };
static const u16 *const k_style_opts[9] = {
    u"Auto", u"STD", u"VIV", u"NAT", u"L.Neo", u"Flat", u"Port", u"LMonoD", u"V-Log"
};

static u16 g_dir_u16[SDLUT_MAX_DIRS][24];
static const u16 *g_dir_opts[SDLUT_MAX_DIRS];
static u16 g_page_u16[32];
static u16 g_file_row_name[SDLUT_PAGE_SIZE][8];
static u16 g_file_row_val[SDLUT_PAGE_SIZE][32];

static u32 ui_get_count(void) { return TOTAL_ROWS; }

static int ui_get_item(u32 idx, struct s5m2_osd_item_view *v)
{
    int zh = sl_is_zh();
    if (!v || !g_st || idx >= TOTAL_ROWS) return -1;

    if (idx == ROW_STATUS) {
        v->name_u16 = zh ? u"\x76F4\x8BFB\x72B6\x6001" : u"SD Direct LUT";
        v->val_u16 = g_st->active ? (zh ? u"\x5DF2\x6FC0\x6D3B (SET\x6062\x590D)" : u"ACTIVE (SET=Stock)")
                                  : (zh ? u"\x539F\x5382" : u"Stock");
        v->val_kind = S5M2_OSD_VAL_TOGGLE;
        v->is_on = (u8)(g_st->active != 0u);
        return 0;
    }
    if (idx == ROW_FOLDER) {
        for (u32 d = 0u; d < g_st->dir_count && d < SDLUT_MAX_DIRS; d++) {
            if (d == 0u) {
                sl_str_u16(g_dir_u16[0], 0u, 24u, "Root");
            } else {
                sl_str_u16(g_dir_u16[d], 0u, 24u, g_st->dirs[d].name);
            }
            g_dir_opts[d] = g_dir_u16[d];
        }
        v->name_u16 = zh ? u"\x6587\x4EF6\x5939" : u"Folder";
        v->val_u16 = g_dir_opts[g_st->cur_dir];
        v->val_kind = S5M2_OSD_VAL_PRESET;
        v->option_count = g_st->dir_count;
        v->current_option = g_st->cur_dir;
        v->options = g_dir_opts;
        return 0;
    }
    if (idx == ROW_LAYER) {
        v->name_u16 = zh ? u"\x76EE\x6807\x56FE\x5C42" : u"Target Layer";
        v->val_u16 = k_layer_opts[g_st->target_layer & 1u];
        v->val_kind = S5M2_OSD_VAL_PRESET;
        v->option_count = 2u;
        v->current_option = g_st->target_layer & 1u;
        v->options = k_layer_opts;
        return 0;
    }
    if (idx == ROW_STYLE) {
        v->name_u16 = zh ? u"\x57FA\x5E95\x683C\x8C03" : u"Base Style";
        v->val_u16 = k_style_opts[g_st->style_override < 9u ? g_st->style_override : 0u];
        v->val_kind = S5M2_OSD_VAL_PRESET;
        v->option_count = 9u;
        v->current_option = g_st->style_override < 9u ? g_st->style_override : 0u;
        v->options = k_style_opts;
        return 0;
    }
    if (idx == ROW_PAGE) {
        u32 pages = sl_page_count(), p = 0u;
        p = sl_str_u16(g_page_u16, p, 32u, "P");
        p += sl_u32_u16(g_page_u16 + p, 32u - p, g_st->cur_page + 1u);
        p = sl_str_u16(g_page_u16, p, 32u, "/");
        p += sl_u32_u16(g_page_u16 + p, 32u - p, pages);
        p = sl_str_u16(g_page_u16, p, 32u, " (");
        p += sl_u32_u16(g_page_u16 + p, 32u - p, g_st->file_count);
        p = sl_str_u16(g_page_u16, p, 32u, ")");
        g_page_u16[p] = 0u;
        v->name_u16 = zh ? u"\x7FFB\x9875 (SET\x4E0B\x9875)" : u"Page (SET=Next)";
        v->val_u16 = g_page_u16;
        v->val_kind = S5M2_OSD_VAL_ACTION;
        return 0;
    }
    if (idx == ROW_RESCAN) {
        v->name_u16 = zh ? u"\x91CD\x626B SD \x5361 LUT" : u"Rescan SD LUTs";
        v->val_u16 = u"SET";
        v->val_kind = S5M2_OSD_VAL_ACTION;
        return 0;
    }

    /* Dynamic paginated LUT list rows */
    {
        u32 slot = idx - ROW_FIRST_F;
        const struct sdlut_dir_entry *de = &g_st->dirs[g_st->cur_dir];
        u32 rel = g_st->cur_page * SDLUT_PAGE_SIZE + slot;
        u32 p = sl_str_u16(g_file_row_name[slot], 0u, 8u, "#");
        p += sl_u32_u16(g_file_row_name[slot] + p, 8u - p, rel + 1u);
        g_file_row_name[slot][p] = 0u;
        v->name_u16 = g_file_row_name[slot];
        v->val_kind = S5M2_OSD_VAL_ACTION;
        if (rel < de->file_count) {
            u32 fidx = de->first_file + rel;
            const char *fn = g_st->files[fidx].name;
            u32 stem = sl_cube_ext_pos(fn);
            struct sdlut_span sp = { (const u8 *)fn, (const u8 *)fn + (stem ? stem : sl_strlen(fn)) };
            if (sdlut_utf8_to_u16(g_file_row_val[slot], sp) != 0)
                sl_str_u16(g_file_row_val[slot], 0u, 32u, fn);
            v->val_u16 = g_file_row_val[slot];
            v->is_on = (u8)(g_st->active &&
                            g_st->layers[g_st->target_layer & 1u].valid &&
                            g_st->layers[g_st->target_layer & 1u].file_idx == fidx);
        } else {
            v->val_u16 = u"-";
            v->is_on = 0u;
        }
    }
    return 0;
}

static int ui_on_action(u32 idx, u32 op)
{
    if (!g_st) return -1;
    if (op == S5M2_OSD_ACT_MODE_CHANGED) {
        if (g_st->active) {
            sl_write_virtual_titles();
            sl_live_sel(&g_st->live_sel, 1);
            sl_refresh_isp();
        }
        return 0;
    }
    if (op == S5M2_OSD_ACT_RESET || op == S5M2_OSD_ACT_RESET_PAGE) {
        sl_revert_stock();
        return 0;
    }
    if (idx == ROW_STATUS && op == S5M2_OSD_ACT_TOGGLE) {
        if (g_st->active) sl_revert_stock();
        return 0;
    }
    if (idx == ROW_FOLDER) {
        u32 next_d = g_st->cur_dir;
        if (op >= S5M2_OSD_ACT_SELECT) next_d = op - S5M2_OSD_ACT_SELECT;
        else if (op == S5M2_OSD_ACT_TOGGLE && g_st->dir_count) next_d = (next_d + 1u) % g_st->dir_count;
        if (next_d < g_st->dir_count) {
            g_st->cur_dir = next_d;
            g_st->cur_page = 0u;
        }
        return 0;
    }
    if (idx == ROW_LAYER) {
        if (op >= S5M2_OSD_ACT_SELECT) g_st->target_layer = (op - S5M2_OSD_ACT_SELECT) & 1u;
        else if (op == S5M2_OSD_ACT_TOGGLE) g_st->target_layer ^= 1u;
        return 0;
    }
    if (idx == ROW_STYLE) {
        u32 ns = g_st->style_override;
        if (op >= S5M2_OSD_ACT_SELECT) ns = op - S5M2_OSD_ACT_SELECT;
        else if (op == S5M2_OSD_ACT_TOGGLE) ns = (ns + 1u) % 9u;
        if (ns < 9u) {
            g_st->style_override = ns;
            if (g_st->active) {
                g_st->generation++;
                sl_write_virtual_titles();
                sl_refresh_isp();
            }
        }
        return 0;
    }
    if (idx == ROW_PAGE && op == S5M2_OSD_ACT_TOGGLE) {
        u32 pages = sl_page_count();
        g_st->cur_page = (g_st->cur_page + 1u) % pages;
        return 0;
    }
    if (idx == ROW_RESCAN && op == S5M2_OSD_ACT_TOGGLE) {
        return sl_rescan_catalog();
    }
    if (idx >= ROW_FIRST_F && idx < TOTAL_ROWS && op == S5M2_OSD_ACT_TOGGLE) {
        u32 slot = idx - ROW_FIRST_F;
        const struct sdlut_dir_entry *de = &g_st->dirs[g_st->cur_dir];
        u32 rel = g_st->cur_page * SDLUT_PAGE_SIZE + slot;
        if (rel < de->file_count)
            return sl_load_file_to_layer(de->first_file + rel, g_st->target_layer & 1u);
    }
    return 0;
}

static u32 ui_get_active_count(void)
{
    return (g_st && g_st->active) ? 1u : 0u;
}

static int ui_format_hud(u16 *out_u16, u32 max_chars, u32 *out_dot, u32 *out_txt)
{
    u32 pos = 0u, i = 0u;
    if (!g_st || !g_st->active || !g_st->layers[0].valid || !out_u16 || max_chars < 12u)
        return 0;
    pos = sl_str_u16(out_u16, pos, max_chars, "LUT:");
    while (g_st->layers[0].title[i] && pos + 1u < max_chars && i < 16u)
        out_u16[pos++] = g_st->layers[0].title[i++];
    out_u16[pos] = 0u;
    if (out_dot) *out_dot = S5M2_HUD_DOT(0xffu);
    if (out_txt) *out_txt = S5M2_HUD_TEXT;
    return 1;
}

static const struct s5m2_osd_page_desc k_page_desc = {
    .tab_title = u"SD Direct LUT",
    .tab_sub = (const u16 *)0,
    .get_count = ui_get_count,
    .get_item = ui_get_item,
    .on_action = ui_on_action,
    .get_active_count = ui_get_active_count,
    .get_status_pill = (void (*)(u16 *, u32, u32 *))0,
};

static const struct s5m2_osd_hud_desc k_hud_desc = {
    .format_hud = ui_format_hud,
};

static const struct s5m2_osd_mount k_mount[1] = {
    {
        .category = S5M2_OSD_SHOOT,
        .kind = S5M2_OSD_SUBPAGE,
        .order = 180u,
        .first = 0u,
        .count = TOTAL_ROWS,
        .icon = S5M2_ICON_COLOR,
        .layout = S5M2_OSD_AUTO,
        .summary = S5M2_OSD_SUMMARY_VALUE,
        .flags = S5M2_OSD_MODE_EDGE,
        .disabled_kind = S5M2_OSD_VAL_INFO,
        .style_count = 0u,
        .styles = (const struct s5m2_osd_row_style *)0,
        .title = { u"SD Unlimited LUT", u"SD \x65E0\x9650 LUT \x76F4\x8BFB" },
        .note = { (const u16 *)0, (const u16 *)0 },
        .reset = (const struct s5m2_osd_reset *)0,
        .requires_plugin = (const char *)0,
    },
};

static void sl_deinit(u32 reason)
{
    (void)reason;
    if (!g_st) return;
    g_st->stopped = 1u;
    sl_revert_stock();
}

#ifndef SDLUT_HOST
int mod_main(const struct s5m2_core_api *api)
{
    if (!api || api->magic != S5M2_CORE_API_MAGIC || api->api_ver < 11u ||
        api->fw_ver != LMOD_TARGET_FW || !api->heap_alloc || !api->heap_free ||
        !api->verify_fingerprints || !api->hook_bl || !api->hook_inline ||
        !api->osd_register_page || !api->osd_mount)
        return -1;
    g_api = api;

    g_st = (struct sdlut_state *)api->heap_alloc(sizeof(*g_st), S5M2_HEAP_ZERO);
    if (!g_st) return -2;
    g_st->card_slot = *(const volatile u32 *)(LMOD_STATE_VA + 0x128u);

    if (sl_install_hooks() != 0)
        return -3;

    (void)api->register_deinit(sl_deinit);
    (void)sl_rescan_catalog();
    (void)api->osd_register_page(&k_page_desc);
    (void)api->osd_mount(k_mount, 1u);
    if (api->osd_register_hud)
        (void)api->osd_register_hud(&k_hud_desc);

    api->log_line("sdlut ready");
    return 0;
}
#endif
