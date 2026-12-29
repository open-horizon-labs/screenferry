#include "qemu/input.hpp"
#include <cassert>
#include <cstring>
#include <linux/input-event-codes.h>
#include <vector>

static bool tablet = true;
static std::vector<std::string> events;

// Intercept only the synchronous wire boundary, keeping real GVariant encoding.
extern "C" GVariant *g_dbus_connection_call_sync(GDBusConnection *, const gchar *destination,
    const gchar *path, const gchar *interface, const gchar *method, GVariant *args,
    const GVariantType *type, GDBusCallFlags, gint timeout, GCancellable *, GError **) {
    assert(!destination && (!strcmp(path, "/console") || !strcmp(path, "/aux")) && timeout > 0);
    g_variant_ref_sink(args);
    GVariant *reply;
    if (!strcmp(method, "Get")) {
        assert(!strcmp(interface, "org.freedesktop.DBus.Properties"));
        const char *name, *property;
        g_variant_get(args, "(&s&s)", &name, &property);
        assert(!strcmp(name, "org.qemu.Display1.Mouse") && !strcmp(property, "IsAbsolute"));
        reply = g_variant_new("(v)", g_variant_new_boolean(tablet));
    } else {
        assert(!strcmp(interface, "org.qemu.Display1.Keyboard") || !strcmp(interface, "org.qemu.Display1.Mouse")
               || (!strcmp(interface, "org.qemu.Display1.Console") && !strcmp(method, "SetUIInfo")));
        auto *text = g_variant_print(args, TRUE);
        events.emplace_back(std::string(!strcmp(path, "/aux") ? "Aux" : "") +
                            (strrchr(interface, '.') + 1) + method + text);
        g_free(text);
        reply = g_variant_new("()");
    }
    g_variant_unref(args);
    assert(g_variant_is_of_type(reply, type));
    return g_variant_ref_sink(reply);
}

