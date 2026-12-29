#include "input.hpp"

#include <algorithm>
#include <linux/input-event-codes.h>
#include <stdexcept>

namespace sf {
namespace {
constexpr auto keyboard = "org.qemu.Display1.Keyboard";
constexpr auto mouse = "org.qemu.Display1.Mouse";
constexpr int timeout_ms = 1000;

// Linux -> QEMU qnum (keycodemapdb), restricted to receiver_input.hpp's keys.
unsigned qnum(unsigned key) {
    if (key <= KEY_KPDOT || (key >= KEY_102ND && key <= KEY_F12)) return key;
    if (key >= KEY_KPENTER && key <= KEY_DELETE) {
        static constexpr uint8_t extended[] = {
            0x9c, 0x9d, 0xb5, 0x54, 0xb8, 0, // keypad enter through right alt
            0xc7, 0xc8, 0xc9, 0xcb, 0xcd, 0xcf, 0xd0, 0xd1, 0xd2, 0xd3
        };
        return extended[key - KEY_KPENTER];
    }
    if (key >= KEY_F13 && key <= KEY_F24) {
        static constexpr uint8_t function[] = {
            0x5d, 0x5e, 0x5f, 0x55, 0x83, 0xf7, 0x84, 0x5a, 0x74, 0xf9, 0x6d, 0x6f
        };
        return function[key - KEY_F13];
    }
    switch (key) {
        case KEY_KPEQUAL: return 0x59;
        case KEY_PAUSE: return 0xc6;
        case KEY_KPCOMMA: return 0x7e;
        case KEY_LEFTMETA: return 0xdb;
        case KEY_RIGHTMETA: return 0xdc;
        case KEY_COMPOSE: return 0xdd;
        case KEY_MENU: return 0x9e;
        default: return 0;
    }
}

[[noreturn]] void fail(GError *error) {
    std::runtime_error failure(std::string("QEMU input: ") + error->message);
    g_error_free(error);
    throw failure;
}

unsigned word(const uint8_t *p) { return (p[0] << 8) | p[1]; }
int pixel(unsigned n, unsigned extent) {
    return int((uint64_t(n) * (extent - 1) + 32767) / 65535);
}
} // namespace

bool QemuInput::absolute() {
    // The guest can switch between tablet and relative mouse at runtime.
    GError *error = nullptr;
    auto *reply = g_dbus_connection_call_sync(peer, nullptr, path.c_str(),
        "org.freedesktop.DBus.Properties", "Get", g_variant_new("(ss)", mouse, "IsAbsolute"),
        G_VARIANT_TYPE("(v)"), G_DBUS_CALL_FLAGS_NONE, timeout_ms, nullptr, &error);
    if (!reply) fail(error);
    GVariant *value;
    g_variant_get(reply, "(v)", &value);
    g_variant_unref(reply);
    if (!g_variant_is_of_type(value, G_VARIANT_TYPE_BOOLEAN)) {
        g_variant_unref(value);
        throw std::runtime_error("Invalid QEMU IsAbsolute property");
    }
    bool result = g_variant_get_boolean(value);
    g_variant_unref(value);
    return result;
}

void QemuInput::send(const char *interface, const char *method, GVariant *args, const char *target) {
    GError *error = nullptr;
    auto *reply = g_dbus_connection_call_sync(peer, nullptr, target ? target : path.c_str(), interface, method,
        args, G_VARIANT_TYPE_UNIT, G_DBUS_CALL_FLAGS_NONE, timeout_ms, nullptr, &error);
    if (!reply) fail(error);
    g_variant_unref(reply);
}

void QemuInput::change(bool key, unsigned code, bool down) {
    if ((key ? keys.test(code) : buttons.test(code)) == down) return;
    // A timeout doesn't mean the press wasn't delivered. Retain it for cleanup.
    auto mark = [&] {
        if (key) keys.set(code, down);
        else buttons.set(code, down);
    };
    auto &hold = key ? seat.keys[code] : seat.buttons[code];
    if (down) {
        mark();
        if (hold.owners++ != 0) return;
        hold.console = path;
        send(key ? keyboard : mouse, "Press", g_variant_new("(u)", code));
    } else {
        if (hold.owners == 1)
            send(key ? keyboard : mouse, "Release", g_variant_new("(u)", code), hold.console.c_str());
        --hold.owners;
        mark();
    }
}

size_t QemuInput::record(const uint8_t *p, size_t bytes, unsigned width, unsigned height) {
    unsigned action = p[0];
    if (action == 5 && word(p + 5) == 3) {
        const unsigned w = word(p + 1) - 0xe000u, h = word(p + 3) - 0xe000u;
        if (w >= 640 && h >= 480 && w <= 5120 && h <= 2304 && !((w | h) & 1) &&
            ((w + 15) & ~15u) * ((h + 15) & ~15u) <= 4096 * 2304 && keys.none() && buttons.none()) {
            // A hint, not a modeset. An older QEMU without SetUIInfo should
            // still stream, and the guest can still choose a standard mode.
            g_autoptr(GVariant) reply = g_dbus_connection_call_sync(peer, nullptr, path.c_str(),
                "org.qemu.Display1.Console", "SetUIInfo", g_variant_new("(qqiiuu)", 0, 0, 0, 0, w, h),
                G_VARIANT_TYPE_UNIT, G_DBUS_CALL_FLAGS_NONE, timeout_ms, nullptr, nullptr);
        }
        return record_size;
    }
    if (action == 4) {
        release();
        return record_size;
    }
    if (action == 17 || action == 18) {
        if (unsigned code = qnum(word(p + 1))) change(true, code, action == 17);
        return record_size;
    }
    // QAPI InputButton: left, middle, right, wheel up/down, side, extra, wheel left/right.
    unsigned button;
    switch (action) {
        case 1: case 2: button = 0; break;
        case 19: case 20: button = 1; break;
        case 8: case 9: button = 2; break;
        case 0: case 3: case 10: button = 0; break;
        default: return record_size;
    }
    size_t consumed = record_size;
    if (width && height) {
        const bool tablet = absolute();
        // Only consecutive absolute moves supersede one another. Relative
        // mode needs the first position as an anchor and every later delta.
        if (tablet && !action) {
            while (consumed + record_size <= bytes && p[record_size] == 0) {
                p += record_size;
                consumed += record_size;
            }
        }
        int x = pixel(word(p + 1), width), y = pixel(word(p + 3), height);
        if (tablet) {
            send(mouse, "SetAbsPosition", g_variant_new("(uu)", unsigned(x), unsigned(y)));
            last_width = 0;
        } else {
            if (last_width == width && last_height == height && (x != last_x || y != last_y))
                send(mouse, "RelMotion", g_variant_new("(ii)", x - last_x, y - last_y));
            last_width = width;
            last_height = height;
            last_x = x;
            last_y = y;
        }
    } else {
        last_width = 0;
        if (action != 2 && action != 9 && action != 20) return record_size;
    }
    if (!action) return consumed;
    if (action == 3 || action == 10) {
        int steps = int16_t(word(p + 5));
        button = (action == 3 ? 3 : 7) + (steps > 0);
        // Bound work even for a saturated signed 16-bit wheel record.
        for (int i = 0; i < std::min(16, std::abs(steps)); ++i) {
            change(false, button, true);
            change(false, button, false);
        }
    } else {
        change(false, button, action == 1 || action == 8 || action == 19);
    }
    return record_size;
}

void QemuInput::release() {
    last_width = 0;
    for (unsigned i = 0; i < buttons.size(); ++i)
        if (buttons[i]) change(false, i, false);
    for (unsigned i = 0; i < keys.size(); ++i)
        if (keys[i]) change(true, i, false);
}

QemuInput::~QemuInput() noexcept {
    // On error unwinding don't block on a failed peer for each outstanding key.
    auto cleanup = [&](const char *interface, const auto &held, auto &shared) {
        for (unsigned i = 0; i < held.size(); ++i)
            if (held[i] && --shared[i].owners == 0)
                g_dbus_connection_call(peer, nullptr, shared[i].console.c_str(), interface, "Release",
                    g_variant_new("(u)", i), nullptr, G_DBUS_CALL_FLAGS_NONE, timeout_ms, nullptr, nullptr, nullptr);
    };
    cleanup(mouse, buttons, seat.buttons);
    cleanup(keyboard, keys, seat.keys);
}

} // namespace sf
