/* mods/bulb_bridge/bulb_bridge.c -- Track-A RAM-only Service Mode bridge for Lumen.
 *
 * Loaded by the FW 3.7 Service Mode Stage-1 cave loader (\\BULB.TXT -> 0x1C4400000,
 * 4 MiB stack @ 0x1C4BFFFF0) with ZERO NAND/Flash writes.  Constructs the exact
 * Tier-2 DRAM state block (0x102900000) and struct lmod_api (0x102901100) expected
 * by /LUMIX/LUMEN.LMD (Core ABI v11+), loads and verifies LUMEN.LMD into Slot 4
 * (0x102A00000), and invokes its mod_main(&api).  A 5-second battery pull restores
 * 100% stock firmware.
 *
 * Constraints: freestanding AArch64 C (-mstrict-align, -mgeneral-regs-only,
 * -mno-outline-atomics), zero .data/.bss on target (all mutable state resides
 * in Tier-2 LMOD_STATE_VA), zero FP/SIMD/LSE instructions.
 */
#include "../sd_loader/lmod_api.h"
#include "../sd_loader/lmod_check.h"

/* ---- RTOS & hardware addresses (DC-S5M2 MC8223 FW 3.7 / 0x0374) ---- */
#ifndef BULB_BRIDGE_HOST
#define FN_GETMOUNT      0x11CF342C0ULL
#define FN_OPEN          0x11CF325D0ULL
#define FN_READ          0x11CF32880ULL
#define FN_WRITE         0x11CF32A40ULL
#define FN_CLOSE         0x11CF32750ULL
#define FN_GETSIZE       0x11CF33E90ULL
#define GPIO_PLAYBACK_VA 0x0D15101CULL
#define GPIO_SHUTTER_VA  0x0D151030ULL
#define ANCHOR_VA        (LMOD_BASE06 + 0x4FE84CULL) /* DFS_Mount common exit */
#define ANCHOR_INSN      0x794233E1u                 /* ldrh w1, [sp, #0x118] */
#define STATE_BASE_VA    LMOD_STATE_VA
#else
/* Host / QEMU test harness injects a virtual RTOS ops table + DRAM window. */
struct bulb_host_env {
    u8 *state_mem;      /* 92 KiB buffer standing in for LMOD_STATE_VA */
    u8 *slot4_mem;      /* 256 KiB buffer standing in for 0x102A00000 */
    u64 slot4_va;
    u32 anchor_word;
    u32 gpio_playback;
    u32 gpio_shutter;
    int (*getmount)(u32 drive, u64 *handle);
    int (*open)(u64 m, u64 *f, const char *path, u32 access, u32 disp, void *opt);
    int (*read)(u64 f, void *dst, u32 len, u32 *got, u32 opt, void *opt2);
    int (*write)(u64 f, const void *src, u32 len, u32 *written, u32 opt, void *opt2);
    int (*close)(u64 f, u64 opt);
    int (*getsize)(u64 f, u64 *size);
    int (*exec_entry)(u64 entry_va, const struct lmod_api *api);
};
static struct bulb_host_env *g_env;
#endif

/* ---- Return codes (compatible with sd_loader/loader.c) ---- */
#define RC_OK          0u
#define RC_NO_MEDIA    1u
#define RC_NO_MODULE   2u
#define RC_OPEN_FAIL   3u
#define RC_SIZE_BAD    4u
#define RC_HDR_BAD     5u
#define RC_CRC_BAD     6u
#define RC_RUN_FAIL    7u
#define RC_SLOT_BUSY   8u
#define RC_INTERNAL    9u
#define RC_SAFE_KEY    10u
#define RC_SAFE_MODE   11u
#define RC_BAD_ANCHOR  12u

#define STATE_MAGIC    0x5453444Cu /* 'LDST' */
#define BRIDGE_FLAG_RAM (1u << 24) /* Distinguishes Track-A RAM boot in st->flags */

struct lmod_rb {
    u64 va;
    u32 len;
    u32 rsvd;
    u8 orig[8];
};

