/* mods/plugins/sd_lut/cube_parser.h -- Zero-FP fixed-point .cube parser for SDLUT.LMD.
 *
 * Extends Lumen's bounded parser with full photo base-style tag support
 * (#LUMIXPHOTOSTYLE STD/VIV/NAT/FL/LSCAPE/PORT/LMONO/LMONOD/LMONOS/CNED2/VLOG/CNEV2/LNEO)
 * while maintaining strict unit-domain [0,1] validation and zero FP/SIMD/libc usage.
 */
#ifndef SDLUT_CUBE_PARSER_H
#define SDLUT_CUBE_PARSER_H

#include "../../sd_loader/core_api.h"

#define SDLUT_RGB_MAX (33u * 33u * 33u * 6u)

struct sdlut_span {
    const u8 *p;
    const u8 *end;
};

struct sdlut_parsed_meta {
    u32 grid_n;        /* 9, 17, or 33 */
    u32 rgb_bytes;     /* 6 * n^3 */
    u32 crc32;
    u8  base_style;    /* 0=STD, 1=VIV, 2=NAT, ..., 10=VLOG, ... */
    u8  has_style_tag;
    u8  pad[2];
    u16 title[32];     /* UTF-16LE, NUL-terminated */
};

static u32 sdlut_crc32(const u8 *s, u32 n)
{
    u32 c = ~0u;
    while (n--) {
        c ^= *s++;
        for (u32 k = 0u; k < 8u; k++)
            c = (c >> 1) ^ (0xedb88320u & (0u - (c & 1u)));
    }
    return ~c;
}

static int sdlut_is_space(u8 c) { return c == ' ' || c == '\t'; }
static int sdlut_is_digit(u8 c) { return c >= '0' && c <= '9'; }

static void sdlut_skip(struct sdlut_span *s)
{
    while (s->p < s->end && sdlut_is_space(*s->p))
        ++s->p;
}

static char sdlut_up_ch(u8 c)
{
    return (c >= 'a' && c <= 'z') ? (char)(c - 'a' + 'A') : (char)c;
}

static int sdlut_match_ci(struct sdlut_span *s, const char *word)
{
    const u8 *p = s->p;
    while (*word) {
        if (p == s->end || sdlut_up_ch(*p) != sdlut_up_ch((u8)*word))
            return 0;
        p++;
        word++;
    }
    if (p < s->end && !sdlut_is_space(*p))
        return 0;
    s->p = p;
    sdlut_skip(s);
    return 1;
}

static int sdlut_parse_component(struct sdlut_span *s, u16 *out, int endpoint)
{
    sdlut_skip(s);
    const u8 *p = s->p;
    int neg = (p < s->end && *p == '-');
    int point = 0, places = 0, digits = 0, tail = 0;
    u64 value = 0ULL;
    if (p < s->end && (*p == '+' || neg)) p++;
    while (p < s->end) {
        if (!point && *p == '.') { point = 1; ++p; continue; }
        if (!sdlut_is_digit(*p)) break;
        if (value >= 10000000000000ULL) {
            tail |= (*p != '0');
            places--;
        } else {
            value = value * 10ULL + (u64)(*p - '0');
        }
        p++;
        places += point;
        digits++;
    }
    if (!digits || (neg && value)) return -1;
    if (p < s->end && (*p == 'e' || *p == 'E')) {
        ++p;
        int sign = (p < s->end && *p == '-'), exp = 0;
        if (p < s->end && (sign || *p == '+')) ++p;
        if (p == s->end || !sdlut_is_digit(*p)) return -1;
        while (p < s->end && sdlut_is_digit(*p)) {
            exp = 10 * exp + (*p++ - '0');
            if (exp > 99) return -1;
        }
        places += sign ? exp : -exp;
    }
    if (p < s->end && !sdlut_is_space(*p)) return -1;
    s->p = p;
    if (!value) { *out = 0u; return endpoint == 1 ? -1 : 0; }
    if (endpoint == 0 || places < 0) return -1;
    if (places > 19) { *out = 0u; return endpoint == 1 ? -1 : 0; }
    u64 scale = 1ULL;
    while (places--) scale *= 10ULL;
    if (value > scale || (value == scale && tail) || (endpoint == 1 && value != scale))
        return -1;
    u64 scaled = value * 65535ULL;
    u64 q = scaled / scale;
    u64 rem = scaled - q * scale;
    *out = (u16)(q + (rem > scale / 2ULL || (rem && rem == scale / 2ULL && (tail || (q & 1ULL)))));
    return 0;
}

static int sdlut_utf8_to_u16(u16 *dst, struct sdlut_span s)
{
    u32 n = 0u;
    while (s.p < s.end) {
        u32 c = *s.p++;
        if (c >= 128u) {
            if (c < 194u || c > 244u) return -1;
            u32 len = c < 224u ? 1u : c < 240u ? 2u : 3u;
            u32 min = len == 1u ? 128u : len == 2u ? 2048u : 65536u;
            c &= 127u >> (len + 1u);
            for (u32 i = 0u; i < len; i++) {
                if (s.p == s.end || (*s.p & 192u) != 128u) return -1;
                c = (c << 6) | (*s.p++ & 63u);
            }
            if (c < min || (c >= 0xd800u && c <= 0xdfffu) || c > 0x10ffffu) return -1;
        }
        if (c < 32u || c == 127u || c == '"') return -1;
        if (n + (c > 65535u ? 2u : 1u) > 31u) break;
        if (c > 65535u) {
            c -= 65536u;
            dst[n++] = (u16)(0xd800u + (c >> 10));
            c = 0xdc00u + (c & 1023u);
        }
        dst[n++] = (u16)c;
    }
    while (n < 32u) dst[n++] = 0u;
    return dst[0] ? 0 : -1;
}

