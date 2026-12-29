#pragma once
#include "ipad_input_state.hpp"
#include "receiver_fit.hpp"
#include "receiver_text.h"
#include "receiver_timing.hpp"

#include <SDL.h>
#include <algorithm>
#include <arpa/inet.h>
#include <bitset>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <linux/input-event-codes.h>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <utility>

namespace sf {

// Fit the encoded picture, including any padding added by the broker. SDL
// reports pointer positions in window units but renders in drawable pixels.
inline SDL_Rect fit(int width, int height, int w, int h) {
    double scale = std::min(double(width) / w, double(height) / h);
    int rw = std::lround(w * scale), rh = std::lround(h * scale);
    return {(width - rw) / 2, (height - rh) / 2, rw, rh};
}

struct PointerView {
    SDL_Rect image{};
    int windowWidth = 1, windowHeight = 1;
    int drawableWidth = 1, drawableHeight = 1;

    PointerView(SDL_Rect rect = {}) : image(rect) {}
    PointerView(int x, int y, int w, int h) : image{x, y, w, h} {}
    PointerView(SDL_Rect rect, int ww, int wh, int dw, int dh)
        : image(rect), windowWidth(ww), windowHeight(wh), drawableWidth(dw), drawableHeight(dh) {}

    struct Point { uint16_t x, y; bool inside; };
    std::optional<Point> point(int x, int y) const {
        if (image.w < 1 || image.h < 1 || windowWidth < 1 || windowHeight < 1 ||
            drawableWidth < 1 || drawableHeight < 1) return {};
        // Project the SDL window coordinate into the exact drawable rectangle
        // used by SDL_RenderCopy, without rounding the letterbox to window units.
        double dx = double(x) * drawableWidth / windowWidth - image.x;
        double dy = double(y) * drawableHeight / windowHeight - image.y;
        auto normalize = [](double pos, int length, double unit) {
            if (length == 1) return uint16_t(0);
            // At HiDPI the last addressable SDL position may be more than
            // one drawable pixel short of the trailing edge.
            if (pos > 0 && pos + unit >= length) return uint16_t(65535);
            return uint16_t(std::lround(65535.0 * std::clamp(pos, 0.0, length - 1.0) / (length - 1)));
        };
        return Point{normalize(dx, image.w, double(drawableWidth) / windowWidth),
                     normalize(dy, image.h, double(drawableHeight) / windowHeight),
                     dx >= 0 && dx < image.w && dy >= 0 && dy < image.h};
    }
};

// Physical USB positions, not SDL key symbols: the destination keyboard
// layout applies shift, AltGr, compose, etc. exactly once.
inline uint16_t evdev(SDL_Scancode key) {
    static constexpr uint16_t main_keys[] = {
        KEY_A, KEY_B, KEY_C, KEY_D, KEY_E, KEY_F, KEY_G, KEY_H, KEY_I, KEY_J,
        KEY_K, KEY_L, KEY_M, KEY_N, KEY_O, KEY_P, KEY_Q, KEY_R, KEY_S, KEY_T,
        KEY_U, KEY_V, KEY_W, KEY_X, KEY_Y, KEY_Z,
        KEY_1, KEY_2, KEY_3, KEY_4, KEY_5, KEY_6, KEY_7, KEY_8, KEY_9, KEY_0,
        KEY_ENTER, KEY_ESC, KEY_BACKSPACE, KEY_TAB, KEY_SPACE, KEY_MINUS, KEY_EQUAL,
        KEY_LEFTBRACE, KEY_RIGHTBRACE, KEY_BACKSLASH, KEY_BACKSLASH, KEY_SEMICOLON,
        KEY_APOSTROPHE, KEY_GRAVE, KEY_COMMA, KEY_DOT, KEY_SLASH, KEY_CAPSLOCK,
        KEY_F1, KEY_F2, KEY_F3, KEY_F4, KEY_F5, KEY_F6, KEY_F7, KEY_F8, KEY_F9,
        KEY_F10, KEY_F11, KEY_F12, KEY_SYSRQ, KEY_SCROLLLOCK, KEY_PAUSE, KEY_INSERT,
        KEY_HOME, KEY_PAGEUP, KEY_DELETE, KEY_END, KEY_PAGEDOWN, KEY_RIGHT, KEY_LEFT,
        KEY_DOWN, KEY_UP, KEY_NUMLOCK, KEY_KPSLASH, KEY_KPASTERISK, KEY_KPMINUS,
        KEY_KPPLUS, KEY_KPENTER, KEY_KP1, KEY_KP2, KEY_KP3, KEY_KP4, KEY_KP5,
        KEY_KP6, KEY_KP7, KEY_KP8, KEY_KP9, KEY_KP0, KEY_KPDOT, KEY_102ND, KEY_COMPOSE
    };
    static_assert(sizeof main_keys / sizeof *main_keys == SDL_SCANCODE_APPLICATION - SDL_SCANCODE_A + 1);
    static constexpr uint16_t modifiers[] = {
        KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_LEFTMETA,
        KEY_RIGHTCTRL, KEY_RIGHTSHIFT, KEY_RIGHTALT, KEY_RIGHTMETA
    };
    if (key >= SDL_SCANCODE_A && key <= SDL_SCANCODE_APPLICATION)
        return main_keys[key - SDL_SCANCODE_A];
    if (key >= SDL_SCANCODE_LCTRL && key <= SDL_SCANCODE_RGUI)
        return modifiers[key - SDL_SCANCODE_LCTRL];
    if (key >= SDL_SCANCODE_F13 && key <= SDL_SCANCODE_F24)
        return KEY_F13 + key - SDL_SCANCODE_F13;
    switch (key) {
        case SDL_SCANCODE_KP_EQUALS: return KEY_KPEQUAL;
        case SDL_SCANCODE_KP_COMMA: return KEY_KPCOMMA;
        case SDL_SCANCODE_MENU: return KEY_MENU;
        default: return 0;
    }
}

enum class PasteResult { Idle, Sent, Copied, NoText, TooLarge, Unsupported, Failed, Disconnected };
enum class PasteState { Inactive, Checking, Ready, Locked, Busy, Unavailable, Failed, Disconnected };
enum class PasteMode { Standard, Terminal, CtrlV, CtrlAltV, Kvm };

// One outstanding request. Keep SDL's allocation only until the socket has
// accepted it. Neither a full send buffer nor waiting for SSH stalls input.
class Clipboard {
public:
    using Text = std::unique_ptr<char, void (*)(void *)>;
    using Reader = Text (*)();
    using Writer = void (*)(const char *);
    using Clock = std::chrono::nanoseconds (*)();

