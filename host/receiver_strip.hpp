#pragma once

#include "receiver_chrome.hpp"
#include <algorithm>
#include <bitset>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <sys/socket.h>

namespace sf {

// Positions are in SDL window units. Pinned bars reserve video space; the
// unpinned bar and its tab overlay the same image without moving the target.
class ViewerStrip {
    ControlBar bar;
    Control state = Control::Waiting;
    BarAction hover = BarAction::Idle, pressed = BarAction::Idle;
    // Chrome owns each press through release, even if the action is canceled.
    std::bitset<256> localButtons;
    bool inside = false, pinned = true, bottom = false, collapsed = false, revealing = false;
    int dragY = 0;
    Uint64 hideAt = 0, clearAt = 0;
    int actions;
    bool isFullscreen = false;
    bool allowOversize = false, automaticFit = false;
    const char *notice = nullptr;
    std::string passwordNotice;
    const char *warning = nullptr;
    bool typing = false;
    bool canType() const { return bar.keyboard && state == Control::Yours && !busy && !warning && !typing; }
    bool busy = false, desktopFitReady = false;
    SDL_Point desktopTarget{};
    uint8_t desktopReply[5]{};
    size_t desktopReplySize = 0;
    char desktopNotice[64]{};

    bool canSend() const { return bar.keyboard && state == Control::Yours && actions >= 0 && !busy; }
    bool canMedia() const { return bar.mediaAvailable && actions >= 0 && !busy; }
    bool canFit() const { return !bar.desktop && bar.mouse && ControlBar::batonEnabled(state); }
    bool canFitDesktop() const {
        return bar.desktop && bar.mouse && state == Control::Yours && actions >= 0 && !busy && desktopFitReady;
    }

    void finishDesktopFit(ssize_t n) {
        if (n > 0) {
            desktopReplySize += n;
            if (desktopReply[0] == 'D' && desktopReplySize < sizeof desktopReply) return;
        } else {
            actions = -1;
        }
        busy = false;
        if (desktopReplySize == 1 && desktopReply[0] == 'u') {
            message("Map guest in Clipferry");
        } else if (desktopReplySize == sizeof desktopReply && desktopReply[0] == 'D') {
            int width = desktopReply[1] * 256 + desktopReply[2];
            int height = desktopReply[3] * 256 + desktopReply[4];
            if (!width || !height || ((width | height) & 1) || width > 5120 || height > 2304 ||
                ((width + 15) & ~15) * ((height + 15) & ~15) > 4096 * 2304) {
                message("Desktop fit failed");
            } else {
                if (width == desktopTarget.x && height == desktopTarget.y)
                    std::snprintf(desktopNotice, sizeof desktopNotice, "Desktop fit\n%d×%d", width, height);
                else
                    std::snprintf(desktopNotice, sizeof desktopNotice, "%d×%d\nvs %d×%d",
                                  width, height, desktopTarget.x, desktopTarget.y);
                message(desktopNotice);
            }
        } else {
            message("Desktop fit failed");
        }
        desktopTarget = {};
        hideAt = clearAt;
    }

public:
    ViewerStrip(int fd, bool keys, bool pointerRole, bool desktop = false, bool mediaAvailable = true)
        : bar(keys, pointerRole, desktop, mediaAvailable), actions(fd) {}

    void message(const char *text) {
        notice = text;
        clearAt = SDL_GetTicks64() + 3000;
    }

    bool clickWarning(const char *text) {
        if (warning == text) return false;
        warning = text;
        if (warning) {
            collapsed = false;
            hideAt = SDL_GetTicks64() + 3000;
        }
        return true;
    }

