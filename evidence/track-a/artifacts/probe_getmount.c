#include <stdint.h>

static int (*const gm)(uint32_t, uint64_t *) = (int (*)(uint32_t, uint64_t *))0x11CF342C0ULL;

/* out layout: for d=0..7: [rc, handle, raw_x0] (u64 each) */
__attribute__((section(".text.entry"))) int getmount_probe(uint64_t *out)
{
    for (uint32_t d = 0; d < 8u; d++) {
        uint64_t handle = 0xDEADBEEFCAFEBABEULL;
        int rc = gm(d, &handle);
        out[d * 3u + 0u] = (uint32_t)rc;
        out[d * 3u + 1u] = handle;
        out[d * 3u + 2u] = 0x1234u + d;
    }
    return 0;
}