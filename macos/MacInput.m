#import "MacInput.h"
#import <Carbon/Carbon.h> // HIToolbox virtual key constants only
#import <IOKit/hidsystem/ev_keymap.h>

// Physical positions from host/receiver_input.hpp. The guest's layout supplies
// the characters. A valid bit distinguishes kVK_ANSI_A (zero) from a hole.
typedef struct {
    BOOL valid;
    CGKeyCode code;
    CGEventFlags flags;
} Key;

#define KEY(n, name, flags) [n] = { YES, kVK_##name, flags }
#define K(n, name) KEY(n, name, 0)
#define A(n, name) K(n, ANSI_##name)
#define PAD(n, name) KEY(n, ANSI_Keypad##name, kCGEventFlagMaskNumericPad)
#define FN(n, name) KEY(n, name, kCGEventFlagMaskSecondaryFn)
#define ARROW(n, name) KEY(n, name##Arrow, kCGEventFlagMaskSecondaryFn | kCGEventFlagMaskNumericPad)
#define MOD(n, name, flag, side) KEY(n, name, kCGEventFlagMask##flag | NX_DEVICE##side##KEYMASK)
static const Key keys[] = {
    K(1, Escape), A(2, 1), A(3, 2), A(4, 3), A(5, 4), A(6, 5), A(7, 6),
    A(8, 7), A(9, 8), A(10, 9), A(11, 0), A(12, Minus), A(13, Equal),
    K(14, Delete), K(15, Tab), A(16, Q), A(17, W), A(18, E), A(19, R),
    A(20, T), A(21, Y), A(22, U), A(23, I), A(24, O), A(25, P),
    A(26, LeftBracket), A(27, RightBracket), K(28, Return), MOD(29, Control, Control, LCTL),
    A(30, A), A(31, S), A(32, D), A(33, F), A(34, G), A(35, H), A(36, J),
    A(37, K), A(38, L), A(39, Semicolon), A(40, Quote), A(41, Grave),
    MOD(42, Shift, Shift, LSHIFT), A(43, Backslash), A(44, Z), A(45, X),
    A(46, C), A(47, V), A(48, B), A(49, N), A(50, M), A(51, Comma),
    A(52, Period), A(53, Slash), MOD(54, RightShift, Shift, RSHIFT), PAD(55, Multiply),
    MOD(56, Option, Alternate, LALT), K(57, Space), K(58, CapsLock),
    FN(59, F1), FN(60, F2), FN(61, F3), FN(62, F4), FN(63, F5), FN(64, F6),
    FN(65, F7), FN(66, F8), FN(67, F9), FN(68, F10), PAD(69, Clear), FN(70, F14),
    PAD(71, 7), PAD(72, 8), PAD(73, 9), PAD(74, Minus), PAD(75, 4), PAD(76, 5),
    PAD(77, 6), PAD(78, Plus), PAD(79, 1), PAD(80, 2), PAD(81, 3), PAD(82, 0),
    PAD(83, Decimal), K(86, ISO_Section), FN(87, F11), FN(88, F12), PAD(96, Enter),
    MOD(97, RightControl, Control, RCTL), PAD(98, Divide), FN(99, F13),
    MOD(100, RightOption, Alternate, RALT), FN(102, Home), ARROW(103, Up),
    FN(104, PageUp), ARROW(105, Left), ARROW(106, Right), FN(107, End),
    ARROW(108, Down), FN(109, PageDown), KEY(110, Help, kCGEventFlagMaskHelp),
    FN(111, ForwardDelete), PAD(117, Equals), FN(119, F15),
    KEY(121, JIS_KeypadComma, kCGEventFlagMaskNumericPad),
    MOD(125, Command, Command, LCMD), MOD(126, RightCommand, Command, RCMD),
    K(127, ContextualMenu), K(139, ContextualMenu),
    FN(183, F13), FN(184, F14), FN(185, F15), FN(186, F16),
    FN(187, F17), FN(188, F18), FN(189, F19), FN(190, F20),
};
#undef MOD
#undef ARROW
#undef FN
#undef PAD
#undef A
#undef K
#undef KEY