    void enablePassword() { bar.passwordAvailable = true; }
    bool passwordMessage(const char *text, bool failed) {
        if (!text && !bar.passwordPrompt) return false;
        if (text && passwordNotice == text && bar.passwordError == failed) return false;
        passwordNotice = text ? text : "";
        if (bar.passwordPrompt != (text != nullptr) || bar.passwordError != failed)
            pressed = hover = BarAction::Idle;
        bar.passwordPrompt = text != nullptr;
        bar.passwordError = failed;
        collapsed = false;
        hideAt = SDL_GetTicks64() + 3000;
        notice = nullptr;
        return true;
    }
    void typingClipboard(bool active) {
        typing = active;
        notice = nullptr;
    }
    void fullscreen(bool active) { isFullscreen = active; }
    bool oversize() const { return allowOversize; }
    bool autoFit() const { return automaticFit; }
    int fitPercent() const { return bar.fitPercent; }
    void toggleAutoFit() {
        automaticFit = !automaticFit;
        notice = nullptr;
    }
    bool interacting() const { return busy || pressed != BarAction::Idle || localButtons.any(); }
    int height(int width) const { return bar.barHeight(width); }
    bool reserved() const { return pinned; }
    bool dockedBelow() const { return bottom; }
    void reset() { bar.reset(); }
    bool enableDesktopFit(bool eligible) {
        bool changed = desktopFitReady != eligible;
        desktopFitReady = eligible;
        return changed;
    }
    void control(Control next) {
        state = next;
        pressed = BarAction::Idle; // A click cannot straddle a new grant.
        notice = nullptr;
    }
    static bool sensitive(BarAction action) {
        return action == BarAction::Baton || action == BarAction::TypeClipboard ||
               action == BarAction::Password || action == BarAction::CancelPassword;
    }
    void leave() {
        inside = false;
        hover = BarAction::Idle;
        if (sensitive(pressed)) pressed = BarAction::Idle;
        hideAt = SDL_GetTicks64() + 1800;
    }
    void cancel() {
        pressed = BarAction::Idle;
        localButtons.reset();
        leave();
    }
    void draw(SDL_Renderer *renderer, int w, int h, int ww, int wh) {
        if (!wh) return;
        int size = collapsed ? ControlBar::tabHeight : height(ww);
        int pixels = std::min(h, int(std::lround(double(h) * size / wh)));
        const char *status = bar.passwordPrompt ? passwordNotice.c_str() :
                             warning ? warning : typing ? "Typing… Esc to stop" : notice;
        if (!status && allowOversize && canFit()) status = "No clicks off-screen";
        bar.draw(renderer, w, pixels, ww, state, hover, pressed, pinned, bottom, collapsed,
                 canSend(), canMedia(), bar.desktop ? canFitDesktop() : canFit(),
                 allowOversize, automaticFit, status, isFullscreen, warning != nullptr || bar.passwordError, canType());
    }

    // One local request at a time. Neither command bytes nor clipboard data
    // are ever written to the guest's keyboard and pointer stream.
    void request(BarAction action) {
        char code;
        if (action == BarAction::Clipboard && canSend()) code = 'C';
        else if (action == BarAction::Media && canMedia()) code = 'M';
        else return;
        if (send(actions, &code, 1, MSG_DONTWAIT | MSG_NOSIGNAL) != 1) {
            message("Action unavailable");
            return;
        }
        busy = true;
        message(code == 'C' ? "Sending clipboard…" : "Opening Mediaferry…");
    }

    bool requestDesktopFit(SDL_Point size) {
        if (!canFitDesktop()) return false;
        const int w = size.x & ~1, h = size.y & ~1;
        if (w <= 0 || h <= 0 || w > UINT16_MAX || h > UINT16_MAX) {
            message("Viewer size unsupported");
            return false;
        }
        const uint8_t command[]{'D', uint8_t(w >> 8), uint8_t(w), uint8_t(h >> 8), uint8_t(h)};
        const ssize_t sent = send(actions, command, sizeof command, MSG_DONTWAIT | MSG_NOSIGNAL);
        if (sent != ssize_t(sizeof command)) {
            // An incomplete request must not be followed by another opcode.
            if (sent > 0) {
                shutdown(actions, SHUT_RDWR);
                actions = -1;
            }
            message("Desktop fit unavailable");
            return false;
        }
        desktopTarget = {w, h};
        desktopReplySize = 0;
        busy = true;
        message("Fitting desktop…");
        return true;
    }