    // A reply waiting in a socket after laptop suspend is not fresh input.
    // Linux steady_clock excludes suspend; BOOTTIME counts it.
    static std::chrono::nanoseconds bootTime() {
        timespec value;
        if (clock_gettime(CLOCK_BOOTTIME, &value) != 0)
            throw std::runtime_error("Cannot check the paste deadline");
        return std::chrono::seconds(value.tv_sec) + std::chrono::nanoseconds(value.tv_nsec);
    }

private:
    static constexpr uint32_t limit = 1 << 20, readRequest = UINT32_MAX;
    struct Incoming {
        uint32_t length = 0;
        size_t received = 0;
        std::string payload;
    };
    std::optional<Incoming> incoming;
    std::optional<std::chrono::nanoseconds> pullAt;
    int fd;
    Reader readText;
    Writer writeText;
    Clock now;
    Text text{nullptr, std::free};
    uint32_t header = 0;
    size_t size = 0, sent = 0;
    std::chrono::nanoseconds deadline{};
    PasteResult result = PasteResult::Idle;
    PasteState state = PasteState::Inactive;
    bool stale = false;

    // Both the zero-length probe and the read sentinel are header-only.
    void queue(uint32_t bytes, std::chrono::nanoseconds started) {
        header = htonl(bytes);
        size = sizeof header + (bytes == readRequest ? 0 : bytes);
        sent = 0;
        deadline = started + std::chrono::seconds(30);
    }

    bool idleChannel() const {
        // An unsolicited byte must never acknowledge the next request.
        char c;
        ssize_t n;
        do n = recv(fd, &c, 1, MSG_DONTWAIT | MSG_PEEK); while (n < 0 && errno == EINTR);
        return n < 0 && errno == EAGAIN;
    }

    PasteResult disconnect() {
        // A late reply cannot safely be associated with a future request.
        close(fd);
        fd = -1;
        text.reset();
        pullAt.reset();
        incoming.reset();
        size = 0;
        state = PasteState::Disconnected;
        return PasteResult::Disconnected;
    }

    // Accept Unicode scalar values in their shortest UTF-8 form, excluding
    // embedded NULs (the local clipboard API consumes a C string).
    static bool validText(const std::string &value) {
        const auto *p = reinterpret_cast<const uint8_t *>(value.data());
        const auto *end = p + value.size();
        while (p != end) {
            auto c = *p++;
            if (!c) return false;
            if (c < 0x80) continue;
            if (c < 0xc2 || c > 0xf4) return false;
            int extra = c < 0xe0 ? 1 : c < 0xf0 ? 2 : 3;
            if (end - p < extra || (c == 0xe0 && *p < 0xa0) || (c == 0xed && *p >= 0xa0) ||
                (c == 0xf0 && *p < 0x90) || (c == 0xf4 && *p >= 0x90)) return false;
            while (extra--) if ((*p++ & 0xc0) != 0x80) return false;
        }
        return true;
    }

    void beginRead() {
        // Count a suspend during the copy delay against the same deadline.
        queue(readRequest, *pullAt);
        pullAt.reset();
    }

