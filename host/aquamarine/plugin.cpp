// Only outputs created by this plugin have a video sink. The independent
// input endpoint accepts named fleet outputs on headless compositors only.
#include "protocol.hpp"
#include "../ipad_input.hpp"
#include <hyprland/src/Compositor.hpp>
#include <hyprland/src/plugins/PluginAPI.hpp>
#include <hyprland/src/state/MonitorState.hpp>
#include <hyprland/src/output/Monitor.hpp>
#include <hyprland/src/desktop/state/FocusState.hpp>
#include <hyprland/src/desktop/view/LayerSurface.hpp>
#include <hyprland/src/desktop/view/window/WindowBackend.hpp>
#include <hyprland/src/event/EventBus.hpp>
#include <hyprland/src/hotkeys/Manager.hpp>
#include <hyprland/src/keybinds/Manager.hpp>
#include <hyprland/src/managers/SessionLockManager.hpp>
#include <hyprland/src/managers/input/InputManager.hpp>
#include <hyprland/src/pointer/PointerManager.hpp>
#include <hyprland/src/render/OpenGL.hpp>
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl3.h>
#include <GLES2/gl2ext.h>
#include <wayland-server-core.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cstddef>
#include <cstring>
#include <iterator>
#include <list>
#include <sstream>

namespace {
using namespace Aquamarine;
using namespace IPC::Socket1;
using Hyprutils::OS::CFileDescriptor;
using sf::aq::Frame;
constexpr std::string_view prefix = "SCREENFERRY-IPAD-";

struct Rect {
    int x, y, w, h;

    bool overlaps(Rect b) const {
        return x < b.x + b.w && b.x < x + w && y < b.y + b.h && b.y < y + h;
    }
    bool operator==(const Rect&) const = default;
};

struct Tile {
    int id;
    Rect rect;
};

struct Layout {
    int epoch;
    std::array<Tile, 9> tiles;
    size_t count = 0;

    const Tile* find(int id) const {
        for (size_t i = 0; i < count; ++i)
            if (tiles[i].id == id) return &tiles[i];
        return nullptr;
    }

    bool parse(std::istringstream& args, Rect canvas) {
        std::string token;
        auto number = [&](int& value) {
            if (!(args >> token) || token.front() < '0' || token.front() > '9') return false;
            const auto end = token.data() + token.size();
            const auto result = std::from_chars(token.data(), end, value);
            return result.ec == std::errc{} && result.ptr == end;
        };
        if (!number(epoch) || epoch < 1 || epoch > 65535) return false;
        do {
            if (count == tiles.size()) return false;
            auto& [id, r] = tiles[count];
            id = 0;
            if (count && (!number(id) || id < 1 || id > 65535 || find(id))) return false;
            if (!number(r.x) || !number(r.y) || !number(r.w) || !number(r.h) ||
                (r.x | r.y | r.w | r.h) & 1 || r.w < 2 || r.h < 2 ||
                r.x > canvas.w - r.w || r.y > canvas.h - r.h) return false;
            for (size_t i = 0; i < count; ++i)
                if (tiles[i].rect.overlaps(r)) return false;
            ++count;
            args >> std::ws;
        } while (!args.eof());
        return count > 1 || tiles[0].rect == canvas;
    }
};

// Use the renderer's ordered command stream. The compositor rotates its own
// swapchain unconditionally; sending its fds would race the next repaint.
class Blit {
    EGLDisplay display = eglGetCurrentDisplay();
    GLint readFB, drawFB, renderbuffer;
    GLboolean scissor = glIsEnabled(GL_SCISSOR_TEST);
    GLuint fb[2], rb[2];

    bool attach(unsigned i, const SDMABUFAttrs& a) {
        static auto bind = reinterpret_cast<PFNGLEGLIMAGETARGETRENDERBUFFERSTORAGEOESPROC>(
            eglGetProcAddress("glEGLImageTargetRenderbufferStorageOES"));
        if (!bind || !a.success || a.planes != 1 || a.fds[0] < 0) return false;
        const EGLAttrib attrs[]{EGL_WIDTH, int(a.size.x), EGL_HEIGHT, int(a.size.y),
            EGL_LINUX_DRM_FOURCC_EXT, a.format, EGL_DMA_BUF_PLANE0_FD_EXT, a.fds[0],
            EGL_DMA_BUF_PLANE0_OFFSET_EXT, a.offsets[0], EGL_DMA_BUF_PLANE0_PITCH_EXT, a.strides[0],
            a.modifier == DRM_FORMAT_MOD_INVALID ? EGL_NONE : EGL_DMA_BUF_PLANE0_MODIFIER_LO_EXT,
            uint32_t(a.modifier), EGL_DMA_BUF_PLANE0_MODIFIER_HI_EXT, uint32_t(a.modifier >> 32), EGL_NONE};
        auto image = eglCreateImage(display, EGL_NO_CONTEXT, EGL_LINUX_DMA_BUF_EXT, nullptr, attrs);
        if (!image) return false;
        glBindRenderbuffer(GL_RENDERBUFFER, rb[i]);
        bind(GL_RENDERBUFFER, image);
        eglDestroyImage(display, image);
        GLenum target = i ? GL_DRAW_FRAMEBUFFER : GL_READ_FRAMEBUFFER;
        glBindFramebuffer(target, fb[i]);
        glFramebufferRenderbuffer(target, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, rb[i]);
        return glCheckFramebufferStatus(target) == GL_FRAMEBUFFER_COMPLETE;
    }

public:
    Blit() {
        glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &readFB);
        glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &drawFB);
        glGetIntegerv(GL_RENDERBUFFER_BINDING, &renderbuffer);
        glGenFramebuffers(2, fb);
        glGenRenderbuffers(2, rb);
    }
    ~Blit() {
        glBindFramebuffer(GL_READ_FRAMEBUFFER, readFB);
        glBindFramebuffer(GL_DRAW_FRAMEBUFFER, drawFB);
        glBindRenderbuffer(GL_RENDERBUFFER, renderbuffer);
        if (scissor) glEnable(GL_SCISSOR_TEST);
        glDeleteFramebuffers(2, fb);
        glDeleteRenderbuffers(2, rb);
    }
    bool begin(const SDMABUFAttrs& dst, bool clear) {
        if (!attach(1, dst)) return false;
        glDisable(GL_SCISSOR_TEST);
        if (clear) {
            GLboolean mask[4];
            glGetBooleanv(GL_COLOR_WRITEMASK, mask);
            glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
            constexpr GLfloat black[]{0, 0, 0, 1};
            glClearBufferfv(GL_COLOR, 0, black);
            glColorMask(mask[0], mask[1], mask[2], mask[3]);
        }
        return true;
    }
    bool copy(const SDMABUFAttrs& src, Rect dst) {
        if (!attach(0, src)) return false;
        // Both EGL imports have DMA-BUF row zero at GL y=0. The encoder
        // reads that row first, so no screen-space Y inversion is needed.
        glBlitFramebuffer(0, 0, src.size.x, src.size.y, dst.x, dst.y, dst.x + dst.w, dst.y + dst.h,
                          GL_COLOR_BUFFER_BIT, src.size.x == dst.w && src.size.y == dst.h ? GL_NEAREST : GL_LINEAR);
        return glGetError() == GL_NO_ERROR;
    }
};

