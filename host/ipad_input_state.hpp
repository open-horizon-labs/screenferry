#pragma once
#include <array>
#include <cstdint>
#include <linux/input-event-codes.h>

namespace sf::input {
// DCS6 SFI2: original 7-byte big-endian records, 17/18 carry a USB
// keyboard-page usage in the final word. Never accept arbitrary evdev codes.
constexpr int keyCode(unsigned usage) {
    constexpr int keys[] = {
        KEY_A,KEY_B,KEY_C,KEY_D,KEY_E,KEY_F,KEY_G,KEY_H,KEY_I,KEY_J,KEY_K,KEY_L,KEY_M,
        KEY_N,KEY_O,KEY_P,KEY_Q,KEY_R,KEY_S,KEY_T,KEY_U,KEY_V,KEY_W,KEY_X,KEY_Y,KEY_Z,
        KEY_1,KEY_2,KEY_3,KEY_4,KEY_5,KEY_6,KEY_7,KEY_8,KEY_9,KEY_0,
        KEY_ENTER,KEY_ESC,KEY_BACKSPACE,KEY_TAB,KEY_SPACE,KEY_MINUS,KEY_EQUAL,KEY_LEFTBRACE,
        KEY_RIGHTBRACE,KEY_BACKSLASH,KEY_BACKSLASH,KEY_SEMICOLON,KEY_APOSTROPHE,KEY_GRAVE,
        KEY_COMMA,KEY_DOT,KEY_SLASH,KEY_CAPSLOCK,KEY_F1,KEY_F2,KEY_F3,KEY_F4,KEY_F5,KEY_F6,
        KEY_F7,KEY_F8,KEY_F9,KEY_F10,KEY_F11,KEY_F12,KEY_SYSRQ,KEY_SCROLLLOCK,KEY_PAUSE,
        KEY_INSERT,KEY_HOME,KEY_PAGEUP,KEY_DELETE,KEY_END,KEY_PAGEDOWN,KEY_RIGHT,KEY_LEFT,
        KEY_DOWN,KEY_UP,KEY_NUMLOCK,KEY_KPSLASH,KEY_KPASTERISK,KEY_KPMINUS,KEY_KPPLUS,
        KEY_KPENTER,KEY_KP1,KEY_KP2,KEY_KP3,KEY_KP4,KEY_KP5,KEY_KP6,KEY_KP7,KEY_KP8,
        KEY_KP9,KEY_KP0,KEY_KPDOT,KEY_102ND,KEY_COMPOSE,0,KEY_KPEQUAL
    };
    constexpr int mods[] = {KEY_LEFTCTRL,KEY_LEFTSHIFT,KEY_LEFTALT,KEY_LEFTMETA,
                            KEY_RIGHTCTRL,KEY_RIGHTSHIFT,KEY_RIGHTALT,KEY_RIGHTMETA};
    if (usage >= 224 && usage <= 231) return mods[usage-224];
    return usage >= 4 && usage-4 < std::size(keys) ? keys[usage-4] : 0;
}

constexpr unsigned keyboard = 1, mouse = 2, trackpad = 4, pointers = mouse | trackpad;

// Match compositor objects, not reusable output names or workspace IDs.
// A floating window may intersect the leased output but belong to another.
template<class Window, class Monitor, class Workspace>
bool belongs(const Window& window, const Monitor& monitor, const Workspace& workspace) {
    return window && monitor && workspace && window->mapped() && !window->isHidden() &&
        window->m_workspace==workspace && window->m_monitor==monitor;
}

// One Wayland seat has one pressed bit per button. Send only the
// first press and the last release while several sources share a surface.
struct ButtonHolds {
    unsigned left = 0, right = 0;

    bool change(int code, bool down) {
        auto& count = code == BTN_LEFT ? left : right;
        return down ? ++count == 1 : --count == 0;
    }
};

struct State {
    const unsigned allowed;
    unsigned selected = 0;
    explicit State(unsigned roles): allowed(roles) {}
    std::array<bool,232> held{};
    bool left = false, right = false;

    template<class Sink> void buttonsUp(Sink& sink) {
        if (left) sink.button(BTN_LEFT,false);
        if (right) sink.button(BTN_RIGHT,false);
        left = right = false;
    }
    template<class Sink> void reset(Sink& sink) {
        buttonsUp(sink);
        for (unsigned i=4; i<held.size(); ++i) if (held[i]) {
            held[i]=false;
            sink.key(keyCode(i),false);
        }
    }
    template<class Sink> void accept(Sink& sink, const uint8_t* msg) {
        const unsigned action=msg[0], x=msg[1]*256+msg[2], y=msg[3]*256+msg[4], value=msg[5]*256+msg[6];
        // Re-arm only a subset of this connection's grants. iOS exposes
        // one indirect pointer; the chosen role identifies its route.
        if (action==19) {
            reset(sink);
            selected = x || y || (value & ~allowed) || (value & pointers)==pointers ? 0 : value;
            return;
        }
        if (!selected) return;
        const bool click = (selected & pointers) && (action==1 || action==8);
        if (!sink.authorized(click)) return reset(sink);
        if (action==4) return buttonsUp(sink);
        if (action==17 || action==18) {
            if (!(selected & keyboard)) return reset(sink);
            const int code=keyCode(value);
            if (!code || x || y || !sink.keyboard()) return reset(sink);
            bool down=action==17;
            if (held[value]!=down) {
                held[value]=down;
                sink.key(code,down);
            }
            return;
        }
        if (!(selected & pointers) || action>10 || (action>3 && action<8)) return reset(sink);
        if (!sink.point(x,y,click)) return buttonsUp(sink);
        if (action==1 || action==2 || action==8 || action==9) {
            bool& pressed=action<8 ? left : right;
            bool down=action==1 || action==8;
            if (pressed!=down) {
                pressed=down;
                sink.button(action<8 ? BTN_LEFT : BTN_RIGHT,down);
            }
        } else if ((action==3 || action==10) && value) {
            sink.wheel(action==10,static_cast<int16_t>(value));
        }
    }
};
}
