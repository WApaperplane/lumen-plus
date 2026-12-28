/* mods/plugins/sd_cache/sd_cache.c -- SDCACHE.LMD (LMOD v2 --reloc, Core ABI v12).
 *
 * Photo Burst RAM Write-Coalescing & Read-After-Write Cache for Panasonic DC-S5M2 V3.7.
 *
 * Safety & consistency design:
 *   - Uses Core ABI v12 on-demand SMU wholesale slab (64 MiB or 128 MiB + 1.5 MiB
 *     staging/spill buffers), allocated when enabled and reclaimed on mode-off,
 *     hot-unload (once all handles drain/close), or power-off.
 *   - Strictly intercepts only \DCIM\...\*.RW2 and *.JPG writes; never touches
 *     video (.MOV/.MP4/.mdt/.mvd), LDB databases, KV files, or Lumen modules.
 *   - Coalesced synchronous write-through (unsafe async close-ack disabled):
 *     DFS_Write / DFS_Seek chunks are coalesced in 64 KiB RAM blocks and
 *     synchronously flushed to SD in 512 KiB / 1 MiB sequential chunks BEFORE
 *     DFS_Close returns 0. Any SD I/O error or bounded busy timeout is propagated
 *     directly from DFS_Close and triggers synchronous pass-through fallback.
 *   - Read-After-Write RAM cache retains flushed blocks for instant playback
 *     inspection (pinning blocks against pool reset/free/unload while open),
 *     evicts unpinned clean slots LRU when space is needed, and enforces strong
 *     consistency on DFS_Delete / DFS_Rename.
 *   - Freestanding AArch64 C (-mstrict-align, -mgeneral-regs-only, zero FP/SIMD/LSE).
 */
#include "../../sd_loader/core_api.h"

#define SDC_NS              "sdcache"
#define SDC_MAX_SLOTS       12u
#define SDC_MAX_READERS     8u
#define SDC_MAX_BLOCKS      2048u   /* up to 2048 * 64 KiB = 128 MiB */
#define SDC_BLOCK_NONE      0xFFFFu
#define SDC_STAGE_BYTES     (1024u * 1024u) /* dedicated to async flush */
#define SDC_SPILL_BYTES     (512u * 1024u)  /* dedicated to sync spill (physically isolated) */
#define SDC_OVERHEAD_BYTES  (SDC_STAGE_BYTES + SDC_SPILL_BYTES)
#define SDC_BLK_BYTES       (64u * 1024u)

#define SDC_FH_MASK         0xFFFFFFFFFFFFFF00ULL
#define SDC_FH_WR_BASE      0x5344435752000000ULL
#define SDC_FH_RD_BASE      0x5344435244000000ULL

/* FW 3.7 verified VAs & instruction fingerprints */
#define VA_DFS_OPEN         0x11CF325D0ULL
#define VA_DFS_CLOSE        0x11CF32750ULL
#define VA_DFS_READ         0x11CF32880ULL
#define VA_DFS_WRITE        0x11CF32A40ULL
#define VA_DFS_SEEK         0x11CF32C10ULL
#define VA_DFS_GETPOS       0x11CF32D60ULL
#define VA_DFS_RENAME       0x11CF32E80ULL
#define VA_DFS_DELETE       0x11CF32FE0ULL
#define VA_DFS_GETFILESIZE  0x11CF33E90ULL
#define VA_SCAN_BL          0x11D169B18ULL
#define VA_FDL_CUR_LANG_ID  0x1211786F0ULL

#define SLOT_FREE           0u
#define SLOT_OPEN_WR        1u
#define SLOT_SPILLED        2u
#define SLOT_QUEUED         3u
#define SLOT_FLUSHING       4u
#define SLOT_FLUSHED        5u
#define SLOT_ERROR          6u  /* write failed: retain only while reader open or pending retry */

#define SDC_FLUSH_IDLE      0
#define SDC_FLUSH_DONE      1
#define SDC_FLUSH_BUSY      2
#define SDC_FLUSH_ERR       (-1)
#define SDC_FLUSH_TIMEOUT   (-2)
#define SDC_FLUSH_BUSY_MAX_SPINS 64u

#define MODE_OFF            0u
#define MODE_64MB           1u
#define MODE_128MB          2u

struct sdc_slot {
    u32 state;
    u32 blk_count;
    u32 ref_readers;
    u32 seq;
    u64 vol;
    u64 real_fh;
    u64 pos;
    u64 size;
    u64 flush_fh;      /* active incremental flush handle */
    u64 flush_off;     /* current flushed byte offset */
    u16 open_mode;
    u16 open_flag;
    u16 head_blk;
    u16 tail_blk;
    u8 was_read;
    u8 pad[7];
    char path[64];
};

struct sdc_reader {
    u8 in_use;
    u8 slot_idx;
    u8 pad[6];
    u64 pos;
};

struct sdc_state {
    u32 owner_slot;
    u32 mode;          /* 0=OFF, 1=64MB, 2=128MB */
    u32 chunk_opt;     /* 0=512KB, 1=1MB */
    u32 enabled;
    u32 hooks_ok;
    u32 stopping;
    u32 flush_io_busy; /* exclusive owner flag for stage_buf */
    u32 spill_io_busy; /* exclusive owner flag for spill_buf */
    u32 flushing_idx;  /* SDC_MAX_SLOTS when idle */
    u16 last_err_rc;
    u8 fallback_active;
    u8 err_banner;
    u64 slab_id;
    u8 *pool_base;
    u64 pool_bytes;
    u8 *stage_buf;     /* flush-only coalescing buffer */
    u32 stage_cap;
    u8 *spill_buf;     /* spill-only buffer (never shared with flush) */
    u32 spill_cap;
    u8 *blk_base;
    u32 blk_size;
    u32 blk_total;
    u32 blk_used;
    u32 blk_peak;
    u16 free_head;
    u16 next_blk[SDC_MAX_BLOCKS];
    struct sdc_slot slots[SDC_MAX_SLOTS];
    struct sdc_reader readers[SDC_MAX_READERS];
    u32 next_seq;
    /* Telemetry */
    u32 photos_buffered;
    u32 photos_flushed;
    u32 photos_spilled;
    u32 flush_errors;
    u32 ram_read_hits;
    u64 bytes_absorbed;
    u64 bytes_flushed;
};

static const struct s5m2_core_api *g_api;
static struct sdc_state *g_sc;

/* Next-chain pointers filled by Lumen hook_inline / hook_bl */
typedef u64 (*fn_open_t)(u64 vol, u64 *fh, const char *path, u32 mode, u32 flag, void *opt);
typedef u64 (*fn_close_t)(u64 fh, void *opt);
typedef u64 (*fn_read_t)(u64 fh, void *buf, u32 len, u32 *got, u32 flag, void *opt);
typedef u64 (*fn_write_t)(u64 fh, const void *buf, u32 len, u32 *wrote, u32 flag, void *opt);
typedef u64 (*fn_seek_t)(u64 fh, i64 off, u32 whence, u32 flag, void *opt);
typedef u64 (*fn_getpos_t)(u64 fh, u64 *pos, void *opt);
typedef u64 (*fn_rename_t)(u64 vol, const char *oldp, const char *newp, void *opt);
typedef u64 (*fn_delete_t)(u64 vol, const char *path, void *opt);
typedef u64 (*fn_getsize_t)(u64 fh, u64 *sz);
typedef u64 (*fn_scan_t)(u64 a, u64 b, u64 c, u64 d);

static void *next_open;
static void *next_close;
static void *next_read;
static void *next_write;
static void *next_seek;
static void *next_getpos;
static void *next_rename;
static void *next_delete;
static void *next_getsize;
static void *next_scan;

/* ---- Lock primitives (OSAL spinlock #5 on camera; tracked on host) ---- */
#ifdef SDCACHE_HOST
static u32 g_sdc_host_lock_depth = 0u;
static void (*g_sdc_host_busy_yield)(u32 spin) = (void (*)(u32))0;
#endif

static u32 sdc_lock(void)
{
#ifdef SDCACHE_HOST
    g_sdc_host_lock_depth++;
    return 0xC5u;
#else
    return ((u32 (*)(u32))0x11CA376F4ULL)(5u);
#endif
}

static void sdc_unlock(u32 tok)
{
#ifdef SDCACHE_HOST
    (void)tok;
    if (g_sdc_host_lock_depth > 0u) g_sdc_host_lock_depth--;
#else
    ((void (*)(u32, u32))0x11CA36C0CULL)(5u, tok);
#endif
}

static void sdc_busy_yield(u32 spin)
{
#ifdef SDCACHE_HOST
    if (g_sdc_host_busy_yield)
        g_sdc_host_busy_yield(spin);
#else
    (void)spin;
    __asm__ volatile("yield" ::: "memory");
#endif
}

