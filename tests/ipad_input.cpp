#include "ipad_input_state.hpp"
#include <cassert>
#include <vector>

struct Window {
    const int* m_monitor;
    const int* m_workspace;
    bool mapped() const { return true; }
    bool isHidden() const { return false; }
};

struct Target {
    bool unlocked=true, assigned=true, focused=true;
    int ipad=1, android=2, workspace=3, replacement=3;
    Window window{&ipad,&workspace};
    std::vector<int> events;
    bool canFocus=false;
    bool authorized(bool click) { return unlocked && assigned && (focused || (click && canFocus)); }
    bool keyboard() { return sf::input::belongs(&window,&ipad,&workspace); }
    bool point(unsigned, unsigned, bool click) {
        if (!sf::input::belongs(&window,&ipad,&workspace)) return false;
        if (click) focused=true;
        return focused;
    }
    void key(int code, bool down) { events.push_back(down ? code : -code); }
    void button(int code, bool down) { key(code,down); }
    void wheel(bool horizontal, int steps) { events.push_back((horizontal ? 2000 : 1000)+steps); }
};

int main() {
    sf::input::State state(sf::input::keyboard | sf::input::trackpad);
    Target target;
    auto send=[&](uint8_t action, int value=0) {
        const uint8_t msg[]={action,0,0,0,0,uint8_t(value>>8),uint8_t(value)};
        state.accept(target,msg);
    };
    // Neither a grant without opt-in nor an out-of-policy selection arms input.
    for (int mask: {0,2,3,6,7}) {
        send(19,mask); send(17,224); send(8); send(10,-2);
        assert(target.events.empty());
    }
    send(19,5);
    send(17,224); send(17,229); send(17,4); send(17,4);
    send(8); send(8); send(10,-2); send(3,3); send(19); send(18,4); send(9);
    assert((target.events==std::vector<int>{KEY_LEFTCTRL,KEY_RIGHTSHIFT,KEY_A,BTN_RIGHT,1998,1003,
                                          -BTN_RIGHT,-KEY_A,-KEY_LEFTCTRL,-KEY_RIGHTSHIFT}));
    target.events.clear();
    send(17,227); send(1); // disarmed by the previous release
    assert(target.events.empty());
    send(19,5);
    send(17,227); send(1); send(4); send(18,227);
    assert((target.events==std::vector<int>{KEY_LEFTMETA,BTN_LEFT,-BTN_LEFT,-KEY_LEFTMETA}));
    target.events.clear();
    for (bool* gate:{&target.assigned,&target.unlocked,&target.focused}) {
        *gate=false;
        send(17,5); send(1); send(8); send(3,1); send(10,-1);
        *gate=true;
        send(18,5); send(2); send(9);
    }
    send(17,65535); send(17,102); send(17,0);
    assert(target.events.empty());
    // Focus or authorization loss during a chord unwinds once. A late
    // up after reacquiring focus cannot release another output's state.
    for (bool* gate:{&target.assigned,&target.unlocked,&target.focused}) {
        send(17,225); send(1);
        *gate=false;
        send(17,4); send(3,1); send(1);
        *gate=true;
        send(18,225); send(2);
        assert((target.events==std::vector<int>{KEY_LEFTSHIFT,BTN_LEFT,-BTN_LEFT,-KEY_LEFTSHIFT}));
        target.events.clear();
    }
    target.focused=false;
    target.canFocus=true;
    send(0); send(3,1); send(17,4); send(2);
    assert(!target.focused && target.events.empty());
    target.window.m_monitor=&target.android;
    send(1);
    assert(!target.focused && target.events.empty());
    target.window.m_monitor=&target.ipad;
    send(1); send(2); send(17,4); send(18,4);
    assert(target.focused && (target.events==std::vector<int>{BTN_LEFT,-BTN_LEFT,KEY_A,-KEY_A}));
    target.events.clear();
    sf::input::ButtonHolds buttons;
    assert(buttons.change(BTN_LEFT,true));
    assert(buttons.change(BTN_RIGHT,true));
    assert(!buttons.change(BTN_LEFT,true));
    assert(!buttons.change(BTN_LEFT,false));
    assert(buttons.change(BTN_RIGHT,false));
    assert(buttons.change(BTN_LEFT,false));
    // A hit on a foreign window never receives a button or wheel step.
    send(1); target.window.m_monitor=&target.android; send(0); send(8); send(10,-1); send(17,4);
    target.window.m_monitor=&target.ipad;
    target.window.m_workspace=&target.replacement; send(17,5); send(1);
    target.window.m_workspace=&target.workspace; send(2);
    assert((target.events==std::vector<int>{BTN_LEFT,-BTN_LEFT}));
    target.events.clear();
    send(19,1); send(1); send(3,1); send(17,4);
    send(19,4); send(17,225); send(8); send(19);
    assert((target.events==std::vector<int>{KEY_A,-KEY_A,BTN_RIGHT,-BTN_RIGHT}));
    target.events.clear();
    send(19,5);
    send(17,230); send(17,80); send(8);
    state.reset(target); // EOF
    state.reset(target);
    assert((target.events==std::vector<int>{KEY_RIGHTALT,KEY_LEFT,BTN_RIGHT,-BTN_RIGHT,-KEY_LEFT,-KEY_RIGHTALT}));
}
