#pragma once

#include <SDL.h>
#include <pango/pangocairo.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <memory>
#include <stdexcept>
#include <string>
#include <tuple>

namespace sf {

enum class Control { Waiting, Watching, Yours, Paused, Busy, Taking, Returning };
enum class BarAction { Idle, Move, Oversize, Fit, FitScale, AutoFit, Clipboard, TypeClipboard, Media, Pin, Baton, Reveal, Pause, Fullscreen, FitDesktop, Password, CancelPassword };

class ControlBar {
public:
    static constexpr int height = 44, tabHeight = 14, minWidth = 872, appMinWidth = 320;
    int layoutWidth(int width) const {
        return passwordAvailable && width >= minWidth ? width - 104 : width;
    }
    int barHeight(int width) const {
        return height * (layoutWidth(width) >= minWidth ? 1 : width >= stackedWidth ? 2 : 3);
    }
    const bool keyboard, mouse, desktop, mediaAvailable;
    int fitPercent = 100;
    bool passwordAvailable = false;
    bool passwordPrompt = false;
    bool passwordError = false;

    ControlBar(bool keys = false, bool pointerRole = false, bool desktop = false, bool mediaAvailable = true)
        : keyboard(keys), mouse(pointerRole), desktop(desktop), mediaAvailable(mediaAvailable) {}

    bool pauseEnabled(Control state) const {
        return (keyboard || mouse) && (state == Control::Yours || state == Control::Paused);
    }

    static bool batonEnabled(Control state) {
        return state == Control::Watching || state == Control::Busy || state == Control::Yours;
    }

    void reset() { texture.reset(); }

    BarAction hit(int width, int x, int y, bool collapsed) const {
        if (x < 0 || x >= width) return BarAction::Idle;
        if (collapsed) {
            const int left = tabLeft(width);
            return y >= 0 && y < tabHeight && x >= left && x < left + tabWidth
                ? BarAction::Reveal : BarAction::Idle;
        }
        for (const auto &button : layout(width)) {
            const int left = button.left(width), top = button.top(width, desktop);
            if (x >= left && x < left + button.width && y >= top + inset && y < top + height - inset)
                return button.actionFor(desktop, mediaAvailable);
        }
        return BarAction::Idle;
    }

    void draw(SDL_Renderer *renderer, int drawableWidth, int barPixelHeight, int windowWidth,
              Control state, BarAction hover, BarAction pressed, bool pinned, bool bottom,
              bool collapsed, bool canSend, bool canMedia, bool canFit, bool oversize, bool autoFit,
              const char *notice, bool fullscreen, bool warning, bool canType) {
        if (drawableWidth <= 0 || barPixelHeight <= 0 || windowWidth <= 0) return;
        int y = 0;
        if (bottom) {
            int outputHeight;
            if (SDL_GetRendererOutputSize(renderer, nullptr, &outputHeight) < 0)
                throw std::runtime_error(SDL_GetError());
            y = outputHeight - barPixelHeight;
        }
        // Size the texture itself to the tab so copying it never obscures the rest of the video.
        auto pixel = [&](int x) { return int(std::lround(double(x) * drawableWidth / windowWidth)); };
        const int left = collapsed ? pixel(tabLeft(windowWidth)) : 0;
        const int right = collapsed ? pixel(tabLeft(windowWidth) + tabWidth) : drawableWidth;
        const SDL_Rect dest{left, y, right - left, barPixelHeight};
        if (dest.w <= 0) return;
        if (!texture || textureWidth != dest.w || textureHeight != dest.h) {
            texture.reset(SDL_CreateTexture(renderer, SDL_PIXELFORMAT_ARGB8888, SDL_TEXTUREACCESS_STREAMING,
                                            dest.w, dest.h));
            if (!texture) throw std::runtime_error(SDL_GetError());
            textureWidth = dest.w;
            textureHeight = dest.h;
            cached = {};
        }
        const int width = collapsed ? tabWidth : windowWidth;
        const auto content = std::make_tuple(width, state, hover, pressed, pinned, bottom, collapsed,
                                             canSend, canMedia, canFit, oversize, autoFit, fullscreen, warning, canType, fitPercent);
        if (!notice || collapsed) notice = "";
        if (content != cached || cachedNotice != notice) {
            void *pixels;
            int pitch;
            if (SDL_LockTexture(texture.get(), nullptr, &pixels, &pitch) < 0) throw std::runtime_error(SDL_GetError());
            // Cairo and SDL both use native-endian ARGB words. Paint directly into SDL's buffer.
            auto *surface = cairo_image_surface_create_for_data(static_cast<unsigned char *>(pixels), CAIRO_FORMAT_ARGB32,
                                                                dest.w, dest.h, pitch);
            auto *cr = cairo_create(surface);
            cairo_scale(cr, double(dest.w) / width, double(dest.h) / (collapsed ? tabHeight : barHeight(width)));
            paint(cr, width, state, hover, pressed, pinned, bottom, collapsed,
                  canSend, canMedia, canFit, oversize, autoFit, notice, fullscreen, warning, canType);
            const auto status = cairo_status(cr);
            cairo_destroy(cr);
            cairo_surface_destroy(surface);
            SDL_UnlockTexture(texture.get());
            if (status != CAIRO_STATUS_SUCCESS) throw std::runtime_error(cairo_status_to_string(status));
            cached = content;
            cachedNotice = notice;
        }
        if (SDL_RenderCopy(renderer, texture.get(), nullptr, &dest) < 0) throw std::runtime_error(SDL_GetError());
    }

private:
    static constexpr int tabWidth = 88, inset = 5, stackedWidth = 544, regularWidth = 1120;
    static int tabLeft(int width) { return (width - tabWidth) / 2; }