    PasteResult receiveText() {
        auto &in = *incoming;
        for (;;) {
            bool prefix = in.payload.empty();
            char *dest = prefix ? reinterpret_cast<char *>(&in.length) : in.payload.data();
            size_t bytes = prefix ? sizeof in.length : in.payload.size();
            auto n = recv(fd, dest + in.received, bytes - in.received, MSG_DONTWAIT);
            if (n < 0 && (errno == EAGAIN || errno == EINTR)) return PasteResult::Idle;
            if (n <= 0 || now() >= deadline) return disconnect();
            in.received += n;
            if (in.received < bytes) return PasteResult::Idle;
            if (!prefix) break;
            auto length = ntohl(in.length);
            if (!length || length > limit) return disconnect();
            in.payload.resize(length);
            in.received = 0;
        }
        if (!idleChannel() || !validText(in.payload)) return disconnect();
        // A pause or newer copy supersedes this request, but its complete
        // frame must still be drained before reusing the channel.
        if (!stale && !pullAt) writeText(in.payload.c_str());
        incoming.reset();
        size = 0;
        stale = false;
        return PasteResult::Idle;
    }

public:
    Clipboard(int socket, Reader reader, Writer writer = nullptr, Clock clock = bootTime)
        : fd(socket), readText(socket < 0 ? nullptr : reader), writeText(writer), now(clock) {}
    ~Clipboard() { if (fd >= 0) close(fd); }
    bool enabled() const { return readText != nullptr; }
    bool inFlight() const { return size != 0 || state == PasteState::Checking; }
    bool pending() const { return pullAt || inFlight(); }
    PasteState status() const { return state; }

    void armRead() {
        if (writeText && enabled() && state == PasteState::Ready)
            pullAt = now() + std::chrono::milliseconds(120);
    }

    void videoAttached(bool attached) {
        if (!enabled() || fd < 0) return;
        pullAt.reset();
        // The same socket survives video pauses. Finish any partially sent
        // frame and drain its reply before starting the new attachment's check.
        if (!sent) {
            text.reset();
            size = 0;
        }
        stale = size != 0;
        result = PasteResult::Idle;
        state = attached ? PasteState::Checking : PasteState::Inactive;
    }

    void begin() {
        if (state == PasteState::Inactive) return;
        if (fd < 0) {
            result = PasteResult::Disconnected;
            return;
        }
        if (state != PasteState::Ready) {
            // A retry only rechecks. Never save a keystroke to paste later.
            state = PasteState::Checking;
            return;
        }
        if (!idleChannel()) {
            result = disconnect();
            return;
        }
        const auto started = now();
        auto value = readText();
        const size_t bytes = value ? strnlen(value.get(), limit + 1) : 0;
        if (!bytes || bytes > limit) {
            result = bytes ? PasteResult::TooLarge : PasteResult::NoText;
            return;
        }
        // An explicit paste supersedes a copy still waiting on its timer.
        pullAt.reset();
        result = PasteResult::Idle;
        text = std::move(value);
        queue(bytes, started);
    }

    PasteResult poll() {
        if (!size) {
            if (enabled() && fd >= 0 && state != PasteState::Inactive && !idleChannel()) return disconnect();
            if (state == PasteState::Checking) queue(0, now());
            else if (pullAt && now() >= *pullAt) beginRead();
            else return std::exchange(result, PasteResult::Idle);
        }
        if (now() >= deadline) return disconnect();
        while (sent < size) {
            bool prefix = sent < sizeof header;
            const char *data = prefix ? reinterpret_cast<const char *>(&header) + sent
                                      : text.get() + (sent - sizeof header);
            auto n = send(fd, data, (prefix ? sizeof header : size) - sent, MSG_DONTWAIT | MSG_NOSIGNAL);
            if (n < 0 && (errno == EAGAIN || errno == EINTR)) return PasteResult::Idle;
            if (n <= 0) return disconnect();
            sent += n;
        }
        text.reset();
        if (incoming) return receiveText();
        char reply;
        auto n = recv(fd, &reply, 1, MSG_DONTWAIT);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return PasteResult::Idle;
        if (n != 1 || now() >= deadline) return disconnect();
        if (header == readRequest && reply == '<') {
            incoming.emplace();
            return receiveText();
        }
        if (!idleChannel()) return disconnect();
        size = 0;
        if (std::exchange(stale, false)) return PasteResult::Idle;
        if (!header) {
            switch (reply) {
                case 'r': state = PasteState::Ready; break;
                case 'l': state = PasteState::Locked; break;
                case 'b': state = PasteState::Busy; break;
                case 'u': state = PasteState::Unavailable; break;
                default: return disconnect();
            }
            return PasteResult::Idle;
        }
        if (header == readRequest) {
            if (reply == '.') return PasteResult::Idle;
            if (reply == 'l') {
                pullAt.reset();
                state = PasteState::Locked;
                return PasteResult::Idle;
            }
        } else if (reply == '+') return PasteResult::Copied;
        if (reply != '-') return disconnect();
        pullAt.reset();
        state = PasteState::Failed;
        return PasteResult::Failed;
    }
};

// The Windows broker acknowledges button presses, not application responses.
// Only the latest press matters. Never recycle its tag on a focus/seat change.
class ClickReceipts {
    bool enabled = false;
    uint16_t last = 0;
    Uint64 deadline = 0;
    const char *problem = nullptr;
public:
    void reset() { deadline = 0; problem = nullptr; }
    bool pending() const { return deadline != 0; }
    uint16_t press() {
        if (!enabled) return 0;
        if (!deadline) deadline = SDL_GetTicks64() + 2000;
        last = last == 32767 ? 1 : last + 1;
        return last;
    }
    void receive(unsigned payload) {
        if (!payload) enabled = true;
        else if (deadline && (payload >> 1) == last) {
            deadline = 0;
            problem = payload & 1 ? "Click blocked" : nullptr;
        }
    }
    const char *warning() const {
        if (deadline && SDL_GetTicks64() >= deadline) return "Click unconfirmed";
        return problem;
    }
};

class Input {
    bool focused = false;
    const std::optional<unsigned> fleet; // No value = SSH. Zero = display only.
    const unsigned allowed;
    const PasteMode pasteMode;
    const bool nativeText;
    Timing *timing;
    bool composing = false;
    Uint16 textMods = 0;
    std::bitset<SDL_NUM_SCANCODES> keys;
    std::bitset<SDL_NUM_SCANCODES> textKeys;
    unsigned buttons = 0;
    double scroll_x = 0, scroll_y = 0;
    Clipboard clipboard;
    bool localV = false, sameTarget = false;