int main() {
    sf::QemuSeat seat;
    sf::QemuInput input(nullptr, seat, "/console");
    auto record = [&](uint8_t action, unsigned x = 0, unsigned y = 0, int steps = 0, unsigned w = 101) {
        uint8_t msg[]{action, uint8_t(x >> 8), uint8_t(x), uint8_t(y >> 8), uint8_t(y),
                      uint8_t(steps >> 8), uint8_t(steps)};
        input.record(msg, sizeof msg, w, 51);
    };
    auto expect = [](std::vector<std::string> wanted) {
        assert(events == wanted);
        events.clear();
    };
    record(5, 0x4143, 0x5456, 3);
    record(5, 0xe000 | 5120, 0xe000 | 2304, 3);
    record(5, 0xe000 | 3815, 0xe000 | 1510, 3);
    record(5, 0xe000 | 5120, 0xe000 | 1842, 3);
    record(5, 0xe000 | 3816, 0xe000 | 1510, 3);
    expect({"ConsoleSetUIInfo(uint16 0, uint16 0, 0, 0, uint32 3816, uint32 1510)"});
    // A queued tablet sweep costs one position call, but never crosses a
    // button edge or consumes a partial record, feedback, key or scroll.
    const uint8_t sweep[] = {
        0, 0, 0, 0, 0, 0, 0,
        0, 255, 255, 0, 0, 0, 0,
        8, 255, 255, 0, 0, 0, 0,
        0, 128, 0, 0, 0, 0, 0,
        0, 0, 0, 255, 255, 0, 0,
        9, 0, 0, 255, 255, 0, 0,
    };
    auto consume = [&](size_t index, size_t count) {
        const auto offset = index * 7;
        assert(input.record(sweep + offset, sizeof sweep - offset, 101, 51) == count * 7);
    };
    consume(0, 2);
    consume(2, 1);
    consume(3, 2);
    consume(5, 1);
    expect({"MouseSetAbsPosition(uint32 100, uint32 0)", "MouseSetAbsPosition(uint32 100, uint32 0)",
            "MousePress(uint32 2,)", "MouseSetAbsPosition(uint32 0, uint32 50)",
            "MouseSetAbsPosition(uint32 0, uint32 50)", "MouseRelease(uint32 2,)"});
    for (uint8_t action : {1, 2, 3, 4, 8, 9, 10, 17, 18, 19, 20, 24, 25}) {
        uint8_t records[21] = {0, 0, 0, 0, 0, 0, 0, action};
        assert(input.record(records, sizeof records, 101, 51) == 7);
        expect({"MouseSetAbsPosition(uint32 0, uint32 0)"});
    }
    assert(input.record(sweep, 13, 101, 51) == 7);
    expect({"MouseSetAbsPosition(uint32 0, uint32 0)"});

    // A relative mouse must see the initial anchor and both legs even
    // when it goes out and back to the same spot in a single read.
    tablet = false;
    const uint8_t travel[21] = {0, 0, 0, 0, 0, 0, 0, 0, 255, 255, 128, 0, 0, 0};
    for (size_t offset = 0; offset < sizeof travel; offset += 7)
        assert(input.record(travel + offset, sizeof travel - offset, 101, 51) == 7);
    expect({"MouseRelMotion(100, 25)", "MouseRelMotion(-100, -25)"});
    tablet = true;

    record(17, KEY_RIGHTCTRL);
    record(17, KEY_RIGHTCTRL);
    record(5, 0xe000 | 3816, 0xe000 | 1554, 3);
    record(17, KEY_A);
    record(18, KEY_A);
    record(17, KEY_DELETE);
    record(17, 65535);
    record(8, 65535, 32768);
    record(5, 0xe000 | 3816, 0xe000 | 1554, 3);
    record(4);
    input.release();
    expect({"KeyboardPress(uint32 157,)", "KeyboardPress(uint32 30,)", "KeyboardRelease(uint32 30,)",
            "KeyboardPress(uint32 211,)", "MouseSetAbsPosition(uint32 100, uint32 25)",
            "MousePress(uint32 2,)", "MouseRelease(uint32 2,)", "KeyboardRelease(uint32 157,)",
            "KeyboardRelease(uint32 211,)"});
    record(0, 65535, 65535, 0, 201);
    tablet = false;
    record(0, 65535);
    record(1, 32768, 65535);
    record(2, 32768, 65535);
    record(0, 0, 0, 0, 201);
    record(4);
    record(0, 65535, 0, 0, 201);
    expect({"MouseSetAbsPosition(uint32 200, uint32 50)", "MouseRelMotion(-50, 50)",
            "MousePress(uint32 0,)", "MouseRelease(uint32 0,)"});
    record(3, 0, 0, -2);
    record(10, 0, 0, 1);
    expect({"MousePress(uint32 3,)", "MouseRelease(uint32 3,)", "MousePress(uint32 3,)",
            "MouseRelease(uint32 3,)", "MousePress(uint32 8,)", "MouseRelease(uint32 8,)"});

    sf::QemuInput aux(nullptr, seat, "/aux");
    const uint8_t ctrl[]{17, 0, KEY_RIGHTCTRL, 0, 0, 0, 0};
    const uint8_t left[]{1, 0, 0, 0, 0, 0, 0};
    const uint8_t letter[]{17, 0, KEY_B, 0, 0, 0, 0};
    const uint8_t shift_down[]{17, 0, KEY_LEFTSHIFT, 0, 0, 0, 0};
    const uint8_t shift_up[]{18, 0, KEY_LEFTSHIFT, 0, 0, 0, 0};
    record(17, KEY_RIGHTCTRL);
    record(1);
    aux.record(ctrl, sizeof ctrl, 101, 51);
    aux.record(left, sizeof left, 101, 51);
    aux.record(shift_down, sizeof shift_down, 101, 51);
    aux.record(letter, sizeof letter, 101, 51);
    aux.record(shift_up, sizeof shift_up, 101, 51);
    record(17, KEY_A);
    input.release();
    expect({"KeyboardPress(uint32 157,)", "MousePress(uint32 0,)", "AuxKeyboardPress(uint32 42,)",
            "AuxKeyboardPress(uint32 48,)", "AuxKeyboardRelease(uint32 42,)",
            "KeyboardPress(uint32 30,)", "KeyboardRelease(uint32 30,)"});
    aux.release();
    expect({"MouseRelease(uint32 0,)", "AuxKeyboardRelease(uint32 48,)", "KeyboardRelease(uint32 157,)"});
}