struct Surface {
    int id = 0;
    Rect rect{};
    SP<IOutput> output;
    PHLMONITORREF monitor;
    CHyprSignalListener commit, destroy;
    SP<IBuffer> latest;

    ~Surface() {
        commit.reset();
        destroy.reset();
        if (output) {
            if (monitor) Pointer::mgr()->unlockSoftwareForMonitor(monitor.lock());
            output->destroy();
        }
    }

    bool create(const SP<IBackendImplementation>& impl, const std::string& name) {
        const auto& monitors = State::monitorState()->allMonitors();
        for (const auto& m : monitors)
            if (m->m_name == name) return false;
        auto listener = g_pCompositor->m_aqBackend->events.newOutput.listen([&](const SP<IOutput>& created) {
            if (created->name == name && created->getBackend() == impl) output = created;
        });
        if (!impl->createOutput(name) || !output) return false;
        for (const auto& m : monitors)
            if (m->m_output == output) {
                if (m->isMirror()) return false;
                // Keep even fullscreen DMA-BUF clients on the composited
                // path. A direct-scanout buffer can be reused by its client.
                Pointer::mgr()->lockSoftwareForMonitor(m);
                monitor = m;
                return true;
            }
        return false;
    }

    bool active() const {
        return output && monitor && monitor->m_output == output && monitor->enabled() && !monitor->isMirror() &&
               output->state->state().enabled;
    }

    // A shell can map its bar after the window went fullscreen. Hyprland
    // can also raise it again on unrelated workspace transitions. Only
    // suppress shell chrome on the private app output, never notifications,
    // lock surfaces, the primary display or another compositor output.
    bool hideAppChrome() const {
        if (!id) return false;
        bool changed = false;
        for (const auto& layers : monitor->m_layerSurfaceLayers) {
            for (const auto& ref : layers) {
                const auto layer = ref.lock();
                if (!layer || !layer->mapped() || layer->m_monitor != monitor) continue;
                const auto& name = layer->m_namespace;
                if (name != "omarchy-bar" && name != "omarchy-bar-mist" && name != "omarchy-dock") continue;
                layer->m_flags &= ~Desktop::View::LAYER_FLAG_ABOVE_FULLSCREEN;
                auto& fade = layer->alpha()[Desktop::View::LS_ALPHA_FADE];
                if (fade && (fade->goal() != 0 || fade->value() != 0)) {
                    fade->setValueAndWarp(0.F);
                    changed = true;
                }
            }
        }
        return changed;
    }
};

struct Display;
std::list<Display> displays;
void updateShortcut(const PHLMONITOR& focused);

uint64_t nowUs() {
    using namespace std::chrono;
    return duration_cast<microseconds>(steady_clock::now().time_since_epoch()).count();
}

// Count only travel through a seam, not travel along it. There is no timer
// moving the seat after the user stops, and no virtual overshoot to undo.
struct EdgeResistance {
    Vector2D previous{};
    uint64_t last = 0, started = 0;
    double pressure = 0;
    int edge = 0;