    struct Button {
        BarAction action;
        int center, width; // Negative centers are relative to the right edge.
        int row = 0;
        int left(int windowWidth) const { return (center < 0 ? windowWidth + center : center) - width / 2; }
        int top(int windowWidth, bool desktop) const {
            return height * (!desktop && row == 1 && windowWidth < stackedWidth &&
                             (action == BarAction::Clipboard || action == BarAction::TypeClipboard ||
                              action == BarAction::Media) ? 2 : row);
        }
        BarAction actionFor(bool desktop, bool mediaAvailable) const {
            if (!mediaAvailable && action == BarAction::Media) return BarAction::Idle;
            if (!desktop) return action;
            switch (action) {
                case BarAction::Oversize: return BarAction::Idle;
                case BarAction::Fit: return BarAction::Fullscreen;
                case BarAction::Baton: return BarAction::Pause;
                default: return action;
            }
        }
    };
    using Buttons = Button[10];
    static const Buttons &buttonsFor(int width, bool desktop) {
        static constexpr Buttons desktopRegular = {
            {BarAction::Move, 20, 32},
            {BarAction::FitScale, -945, 50},
            {BarAction::FitDesktop, -864, 104},
            {BarAction::Fit, -748, 112},
            {BarAction::TypeClipboard, -620, 136},
            {BarAction::Clipboard, -470, 156},
            {BarAction::Media, -324, 120},
            {BarAction::Pin, -222, 64},
            {BarAction::Baton, -98, 172},
        };
        // Trim padding before the two-line status loses room to wrap.
        static constexpr Buttons desktopCompact = {
            {BarAction::Move, 20, 32},
            {BarAction::FitScale, -716, 48},
            {BarAction::FitDesktop, -636, 104},
            {BarAction::Fit, -524, 104},
            {BarAction::TypeClipboard, -424, 76},
            {BarAction::Clipboard, -344, 76},
            {BarAction::Media, -262, 80},
            {BarAction::Pin, -188, 56},
            {BarAction::Baton, -82, 144},
        };
        static constexpr Buttons desktopStacked = {
            {BarAction::Move, 20, 32},
            {BarAction::FitScale, 30, 48, 1},
            {BarAction::FitDesktop, 106, 96, 1},
            {BarAction::Fit, 206, 96, 1},
            {BarAction::TypeClipboard, 302, 88, 1},
            {BarAction::Clipboard, 394, 88, 1},
            {BarAction::Media, 488, 92, 1},
            {BarAction::Pin, -188, 56},
            {BarAction::Baton, -82, 144},
        };
        static constexpr Buttons desktopNarrow = {
            {BarAction::Move, 20, 32},
            {BarAction::FitScale, 27, 46, 1},
            {BarAction::FitDesktop, 101, 94, 1},
            {BarAction::Fit, 198, 92, 1},
            {BarAction::Pin, 275, 54, 1},
            {BarAction::TypeClipboard, 56, 98, 2},
            {BarAction::Clipboard, 160, 98, 2},
            {BarAction::Media, 264, 98, 2},
            {BarAction::Baton, -64, 116},
        };
        static constexpr Buttons appRegular = {
            {BarAction::Move, 20, 32},
            {BarAction::Oversize, -960, 94},
            {BarAction::AutoFit, -869, 80},
            {BarAction::FitScale, -800, 50},
            {BarAction::Fit, -728, 86},
            {BarAction::TypeClipboard, -620, 124},
            {BarAction::Clipboard, -470, 156},
            {BarAction::Media, -324, 120},
            {BarAction::Pin, -222, 64},
            {BarAction::Baton, -98, 172},
        };
        static constexpr Buttons appCompact = {
            {BarAction::Move, 20, 32},
            {BarAction::Oversize, -685, 88},
            {BarAction::AutoFit, -594, 84},
            {BarAction::FitScale, -524, 48},
            {BarAction::Fit, -481, 32},
            {BarAction::TypeClipboard, -424, 76},
            {BarAction::Clipboard, -344, 76},
            {BarAction::Media, -262, 80},
            {BarAction::Pin, -188, 56},
            {BarAction::Baton, -82, 144},
        };
        static constexpr Buttons narrow = {
            {BarAction::Move, 20, 32},
            {BarAction::Oversize, 52, 88, 1},
            {BarAction::AutoFit, 140, 80, 1},
            {BarAction::FitScale, 209, 50, 1},
            {BarAction::Fit, 263, 50, 1},
            {BarAction::TypeClipboard, -212, 76, 1},
            {BarAction::Clipboard, -132, 76, 1},
            {BarAction::Media, -48, 84, 1},
            {BarAction::Pin, -153, 52},
            {BarAction::Baton, -64, 116},
        };
        if (desktop) {
            if (width < stackedWidth) return desktopNarrow;
            if (width < minWidth) return desktopStacked;
            return width < regularWidth ? desktopCompact : desktopRegular;
        }
        if (width < minWidth) return narrow;
        return width < 1180 ? appCompact : appRegular;
    }