    bool inputIdle() const { return !buttons && keys.none() && !pasting(); }

    // Type only on this viewer's keyboard lease, never via a second channel
    // that could keep typing after this window loses focus.
    struct KvmTyping {
        Clipboard::Reader read;
        Clipboard::Clock now;
        Clipboard::Text text{nullptr, std::free};
        std::chrono::nanoseconds due{};
        size_t offset = 0;
        SDL_Scancode held = SDL_SCANCODE_UNKNOWN;
        bool shift = false;
        bool fromChord = false;
        PasteResult result = PasteResult::Idle;

        KvmTyping(Clipboard::Reader reader, Clipboard::Clock clock) : read(reader), now(clock) {}
        ~KvmTyping() { clear(); }

        void clear() {
            if (text) {
                explicit_bzero(text.get(), std::strlen(text.get()));
                text.reset();
            }
        }

        // SDL scancodes are USB positions. The US keyboard skips non-US #.
        static std::pair<SDL_Scancode, bool> key(char c) {
            struct Row { SDL_Scancode first; std::string_view plain, shifted; };
            static constexpr Row rows[] = {
                {SDL_SCANCODE_A, "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
                {SDL_SCANCODE_1, "1234567890", "!@#$%^&*()"},
                {SDL_SCANCODE_MINUS, "-=[]\\", "_+{}|"},
                {SDL_SCANCODE_SEMICOLON, ";'`,./", ":\"~<>?"},
            };
            if (c == ' ') return {SDL_SCANCODE_SPACE, false};
            for (auto &row : rows) {
                auto i = row.plain.find(c);
                if (i != row.plain.npos) return {SDL_Scancode(row.first + i), false};
                i = row.shifted.find(c);
                if (i != row.shifted.npos) return {SDL_Scancode(row.first + i), true};
            }
            return {};
        }

        void begin(bool chord, Clipboard::Text value) {
            fromChord = chord;
            due = now();
            text = std::move(value);
            size_t length = text ? strnlen(text.get(), 257) : 0;
            if (!length) result = PasteResult::NoText;
            else if (length > 256) result = PasteResult::TooLarge;
            else {
                // Validate the entire item before sending even its first key.
                for (size_t i = 0; i < length; ++i) {
                    if (!key(text.get()[i]).first) {
                        result = PasteResult::Unsupported;
                        clear();
                        return;
                    }
                }
                offset = 0;
                result = PasteResult::Idle;
                return;
            }
            clear();
        }

        void cancel(const Input& input) {
            clear();
            result = PasteResult::Idle;
            if (held) input.sendKey(std::exchange(held, SDL_SCANCODE_UNKNOWN), false);
            if (std::exchange(shift, false)) input.sendKey(SDL_SCANCODE_LSHIFT, false);
        }

        PasteResult poll(const Input& input, bool released) {
            if (!text) return std::exchange(result, PasteResult::Idle);
            auto time = now();
            // Never resume an old paste after sleep or a stalled event loop.
            if (time > due + std::chrono::seconds(2)) {
                cancel(input);
                return PasteResult::Failed;
            }
            if (!released || time < due) return PasteResult::Idle;
            // One transition per tick. Keep pumping SDL between HID reports.
            due = time + std::chrono::milliseconds(8);
            auto [code, shifted] = key(text.get()[offset]);
            if (held) {
                input.sendKey(std::exchange(held, SDL_SCANCODE_UNKNOWN), false);
                ++offset;
                // Leave a gap for remote clients that miss closely spaced
                // characters. Don't block focus changes, revoke or Escape.
                if (!fromChord && text.get()[offset]) due = time + std::chrono::milliseconds(30);
            } else if (shift != shifted) {
                shift = shifted;
                input.sendKey(SDL_SCANCODE_LSHIFT, shift);
            } else {
                held = code;
                input.sendKey(code, true);
            }
            if (text.get()[offset] || shift) return PasteResult::Idle;
            clear();
            return PasteResult::Sent;
        }
    };
    std::optional<KvmTyping> typing;

