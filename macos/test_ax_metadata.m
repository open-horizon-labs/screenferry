// Compile standalone: exercise private AX decoding with native values only.
#import "MacAccessibility.m"
#include <assert.h>

static void eventTargets(void) {
    NSObject *selected = [NSObject new], *sibling = [NSObject new], *field = [NSObject new];
    NSMutableArray *m = [NSMutableArray array];
    for (int i = 0; i < Count; ++i) [m addObject:NSNull.null];
    m[Role] = NSAccessibilityWindowRole;
    assert(eventTargetMatches(selected, selected, m));
    m[Window] = selected;
    // Another window cannot claim the selected one as its container.
    assert(!eventTargetMatches(selected, sibling, m));
    m[Role] = NSAccessibilityTextFieldRole;
    assert(!eventTargetMatches(selected, selected, m));
    assert(eventTargetMatches(selected, field, m));
    m[Window] = sibling;
    assert(!eventTargetMatches(selected, field, m));
    m[Window] = NSNull.null;
    assert(!eventTargetMatches(selected, field, m));
    m[Window] = selected;
    m[Protected] = @YES;
    assert(!eventTargetMatches(selected, field, m));
    assert(!eventTargetMatches(selected, field, nil));
}

static void screenshotClicks(void) {
    SFAXSnapshot *shot = [SFAXSnapshot new];
    shot.identifier = @"latest";
    shot.windowID = @"selected";
    shot.owner = (WindowIdentity){42, 81, 7};
    shot.bounds = CGRectMake(-2000, -20, 3200, 901);
    shot.pixels = CGSizeMake(1600, 451);
    NSMutableDictionary *request = [@{@"op": @"click", @"window_id": @"selected",
                                     @"screenshot_id": @"latest", @"x": @0, @"y": @0} mutableCopy];
    CGPoint p;
    assert(clickPoint(shot, request, &p) && p.x == -1999 && p.y > -20 && p.y < -19);
    request[@"x"] = @1599;
    request[@"y"] = @450;
    assert(clickPoint(shot, request, &p) && p.x == 1199 && p.y > 880 && p.y < 881);
    for (id bad in @[@YES, @(-1), @1600, @1.0, @0xffffffffffffffffULL, @"1", NSNull.null]) {
        request[@"x"] = bad;
        assert(!clickPoint(shot, request, &p));
    }
    request[@"x"] = @1599;
    request[@"y"] = @451;
    assert(!clickPoint(shot, request, &p));
    request[@"y"] = @450;
    request[@"window_id"] = @"sibling";
    assert(!clickPoint(shot, request, &p));
    request[@"window_id"] = shot.windowID;
    request[@"screenshot_id"] = @"older";
    assert(!clickPoint(shot, request, &p));

    NSDictionary *row = @{
        (__bridge NSString *)kCGWindowNumber: @42, (__bridge NSString *)kCGWindowOwnerPID: @81,
        (__bridge NSString *)kCGWindowLayer: @0, (__bridge NSString *)kCGWindowAlpha: @1,
        (__bridge NSString *)kCGWindowIsOnscreen: @YES,
        (__bridge NSString *)kCGWindowSharingState: @(kCGWindowSharingReadOnly),
        (__bridge NSString *)kCGWindowBounds: CFBridgingRelease(CGRectCreateDictionaryRepresentation(shot.bounds))
    };
    NSMutableDictionary *overlay = [row mutableCopy];
    overlay[(__bridge NSString *)kCGWindowNumber] = @43;
    assert(visibleAtPoint(shot, p, @[row, overlay]));
    assert(!visibleAtPoint(shot, p, @[overlay, row]));
    assert(!visibleAtPoint(shot, p, @[]));
    shot.bounds = CGRectOffset(shot.bounds, 1, 0);
    assert(!visibleAtPoint(shot, p, @[row]));

    // No live handles, so neither rejection can consult AX or post events.
    SFAXSession *session = [SFAXSession new];
    session.snapshot = shot;
    assert([session request:request][@"error"] && !session.snapshot);
    session.snapshot = shot;
    assert([session request:@{@"op": @"screenshot"}][@"error"] && !session.snapshot);
}

static id attributeError(AXError error) {
    return CFBridgingRelease(AXValueCreate(kAXValueTypeAXError, &error));
}

static id selectedRange(CFIndex start, CFIndex length) {
    CFRange range = CFRangeMake(start, length);
    return CFBridgingRelease(AXValueCreate(kAXValueTypeCFRange, &range));
}

int main(void) {
    @autoreleasepool {
        eventTargets();
        screenshotClicks();
        NSMutableArray *m = [NSMutableArray array];
        for (int i = 0; i < Count; i++) [m addObject:NSNull.null];
        m[Role] = NSAccessibilityTextAreaRole;
        assert(enabled(m) && !protectedNode(m));
        m[Enabled] = attributeError(kAXErrorAttributeUnsupported);
        assert(enabled(m));
        m[Enabled] = attributeError(kAXErrorNoValue);
        assert(enabled(m));
        m[Enabled] = attributeError(kAXErrorCannotComplete);
        assert(!enabled(m));
        m[Enabled] = @NO;
        assert(!enabled(m));
        m[Enabled] = @YES;
        assert(enabled(m));
        m[Subrole] = NSAccessibilitySecureTextFieldSubrole;
        assert(protectedNode(m));
        m[Subrole] = attributeError(kAXErrorInvalidUIElement);
        assert(protectedNode(m));

        m[Subrole] = NSAccessibilityCloseButtonSubrole;
        assert(!nameOf(m).length);
        m[Role] = NSAccessibilityButtonRole;
        assert([nameOf(m) isEqual:@"Close"]);
        m[Subrole] = NSAccessibilityMinimizeButtonSubrole;
        assert([nameOf(m) isEqual:@"Minimize"]);
        m[Subrole] = NSAccessibilityZoomButtonSubrole;
        assert([nameOf(m) isEqual:@"Zoom"]);
        m[Title] = @"Custom title";
        assert([nameOf(m) isEqual:@"Custom title"]);

        assert(wholeSelection(selectedRange(0, 0), 0));
        assert(wholeSelection(selectedRange(0, 600), 600));
        assert(!wholeSelection(selectedRange(0, 512), 600));
        assert(!wholeSelection(selectedRange(1, 599), 600));
        assert(!wholeSelection(attributeError(kAXErrorNoValue), 0));
        assert(!wholeSelection(nil, 0));

        assert([actionResult(kAXErrorSuccess, NO)[@"ok"] boolValue]);
        assert([actionResult(kAXErrorCannotComplete, YES)[@"ok"] boolValue]);
        assert([actionResult(kAXErrorCannotComplete, NO)[@"error"] containsString:@"outcome unknown"]);
        assert([actionResult(kAXErrorActionUnsupported, YES)[@"error"] containsString:@"rejected"]);
    }
    return 0;
}