/* ---- Minimal freestanding helpers ---- */
static void sdc_zero(void *dst, u64 n)
{
    volatile u8 *p = (volatile u8 *)dst;
    while (n--)
        *p++ = 0u;
}

static void sdc_copy(void *dst, const void *src, u64 n)
{
    u8 *d = (u8 *)dst;
    const u8 *s = (const u8 *)src;
    while (n--)
        *d++ = *s++;
}

static u32 sdc_strlen(const char *s)
{
    u32 n = 0u;
    if (!s) return 0u;
    while (s[n]) n++;
    return n;
}

static char sdc_up(char c)
{
    return (c >= 'a' && c <= 'z') ? (char)(c - 'a' + 'A') : c;
}

static int sdc_path_eq(const char *a, const char *b)
{
    if (!a || !b || !a[0] || !b[0]) return 0;
    while (*a && *b) {
        char ca = (*a == '/') ? '\\' : sdc_up(*a);
        char cb = (*b == '/') ? '\\' : sdc_up(*b);
        if (ca != cb) return 0;
        a++; b++;
    }
    return *a == 0 && *b == 0;
}

/* Strictly match [X:]\DCIM\<dir>\<file>.{RW2,JPG} */
static int sdc_is_dcim_photo(const char *path)
{
    const char *p = path;
    const char *slash = (const char *)0;
    const char *q;
    u32 len;
    char e0, e1, e2;
    if (!p) return 0;
    if (((p[0] >= 'A' && p[0] <= 'Z') || (p[0] >= 'a' && p[0] <= 'z')) && p[1] == ':')
        p += 2;
    if (*p != '\\' && *p != '/') return 0;
    p++;
    if (sdc_up(p[0]) != 'D' || sdc_up(p[1]) != 'C' ||
        sdc_up(p[2]) != 'I' || sdc_up(p[3]) != 'M')
        return 0;
    p += 4;
    if (*p != '\\' && *p != '/') return 0;
    p++;
    for (q = p; *q; q++) {
        if (*q == '\\' || *q == '/') slash = q;
    }
    if (!slash) return 0;
    p = slash + 1;
    len = sdc_strlen(p);
    if (len < 5u || p[len - 4u] != '.') return 0;
    e0 = sdc_up(p[len - 3u]);
    e1 = sdc_up(p[len - 2u]);
    e2 = sdc_up(p[len - 1u]);
    if (e0 == 'R' && e1 == 'W' && e2 == '2') return 1;
    if (e0 == 'J' && e1 == 'P' && e2 == 'G') return 1;
    return 0;
}

static int sdc_owns_wr(u64 fh, u32 *out_idx)
{
    if ((fh & SDC_FH_MASK) == SDC_FH_WR_BASE) {
        u32 idx = (u32)(fh & 0xFFu);
        if (idx < SDC_MAX_SLOTS) {
            if (out_idx) *out_idx = idx;
            return 1;
        }
    }
    return 0;
}

static int sdc_owns_rd(u64 fh, u32 *out_idx)
{
    if ((fh & SDC_FH_MASK) == SDC_FH_RD_BASE) {
        u32 idx = (u32)(fh & 0xFFu);
        if (idx < SDC_MAX_READERS) {
            if (out_idx) *out_idx = idx;
            return 1;
        }
    }
    return 0;
}

/* ---- Zero-fragmentation 64 KiB block pool ---- */
static void pool_reset_locked(struct sdc_state *sc)
{
    u32 i;
    sc->blk_used = 0u;
    sc->free_head = (sc->blk_total > 0u) ? 0u : SDC_BLOCK_NONE;
    for (i = 0u; i < sc->blk_total; i++) {
        sc->next_blk[i] = (i + 1u < sc->blk_total) ? (u16)(i + 1u) : SDC_BLOCK_NONE;
    }
}

static u16 blk_alloc_locked(struct sdc_state *sc)
{
    u16 b = sc->free_head;
    if (b == SDC_BLOCK_NONE) return SDC_BLOCK_NONE;
    sc->free_head = sc->next_blk[b];
    sc->next_blk[b] = SDC_BLOCK_NONE;
    sc->blk_used++;
    if (sc->blk_used > sc->blk_peak)
        sc->blk_peak = sc->blk_used;
    return b;
}

static void slot_free_blocks_locked(struct sdc_state *sc, struct sdc_slot *s)
{
    u16 b = s->head_blk;
    while (b != SDC_BLOCK_NONE) {
        u16 nxt = sc->next_blk[b];
        sc->next_blk[b] = sc->free_head;
        sc->free_head = b;
        if (sc->blk_used > 0u) sc->blk_used--;
        b = nxt;
    }
    s->head_blk = SDC_BLOCK_NONE;
    s->tail_blk = SDC_BLOCK_NONE;
    s->blk_count = 0u;
}

static void slot_release_if_done_locked(struct sdc_state *sc, struct sdc_slot *s)
{
    if ((s->state == SLOT_FLUSHED || (s->state == SLOT_ERROR && s->was_read != 0u)) &&
        s->ref_readers == 0u) {
        slot_free_blocks_locked(sc, s);
        sdc_zero(s, sizeof(*s));
        s->head_blk = SDC_BLOCK_NONE;
        s->tail_blk = SDC_BLOCK_NONE;
        s->state = SLOT_FREE;
    }
}

static int sdc_evict_one_flushed_locked(struct sdc_state *sc)
{
    u32 i, best_seq = 0xFFFFFFFFu;
    int best = -1;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].state == SLOT_FLUSHED &&
            sc->slots[i].ref_readers == 0u &&
            sc->slots[i].seq < best_seq) {
            best_seq = sc->slots[i].seq;
            best = (int)i;
        }
    }
    if (best < 0)
        return 0;
    slot_free_blocks_locked(sc, &sc->slots[best]);
    sdc_zero(&sc->slots[best], sizeof(sc->slots[best]));
    sc->slots[best].head_blk = SDC_BLOCK_NONE;
    sc->slots[best].tail_blk = SDC_BLOCK_NONE;
    sc->slots[best].state = SLOT_FREE;
    return 1;
}

static void sdc_release_unpinned_flushed_locked(struct sdc_state *sc)
{
    u32 i;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].state == SLOT_FLUSHED && sc->slots[i].ref_readers == 0u) {
            slot_free_blocks_locked(sc, &sc->slots[i]);
            sdc_zero(&sc->slots[i], sizeof(sc->slots[i]));
            sc->slots[i].head_blk = SDC_BLOCK_NONE;
            sc->slots[i].tail_blk = SDC_BLOCK_NONE;
            sc->slots[i].state = SLOT_FREE;
        }
    }
}

static u8 *blk_ptr(struct sdc_state *sc, u16 b)
{
    if (!sc || !sc->blk_base || sc->blk_size == 0u || b >= sc->blk_total)
        return (u8 *)0;
    return sc->blk_base + (u64)b * (u64)sc->blk_size;
}

static u32 slot_read_ram_locked(struct sdc_state *sc, const struct sdc_slot *s,
                                u64 off, u8 *dst, u32 len)
{
    u64 avail;
    u32 skip_blks, blk_off, done = 0u;
    u16 b;
    if (!sc->blk_base || sc->blk_size == 0u || off >= s->size || len == 0u) return 0u;
    avail = s->size - off;
    if ((u64)len > avail) len = (u32)avail;

    skip_blks = (u32)(off / sc->blk_size);
    blk_off = (u32)(off % sc->blk_size);
    b = s->head_blk;
    while (skip_blks > 0u && b != SDC_BLOCK_NONE) {
        b = sc->next_blk[b];
        skip_blks--;
    }
    while (done < len && b != SDC_BLOCK_NONE) {
        u8 *bp = blk_ptr(sc, b);
        u32 take = sc->blk_size - blk_off;
        if (!bp) break;
        if (take > len - done) take = len - done;
        sdc_copy(dst + done, bp + blk_off, take);
        done += take;
        blk_off = 0u;
        b = sc->next_blk[b];
    }
    return done;
}

