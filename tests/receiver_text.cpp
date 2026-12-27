#include "../host/receiver_text.h"
#include <cassert>
#include <cstring>
#include <string>
#include <xkbcommon/xkbcommon.h>

int main() {
    const char* commit = "漢字 e\u0301🙂";
    uint32_t codes[SF_TEXT_LIMIT];
    const auto count = sf_text_decode(reinterpret_cast<const uint8_t*>(commit), std::strlen(commit), codes);
    assert(count == 6);
    char map[SF_TEXT_MAP_SIZE];
    sf_text_keymap(map, codes, count);
    auto context = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    assert(context);
    auto keymap = xkb_keymap_new_from_string(context, map, XKB_KEYMAP_FORMAT_TEXT_V1, XKB_KEYMAP_COMPILE_NO_FLAGS);
    assert(keymap);
    auto state = xkb_state_new(keymap);
    assert(state);
    std::string result;
    for (size_t i = 0; i < count; ++i) {
        char utf8[5];
        const int written = xkb_state_key_get_utf8(state, SF_TEXT_KEYCODE + i, utf8, sizeof utf8);
        assert(written > 0 && written < int(sizeof utf8));
        result.append(utf8, written);
    }
    assert(result == commit);
    assert(!sf_text_decode(reinterpret_cast<const uint8_t*>("a\xED\xA0\x80"), 4, codes)); // Surrogate.
    assert(!sf_text_decode(reinterpret_cast<const uint8_t*>("\xF0\x80\x80\x80"), 4, codes)); // Overlong.
    assert(!sf_text_decode(reinterpret_cast<const uint8_t*>("\xF0\x9F"), 2, codes)); // Truncated.
    xkb_state_unref(state);
    xkb_keymap_unref(keymap);
    xkb_context_unref(context);
}