    static constexpr SDL_Scancode modifiers[] = {
        SDL_SCANCODE_LCTRL, SDL_SCANCODE_RCTRL, SDL_SCANCODE_LSHIFT, SDL_SCANCODE_RSHIFT
    };

    void sendNativePaste(bool withShift = false) const {
        // Preserve modifiers the user is still holding for their next key.
        bool ctrl = keys[SDL_SCANCODE_LCTRL] || keys[SDL_SCANCODE_RCTRL];
        bool shift = keys[SDL_SCANCODE_LSHIFT] || keys[SDL_SCANCODE_RSHIFT];
        if (!withShift) {
            for (auto key : {SDL_SCANCODE_LSHIFT, SDL_SCANCODE_RSHIFT})
                if (keys[key]) sendKey(key, false);
        } else if (!shift) {
            sendKey(SDL_SCANCODE_LSHIFT, true);
        }
        if (!ctrl) sendKey(SDL_SCANCODE_LCTRL, true);
        sendKey(SDL_SCANCODE_V, true);
        sendKey(SDL_SCANCODE_V, false);
        if (!ctrl) sendKey(SDL_SCANCODE_LCTRL, false);
        if (!withShift) {
            for (auto key : {SDL_SCANCODE_LSHIFT, SDL_SCANCODE_RSHIFT})
                if (keys[key]) sendKey(key, true);
        } else if (!shift) {
            sendKey(SDL_SCANCODE_LSHIFT, false);
        }
    }

    bool shortcut(const SDL_KeyboardEvent& e) {
        auto key = e.keysym.scancode;
        bool down = e.type == SDL_KEYDOWN;
        if (key == SDL_SCANCODE_V && localV) {
            if (!down) localV = false;
            return true;
        }
        auto mod = e.keysym.mod;
        if (key == SDL_SCANCODE_V && down && !e.repeat && !keys[key] && (mod & KMOD_CTRL) &&
            !(mod & (KMOD_GUI | KMOD_MODE))) {
            if (pasteMode == PasteMode::Kvm) {
                if (!fleet && typing && (mod & KMOD_ALT) && !(mod & KMOD_SHIFT)) {
                    localV = true;
                    auto other = keys;
                    for (auto k : {SDL_SCANCODE_LCTRL, SDL_SCANCODE_RCTRL, SDL_SCANCODE_LALT, SDL_SCANCODE_RALT})
                        other.reset(k);
                    if (!buttons && other.none() && !typing->text) typing->begin(true, typing->read());
                    return true;
                }
            } else if (pasteMode == PasteMode::CtrlAltV) {
                if ((mod & KMOD_ALT) && !(mod & KMOD_SHIFT)) {
                    localV = true;
                    sameTarget = false;
                    if (!clipboard.inFlight()) clipboard.begin();
                    return true;
                }
            } else if (!(mod & KMOD_ALT)) {
                if (pasteMode == PasteMode::CtrlV && (mod & KMOD_SHIFT)) {
                    localV = true;
                    sameTarget = false;
                    if (allowed & input::keyboard) sendNativePaste();
                    return true;
                }
                if (pasteMode == PasteMode::CtrlV || (mod & KMOD_SHIFT)) {
                    localV = true;
                    if (clipboard.inFlight()) {
                        sameTarget = false;
                    } else {
                        auto other = keys;
                        for (auto modifier : modifiers) other.reset(modifier);
                        sameTarget = !buttons && other.none();
                        clipboard.begin();
                    }
                    return true;
                }
            }
        }
        if (down && typing && typing->text) {
            typing->cancel(*this);
            if (key == SDL_SCANCODE_ESCAPE) return true;
        }
        // Only releasing the original chord is safe while waiting for SSH.
        if (down || std::find(std::begin(modifiers), std::end(modifiers), key) == std::end(modifiers))
            sameTarget = false;
        return false;
    }

    static bool shortcutModifiers(Uint16 mods) {
        return (mods & (KMOD_GUI | KMOD_LALT)) ||
               ((mods & (KMOD_CTRL | KMOD_RALT)) && !(mods & KMOD_MODE));
    }