/* Exact binary layout shared with mods/sd_loader/loader.c & core_main.c */
struct lmod_state {
    u32 magic, ver, done, busy, calls, attempts, last_rc, flags;
    u32 loaded_count, rollback_used, mod_tag, load_size;
    char log[240];        /* +0x030 */
    u32 consecutive_fail; /* +0x120 */
    u32 last_mount_rc;    /* +0x124 */
    u32 active_drive;     /* +0x128 (0=Slot 1, 1=Slot 2) */
    u32 probe_rc;         /* +0x12C */
    struct lmod_rb rb[LMOD_RB_MAX]; /* +0x130, 24 B each */
    u8 resident_hdr[LMOD_HDR_SIZE];
    u8 pad1[0x1000 - 0x130 - LMOD_RB_MAX * 24 - LMOD_HDR_SIZE];
    u32 sentinel[16];     /* +0x1000 */
    u8 pad2[0x1100 - 0x1040];
    u8 api_bytes[0x60];   /* +0x1100: struct lmod_api */
};

_Static_assert(__builtin_offsetof(struct lmod_state, busy) == 0x0c, "busy offset");
_Static_assert(__builtin_offsetof(struct lmod_state, active_drive) == 0x128, "active_drive offset");
_Static_assert(__builtin_offsetof(struct lmod_state, sentinel) == 0x1000, "sentinel offset");
_Static_assert(__builtin_offsetof(struct lmod_state, api_bytes) == 0x1100, "api_bytes offset");

static const char k_path[] = "\\LUMIX\\LUMEN.LMD";

#ifdef BULB_BRIDGE_HOST
#define ST       ((struct lmod_state *)g_env->state_mem)
#define IOBUF    (g_env->state_mem + 0x6000u)
#define API_PTR  ((struct lmod_api *)(g_env->state_mem + 0x1100u))
#define SCRATCH_VA_VAL ((u64)(g_env->state_mem + 0xA000u))
#else
#define ST       ((struct lmod_state *)STATE_BASE_VA)
#define IOBUF    ((u8 *)(STATE_BASE_VA + 0x6000ULL))
#define API_PTR  ((struct lmod_api *)(STATE_BASE_VA + 0x1100ULL))
#define SCRATCH_VA_VAL LMOD_SCRATCH_VA
#endif

typedef int (*fn_gm)(u32, u64 *);
typedef int (*fn_open)(u64, u64 *, const char *, u32, u32, void *);
typedef int (*fn_read)(u64, void *, u32, u32 *, u32, void *);
typedef int (*fn_write)(u64, const void *, u32, u32 *, u32, void *);
typedef int (*fn_close)(u64, u64);
typedef int (*fn_size)(u64, u64 *);

static void mem_zero(void *dst, u32 n)
{
    volatile u8 *p = (volatile u8 *)dst;
    while (n--)
        *p++ = 0u;
}

static void log_str(const char *s)
{
    struct lmod_state *st = ST;
    u32 i = 0u;
    if (!s)
        return;
    while (i < sizeof(st->log) - 1u && s[i] != '\0') {
        st->log[i] = s[i];
        i++;
    }
    st->log[i] = '\0';
}

static void flush_icache(const void *va, u32 len)
{
#ifdef BULB_BRIDGE_HOST
    (void)va;
    (void)len;
#else
    u64 p = (u64)va & ~63ULL;
    u64 end = ((u64)va + (u64)len + 63ULL) & ~63ULL;
    while (p < end) {
        __asm__ volatile("dc cvau, %0" :: "r"(p) : "memory");
        p += 64ULL;
    }
    __asm__ volatile("dsb ish" ::: "memory");
    p = (u64)va & ~63ULL;
    while (p < end) {
        __asm__ volatile("ic ivau, %0" :: "r"(p) : "memory");
        p += 64ULL;
    }
    __asm__ volatile("dsb ish\nisb" ::: "memory");
#endif
}

