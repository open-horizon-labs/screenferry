#pragma once

#include "receiver_chrome.hpp"
#include <algorithm>
#include <cerrno>
#include <cmath>
#include <sys/socket.h>

namespace sf {

// Positions are in SDL window units. Pinned bars reserve video space; the
// unpinned bar and its tab overlay the same image without moving the target.
class ViewerStrip {
    ControlBar bar;
    Control state = Control::Waiting;
    BarAction hover = BarAction::Idle, pressed = BarAction::Idle;
    bool inside = false, pinned = true, bottom = false, collapsed = false, revealing = false;
    int dragY = 0;
    Uint64 hideAt = 0, clearAt = 0;
    int actions;
    bool keyboard, mouse;
    bool allowOversize = false;
    const char *notice = nullptr;
    bool busy = false;

    bool canSend() const { return keyboard && state == Control::Yours && actions >= 0 && !busy; }
    bool canMedia() const { return actions >= 0 && !busy; }
    bool canFit() const { return mouse && state == Control::Yours; }

public:
    ViewerStrip(int fd, bool keys, bool pointerRole) : actions(fd), keyboard(keys), mouse(pointerRole) {}

    void message(const char *text) {
        notice = text;
        clearAt = SDL_GetTicks64() + 3000;
    }

    bool oversize() const { return allowOversize; }
    bool reserved() const { return pinned; }
    bool dockedBelow() const { return bottom; }
    void reset() { bar.reset(); }
    void control(Control next) {
        state = next;
        pressed = BarAction::Idle; // A click cannot straddle a new grant.
        notice = nullptr;
    }
    void leave() {
        inside = false;
        hover = BarAction::Idle;
        hideAt = SDL_GetTicks64() + 1800;
    }
    void cancel() {
        pressed = BarAction::Idle;
        leave();
    }
    void draw(SDL_Renderer *renderer, int w, int h, int ww, int wh) {
        if (!wh) return;
        int size = collapsed ? ControlBar::tabHeight : ControlBar::height;
        int pixels = std::min(h, int(std::lround(double(h) * size / wh)));
        const char *status = !notice && allowOversize && canFit() ? "No clicks off-screen" : notice;
        bar.draw(renderer, w, pixels, ww, state, hover, pressed, pinned, bottom, collapsed,
                 canSend(), canMedia(), canFit(), allowOversize, status);
    }

    // One local request at a time. Neither command bytes nor clipboard data
    // are ever written to the guest's keyboard and pointer stream.
    void request(BarAction action) {
        if (action == BarAction::Clipboard ? !canSend() : !canMedia()) return;
        char code = action == BarAction::Clipboard ? 'C' : 'M';
        if (send(actions, &code, 1, MSG_DONTWAIT | MSG_NOSIGNAL) != 1) {
            message("Action unavailable");
            return;
        }
        busy = true;
        message(code == 'C' ? "Sending clipboard…" : "Opening Mediaferry…");
    }

    bool tick() {
        bool changed = false;
        Uint64 now = SDL_GetTicks64();
        if (busy) {
            char reply = 0;
            ssize_t n = recv(actions, &reply, 1, MSG_DONTWAIT);
            if (n >= 0 || (errno != EAGAIN && errno != EINTR)) {
                busy = false;
                if (n != 1) actions = -1;
                switch (reply) {
                    case '+': message("Text copied"); break;
                    case 'p': message("PNG copied"); break;
                    case 'm': message("Mediaferry opened"); break;
                    case 'n': message("Copy text or PNG first"); break;
                    case 'u': message("Map guest in Clipferry"); break;
                    default: message("Action failed"); break;
                }
                changed = true;
            }
        } else if (notice && now >= clearAt) {
            notice = nullptr;
            changed = true;
        }
        if (!pinned && !collapsed && !inside && pressed == BarAction::Idle && now >= hideAt) {
            collapsed = true;
            changed = true;
        }
        return changed;
    }

    // Consume chrome gestures locally, including drags outside the strip.
    // A release belonging to a guest drag must still reach the input mapper.
    bool pointer(SDL_Window *window, const SDL_Event &e, BarAction &action, bool &redraw) {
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
        int w, h;
        SDL_GetWindowSize(window, &w, &h);
        const int size = collapsed ? ControlBar::tabHeight : ControlBar::height;
        const int local = bottom ? y - (h - size) : y;
        BarAction hit = ControlBar::hit(w, x, local, collapsed);
        bool over = collapsed ? hit == BarAction::Reveal : local >= 0 && local < size;
        if (over && collapsed) {
            collapsed = false;
            revealing = true;
            redraw = true;
        }
        // The click following a hover reveal must never activate a button
        // that happened to appear under the pointer.
        if (revealing) {
            if (ControlBar::hit(w, x, bottom ? y - (h - ControlBar::tabHeight) : y, true) == BarAction::Reveal)
                hit = BarAction::Reveal;
            else revealing = false;
        }
        if (inside && !over) {
            leave();
            redraw = true;
        }
        inside = over;
        if (hover != hit) redraw = true;
        hover = hit;
        if (e.type == SDL_MOUSEBUTTONDOWN && over) {
            if (e.button.button == SDL_BUTTON_LEFT) {
                pressed = hit;
                dragY = y;
                redraw = true;
            }
            return true;
        }
        if (e.type == SDL_MOUSEBUTTONUP) {
            if (e.button.button != SDL_BUTTON_LEFT || pressed == BarAction::Idle) return false;
            if (pressed == BarAction::Move) {
                bottom = std::abs(y - dragY) < 5 ? !bottom : y >= h / 2;
                cancel();
            } else if (hit == pressed) {
                if (hit == BarAction::Pin) pinned = !pinned;
                else if (hit == BarAction::Baton && ControlBar::batonEnabled(state)) action = hit;
                else if (hit == BarAction::Oversize && canFit()) {
                    allowOversize = !allowOversize;
                    notice = nullptr;
                } else if (hit == BarAction::Fit && canFit()) action = hit;
                else if (hit == BarAction::Clipboard || hit == BarAction::Media) action = hit;
            }
            pressed = BarAction::Idle;
            redraw = true;
            return true;
        }
        return over || pressed != BarAction::Idle;
    }
};

} // namespace sf