static int slot_write_ram_locked(struct sdc_state *sc, struct sdc_slot *s,
                                 u64 off, const u8 *src, u32 len)
{
    u64 end_pos;
    u32 need_blks, skip_blks, blk_off, done = 0u;
    u16 b;
    if (len == 0u) return 1;
    if (!sc->blk_base || sc->blk_size == 0u) return 0;
    end_pos = off + (u64)len;
    need_blks = (u32)((end_pos + (u64)sc->blk_size - 1ULL) / (u64)sc->blk_size);

    while (s->blk_count < need_blks) {
        u16 nb = blk_alloc_locked(sc);
        while (nb == SDC_BLOCK_NONE && sdc_evict_one_flushed_locked(sc))
            nb = blk_alloc_locked(sc);
        if (nb == SDC_BLOCK_NONE) return 0;
        if ((u64)s->blk_count * (u64)sc->blk_size < off) {
            u8 *zbp = blk_ptr(sc, nb);
            if (zbp) sdc_zero(zbp, sc->blk_size);
        }
        if (s->tail_blk == SDC_BLOCK_NONE) {
            s->head_blk = nb;
            s->tail_blk = nb;
        } else {
            sc->next_blk[s->tail_blk] = nb;
            s->tail_blk = nb;
        }
        s->blk_count++;
    }

    skip_blks = (u32)(off / sc->blk_size);
    blk_off = (u32)(off % sc->blk_size);
    b = s->head_blk;
    while (skip_blks > 0u && b != SDC_BLOCK_NONE) {
        b = sc->next_blk[b];
        skip_blks--;
    }
    while (done < len && b != SDC_BLOCK_NONE) {
        u8 *bp = blk_ptr(sc, b);
        u32 put = sc->blk_size - blk_off;
        if (!bp) break;
        if (put > len - done) put = len - done;
        sdc_copy(bp + blk_off, src + done, put);
        done += put;
        blk_off = 0u;
        b = sc->next_blk[b];
    }
    if (end_pos > s->size) s->size = end_pos;
    return done == len;
}

static u32 sdc_chunk_bytes(const struct sdc_state *sc)
{
    u32 want = sc->chunk_opt ? (1024u * 1024u) : (512u * 1024u);
    if (want > sc->stage_cap) want = sc->stage_cap;
    return want ? want : 65536u;
}

/* ---- Incremental OSAL-safe flush step (distinguishes IDLE / DONE / BUSY / ERR) ---- */
static int sdc_flush_step_ex(u16 *out_dfs_rc)
{
    struct sdc_state *sc = g_sc;
    u32 tok, idx, chunk, got = 0u, wrote = 0u;
    u64 vol = 0ULL, total = 0ULL, off = 0ULL, fh = 0ULL;
    u16 mode = 0u, flag = 0u, rc = 0u;
    char path[64];
    int need_open = 0, finish = 0;

    if (out_dfs_rc) *out_dfs_rc = 0u;
    if (!sc || !next_open || !next_write || !next_close) return SDC_FLUSH_IDLE;

    tok = sdc_lock();
    if (sc->flush_io_busy) {
        sdc_unlock(tok);
        return SDC_FLUSH_BUSY;
    }
    sc->flush_io_busy = 1u;
    idx = sc->flushing_idx;
    if (idx >= SDC_MAX_SLOTS) {
        /* Pick oldest SLOT_QUEUED in FIFO order */
        u32 best_seq = 0xFFFFFFFFu;
        u32 i;
        for (i = 0u; i < SDC_MAX_SLOTS; i++) {
            if (sc->slots[i].state == SLOT_QUEUED && sc->slots[i].seq < best_seq) {
                best_seq = sc->slots[i].seq;
                idx = i;
            }
        }
        if (idx >= SDC_MAX_SLOTS) {
            sc->flush_io_busy = 0u;
            sdc_unlock(tok);
            return SDC_FLUSH_IDLE;
        }
        sc->slots[idx].state = SLOT_FLUSHING;
        sc->slots[idx].flush_fh = 0ULL;
        sc->slots[idx].flush_off = 0ULL;
        sc->flushing_idx = idx;
        need_open = 1;
    }

    vol = sc->slots[idx].vol;
    mode = sc->slots[idx].open_mode;
    flag = sc->slots[idx].open_flag;
    total = sc->slots[idx].size;
    off = sc->slots[idx].flush_off;
    fh = sc->slots[idx].flush_fh;
    sdc_copy(path, sc->slots[idx].path, sizeof(path));
    chunk = sdc_chunk_bytes(sc);

    if (!need_open && off < total) {
        u32 want = (total - off > (u64)chunk) ? chunk : (u32)(total - off);
        got = slot_read_ram_locked(sc, &sc->slots[idx], off, sc->stage_buf, want);
    }
    sdc_unlock(tok);

    /* Never hold OSAL spinlock during blocking DFS I/O */
    if (need_open) {
        rc = (u16)(((fn_open_t)next_open)(vol, &fh, path, mode, flag, (void *)0) & 0xFFFFu);
        if (rc != 0u || fh == 0ULL) {
            finish = 1;
            if (rc == 0u) rc = 0xA401u;
        } else {
            tok = sdc_lock();
            sc->slots[idx].flush_fh = fh;
            if (total > 0ULL) {
                u32 want = (total > (u64)chunk) ? chunk : (u32)total;
                got = slot_read_ram_locked(sc, &sc->slots[idx], 0ULL, sc->stage_buf, want);
            }
            sdc_unlock(tok);
            if (got > 0u) {
                rc = (u16)(((fn_write_t)next_write)(fh, sc->stage_buf, got, &wrote, 0u, (void *)0) & 0xFFFFu);
                if (rc != 0u || wrote != got) {
                    if (rc == 0u) rc = 0xA401u;
                    finish = 1;
                } else {
                    off += wrote;
                    if (off >= total) finish = 1;
                }
            } else {
                finish = 1;
            }
        }
    } else if (got > 0u) {
        rc = (u16)(((fn_write_t)next_write)(fh, sc->stage_buf, got, &wrote, 0u, (void *)0) & 0xFFFFu);
        if (rc != 0u || wrote != got) {
            if (rc == 0u) rc = 0xA401u;
            finish = 1;
        } else {
            off += wrote;
            if (off >= total) finish = 1;
        }
    } else {
        finish = 1;
    }

    if (finish && fh != 0ULL) {
        u16 crc = (u16)(((fn_close_t)next_close)(fh, (void *)0) & 0xFFFFu);
        if (rc == 0u && crc != 0u) rc = crc;
    }

    tok = sdc_lock();
    if (finish) {
        sc->slots[idx].flush_fh = 0ULL;
        sc->flushing_idx = SDC_MAX_SLOTS;
        if (rc == 0u) {
            sc->slots[idx].flush_off = off;
            sc->photos_flushed++;
            sc->bytes_flushed += off;
            sc->slots[idx].state = SLOT_FLUSHED;
            if (sc->stopping && sc->slots[idx].ref_readers == 0u)
                slot_free_blocks_locked(sc, &sc->slots[idx]);
        } else {
            sc->slots[idx].flush_off = 0ULL;
            sc->slots[idx].state = SLOT_ERROR;
            sc->flush_errors++;
            sc->enabled = 0u;
            sc->fallback_active = 1u;
            sc->err_banner = 1u;
            sc->last_err_rc = rc;
        }
    } else {
        sc->slots[idx].flush_off = off;
    }
    sc->flush_io_busy = 0u;
    sdc_unlock(tok);

    if (out_dfs_rc) *out_dfs_rc = rc;
    return (rc != 0u) ? SDC_FLUSH_ERR : SDC_FLUSH_DONE;
}

static int sdc_flush_step(void)
{
    return sdc_flush_step_ex((u16 *)0);
}

static void sdc_retry_errors(void)
{
    struct sdc_state *sc = g_sc;
    u32 tok, i;
    if (!sc) return;
    tok = sdc_lock();
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].state == SLOT_ERROR) {
            sc->slots[i].state = SLOT_QUEUED;
            sc->slots[i].flush_fh = 0ULL;
            sc->slots[i].flush_off = 0ULL;
        }
    }
    sdc_unlock(tok);
}

static u32 sdc_error_count_locked(const struct sdc_state *sc)
{
    u32 i, n = 0u;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].state == SLOT_ERROR)
            n++;
    }
    return n;
}

static u32 sdc_unflushed_count_locked(const struct sdc_state *sc)
{
    u32 i, n = 0u;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        u32 st = sc->slots[i].state;
        if (st == SLOT_OPEN_WR || st == SLOT_QUEUED ||
            st == SLOT_FLUSHING || st == SLOT_ERROR)
            n++;
    }
    return n;
}

static u32 sdc_active_readers_locked(const struct sdc_state *sc)
{
    u32 i, n = 0u;
    for (i = 0u; i < SDC_MAX_READERS; i++) {
        if (sc->readers[i].in_use)
            n++;
    }
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].ref_readers > 0u)
            n += sc->slots[i].ref_readers;
    }
    return n;
}

static u32 sdc_pool_in_use_locked(const struct sdc_state *sc)
{
    u32 i;
    if (sdc_unflushed_count_locked(sc) > 0u) return 1u;
    if (sdc_active_readers_locked(sc) > 0u) return 1u;
    if (sc->blk_used > 0u) return 1u;
    if (sc->flush_io_busy != 0u || sc->spill_io_busy != 0u) return 1u;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].state == SLOT_SPILLED)
            return 1u;
    }
    return 0u;
}