    bool tick() {
        bool changed = false;
        Uint64 now = SDL_GetTicks64();
        if (busy && desktopTarget.x) {
            ssize_t n = recv(actions, desktopReply + desktopReplySize,
                             sizeof desktopReply - desktopReplySize, MSG_DONTWAIT);
            if (n >= 0 || (errno != EAGAIN && errno != EINTR)) {
                finishDesktopFit(n);
                changed = !busy;
            }
        } else if (busy) {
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
        if (!pinned && !collapsed && !inside && !typing && !bar.passwordPrompt &&
            pressed == BarAction::Idle && !desktopTarget.x && now >= hideAt) {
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
        const int size = collapsed ? ControlBar::tabHeight : height(w);
        const int local = bottom ? y - (h - size) : y;
        BarAction hit = bar.hit(w, x, local, collapsed);
        bool over = collapsed ? hit == BarAction::Reveal : local >= 0 && local < size;
        if (over && collapsed) {
            collapsed = false;
            revealing = true;
            redraw = true;
        }
        // The click following a hover reveal must never activate a button
        // that happened to appear under the pointer.
        if (revealing) {
            if (bar.hit(w, x, bottom ? y - (h - ControlBar::tabHeight) : y, true) == BarAction::Reveal)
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
        if (sensitive(pressed) &&
            ((e.type == SDL_MOUSEMOTION && hit != pressed) || e.type == SDL_MOUSEBUTTONDOWN)) {
            pressed = BarAction::Idle;
            redraw = true;
        }
        if (e.type == SDL_MOUSEBUTTONDOWN) {
            const bool chord = localButtons.any();
            if (!over && !chord) return false;
            localButtons.set(e.button.button);
            if (!chord && e.button.button == SDL_BUTTON_LEFT) {
                const bool type = hit == BarAction::TypeClipboard || hit == BarAction::Password;
                pressed = type && !canType() ? BarAction::Idle : hit;
                dragY = y;
                redraw = true;
            }
            return true;
        }
        if (e.type == SDL_MOUSEBUTTONUP) {
            const bool localPress = localButtons.test(e.button.button);
            localButtons.reset(e.button.button);
            if (e.button.button != SDL_BUTTON_LEFT || pressed == BarAction::Idle) return localPress;
            if (pressed == BarAction::Move) {
                bottom = std::abs(y - dragY) < 5 ? !bottom : y >= h / 2;
                leave();
            } else if (hit == pressed) {
                if (hit == BarAction::Pin) pinned = !pinned;
                else if (hit == BarAction::Baton && ControlBar::batonEnabled(state)) action = hit;
                else if (hit == BarAction::Pause && bar.pauseEnabled(state)) action = hit;
                else if (hit == BarAction::Fullscreen) action = hit;
                else if (hit == BarAction::FitDesktop && canFitDesktop()) action = hit;
                else if (hit == BarAction::Oversize && canFit()) {
                    allowOversize = !allowOversize;
                    notice = nullptr;
                } else if (hit == BarAction::FitScale && bar.mouse) {
                    bar.fitPercent = bar.fitPercent == 50 ? 100 : bar.fitPercent - 25;
                    action = hit;
                } else if (hit == BarAction::Fit && canFit()) action = hit;
                else if (hit == BarAction::AutoFit && bar.mouse) action = hit;
                else if (hit == BarAction::CancelPassword) action = hit;
                else if ((hit == BarAction::TypeClipboard || hit == BarAction::Password) && canType()) action = hit;
                else if (hit == BarAction::Clipboard && (!bar.desktop || canSend())) action = hit;
                else if (hit == BarAction::Media && (!bar.desktop || canMedia())) action = hit;
            }
            pressed = BarAction::Idle;
            redraw = true;
            return true;
        }
        return over || pressed != BarAction::Idle || localButtons.any();
    }
};

} // namespace sf