static const CGEventFlags modifiers = kCGEventFlagMaskShift | kCGEventFlagMaskControl |
                                      kCGEventFlagMaskAlternate | kCGEventFlagMaskCommand;
static const struct {
    CGEventType down, up, drag;
} buttons[] = {
    [kCGMouseButtonLeft] = { kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGEventLeftMouseDragged },
    [kCGMouseButtonRight] = { kCGEventRightMouseDown, kCGEventRightMouseUp, kCGEventRightMouseDragged },
    [kCGMouseButtonCenter] = { kCGEventOtherMouseDown, kCGEventOtherMouseUp, kCGEventOtherMouseDragged },
};

static uint16_t word(const uint8_t *p) {
    return (p[0] << 8) | p[1];
}

@implementation SFMacInput {
    CGRect _bounds;
    void (^_post)(CGEventRef);
    uint8_t _held[sizeof keys / sizeof keys[0]];
    size_t _count;
    CGEventFlags _flags;
    CGPoint _point;
    BOOL _positioned;
    unsigned _pressed;
    struct {
        CGEventTimestamp time;
        CGPoint point;
        unsigned count;
    } _clicks[3];
}

- (instancetype)initWithBounds:(CGRect)bounds post:(void (^)(CGEventRef))post {
    if ((self = [super init])) {
        _bounds = bounds;
        _post = [post copy];
    }
    return self;
}

- (void)emit:(CGEventRef)event flags:(CGEventFlags)flags {
    CGEventSetFlags(event, flags);
    _post(event);
    CFRelease(event);
}

- (BOOL)key:(unsigned)number down:(BOOL)down {
    if (number >= sizeof keys / sizeof keys[0] || !keys[number].valid) return YES;
    Key key = keys[number];
    size_t index = _count;
    BOOL alias = NO;
    CGEventFlags remaining = _flags & kCGEventFlagMaskAlphaShift;
    for (size_t i = 0; i < _count; ++i) {
        if (_held[i] == number) {
            index = i;
            continue;
        }
        Key other = keys[_held[i]];
        if (other.code == key.code) alias = YES; // e.g. Print Screen and F13
        if (other.flags & modifiers) remaining |= other.flags;
    }
    if ((index < _count) == down) return YES; // Duplicate down or late up.
    if (down) _held[_count++] = number;
    else {
        --_count;
        memmove(_held + index, _held + index + 1, _count - index);
    }
    if (alias) return YES;
    if (key.code == kVK_CapsLock) {
        if (!down) return YES; // Quartz reports a change only when the latch flips.
        _flags ^= kCGEventFlagMaskAlphaShift;
    } else if (key.flags & modifiers) {
        _flags = down ? remaining | key.flags : remaining;
    }
    CGEventRef event = CGEventCreateKeyboardEvent(NULL, key.code, down);
    if (!event) return NO;
    BOOL changed = (key.flags & modifiers) || key.code == kVK_CapsLock;
    if (changed) CGEventSetType(event, kCGEventFlagsChanged);
    [self emit:event flags:changed ? _flags : _flags | key.flags];
    return YES;
}