/* Map #LUMIXPHOTOSTYLE token -> S5M2 V3.7 OEM base Photo Style ID */
static int sdlut_parse_style_tag(struct sdlut_span *tag, u8 *out_style)
{
    static const struct { const char *tok; u8 id; } k_map[] = {
        { "STD",        0u  },
        { "STANDARD",   0u  },
        { "VIV",        1u  },
        { "VIVID",      1u  },
        { "NAT",        2u  },
        { "NATURAL",    2u  },
        { "LNEO",       3u  },
        { "CLASSICNEO", 3u  },
        { "FLAT",       4u  },
        { "FL",         4u  },
        { "LSCAPE",     5u  },
        { "PORT",       6u  },
        { "PORTRAIT",   6u  },
        { "MONO",       7u  },
        { "LMONO",      8u  },
        { "LMONOD",     9u  },
        { "VLOG",       10u },
        { "V-LOG",      10u },
        { "LMONOS",     11u },
        { "CNED2",      12u },
        { "CNEV2",      13u },
    };
    for (u32 i = 0u; i < (u32)(sizeof(k_map) / sizeof(k_map[0])); i++) {
        if (sdlut_match_ci(tag, k_map[i].tok)) {
            *out_style = k_map[i].id;
            return 0;
        }
    }
    return -1;
}

static int sdlut_parse_cube(const u8 *p, u32 bytes, struct sdlut_parsed_meta *m,
                            u8 *dst, u32 cap)
{
    const u8 *end = p + bytes;
    u32 seen = 0u, used = 0u;
    m->grid_n = 0u;
    m->rgb_bytes = 0u;
    m->crc32 = 0u;
    m->base_style = 0u;
    m->has_style_tag = 0u;

    if (bytes >= 3u && p[0] == 239u && p[1] == 187u && p[2] == 191u)
        p += 3;

    while (p < end) {
        const u8 *start = p, *limit = (const u8 *)0;
        int quoted = 0;
        while (p < end && *p != '\n' && *p != '\r') {
            if (!*p || (u32)(p - start) >= 4096u) return -1;
            if (*p == '"') quoted = !quoted;
            if (*p == '#' && !quoted && !limit) limit = p;
            p++;
        }
        struct sdlut_span s = { start, limit ? limit : p };
        while (p < end && (*p == '\n' || *p == '\r')) ++p;
        sdlut_skip(&s);
        if (s.p == s.end) {
            if (limit && !used) {
                struct sdlut_span tag = { limit, p };
                while (tag.end > tag.p && (tag.end[-1] == '\n' || tag.end[-1] == '\r'))
                    --tag.end;
                if (sdlut_match_ci(&tag, "#LUMIXPHOTOSTYLE")) {
                    if (sdlut_parse_style_tag(&tag, &m->base_style) != 0 ||
                        tag.p != tag.end || (seen & 16u))
                        return -1;
                    m->has_style_tag = 1u;
                    seen |= 16u;
                }
            }
            continue;
        }
        while (s.end > s.p && sdlut_is_space(s.end[-1])) --s.end;

        if (!used && sdlut_match_ci(&s, "TITLE")) {
            if ((seen & 1u) || s.p == s.end) return -1;
            if (*s.p == '"') {
                ++s.p;
                if (s.p == s.end || s.end[-1] != '"') return -1;
                --s.end;
            }
            if (s.p != s.end && sdlut_utf8_to_u16(m->title, s) != 0)
                return -1;
            seen |= 1u;
            continue;
        }
        if (!used && sdlut_match_ci(&s, "LUT_3D_SIZE")) {
            if (seen & 2u) return -1;
            if (sdlut_match_ci(&s, "9")) m->grid_n = 9u;
            else if (sdlut_match_ci(&s, "17")) m->grid_n = 17u;
            else if (sdlut_match_ci(&s, "33")) m->grid_n = 33u;
            else return -1;
            m->rgb_bytes = 6u * m->grid_n * m->grid_n * m->grid_n;
            if (m->rgb_bytes > cap) return -1;
            seen |= 2u;
        } else {
            int domain = -1;
            if (!used && sdlut_match_ci(&s, "DOMAIN_MIN")) domain = 0;
            else if (!used && sdlut_match_ci(&s, "DOMAIN_MAX")) domain = 1;
            if (domain >= 0) {
                if (seen & (4u << domain)) return -1;
                seen |= (4u << domain);
            } else if (!(seen & 2u) || used >= m->rgb_bytes) {
                return -1;
            }
            for (u32 i = 0u; i < 3u; i++) {
                u16 v = 0u;
                if (sdlut_parse_component(&s, &v, domain) != 0) return -1;
                if (domain < 0) {
                    dst[used++] = (u8)(v & 0xFFu);
                    dst[used++] = (u8)(v >> 8);
                }
            }
            sdlut_skip(&s);
        }
        if (s.p != s.end) return -1;
    }

    if (!(seen & 2u) || used != m->rgb_bytes || !m->title[0])
        return -1;
    m->crc32 = sdlut_crc32(dst, used);
    return 0;
}

#endif /* SDLUT_CUBE_PARSER_H */