static int guarded_target(u64 va, u32 len)
{
    if (len == 0u || len > 8u)
        return 0;
#ifdef BULB_BRIDGE_HOST
    (void)va;
#else
    /* Reject low/MMIO and persistent eep_* RAM copies [0x10F810000..0x10F916400) */
    if (va < 0x102900000ULL)
        return 0;
    if (va + (u64)len > 0x10F810000ULL && va < 0x10F916400ULL)
        return 0;
    /* Reject bridge's own 64 KiB code window */
    if (va + (u64)len > 0x1C4400000ULL && va < 0x1C4410000ULL)
        return 0;
#endif
    return 1;
}

static int rb_record(u64 va, u32 len)
{
    struct lmod_state *st = ST;
    u32 idx = st->rollback_used;
    u32 i;
    if (idx >= LMOD_RB_MAX || len > 8u)
        return -1;
    st->rb[idx].va = va;
    st->rb[idx].len = len;
    st->rb[idx].rsvd = 0u;
    for (i = 0u; i < len; i++)
        st->rb[idx].orig[i] = ((const u8 *)va)[i];
    st->rollback_used = idx + 1u;
    return 0;
}

static int api_patch_bytes(u64 va, const void *expect, const void *newb, u32 len)
{
    const u8 *e = (const u8 *)expect;
    const u8 *n = (const u8 *)newb;
    u32 i;
    if (!guarded_target(va, len) || !expect || !newb)
        return -1;
    for (i = 0u; i < len; i++)
        if (((const u8 *)va)[i] != e[i])
            return -2;
    if (rb_record(va, len) != 0)
        return -3;
    for (i = 0u; i < len; i++)
        ((u8 *)va)[i] = n[i];
    flush_icache((const void *)va, len);
    return 0;
}

static int api_patch_u32(u64 va, u32 expect_orig, u32 new_val)
{
    return api_patch_bytes(va, &expect_orig, &new_val, 4u);
}

static int api_rollback_all(void)
{
    struct lmod_state *st = ST;
    u32 n = st->rollback_used, i, done = 0u;
    while (n > 0u) {
        struct lmod_rb *e = &st->rb[n - 1u];
        for (i = 0u; i < e->len && i < 8u; i++)
            ((u8 *)e->va)[i] = e->orig[i];
        flush_icache((const void *)e->va, e->len ? e->len : 4u);
        st->rollback_used = n - 1u;
        done++;
        n--;
    }
    return (int)done;
}

static void api_flush_icache(const void *va, u32 len)
{
    flush_icache(va, len);
}

static void api_log_line(const char *msg)
{
    if (msg)
        log_str(msg);
}

static u32 api_get_gpio_keys(void)
{
    u32 keys = 0u;
#ifdef BULB_BRIDGE_HOST
    u32 g1c = g_env->gpio_playback;
    u32 g30 = g_env->gpio_shutter;
#else
    u32 g1c = *(const volatile u32 *)GPIO_PLAYBACK_VA;
    u32 g30 = *(const volatile u32 *)GPIO_SHUTTER_VA;
#endif
    if (g1c != 0u && (g1c & 0x80u) == 0u)
        keys |= LMOD_KEY_PLAYBACK;
    if (g30 != 0u && (g30 & 0x04u) == 0u)
        keys |= LMOD_KEY_HALF_SHUTTER;
    if (g30 != 0u && (g30 & 0x02u) == 0u)
        keys |= LMOD_KEY_FULL_SHUTTER;
    return keys;
}

static int dfs_getmount(u32 drv, u64 *m)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->getmount(drv, m) & 0xffff;
#else
    return ((fn_gm)FN_GETMOUNT)(drv, m) & 0xffff;
#endif
}

static int dfs_open(u64 m, u64 *f, const char *p, u32 acc, u32 disp)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->open(m, f, p, acc, disp, (void *)0) & 0xffff;
#else
    return ((fn_open)FN_OPEN)(m, f, p, acc, disp, (void *)0) & 0xffff;
#endif
}