    bool catchAt(const CBox& from, Vector2D& pos, uint64_t now) {
        const auto elapsed = now - last;
        const auto before = previous;
        last = now;
        previous = pos;
        const int horizontal = (pos.x >= from.x + from.w) - (pos.x < from.x);
        const int vertical = (pos.y >= from.y + from.h) - (pos.y < from.y);
        const int direction = horizontal + 2 * vertical;
        const double travel = horizontal ? horizontal * (pos.x - before.x) : vertical * (pos.y - before.y);
        // Don't turn corner jumps, focus warps or swipes into a stop.
        if (!from.containsPoint(before) || (horizontal && vertical) || travel <= 0 ||
            travel >= 7 || (elapsed && travel * 1000 >= elapsed)) {
            edge = 0;
            return false;
        }
        if (edge != direction || elapsed > 100000) {
            edge = direction;
            started = now;
            pressure = 0;
        }
        const double boundary = horizontal ? (horizontal > 0 ? from.x + from.w - 1 : from.x)
                                           : (vertical > 0 ? from.y + from.h - 1 : from.y);
        pressure += horizontal ? horizontal * (pos.x - boundary) : vertical * (pos.y - boundary);
        if (pressure >= 7 || now - started >= 110000) {
            edge = 0;
            return false;
        }
        if (horizontal) pos.x = boundary;
        else pos.y = boundary;
        previous = pos;
        return true;
    }
};

struct Display {
    CFileDescriptor socket;
    wl_event_source *source = nullptr, *timer = nullptr;
    pid_t owner = 0;
    uint64_t fleetGeneration = 0;
    bool trackpad = false, revoked = false, desktopVisible = true;
    CHyprSignalListener sessionLock;
    Surface desktop;
    std::list<Surface> apps;
    Rect canvas{};
    int width = 0, height = 0, epoch = 0, lastID = 0;
    bool palette = false, desktopShortcut = false;
    CHyprSignalListener hiddenDesktop;
    CHyprSignalListener edgeMotion, layoutChanged;
    EdgeResistance resistance;
    uint64_t presses = 0, desktopPresses = 0;
    std::string replaceLauncher;

    SP<CSwapchain> pictures;
    SP<IBuffer> pending;
    Frame header{};
    int outstanding = 0;
    uint64_t nextPaint = 0, committed = 0;
    bool scheduled = false, locked = false, modeChanged = false;

    ~Display() {
        if (source) wl_event_source_remove(source);
        if (timer) wl_event_source_remove(timer);
        // Disconnect every callback before Hyprland starts moving workspaces.
        edgeMotion.reset();
        layoutChanged.reset();
        hiddenDesktop.reset();
        // Destroy app outputs first so the desktop remains a migration target.
        desktop.commit.reset();
        for (auto& app : apps) app.commit.reset();
        apps.clear();
    }

    void fail(const char* reason) {
        if (!owner) return;
        fprintf(stderr, "Screenferry Aquamarine: %s\n", reason);
        owner = 0;
        shutdown(socket.get(), SHUT_RDWR);
    }

    // The primary output must stay alive to host the atlas. While its
    // visionOS window is closed, stop at the nearest visible app edge.
    // Warp the actual seat, not just its image, so reversing direction
    // immediately moves the pointer back into the app.
    bool keepOnApps() {
        if (!owner || apps.empty() || !desktop.active() || g_pSessionLockManager->isSessionLocked())
            return false;
        const auto pos = Pointer::mgr()->position();
        const auto origin = desktop.monitor->m_position;
        const auto end = origin + desktop.monitor->m_size;
        if (pos.x < origin.x || pos.y < origin.y || pos.x >= end.x || pos.y >= end.y)
            return false;
        Vector2D nearest;
        double distance = -1;
        for (const auto& app : apps) {
            if (!app.active()) continue;
            const auto start = app.monitor->m_position;
            const auto size = app.monitor->m_size;
            if (size.x < 1 || size.y < 1) continue;
            Vector2D point{std::clamp(pos.x, start.x, start.x + size.x - 1),
                           std::clamp(pos.y, start.y, start.y + size.y - 1)};
            const auto delta = point - pos;
            const double squared = delta.x * delta.x + delta.y * delta.y;
            if (distance < 0 || squared < distance) {
                distance = squared;
                nearest = point;
            }
        }
        if (distance <= 0) return false;
        Pointer::mgr()->warpTo(nearest);
        return true;
    }

    void setEdgeResistance(bool enabled) {
        edgeMotion.reset();
        layoutChanged.reset();
        resistance = {};
        if (!enabled) return;
        layoutChanged = Event::bus()->m_events.monitor.layoutChanged.listen([this] { resistance = {}; });
        edgeMotion = Event::bus()->m_events.input.mouse.move.listen([this](Vector2D, Event::SCallbackInfo& info) {
            const auto from = Desktop::focusState()->monitor();
            if (!owner || apps.empty() || !from || info.cancelled || g_pSessionLockManager->isSessionLocked() ||
                g_pInputManager->m_lastInputTouch || g_pInputManager->m_lastInputTablet ||
                g_pInputManager->pointerConstraints().nativeActive()) {
                resistance = {};
                return;
            }
            auto pos = Pointer::mgr()->position();
            const auto bounds = from->logicalBox();
            if (bounds.containsPoint(pos)) {
                if (pos != resistance.previous) resistance = {.previous = pos, .last = nowUs()};
                return;
            }
            // Only a seam between two visible outputs of this same viewer.
            // Pinch targeting and keyboard switches focus the destination first.
            auto visible = [&](auto match) {
                return (!hiddenDesktop && desktop.active() && match(desktop)) ||
                       std::ranges::any_of(apps, [&](const Surface& s) { return s.active() && match(s); });
            };
            if (!resistance.last || !visible([&](const Surface& s) { return s.monitor.lock() == from; }) ||
                !visible([&](const Surface& s) { return s.monitor->logicalBox().containsPoint(pos); })) {
                resistance = {};
                return;
            }
            if (!resistance.catchAt(bounds, pos, nowUs())) return;
            info.cancelled = true;
            Pointer::mgr()->warpTo(pos);
            g_pInputManager->simulateMouseMovement();
        });
    }

