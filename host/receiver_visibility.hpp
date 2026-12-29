#pragma once

#include <SDL.h>
#include <chrono>
#include <cstdint>
#include <optional>
#ifdef SF_WAYLAND
#include <SDL_syswm.h>
#include <wayland-client.h>
#endif

namespace sf {

// Poll after pumping SDL events, including while the video transport is closed.
class Visibility {
    using Clock = std::chrono::steady_clock;
    static constexpr auto grace = std::chrono::milliseconds(1500);
    std::optional<Clock::time_point> hiddenSince;

#ifdef SF_WAYLAND
    wl_display *display = nullptr;
    wl_surface *surface = nullptr;
    wl_callback *pending = nullptr;
    Clock::time_point requested{};
    uint64_t frames = 0;

    static void done(void *data, wl_callback *callback, uint32_t) {
        wl_callback_destroy(callback);
        auto &self = *static_cast<Visibility *>(data);
        self.pending = nullptr;
        ++self.frames;
    }

    // Even a static desktop needs a visibility signal. Commit only the frame
    // request, without attaching a buffer or damaging the current picture.
    void probe(Clock::time_point now) {
        static const wl_callback_listener listener{done};
        requested = now;
        pending = wl_surface_frame(surface);
        if (!pending) return;
        // SDL pumps the default queue. Don't depend on any EGL swap queue.
        wl_proxy_set_queue(reinterpret_cast<wl_proxy *>(pending), nullptr);
        wl_callback_add_listener(pending, &listener, this);
        wl_surface_commit(surface);
        wl_display_flush(display);
    }
#endif

public:
    explicit Visibility(SDL_Window *window) {
        if (SDL_GetWindowFlags(window) & (SDL_WINDOW_HIDDEN | SDL_WINDOW_MINIMIZED))
            hiddenSince = Clock::now();
#if defined(SF_WAYLAND) && defined(SDL_VIDEO_DRIVER_WAYLAND)
        SDL_SysWMinfo info{};
        SDL_VERSION(&info.version);
        if (SDL_GetWindowWMInfo(window, &info) && info.subsystem == SDL_SYSWM_WAYLAND) {
            display = info.info.wl.display;
            surface = info.info.wl.surface;
        }
#endif
    }

    Visibility(const Visibility &) = delete;
    Visibility &operator=(const Visibility &) = delete;
    ~Visibility() {
#ifdef SF_WAYLAND
        if (pending) wl_callback_destroy(pending);
#endif
    }

    void event(const SDL_WindowEvent &e) {
        switch (e.event) {
            case SDL_WINDOWEVENT_HIDDEN:
            case SDL_WINDOWEVENT_MINIMIZED:
                if (!hiddenSince) hiddenSince = Clock::now();
                break;
            case SDL_WINDOWEVENT_SHOWN:
            case SDL_WINDOWEVENT_RESTORED:
                hiddenSince.reset();
                break;
        }
    }

    uint64_t frameSerial() const {
#ifdef SF_WAYLAND
        return frames;
#else
        return 0;
#endif
    }

    // Before acting on an unfocused tile, require a compositor response
    // after the attempt became eligible, not just the absence of a timeout.
    bool visibleAfter(uint64_t serial) {
#ifdef SF_WAYLAND
        if (surface) {
            if (frames != serial) return true;
            if (!pending && !hiddenSince) probe(Clock::now());
            return false;
        }
#else
        (void)serial;
#endif
        return true;
    }

    bool hidden() {
        const auto now = Clock::now();
        if (hiddenSince && now - *hiddenSince >= grace) return true;
#ifdef SF_WAYLAND
        // Keep the outstanding callback: its eventual delivery wakes the viewer.
        if (pending) return now - requested >= grace;
        if (surface && !hiddenSince && now - requested >= std::chrono::milliseconds(500))
            probe(now);
#endif
        return false;
    }
};

} // namespace sf
