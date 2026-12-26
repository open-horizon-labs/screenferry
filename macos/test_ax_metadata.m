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