static int sdc_drain_all_sync_ex(u16 *out_dfs_rc)
{
    struct sdc_state *sc = g_sc;
    u32 work_steps = 0u, busy_spins = 0u;
    if (out_dfs_rc) *out_dfs_rc = 0u;
    if (!sc) return 0;

    while (work_steps < 4096u) {
        u16 dfs_rc = 0u;
        int st = sdc_flush_step_ex(&dfs_rc);
        if (st == SDC_FLUSH_IDLE) {
            u32 tok = sdc_lock();
            u32 errs = sdc_error_count_locked(sc);
            u32 pend = sdc_unflushed_count_locked(sc);
            u16 last_rc = sc->last_err_rc;
            sdc_unlock(tok);
            if (errs > 0u) {
                if (out_dfs_rc) *out_dfs_rc = last_rc ? last_rc : 0xA401u;
                return SDC_FLUSH_ERR;
            }
            if (pend > 0u) {
                /* e.g. SLOT_OPEN_WR still held open by writer */
                if (out_dfs_rc) *out_dfs_rc = 0xA403u;
                return SDC_FLUSH_ERR;
            }
            return 0;
        }
        if (st == SDC_FLUSH_DONE) {
            busy_spins = 0u;
            work_steps++;
            continue;
        }
        if (st == SDC_FLUSH_ERR) {
            if (out_dfs_rc) *out_dfs_rc = dfs_rc ? dfs_rc : 0xA401u;
            return SDC_FLUSH_ERR;
        }
        if (st == SDC_FLUSH_BUSY) {
            if (busy_spins >= SDC_FLUSH_BUSY_MAX_SPINS) {
                if (out_dfs_rc) *out_dfs_rc = 0xA403u;
                return SDC_FLUSH_TIMEOUT;
            }
            /* Wait boundedly WITHOUT holding sdc_lock() to avoid deadlock */
            sdc_busy_yield(busy_spins);
            busy_spins++;
            continue;
        }
    }
    if (out_dfs_rc) *out_dfs_rc = 0xA403u;
    return SDC_FLUSH_TIMEOUT;
}

static int sdc_drain_all_sync(void)
{
    return sdc_drain_all_sync_ex((u16 *)0);
}

/* Spill an active SLOT_OPEN_WR to real synchronous SD write if RAM pool fills up.
 * Uses physically isolated spill_buf (never touches async flush stage_buf). */
static u16 sdc_spill_slot(u32 idx, const void *extra_buf, u32 extra_len, u32 *wrote_out)
{
    struct sdc_state *sc = g_sc;
    u32 tok, chunk;
    u64 vol, total, pos, off = 0ULL, real_fh = 0ULL;
    u16 mode, flag, rc;
    char path[64];

    tok = sdc_lock();
    if (sc->spill_io_busy || !sc->spill_buf || sc->spill_cap == 0u) {
        sdc_unlock(tok);
        return 0xA403u;
    }
    sc->spill_io_busy = 1u;
    vol = sc->slots[idx].vol;
    mode = sc->slots[idx].open_mode;
    flag = sc->slots[idx].open_flag;
    total = sc->slots[idx].size;
    pos = sc->slots[idx].pos;
    sdc_copy(path, sc->slots[idx].path, sizeof(path));
    chunk = sc->spill_cap;
    sdc_unlock(tok);

    rc = (u16)(((fn_open_t)next_open)(vol, &real_fh, path, mode, flag, (void *)0) & 0xFFFFu);
    if (rc != 0u || real_fh == 0ULL) {
        tok = sdc_lock(); sc->spill_io_busy = 0u; sdc_unlock(tok);
        return rc ? rc : 0xA401u;
    }

    while (off < total) {
        u32 want = (total - off > (u64)chunk) ? chunk : (u32)(total - off);
        u32 got, w = 0u;
        tok = sdc_lock();
        got = slot_read_ram_locked(sc, &sc->slots[idx], off, sc->spill_buf, want);
        sdc_unlock(tok);
        if (got == 0u) break;
        rc = (u16)(((fn_write_t)next_write)(real_fh, sc->spill_buf, got, &w, 0u, (void *)0) & 0xFFFFu);
        if (rc != 0u || w != got) {
            (void)((fn_close_t)next_close)(real_fh, (void *)0);
            tok = sdc_lock(); sc->spill_io_busy = 0u; sdc_unlock(tok);
            return rc ? rc : 0xA401u;
        }
        off += w;
    }

    if (pos != total && next_seek) {
        rc = (u16)(((fn_seek_t)next_seek)(real_fh, (i64)pos, 0u, 0u, (void *)0) & 0xFFFFu);
        if (rc != 0u) {
            (void)((fn_close_t)next_close)(real_fh, (void *)0);
            tok = sdc_lock(); sc->spill_io_busy = 0u; sdc_unlock(tok);
            return rc;
        }
    }

    {
        u32 extra_w = 0u;
        if (extra_len > 0u) {
            rc = (u16)(((fn_write_t)next_write)(real_fh, extra_buf, extra_len, &extra_w, 0u, (void *)0) & 0xFFFFu);
            if (rc != 0u) {
                (void)((fn_close_t)next_close)(real_fh, (void *)0);
                tok = sdc_lock(); sc->spill_io_busy = 0u; sdc_unlock(tok);
                return rc;
            }
        }
        if (wrote_out) *wrote_out = extra_w;
    }

    tok = sdc_lock();
    slot_free_blocks_locked(sc, &sc->slots[idx]);
    sc->slots[idx].real_fh = real_fh;
    sc->slots[idx].state = SLOT_SPILLED;
    sc->photos_spilled++;
    sc->spill_io_busy = 0u;
    sdc_unlock(tok);
    return 0u;
}

static int find_slot_by_vol_path_locked(const struct sdc_state *sc, u64 vol, const char *path)
{
    u32 i;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (sc->slots[i].state != SLOT_FREE &&
            sc->slots[i].vol == vol &&
            sdc_path_eq(sc->slots[i].path, path))
            return (int)i;
    }
    return -1;
}

static void flush_or_invalidate_path(u64 vol, const char *path, int invalidate)
{
    struct sdc_state *sc = g_sc;
    u32 tok;
    int hit, need_drain = 0;
    if (!sc || !path || !sdc_is_dcim_photo(path)) return;
    tok = sdc_lock();
    hit = find_slot_by_vol_path_locked(sc, vol, path);
    if (hit >= 0) {
        u32 st = sc->slots[hit].state;
        if (st == SLOT_QUEUED || st == SLOT_FLUSHING)
            need_drain = 1;
    }
    sdc_unlock(tok);
    if (need_drain)
        (void)sdc_drain_all_sync();
    if (invalidate) {
        tok = sdc_lock();
        hit = find_slot_by_vol_path_locked(sc, vol, path);
        if (hit >= 0 && sc->slots[hit].state == SLOT_FLUSHED) {
            if (sc->slots[hit].ref_readers == 0u) {
                slot_free_blocks_locked(sc, &sc->slots[hit]);
                sdc_zero(&sc->slots[hit], sizeof(sc->slots[hit]));
                sc->slots[hit].head_blk = SDC_BLOCK_NONE;
                sc->slots[hit].tail_blk = SDC_BLOCK_NONE;
                sc->slots[hit].state = SLOT_FREE;
            } else {
                sc->slots[hit].path[0] = '\0';
                sc->slots[hit].was_read = 1u;
            }
        }
        sdc_unlock(tok);
    }
}

