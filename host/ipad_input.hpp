#pragma once
#include "ipad_input_state.hpp"
#include <hyprland/src/Compositor.hpp>
#include <hyprland/src/desktop/state/FocusState.hpp>
#include <hyprland/src/desktop/state/ViewState.hpp>
#include <hyprland/src/desktop/view/window/Window.hpp>
#include <hyprland/src/desktop/view/WLSurface.hpp>
#include <hyprland/src/event/EventBus.hpp>
#include <hyprland/src/managers/SeatManager.hpp>
#include <hyprland/src/managers/SessionLockManager.hpp>
#include <hyprland/src/managers/input/InputManager.hpp>
#include <hyprland/src/output/Monitor.hpp>
#include <hyprland/src/pointer/PointerManager.hpp>
#include <hyprland/src/protocols/core/DataDevice.hpp>
#include <hyprland/src/protocols/core/Seat.hpp>
#include <chrono>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

namespace sf::input {
// Each authenticated generation has its own connected socket. A new
// monitor, even one with the same name, cannot inherit a previous grant.
class Channel {
    State state;
    inline static ButtonHolds buttons;
    PHLMONITORREF monitor;
    PHLWORKSPACEREF workspace;
    Hyprutils::OS::CFileDescriptor fd;
    wl_event_source* source = nullptr;
    CHyprSignalListener keyFocus, pointerFocus, lock, workspaceChange, monitorFocus, layout;
    xkb_state* modifiers = nullptr;
    WP<CWLSurfaceResource> keyTarget, pointerTarget;

