// Compile with MacAccessibility.m. No user window enumeration, posting or capture.
#import <AppKit/AppKit.h>
#import "MacWindow.m"
#include <assert.h>

static void identities(void) {
    WindowIdentity selected = {1, 2, 3};
    NSString *key = token(selected);
    assert([key isEqualToString:@"00000001000000020000000000000003"]);
    assert(windowOnly(SCShareableContentStyleWindow, selected, selected));
    assert(!windowOnly(SCShareableContentStyleDisplay, selected, selected));
    assert(!windowOnly(SCShareableContentStyleApplication, selected, selected));
    assert(!windowOnly(SCShareableContentStyleNone, selected, selected));
    WindowIdentity changed[] = {
        {1, 2, 4}, // Same PID and window number, new owner generation.
        {2, 2, 3}, // Another window of the same process.
        {1, 3, 3}, // Reassigned number, even with the same birth timestamp.
        {1, 2, 0}, // Owner lookup failed.
    };
    for (size_t i = 0; i < sizeof changed / sizeof changed[0]; ++i) {
        assert(![key isEqual:token(changed[i])]);
        assert(!sameWindow(selected, changed[i]));
        assert(!windowOnly(SCShareableContentStyleWindow, selected, changed[i]));
    }
    CGRect frame = CGRectMake(-4, 2, 500, 300);
    NSMutableDictionary *row = [@{
        (__bridge NSString *)kCGWindowNumber: @1,
        (__bridge NSString *)kCGWindowOwnerPID: @2,
        (__bridge NSString *)kCGWindowLayer: @0,
        (__bridge NSString *)kCGWindowAlpha: @1,
        (__bridge NSString *)kCGWindowIsOnscreen: @YES,
        (__bridge NSString *)kCGWindowSharingState: @(kCGWindowSharingReadOnly),
        (__bridge NSString *)kCGWindowBounds: CFBridgingRelease(CGRectCreateDictionaryRepresentation(frame))
    } mutableCopy];
    assert(CGRectEqualToRect(checkedBounds(row, 1, 2), frame));
    // A still-matching WindowServer row cannot override a change during AX lookup.
    assert(CGRectEqualToRect(currentBounds(selected, selected, @[row]), frame));
    for (size_t i = 0; i < sizeof changed / sizeof changed[0]; ++i)
        assert(CGRectIsNull(currentBounds(selected, changed[i], @[row])));
    assert(CGRectIsNull(currentBounds(selected, selected, @[])));
    assert(CGRectIsNull(currentBounds(selected, selected, @[row, row])));
    assert(CGRectIsNull(checkedBounds(row, 1, 3)));
    assert(CGRectIsNull(checkedBounds(row, 2, 2)));
    assert(CGRectIsNull(checkedBounds(nil, 1, 2)));
    row[(__bridge NSString *)kCGWindowNumber] = @0x100000001ULL;
    assert(CGRectIsNull(checkedBounds(row, 1, 2)));
    row[(__bridge NSString *)kCGWindowNumber] = @1;
    row[(__bridge NSString *)kCGWindowOwnerPID] = @0x100000002ULL;
    assert(CGRectIsNull(checkedBounds(row, 1, 2)));
    row[(__bridge NSString *)kCGWindowOwnerPID] = @2;
    row[(__bridge NSString *)kCGWindowIsOnscreen] = @NO;
    assert(CGRectIsNull(checkedBounds(row, 1, 2)));
    row[(__bridge NSString *)kCGWindowIsOnscreen] = @YES;
    row[(__bridge NSString *)kCGWindowSharingState] = @(kCGWindowSharingNone);
    assert(CGRectIsNull(checkedBounds(row, 1, 2)));
}

static void picker(void) {
    NSMutableData *data = [NSMutableData dataWithBytes:"[" length:1];
    NSString *key = token((WindowIdentity){1, 2, 3});
    assert(!appendRow(data, key, @"\r\n", @"skip"));
    assert(appendRow(data, key, @"a\tb", @"\nTitle\001bar\r"));
    NSString *longText = [@"" stringByPaddingToLength:700 withString:@"漢" startingAtIndex:0];
    for (unsigned i = 0; i < 128; ++i) appendRow(data, token((WindowIdentity){i + 2, 2, 3}), longText, longText);
    [data appendBytes:"]\n" length:2];
    assert(data.length <= 65536);
    NSArray *rows = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    assert([rows[0][@"app"] isEqual:@"a b"] && [rows[0][@"title"] isEqual:@"Title bar"]);
    assert([rows[1][@"app"] length] == 160 && [rows[1][@"title"] length] == 512);
    assert([[SFMacWindow list:@[]] isEqual:[@"[]\n" dataUsingEncoding:NSUTF8StringEncoding]]);
    assert(![SFMacWindow select:key from:@[]]);
}

static void hiddenWindows(void) {
    // Real WindowServer identities without ordering, activating or displaying anything.
    NSApplication *app = NSApplication.sharedApplication;
    if (app.activationPolicy != NSApplicationActivationPolicyProhibited)
        [app setActivationPolicy:NSApplicationActivationPolicyProhibited];
    if (app.activationPolicy != NSApplicationActivationPolicyProhibited || app.active) {
        fprintf(stderr, "No non-activating WindowServer session available\n");
        exit(77);
    }
    NSWindow *windows[2];
    for (int i = 0; i < 2; ++i) {
        NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, 320, 240)
            styleMask:NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:NO];
        window.releasedWhenClosed = NO;
        window.title = @"Same title";
        assert(!window.visible && window.windowNumber > 0);
        windows[i] = window;
    }
    CGWindowID first = (CGWindowID)windows[0].windowNumber;
    CGWindowID second = (CGWindowID)windows[1].windowNumber;
    assert(first != second);
    NSArray *rows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, first));
    // A never-ordered window can be absent from the WindowServer list entirely.
    assert(CGRectIsNull(checkedBounds(rows.firstObject, first, getpid())));
    [windows[0] close];
    windows[0] = nil;
    rows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, first));
    assert(CGRectIsNull(checkedBounds(rows.firstObject, first, getpid())));
    assert(windows[1].windowNumber == second);
    [windows[1] close];
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        identities();
        picker();
        if (argc == 2 && !strcmp(argv[1], "--hidden")) hiddenWindows();
    }
    return 0;
}