/* ---- DFS Hook handlers ---- */
static u64 hook_dfs_open(u64 vol, u64 *fh_out, const char *path, u32 mode, u32 flag, void *opt)
{
    struct sdc_state *sc = g_sc;
    if (!sc || !sc->enabled || !path || !fh_out || !sdc_is_dcim_photo(path))
        return ((fn_open_t)next_open)(vol, fh_out, path, mode, flag, opt);

    /* Write/create mode (bit 0 == 1) -> allocate RAM slot */
    if ((mode & 1u) != 0u) {
        u32 tok = sdc_lock();
        int free_idx = -1, existing;
        u32 i;
        existing = find_slot_by_vol_path_locked(sc, vol, path);
        if (existing >= 0) {
            if (sc->slots[existing].state == SLOT_FLUSHED &&
                sc->slots[existing].ref_readers == 0u) {
                slot_free_blocks_locked(sc, &sc->slots[existing]);
                sdc_zero(&sc->slots[existing], sizeof(sc->slots[existing]));
                sc->slots[existing].head_blk = SDC_BLOCK_NONE;
                sc->slots[existing].tail_blk = SDC_BLOCK_NONE;
                sc->slots[existing].state = SLOT_FREE;
            } else {
                sdc_unlock(tok);
                return ((fn_open_t)next_open)(vol, fh_out, path, mode, flag, opt);
            }
        }
        for (i = 0u; i < SDC_MAX_SLOTS; i++) {
            if (sc->slots[i].state == SLOT_FREE) {
                free_idx = (int)i;
                break;
            }
        }
        if (free_idx < 0 && sdc_evict_one_flushed_locked(sc)) {
            for (i = 0u; i < SDC_MAX_SLOTS; i++) {
                if (sc->slots[i].state == SLOT_FREE) {
                    free_idx = (int)i;
                    break;
                }
            }
        }
        if (free_idx >= 0) {
            struct sdc_slot *s = &sc->slots[free_idx];
            u32 plen = sdc_strlen(path);
            if (plen >= sizeof(s->path)) plen = (u32)sizeof(s->path) - 1u;
            sdc_zero(s, sizeof(*s));
            s->state = SLOT_OPEN_WR;
            s->vol = vol;
            s->open_mode = (u16)mode;
            s->open_flag = (u16)flag;
            s->head_blk = SDC_BLOCK_NONE;
            s->tail_blk = SDC_BLOCK_NONE;
            s->seq = ++sc->next_seq;
            sdc_copy(s->path, path, plen);
            s->path[plen] = '\0';
            *fh_out = SDC_FH_WR_BASE | (u64)(u32)free_idx;
            sdc_unlock(tok);
            return 0ULL;
        }
        sdc_unlock(tok);
        return ((fn_open_t)next_open)(vol, fh_out, path, mode, flag, opt);
    }

    /* Read mode -> Read-After-Write RAM hit ONLY when BOTH vol and path match */
    {
        u32 tok = sdc_lock();
        int sidx = find_slot_by_vol_path_locked(sc, vol, path);
        if (sidx >= 0 && sc->slots[sidx].state != SLOT_SPILLED &&
            sc->slots[sidx].state != SLOT_ERROR) {
            u32 r;
            for (r = 0u; r < SDC_MAX_READERS; r++) {
                if (!sc->readers[r].in_use) {
                    sc->readers[r].in_use = 1u;
                    sc->readers[r].slot_idx = (u8)sidx;
                    sc->readers[r].pos = 0ULL;
                    sc->slots[sidx].ref_readers++;
                    sc->slots[sidx].was_read = 1u;
                    sc->ram_read_hits++;
                    *fh_out = SDC_FH_RD_BASE | (u64)r;
                    sdc_unlock(tok);
                    return 0ULL;
                }
            }
        }
        sdc_unlock(tok);
    }
    return ((fn_open_t)next_open)(vol, fh_out, path, mode, flag, opt);
}

static u64 hook_dfs_write(u64 fh, const void *buf, u32 len, u32 *wrote_out, u32 flag, void *opt)
{
    struct sdc_state *sc = g_sc;
    u32 idx = 0u;
    if (!sc || !sdc_owns_wr(fh, &idx))
        return ((fn_write_t)next_write)(fh, buf, len, wrote_out, flag, opt);

    u32 tok = sdc_lock();
    struct sdc_slot *s = &sc->slots[idx];
    if (s->state == SLOT_SPILLED) {
        u64 real_fh = s->real_fh;
        sdc_unlock(tok);
        return ((fn_write_t)next_write)(real_fh, buf, len, wrote_out, flag, opt);
    }
    if (s->state != SLOT_OPEN_WR) {
        sdc_unlock(tok);
        return 0xA401ULL;
    }
    if (slot_write_ram_locked(sc, s, s->pos, (const u8 *)buf, len)) {
        s->pos += (u64)len;
        sc->bytes_absorbed += (u64)len;
        sdc_unlock(tok);
        if (wrote_out) *wrote_out = len;
        return 0ULL;
    }
    sdc_unlock(tok);
    /* RAM pool full -> seamless Spill-to-SD */
    return (u64)sdc_spill_slot(idx, buf, len, wrote_out);
}

static u64 hook_dfs_read(u64 fh, void *buf, u32 len, u32 *got_out, u32 flag, void *opt)
{
    struct sdc_state *sc = g_sc;
    u32 idx = 0u;
    if (!sc) return ((fn_read_t)next_read)(fh, buf, len, got_out, flag, opt);

    if (sdc_owns_rd(fh, &idx)) {
        u32 tok = sdc_lock();
        if (!sc->readers[idx].in_use) {
            sdc_unlock(tok);
            return 0xA401ULL;
        }
        u8 sidx = sc->readers[idx].slot_idx;
        u32 got = slot_read_ram_locked(sc, &sc->slots[sidx], sc->readers[idx].pos, (u8 *)buf, len);
        sc->readers[idx].pos += (u64)got;
        sdc_unlock(tok);
        if (got_out) *got_out = got;
        return 0ULL;
    }
    if (sdc_owns_wr(fh, &idx)) {
        u32 tok = sdc_lock();
        struct sdc_slot *s = &sc->slots[idx];
        if (s->state == SLOT_SPILLED) {
            u64 real_fh = s->real_fh;
            sdc_unlock(tok);
            return ((fn_read_t)next_read)(real_fh, buf, len, got_out, flag, opt);
        }
        u32 got = slot_read_ram_locked(sc, s, s->pos, (u8 *)buf, len);
        s->pos += (u64)got;
        sdc_unlock(tok);
        if (got_out) *got_out = got;
        return 0ULL;
    }
    return ((fn_read_t)next_read)(fh, buf, len, got_out, flag, opt);
}

static u64 hook_dfs_seek(u64 fh, i64 off, u32 whence, u32 flag, void *opt)
{
    struct sdc_state *sc = g_sc;
    u32 idx = 0u;
    if (!sc) return ((fn_seek_t)next_seek)(fh, off, whence, flag, opt);

    if (sdc_owns_rd(fh, &idx)) {
        u32 tok = sdc_lock();
        if (!sc->readers[idx].in_use) { sdc_unlock(tok); return 0xA401ULL; }
        u64 sz = sc->slots[sc->readers[idx].slot_idx].size;
        i64 base = (whence == 0u) ? 0 : (whence == 1u) ? (i64)sc->readers[idx].pos : (i64)sz;
        i64 np = base + off;
        if (np < 0) np = 0;
        sc->readers[idx].pos = (u64)np;
        sdc_unlock(tok);
        return 0ULL;
    }
    if (sdc_owns_wr(fh, &idx)) {
        u32 tok = sdc_lock();
        struct sdc_slot *s = &sc->slots[idx];
        if (s->state == SLOT_SPILLED) {
            u64 real_fh = s->real_fh;
            sdc_unlock(tok);
            return ((fn_seek_t)next_seek)(real_fh, off, whence, flag, opt);
        }
        i64 base = (whence == 0u) ? 0 : (whence == 1u) ? (i64)s->pos : (i64)s->size;
        i64 np = base + off;
        if (np < 0) np = 0;
        s->pos = (u64)np;
        sdc_unlock(tok);
        return 0ULL;
    }
    return ((fn_seek_t)next_seek)(fh, off, whence, flag, opt);
}

static u64 hook_dfs_getpos(u64 fh, u64 *pos_out, void *opt)
{
    struct sdc_state *sc = g_sc;
    u32 idx = 0u;
    if (!sc || !pos_out) return ((fn_getpos_t)next_getpos)(fh, pos_out, opt);

    if (sdc_owns_rd(fh, &idx)) {
        u32 tok = sdc_lock();
        *pos_out = sc->readers[idx].pos;
        sdc_unlock(tok);
        return 0ULL;
    }
    if (sdc_owns_wr(fh, &idx)) {
        u32 tok = sdc_lock();
        if (sc->slots[idx].state == SLOT_SPILLED) {
            u64 real_fh = sc->slots[idx].real_fh;
            sdc_unlock(tok);
            return ((fn_getpos_t)next_getpos)(real_fh, pos_out, opt);
        }
        *pos_out = sc->slots[idx].pos;
        sdc_unlock(tok);
        return 0ULL;
    }
    return ((fn_getpos_t)next_getpos)(fh, pos_out, opt);
}

static u64 hook_dfs_getsize(u64 fh, u64 *sz_out)
{
    struct sdc_state *sc = g_sc;
    u32 idx = 0u;
    if (!sc || !sz_out) return ((fn_getsize_t)next_getsize)(fh, sz_out);

    if (sdc_owns_rd(fh, &idx)) {
        u32 tok = sdc_lock();
        *sz_out = sc->slots[sc->readers[idx].slot_idx].size;
        sdc_unlock(tok);
        return 0ULL;
    }
    if (sdc_owns_wr(fh, &idx)) {
        u32 tok = sdc_lock();
        if (sc->slots[idx].state == SLOT_SPILLED) {
            u64 real_fh = sc->slots[idx].real_fh;
            sdc_unlock(tok);
            return ((fn_getsize_t)next_getsize)(real_fh, sz_out);
        }
        *sz_out = sc->slots[idx].size;
        sdc_unlock(tok);
        return 0ULL;
    }
    return ((fn_getsize_t)next_getsize)(fh, sz_out);
}