static int dfs_read(u64 f, void *dst, u32 len, u32 *got)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->read(f, dst, len, got, 0u, (void *)0) & 0xffff;
#else
    return ((fn_read)FN_READ)(f, dst, len, got, 0u, (void *)0) & 0xffff;
#endif
}

static int dfs_write(u64 f, const void *src, u32 len, u32 *written)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->write(f, src, len, written, 0u, (void *)0) & 0xffff;
#else
    return ((fn_write)FN_WRITE)(f, src, len, written, 0u, (void *)0) & 0xffff;
#endif
}

static int dfs_close(u64 f)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->close(f, 0u) & 0xffff;
#else
    return ((fn_close)FN_CLOSE)(f, 0u) & 0xffff;
#endif
}

static int dfs_getsize(u64 f, u64 *sz)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->getsize(f, sz) & 0xffff;
#else
    return ((fn_size)FN_GETSIZE)(f, sz) & 0xffff;
#endif
}

static int api_file_read(const char *path, void *dst, u32 max_len, u32 *out_len)
{
    u64 m = 0ULL, f = 0ULL, sz = 0ULL;
    u32 got = 0u, drv;
    int rc;
    if (!path || !dst || !out_len || max_len == 0u)
        return -1;
    *out_len = 0u;
    drv = (ST->active_drive <= 1u) ? ST->active_drive : 0u;
    rc = dfs_getmount(drv, &m);
    if (rc != 0 || m == 0ULL)
        return -2;
    rc = dfs_open(m, &f, path, 0u, 2u);
    if (rc != 0 || f == 0ULL)
        return -3;
    rc = dfs_getsize(f, &sz);
    if (rc != 0 || sz == 0ULL || sz > (u64)max_len) {
        (void)dfs_close(f);
        return -4;
    }
    rc = dfs_read(f, dst, (u32)sz, &got);
    (void)dfs_close(f);
    if (rc != 0 || got != (u32)sz)
        return -5;
    *out_len = got;
    return 0;
}

static int api_file_write(const char *path, const void *src, u32 len)
{
    u64 m = 0ULL, f = 0ULL;
    u32 written = 0u, drv;
    int rc;
    if (!path || (len != 0u && !src))
        return -1;
    drv = (ST->active_drive <= 1u) ? ST->active_drive : 0u;
    rc = dfs_getmount(drv, &m);
    if (rc != 0 || m == 0ULL)
        return -2;
    rc = dfs_open(m, &f, path, 1u, 1u);
    if (rc != 0 || f == 0ULL)
        return -3;
    if (len != 0u)
        rc = dfs_write(f, src, len, &written);
    (void)dfs_close(f);
    if (rc != 0 || written != len)
        return -4;
    return 0;
}

static void api_init(void)
{
    struct lmod_api *a = API_PTR;
    a->api_ver = 1u;
    a->fw_ver = LMOD_TARGET_FW;
    a->scratch_va = SCRATCH_VA_VAL;
    a->scratch_size = LMOD_SCRATCH_SIZE;
    a->reserved0 = 0u;
    a->patch_u32 = api_patch_u32;
    a->patch_bytes = api_patch_bytes;
    a->rollback_all = api_rollback_all;
    a->flush_icache = api_flush_icache;
    a->file_read = api_file_read;
    a->file_write = api_file_write;
    a->log_line = api_log_line;
    a->get_gpio_keys = api_get_gpio_keys;
}

static int read_exact(u64 fh, void *dst, u32 len)
{
    u32 got = 0u;
    return dfs_read(fh, dst, len, &got) == 0 && got == len;
}

static u32 check_fw_anchor(void)
{
#ifdef BULB_BRIDGE_HOST
    return g_env->anchor_word == 0x794233E1u;
#else
    return (*(const volatile u32 *)ANCHOR_VA) == ANCHOR_INSN;
#endif
}

/* Main entry point: matches lantern_loader_payload.s calling convention
 *   w0 = bulb_bridge_entry(u32 loaded_bytes, u64 param0)
 * Returns 0 (RC_OK) on success or non-zero RC_* code for Service Mode readout.
 */
