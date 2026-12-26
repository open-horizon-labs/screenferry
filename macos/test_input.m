#import "MacInput.h"
#import <Carbon/Carbon.h>
#import <IOKit/hidsystem/ev_keymap.h>
#include <assert.h>

static BOOL record(SFMacInput *input, uint8_t action, uint16_t x, uint16_t y, int16_t steps) {
    uint16_t value = (uint16_t)steps;
    uint8_t bytes[] = { action, x >> 8, x, y >> 8, y, value >> 8, value };
    return [input consume:bytes];
}

static CGEventRef eventAt(CFArrayRef events, CFIndex index, CGEventType type) {
    assert(index < CFArrayGetCount(events));
    CGEventRef event = (CGEventRef)CFArrayGetValueAtIndex(events, index);
    assert(CGEventGetType(event) == type);
    return event;
}

static void keyboard(SFMacInput *input, CFMutableArrayRef events) {
    assert(record(input, 17, 65535, 0, 0)); // Never wrap to a mapped key.
    assert(record(input, 18, 30, 0, 0));
    assert(record(input, 17, 42, 0, 0));
    assert(record(input, 17, 54, 0, 0));
    assert(record(input, 18, 42, 0, 0));
    CGEventFlags shift = kCGEventFlagMaskShift | NX_DEVICERSHIFTKEYMASK;
    assert(CGEventGetFlags(eventAt(events, 2, kCGEventFlagsChanged)) == shift);
    assert(record(input, 17, 125, 0, 0));
    assert(record(input, 17, 30, 0, 0));
    assert(record(input, 17, 30, 0, 0));
    CGEventRef a = eventAt(events, 4, kCGEventKeyDown);
    assert(CGEventGetIntegerValueField(a, kCGKeyboardEventKeycode) == kVK_ANSI_A);
    assert(CGEventGetFlags(a) == (shift | kCGEventFlagMaskCommand | NX_DEVICELCMDKEYMASK));
    assert(record(input, 4, 0, 0, 0));
    assert(CGEventGetFlags(eventAt(events, 5, kCGEventKeyUp)) == CGEventGetFlags(a));
    assert(CGEventGetFlags(eventAt(events, 6, kCGEventFlagsChanged)) == shift);
    assert(CGEventGetFlags(eventAt(events, 7, kCGEventFlagsChanged)) == 0);
    assert(record(input, 18, 30, 0, 0));
    [input releaseAll];
    assert(CFArrayGetCount(events) == 8);
    CFArrayRemoveAllValues(events);

    // Flags specific to one key should not leak to the next key or pointer.
    assert(record(input, 17, 58, 0, 0));
    assert(record(input, 18, 58, 0, 0));
    assert(record(input, 17, 96, 0, 0));
    CGEventRef keypad = eventAt(events, 1, kCGEventKeyDown);
    assert(CGEventGetIntegerValueField(keypad, kCGKeyboardEventKeycode) == kVK_ANSI_KeypadEnter);
    assert(CGEventGetFlags(keypad) == (kCGEventFlagMaskAlphaShift | kCGEventFlagMaskNumericPad));
    assert(record(input, 17, 99, 0, 0)); // Print Screen aliases F13.
    assert(record(input, 17, 183, 0, 0));
    assert(record(input, 18, 99, 0, 0));
    assert(CGEventGetFlags(eventAt(events, 2, kCGEventKeyDown)) ==
           (kCGEventFlagMaskAlphaShift | kCGEventFlagMaskSecondaryFn));
    assert(CFArrayGetCount(events) == 3);
    [input releaseAll];
    assert(CGEventGetIntegerValueField(eventAt(events, 3, kCGEventKeyUp), kCGKeyboardEventKeycode) == kVK_F13);
    assert(CGEventGetFlags(eventAt(events, 5, kCGEventFlagsChanged)) == 0);
    CFArrayRemoveAllValues(events);
}

static void pointer(SFMacInput *input, CFMutableArrayRef events) {
    assert(record(input, 17, 97, 0, 0));
    assert(record(input, 17, 56, 0, 0));
    assert(record(input, 1, 0, 0, 0));
    assert(record(input, 1, 0, 0, 0));
    CGEventRef down = eventAt(events, 2, kCGEventLeftMouseDown);
    assert(CGPointEqualToPoint(CGEventGetLocation(down), CGPointMake(-800, 40)));
    assert(CGEventGetIntegerValueField(down, kCGMouseEventClickState) == 1);
    assert(CGEventGetFlags(down) == (kCGEventFlagMaskControl | NX_DEVICERCTLKEYMASK |
                                     kCGEventFlagMaskAlternate | NX_DEVICELALTKEYMASK));
    assert(record(input, 0, 65535, 65535, 0));
    CGEventRef drag = eventAt(events, 3, kCGEventLeftMouseDragged);
    assert(CGPointEqualToPoint(CGEventGetLocation(drag), CGPointMake(-1, 639)));
    assert(CGEventGetIntegerValueField(drag, kCGMouseEventDeltaX) == 799);
    assert(CGEventGetIntegerValueField(drag, kCGMouseEventDeltaY) == 599);
    assert(record(input, 2, 65535, 65535, 0));
    assert(record(input, 8, 0, 1, 0));
    assert(record(input, 19, 0, 1, 0));
    assert(record(input, 0, 0, 65535, 0));
    eventAt(events, 7, kCGEventRightMouseDragged);
    assert(record(input, 9, 0, 65535, 0));
    assert(record(input, 0, 32768, 32768, 0));
    CGEventRef middle = eventAt(events, 9, kCGEventOtherMouseDragged);
    assert(CGEventGetIntegerValueField(middle, kCGMouseEventButtonNumber) == kCGMouseButtonCenter);
    [input releaseAll];
    CGEventRef up = eventAt(events, 10, kCGEventOtherMouseUp);
    assert(CGPointEqualToPoint(CGEventGetLocation(up), CGPointMake(-400, 340)));
    assert(CGEventGetFlags(up) == CGEventGetFlags(down));
    assert(CGEventGetFlags(eventAt(events, 12, kCGEventFlagsChanged)) == 0);
    assert(record(input, 20, 0, 0, 0));
    assert(record(input, 0, 0, 0, 0));
    assert(CGEventGetFlags(eventAt(events, 13, kCGEventMouseMoved)) == 0);
    CFArrayRemoveAllValues(events);
}