- (BOOL)button:(CGMouseButton)button down:(BOOL)down at:(CGPoint)point {
    unsigned mask = 1u << button;
    if (!!(_pressed & mask) == down) return YES;
    CGEventType type = down ? buttons[button].down : buttons[button].up;
    CGEventRef event = CGEventCreateMouseEvent(NULL, type, point, button);
    if (!event) return NO;
    _pressed ^= mask;
    if (down) {
        // The wire contains edges, not click counts. Keep rapid clicks local
        // to the same button and position, never across a focus change.
        CGEventTimestamp time = CGEventGetTimestamp(event);
        BOOL nearby = time - _clicks[button].time <= 500000000 &&
            fabs(point.x - _clicks[button].point.x) <= 4 && fabs(point.y - _clicks[button].point.y) <= 4;
        _clicks[button].count = nearby ? _clicks[button].count + 1 : 1;
        _clicks[button].time = time;
        _clicks[button].point = point;
    }
    CGEventSetIntegerValueField(event, kCGMouseEventClickState, _clicks[button].count);
    _point = point;
    _positioned = YES;
    [self emit:event flags:_flags];
    return YES;
}

- (void)releaseAll {
    for (CGMouseButton b = 0; b < 3; ++b) [self button:b down:NO at:_point];
    memset(_clicks, 0, sizeof _clicks);
    _positioned = NO;
    while (_count) [self key:_held[_count - 1] down:NO];
    if (_flags & kCGEventFlagMaskAlphaShift) {
        [self key:58 down:YES];
        [self key:58 down:NO];
    }
}

- (BOOL)consume:(const uint8_t *)record windowBounds:(CGRect)bounds mask:(unsigned)mask {
    switch (record[0]) {
        case 4: [self releaseAll]; return YES;
        case 17: case 18:
            if (!(mask & 1)) return YES;
            break;
        case 0: case 1: case 2: case 3: case 8: case 9: case 10:
            if (!(mask & 2)) return YES;
            if (CGRectIsEmpty(bounds)) return NO;
            _bounds = bounds;
            break;
        default: return NO;
    }
    return [self consume:record];
}

- (BOOL)consume:(const uint8_t *)record {
    unsigned action = record[0];
    uint16_t x = word(record + 1), y = word(record + 3);
    int steps = (int16_t)word(record + 5);
    switch (action) {
        case 4: [self releaseAll]; return YES;
        case 5: return steps == 2 || steps == 3; // Window/app hints; zero means leave.
        case 6: case 7: return YES; // iPad statistics and hover hints.
        case 17: case 18:
            return !y && !steps && [self key:x down:action == 17];
    }
    // Same inclusive endpoints as the receiver, in global display points.
    CGPoint point = CGPointMake(_bounds.origin.x + round(x * (_bounds.size.width - 1) / 65535),
                                _bounds.origin.y + round(y * (_bounds.size.height - 1) / 65535));
    CGEventRef event;
    switch (action) {
        case 0: {
            CGMouseButton b = (_pressed & 1) ? kCGMouseButtonLeft :
                              (_pressed & 2) ? kCGMouseButtonRight : kCGMouseButtonCenter;
            event = CGEventCreateMouseEvent(NULL, _pressed ? buttons[b].drag : kCGEventMouseMoved,
                                            point, _pressed ? b : kCGMouseButtonLeft);
            if (!event) return NO;
            if (_positioned) {
                CGEventSetIntegerValueField(event, kCGMouseEventDeltaX, point.x - _point.x);
                CGEventSetIntegerValueField(event, kCGMouseEventDeltaY, point.y - _point.y);
            }
            break;
        }
        case 1: case 2: return !steps && [self button:kCGMouseButtonLeft down:action == 1 at:point];
        case 8: case 9: return !steps && [self button:kCGMouseButtonRight down:action == 8 at:point];
        case 19: case 20: return !steps && [self button:kCGMouseButtonCenter down:action == 19 at:point];
        case 3: case 10:
            if (!steps) return YES;
            // Screenferry positive is down/right; Quartz positive is up/left.
            event = CGEventCreateScrollWheelEvent(NULL, kCGScrollEventUnitLine, 2,
                                                   action == 3 ? -steps : 0, action == 10 ? -steps : 0);
            if (!event) return NO;
            CGEventSetLocation(event, point);
            break;
        default: return NO;
    }
    _point = point;
    _positioned = YES;
    [self emit:event flags:_flags];
    return YES;
}
@end
