#import "MacWindow.h"
#import "MacAccessibility.h"
#import <libproc.h>
#import <unistd.h>

// CGWindowID is unique within a WindowServer session. Bind it to the owning
// process's full birth stamp, not just a reusable PID or a mutable title.
static uint64_t birth(pid_t pid) {
    struct proc_bsdinfo info;
    if (pid <= 0 || pid == getpid() ||
        proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, sizeof info) != sizeof info ||
        info.pbi_uid != getuid() || info.pbi_ruid != getuid()) return 0;
    return info.pbi_start_tvsec * 1000000ULL + info.pbi_start_tvusec;
}

typedef struct {
    CGWindowID number;
    pid_t pid;
    uint64_t started;
} WindowIdentity;

static WindowIdentity identity(SCWindow *source) {
    pid_t pid = source.owningApplication.processID;
    return (WindowIdentity){source.windowID, pid, birth(pid)};
}

static BOOL sameWindow(WindowIdentity selected, WindowIdentity current) {
    return selected.number && selected.pid > 0 && selected.started &&
           current.number == selected.number && current.pid == selected.pid && current.started == selected.started;
}

static NSString *token(WindowIdentity window) {
    return [NSString stringWithFormat:@"%08x%08x%016llx", window.number, (unsigned)window.pid, window.started];
}

static BOOL windowOnly(SCShareableContentStyle style, WindowIdentity selected, WindowIdentity current) {
    return style == SCShareableContentStyleWindow && sameWindow(selected, current);
}

static CGRect checkedBounds(NSDictionary *row, CGWindowID number, pid_t pid) {
    NSInteger sharing = [row[(__bridge NSString *)kCGWindowSharingState] integerValue];
    NSDictionary *bounds = row[(__bridge NSString *)kCGWindowBounds];
    CGRect rect;
    if ((sharing != kCGWindowSharingReadOnly && sharing != kCGWindowSharingReadWrite) ||
        ![row[(__bridge NSString *)kCGWindowNumber] isEqual:@(number)] ||
        ![row[(__bridge NSString *)kCGWindowOwnerPID] isEqual:@(pid)] ||
        ![row[(__bridge NSString *)kCGWindowLayer] isEqual:@0] ||
        ![row[(__bridge NSString *)kCGWindowIsOnscreen] boolValue] ||
        !([row[(__bridge NSString *)kCGWindowAlpha] doubleValue] > 0) ||
        !bounds || !CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)bounds, &rect) ||
        !(rect.size.width >= 2 && rect.size.height >= 2) || CGRectIsInfinite(rect)) return CGRectNull;
    return rect;
}

static CGRect currentBounds(WindowIdentity selected, WindowIdentity current, NSArray *rows) {
    if (rows.count != 1 || !sameWindow(selected, current)) return CGRectNull;
    return checkedBounds(rows.firstObject, selected.number, selected.pid);
}

static NSString *label(NSString *value, NSUInteger limit) {
    if (!value.length) return @"";
    if (value.length > limit) {
        if (CFStringIsSurrogateHighCharacter([value characterAtIndex:limit - 1])) --limit;
        value = [value substringToIndex:limit];
    }
    NSArray *parts = [value componentsSeparatedByCharactersInSet:NSCharacterSet.controlCharacterSet];
    return [[parts componentsJoinedByString:@" "] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
}

static BOOL appendRow(NSMutableData *data, NSString *key, NSString *app, NSString *title) {
    app = label(app, 160);
    if (!app.length) return NO;
    NSDictionary *row = @{@"id": key, @"app": app, @"title": label(title, 512)};
    NSData *json = [NSJSONSerialization dataWithJSONObject:row options:0 error:NULL];
    if (!json.length || data.length + json.length + 3 > 65536) return NO;
    if (data.length > 1) [data appendBytes:"," length:1];
    [data appendData:json];
    return YES;
}

@implementation SFMacWindow {
    SCWindow *_source;
    WindowIdentity _selected;
    SFAXWindow *_ax;
}

+ (instancetype)candidate:(SCWindow *)source identity:(WindowIdentity)selected {
    if (!selected.number || source.windowLayer || !source.isOnScreen || !source.isActive) return nil;
    SFMacWindow *window = [SFMacWindow new];
    window->_source = source;
    window->_selected = selected;
    window->_ax = [SFAXWindow captureWindow:selected.number owner:selected.pid];
    return CGRectIsNull(window.bounds) ? nil : window;
}

+ (NSData *)list:(NSArray<SCWindow *> *)windows {
    NSMutableData *data = [NSMutableData dataWithBytes:"[" length:1];
    NSUInteger count = 0;
    for (SCWindow *source in windows) {
        if (source.windowLayer || !source.isOnScreen || !source.isActive) continue;
        WindowIdentity selected = identity(source);
        if (!selected.started || ![self candidate:source identity:selected]) continue;
        if (appendRow(data, token(selected), source.owningApplication.applicationName,
                      source.title) && ++count == 128) break;
    }
    [data appendBytes:"]\n" length:2];
    return data;
}

+ (instancetype)select:(NSString *)identifier from:(NSArray<SCWindow *> *)windows {
    for (SCWindow *source in windows) {
        WindowIdentity selected = identity(source);
        if (selected.started && [identifier isEqualToString:token(selected)])
            return [self candidate:source identity:selected];
    }
    return nil;
}

- (SCContentFilter *)captureFilter {
    if (CGRectIsNull(self.bounds)) return nil;
    SCContentFilter *filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:_source];
    return windowOnly(filter.style, _selected, identity(_source)) ? filter : nil;
}

- (CGRect)validatedBoundsForEvent:(CGEventRef)event {
    // AX calls can block. Resolve the event target first, then verify the
    // retained window and recheck its owner after the WindowServer lookup.
    if (!sameWindow(_selected, identity(_source)) ||
        (event && ![_ax containsEventTarget:event]) ||
        ![_ax shareable:_selected.number owner:_selected.pid] ||
        (event && !self.focused)) return CGRectNull;
    NSArray *rows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, _selected.number));
    return currentBounds(_selected, identity(_source), rows);
}

- (CGRect)bounds {
    return [self validatedBoundsForEvent:NULL];
}

- (BOOL)focused {
    return _ax.focused;
}

- (void)post:(CGEventRef)event {
    CGRect bounds = [self validatedBoundsForEvent:event];
    if (CGRectIsNull(bounds)) return;
    CGEventType type = CGEventGetType(event);
    if (type != kCGEventKeyDown && type != kCGEventKeyUp && type != kCGEventFlagsChanged) {
        if (!CGRectContainsPoint(bounds, CGEventGetLocation(event))) return;
        CGEventSetIntegerValueField(event, kCGMouseEventWindowUnderMousePointer, _selected.number);
        CGEventSetIntegerValueField(event, kCGMouseEventWindowUnderMousePointerThatCanHandleThisEvent, _selected.number);
    }
    // Never activate an app, move the real cursor, or post to a session tap.
    CGEventPostToPid(_selected.pid, event);
}
@end
