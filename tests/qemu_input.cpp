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
        assert(!strcmp(interface, "org.qemu.Display1.Keyboard") || !strcmp(interface, "org.qemu.Display1.Mouse"));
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
        input.record(msg, w, 51);
    };
    auto expect = [](std::vector<std::string> wanted) {
        assert(events == wanted);
        events.clear();
    };
    record(17, KEY_RIGHTCTRL);
    record(17, KEY_RIGHTCTRL);
    record(17, KEY_A);
    record(18, KEY_A);
    record(17, KEY_DELETE);
    record(17, 65535);
    record(8, 65535, 32768);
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
    aux.record(ctrl, 101, 51);
    aux.record(left, 101, 51);
    aux.record(shift_down, 101, 51);
    aux.record(letter, 101, 51);
    aux.record(shift_up, 101, 51);
    record(17, KEY_A);
    input.release();
    expect({"KeyboardPress(uint32 157,)", "MousePress(uint32 0,)", "AuxKeyboardPress(uint32 42,)",
            "AuxKeyboardPress(uint32 48,)", "AuxKeyboardRelease(uint32 42,)",
            "KeyboardPress(uint32 30,)", "KeyboardRelease(uint32 30,)"});
    aux.release();
    expect({"MouseRelease(uint32 0,)", "AuxKeyboardRelease(uint32 48,)", "KeyboardRelease(uint32 157,)"});
}