    void showDesktop(bool visible) {
        if (fleetGeneration) {
            // The fleet has no seat-wide cursor policy. Hide just this crop,
            // keeping the parent monitor and its apps alive.
            if (desktopVisible != visible) {
                desktopVisible = visible;
                invalidate();
                queue();
            }
            return;
        }
        resistance = {};
        if (visible) {
            hiddenDesktop.reset();
        } else if (!hiddenDesktop) {
            hiddenDesktop = Event::bus()->m_events.input.mouse.move.listen([this](Vector2D, Event::SCallbackInfo& info) {
                if (!keepOnApps()) return;
                // The pending event still targets the hidden surface. Send
                // the corrected position so a click lands where the icon is.
                info.cancelled = true;
                g_pInputManager->simulateMouseMovement();
            });
            if (keepOnApps()) g_pInputManager->refocus();
        }
    }

    void invalidate() {
        // The slot is still ours, not the next slot in the ring. Reuse it
        // for the new picture rather than advancing onto a reader-owned fd.
        header = {};
    }

    void checkLock() {
        const bool current = g_pSessionLockManager->isSessionLocked();
        if (locked == current) return;
        locked = current;
        invalidate();
        desktop.latest.reset();
        for (auto& app : apps) app.latest.reset();
    }

    void deliver() {
        if (!owner || revoked || outstanding == 2 || !header.width) return;
        checkLock();
        if (!header.width) return;
        const auto a = pending->dmabuf();
        iovec payload{&header, sizeof(header)};
        alignas(cmsghdr) char rights[CMSG_SPACE(sizeof(int))]{};
        msghdr msg{};
        msg.msg_iov = &payload;
        msg.msg_iovlen = 1;
        msg.msg_control = rights;
        msg.msg_controllen = sizeof(rights);
        auto c = CMSG_FIRSTHDR(&msg);
        c->cmsg_level = SOL_SOCKET;
        c->cmsg_type = SCM_RIGHTS;
        c->cmsg_len = CMSG_LEN(sizeof(int));
        memcpy(CMSG_DATA(c), &a.fds[0], sizeof(int));
        if (sendmsg(socket.get(), &msg, MSG_DONTWAIT | MSG_NOSIGNAL) != sizeof(header))
            return fail("display link closed");
        ++outstanding;
        pending.reset();
        header = {};
    }

    static int dispatch(int fd, uint32_t mask, void* data) {
        auto& self = *static_cast<Display*>(data);
        char ack;
        if (!(mask & (WL_EVENT_HANGUP | WL_EVENT_ERROR)) && self.outstanding == 2 &&
            recv(fd, &ack, 1, MSG_DONTWAIT | MSG_TRUNC) == 1 && ack == sf::aq::release) {
            --self.outstanding;
            self.deliver();
        } else {
            displays.remove_if([data](const auto& d) { return &d == data; });
            updateShortcut(Desktop::focusState()->monitor());
        }
        return 0;
    }

    void paint() {
        scheduled = false;
        if (!owner) return;
        checkLock();
        if (desktop.monitor && desktop.monitor->isMirror()) return fail("refusing a mirrored monitor");
        if (!desktop.active()) desktop.latest.reset();
        if (!desktop.latest && !nextPaint) return;

        auto& gl = Render::GL::g_pHyprOpenGL;
        gl->makeEGLCurrent();
        if (!eglGetCurrentContext() || eglGetCurrentContext() != gl->m_eglContext)
            return fail("no compositor EGL context");

        if (!pending) pending = pictures->next(nullptr);
        Blit blit;
        if (!pending || !blit.begin(pending->dmabuf(), !apps.empty() || !desktop.latest || !desktopVisible) ||
            (desktopVisible && desktop.latest && !blit.copy(desktop.latest->dmabuf(), desktop.rect)))
            return fail("cannot copy desktop into GPU display buffer");
        for (auto& app : apps) {
            if (!app.active()) app.latest.reset();
            if (app.latest && !blit.copy(app.latest->dmabuf(), app.rect))
                return fail("cannot copy app into GPU display buffer");
        }
        glFlush(); // submit the implicit DMA-BUF fence before passing the fd
        if (glGetError() != GL_NO_ERROR) return fail("cannot submit display buffer");

        const auto a = pending->dmabuf();
        header = {uint32_t(a.size.x), uint32_t(a.size.y), a.format, a.strides[0], a.offsets[0],
                  (uint32_t(epoch) << 16) | uint32_t(modeChanged), a.modifier, committed};
        const auto hz = desktop.monitor ? desktop.monitor->m_refreshRate : 60.F;
        nextPaint = nowUs() + uint64_t(1000000 / std::max(1.F, hz));
        deliver();
    }

    static int repaint(void* data) {
        static_cast<Display*>(data)->paint();
        return 0;
    }

    void queue() {
        committed = nowUs();
        if (!owner || scheduled) return;
        // Coalesce independent output commits at the main display's refresh
        // rate. The timer also flushes the last repaint when all apps idle.
        const auto delay = nextPaint > committed ? (nextPaint - committed) / 1000 : 0;
        if (wl_event_source_timer_update(timer, int(std::max<uint64_t>(1, delay))) < 0)
            return fail("cannot schedule display update");
        scheduled = true;
    }