    // Drawing and hit testing use the same layout. Keep the pinned strip's
    // height stable during authorization so the target field never moves.
    std::array<Button, 11> layout(int width) const {
        std::array<Button, 11> result{};
        if (passwordPrompt) {
            const int row = width < stackedWidth ? 1 : 0;
            result[0] = {BarAction::CancelPassword, -56, 88, row};
            return result;
        }
        const int available = layoutWidth(width);
        const auto &base = buttonsFor(available, desktop);
        std::copy_n(base, 10, result.begin());
        if (passwordAvailable) {
            if (width < stackedWidth) {
                result[10] = {BarAction::Password, 46, 88, 2};
                result[5] = {BarAction::TypeClipboard, -192, 72, 2};
                result[6] = {BarAction::Clipboard, -116, 72, 2};
                result[7] = {BarAction::Media, -40, 72, 2};
            } else {
                int center = available < minWidth ? -233 : available < 1180 ? -783 : -1061;
                result[10] = {BarAction::Password, center, 100};
            }
        }
        return result;
    }

    std::unique_ptr<SDL_Texture, decltype(&SDL_DestroyTexture)> texture{nullptr, SDL_DestroyTexture};
    int textureWidth = 0, textureHeight = 0;
    std::tuple<int, Control, BarAction, BarAction, bool, bool, bool, bool, bool, bool, bool, bool, bool, bool, bool, int> cached{};
    std::string cachedNotice;

