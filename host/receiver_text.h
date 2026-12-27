#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

/* Opt-in Linux SSH desktop record: action, two zero words, byte count,
 * then UTF-8. One SDL commit chunk fits in a single atomic pipe write. */
enum { SF_TEXT_COMMIT = 27, SF_TEXT_LIMIT = 31, SF_TEXT_KEYCODE = 192, SF_TEXT_MAP_SIZE = 2048 };

static inline size_t sf_text_decode(const uint8_t *text, size_t size, uint32_t codes[SF_TEXT_LIMIT]) {
    if (!size || size > SF_TEXT_LIMIT) return 0;
    size_t count = 0;
    for (size_t i = 0; i < size;) {
        uint32_t cp = text[i++];
        if (cp >= 0x80) {
            if (cp < 0xc2 || cp > 0xf4) return 0;
            unsigned rest = cp < 0xe0 ? 1 : cp < 0xf0 ? 2 : 3;
            uint32_t min = rest == 1 ? 0x80 : rest == 2 ? 0x800 : 0x10000;
            if (size - i < rest) return 0;
            cp &= 0x7f >> (rest + 1);
            while (rest--) {
                uint8_t next = text[i++];
                if ((next & 0xc0) != 0x80) return 0;
                cp = (cp << 6) | (next & 0x3f);
            }
            if (cp < min || cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff)) return 0;
        }
        // Control keys travel as physical keys (including Tab and Return).
        if (cp < 0x20 || (cp >= 0x7f && cp < 0xa0)) return 0;
        codes[count++] = cp;
    }
    return count;
}

static inline size_t sf_text_keymap(char map[SF_TEXT_MAP_SIZE], const uint32_t *codes, size_t count) {
    char *p = map;
    p += sprintf(p, "xkb_keymap { xkb_keycodes { minimum=8; maximum=255;");
    for (size_t i = 0; i < count; ++i) p += sprintf(p, "<T%02u>=%u;", (unsigned)i, SF_TEXT_KEYCODE + (unsigned)i);
    p += sprintf(p, "}; xkb_types { include \"complete\" }; xkb_compatibility { }; xkb_symbols {");
    for (size_t i = 0; i < count; ++i) p += sprintf(p, "key <T%02u> {[ U%04X ]};", (unsigned)i, codes[i]);
    p += sprintf(p, "}; };\n");
    return (size_t)(p - map) + 1;
}
