#include "../host/receiver_input.hpp"
#include <array>
#include <cassert>
#include <fcntl.h>
#include <string>
#include <string_view>

// No SDL video initialization, live input or access to a system clipboard.
static constexpr auto chord = KMOD_LCTRL | KMOD_RSHIFT;
static unsigned reads;
static std::string sample;
static unsigned writes;
static std::chrono::nanoseconds tick{};
static void writeSample(const char *text) {
    ++writes;
    sample = text;
}
static sf::Clipboard::Text readSample() {
    ++reads;
    return {strdup(sample.c_str()), std::free};
}
static unsigned wiped;
static sf::Clipboard::Text readSensitive() {
    ++reads;
    return {strdup(sample.c_str()), [](void *p) {
        for (size_t i = 0; i < sample.size(); ++i) assert(static_cast<char *>(p)[i] == 0);
        ++wiped;
        std::free(p);
    }};
}

int main() {
    int channel[2];
    if (pipe2(channel, O_NONBLOCK) || dup2(channel[1], STDOUT_FILENO) < 0) return 1;
    close(channel[1]);
    auto expect = [&](std::array<uint8_t, 7> expected) {
        std::array<uint8_t, 7> actual;
        ssize_t n = read(channel[0], actual.data(), actual.size());
        assert(n == 7 && actual == expected);
    };
    auto quiet = [&] {
        uint8_t byte;
        ssize_t n = read(channel[0], &byte, 1);
        assert(n < 0 && errno == EAGAIN);
    };
    {
        // Keep native ultrawide sizes that fit the pixel budget. Over-budget
        // layouts must shrink on both axes, not just crop the height.
        using sf::AppSize;
        assert((sf::appFitSize({5120, 1600}) == AppSize{5120, 1600}));
        assert((sf::appFitSize({5120, 1080}) == AppSize{5120, 1080}));
        assert((sf::appFitSize({321, 241}) == AppSize{320, 240}));
        const AppSize view{3816, 1510};
        assert((sf::appFitSize(view.scaled(75)) == AppSize{2862, 1132}));
        assert((sf::appFitSize(view.scaled(50)) == AppSize{1908, 754}));
        assert(!sf::appFitSize(AppSize{640, 478}.scaled(50)).width);
        assert((sf::appFitSize(AppSize{6400, 2400}.scaled(75)) == AppSize{4800, 1800}));
        assert(!sf::appFitSize({319, 240}).width && !sf::appFitSize({5120, 239}).height);
        const auto capped = sf::appFitSize({5120, 2160});
        assert(capped.width < 5120 && capped.height < 2160 && !((capped.width | capped.height) & 1));
        assert(((capped.width + 15) & ~15) * ((capped.height + 15) & ~15) <= 4096 * 2304);
        assert(std::abs(capped.width * 2160 - capped.height * 5120) < 2 * 5120);
        const auto padded = sf::appFitSize({5118, 1842}); // Raw pixels fit, coded macroblocks do not.
        assert((padded != AppSize{5118, 1842}));
        assert(((padded.width + 15) & ~15) * ((padded.height + 15) & ~15) <= 4096 * 2304);

        sf::AutoFit fit;
        fit.observe({1001, 711}, 100);
        fit.observe({1201, 791}, 490);
        assert(!fit.pending(989));
        const AppSize first{1200, 790};
        assert(fit.pending(990) == first);
        // Waiting for permission or held input must not discard the last tile.
        assert(fit.pending(2000) == first);
        fit.sent(first);
        fit.observe({1200, 790}, 2100);
        assert(!fit.pending(3000)); // Same bounded target, even if the app denied Fit.
        fit.observe({1200, 834}, 3100); // Pinned strip removed.
        fit.hide();
        assert(!fit.pending(5000));
        fit.observe({1200, 834}, 5000);
        assert(!fit.pending(5499));
        assert((fit.pending(5500) == AppSize{1200, 834}));
        fit.observe({5120, 1080}, 5600);
        const AppSize ultrawide{5120, 1080};
        assert(fit.pending(6100) == ultrawide);
        fit.sent(ultrawide);
        fit.observe({10240, 2160}, 6200);
        assert(!fit.pending(7000)); // A wider layout caps to the target already sent.
    }
    {
        sf::Input viewer(-1, nullptr, 3);
        const sf::AppSize size{5120, 1600};
        assert(!viewer.fitWindow(size, false, true)); // SDL focus and role selection must agree.
        assert(!viewer.canFitDesktop());
        quiet();
        assert(viewer.fitWindow(size, false, false));
        expect({19, 0, 0, 0, 0, 0, 2});
        expect({5, 0x94, 0, 0x06, 0x40, 0, 2});
        expect({19, 0, 0, 0, 0, 0, 0});
        assert(!viewer.canClick());
        quiet();

        viewer.focus(true);
        expect({19, 0, 0, 0, 0, 0, 3});
        assert(!viewer.fitWindow(size, false, false));
        assert(viewer.canFitDesktop());
        SDL_Event event{};
        event.type = SDL_KEYDOWN;
        event.key.keysym.scancode = SDL_SCANCODE_A;
        viewer.handle(event, {});
        expect({17, 0, 0, 0, 0, 0, 4});
        assert(!viewer.fitWindow(size, false, true));
        assert(!viewer.canFitDesktop());
        quiet();
        event.type = SDL_KEYUP;
        viewer.handle(event, {});
        expect({18, 0, 0, 0, 0, 0, 4});
        event = {};
        event.type = SDL_MOUSEBUTTONDOWN;
        event.button.button = SDL_BUTTON_LEFT;
        const SDL_Rect view{0, 0, 100, 100};
        viewer.handle(event, view);
        expect({1, 0, 0, 0, 0, 0, 0});
        assert(!viewer.fitWindow(size, false, true));
        assert(!viewer.canFitDesktop());
        quiet();
        event.type = SDL_MOUSEBUTTONUP;
        viewer.handle(event, view);
        expect({2, 0, 0, 0, 0, 0, 0});
        assert(viewer.canFitDesktop());
        assert(viewer.fitWindow(size, true, true));
        expect({5, 0x94, 0, 0x86, 0x40, 0, 2});
        quiet(); // Fit adds no role selection, key or mouse press.
        viewer.focus(false);
        expect({19, 0, 0, 0, 0, 0, 0});
        sf::Input keyboardOnly(-1, nullptr, 1);
        assert(!keyboardOnly.fitWindow(size, false, false));
        keyboardOnly.focus(true);
        expect({19, 0, 0, 0, 0, 0, 1});
        assert(!keyboardOnly.canFitDesktop());
        keyboardOnly.focus(false);
        expect({19, 0, 0, 0, 0, 0, 0});
        sf::Input mouseOnly(-1, nullptr, 2);
        mouseOnly.focus(true);
        expect({19, 0, 0, 0, 0, 0, 2});
        mouseOnly.focus(false);
        expect({19, 0, 0, 0, 0, 0, 0});
        sf::Input watching(-1, nullptr, 0);
        watching.focus(true);
        SDL_Event press{};
        press.type = SDL_KEYDOWN;
        press.key.keysym.scancode = SDL_SCANCODE_F8;
        assert(keyboardOnly.claimsWindow(press, {}));
        assert(!watching.claimsWindow(press, {}) && !mouseOnly.claimsWindow(press, {}));
        press.key.repeat = 1;
        assert(!keyboardOnly.claimsWindow(press, {}));
        press.key.repeat = 0;
        press.key.keysym.scancode = SDL_SCANCODE_F11;
        assert(!keyboardOnly.claimsWindow(press, {}));
        press.key.keysym.scancode = SDL_SCANCODE_LSHIFT;
        assert(!keyboardOnly.claimsWindow(press, {}));
        press = {};
        press.type = SDL_MOUSEBUTTONDOWN;
        press.button.button = SDL_BUTTON_RIGHT;
        press.button.x = 10;
        const sf::PointerView picture{10, 0, 100, 100};
        assert(mouseOnly.claimsWindow(press, picture));
        assert(!keyboardOnly.claimsWindow(press, picture));
        press.button.x = 9;
        assert(!mouseOnly.claimsWindow(press, picture));
        press.button.x = 10;
        press.type = SDL_MOUSEBUTTONUP;
        assert(!mouseOnly.claimsWindow(press, picture));
        quiet();
    }
    {
        int clipboard[2];
        assert(socketpair(AF_UNIX, SOCK_STREAM, 0, clipboard) == 0);
        sf::Input viewer(clipboard[0], readSample, 3);
        viewer.focus(true);
        expect({19, 0, 0, 0, 0, 0, 3});
        viewer.videoAttached(true);
        assert(!viewer.fitWindow({640, 480}, false, true));
        assert(!viewer.canFitDesktop());
        quiet(); // Neither action may interrupt a clipboard exchange.
        viewer.videoAttached(false);
        assert(viewer.canFitDesktop());
        assert(viewer.fitWindow({640, 480}, false, true));
        expect({5, 0x82, 0x80, 1, 0xe0, 0, 2});
        viewer.focus(false);
        expect({19, 0, 0, 0, 0, 0, 0});
        close(clipboard[1]);
    }
    for (unsigned mask = 0; mask < 4; ++mask) {
        sf::Input app(-1, nullptr, {}, mask);
        SDL_Rect view{0, 0, 100, 100};
        app.focus(true);
        SDL_Event event{};
        event.type = SDL_KEYDOWN;
        event.key.keysym.scancode = SDL_SCANCODE_A;
        app.handle(event, view);
        if (mask & 1) expect({17, 0, KEY_A, 0, 0, 0, 0});
        quiet();
        event = {};
        event.type = SDL_MOUSEBUTTONDOWN;
        event.button.button = SDL_BUTTON_LEFT;
        app.handle(event, view);
        if (mask & 2) expect({1, 0, 0, 0, 0, 0, 0});
        quiet();
        app.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
    }
    {
        sf::Input input;
        SDL_Rect view = sf::fit(201, 101, 100, 100);
        auto key = [&](SDL_Scancode code, bool down, bool repeat = false) {
            SDL_Event e{};
            e.type = down ? SDL_KEYDOWN : SDL_KEYUP;
            e.key.keysym.scancode = code;
            e.key.repeat = repeat;
            return input.handle(e, view);
        };
        auto button = [&](int which, int x, bool down) {
            SDL_Event e{};
            e.type = down ? SDL_MOUSEBUTTONDOWN : SDL_MOUSEBUTTONUP;
            e.button.button = which;
            e.button.x = x;
            e.button.y = 50;
            input.handle(e, view);
        };
        key(SDL_SCANCODE_A, true);
        button(SDL_BUTTON_LEFT, 100, true);
        input.focus(true);
        assert(key(SDL_SCANCODE_F11, true));
        assert(!key(SDL_SCANCODE_F11, true, true));
        key(SDL_SCANCODE_F11, false);
        button(SDL_BUTTON_LEFT, 49, true); // In the local letterbox.
        quiet();

        key(SDL_SCANCODE_RCTRL, true);
        key(SDL_SCANCODE_C, true);
        key(SDL_SCANCODE_C, true, true);
        key(SDL_SCANCODE_C, false);
        expect({17, 0, KEY_RIGHTCTRL, 0, 0, 0, 0});
        expect({17, 0, KEY_C, 0, 0, 0, 0});
        expect({18, 0, KEY_C, 0, 0, 0, 0});
        button(SDL_BUTTON_RIGHT, 100, true);
        expect({8, 128, 0, 128, 0, 0, 0});
        input.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        key(SDL_SCANCODE_A, true);
        input.focus(true);
        key(SDL_SCANCODE_RCTRL, false);
        button(SDL_BUTTON_RIGHT, 100, false);
        quiet();

        button(SDL_BUTTON_LEFT, 50, true);
        expect({1, 0, 0, 128, 0, 0, 0});
        SDL_Event drag{};
        drag.type = SDL_MOUSEMOTION;
        drag.motion.x = 200;
        drag.motion.y = 100;
        input.handle(drag, view);
        expect({0, 255, 255, 255, 255, 0, 0});
        button(SDL_BUTTON_LEFT, 200, false);
        expect({2, 255, 255, 128, 0, 0, 0});
#if SDL_VERSION_ATLEAST(2,26,0)
        SDL_Event wheel{};
        wheel.type = SDL_MOUSEWHEEL;
        wheel.wheel.mouseX = 100;
        wheel.wheel.mouseY = 50;
        wheel.wheel.preciseY = 0.5;
        input.handle(wheel, view);
        quiet();
        wheel.wheel.preciseX = 2;
        input.handle(wheel, view);
        expect({3, 128, 0, 128, 0, 255, 255});
        expect({10, 128, 0, 128, 0, 0, 2});
#endif
        key(SDL_SCANCODE_LSHIFT, true);
        expect({17, 0, KEY_LEFTSHIFT, 0, 0, 0, 0});
    }
    expect({4, 0, 0, 0, 0, 0, 0});
    quiet();
    {
        sf::Input input;
        input.focus(true);
        // Two monitors report the same logical window size, but fractional
        // scaling shifts the first drawable column of the centered picture.
        sf::PointerView view{sf::fit(302, 150, 100, 100), 201, 100, 302, 150};
        SDL_Event button{};
        button.type = SDL_MOUSEBUTTONDOWN;
        button.button.button = SDL_BUTTON_LEFT;
        button.button.x = 50;
        button.button.y = 50;
        input.handle(button, view);
        quiet(); // 50 * 302 / 201 is still left of drawable column 76.
        button.button.x = 51;
        input.handle(button, view);
        expect({1, 1, 20, 128, 219, 0, 0});
        button.button.x = 0;
        button.button.button = SDL_BUTTON_RIGHT;
        input.handle(button, view);
        quiet(); // Don't start a second button in the letterbox while dragging.
        // Resize during the drag: release uses the new axes and clamps x.
        sf::PointerView resized{sf::fit(361, 202, 100, 100), 241, 101, 361, 202};
        button.type = SDL_MOUSEBUTTONUP;
        button.button.button = SDL_BUTTON_LEFT;
        input.handle(button, resized);
        expect({2, 0, 0, 127, 92, 0, 0});
        const sf::PointerView twoX{sf::fit(400, 200, 200, 100), 200, 100, 400, 200};
        SDL_Event motion{};
        motion.type = SDL_MOUSEMOTION;
        motion.motion.x = 199;
        motion.motion.y = 99;
        input.handle(motion, twoX);
        expect({0, 255, 255, 255, 255, 0, 0});
#if SDL_VERSION_ATLEAST(2,26,0)
        SDL_Event wheel{};
        wheel.type = SDL_MOUSEWHEEL;
        wheel.wheel.mouseX = 199;
        wheel.wheel.mouseY = 99;
        wheel.wheel.y = 1;
        wheel.wheel.direction = SDL_MOUSEWHEEL_FLIPPED;
        input.handle(wheel, twoX);
        expect({3, 255, 255, 255, 255, 0, 1});
#endif
        input.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        assert(!input.click(0, 0, 100, 100));
        input.focus(true);
        assert(input.click(99, 99, 100, 100));
        expect({1, 255, 255, 255, 255, 0, 0});
        expect({2, 255, 255, 255, 255, 0, 0});
    }
    expect({4, 0, 0, 0, 0, 0, 0});
    quiet();
    {
        sf::Input input(-1, readSample, {}, 3, sf::PasteMode::Standard, writeSample,
                        sf::Clipboard::bootTime, true);
        auto key = [&](SDL_Scancode scan, SDL_Keycode sym, Uint16 mods, bool down) {
            SDL_Event e{};
            e.type = down ? SDL_KEYDOWN : SDL_KEYUP;
            e.key.keysym = {scan, sym, mods, 0};
            input.handle(e, {});
        };
        SDL_Event preedit{};
        preedit.type = SDL_TEXTEDITING;
        strcpy(preedit.edit.text, "draft");
        SDL_Event commit{};
        commit.type = SDL_TEXTINPUT;
        const char* composition = "漢字 e\u0301🙂";
        strcpy(commit.text.text, composition);
        auto expectText = [&] {
            const size_t len = strlen(composition);
            expect({SF_TEXT_COMMIT, 0, 0, 0, 0, 0, uint8_t(len)});
            char bytes[SF_TEXT_LIMIT];
            assert(read(channel[0], bytes, sizeof bytes) == ssize_t(len));
            assert(std::string_view(bytes, len) == composition);
            quiet();
        };

        const auto priorReads = reads, priorWrites = writes;
        input.focus(true);
        key(SDL_SCANCODE_LSHIFT, SDLK_LSHIFT, KMOD_LSHIFT, true);
        expect({17, 0, KEY_LEFTSHIFT, 0, 0, 0, 0});
        key(SDL_SCANCODE_APOSTROPHE, SDLK_UNKNOWN, KMOD_LSHIFT, true);
        key(SDL_SCANCODE_APOSTROPHE, SDLK_UNKNOWN, KMOD_LSHIFT, false);
        key(SDL_SCANCODE_E, SDLK_e, KMOD_LSHIFT, true);
        input.handle(preedit, {});
        key(SDL_SCANCODE_RETURN, SDLK_RETURN, KMOD_LSHIFT, true);
        key(SDL_SCANCODE_RETURN, SDLK_RETURN, KMOD_LSHIFT, false);
        quiet(); // No raw letter, confirmation key, or uncommitted preedit.
        input.handle(commit, {});
        expectText();
        key(SDL_SCANCODE_E, SDLK_e, KMOD_LSHIFT, false);
        key(SDL_SCANCODE_LSHIFT, SDLK_LSHIFT, 0, false);
        expect({18, 0, KEY_LEFTSHIFT, 0, 0, 0, 0});

        key(SDL_SCANCODE_LCTRL, SDLK_LCTRL, KMOD_LCTRL, true);
        key(SDL_SCANCODE_V, SDLK_v, KMOD_LCTRL, true);
        key(SDL_SCANCODE_V, SDLK_v, KMOD_LCTRL, false);
        expect({17, 0, KEY_LEFTCTRL, 0, 0, 0, 0});
        expect({17, 0, KEY_V, 0, 0, 0, 0});
        expect({18, 0, KEY_V, 0, 0, 0, 0});
        input.handle(commit, {});
        quiet(); // A shortcut has exactly one physical dispatch.
        key(SDL_SCANCODE_LCTRL, SDLK_LCTRL, 0, false);
        expect({18, 0, KEY_LEFTCTRL, 0, 0, 0, 0});
        assert(reads == priorReads && writes == priorWrites);

        input.handle(preedit, {});
        input.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        input.handle(commit, {});
        quiet();
        input.focus(true);
        key(SDL_SCANCODE_RETURN, SDLK_RETURN, 0, true);
        key(SDL_SCANCODE_RETURN, SDLK_RETURN, 0, false);
        expect({17, 0, KEY_ENTER, 0, 0, 0, 0});
        expect({18, 0, KEY_ENTER, 0, 0, 0, 0});
        key(SDL_SCANCODE_KP_1, SDLK_KP_1, 0, true);
        key(SDL_SCANCODE_KP_1, SDLK_KP_1, 0, false);
        expect({17, 0, KEY_KP1, 0, 0, 0, 0});
        expect({18, 0, KEY_KP1, 0, 0, 0, 0});
    }
    expect({4, 0, 0, 0, 0, 0, 0});
    quiet();
    using Result = sf::PasteResult;
    using State = sf::PasteState;
    auto key = [](sf::Input& input, SDL_Scancode key, bool down, int mod = 0, bool repeat = false) {
        SDL_Event e{};
        e.type = down ? SDL_KEYDOWN : SDL_KEYUP;
        e.key.keysym.scancode = key;
        e.key.keysym.mod = mod;
        e.key.repeat = repeat;
        input.handle(e, {});
    };
    // The same physical events must never leak SSH evdev or its middle
    // button action (19, the capability selector on SFI2) to a fleet seat.
    for (unsigned roles : {0u, 1u, 2u, 3u}) {
        sf::Input fleet(-1, nullptr, roles);
        auto button = [&](int which, bool down) {
            SDL_Event e{};
            e.type = down ? SDL_MOUSEBUTTONDOWN : SDL_MOUSEBUTTONUP;
            e.button.button = which;
            e.button.x = e.button.y = 50;
            fleet.handle(e, SDL_Rect{0, 0, 101, 101});
        };
        key(fleet, SDL_SCANCODE_A, true);
        button(SDL_BUTTON_LEFT, true);
        quiet();
        fleet.focus(true);
        if (roles) expect({19, 0, 0, 0, 0, 0, uint8_t(roles)});
        button(SDL_BUTTON_MIDDLE, true);
        button(SDL_BUTTON_MIDDLE, false);
        key(fleet, SDL_SCANCODE_F24, true); // Not supported on the scoped channel.
        quiet();
        key(fleet, SDL_SCANCODE_LSHIFT, true);
        key(fleet, SDL_SCANCODE_A, true);
        key(fleet, SDL_SCANCODE_A, false);
        if (roles & 1) {
            expect({17, 0, 0, 0, 0, 0, 225});
            expect({17, 0, 0, 0, 0, 0, 4});
            expect({18, 0, 0, 0, 0, 0, 4});
        }
        button(SDL_BUTTON_LEFT, true);
        if (roles & 2) expect({1, 128, 0, 128, 0, 0, 0});
        fleet.focus(false);
        if (roles) expect({19, 0, 0, 0, 0, 0, 0});
        fleet.focus(true);
        if (roles) expect({19, 0, 0, 0, 0, 0, uint8_t(roles)});
        key(fleet, SDL_SCANCODE_LSHIFT, false);
        button(SDL_BUTTON_LEFT, false);
        quiet();
        fleet.focus(false);
        if (roles) expect({19, 0, 0, 0, 0, 0, 0});
    }
    quiet();
    auto v = [&](sf::Input& input, int mod = chord) {
        key(input, SDL_SCANCODE_V, true, mod);
        key(input, SDL_SCANCODE_V, false, mod);
    };
    auto expectKey = [&](int code, bool down) {
        expect({uint8_t(down ? 17 : 18), 0, uint8_t(code), 0, 0, 0, 0});
    };
    {
        sf::Input desktop(-1, readSample);
        desktop.focus(true);
        v(desktop);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
    }
    expect({4, 0, 0, 0, 0, 0, 0});

    // A leaked socket cannot grant a keyboard to a mouse-only or observer lease.
    for (auto fleet : {std::optional<unsigned>{}, std::optional<unsigned>{0}, std::optional<unsigned>{2}}) {
        int pair[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, pair));
        sf::Input denied(pair[0], readSample, fleet, 2, sf::PasteMode::CtrlV);
        denied.videoAttached(true);
        denied.focus(true);
        assert(!denied.typeClipboard());
        if (fleet && *fleet) expect({19, 0, 0, 0, 0, 0, 2});
        v(denied);
        v(denied, KMOD_LCTRL);
        assert(denied.pollPaste(true) == Result::Idle && !reads);
        char c;
        assert(read(pair[1], &c, 1) == -1 && errno == EAGAIN);
        quiet();
        denied.focus(false);
        if (!fleet || *fleet) expect({uint8_t(fleet ? 19 : 4), 0, 0, 0, 0, 0, 0});
        quiet();
        close(pair[1]);
    }
    auto usb = [&](uint8_t code, bool down) {
        expect({uint8_t(down ? 17 : 18), 0, 0, 0, 0, 0, code});
    };
    {
        // A keyboard grant alone doesn't intercept Ctrl+Shift+V.
        sf::Input fleet(-1, readSample, 1);
        fleet.videoAttached(true);
        fleet.focus(true);
        expect({19, 0, 0, 0, 0, 0, 1});
        v(fleet);
        usb(25, true);
        usb(25, false);
        assert(fleet.pollPaste(true) == Result::Idle && !reads);
    }
    expect({19, 0, 0, 0, 0, 0, 0});

    int sockets[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, sockets));
    sf::Input vm(sockets[0], readSample);
    auto reply = [&](char result) {
        assert(write(sockets[1], &result, 1) == 1);
        return vm.pollPaste(true);
    };
    auto request = [&] {
        assert(vm.pollPaste(true) == Result::Idle);
        std::array<char, 128> data;
        assert(read(sockets[1], data.data(), data.size()) == ssize_t(sample.size() + 4));
        assert(!data[0] && !data[1] && !data[2] && size_t(data[3]) == sample.size());
        assert(!memcmp(data.data() + 4, sample.data(), sample.size()));
    };
    v(vm);
    vm.focus(true);
    auto probe = [&] {
        assert(vm.pollPaste(true) == Result::Idle && vm.pasteState() == State::Checking);
        char data[5];
        assert(read(sockets[1], data, sizeof data) == 4 && !memcmp(data, "\0\0\0\0", 4));
    };
    auto noRequest = [&] {
        char c;
        assert(read(sockets[1], &c, 1) == -1 && errno == EAGAIN);
    };
    v(vm); // No picture yet.
    assert(vm.pollPaste(true) == Result::Idle);
    noRequest();
    vm.videoAttached(true);
    probe();
    assert(!vm.typeClipboard() && !reads);
    v(vm); // Checking is not an authorization. Don't queue a paste.
    noRequest();
    vm.videoAttached(false);
    vm.videoAttached(true);
    assert(vm.pollPaste(true) == Result::Idle);
    noRequest(); // Drain the old probe first.
    assert(reply('r') == Result::Idle);
    assert(vm.pasteState() == State::Checking);
    probe();
    assert(reply('l') == Result::Idle && vm.pasteState() == State::Locked);
    v(vm);
    probe();
    assert(reply('b') == Result::Idle && vm.pasteState() == State::Busy);
    v(vm);
    probe();
    assert(reply('u') == Result::Idle && vm.pasteState() == State::Unavailable);
    v(vm);
    probe();
    assert(reply('r') == Result::Idle && vm.pasteState() == State::Ready);
    noRequest();
    quiet();
    key(vm, SDL_SCANCODE_V, true, chord, true);
    quiet();
    for (int mod : {int(KMOD_RCTRL), int(chord | KMOD_LALT), int(chord | KMOD_RGUI)}) {
        v(vm, mod);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
    }
    assert(!reads);

    sample = "first\ncafé 中文";
    key(vm, SDL_SCANCODE_LCTRL, true);
    key(vm, SDL_SCANCODE_RSHIFT, true);
    expectKey(KEY_LEFTCTRL, true);
    expectKey(KEY_RIGHTSHIFT, true);
    key(vm, SDL_SCANCODE_V, true, chord);
    request();
    key(vm, SDL_SCANCODE_V, true, chord, true);
    quiet();
    assert(reply('+') == Result::Sent);
    expectKey(KEY_RIGHTSHIFT, false);
    expectKey(KEY_V, true);
    expectKey(KEY_V, false);
    expectKey(KEY_RIGHTSHIFT, true);
    key(vm, SDL_SCANCODE_V, true, chord, true);
    key(vm, SDL_SCANCODE_V, false);
    key(vm, SDL_SCANCODE_RSHIFT, false);
    key(vm, SDL_SCANCODE_LCTRL, false);
    expectKey(KEY_RIGHTSHIFT, false);
    expectKey(KEY_LEFTCTRL, false);
    assert(reads == 1);
    quiet();

    key(vm, SDL_SCANCODE_RCTRL, true);
    key(vm, SDL_SCANCODE_LSHIFT, true);
    expectKey(KEY_RIGHTCTRL, true);
    expectKey(KEY_LEFTSHIFT, true);
    v(vm, KMOD_RCTRL | KMOD_LSHIFT);
    key(vm, SDL_SCANCODE_LSHIFT, false);
    key(vm, SDL_SCANCODE_RCTRL, false);
    expectKey(KEY_LEFTSHIFT, false);
    expectKey(KEY_RIGHTCTRL, false);
    request();
    quiet();
    assert(reply('+') == Result::Sent);
    expectKey(KEY_LEFTCTRL, true);
    expectKey(KEY_V, true);
    expectKey(KEY_V, false);
    expectKey(KEY_LEFTCTRL, false);
    assert(vm.pollPaste(true) == Result::Idle);
    quiet();

    v(vm);
    request();
    vm.focus(false);
    vm.focus(true);
    expect({4, 0, 0, 0, 0, 0, 0});
    assert(reply('+') == Result::Copied);
    v(vm);
    request();
    SDL_Event click{};
    click.type = SDL_MOUSEBUTTONDOWN;
    click.button.button = SDL_BUTTON_LEFT;
    vm.handle(click, {0, 0, 100, 100});
    expect({1, 0, 0, 0, 0, 0, 0});
    click.type = SDL_MOUSEBUTTONUP;
    vm.handle(click, {0, 0, 100, 100});
    expect({2, 0, 0, 0, 0, 0, 0});
    assert(reply('+') == Result::Copied);
    v(vm);
    request();
    key(vm, SDL_SCANCODE_TAB, true);
    key(vm, SDL_SCANCODE_TAB, false);
    expectKey(KEY_TAB, true);
    expectKey(KEY_TAB, false);
    assert(reply('+') == Result::Copied);
    v(vm);
    request();
    assert(reply('-') == Result::Failed);
    unsigned failedReads = reads;
    v(vm);
    probe();
    assert(reply('r') == Result::Idle && reads == failedReads);
    quiet();

    v(vm);
    request();
    vm.focus(false);
    expect({4, 0, 0, 0, 0, 0, 0});
    vm.videoAttached(false);
    vm.videoAttached(true);
    vm.focus(true);
    assert(reply('+') == Result::Idle);
    quiet();
    probe();
    v(vm);
    assert(reply('r') == Result::Idle && reads == failedReads + 1);
    quiet();

    // A ready but idle connection also loses readiness when hidden.
    vm.videoAttached(false);
    v(vm);
    assert(vm.pollPaste(false) == Result::Idle && reads == failedReads + 1);
    noRequest();
    vm.videoAttached(true);
    probe();
    assert(reply('r') == Result::Idle && vm.pasteState() == State::Ready);
    sample.clear();
    v(vm);
    assert(vm.pollPaste(true) == Result::NoText);
    sample.assign(1048577, 'x');
    v(vm);
    assert(vm.pollPaste(true) == Result::TooLarge);
    quiet();

    // Backpressure must not block the viewer, queue a second request, drop
    // part of the text or paste into the field reached by pressing Tab.
    int small = 4096;
    assert(!setsockopt(sockets[0], SOL_SOCKET, SO_SNDBUF, &small, sizeof small));
    sample.resize(1048576);
    sample.back() = 'z';
    unsigned before = reads;
    v(vm);
    assert(vm.pollPaste(true) == Result::Idle);
    v(vm);
    assert(reads == before + 1);
    key(vm, SDL_SCANCODE_TAB, true);
    key(vm, SDL_SCANCODE_TAB, false);
    expectKey(KEY_TAB, true);
    expectKey(KEY_TAB, false);
    std::string wire(sample.size() + 4, '\0');
    for (size_t total = 0; total < wire.size();) {
        auto n = read(sockets[1], wire.data() + total, wire.size() - total);
        assert(n > 0);
        total += n;
        assert(vm.pollPaste(true) == Result::Idle);
    }
    assert(!memcmp(wire.data(), "\0\x10\0\0", 4));
    assert(!memcmp(wire.data() + 4, sample.data(), sample.size()));
    assert(reply('+') == Result::Copied);
    assert(!vm.pasting());
    sample = "test";
    v(vm);
    request();
    close(sockets[1]);
    assert(vm.pollPaste(true) == Result::Disconnected);
    before = reads;
    v(vm);
    assert(vm.pollPaste(true) == Result::Disconnected && reads == before);
    vm.focus(false);
    expect({4, 0, 0, 0, 0, 0, 0});
    quiet();
    // An explicit Linux paste with a missing mapping must not type V into
    // the guest or read any clipboard. With host Ctrl+V enabled, Ctrl+Shift+V
    // still sends native Windows Ctrl+V without reading the local clipboard.
    {
        sf::Input unmapped(-1, readSample, {}, 1, sf::PasteMode::CtrlV);
        unmapped.videoAttached(true);
        unmapped.focus(true);
        v(unmapped, KMOD_LCTRL);
        assert(unmapped.pollPaste(true) == Result::Idle && reads == before);
        quiet();
        v(unmapped);
        expectKey(KEY_LEFTCTRL, true);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
        expectKey(KEY_LEFTCTRL, false);
        assert(unmapped.pollPaste(true) == Result::Idle && reads == before);
        quiet();
        v(unmapped, 0);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
    }
    expect({4, 0, 0, 0, 0, 0, 0});
    // Ordinary paste is a per-viewer choice. A keyboard-only VM can use
    // Clipferry, but neither initial attach nor reattach may send stale text.
    {
        int p[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, p));
        sf::Input ordinary(p[0], readSample, {}, 1, sf::PasteMode::CtrlV);
        ordinary.focus(true);
        for (auto marker : {"first", "second"}) {
            sample = marker;
            ordinary.videoAttached(true);
            assert(ordinary.pollPaste(true) == Result::Idle);
            uint32_t length = 1;
            assert(read(p[1], &length, 4) == 4 && !length);
            auto prior = reads;
            v(ordinary, KMOD_LCTRL);
            assert(reads == prior);
            assert(write(p[1], "r", 1) == 1);
            assert(ordinary.pollPaste(true) == Result::Idle);
            v(ordinary, KMOD_LCTRL);
            assert(ordinary.pollPaste(true) == Result::Idle && reads == prior + 1);
            assert(read(p[1], &length, 4) == 4 && ntohl(length) == sample.size());
            char text[8];
            assert(read(p[1], text, sizeof text) == ssize_t(sample.size()));
            assert(std::string_view(text, sample.size()) == sample);
            quiet();
            assert(write(p[1], "+", 1) == 1);
            assert(ordinary.pollPaste(true) == Result::Sent);
            expectKey(KEY_LEFTCTRL, true);
            expectKey(KEY_V, true);
            expectKey(KEY_V, false);
            expectKey(KEY_LEFTCTRL, false);
            // Ctrl+Shift+V stays in Windows: releases held Shift, sends Ctrl+V,
            // restores Shift, and never reads the local clipboard or socket.
            key(ordinary, SDL_SCANCODE_LCTRL, true);
            key(ordinary, SDL_SCANCODE_RSHIFT, true);
            expectKey(KEY_LEFTCTRL, true);
            expectKey(KEY_RIGHTSHIFT, true);
            key(ordinary, SDL_SCANCODE_V, true, KMOD_LCTRL | KMOD_RSHIFT);
            key(ordinary, SDL_SCANCODE_V, true, KMOD_LCTRL | KMOD_RSHIFT, true);
            key(ordinary, SDL_SCANCODE_V, false, KMOD_LCTRL | KMOD_RSHIFT);
            expectKey(KEY_RIGHTSHIFT, false);
            expectKey(KEY_V, true);
            expectKey(KEY_V, false);
            expectKey(KEY_RIGHTSHIFT, true);
            key(ordinary, SDL_SCANCODE_RSHIFT, false);
            key(ordinary, SDL_SCANCODE_LCTRL, false);
            expectKey(KEY_RIGHTSHIFT, false);
            expectKey(KEY_LEFTCTRL, false);
            assert(reads == prior + 1 && ordinary.pollPaste(true) == Result::Idle);
            assert(read(p[1], &length, 4) == -1 && errno == EAGAIN);
            quiet();
            ordinary.videoAttached(false);
        }
        // Pressing Ctrl+Shift+V while a Linux Ctrl+V transfer is in flight
        // sends native Windows paste and cancels the late auto-paste.
        ordinary.videoAttached(true);
        assert(ordinary.pollPaste(true) == Result::Idle);
        uint32_t length = 1;
        assert(read(p[1], &length, 4) == 4 && !length);
        assert(write(p[1], "r", 1) == 1);
        assert(ordinary.pollPaste(true) == Result::Idle);
        sample = "late";
        v(ordinary, KMOD_LCTRL);
        assert(ordinary.pollPaste(true) == Result::Idle);
        assert(read(p[1], &length, 4) == 4 && ntohl(length) == sample.size());
        char late[8];
        assert(read(p[1], late, sizeof late) == ssize_t(sample.size()));
        v(ordinary);
        expectKey(KEY_LEFTCTRL, true);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
        expectKey(KEY_LEFTCTRL, false);
        assert(write(p[1], "+", 1) == 1);
        assert(ordinary.pollPaste(true) == Result::Copied);
        quiet();
        ordinary.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        close(p[1]);
    }
    sample = "test";
    before = reads;
    // No clock sleeps, system clipboard or video device. Each read is tied
    // to one real key press; simulate the SSH broker fragmenting its reply.
    using namespace std::chrono_literals;
    auto clock = [] { return tick; };
    auto press = [&](sf::Input& input, SDL_Scancode sc, int code, int mod = KMOD_LCTRL) {
        key(input, sc, true, mod);
        key(input, sc, true, mod, true);
        key(input, sc, false, mod);
        expectKey(code, true);
        expectKey(code, false);
        quiet();
    };
    auto ready = [](sf::Input& input, int fd) {
        input.videoAttached(true);
        assert(input.pollPaste(true) == Result::Idle);
        uint32_t request;
        assert(read(fd, &request, 4) == 4 && request == 0);
        assert(write(fd, "r", 1) == 1);
        assert(input.pollPaste(true) == Result::Idle && input.pasteState() == State::Ready);
    };
    auto pull = [&](sf::Input& input, int fd, bool focused = true) {
        assert(input.pasting());
        tick += 119ms;
        assert(input.pollPaste(focused) == Result::Idle);
        uint32_t request;
        assert(read(fd, &request, 4) == -1 && errno == EAGAIN);
        tick += 1ms;
        assert(input.pollPaste(focused) == Result::Idle && input.pasting());
        assert(read(fd, &request, 4) == 4 && request == UINT32_MAX);
    };
    {
        int p[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, p));
        sf::Input copy(p[0], readSample, {}, 1, sf::PasteMode::Standard, writeSample, clock);
        auto idle = [&] {
            tick += 1s;
            assert(copy.pollPaste(true) == Result::Idle && !copy.pasting());
            char c;
            assert(read(p[1], &c, 1) == -1 && errno == EAGAIN);
            quiet();
        };
        auto nativePaste = [&] { press(copy, SDL_SCANCODE_V, KEY_V); };
        sample = "existing Linux text";
        ready(copy, p[1]);
        key(copy, SDL_SCANCODE_C, true, KMOD_LCTRL);
        idle();
        copy.focus(true);
        press(copy, SDL_SCANCODE_A, KEY_A);
        press(copy, SDL_SCANCODE_X, KEY_X, chord);
        press(copy, SDL_SCANCODE_X, KEY_X, KMOD_LCTRL | KMOD_LALT);
        press(copy, SDL_SCANCODE_C, KEY_C, KMOD_LCTRL | KMOD_LALT);
        press(copy, SDL_SCANCODE_C, KEY_C, 0);
        idle();
        assert(reads == before && !writes);
        // Ctrl+Shift+C (browser terminals / Claude) also syncs Windows -> Linux.
        {
            unsigned prior = writes;
            press(copy, SDL_SCANCODE_C, KEY_C, chord);
            pull(copy, p[1]);
            std::string value = "terminal copy";
            std::string frame = "<";
            uint32_t len = htonl(value.size());
            frame.append(reinterpret_cast<char *>(&len), 4).append(value);
            assert(write(p[1], frame.data(), frame.size()) == ssize_t(frame.size()));
            assert(copy.pollPaste(true) == Result::Idle);
            assert(copy.pasteState() == State::Ready && writes == prior + 1 && sample == value);
            sample = "existing Linux text";
            writes = 0;
            idle();
        }
        press(copy, SDL_SCANCODE_C, KEY_C);
        nativePaste();  // Before the pull, don't overwrite a fresh Windows copy.
        assert(reads == before);
        pull(copy, p[1]);
        nativePaste();  // Nor while waiting on the reply.
        assert(write(p[1], ".", 1) == 1);
        assert(copy.pollPaste(true) == Result::Idle && copy.pasteState() == State::Ready);
        assert(!writes && sample == "existing Linux text");
        nativePaste();  // First-ever copy was an image.
        idle();

        for (auto sc : {SDL_SCANCODE_C, SDL_SCANCODE_X}) {
            bool focused = sc == SDL_SCANCODE_C;
            int code = focused ? KEY_C : KEY_X;
            key(copy, SDL_SCANCODE_LCTRL, true);
            expectKey(KEY_LEFTCTRL, true);
            press(copy, sc, code);
            tick += 80ms;
            press(copy, sc, code); // Restart the delay, never queue a second read.
            key(copy, SDL_SCANCODE_LCTRL, false);
            expectKey(KEY_LEFTCTRL, false);
            if (!focused) {
                copy.focus(false);
                expect({4, 0, 0, 0, 0, 0, 0});
            }
            pull(copy, p[1], focused);
            std::string value = focused ? "copy £ 漢字" : "cut \n𐀀";
            std::string frame = "<";
            uint32_t len = htonl(value.size());
            frame.append(reinterpret_cast<char *>(&len), 4).append(value);
            unsigned prior = writes;
            for (char byte : frame) {
                assert(writes == prior);
                assert(write(p[1], &byte, 1) == 1);
                assert(copy.pollPaste(focused) == Result::Idle);
            }
            assert(copy.pasteState() == State::Ready && writes == prior + 1 && sample == value);
            copy.focus(true);
            nativePaste();
            idle();
        }
        unsigned prior = writes;
        press(copy, SDL_SCANCODE_C, KEY_C);
        pull(copy, p[1]);
        assert(write(p[1], "-", 1) == 1);
        assert(copy.pollPaste(true) == Result::Failed && copy.pasteState() == State::Failed);
        assert(writes == prior);
        nativePaste();
        idle();
        ready(copy, p[1]);

        press(copy, SDL_SCANCODE_X, KEY_X);
        copy.videoAttached(false);
        idle();
        ready(copy, p[1]);
        press(copy, SDL_SCANCODE_X, KEY_X);
        pull(copy, p[1]);
        assert(write(p[1], "<\0\0\0\3a", 6) == 6);
        assert(copy.pollPaste(true) == Result::Idle);
        copy.videoAttached(false);
        assert(write(p[1], "bc", 2) == 2);
        assert(copy.pollPaste(false) == Result::Idle && writes == prior);
        ready(copy, p[1]);
        press(copy, SDL_SCANCODE_C, KEY_C);
        pull(copy, p[1]);
        assert(write(p[1], "l", 1) == 1);
        assert(copy.pollPaste(true) == Result::Idle && copy.pasteState() == State::Locked);
        assert(writes == prior);
        nativePaste();
        press(copy, SDL_SCANCODE_C, KEY_C);
        idle();
        copy.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        close(p[1]);
    }
    using namespace std::string_view_literals;
    for (auto frame : {"<\0\x10\0\1"sv, "<\0\0\0\0"sv, "<\0\0\0\1\0"sv, "<\0\0\0\1\xff"sv,
                       "<\0\0\0\2\xc0\x80"sv, "<\0\0\0\3\xed\xa0\x80"sv, "<\0\0\0\1x!"sv,
                       "?"sv, "!"sv, "<\0\0\0\2x"sv}) {
        int p[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, p));
        sf::Input copy(p[0], readSample, {}, 1, sf::PasteMode::Standard, writeSample, clock);
        ready(copy, p[1]);
        copy.focus(true);
        unsigned prior = writes;
        press(copy, SDL_SCANCODE_C, KEY_C);
        if (frame != "!") pull(copy, p[1]); // '!' is unsolicited, before the delay.
        assert(write(p[1], frame.data(), frame.size()) == ssize_t(frame.size()));
        if (frame == "<\0\0\0\2x"sv) {
            assert(copy.pollPaste(true) == Result::Idle);
            tick += 30s;
        }
        assert(copy.pollPaste(true) == Result::Disconnected && !copy.pasting() && writes == prior);
        copy.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        close(p[1]);
    }
    assert(reads == before);
    sample = "test";
    {
        int p[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, p));
        sf::Input copy(p[0], readSample, {}, 1, sf::PasteMode::Standard, writeSample, clock);
        ready(copy, p[1]);
        copy.focus(true);
        press(copy, SDL_SCANCODE_C, KEY_C);
        v(copy); // Explicit paste wins while a read is still on its timer.
        assert(copy.pollPaste(true) == Result::Idle);
        char frame[8];
        assert(read(p[1], frame, sizeof frame) == 8 && !memcmp(frame, "\0\0\0\4test", 8));
        assert(write(p[1], "+", 1) == 1);
        assert(copy.pollPaste(true) == Result::Sent && !copy.pasting());
        expectKey(KEY_LEFTCTRL, true);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
        expectKey(KEY_LEFTCTRL, false);
        press(copy, SDL_SCANCODE_C, KEY_C);
        tick += 31s;
        assert(copy.pollPaste(true) == Result::Disconnected);
        assert(read(p[1], frame, sizeof frame) == 0); // No post-suspend request.
        copy.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        close(p[1]);
    }
    before = reads;
    // An old or malformed endpoint must not acknowledge a probe as a copy.
    int old[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, old));
    sf::Input legacy(old[0], readSample);
    legacy.videoAttached(true);
    legacy.focus(true);
    assert(legacy.pollPaste(true) == Result::Idle);
    assert(write(old[1], "+", 1) == 1);
    assert(legacy.pollPaste(true) == Result::Disconnected);
    v(legacy);
    assert(legacy.pollPaste(true) == Result::Disconnected && reads == before);
    quiet();
    legacy.focus(false);
    expect({4, 0, 0, 0, 0, 0, 0});
    close(old[1]);

    // Opted-in Windows display. The private channel and the SFI2 keyboard
    // lease are independent: an acknowledgement cannot re-arm input.
    int pair[2];
    assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, pair));
    sf::Input fleet(pair[0], readSample, 1);
    auto exchange = [&](std::string_view payload, char ack, Result result) {
        assert(fleet.pollPaste(true) == Result::Idle);
        std::array<char, 16> data{};
        assert(read(pair[1], data.data(), data.size()) == ssize_t(payload.size() + 4));
        assert(!data[0] && !data[1] && !data[2] && size_t(data[3]) == payload.size());
        assert(std::string_view(data.data() + 4, payload.size()) == payload);
        assert(write(pair[1], &ack, 1) == 1);
        assert(fleet.pollPaste(true) == result);
    };
    fleet.videoAttached(true);
    exchange("", 'r', Result::Idle);
    v(fleet); // Ready but not focused.
    assert(reads == before);
    quiet();
    fleet.focus(true);
    expect({19, 0, 0, 0, 0, 0, 1});
    v(fleet, KMOD_LCTRL);
    usb(25, true);
    usb(25, false);
    assert(reads == before);

    key(fleet, SDL_SCANCODE_LCTRL, true);
    key(fleet, SDL_SCANCODE_RSHIFT, true);
    usb(224, true);
    usb(229, true);
    v(fleet);
    exchange("test", '+', Result::Sent);
    usb(229, false);
    usb(25, true);
    usb(25, false);
    usb(229, true);
    key(fleet, SDL_SCANCODE_RSHIFT, false);
    key(fleet, SDL_SCANCODE_LCTRL, false);
    usb(229, false);
    usb(224, false);
    quiet();

    v(fleet);
    exchange("test", '-', Result::Failed);
    assert(fleet.pasteState() == State::Failed);
    v(fleet);
    exchange("", 'r', Result::Idle);
    assert(reads == before + 2);
    quiet();
    v(fleet);
    exchange("test", '+', Result::Sent);
    usb(224, true);
    usb(25, true);
    usb(25, false);
    usb(224, false);

    v(fleet);
    assert(fleet.pollPaste(true) == Result::Idle);
    fleet.focus(false);
    expect({19, 0, 0, 0, 0, 0, 0});
    fleet.focus(true);
    expect({19, 0, 0, 0, 0, 0, 1});
    exchange("test", '+', Result::Copied);
    quiet();
    fleet.focus(false);
    expect({19, 0, 0, 0, 0, 0, 0});
    fleet.videoAttached(false);
    assert(fleet.pasteState() == State::Inactive);
    fleet.videoAttached(true);
    exchange("", 'l', Result::Idle);
    assert(fleet.pasteState() == State::Locked);
    quiet();
    close(pair[1]);

    // Terminal paste mode: Ctrl+V stays native to Windows (e.g. images in
    // browser Claude); Ctrl+Shift+V pushes Linux text and preserves Shift.
    {
        int p[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, p));
        sf::Input term(p[0], readSample, {}, 1, sf::PasteMode::Terminal, writeSample, clock);
        ready(term, p[1]);
        term.focus(true);
        sample = "term-text";
        auto prior = reads;
        // Plain Ctrl+V passes straight through untouched.
        v(term, KMOD_LCTRL);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
        assert(reads == prior);
        quiet();
        // Ctrl+Shift+V while modifiers stay held: does not release Shift.
        key(term, SDL_SCANCODE_LCTRL, true);
        key(term, SDL_SCANCODE_LSHIFT, true);
        expectKey(KEY_LEFTCTRL, true);
        expectKey(KEY_LEFTSHIFT, true);
        v(term, KMOD_LCTRL | KMOD_LSHIFT);
        assert(term.pollPaste(true) == Result::Idle && reads == prior + 1);
        uint32_t length = 0;
        assert(read(p[1], &length, 4) == 4 && ntohl(length) == sample.size());
        char buf[16];
        assert(read(p[1], buf, sample.size()) == ssize_t(sample.size()));
        assert(write(p[1], "+", 1) == 1);
        assert(term.pollPaste(true) == Result::Sent);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
        key(term, SDL_SCANCODE_LSHIFT, false);
        key(term, SDL_SCANCODE_LCTRL, false);
        expectKey(KEY_LEFTSHIFT, false);
        expectKey(KEY_LEFTCTRL, false);
        quiet();
        // Ctrl+Shift+V when user releases Ctrl+Shift during SSH: synthesizes Ctrl+Shift+V.
        v(term, KMOD_LCTRL | KMOD_LSHIFT);
        assert(term.pollPaste(true) == Result::Idle && reads == prior + 2);
        assert(read(p[1], &length, 4) == 4 && ntohl(length) == sample.size());
        assert(read(p[1], buf, sample.size()) == ssize_t(sample.size()));
        assert(write(p[1], "+", 1) == 1);
        assert(term.pollPaste(true) == Result::Sent);
        expectKey(KEY_LEFTSHIFT, true);
        expectKey(KEY_LEFTCTRL, true);
        expectKey(KEY_V, true);
        expectKey(KEY_V, false);
        expectKey(KEY_LEFTCTRL, false);
        expectKey(KEY_LEFTSHIFT, false);
        quiet();
        term.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        close(p[1]);
    }

    // Ctrl+Alt+V mode: both Ctrl+V and Ctrl+Shift+V stay 100% native to Windows;
    // Ctrl+Alt+V loads Linux text into Windows clipboard without sending keys.
    {
        int p[2];
        assert(!socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, p));
        sf::Input alt(p[0], readSample, {}, 1, sf::PasteMode::CtrlAltV, writeSample, clock);
        ready(alt, p[1]);
        alt.focus(true);
        sample = "alt-text";
        auto prior = reads;
        for (int mod : {int(KMOD_LCTRL), int(KMOD_LCTRL | KMOD_LSHIFT)}) {
            v(alt, mod);
            expectKey(KEY_V, true);
            expectKey(KEY_V, false);
        }
        assert(reads == prior);
        quiet();
        v(alt, KMOD_LCTRL | KMOD_LALT);
        assert(alt.pollPaste(true) == Result::Idle && reads == prior + 1);
        uint32_t length = 0;
        assert(read(p[1], &length, 4) == 4 && ntohl(length) == sample.size());
        char buf[16];
        assert(read(p[1], buf, sample.size()) == ssize_t(sample.size()));
        assert(!memcmp(buf, sample.data(), sample.size()));
        assert(write(p[1], "+", 1) == 1);
        assert(alt.pollPaste(true) == Result::Copied && !alt.pasting());
        quiet();
        alt.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
        close(p[1]);
    }

    {
        sf::Input fleet(-1, readSensitive, 3, 3, sf::PasteMode::Standard, nullptr, clock);
        const auto prior = reads;
        assert(!fleet.typeClipboard());
        fleet.focus(true);
        expect({19, 0, 0, 0, 0, 0, 3});
        key(fleet, SDL_SCANCODE_A, true);
        usb(4, true);
        assert(!fleet.typeClipboard());
        key(fleet, SDL_SCANCODE_A, false);
        usb(4, false);
        SDL_Event event{};
        event.type = SDL_TEXTEDITING;
        event.edit.text[0] = 'x';
        fleet.handle(event, {});
        assert(!fleet.typeClipboard());
        event.edit.text[0] = 0;
        fleet.handle(event, {});
        event = {};
        event.type = SDL_MOUSEBUTTONDOWN;
        event.button.button = SDL_BUTTON_LEFT;
        fleet.handle(event, {0, 0, 100, 100});
        expect({1, 0, 0, 0, 0, 0, 0});
        assert(!fleet.typeClipboard());
        event.type = SDL_MOUSEBUTTONUP;
        fleet.handle(event, {0, 0, 100, 100});
        expect({2, 0, 0, 0, 0, 0, 0});
        v(fleet, KMOD_LCTRL | KMOD_LALT);
        usb(25, true);
        usb(25, false);
        assert(reads == prior);

        auto reject = [&](std::string value, Result result) {
            sample = std::move(value);
            assert(fleet.typeClipboard() && fleet.typingClipboard());
            assert(!fleet.typeClipboard());
            assert(fleet.pollPaste(true) == result && !fleet.typingClipboard());
            assert(wiped == reads - prior);
            quiet();
        };
        reject("", Result::NoText);
        reject("a\n", Result::Unsupported);
        reject("a\t", Result::Unsupported);
        reject("a\xc3\xa9", Result::Unsupported);
        reject(std::string(300, 'a'), Result::TooLarge);

        auto step = [&](int usage, bool down, Result result = Result::Idle) {
            tick += 8ms;
            assert(fleet.pollPaste(true) == result);
            usb(usage, down);
        };
        auto gap = [&] {
            tick += 22ms;
            assert(fleet.pollPaste(true) == Result::Idle);
            quiet(); // A normal 8 ms transition here would start the next character early.
        };
        sample = "aa";
        assert(fleet.typeClipboard());
        step(4, true);
        step(4, false);
        gap();
        step(4, true);
        step(4, false, Result::Sent);

        assert(fleet.typeClipboard());
        step(4, true);
        step(4, false);
        gap();
        key(fleet, SDL_SCANCODE_ESCAPE, true);
        key(fleet, SDL_SCANCODE_ESCAPE, false);
        tick += 30ms;
        assert(fleet.pollPaste(true) == Result::Idle && !fleet.typingClipboard());
        quiet();

        sample = "z |~!";
        assert(fleet.typeClipboard() && !fleet.typeClipboard());
        step(29, true);
        event = {};
        event.type = SDL_MOUSEMOTION;
        fleet.handle(event, {0, 0, 100, 100});
        expect({0, 0, 0, 0, 0, 0, 0});
        assert(fleet.pollPaste(true) == Result::Idle);
        quiet();
        step(29, false);
        gap();
        step(44, true);
        step(44, false);
        gap();
        step(225, true);
        for (int code : {49, 53, 30}) {
            step(code, true);
            step(code, false);
            if (code != 30) gap();
        }
        step(225, false, Result::Sent);
        assert(!fleet.typingClipboard() && wiped == reads - prior);

        sample.assign(256, 'A');
        auto start = [&] {
            assert(fleet.typeClipboard());
            step(225, true);
            step(4, true);
        };
        auto released = [&] {
            usb(4, false);
            usb(225, false);
            assert(!fleet.typingClipboard() && wiped == reads - prior);
        };
        start();
        key(fleet, SDL_SCANCODE_ESCAPE, true);
        key(fleet, SDL_SCANCODE_ESCAPE, false);
        released();
        quiet();
        start();
        key(fleet, SDL_SCANCODE_B, true);
        released();
        usb(5, true);
        key(fleet, SDL_SCANCODE_B, false);
        usb(5, false);
        start();
        tick += 3s;
        assert(fleet.pollPaste(true) == Result::Failed);
        released();
        start();
        fleet.focus(false);
        released();
        expect({19, 0, 0, 0, 0, 0, 0});
        assert(fleet.pollPaste(true) == Result::Idle);
        quiet();
    }
    {
        sf::Input desktop(-1, readSensitive, {}, 1, sf::PasteMode::Standard, nullptr, clock);
        desktop.focus(true);
        sample = "\\";
        assert(desktop.typeClipboard());
        assert(desktop.pollPaste(true) == Result::Idle);
        expectKey(KEY_BACKSLASH, true);
        tick += 8ms;
        assert(desktop.pollPaste(true) == Result::Sent);
        expectKey(KEY_BACKSLASH, false);
        assert(desktop.typeClipboard()); // Destruction must wipe an unpolled item too.
    }
    expect({4, 0, 0, 0, 0, 0, 0});
    quiet();

    // Physical computers have no clipboard broker. Only the explicit chord
    // may read local text, and only a focused keyboard can type it.
    constexpr int kvmChord = KMOD_LCTRL | KMOD_LALT;
    sample = "a!";
    for (unsigned mask : {0u, 2u}) {
        sf::Input denied(-1, readSample, {}, mask, sf::PasteMode::Kvm, writeSample, clock);
        auto prior = reads;
        denied.focus(true);
        v(denied, kvmChord);
        denied.pollPaste(true);
        assert(reads == prior && !denied.pasting());
        quiet();
        denied.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
    }
    {
        sf::Input kvm(-1, readSample, {}, 3, sf::PasteMode::Kvm, writeSample, clock);
        auto poll = [&] {
            tick += 16ms;
            kvm.pollPaste(true);
        };
        auto prior = reads;
        v(kvm, kvmChord);
        poll();
        quiet();
        kvm.focus(true);
        for (int mod : {int(KMOD_LCTRL), chord, int(KMOD_LGUI), kvmChord | KMOD_LSHIFT})
            press(kvm, SDL_SCANCODE_V, KEY_V, mod);
        assert(reads == prior && !kvm.pasting());

        key(kvm, SDL_SCANCODE_LCTRL, true, KMOD_LCTRL);
        key(kvm, SDL_SCANCODE_LALT, true, kvmChord);
        expectKey(KEY_LEFTCTRL, true);
        expectKey(KEY_LEFTALT, true);
        key(kvm, SDL_SCANCODE_V, true, kvmChord);
        assert(reads == prior + 1);
        sample = "changed";
        key(kvm, SDL_SCANCODE_V, true, kvmChord, true);
        poll();
        quiet();
        key(kvm, SDL_SCANCODE_V, false, kvmChord);
        key(kvm, SDL_SCANCODE_LALT, false, KMOD_LCTRL);
        expectKey(KEY_LEFTALT, false);
        poll();
        quiet();
        key(kvm, SDL_SCANCODE_LCTRL, false);
        expectKey(KEY_LEFTCTRL, false);
        poll();
        expectKey(KEY_A, true);
        kvm.pollPaste(true); // No burst on a second poll at the same instant.
        quiet();
        poll();
        expectKey(KEY_A, false);
        poll();
        expectKey(KEY_LEFTSHIFT, true);
        poll();
        expectKey(KEY_1, true);
        poll();
        expectKey(KEY_1, false);
        poll();
        expectKey(KEY_LEFTSHIFT, false);
        assert(reads == prior + 1 && !kvm.pasting());
        quiet();

        for (const auto& invalid : std::array<std::string, 6>{
                 "", "a\nb", "a\t", "a\x7f", "a\xc3\xa9", std::string(257, 'a')}) {
            sample = invalid;
            v(kvm, kvmChord);
            poll();
            assert(!kvm.pasting());
            quiet();
        }

        sample = "AB";
        v(kvm, kvmChord);
        poll();
        expectKey(KEY_LEFTSHIFT, true);
        poll();
        expectKey(KEY_A, true);
        key(kvm, SDL_SCANCODE_ESCAPE, true);
        key(kvm, SDL_SCANCODE_ESCAPE, false);
        expectKey(KEY_A, false);
        expectKey(KEY_LEFTSHIFT, false);
        assert(!kvm.pasting());
        quiet();

        v(kvm, kvmChord);
        tick += 3s; // A stale clipboard must not replay on wake.
        poll();
        assert(!kvm.pasting());
        quiet();

        sample.assign(256, 'a');
        auto cancel = [&](auto interrupt) {
            key(kvm, SDL_SCANCODE_V, true, kvmChord);
            poll(); // Even without forwarded modifiers, wait for V up.
            quiet();
            key(kvm, SDL_SCANCODE_V, false);
            poll();
            expectKey(KEY_A, true);
            poll();
            expectKey(KEY_A, false);
            assert(kvm.pasting());
            interrupt();
            poll();
            assert(!kvm.pasting());
            quiet();
        };
        cancel([&] { kvm.pollPaste(false); });
        cancel([&] {
            kvm.focus(false);
            expect({4, 0, 0, 0, 0, 0, 0});
            kvm.focus(true);
        });
        cancel([&] { press(kvm, SDL_SCANCODE_B, KEY_B, 0); });
        cancel([&] {
            SDL_Event click{};
            click.type = SDL_MOUSEBUTTONDOWN;
            click.button.button = SDL_BUTTON_LEFT;
            kvm.handle(click, {0, 0, 100, 100});
            expect({1, 0, 0, 0, 0, 0, 0});
        });
        kvm.focus(false);
        expect({4, 0, 0, 0, 0, 0, 0});
    }

    close(channel[0]);
}