    bool localTextKey(const SDL_KeyboardEvent& e) const {
        if (shortcutModifiers(e.keysym.mod)) return false;
        const auto sym = e.keysym.sym;
        if (sym >= SDLK_SPACE && sym != SDLK_DELETE && !(sym & SDLK_SCANCODE_MASK)) return true;
        const auto key = e.keysym.scancode;
        // Dead keys can have no SDL key symbol on the local keyboard map.
        if (sym == SDLK_UNKNOWN && ((key >= SDL_SCANCODE_A && key <= SDL_SCANCODE_0) ||
            (key >= SDL_SCANCODE_SPACE && key <= SDL_SCANCODE_SLASH) ||
            key == SDL_SCANCODE_NONUSBACKSLASH)) return true;
        if ((key >= SDL_SCANCODE_KP_DIVIDE && key <= SDL_SCANCODE_KP_PLUS) ||
            ((e.keysym.mod & KMOD_NUM) && key >= SDL_SCANCODE_KP_1 && key <= SDL_SCANCODE_KP_PERIOD) ||
            key == SDL_SCANCODE_KP_EQUALS || key == SDL_SCANCODE_KP_COMMA ||
            (key >= SDL_SCANCODE_INTERNATIONAL1 && key <= SDL_SCANCODE_LANG9)) return true;
        if (!composing) return false;
        return key == SDL_SCANCODE_BACKSPACE || key == SDL_SCANCODE_ESCAPE ||
               key == SDL_SCANCODE_RETURN || key == SDL_SCANCODE_KP_ENTER || key == SDL_SCANCODE_TAB ||
               key == SDL_SCANCODE_HOME || key == SDL_SCANCODE_END ||
               (key >= SDL_SCANCODE_RIGHT && key <= SDL_SCANCODE_UP) ||
               key == SDL_SCANCODE_PAGEUP || key == SDL_SCANCODE_PAGEDOWN;
    }

    void commitText(const SDL_TextInputEvent& e) {
        composing = false;
        if (shortcutModifiers(textMods)) return;
        const size_t size = strnlen(e.text, sizeof e.text);
        uint32_t codes[SF_TEXT_LIMIT];
        if (!sf_text_decode(reinterpret_cast<const uint8_t*>(e.text), size, codes)) return;
        interruptPaste();
        uint8_t message[7 + SF_TEXT_LIMIT]{SF_TEXT_COMMIT, 0, 0, 0, 0, 0, uint8_t(size)};
        std::memcpy(message + 7, e.text, size);
        if (!writeRecord(message, 7 + size))
            throw std::runtime_error("Remote input disconnected");
    }

    // Both physical and generated keys use the active transport's wire format.
    // SFI2 takes USB usages in the last word, SSH evdev in the first.
    bool sendKey(SDL_Scancode key, bool down) const {
        if (fleet) {
            if (!input::keyCode(key)) return false;
            send(down ? 17 : 18, 0, 0, key);
        } else {
            auto code = evdev(key);
            if (!code) return false;
            send(down ? 17 : 18, code);
        }
        return true;
    }

    // One atomic pipe write. Don't stall the local UI or drop a key-up if
    // the SSH peer stops reading: disconnect so the host releases the seat.
    static bool record(uint8_t action, uint16_t x, uint16_t y, uint16_t steps) {
        uint8_t msg[]{action, uint8_t(x >> 8), uint8_t(x), uint8_t(y >> 8),
                      uint8_t(y), uint8_t(steps >> 8), uint8_t(steps)};
        return writeRecord(msg, sizeof msg);
    }

    static bool writeRecord(const uint8_t* message, size_t length) {
        ssize_t n;
        do n = write(STDOUT_FILENO, message, length); while (n < 0 && errno == EINTR);
        return n == ssize_t(length);
    }

public:
    ClickReceipts clicks;

    static void send(uint8_t action, uint16_t x = 0, uint16_t y = 0, uint16_t steps = 0) {
        if (!record(action, x, y, steps))
            throw std::runtime_error("Remote input disconnected");
    }

    explicit Input(int socket = -1, Clipboard::Reader reader = nullptr,
                   std::optional<unsigned> roles = {}, unsigned sshRoles = input::keyboard | input::mouse,
                   PasteMode mode = PasteMode::Standard, Clipboard::Writer writer = nullptr,
                   Clipboard::Clock clock = Clipboard::bootTime, bool localText = false,
                   Timing *viewerTiming = nullptr)
        : fleet(roles), allowed(roles.value_or(sshRoles)), pasteMode(mode),
          nativeText(localText && !fleet && (allowed & input::keyboard)),
          timing(viewerTiming),
          clipboard(socket, (allowed & input::keyboard) ? reader : nullptr, writer, clock) {
        if ((allowed & input::keyboard) && reader)
            typing.emplace(reader, clock);
    }

    bool typingClipboard() const {
        return typing && (typing->text || typing->result != PasteResult::Idle);
    }
    bool pasting() const { return typingClipboard() || clipboard.pending(); }
    bool canTypeText() const {
        return typing && focused && !composing && !localV && textKeys.none() && inputIdle();
    }
    bool typePassword(Clipboard::Text value) {
        if (!canTypeText() || clicks.pending() || clicks.warning()) return false;
        typing->begin(false, std::move(value));
        return true;
    }
    bool typeClipboard() {
        if (!canTypeText()) return false;
        typing->begin(false, typing->read());
        return true; // pollPaste reports rejection as well as completion.
    }
    void interruptPaste() {
        sameTarget = false;
        if (typing) typing->cancel(*this);
    }
    PasteState pasteState() const { return clipboard.status(); }
    void videoAttached(bool attached) {
        interruptPaste();
        clipboard.videoAttached(attached);
    }