static u64 hook_dfs_close(u64 fh, void *opt)
{
    struct sdc_state *sc = g_sc;
    u32 idx = 0u;
    if (!sc) return ((fn_close_t)next_close)(fh, opt);

    if (sdc_owns_rd(fh, &idx)) {
        u32 tok = sdc_lock();
        if (sc->readers[idx].in_use) {
            u8 sidx = sc->readers[idx].slot_idx;
            sc->readers[idx].in_use = 0u;
            if (sc->slots[sidx].ref_readers > 0u)
                sc->slots[sidx].ref_readers--;
            slot_release_if_done_locked(sc, &sc->slots[sidx]);
        }
        sdc_unlock(tok);
        return 0ULL;
    }
    if (sdc_owns_wr(fh, &idx)) {
        u32 tok = sdc_lock();
        struct sdc_slot *s = &sc->slots[idx];
        if (s->state == SLOT_SPILLED) {
            u64 real_fh = s->real_fh;
            sdc_zero(s, sizeof(*s));
            s->head_blk = SDC_BLOCK_NONE;
            s->tail_blk = SDC_BLOCK_NONE;
            s->state = SLOT_FREE;
            sdc_unlock(tok);
            return ((fn_close_t)next_close)(real_fh, opt);
        }
        if (s->state == SLOT_OPEN_WR) {
            u16 dfs_rc = 0u;
            int drc;
            s->state = SLOT_QUEUED;
            sc->photos_buffered++;
            sdc_unlock(tok);
            /* Unsafe async close-ack disabled: flush coalesced chunks synchronously
             * to SD BEFORE returning 0; propagate any error and fall back to sync
             * write-through. */
            drc = sdc_drain_all_sync_ex(&dfs_rc);
            if (drc != 0) {
                tok = sdc_lock();
                if (s->state != SLOT_ERROR)
                    sc->flush_errors++;
                sc->enabled = 0u;
                sc->fallback_active = 1u;
                sc->err_banner = 1u;
                sc->last_err_rc = dfs_rc ? dfs_rc : 0xA401u;
                if (s->ref_readers == 0u) {
                    slot_free_blocks_locked(sc, s);
                    sdc_zero(s, sizeof(*s));
                    s->head_blk = SDC_BLOCK_NONE;
                    s->tail_blk = SDC_BLOCK_NONE;
                    s->state = SLOT_FREE;
                } else {
                    s->state = SLOT_ERROR;
                    s->was_read = 1u;
                }
                sdc_unlock(tok);
                return (u64)(dfs_rc ? dfs_rc : 0xA401u);
            }
            return 0ULL;
        }
        sdc_unlock(tok);
        return 0ULL;
    }
    return ((fn_close_t)next_close)(fh, opt);
}

static u64 hook_dfs_delete(u64 vol, const char *path, void *opt)
{
    flush_or_invalidate_path(vol, path, 1);
    return ((fn_delete_t)next_delete)(vol, path, opt);
}

static u64 hook_dfs_rename(u64 vol, const char *oldp, const char *newp, void *opt)
{
    flush_or_invalidate_path(vol, oldp, 1);
    flush_or_invalidate_path(vol, newp, 1);
    return ((fn_rename_t)next_rename)(vol, oldp, newp, opt);
}

static u64 hook_scan_tick(u64 a, u64 b, u64 c, u64 d)
{
    u64 ret = ((fn_scan_t)next_scan)(a, b, c, d);
    if (g_sc && !g_sc->stopping)
        (void)sdc_flush_step();
    return ret;
}

/* ---- Slab allocation / mode switching ---- */
static int sdc_apply_mode(u32 new_mode)
{
    struct sdc_state *sc = g_sc;
    u32 prev_enabled, tok, in_use;
    u16 dfs_rc = 0u;
    int drc;
    if (!sc || !g_api) return -1;
    if (new_mode > MODE_128MB) new_mode = MODE_OFF;
    if (new_mode == sc->mode && ((new_mode == MODE_OFF) == (sc->enabled == 0u)))
        return 0;

    /* Drain queued work and verify NO active readers, open handles, busy flags,
     * or dirty/error slots remain before freeing or resetting the pool. */
    tok = sdc_lock();
    prev_enabled = sc->enabled;
    sc->enabled = 0u;
    sdc_unlock(tok);

    drc = sdc_drain_all_sync_ex(&dfs_rc);
    tok = sdc_lock();
    sdc_release_unpinned_flushed_locked(sc);
    in_use = sdc_pool_in_use_locked(sc);
    if (drc != 0 || in_use > 0u) {
        if (sdc_error_count_locked(sc) == 0u && !sc->fallback_active && !sc->stopping)
            sc->enabled = prev_enabled;
        sdc_unlock(tok);
        return -4;
    }
    sdc_unlock(tok);

    if (sc->slab_id) {
        if (g_api->api_ver >= 12u && g_api->smu_slab_free)
            (void)g_api->smu_slab_free(sc->owner_slot, sc->slab_id);
        sc->slab_id = 0ULL;
        sc->pool_base = (u8 *)0;
        sc->pool_bytes = 0ULL;
        sc->stage_buf = (u8 *)0;
        sc->spill_buf = (u8 *)0;
        sc->blk_base = (u8 *)0;
        sc->blk_total = 0u;
    }

    if (new_mode == MODE_OFF) {
        sc->mode = MODE_OFF;
        sc->fallback_active = 0u;
        sc->err_banner = 0u;
        return 0;
    }

    if (!sc->hooks_ok || g_api->api_ver < 12u || !g_api->smu_slab_alloc) {
        sc->mode = MODE_OFF;
        return -2;
    }

    {
        u64 data_bytes = (new_mode == MODE_128MB)
                             ? (128ULL * 1024ULL * 1024ULL)
                             : (64ULL * 1024ULL * 1024ULL);
        u64 want_pool = data_bytes + (u64)SDC_OVERHEAD_BYTES;
        u64 va = 0ULL, id = 0ULL;
        if (g_api->smu_slab_alloc(sc->owner_slot, want_pool, &va, &id) != 0 || !va || !id) {
            sc->mode = MODE_OFF;
            return -3;
        }
        sc->slab_id = id;
        sc->pool_base = (u8 *)va;
        sc->pool_bytes = want_pool;
        sc->stage_buf = sc->pool_base;
        sc->stage_cap = SDC_STAGE_BYTES;
        sc->spill_buf = sc->pool_base + SDC_STAGE_BYTES;
        sc->spill_cap = SDC_SPILL_BYTES;
        sc->blk_base = sc->pool_base + SDC_OVERHEAD_BYTES;
        sc->blk_size = SDC_BLK_BYTES;
        sc->blk_total = (u32)(data_bytes / SDC_BLK_BYTES);
        if (sc->blk_total > SDC_MAX_BLOCKS) sc->blk_total = SDC_MAX_BLOCKS;
        pool_reset_locked(sc);
        sc->mode = new_mode;
        sc->enabled = 1u;
        sc->fallback_active = 0u;
        sc->err_banner = 0u;
    }
    return 0;
}

/* ---- Lumen Core ABI v11 Four-Category OSD & Viewfinder HUD ---- */
static int sdc_is_zh(void)
{
#ifdef SDCACHE_HOST
    return 0;
#else
    return (*(const volatile u32 *)VA_FDL_CUR_LANG_ID == 2u) ? 1 : 0;
#endif
}

static u32 sdc_error_count(void)
{
    u32 i, n = 0u;
    if (!g_sc) return 0u;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        if (g_sc->slots[i].state == SLOT_ERROR)
            n++;
    }
    return n;
}

static u32 sdc_pending_count(void)
{
    u32 i, n = 0u;
    if (!g_sc) return 0u;
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        u32 st = g_sc->slots[i].state;
        if (st == SLOT_OPEN_WR || st == SLOT_QUEUED || st == SLOT_FLUSHING)
            n++;
    }
    return n;
}

static u32 u32_to_u16(u16 *out, u32 max_ch, u32 v)
{
    u16 tmp[12];
    u32 n = 0u, i;
    if (max_ch == 0u) return 0u;
    if (v == 0u) { out[0] = '0'; return 1u; }
    while (v > 0u && n < 12u) {
        tmp[n++] = (u16)('0' + (v % 10u));
        v /= 10u;
    }
    for (i = 0u; i < n && i < max_ch; i++)
        out[i] = tmp[n - 1u - i];
    return i;
}