    void watch(Surface& s) {
        s.destroy = s.output->events.destroy.listen([this, &s]() {
            s.commit.reset();
            s.output.reset();
            s.latest.reset();
            if (!s.id) return fail("desktop removed");
            invalidate();
            queue();
        });
        s.commit = s.output->events.commit.listen([this, &s]() {
            if (!owner) return;
            const auto& state = s.output->state->state();
            if (!s.active()) {
                if (s.latest) {
                    s.latest.reset();
                    invalidate();
                    queue();
                }
                return;
            }
            // A modeset also attaches a buffer, not necessarily a rendered
            // one. Only the renderer commits both the buffer and damage.
            if (!(state.committed & COutputState::AQ_OUTPUT_STATE_BUFFER) ||
                !(state.committed & COutputState::AQ_OUTPUT_STATE_DAMAGE) || !state.buffer) return;
            if (!s.id) {
                modeChanged = state.buffer->size.x != width || state.buffer->size.y != height;
                if (modeChanged && !nextPaint) return;
            }
            checkLock();
            if (!locked && s.hideAppChrome()) {
                // Keep the last clean frame until the compositor redraws.
                s.monitor->addDamage(CBox{{}, s.monitor->m_pixelSize});
                s.output->scheduleFrame(IOutput::AQ_SCHEDULE_NEW_MONITOR);
                return;
            }
            // Retain the latest committed swapchain member, not its fd. All
            // draws and replacement commits are ordered on Hyprland's GL
            // thread; the reader only ever owns the private copies.
            s.latest = state.buffer;
            if (!apps.empty() || scheduled) return queue();
            committed = nowUs();
            paint();
        });
        if (s.active()) s.monitor->addDamage(CBox{{}, s.monitor->m_pixelSize});
        s.output->scheduleFrame(IOutput::AQ_SCHEDULE_NEW_MONITOR);
    }

    SResponse apply(const Layout& layout) {
        std::list<Surface> added;
        int highest = lastID;
        for (size_t i = 1; i < layout.count; ++i) {
            const auto id = layout.tiles[i].id;
            if (std::ranges::find(apps, id, &Surface::id) != apps.end()) continue;
            if (id <= lastID) return "Retired Screenferry app ID";
            const auto& parent = desktop.output->name;
            const auto name = std::format("SCREENFERRY-APP-{}-{}", parent.substr(parent.size() - 8), id);
            auto& app = added.emplace_back();
            app.id = id;
            if (!app.create(desktop.output->getBackend(), name))
                return "Cannot create private Screenferry app output";
            highest = std::max(highest, id);
        }

        // Additions are owned by the local list until all have succeeded.
        // Splicing preserves callback addresses and never replaces primary.
        for (auto& app : added) watch(app);
        apps.splice(apps.end(), added);
        apps.remove_if([&](auto& app) {
            const auto tile = layout.find(app.id);
            if (tile) app.rect = tile->rect;
            return !tile;
        });
        lastID = highest;
        epoch = layout.epoch;
        desktop.rect = layout.tiles[0].rect;
        invalidate();
        queue();
        if (desktop.active()) desktop.monitor->addDamage(CBox{{}, desktop.monitor->m_pixelSize});
        return "ok";
    }
};

// A local broker can create a fleet display only in the seatless compositor.
// Never infer app ownership from an output name: even an identical replacement
// is a different monitor and cannot inherit a layout or input channel.
bool fleetReady() {
    if (g_pSessionLockManager->isSessionLocked()) return false;
    for (const auto& m : State::monitorState()->allMonitors()) {
        if (m->enabled() && (!m->m_output || !m->m_output->getBackend() ||
            m->m_output->getBackend()->type() != AQ_BACKEND_HEADLESS || m->isMirror())) return false;
        if (!m->m_name.starts_with("SCREENFERRY-APP-")) continue;
        auto owns = [&](const Surface& s) { return s.active() && s.monitor == m; };
        if (std::ranges::none_of(displays, [&](const Display& d) {
                return d.owner && d.fleetGeneration && !d.revoked && d.desktop.active() &&
                       std::ranges::any_of(d.apps, owns);
            })) return false;
    }
    return true;
}

SResponse fleetStatus(const SRequest& request) {
    std::istringstream args(request.command);
    std::string command, name, extra;
    if (!(args >> command >> name) || request.pid <= 0 || !fleetReady()) return "Fleet display unavailable";
    if (name == "all" && !(args >> extra)) return "ok";
    uint64_t generation;
    int epoch;
    if (args >> generation >> epoch && !(args >> extra) && generation)
        for (const auto& d : displays)
            if (d.owner == request.pid && d.fleetGeneration == generation && !d.revoked &&
                d.epoch == epoch && d.desktop.active() && d.desktop.output->name == name &&
                std::ranges::all_of(d.apps, &Surface::active)) return "ok";
    return "No matching spatial lease";
}

std::list<sf::input::Channel> inputs;