    // Call only after draining the event queue, including focus and pause.
    PasteResult pollPaste(bool active) {
        if (!active) interruptPaste();
        if (typingClipboard() || (typing && !fleet && pasteMode == PasteMode::Kvm))
            return typing->poll(*this, focused && !localV && keys.none() && !buttons);
        auto result = clipboard.poll();
        if (result != PasteResult::Copied || !focused || !sameTarget ||
            !(allowed & input::keyboard) || pasteState() != PasteState::Ready) return result;

        sendNativePaste(pasteMode == PasteMode::Terminal);
        return PasteResult::Sent;
    }

    ~Input() {
        if (nativeText && focused) SDL_StopTextInput();
        if (focused && (!fleet || *fleet)) record(fleet ? 19 : 4, 0, 0, 0); // EOF also releases the seat.
    }

    void focus(bool active) {
        if (focused == active) return;
        if (nativeText) {
            if (active) SDL_StartTextInput();
            else SDL_StopTextInput();
            textMods = 0;
        }
        if (!active) {
            interruptPaste();
            composing = false;
            localV = false;
            keys.reset();
            textKeys.reset();
            buttons = 0;
            scroll_x = scroll_y = 0;
            if (!fleet) send(4);
        }
        // SFI2 action 4 releases buttons only. Disarm the whole lease on
        // focus loss, including held modifiers, and explicitly re-arm on gain.
        if (fleet && *fleet) send(19, 0, 0, active ? *fleet : 0);
        focused = active;
    }

    static bool pointerEvent(Uint32 type) {
        return type == SDL_MOUSEMOTION || type == SDL_MOUSEBUTTONDOWN ||
               type == SDL_MOUSEBUTTONUP || type == SDL_MOUSEWHEEL;
    }

    bool canClick() const { return focused && (allowed & input::mouse) && inputIdle(); }
    bool canFitDesktop() const { return canClick() && !composing; }
    bool claimsWindow(const SDL_Event& e, PointerView view) const {
        if (e.type == SDL_KEYDOWN) {
            const auto key = e.key.keysym.scancode;
            // Focus changes can synthesize held modifiers. Wait for a real
            // key or an in-picture press, never a hover, wheel or release.
            return (allowed & input::keyboard) && !e.key.repeat && key < SDL_SCANCODE_LCTRL &&
                   key != SDL_SCANCODE_F11 && input::keyCode(key);
        }
        if (!(allowed & input::mouse) || e.type != SDL_MOUSEBUTTONDOWN ||
            (e.button.button != SDL_BUTTON_LEFT && e.button.button != SDL_BUTTON_RIGHT)) return false;
        const auto point = view.point(e.button.x, e.button.y);
        return point && point->inside;
    }
    bool canFitWindow(bool localFocus) const {
        return fleet && (allowed & input::mouse) && localFocus == focused && inputIdle();
    }

    bool fitWindow(AppSize size, bool oversize, bool localFocus) {
        if (!canFitWindow(localFocus)) return false;
        const uint16_t x = uint16_t(0x8000 | size.width);
        const uint16_t y = uint16_t((oversize ? 0x8000 : 0) | size.height);
        if (focused) {
            send(5, x, y, 2);
        } else {
            // The relay requires mouse selection even for sizing. Scope it
            // to one atomic pipe write; never change focus or select keys.
            const uint8_t records[]{
                19, 0, 0, 0, 0, 0, input::mouse,
                5, uint8_t(x >> 8), uint8_t(x), uint8_t(y >> 8), uint8_t(y), 0, 2,
                19, 0, 0, 0, 0, 0, 0,
            };
            if (!writeRecord(records, sizeof records))
                throw std::runtime_error("Remote input disconnected");
        }
        return true;
    }

    bool click(int x, int y, int width, int height) {
        if (!canClick() || x < 0 || y < 0 || x >= width || y >= height) return false;
        // Screenshot pixels already refer to the encoded image. Use the
        // same permission, normalization and release path as local input.
        SDL_Event event{};
        event.button.button = SDL_BUTTON_LEFT;
        event.button.x = x;
        event.button.y = y;
        event.type = SDL_MOUSEBUTTONDOWN;
        handle(event, SDL_Rect{0, 0, width, height});
        event.type = SDL_MOUSEBUTTONUP;
        handle(event, SDL_Rect{0, 0, width, height});
        return true;
    }