#ifndef BULB_BRIDGE_HOST
__attribute__((section(".text.entry"), noinline))
#endif
int bulb_bridge_entry(u32 loaded_bytes, u64 param0)
{
    struct lmod_state *st = ST;
    u64 fh = 0ULL, size = 0ULL;
    u32 d, last_drive, live, result = RC_NO_MEDIA, crc = ~0u;
    int rc;
    struct lmod_hdr_view hdr;
    u8 *io = IOBUF;
    u8 *cold_dst = (u8 *)0;
    const char *msg = "bridge init";
    u64 slot_va[LMOD_SLOT_COUNT];
    u32 slot_cap[LMOD_SLOT_COUNT];

    (void)loaded_bytes;
    (void)param0;

    slot_va[0] = LMOD_BASE06 + 0x1690B0ULL; slot_cap[0] = 3920u;
    slot_va[1] = LMOD_BASE06 + 0x1801A0ULL; slot_cap[1] = 3680u;
    slot_va[2] = LMOD_BASE06 + 0x1A7170ULL; slot_cap[2] = 3728u;
    slot_va[3] = LMOD_BASE06 + 0x1E40C0ULL; slot_cap[3] = 3904u;
#ifdef BULB_BRIDGE_HOST
    slot_va[4] = g_env->slot4_va;
#else
    slot_va[4] = 0x102A00000ULL;
#endif
    slot_cap[4] = 262144u;

    /* 1. Verify S5M2 FW 3.7 anchor word BEFORE writing a single byte to any VA */
    if (!check_fw_anchor())
        return (int)RC_BAD_ANCHOR;

    /* 2. Initialize Tier-2 lmod_state identically to L1 sd_loader */
    if (st->magic != STATE_MAGIC) {
        st->ver = 3u;
        st->done = 0u;
        st->busy = 0u;
        {
            const u32 start = (u32)__builtin_offsetof(struct lmod_state, calls);
            mem_zero((u8 *)st + start,
                     (u32)__builtin_offsetof(struct lmod_state, rb) - start);
        }
        mem_zero(st->sentinel, (u32)sizeof(st->sentinel));
        st->magic = STATE_MAGIC;
    }
    if (st->busy)
        return (int)RC_SLOT_BUSY;
    st->busy = 1u;
    st->calls++;
    st->flags |= BRIDGE_FLAG_RAM;
    live = st->done && st->last_rc == RC_OK;

    /* 3. Probe SD Slot 1 -> Slot 2 (or pinned active_drive on re-entry) */
    last_drive = live ? st->active_drive : 1u;
    for (d = live ? st->active_drive : 0u; d <= last_drive; d++) {
        u64 m = 0ULL;
        if (dfs_getmount(d, &m) != 0 || m == 0ULL)
            continue;
        if (result == RC_NO_MEDIA) {
            st->attempts++;
            if (api_get_gpio_keys() & LMOD_KEY_PLAYBACK) {
                result = RC_SAFE_KEY;
                st->flags |= (1u << 16);
                msg = "safe key";
                goto done_out;
            }
            if (st->consecutive_fail >= 2u) {
                result = RC_SAFE_MODE;
                st->flags |= (1u << 17);
                msg = "safe mode";
                goto done_out;
            }
            result = RC_NO_MODULE;
        }
        fh = 0ULL;
        rc = dfs_open(m, &fh, k_path, 0u, 2u);
        if (rc == 0 && fh != 0ULL)
            break;
    }
    if (d > last_drive) {
        if (!live && result == RC_NO_MODULE)
            log_str("no module");
        goto retry;
    }

    /* 4. Validate 64 B LMOD header and target Slot 4 bounds */
    result = RC_SIZE_BAD;
    msg = "bad size";
    if (dfs_getsize(fh, &size) != 0 || size < LMOD_HDR_SIZE || size > LMOD_MAX_FILE ||
        !read_exact(fh, io, LMOD_HDR_SIZE))
        goto rejected;

    result = RC_HDR_BAD;
    msg = "bad hdr";
    /* Strictly require L2 Core to target Slot 4 (0x102A00000), never Slots 0..3 */
    if (lmod_parse_hdr(io, LMOD_HDR_SIZE, &hdr) != 0 ||
        lmod_check_slot(&hdr, slot_va, slot_cap, LMOD_SLOT_COUNT) != 4 ||
        hdr.code_size != (u32)(size - LMOD_HDR_SIZE))
        goto rejected;

    if (live) {
        u32 i;
        for (i = 0u; i < LMOD_HDR_SIZE; i++) {
            if (io[i] != st->resident_hdr[i]) {
                result = RC_SLOT_BUSY;
                msg = "hdr drift";
                goto rejected;
            }
        }
    } else if (!(hdr.flags & LMOD_FLAG_AUTO_RUN)) {
        result = RC_OK;
        msg = "no autorun";
        goto rejected;
    }

    /* 5. Stream payload into Slot 4 (or verify in I/O buffer if already live) */
    if (!live) {
#ifdef BULB_BRIDGE_HOST
        cold_dst = g_env->slot4_mem;
#else
        cold_dst = (u8 *)hdr.load_va;
#endif
    }
    {
        u32 pos = 0u;
        while (pos < hdr.code_size) {
            u32 n = hdr.code_size - pos;
            u8 *dst = live ? io : (cold_dst + pos);
            if (live && n > (0xA000u - 0x6000u))
                n = 0xA000u - 0x6000u;
            if (!read_exact(fh, dst, n)) {
                result = RC_SIZE_BAD;
                msg = "read fail";
                goto rejected;
            }
            crc = lmod_crc32_update(crc, dst, n);
            pos += n;
        }
    }
    if (~crc != hdr.crc32) {
        result = RC_CRC_BAD;
        msg = "crc err";
        goto rejected;
    }
    (void)dfs_close(fh);

    if (!live) {
        u32 i;
        for (i = 0u; i < LMOD_HDR_SIZE; i++)
            st->resident_hdr[i] = io[i];
        st->active_drive = d;
        st->flags = (st->flags & ~0x1000u) | (d << 12);
        api_init();
        mem_zero(cold_dst + hdr.code_size, hdr.bss_size);
        flush_icache(cold_dst, hdr.code_size);
    }

    st->mod_tag = ((u32)hdr.name[0]) | ((u32)hdr.name[1] << 8) |
                  ((u32)hdr.name[2] << 16) | ((u32)hdr.name[3] << 24);
    st->load_size = hdr.code_size;
    st->loaded_count = st->loaded_count + 1u;
    st->consecutive_fail = st->consecutive_fail + 1u;
#ifndef BULB_BRIDGE_HOST
    __asm__ volatile("dmb ish" ::: "memory");
    rc = ((lmod_entry_fn)((u8 *)hdr.load_va + hdr.entry_off))(API_PTR);
#else
    rc = g_env->exec_entry(hdr.load_va + hdr.entry_off, API_PTR);
#endif
    if (rc != 0) {
        int rolled = api_rollback_all();
        result = RC_RUN_FAIL;
        st->flags = (st->flags & ~0xffu) | ((u32)rolled & 0xffu);
        msg = "mod fail";
    } else {
        st->consecutive_fail = 0u;
        result = RC_OK;
        msg = "ok";
    }
    goto done_out;

rejected:
    (void)dfs_close(fh);
    if (live)
        goto retry;
    if (result == RC_OK) {
        log_str(msg);
        goto retry;
    }
    if (cold_dst)
        mem_zero(cold_dst, hdr.code_size);
done_out:
    st->done = 1u;
    log_str(msg);
    st->last_rc = result;
    goto out;
retry:
    if (!live)
        st->last_rc = result;
out:
    st->probe_rc = result;
    st->busy = 0u;
    flush_icache(st, 0x1040u);
    return (int)result;
}