SResponse bindInput(const SRequest& request) {
    std::istringstream args(request.command);
    std::string command, name, device, epoch, roles, nonce, extra;
    if (request.pid <= 0 || !(args >> command >> name >> device >> epoch >> roles >> nonce))
        return "Invalid input request";
    const bool spatial = name.starts_with("SCREENFERRY-APP-");
    int layout = 0;
    if ((spatial && (!(args >> layout) || layout <= 0 || roles != "4")) || args >> extra)
        return "Invalid app input request";
    auto hex = [](std::string_view value) {
        return value.size()==16 && value.find_first_not_of("0123456789abcdef")==std::string_view::npos;
    };
    uint64_t generation;
    const auto end = epoch.data()+epoch.size();
    auto parsed = std::from_chars(epoch.data(), end, generation);
    constexpr std::string_view android = "SCREENFERRY-ANDROID-";
    if (!hex(device) || !hex(nonce) || parsed.ec!=std::errc{} || parsed.ptr!=end ||
        roles.size()!=1 || roles[0]<'1' || roles[0]>'7' ||
        (!spatial && !(name.starts_with(prefix) && hex(std::string_view(name).substr(prefix.size()))) &&
         !(name.starts_with(android) && hex(std::string_view(name).substr(android.size())))))
        return "Invalid input grant";

    PHLMONITOR target;
    for (const auto& m : State::monitorState()->allMonitors()) {
        if (!m->enabled()) continue;
        if (!m->m_output || !m->m_output->getBackend() || m->m_output->getBackend()->type()!=AQ_BACKEND_HEADLESS)
            return "Input requires a headless compositor";
        if (m->m_name==name) target=m;
    }
    if (!target || target->isMirror() || !target->m_activeWorkspace || g_pSessionLockManager->isSessionLocked())
        return "No unlocked fleet output";

    bool owned = false;
    for (const auto& d : displays) {
        if (!d.fleetGeneration) continue;
        if (d.desktop.monitor == target) return "Spatial desktop input is disabled";
        if (spatial && d.owner == request.pid && d.trackpad && !d.revoked && d.desktop.active() &&
            d.fleetGeneration == generation && d.epoch == layout && d.desktop.output->name.substr(prefix.size()) == device)
            owned = std::ranges::any_of(d.apps, [&](const Surface& s) { return s.active() && s.monitor == target; });
    }
    if (spatial && !owned) return "No matching spatial app";

    // Connect only to the process which made this command, never a path
    // supplied by it. The sender verifies our credentials in turn.
    CFileDescriptor socket{::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0)};
    sockaddr_un addr{.sun_family=AF_UNIX};
    const auto endpoint=std::format("screenferry.input2.{}.{}",request.pid,nonce);
    memcpy(addr.sun_path+1,endpoint.data(),endpoint.size());
    ucred peer{};
    socklen_t size=sizeof(peer);
    if (connect(socket.get(),reinterpret_cast<sockaddr*>(&addr),offsetof(sockaddr_un,sun_path)+1+endpoint.size()) ||
        getsockopt(socket.get(),SOL_SOCKET,SO_PEERCRED,&peer,&size) || peer.pid!=request.pid || peer.uid!=getuid())
        return "No matching Screenferry input owner";

    std::erase_if(inputs, [](const auto& input) { return !input.ready(); });
    const unsigned mask=roles[0]-'0';
    unsigned missing=(!g_pSeatManager->m_keyboard ? 1u : 0u) | (!g_pSeatManager->m_mouse ? 2u : 0u);
    for (const auto& input : inputs) {
        // A separate pad and keyboard have independent generations, even
        // when attached from the same tailnet peer.
        if (input.conflicts(device,generation,mask)) return "Conflicting input generation";
        // Do not depend on another connection's ephemeral seat devices.
        missing |= input.devices;
    }
    missing &= (mask & 1) | (mask & sf::input::pointers ? 2u : 0u);
    auto& input=inputs.emplace_back(std::move(socket),target,device,generation,mask,missing);
    if (!input.ready()) {
        inputs.pop_back();
        return "Cannot bind fleet workspace";
    }
    return std::format("ok {}",missing);
}

SResponse extend(const SRequest& request) {
    std::istringstream args(request.command);
    std::string command, name, extra;
    int w, h, width, height;
    if (!(args >> command >> name >> w >> h >> width >> height)) return "Invalid Screenferry extension";
    const bool fleet = name.size() == prefix.size() + 16;
    uint64_t generation = 0;
    unsigned mask = 0;
    if (fleet && (!(args >> generation >> mask) || !generation || (mask && mask != sf::input::trackpad) || !fleetReady()))
        return "Invalid fleet spatial extension";
    if (args >> extra || request.pid <= 0 || !name.starts_with(prefix) || (!fleet && name.size() != prefix.size() + 8) ||
        name.find_first_not_of("0123456789abcdef", prefix.size()) != std::string::npos ||
        width < 16 || width > 5120 || height < 2 || height > 2304 || width % 16 || height % 2 ||
        w < 16 || w > 5120 || h < 2 || h > 2304) return "Invalid Screenferry extension";
    for (const auto& monitor : State::monitorState()->allMonitors())
        if (monitor->m_name == name) return "Output already in use";

    // The broker itself must own the listening socket. Never accept arbitrary
    // paths, attach to an existing output or open a global frame endpoint.
    CFileDescriptor socket{::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0)};
    sockaddr_un addr{.sun_family = AF_UNIX};
    auto endpoint = std::format("screenferry.aq1.{}", request.pid);
    memcpy(addr.sun_path + 1, endpoint.data(), endpoint.size());
    ucred peer{};
    socklen_t size = sizeof(peer);
    if (connect(socket.get(), reinterpret_cast<sockaddr*>(&addr), offsetof(sockaddr_un, sun_path) + 1 + endpoint.size()) ||
        getsockopt(socket.get(), SOL_SOCKET, SO_PEERCRED, &peer, &size) || peer.pid != request.pid || peer.uid != getuid())
        return "No matching Screenferry broker";

    const auto& backend = g_pCompositor->m_aqBackend;
    for (const auto& impl : backend->getImplementations()) {
        if (impl->type() != AQ_BACKEND_HEADLESS) continue;
        auto& d = displays.emplace_back();
        if (!d.desktop.create(impl, name)) {
            displays.pop_back();
            return "Cannot create Screenferry display";
        }
        d.owner = request.pid;
        d.fleetGeneration = generation;
        d.trackpad = mask == sf::input::trackpad;
        if (fleet) {
            // Retain the output objects for the broker's return-home pass,
            // but never deliver another frame or re-arm this generation.
            d.sessionLock = g_pSessionLockManager->m_events.lock.listen([&d] { d.revoked = true; });
        }
        d.width = w;
        d.height = h;
        d.canvas = d.desktop.rect = {0, 0, width, height};
        d.socket = std::move(socket);
        d.source = wl_event_loop_add_fd(g_pCompositor->m_wlEventLoop, d.socket.get(), WL_EVENT_READABLE, Display::dispatch, &d);
        d.timer = wl_event_loop_add_timer(g_pCompositor->m_wlEventLoop, Display::repaint, &d);
        d.pictures = CSwapchain::create(backend->primaryAllocator, impl);
        if (!d.source || !d.timer || !d.pictures || !d.pictures->reconfigure({.length = 3, .size = {double(width), double(height)},
                                                                           .format = DRM_FORMAT_XRGB8888})) {
            displays.pop_back();
            return "Cannot allocate Screenferry display buffers";
        }
        d.watch(d.desktop);
        return "ok";
    }
    return "Aquamarine headless backend unavailable";
}