    static uint32_t now() {
        using namespace std::chrono;
        return duration_cast<milliseconds>(steady_clock::now().time_since_epoch()).count();
    }
    void clearKeys() {
        state.held.fill(false);
        keyTarget.reset();
        if (modifiers) xkb_state_unref(modifiers);
        modifiers=nullptr;
    }
    void reset() {
        state.reset(*this);
        clearKeys();
        pointerTarget.reset();
    }
    void stop() {
        if (source) wl_event_source_remove(source);
        source=nullptr;
        reset();
        fd = {};
    }
    static int dispatch(int fd, uint32_t mask, void* data) {
        auto& self=*static_cast<Channel*>(data);
        uint8_t msg[7];
        if ((mask & (WL_EVENT_HANGUP|WL_EVENT_ERROR)) || !self.current() ||
            recv(fd,msg,sizeof msg,MSG_DONTWAIT|MSG_TRUNC)!=sizeof msg) self.stop();
        else self.state.accept(self,msg);
        return 0;
    }
    bool current() const {
        // shutdown(SHUT_WR) also fences records already queued when a
        // lease ends. Waiting to read EOF would replay those records.
        pollfd peer{fd.get(), POLLRDHUP, 0};
        return fd.get() >= 0 && poll(&peer,1,0)==0;
    }
    bool assigned() const {
        auto m=monitor.lock();
        auto w=workspace.lock();
        return m && w && m->enabled() && !m->isMirror() && m->m_activeWorkspace==w &&
            !m->m_activeSpecialWorkspace && w->m_monitor==m && !g_pSessionLockManager->isSessionLocked();
    }
    bool belongs(PHLWINDOW w) const {
        return sf::input::belongs(w,monitor,workspace.lock());
    }
public:
    const std::string device;
    const uint64_t generation;
    const unsigned devices;
    Channel(Hyprutils::OS::CFileDescriptor socket, PHLMONITOR output, std::string id, uint64_t epoch,
            unsigned roles, unsigned missing):
        state(roles), monitor(output), workspace(output->m_activeWorkspace), fd(std::move(socket)),
        device(std::move(id)), generation(epoch), devices(missing) {
        // Wayland leave cancels the previous client's keys/buttons. Never
        // send their releases to the surface which just acquired focus.
        keyFocus=g_pSeatManager->m_events.keyboardFocusChange.listen([this] { clearKeys(); });
        pointerFocus=g_pSeatManager->m_events.pointerFocusChange.listen([this] {
            pointerTarget.reset();
            state.buttonsUp(*this);
        });
        // Do not replay unread pre-lock events after unlock.
        lock=g_pSessionLockManager->m_events.lock.listen([this] { stop(); });
        workspaceChange=Event::bus()->m_events.workspace.active.listen([this](PHLWORKSPACE) {
            if (source && !authorized()) reset();
        });
        monitorFocus=Event::bus()->m_events.monitor.focused.listen([this](PHLMONITOR focused) {
            if (source && monitor!=focused) reset();
        });
        layout=Event::bus()->m_events.monitor.layoutChanged.listen([this] {
            if (source && !assigned()) stop();
        });
        source=wl_event_loop_add_fd(g_pCompositor->m_wlEventLoop,fd.get(),WL_EVENT_READABLE,dispatch,this);
        if (!source || !assigned()) stop();
    }
    Channel(const Channel&)=delete;
    Channel& operator=(const Channel&)=delete;
    ~Channel() { stop(); }
    bool ready() const { return source && current(); }
    bool conflicts(const std::string& id, uint64_t epoch, unsigned roles) const {
        return device==id && generation!=epoch && (state.allowed & roles);
    }
    bool authorized(bool click=false) const {
        // dndPointerFocus tracks the surface under the cursor even when
        // nothing is being dragged. Only an active drag owns the seat.
        // A direct click may select another leased flat screen. Hover,
        // scroll and keys never acquire focus. Spatial focus has its own
        // layout/epoch protocol and is not selected through this path.
        const auto m=monitor.lock();
        return ready() && assigned() && (Desktop::focusState()->monitor()==monitor ||
            (click && !m->m_name.starts_with("SCREENFERRY-APP-"))) &&
            !g_pSeatManager->m_seatGrab && PROTO::data && !PROTO::data->dndActive();
    }
    bool keyboard() {
        auto w=Desktop::focusState()->window();
        auto kb=g_pSeatManager->m_keyboard.lock();
        auto focus=g_pSeatManager->m_state.keyboardFocus.lock();
        if (!belongs(w) || !focus || !w->wlSurface() || w->wlSurface()->resource()!=focus || !kb || !kb->m_xkbKeymap) return false;
        if (!modifiers || xkb_state_get_keymap(modifiers)!=kb->m_xkbKeymap) {
            // Another display's virtual keyboard can replace the seat map
            // without a focus change. Rebuild only this channel's XKB state;
            // never re-send a press to the client or import another seat's keys.
            auto* next=xkb_state_new(kb->m_xkbKeymap);
            if (!next) return false;
            if (modifiers) {
                for (unsigned i=4; i<state.held.size(); ++i)
                    if (state.held[i]) xkb_state_update_key(next,keyCode(i)+8,XKB_KEY_DOWN);
                xkb_state_unref(modifiers);
            }
            modifiers=next;
        }
        keyTarget=focus;
        return true;
    }
    void key(int code, bool down) {
        auto seat=g_pSeatManager->m_state.keyboardFocusResource.lock();
        auto kb=g_pSeatManager->m_keyboard.lock();
        if (!seat || !kb || !modifiers || !keyTarget || keyTarget!=g_pSeatManager->m_state.keyboardFocus ||
            g_pSessionLockManager->isSessionLocked()) return;
        xkb_state_update_key(modifiers,code+8,down ? XKB_KEY_DOWN : XKB_KEY_UP);
        const auto physical=kb->m_modifiersState;
        const auto depressed=xkb_state_serialize_mods(modifiers,XKB_STATE_MODS_DEPRESSED);
        // Send to focused resources only. No virtual seat keyboard, global
        // shortcuts, layout changes, or synthetic keys in the next enter.
        for (auto& weak:seat->m_keyboards) if (auto k=weak.lock()) {
            k->sendKey(now(),code,down ? WL_KEYBOARD_KEY_STATE_PRESSED : WL_KEYBOARD_KEY_STATE_RELEASED);
            k->sendMods(physical.depressed|depressed,physical.latched,physical.locked,physical.group);
        }
    }
    bool point(unsigned x, unsigned y, bool click) {
        auto m=monitor.lock();
        if (g_pInputManager->pointerConstraints().nativeActive() || !g_pSeatManager->m_mouse) return false;
        const Vector2D pos=m->m_position+Vector2D{(m->m_size.x-1)*x/65535.,(m->m_size.y-1)*y/65535.};
        auto hit=Desktop::viewState()->hitTest();
        auto w=hit.windowAt(pos,0);
        if (!belongs(w)) return false;
        Vector2D local;
        auto surface=hit.windowSurfaceAt(pos,w,local);
        if (!surface) return false;
        Pointer::mgr()->warpTo(pos);
        if (click) g_pInputManager->refocus();
        else g_pInputManager->simulateMouseMovement();
        if (!authorized() || !belongs(w) || g_pSeatManager->m_state.pointerFocus.lock()!=surface) return false;
        // After FALLBACK hands its windows to a new headless output, a
        // pointer refocus can leave the seat without a focused window.
        // Only a click on the verified client may acquire keyboard focus.
        if (click && Desktop::focusState()->window()!=w) {
            Desktop::focusState()->fullWindowFocus(w,Desktop::FOCUS_REASON_CLICK_DOWN,surface);
            if (!authorized() || !belongs(w) || g_pSeatManager->m_state.pointerFocus.lock()!=surface) return false;
        }
        pointerTarget=surface;
        return true;
    }
    void button(int code, bool down) {
        if (!buttons.change(code,down)) return;
        if (!pointerTarget || pointerTarget!=g_pSeatManager->m_state.pointerFocus || g_pSessionLockManager->isSessionLocked()) return;
        // Like keys, keep synthetic holds off the shared seat's pressed
        // list. A leave already cancels them for the departing client.
        if (auto seat=g_pSeatManager->m_state.pointerFocusResource.lock())
            for (auto& weak:seat->m_pointers) if (auto p=weak.lock()) {
                p->sendButton(now(),code,down ? WL_POINTER_BUTTON_STATE_PRESSED : WL_POINTER_BUTTON_STATE_RELEASED);
                p->sendFrame();
            }
    }
    void wheel(bool horizontal, int steps) {
        g_pSeatManager->sendPointerAxis(now(),horizontal ? WL_POINTER_AXIS_HORIZONTAL_SCROLL : WL_POINTER_AXIS_VERTICAL_SCROLL,
            steps*10.,steps,steps*120,WL_POINTER_AXIS_SOURCE_WHEEL,WL_POINTER_AXIS_RELATIVE_DIRECTION_IDENTICAL);
        g_pSeatManager->sendPointerFrame();
    }
};
}