static void scrollAndControl(SFMacInput *input, CFMutableArrayRef events) {
    assert(record(input, 5, 1280, 800, 2));
    assert(record(input, 6, 60, 1000, 0));
    assert(record(input, 7, 0, 0, 1));
    assert(record(input, 10, 0, 0, 0));
    assert(record(input, 3, 65535, 0, -2));
    assert(record(input, 10, 0, 65535, 3));
    CGEventRef vertical = eventAt(events, 0, kCGEventScrollWheel);
    CGEventRef horizontal = eventAt(events, 1, kCGEventScrollWheel);
    assert(CGEventGetIntegerValueField(vertical, kCGScrollWheelEventDeltaAxis1) == 2);
    assert(CGEventGetIntegerValueField(vertical, kCGScrollWheelEventDeltaAxis2) == 0);
    assert(CGEventGetIntegerValueField(horizontal, kCGScrollWheelEventDeltaAxis1) == 0);
    assert(CGEventGetIntegerValueField(horizontal, kCGScrollWheelEventDeltaAxis2) == -3);
    assert(CGPointEqualToPoint(CGEventGetLocation(horizontal), CGPointMake(-800, 639)));
    assert(!record(input, 17, 0, 0, 4)); // Untranslated iPad keyboard usage.
    assert(!record(input, 19, 0, 0, 5)); // Untranslated role selection, not a click.
    assert(!record(input, 11, 0, 0, 7)); // Reject payloads instead of reading them as input.
    assert(!record(input, 5, 0, 0, 0));
    assert(CFArrayGetCount(events) == 2);
}

static void windowInput(SFMacInput *input, CFMutableArrayRef events) {
    const uint8_t key[] = {17, 0, 30, 0, 0, 0, 0};
    const uint8_t click[] = {1, 255, 255, 255, 255, 0, 0};
    const uint8_t move[] = {0, 255, 255, 255, 255, 0, 0};
    const uint8_t release[] = {4, 0, 0, 0, 0, 0, 0};
    const uint8_t other[] = {19, 0, 0, 0, 0, 0, 0};
    CGRect bounds = CGRectMake(5, 20, 400, 300);
    for (unsigned mask = 0; mask < 4; ++mask) {
        CFArrayRemoveAllValues(events);
        assert([input consume:key windowBounds:bounds mask:mask]);
        assert([input consume:click windowBounds:bounds mask:mask]);
        assert([input consume:move windowBounds:CGRectMake(-300, 10, 800, 500) mask:mask]);
        assert([input consume:release windowBounds:bounds mask:mask]);
        assert(![input consume:other windowBounds:bounds mask:mask]);
        CFIndex i = 0;
        if (mask & 1) eventAt(events, i++, kCGEventKeyDown);
        if (mask & 2) {
            CGEventRef down = eventAt(events, i++, kCGEventLeftMouseDown);
            assert(CGPointEqualToPoint(CGEventGetLocation(down), CGPointMake(404, 319)));
            CGEventRef drag = eventAt(events, i++, kCGEventLeftMouseDragged);
            assert(CGPointEqualToPoint(CGEventGetLocation(drag), CGPointMake(499, 509)));
            eventAt(events, i++, kCGEventLeftMouseUp);
        }
        if (mask & 1) eventAt(events, i++, kCGEventKeyUp);
        assert(CFArrayGetCount(events) == i);
    }
    assert(![input consume:click windowBounds:CGRectNull mask:2]);
}

int main(void) {
    @autoreleasepool {
        CFMutableArrayRef events = CFArrayCreateMutable(NULL, 0, &kCFTypeArrayCallBacks);
        SFMacInput *input = [[SFMacInput alloc] initWithBounds:CGRectMake(-800, 40, 800, 600)
            post:^(CGEventRef event) { CFArrayAppendValue(events, event); }];
        keyboard(input, events);
        pointer(input, events);
        scrollAndControl(input, events);
        windowInput(input, events);
        CFRelease(events);
    }
    return 0;
}