static u32 append_ascii_u16(u16 *out, u32 pos, u32 max_ch, const char *s)
{
    while (*s && pos + 1u < max_ch)
        out[pos++] = (u16)(u8)*s++;
    out[pos] = 0u;
    return pos;
}

static const u16 k_title_en[] = u"Burst RAM Cache";
static const u16 k_title_zh[] = u"\x8FDE\x62CD RAM \x7F13\x5B58";
static const u16 k_row0_en[]  = u"Cache Pool Size";
static const u16 k_row0_zh[]  = u"\x7F13\x5B58\x5BB9\x91CF";
static const u16 k_row1_en[]  = u"Coalesce Chunk";
static const u16 k_row1_zh[]  = u"\x805A\x5408\x5199\x5757";
static const u16 k_row2_en[]  = u"Flush Queue Now";
static const u16 k_row2_zh[]  = u"\x7ACB\x5373\x843D\x76D8 (Drain)";
static const u16 k_row3_en[]  = u"Status";
static const u16 k_row3_zh[]  = u"\x8FD0\x884C\x7EDF\x8BA1";

static const u16 k_opt_off[]   = u"OFF";
static const u16 k_opt_64m[]   = u"64 MB";
static const u16 k_opt_128m[]  = u"128 MB";
static const u16 *const k_mode_opts[3] = { k_opt_off, k_opt_64m, k_opt_128m };

static const u16 k_opt_512k[]  = u"512 KB";
static const u16 k_opt_1m[]    = u"1 MB";
static const u16 *const k_chunk_opts[2] = { k_opt_512k, k_opt_1m };

static const u16 k_act_run[]   = u"SET";
static u16 g_stat_buf[64];

static u32 osd_get_count(void) { return 4u; }

static int osd_get_item(u32 idx, struct s5m2_osd_item_view *out)
{
    int zh = sdc_is_zh();
    if (!out || !g_sc) return -1;
    if (idx == 0u) {
        out->name_u16 = zh ? k_row0_zh : k_row0_en;
        out->val_u16 = k_mode_opts[g_sc->mode <= 2u ? g_sc->mode : 0u];
        out->val_kind = S5M2_OSD_VAL_PRESET;
        out->is_on = (u8)(g_sc->enabled != 0u);
        out->option_count = 3u;
        out->current_option = g_sc->mode;
        out->options = k_mode_opts;
        return 0;
    }
    if (idx == 1u) {
        out->name_u16 = zh ? k_row1_zh : k_row1_en;
        out->val_u16 = k_chunk_opts[g_sc->chunk_opt ? 1u : 0u];
        out->val_kind = S5M2_OSD_VAL_PRESET;
        out->is_on = 1u;
        out->option_count = 2u;
        out->current_option = g_sc->chunk_opt ? 1u : 0u;
        out->options = k_chunk_opts;
        return 0;
    }
    if (idx == 2u) {
        out->name_u16 = zh ? k_row2_zh : k_row2_en;
        out->val_u16 = k_act_run;
        out->val_kind = S5M2_OSD_VAL_ACTION;
        out->is_on = (u8)(sdc_pending_count() > 0u);
        return 0;
    }
    if (idx == 3u) {
        u32 pos = 0u;
        pos = append_ascii_u16(g_stat_buf, pos, 64u, "Q:");
        pos += u32_to_u16(g_stat_buf + pos, 64u - pos, sdc_pending_count());
        pos = append_ascii_u16(g_stat_buf, pos, 64u, " OK:");
        pos += u32_to_u16(g_stat_buf + pos, 64u - pos, g_sc->photos_flushed);
        pos = append_ascii_u16(g_stat_buf, pos, 64u, " HIT:");
        pos += u32_to_u16(g_stat_buf + pos, 64u - pos, g_sc->ram_read_hits);
        g_stat_buf[pos] = 0u;
        out->name_u16 = zh ? k_row3_zh : k_row3_en;
        out->val_u16 = g_stat_buf;
        out->val_kind = S5M2_OSD_VAL_INFO;
        return 0;
    }
    return -1;
}

static int osd_on_action(u32 idx, u32 action_kind)
{
    if (!g_sc || !g_api) return -1;
    if (idx == 0u) {
        u32 next_mode = g_sc->mode;
        if (action_kind >= S5M2_OSD_ACT_SELECT)
            next_mode = action_kind - S5M2_OSD_ACT_SELECT;
        else if (action_kind == S5M2_OSD_ACT_TOGGLE)
            next_mode = (g_sc->mode + 1u) % 3u;
        else if (action_kind == S5M2_OSD_ACT_RESET)
            next_mode = MODE_OFF;
        if (sdc_apply_mode(next_mode) == 0) {
            (void)g_api->kv_set_u32_ns(SDC_NS, "mode", g_sc->mode);
            (void)g_api->kv_flush();
            return 0;
        }
        return -1;
    }
    if (idx == 1u) {
        u32 next_c = g_sc->chunk_opt;
        if (action_kind >= S5M2_OSD_ACT_SELECT)
            next_c = (action_kind - S5M2_OSD_ACT_SELECT) ? 1u : 0u;
        else if (action_kind == S5M2_OSD_ACT_TOGGLE)
            next_c ^= 1u;
        g_sc->chunk_opt = next_c;
        (void)g_api->kv_set_u32_ns(SDC_NS, "chunk", g_sc->chunk_opt);
        (void)g_api->kv_flush();
        return 0;
    }
    if (idx == 2u && action_kind == S5M2_OSD_ACT_TOGGLE) {
        int drc;
        sdc_retry_errors();
        drc = sdc_drain_all_sync();
        if (drc != 0)
            return -1;
        g_sc->err_banner = 0u;
        g_sc->fallback_active = 0u;
        if (g_sc->mode != MODE_OFF && g_sc->blk_base != (u8 *)0 &&
            g_sc->blk_total > 0u && !g_sc->stopping)
            g_sc->enabled = 1u;
        return 0;
    }
    return 0;
}

static u32 osd_get_active_count(void)
{
    return (g_sc && g_sc->enabled) ? 1u : 0u;
}

static int osd_format_hud(u16 *out_u16, u32 max_chars, u32 *out_dot, u32 *out_txt)
{
    u32 pend, errs, pos = 0u, used_mb;
    if (!g_sc || !out_u16 || max_chars < 16u)
        return 0;
    errs = sdc_error_count();
    if (errs == 0u && g_sc->err_banner != 0u)
        errs = g_sc->flush_errors ? g_sc->flush_errors : 1u;
    if (errs > 0u) {
        pos = append_ascii_u16(out_u16, pos, max_chars, "SD ERR:");
        pos += u32_to_u16(out_u16 + pos, max_chars - pos, errs);
        out_u16[pos] = 0u;
        if (out_dot) *out_dot = S5M2_HUD_DOT(0xffu);
        if (out_txt) *out_txt = S5M2_HUD_TEXT;
        return 1;
    }
    if (!g_sc->enabled)
        return 0;
    pend = sdc_pending_count();
    if (pend == 0u) return 0; /* Hide HUD when idle */
    used_mb = (g_sc->blk_used * g_sc->blk_size) / (1024u * 1024u);
    pos = append_ascii_u16(out_u16, pos, max_chars, "BUF:");
    pos += u32_to_u16(out_u16 + pos, max_chars - pos, pend);
    pos = append_ascii_u16(out_u16, pos, max_chars, " (");
    pos += u32_to_u16(out_u16 + pos, max_chars - pos, used_mb);
    pos = append_ascii_u16(out_u16, pos, max_chars, "M)");
    out_u16[pos] = 0u;
    if (out_dot) *out_dot = S5M2_HUD_DOT(0xffu);
    if (out_txt) *out_txt = S5M2_HUD_TEXT;
    return 1;
}

static const struct s5m2_osd_page_desc k_page_desc = {
    .tab_title = k_title_en,
    .tab_sub = (const u16 *)0,
    .get_count = osd_get_count,
    .get_item = osd_get_item,
    .on_action = osd_on_action,
    .get_active_count = osd_get_active_count,
    .get_status_pill = (void (*)(u16 *, u32, u32 *))0,
};

static const struct s5m2_osd_hud_desc k_hud_desc = {
    .format_hud = osd_format_hud,
};

static const struct s5m2_osd_mount k_mounts[1] = {
    {
        .category = S5M2_OSD_SHOOT,
        .kind = S5M2_OSD_SUBPAGE,
        .order = 35u,
        .first = 0u,
        .count = 4u,
        .icon = S5M2_ICON_BURST,
        .layout = S5M2_OSD_AUTO,
        .summary = S5M2_OSD_SUMMARY_VALUE,
        .flags = 0u,
        .disabled_kind = S5M2_OSD_VAL_INFO,
        .style_count = 0u,
        .styles = (const struct s5m2_osd_row_style *)0,
        .title = { k_title_en, k_title_zh },
        .note = { (const u16 *)0, (const u16 *)0 },
        .reset = (const struct s5m2_osd_reset *)0,
        .requires_plugin = (const char *)0,
    },
};