    const char *statusText(Control state) const {
        if (desktop) {
            if (state == Control::Waiting) return "Connecting…";
            if (state == Control::Paused) return "Input paused";
            if (state != Control::Yours || (!keyboard && !mouse)) return "View only";
            if (keyboard && mouse) return "Keyboard + mouse";
            return keyboard ? "Keyboard only" : "Mouse only";
        }
        switch (state) {
            case Control::Waiting: return "Checking control…";
            case Control::Watching: return "Watching";
            case Control::Yours: return "You have control";
            case Control::Paused: return "Agent paused";
            case Control::Busy: return "Another viewer has control";
            case Control::Taking: return "Requesting control…";
            case Control::Returning: return "Releasing control…";
        }
        return "";
    }

    void paint(cairo_t *cr, int width, Control state, BarAction hover, BarAction pressed,
               bool pinned, bool bottom, bool collapsed, bool canSend, bool canMedia, bool canFit,
               bool oversize, bool autoFit, const char *notice, bool fullscreen, bool warning, bool canType) const {
        auto color = [cr](unsigned rgb) {
            cairo_set_source_rgb(cr, (rgb >> 16) / 255., ((rgb >> 8) & 255) / 255., (rgb & 255) / 255.);
        };
        color(0x17212c);
        cairo_paint(cr);
        if (collapsed) {
            if (bottom) {
                cairo_translate(cr, 0, tabHeight);
                cairo_scale(cr, 1, -1);
            }
            color(0x65829c);
            cairo_rectangle(cr, .5, -.5, width - 1, tabHeight);
            cairo_stroke(cr);
            color(warning ? 0xffc368 : pressed == BarAction::Reveal ? 0x55a9e8 : hover == BarAction::Reveal ? 0xffffff : 0x8dd1ff);
            cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
            cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
            cairo_move_to(cr, 14, 7);
            cairo_line_to(cr, 30, 7);
            cairo_move_to(cr, 38, 5);
            cairo_line_to(cr, 44, 9);
            cairo_line_to(cr, 50, 5);
            cairo_move_to(cr, 58, 7);
            cairo_line_to(cr, 74, 7);
            cairo_stroke(cr);
            return;
        }
        color(0x415162);
        cairo_rectangle(cr, 0, bottom ? 0 : barHeight(width) - 1, width, 1);
        cairo_fill(cr);

        color(warning || state == Control::Busy ? 0xffc368 : state == Control::Yours ? 0x57e4ad : 0x90caff);
        cairo_arc(cr, 49, height / 2, 5, 0, 2 * G_PI);
        cairo_fill(cr);
        auto *layout = pango_cairo_create_layout(cr);
        auto *font = pango_font_description_from_string("Sans Semi-Bold 14px");
        pango_layout_set_font_description(layout, font);
        pango_font_description_free(font);
        pango_layout_set_wrap(layout, PANGO_WRAP_WORD_CHAR);
        pango_layout_set_ellipsize(layout, PANGO_ELLIPSIZE_END);
        auto label = [&](const char *text, int x, int space, PangoAlignment alignment, int lines = 1) {
            if (space <= 0) return;
            pango_layout_set_width(layout, space * PANGO_SCALE);
            pango_layout_set_height(layout, -lines);
            pango_layout_set_alignment(layout, alignment);
            pango_layout_set_text(layout, text, -1);
            int h;
            pango_layout_get_pixel_size(layout, nullptr, &h);
            cairo_move_to(cr, x, (height - h) / 2);
            pango_cairo_show_layout(cr, layout);
        };
        color(warning ? 0xffc368 : 0xf3f7fc);
        const auto buttons = this->layout(width);
        const int statusLeft = 64;
        int statusRight = width;
        for (const auto &button : buttons) {
            const auto action = button.actionFor(desktop, mediaAvailable);
            if (action != BarAction::Idle && action != BarAction::Move && button.top(width, desktop) == 0)
                statusRight = std::min(statusRight, button.left(width) - 12);
        }
        label(*notice ? notice : statusText(state), statusLeft, statusRight - statusLeft,
              PANGO_ALIGN_LEFT, 2);

        // A thick round-joined stroke around the inset path gives a six-unit corner radius.
        cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
        cairo_set_line_width(cr, 12);
        char scaleLabel[8];
        for (const auto &button : buttons) {
            const int left = button.left(width);
            const auto action = button.actionFor(desktop, mediaAvailable);
            const bool down = pressed == action, hot = hover == action;
            const bool primary = action == BarAction::Baton || action == BarAction::Pause;
            bool enabled = true;
            const char *text = nullptr;
            switch (action) {
                case BarAction::Move: break;
                case BarAction::Oversize: text = "Oversize"; enabled = canFit; break;
                case BarAction::FitScale:
                    std::snprintf(scaleLabel, sizeof scaleLabel, "%d%%", fitPercent);
                    text = scaleLabel;
                    enabled = mouse;
                    break;
                case BarAction::Fit: text = button.width < 80 ? "Fit" : "Fit Window"; enabled = canFit; break;
                case BarAction::FitDesktop: text = "Fit Desktop"; enabled = canFit; break;
                case BarAction::AutoFit: text = "Auto Fit"; enabled = mouse; break;
                case BarAction::Fullscreen: text = fullscreen ? "Windowed" : "Fullscreen"; break;
                case BarAction::Pause:
                    enabled = pauseEnabled(state);
                    text = width < stackedWidth
                        ? (state == Control::Paused ? "Resume" : "Pause")
                        : (state == Control::Paused ? "Resume input" : "Pause input");
                    break;
                case BarAction::Password:
                    text = hot ? "Password\nAlt+Shift+P" : "Password";
                    enabled = canType;
                    break;
                case BarAction::CancelPassword:
                    text = passwordError ? "Dismiss" : hot ? "Cancel\nEsc" : "Cancel";
                    break;
                case BarAction::TypeClipboard: text = "Type clipboard"; enabled = canType; break;
                case BarAction::Clipboard: text = "Send clipboard"; enabled = canSend; break;
                case BarAction::Media: text = button.width < 80 ? "Media" : "Mediaferry"; enabled = canMedia; break;
                case BarAction::Pin: text = pinned ? "Unpin" : "Pin"; break;
                case BarAction::Baton:
                    enabled = batonEnabled(state);
                    text = state == Control::Yours || state == Control::Returning ? "Release control" : "Take control";
                    break;
                default: continue;
            }
            cairo_save(cr);
            cairo_translate(cr, 0, button.top(width, desktop));
            if (text || hot || down) {
                if (!enabled) color(0x24313f);
                else if (primary) color(down ? 0x55a9e8 : hot ? 0xbce4ff : 0x8dd1ff);
                else color(down ? 0x245578 : hot ? 0x456079 : 0x334658);
                cairo_rectangle(cr, left + 6, inset + 6, button.width - 12, height - 2 * inset - 12);
                cairo_fill_preserve(cr);
                cairo_stroke(cr);
            }
            if (text) {
                color(!enabled ? 0x97a9bd : primary ? 0x0b2032 : 0xf3f7fc);
                const bool checkbox = action == BarAction::Oversize || action == BarAction::AutoFit;
                if (checkbox) {
                    cairo_save(cr);
                    cairo_set_line_width(cr, 2);
                    cairo_rectangle(cr, left + 9, 15, 14, 14);
                    cairo_stroke(cr);
                    if (action == BarAction::Oversize ? oversize : autoFit) {
                        cairo_move_to(cr, left + 11, 22);
                        cairo_line_to(cr, left + 15, 26);
                        cairo_line_to(cr, left + 21, 18);
                        cairo_stroke(cr);
                    }
                    cairo_restore(cr);
                }
                const int indent = checkbox ? 24 : 0;
                const bool twoLines = action == BarAction::TypeClipboard || action == BarAction::Clipboard ||
                                      action == BarAction::Password || action == BarAction::CancelPassword;
                label(text, left + indent, button.width - indent, PANGO_ALIGN_CENTER, twoLines ? 2 : 1);
            } else {
                color(hot || down ? 0xffffff : 0xb2c6da);
                for (int x : {-3, 3}) {
                    for (int y : {-6, 0, 6}) {
                        cairo_arc(cr, button.center + x, height / 2 + y, 1.6, 0, 2 * G_PI);
                        cairo_fill(cr);
                    }
                }
            }
            cairo_restore(cr);
        }
        g_object_unref(layout);
    }
};

} // namespace sf