// Only a spatial broker opts in to shortcuts. Use Hyprland's own
// matching, inhibition and lock semantics, never a raw keyboard interceptor.
Keybinds::PBind shortcut, desktopKey, suspendedLauncher;
CHyprSignalListener focusChanged;

Display* focusedDisplay(const PHLMONITOR& monitor) {
    if (!monitor || monitor->isMirror()) return nullptr;
    auto matches = [&](const Surface& s) { return s.output && s.output == monitor->m_output; };
    for (auto& d : displays)
        if (d.owner && d.palette && (matches(d.desktop) || std::ranges::any_of(d.apps, matches))) return &d;
    return nullptr;
}

bool shortcutFree(Input::ModifierMask mods) {
    const Hotkeys::STrigger trigger{Hotkeys::eTriggerType::KEY, XKB_KEY_p, mods};
    auto& manager = Keybinds::mgr();
    if (manager->findConflictingBind(trigger.code, trigger.mods)) return false;
    for (const auto& bind : manager->registry().binds()) {
        if (bind->enabled() && bind->metadata().submap.empty() &&
            bind->hasFlag(Keybinds::BIND_FLAG_IGNORE_MODS) && bind->containsKey({.sym = XKB_KEY_p})) return false;
    }
    for (const auto& hotkey : Hotkeys::mgr()->bound())
        if (hotkey->trigger() == trigger) return false;
    return true;
}

void restoreLauncher() {
    if (suspendedLauncher && Keybinds::mgr()->registry().contains(suspendedLauncher))
        suspendedLauncher->setEnabled(true);
    suspendedLauncher.reset();
}

void bindShortcut(Keybinds::PBind& key, Display* display, bool desktop) {
    auto& registry = Keybinds::mgr()->registry();
    Input::ModifierMask mods = Input::HL_MODIFIER_META;
    if (key) key->setEnabled(false);
    if (desktop) {
        mods |= Input::HL_MODIFIER_SHIFT;
        restoreLauncher();
        // Only an explicitly named, ordinary launcher can be borrowed. Never
        // unregister it: reload may replace it while this output has focus.
        if (display && !display->replaceLauncher.empty()) {
            auto other = Keybinds::mgr()->findConflictingBind(XKB_KEY_p, mods);
            if (other && other->enabled() && other->metadata().description == display->replaceLauncher &&
                other->metadata().handler == "HL.Dispatcher(exec_cmd)" && other->metadata().submap.empty() &&
                !other->hasFlag(Keybinds::BIND_FLAG_LOCKED) && !other->hasFlag(Keybinds::BIND_FLAG_IGNORE_MODS)) {
                suspendedLauncher = other;
                other->setEnabled(false);
            }
        }
    }
    if (!display || !shortcutFree(mods)) {
        if (key) registry.remove(key);
        key.reset();
        if (desktop) restoreLauncher();
        return;
    }
    if (key && registry.contains(key)) {
        key->setEnabled(true);
        return;
    }
    std::vector<std::string> keys{"SUPER", "p"};
    if (desktop) keys.insert(keys.begin() + 1, "SHIFT");
    auto binding = Keybinds::CBind::make(std::move(keys), 0, [desktop]() -> Keybinds::SBindResult {
        auto* target = focusedDisplay(Desktop::focusState()->monitor());
        if (!target || (desktop && !target->desktopShortcut)) return {.passEvent = true};
        if (desktop) ++target->desktopPresses;
        else ++target->presses;
        return {};
    }, {.metadata = {.displayKey = desktop ? "SUPER + SHIFT + P" : "SUPER + P",
                      .description = desktop ? "Screenferry Desktop" : "Screenferry Spatial Workspace", .handler = "screenferry"}});
    if (binding) key = registry.add(std::move(*binding));
    else if (desktop) restoreLauncher();
}

void updateShortcut(const PHLMONITOR& focused) {
    if (!focusChanged) return;
    auto* display = focusedDisplay(focused);
    bindShortcut(shortcut, display, false);
    bindShortcut(desktopKey, display && display->desktopShortcut ? display : nullptr, true);
    if (std::ranges::none_of(displays, &Display::palette)) focusChanged.reset();
}