/* ---- Plugin lifecycle ---- */
static void sdc_release_slab_now(struct sdc_state *sc)
{
    if (sc->slab_id && g_api && g_api->api_ver >= 12u && g_api->smu_slab_free)
        (void)g_api->smu_slab_free(sc->owner_slot, sc->slab_id);
    sc->slab_id = 0ULL;
    sc->pool_base = (u8 *)0;
    sc->pool_bytes = 0ULL;
    sc->stage_buf = (u8 *)0;
    sc->spill_buf = (u8 *)0;
    sc->blk_base = (u8 *)0;
    sc->blk_total = 0u;
}

static int sdc_deinit_ex(u32 reason)
{
    u32 tok, rem, in_use, i;
    u16 dfs_rc = 0u;
    int drc = 0;
    if (!g_sc) return 0;

    if (reason == S5M2_DEINIT_PRE_FLUSH) {
        g_sc->enabled = 0u;
        sdc_retry_errors();
        drc = sdc_drain_all_sync_ex(&dfs_rc);
        tok = sdc_lock();
        rem = sdc_unflushed_count_locked(g_sc);
        if (drc == SDC_FLUSH_TIMEOUT) {
            g_sc->flush_errors++;
            g_sc->fallback_active = 1u;
            g_sc->err_banner = 1u;
            g_sc->last_err_rc = dfs_rc ? dfs_rc : 0xA403u;
        }
        sdc_unlock(tok);
        if (drc != 0) return drc;
        if (rem > 0u) return -1;
        return 0;
    }

    if (reason == S5M2_DEINIT_UNLOAD) {
        g_sc->enabled = 0u;
        sdc_retry_errors();
        drc = sdc_drain_all_sync_ex(&dfs_rc);
        tok = sdc_lock();
        sdc_release_unpinned_flushed_locked(g_sc);
        in_use = sdc_pool_in_use_locked(g_sc);
        if (drc == SDC_FLUSH_TIMEOUT) {
            g_sc->flush_errors++;
            g_sc->fallback_active = 1u;
            g_sc->err_banner = 1u;
            g_sc->last_err_rc = dfs_rc ? dfs_rc : 0xA403u;
        }
        sdc_unlock(tok);
        if (drc != 0) return drc;
        if (in_use > 0u) return -4;
        g_sc->stopping = 1u;
        sdc_release_slab_now(g_sc);
        return 0;
    }

    /* S5M2_DEINIT_POWER_OFF (terminal shutdown: physical power-off cannot be
     * blocked and DFS cannot be assumed usable; zero SD I/O, release all
     * pointers and SMU slab cleanly, and propagate any unclosed/lost count). */
    g_sc->enabled = 0u;
    g_sc->stopping = 1u;
    tok = sdc_lock();
    rem = sdc_unflushed_count_locked(g_sc);
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        slot_free_blocks_locked(g_sc, &g_sc->slots[i]);
        sdc_zero(&g_sc->slots[i], sizeof(g_sc->slots[i]));
        g_sc->slots[i].head_blk = SDC_BLOCK_NONE;
        g_sc->slots[i].tail_blk = SDC_BLOCK_NONE;
        g_sc->slots[i].state = SLOT_FREE;
    }
    for (i = 0u; i < SDC_MAX_READERS; i++)
        g_sc->readers[i].in_use = 0u;
    g_sc->flushing_idx = SDC_MAX_SLOTS;
    pool_reset_locked(g_sc);
    sdc_unlock(tok);
    sdc_release_slab_now(g_sc);
    return (rem > 0u) ? -1 : 0;
}

static void sdc_deinit(u32 reason)
{
    (void)sdc_deinit_ex(reason);
}

static int sdc_install_hooks(void)
{
    static const struct s5m2_insn_fp fps[10] = {
        { VA_DFS_OPEN,        0xD10943FFu, 0xFFFFFFFFu },
        { VA_DFS_CLOSE,       0xD108C3FFu, 0xFFFFFFFFu },
        { VA_DFS_READ,        0xD10983FFu, 0xFFFFFFFFu },
        { VA_DFS_WRITE,       0xD10983FFu, 0xFFFFFFFFu },
        { VA_DFS_SEEK,        0xD10903FFu, 0xFFFFFFFFu },
        { VA_DFS_GETPOS,      0xD10883FFu, 0xFFFFFFFFu },
        { VA_DFS_RENAME,      0xD10903FFu, 0xFFFFFFFFu },
        { VA_DFS_DELETE,      0xD10903FFu, 0xFFFFFFFFu },
        { VA_DFS_GETFILESIZE, 0xD108C3FFu, 0xFFFFFFFFu },
        { VA_SCAN_BL,         0x940095DEu, 0xFFFFFFFFu },
    };
    u32 h = 0u;
    int rc = g_api->verify_fingerprints(S5M2_COMP_06_COMPRESS_PR, fps, 10u);
    if (rc != 0) return rc;

    if (!rc) rc = g_api->hook_inline(VA_DFS_OPEN,        (void *)hook_dfs_open,    &h, &next_open);
    if (!rc) rc = g_api->hook_inline(VA_DFS_CLOSE,       (void *)hook_dfs_close,   &h, &next_close);
    if (!rc) rc = g_api->hook_inline(VA_DFS_READ,        (void *)hook_dfs_read,    &h, &next_read);
    if (!rc) rc = g_api->hook_inline(VA_DFS_WRITE,       (void *)hook_dfs_write,   &h, &next_write);
    if (!rc) rc = g_api->hook_inline(VA_DFS_SEEK,        (void *)hook_dfs_seek,    &h, &next_seek);
    if (!rc) rc = g_api->hook_inline(VA_DFS_GETPOS,      (void *)hook_dfs_getpos,  &h, &next_getpos);
    if (!rc) rc = g_api->hook_inline(VA_DFS_RENAME,      (void *)hook_dfs_rename,  &h, &next_rename);
    if (!rc) rc = g_api->hook_inline(VA_DFS_DELETE,      (void *)hook_dfs_delete,  &h, &next_delete);
    if (!rc) rc = g_api->hook_inline(VA_DFS_GETFILESIZE, (void *)hook_dfs_getsize, &h, &next_getsize);
    if (!rc) rc = g_api->hook_bl(VA_SCAN_BL,             (void *)hook_scan_tick,   &h, &next_scan);
    return rc;
}

static int sdc_init_with_api(const struct s5m2_core_api *api)
{
    u32 saved_mode = MODE_OFF, saved_chunk = 1u, i;
    if (!api || api->magic != S5M2_CORE_API_MAGIC || api->api_ver < 12u)
        return -1;
    g_api = api;

    g_sc = (struct sdc_state *)api->heap_alloc(sizeof(*g_sc), S5M2_HEAP_ZERO);
    if (!g_sc) return -2;
    g_sc->owner_slot = api->owner_slot;
    g_sc->flushing_idx = SDC_MAX_SLOTS;
    g_sc->chunk_opt = 1u; /* default 1 MiB coalesced write */
    for (i = 0u; i < SDC_MAX_SLOTS; i++) {
        g_sc->slots[i].head_blk = SDC_BLOCK_NONE;
        g_sc->slots[i].tail_blk = SDC_BLOCK_NONE;
    }

    if (sdc_install_hooks() != 0) {
        if (api->heap_free)
            (void)api->heap_free(g_sc);
        g_sc = (struct sdc_state *)0;
        return -3;
    }
    g_sc->hooks_ok = 1u;

    if (api->register_deinit_ex)
        (void)api->register_deinit_ex(sdc_deinit_ex);
    else if (api->register_deinit)
        (void)api->register_deinit(sdc_deinit);
    if (api->osd_register_page)
        (void)api->osd_register_page(&k_page_desc);
    if (api->osd_mount)
        (void)api->osd_mount(k_mounts, 1u);
    if (api->osd_register_hud)
        (void)api->osd_register_hud(&k_hud_desc);

    if (api->kv_get_u32_ns && api->kv_get_u32_ns(SDC_NS, "chunk", &saved_chunk) == 0)
        g_sc->chunk_opt = saved_chunk ? 1u : 0u;
    if (api->kv_get_u32_ns && api->kv_get_u32_ns(SDC_NS, "mode", &saved_mode) == 0 &&
        saved_mode <= MODE_128MB)
        (void)sdc_apply_mode(saved_mode);

    if (api->log_line)
        api->log_line("sdcache ready");
    return 0;
}

#ifndef SDCACHE_HOST
int mod_main(const struct s5m2_core_api *api)
{
    return sdc_init_with_api(api);
}
#endif