    // Returns true for the local fullscreen shortcut only.
    bool handle(const SDL_Event& e, PointerView view) {
        if (!focused) return false;
        const bool explicitTyping = typing && typing->text && !typing->fromChord;
        if (explicitTyping && ((pointerEvent(e.type) && e.type != SDL_MOUSEMOTION) ||
                               e.type == SDL_KEYDOWN || e.type == SDL_KEYUP)) {
            interruptPaste();
            if (e.type == SDL_KEYDOWN && e.key.keysym.scancode == SDL_SCANCODE_ESCAPE) return false;
        }
        if (nativeText || typing) {
            if (e.type == SDL_TEXTINPUT) {
                composing = false;
                if (explicitTyping) interruptPaste();
                if (nativeText) commitText(e.text);
                return false;
            }
            if (e.type == SDL_TEXTEDITING) {
                composing = e.edit.text[0] != '\0';
                if (composing && explicitTyping) interruptPaste();
                return false;
            }
#if SDL_VERSION_ATLEAST(2,0,22)
            if (e.type == SDL_TEXTEDITING_EXT) {
                composing = e.editExt.text && e.editExt.text[0];
                if (composing && explicitTyping) interruptPaste();
                return false;
            }
#endif
            if (e.type == SDL_KEYDOWN || e.type == SDL_KEYUP) textMods = e.key.keysym.mod;
        }
        if (e.type == SDL_KEYDOWN || e.type == SDL_KEYUP) {
            if ((clipboard.enabled() || pasteMode != PasteMode::Standard) && shortcut(e.key)) return false;
            auto key = e.key.keysym.scancode;
            bool down = e.type == SDL_KEYDOWN;
            if (key == SDL_SCANCODE_F11) return down && !e.key.repeat;
            if (nativeText && !down && unsigned(key) < textKeys.size()) textKeys.reset(key);
            if (nativeText && down && localTextKey(e.key)) {
                if (unsigned(key) < textKeys.size()) textKeys.set(key);
                if (key == SDL_SCANCODE_ESCAPE) composing = false;
                return false;
            }
            if ((allowed & input::keyboard) && !e.key.repeat && unsigned(key) < keys.size() &&
                keys[key] != down && sendKey(key, down)) {
                if (down && timing && timing->enabled()) timing->record('K', {Timing::now()});
                keys[key] = down;
                auto mod = e.key.keysym.mod;
                if (down && (mod & KMOD_CTRL) && !(mod & (KMOD_ALT | KMOD_GUI | KMOD_MODE)) &&
                    (key == SDL_SCANCODE_C || (key == SDL_SCANCODE_X && !(mod & KMOD_SHIFT))))
                    clipboard.armRead();
            }
            return false;
        }

        if (!(allowed & input::mouse)) return false;
        int x, y;
        switch (e.type) {
            case SDL_MOUSEMOTION: x = e.motion.x; y = e.motion.y; break;
            case SDL_MOUSEBUTTONDOWN:
            case SDL_MOUSEBUTTONUP: x = e.button.x; y = e.button.y; break;
            case SDL_MOUSEWHEEL:
#if SDL_VERSION_ATLEAST(2,26,0)
                x = e.wheel.mouseX; y = e.wheel.mouseY;
#else
                SDL_GetMouseState(&x, &y);
#endif
                break;
            default: return false;
        }
        if (e.type != SDL_MOUSEMOTION || (!typingClipboard() && pasteMode != PasteMode::Kvm))
            interruptPaste();
        // Ignore the local letterbox, but finish drags even beyond the edge.
        // The host alone unpads the encoded frame using fx and fy.
        const auto point = view.point(x, y);
        if (!point || (!point->inside &&
            (!buttons || (e.type != SDL_MOUSEMOTION && e.type != SDL_MOUSEBUTTONUP)))) return false;
        const uint16_t nx = point->x, ny = point->y;
        if (e.type == SDL_MOUSEMOTION) {
            send(0, nx, ny);
        } else if (e.type == SDL_MOUSEWHEEL) {
            auto scroll = [&](int action, double& remainder, double delta) {
                remainder += delta;
                int steps = std::clamp(int(remainder), -32768, 32767);
                if (steps) send(action, nx, ny, steps);
                remainder -= steps;
            };
            const int direction = e.wheel.direction == SDL_MOUSEWHEEL_FLIPPED ? -1 : 1;
#if SDL_VERSION_ATLEAST(2,0,18)
            scroll(3, scroll_y, -direction * (e.wheel.preciseY ? e.wheel.preciseY : e.wheel.y));
            scroll(10, scroll_x, direction * (e.wheel.preciseX ? e.wheel.preciseX : e.wheel.x));
#else
            scroll(3, scroll_y, -direction * e.wheel.y);
            scroll(10, scroll_x, direction * e.wheel.x);
#endif
        } else {
            int action;
            switch (e.button.button) {
                case SDL_BUTTON_LEFT: action = 1; break;
                case SDL_BUTTON_RIGHT: action = 8; break;
                case SDL_BUTTON_MIDDLE:
                    if (fleet) return false; // 19 on SFI2 selects capabilities, never a button.
                    action = 19;
                    break;
                default: return false;
            }
            unsigned mask = SDL_BUTTON(e.button.button);
            bool down = e.type == SDL_MOUSEBUTTONDOWN;
            if (bool(buttons & mask) != down) {
                buttons ^= mask;
                send(action + !down, nx, ny, down ? clicks.press() : 0);
            }
        }
        return false;
    }
};

} // namespace sf