// Parentage isn't in Hyprland's clients JSON. Addresses are local join keys
// only; expose no IPC accepting them and no titles, process or launch data.
SResponse relations(const Display& display) {
    std::string result = "{";
    for (const auto& window : Desktop::windowState()->windows()) {
        if (!window->mapped()) continue;
        if (display.fleetGeneration) {
            // Also used during teardown after lock or output loss. A new
            // monitor with the old name must never enter the return map.
            const auto monitor = window->m_monitor.lock();
            auto owns = [&](const Surface& s) { return s.active() && s.monitor == monitor; };
            if (!owns(display.desktop) && !std::ranges::any_of(display.apps, owns)) continue;
        }
        const auto& backend = window->backend();
        const auto parent = backend.parent();
        const auto traits = backend.traits();
        if (result.size() > 1) result += ',';
        std::format_to(std::back_inserter(result), "\"{}\" : [\"{}\",{},{},{}]",
                       static_cast<const void*>(window.get()),
                       parent ? std::format("{}", static_cast<const void*>(parent.get())) : "",
                       bool(traits.modal), bool(traits.transient), bool(traits.overrideRedirect));
    }
    result += '}';
    return result;
}

SResponse control(const SRequest& request) {
    std::istringstream args(request.command);
    std::string command, name, extra;
    if (!(args >> command >> name) || request.pid <= 0) return "Invalid Screenferry command";
    for (auto& d : displays) {
        // extend1 already authenticated this PID and UID with SO_PEERCRED.
        if (d.owner != request.pid || !d.desktop.output || d.desktop.output->name != name) continue;
        if (command == "screenferry:layout1") {
            Layout layout;
            if (!layout.parse(args, d.canvas)) return "Invalid Screenferry layout";
            if (d.fleetGeneration && layout.count > 1 && (d.revoked || !fleetReady()))
                return "Spatial lease unavailable";
            return d.apply(layout);
        }
        if (d.fleetGeneration && command != "screenferry:relations1" && command != "screenferry:desktop1")
            return "Unsupported fleet control";
        if (command == "screenferry:edges1") {
            std::string enabled;
            if (!(args >> enabled) || (enabled != "0" && enabled != "1") || args >> extra)
                return "Invalid edge resistance";
            d.setEdgeResistance(enabled == "1");
            return "ok";
        }
        if (command == "screenferry:desktop1") {
            std::string visible;
            if (!(args >> visible) || (visible != "0" && visible != "1") || args >> extra)
                return "Invalid desktop visibility";
            d.showDesktop(visible == "1");
            return "ok";
        }
        const bool both = command == "screenferry:shortcuts1";
        if (!both && args >> extra) return "Unexpected Screenferry command argument";
        if (command == "screenferry:relations1") return relations(d);
        if (both || command == "screenferry:palette1") {
            d.palette = true;
            d.desktopShortcut = both;
            if (!both) d.desktopPresses = 0;
            d.replaceLauncher.clear();
            if (both) std::getline(args >> std::ws, d.replaceLauncher);
            if (!focusChanged) focusChanged = Event::bus()->m_events.monitor.focused.listen(updateShortcut);
            updateShortcut(Desktop::focusState()->monitor());
            if (both) return std::format("{} {}", d.presses, d.desktopPresses);
            return std::to_string(d.presses);
        }
    }
    return "No matching Screenferry broker";
}
} // namespace

APICALL EXPORT std::string PLUGIN_API_VERSION() { return HYPRLAND_API_VERSION; }
APICALL EXPORT PLUGIN_DESCRIPTION_INFO PLUGIN_INIT(HANDLE handle) {
    if (strcmp(__hyprland_api_get_hash(), __hyprland_api_get_client_hash()))
        throw std::runtime_error("Rebuild Screenferry against the running Hyprland");
    if (!HyprlandAPI::registerHyprCtlCommand(handle, {"screenferry:input2 ", COMMAND_MATCH_PREFIX, bindInput}))
        throw std::runtime_error("Cannot register Screenferry input command");
    if (!HyprlandAPI::registerHyprCtlCommand(handle, {"screenferry:fleet1 ", COMMAND_MATCH_PREFIX, fleetStatus}))
        throw std::runtime_error("Cannot register Screenferry fleet command");
    if (!HyprlandAPI::registerHyprCtlCommand(handle, {"screenferry:extend1 ", COMMAND_MATCH_PREFIX, extend}))
        throw std::runtime_error("Cannot register Screenferry display command");
    for (const auto* command : {"screenferry:layout1 ", "screenferry:palette1 ", "screenferry:shortcuts1 ",
                                "screenferry:relations1 ", "screenferry:desktop1 ", "screenferry:edges1 "})
        if (!HyprlandAPI::registerHyprCtlCommand(handle, {command, COMMAND_MATCH_PREFIX, control}))
            throw std::runtime_error("Cannot register Screenferry workspace command");
    return {"screenferry", "Private Aquamarine display output", "Screenferry", "2"};
}
APICALL EXPORT void PLUGIN_EXIT() {
    inputs.clear();
    focusChanged.reset();
    if (shortcut) Keybinds::mgr()->registry().remove(shortcut);
    if (desktopKey) Keybinds::mgr()->registry().remove(desktopKey);
    shortcut.reset();
    desktopKey.reset();
    restoreLauncher();
    displays.clear();
}
