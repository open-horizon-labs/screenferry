#import "MacAccessibility.h"
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import "MacWindowPolicy.h"

// There is no public AX -> SCWindow identifier bridge. If this SPI is absent,
// refuse snapshots; guessing from titles or bounds could expose another window.
extern AXError _AXUIElementGetWindow(AXUIElementRef, CGWindowID *) __attribute__((weak_import));

enum { MaxWindows = 256, MaxElements = 1000, MaxDepth = 64, MaxRequest = 32768 };

static NSDictionary *failure(NSString *message) {
    return @{@"error": message};
}

static NSString *text(id value) {
    if (![value isKindOfClass:NSString.class]) return @"";
    NSString *s = value;
    if (s.length <= 512) return s;
    return [s substringToIndex:CFStringIsSurrogateHighCharacter([s characterAtIndex:511]) ? 511 : 512];
}

static AXUIElementRef ax(id node) {
    return (__bridge AXUIElementRef)node;
}

static BOOL belongsTo(id node, pid_t owner) {
    pid_t pid;
    return node && CFGetTypeID((__bridge CFTypeRef)node) == AXUIElementGetTypeID() &&
           AXUIElementGetPid(ax(node), &pid) == kAXErrorSuccess && pid == owner;
}

static NSArray *children(id node, CFStringRef attribute, CFIndex limit) {
    CFArrayRef array = NULL;
    AXError status = AXUIElementCopyAttributeValues(ax(node), attribute, 0, limit, &array);
    if (status == kAXErrorAttributeUnsupported || status == kAXErrorNoValue) return @[];
    return CFBridgingRelease(array);
}

static NSArray *appWindows(NSRunningApplication *app) {
    pid_t pid = app.processIdentifier;
    struct proc_bsdinfo info;
    if (pid <= 0 || pid == getpid() || app.terminated ||
        proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, sizeof info) != sizeof info ||
        info.pbi_uid != getuid() || info.pbi_ruid != getuid()) return nil;
    id application = CFBridgingRelease(AXUIElementCreateApplication(pid));
    return application ? children(application, kAXWindowsAttribute, MaxWindows) : nil;
}

// Fetch metadata in one IPC, deliberately excluding AXValue. Unavailable
// attributes are normal; other failures must not look like a non-secure field.
enum { Role, Subrole, Protected, Enabled, Title, Description, Placeholder, Window, Parent, Count };

static BOOL missing(id value) {
    if (value == NSNull.null) return YES;
    AXError error;
    return CFGetTypeID((__bridge CFTypeRef)value) == AXValueGetTypeID() &&
           AXValueGetValue((__bridge AXValueRef)value, kAXValueTypeAXError, &error) &&
           (error == kAXErrorAttributeUnsupported || error == kAXErrorNoValue);
}

static NSArray *metadata(id node) {
    static NSArray *keys;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        keys = @[NSAccessibilityRoleAttribute, NSAccessibilitySubroleAttribute,
                 NSAccessibilityContainsProtectedContentAttribute, NSAccessibilityEnabledAttribute,
                 NSAccessibilityTitleAttribute, NSAccessibilityDescriptionAttribute,
                 NSAccessibilityPlaceholderValueAttribute, NSAccessibilityWindowAttribute,
                 NSAccessibilityParentAttribute];
    });
    CFArrayRef result = NULL;
    AXUIElementCopyMultipleAttributeValues(ax(node), (__bridge CFArrayRef)keys, 0, &result);
    NSArray *m = CFBridgingRelease(result);
    return m.count == Count && text(m[Role]).length ? m : nil;
}

static BOOL protectedNode(NSArray *m) {
    if (!m) return YES;
    if (!missing(m[Protected]) && (![m[Protected] isKindOfClass:NSNumber.class] || [m[Protected] boolValue])) return YES;
    if (!missing(m[Subrole]) && ![m[Subrole] isKindOfClass:NSString.class]) return YES;
    for (NSString *key in @[text(m[Role]), text(m[Subrole])]) {
        if ([key localizedCaseInsensitiveContainsString:@"secure"] ||
            [key localizedCaseInsensitiveContainsString:@"password"]) return YES;
    }
    return NO;
}

static NSString *nameOf(NSArray *m) {
    NSString *title = text(m[Title]);
    if (title.length) return title;
    NSString *description = text(m[Description]);
    if (description.length) return description;
    if ([m[Role] isEqual:NSAccessibilityButtonRole]) {
        id subrole = m[Subrole];
        if ([subrole isEqual:NSAccessibilityCloseButtonSubrole]) return @"Close";
        if ([subrole isEqual:NSAccessibilityMinimizeButtonSubrole]) return @"Minimize";
        if ([subrole isEqual:NSAccessibilityZoomButtonSubrole]) return @"Zoom";
        if ([subrole isEqual:NSAccessibilityFullScreenButtonSubrole]) return @"Full Screen";
        if ([subrole isEqual:NSAccessibilityToolbarButtonSubrole]) return @"Toggle Toolbar";
    }
    return text(m[Placeholder]);
}

static NSString *commonRole(NSString *role) {
    if ([role isEqual:NSAccessibilityTextFieldRole] || [role isEqual:NSAccessibilityTextAreaRole]) return @"textbox";
    if ([role isEqual:NSAccessibilityStaticTextRole]) return @"text";
    if ([role isEqual:NSAccessibilityRadioButtonRole]) return @"radio";
    if ([role isEqual:NSAccessibilityPopUpButtonRole]) return @"combobox";
    if ([role hasPrefix:@"AX"]) role = [role substringFromIndex:2];
    return role.length ? text(role.lowercaseString) : @"unknown";
}

static BOOL enabled(NSArray *m) {
    // Some AppKit text areas omit AXEnabled. Only an absent attribute
    // defers to the native action/settable checks, never a failed query.
    return missing(m[Enabled]) || m[Enabled] == (__bridge id)kCFBooleanTrue;
}

typedef enum { ReadOnly, WriteValue, ReplaceSelection, Press, Minimize } NativeAction;

static BOOL writable(id node, CFStringRef attribute) {
    Boolean settable = false;
    return AXUIElementIsAttributeSettable(ax(node), attribute, &settable) == kAXErrorSuccess && settable;
}

static id attributeValue(id node, CFStringRef attribute) {
    CFTypeRef raw = NULL;
    AXError status = AXUIElementCopyAttributeValue(ax(node), attribute, &raw);
    id result = CFBridgingRelease(raw);
    return status == kAXErrorSuccess ? result : nil;
}

static BOOL characterCount(id node, CFIndex *length) {
    id count = attributeValue(node, kAXNumberOfCharactersAttribute);
    if (!count || CFGetTypeID((__bridge CFTypeRef)count) != CFNumberGetTypeID() ||
        CFNumberIsFloatType((__bridge CFNumberRef)count)) return NO;
    *length = [count integerValue];
    return *length >= 0;
}

static NativeAction textWrite(id node, NSArray *m) {
    if (![commonRole(m[Role]) isEqual:@"textbox"] && ![m[Role] isEqual:NSAccessibilityComboBoxRole]) return ReadOnly;
    if (writable(node, kAXValueAttribute)) return WriteValue;
    CFIndex length;
    return writable(node, kAXSelectedTextRangeAttribute) && writable(node, kAXSelectedTextAttribute) &&
           characterCount(node, &length) ? ReplaceSelection : ReadOnly;
}

static NSArray *supportedActions(id node, NSArray *m, NativeAction *method) {
    if (!enabled(m)) return @[];
    CFArrayRef names = NULL;
    AXUIElementCopyActionNames(ax(node), &names);
    NSArray *actions = CFBridgingRelease(names);
    BOOL press = [actions containsObject:NSAccessibilityPressAction];
    NativeAction write = textWrite(node, m);
    if (method) *method = write;
    BOOL editable = write != ReadOnly;
    if (press && editable) return @[@"press", @"set_value"];
    if (press) return @[@"press"];
    return editable ? @[@"set_value"] : @[];
}

// A handle holds the actual AX object, not a PID/ordinal/title to look up later.
@interface SFAXWindow ()
@property(strong) NSRunningApplication *app;
@property(strong) id node;
@end

@interface SFAXControl : NSObject
@property(strong) NSString *identifier;
@property(strong) NSString *windowID;
@property(strong) id node;
@property(strong) NSString *role;
@property(strong) NSArray *actions;
@end
@implementation SFAXControl
@end

static NSArray *liveWindowMetadata(SFAXWindow *window) {
    if (!belongsTo(window.node, window.app.processIdentifier) ||
        ![appWindows(window.app) containsObject:window.node]) return nil;
    NSArray *m = metadata(window.node);
    return [m[Role] isEqual:NSAccessibilityWindowRole] ? m : nil;
}

static BOOL liveWindow(SFAXWindow *window) {
    return liveWindowMetadata(window) != nil;
}

// Recheck the whole parent chain, not only AXWindow: a detached object can
// retain a window attribute or have moved under a protected ancestor.
static BOOL actionable(SFAXControl *control, SFAXWindow *window, NSString *op, NativeAction *method) {
    if (![control.actions containsObject:op] || !liveWindow(window)) return NO;
    id node = control.node;
    for (int depth = 0; depth <= MaxDepth; depth++) {
        if (!belongsTo(node, window.app.processIdentifier)) return NO;
        NSArray *m = metadata(node);
        if (protectedNode(m)) return NO;
        if (!depth) {
            if (![control.role isEqual:m[Role]] || ![supportedActions(node, m, method) containsObject:op]) return NO;
            if ([op isEqual:@"press"]) {
                *method = [m[Role] isEqual:NSAccessibilityButtonRole] &&
                          [m[Subrole] isEqual:NSAccessibilityMinimizeButtonSubrole] ? Minimize : Press;
            }
        }
        if ([node isEqual:window.node]) return YES;
        if ([m[Role] isEqual:NSAccessibilityWindowRole] ||
            (!missing(m[Window]) && ![m[Window] isEqual:window.node])) return NO;
        id parent = m[Parent];
        if (!belongsTo(parent, window.app.processIdentifier) ||
            ![children(parent, kAXChildrenAttribute, MaxElements) containsObject:node]) return NO;
        node = parent;
    }
    return NO;
}

// AXSelectedText replaces only the current selection. Never use a preview's
// truncated length, or assume the app honored the range without checking it.
static BOOL wholeSelection(id selection, CFIndex length) {
    CFRange range;
    return selection && CFGetTypeID((__bridge CFTypeRef)selection) == AXValueGetTypeID() &&
           AXValueGetValue((__bridge AXValueRef)selection, kAXValueTypeCFRange, &range) &&
           range.location == 0 && range.length == length;
}

// AppKit may run an animation or a modal loop before replying. Give only
// the mutation a longer timeout, then revert to the short discovery timeout.
static AXError mutate(id node, CFStringRef attribute, CFTypeRef value) {
    AXUIElementRef element = ax(node);
    AXError status = AXUIElementSetMessagingTimeout(element, 2.0);
    if (status != kAXErrorSuccess) return status;
    status = attribute ? AXUIElementSetAttributeValue(element, attribute, value) :
                         AXUIElementPerformAction(element, kAXPressAction);
    AXUIElementSetMessagingTimeout(element, 0);
    return status;
}

static AXError replaceText(SFAXControl *control, SFAXWindow *window, NSString *value, BOOL (^allowed)(void)) {
    CFIndex length;
    if (!characterCount(control.node, &length) || !allowed()) return kAXErrorCannotComplete;
    CFRange all = CFRangeMake(0, length);
    AXValueRef selection = AXValueCreate(kAXValueTypeCFRange, &all);
    if (!selection) return kAXErrorFailure;
    AXError status = mutate(control.node, kAXSelectedTextRangeAttribute, selection);
    CFRelease(selection);
    if (status != kAXErrorSuccess) return status;

    NativeAction method;
    CFIndex current;
    if (!actionable(control, window, @"set_value", &method) || method != ReplaceSelection ||
        !characterCount(control.node, &current) || current != length ||
        !wholeSelection(attributeValue(control.node, kAXSelectedTextRangeAttribute), length) ||
        !allowed()) return kAXErrorCannotComplete;
    return mutate(control.node, kAXSelectedTextAttribute, (__bridge CFStringRef)value);
}

static NSDictionary *actionResult(AXError status, BOOL observedMinimize) {
    if (status == kAXErrorSuccess || (status == kAXErrorCannotComplete && observedMinimize)) return @{@"ok": @YES};
    if (status == kAXErrorCannotComplete)
        return failure(@"Mac action outcome unknown. Check the app before trying again.");
    return failure(@"Mac control rejected the action.");
}

static BOOL eventTargetMatches(id window, id target, NSArray *m) {
    if (protectedNode(m)) return NO;
    BOOL isWindow = [m[Role] isEqual:NSAccessibilityWindowRole];
    if ([window isEqual:target]) return isWindow;
    return !isWindow && [window isEqual:m[Window]];
}

@implementation SFAXWindow
+ (instancetype)captureWindow:(CGWindowID)number owner:(pid_t)pid {
    if (!number || !_AXUIElementGetWindow) return nil;
    NSRunningApplication *app = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
    if (!app || app.activationPolicy == NSApplicationActivationPolicyProhibited) return nil;
    for (id node in appWindows(app)) {
        CGWindowID found = 0;
        if (!belongsTo(node, pid) || _AXUIElementGetWindow(ax(node), &found) || found != number) continue;
        SFAXWindow *window = [SFAXWindow new];
        window.app = app;
        window.node = node;
        return window;
    }
    return nil;
}

- (BOOL)shareable:(CGWindowID)number owner:(pid_t)pid {
    CGWindowID found = 0;
    return number && _app.processIdentifier == pid && _AXUIElementGetWindow &&
           !protectedNode(liveWindowMetadata(self)) &&
           _AXUIElementGetWindow(ax(_node), &found) == kAXErrorSuccess && found == number;
}

- (BOOL)focused {
    id system = CFBridgingRelease(AXUIElementCreateSystemWide());
    id active = attributeValue(system, kAXFocusedApplicationAttribute);
    return belongsTo(active, _app.processIdentifier) &&
           [_node isEqual:attributeValue(active, kAXFocusedWindowAttribute)];
}

- (BOOL)containsEventTarget:(CGEventRef)event {
    id system = CFBridgingRelease(AXUIElementCreateSystemWide());
    id target;
    switch (CGEventGetType(event)) {
        case kCGEventKeyDown: case kCGEventKeyUp: case kCGEventFlagsChanged:
            target = attributeValue(system, kAXFocusedUIElementAttribute);
            break;
        default: {
            CGPoint p = CGEventGetLocation(event);
            AXUIElementRef hit = NULL;
            if (AXUIElementCopyElementAtPosition(ax(system), p.x, p.y, &hit)) return NO;
            target = CFBridgingRelease(hit);
        }
    }
    if (!belongsTo(target, _app.processIdentifier)) return NO;
    return eventTargetMatches(_node, target, metadata(target));
}
@end

static CGWindowID snapshotID(SFAXWindow *window) {
    CGWindowID number = kCGNullWindowID;
    if (!_AXUIElementGetWindow || protectedNode(liveWindowMetadata(window)) ||
        _AXUIElementGetWindow(ax(window.node), &number) != kAXErrorSuccess) return kCGNullWindowID;
    return number;
}

@interface SFAXSnapshot : NSObject
@property(strong) NSString *identifier;
@property(strong) NSString *windowID;
@property WindowIdentity owner;
@property CGRect bounds;
@property CGSize pixels;
@property BOOL focused;
@end
@implementation SFAXSnapshot
@end

static NSDictionary *snapshot(SFAXWindow *window, SFAXSnapshot *shot, BOOL (^allowed)(void)) {
    CGWindowID number = snapshotID(window);
    pid_t pid = window.app.processIdentifier;
    shot.owner = (WindowIdentity){number, pid, birth(pid)};
    if (!number || !shot.owner.started) return failure(@"No exact window capture target available.");
    if (!CGPreflightScreenCaptureAccess()) return failure(@"Allow Screen Recording for Screenferry Host to take snapshots.");
    shot.focused = window.focused;
    dispatch_semaphore_t done = dispatch_semaphore_create(0);
    __block NSData *png;
    [SCShareableContent getShareableContentExcludingDesktopWindows:YES onScreenWindowsOnly:YES
        completionHandler:^(SCShareableContent *content, NSError *error) {
            if (!error && allowed()) {
                for (SCWindow *target in content.windows) {
                    if (target.windowID != number || target.owningApplication.processID != window.app.processIdentifier) continue;
                    SCContentFilter *filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:target];
                    if (filter.style != SCShareableContentStyleWindow) break;
                    shot.bounds = target.frame;
                    CGSize size = target.frame.size;
                    if (!(size.width > 0 && size.height > 0)) break;
                    double scale = MIN(1.0, 1600.0 / MAX(size.width, size.height));
                    SCStreamConfiguration *config = [SCStreamConfiguration new];
                    config.width = MAX(1, round(size.width * scale));
                    config.height = MAX(1, round(size.height * scale));
                    config.scalesToFit = YES;
                    config.preservesAspectRatio = NO;
                    config.showsCursor = NO;
                    config.includeChildWindows = NO;
                    config.ignoreShadowsSingleWindow = YES;
                    [SCScreenshotManager captureImageWithFilter:filter configuration:config
                        completionHandler:^(CGImageRef image, NSError *captureError) {
                            if (image && !captureError) {
                                shot.pixels = CGSizeMake(CGImageGetWidth(image), CGImageGetHeight(image));
                                NSBitmapImageRep *rep = [[NSBitmapImageRep alloc] initWithCGImage:image];
                                png = [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
                            }
                            dispatch_semaphore_signal(done);
                        }];
                    return;
                }
            }
            dispatch_semaphore_signal(done);
        }];
    if (dispatch_semaphore_wait(done, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC)) || !png.length ||
        !allowed() || !CGPreflightScreenCaptureAccess() || snapshotID(window) != number || birth(pid) != shot.owner.started)
        return failure(@"Unable to capture that Mac window.");
    if (png.length > 4 * 1024 * 1024) return failure(@"Window snapshot exceeds 4 MiB.");
    if (shot.focused) {
        NSArray *rows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, number));
        shot.focused = rows.count == 1 && CGRectEqualToRect(shot.bounds, checkedBounds(rows.firstObject, number, pid)) &&
                       window.focused;
    }
    shot.identifier = NSUUID.UUID.UUIDString;
    return @{@"png": [png base64EncodedStringWithOptions:0], @"screenshot_id": shot.identifier};
}

static BOOL pixel(NSNumber *value, CGFloat extent) {
    return value && CFGetTypeID((__bridge CFTypeRef)value) == CFNumberGetTypeID() &&
           !CFNumberIsFloatType((__bridge CFNumberRef)value) && value.doubleValue >= 0 && value.doubleValue < extent;
}

static BOOL clickPoint(SFAXSnapshot *shot, NSDictionary *request, CGPoint *point) {
    NSNumber *x = request[@"x"], *y = request[@"y"];
    if (![shot.identifier isEqual:request[@"screenshot_id"]] || ![shot.windowID isEqual:request[@"window_id"]] ||
        !pixel(x, shot.pixels.width) || !pixel(y, shot.pixels.height)) return NO;
    // The PNG covers the shadowless frame, not necessarily at display scale.
    CGRect frame = shot.bounds;
    *point = CGPointMake(frame.origin.x + (x.doubleValue + 0.5) * frame.size.width / shot.pixels.width,
                         frame.origin.y + (y.doubleValue + 0.5) * frame.size.height / shot.pixels.height);
    return CGRectContainsPoint(frame, *point);
}

// AX hit testing can see through an overlay. Also require that the first
// WindowServer surface covering this point is the exact captured window.
static BOOL visibleAtPoint(SFAXSnapshot *shot, CGPoint point, NSArray *rows) {
    for (NSDictionary *row in rows) {
        if ([row[(__bridge NSString *)kCGWindowAlpha] isEqual:@0]) continue;
        CGRect frame = windowFrame(row);
        if (CGRectIsNull(frame)) return NO;
        if (CGRectContainsPoint(frame, point))
            return CGRectEqualToRect(shot.bounds, checkedBounds(row, shot.owner.number, shot.owner.pid));
    }
    return NO;
}

static NSDictionary *click(SFAXSnapshot *shot, NSDictionary *request, SFAXWindow *window, BOOL (^allowed)(void)) {
    CGPoint point;
    if (!window || !clickPoint(shot, request, &point)) return failure(@"Stale Mac screenshot or invalid coordinates.");
    if (!shot.focused) return failure(@"Focus the window on the Mac and take another screenshot.");
    CGEventRef down = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, point, kCGMouseButtonLeft);
    CGEventRef up = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp, point, kCGMouseButtonLeft);
    WindowIdentity owner = shot.owner;
    BOOL sent = NO;
    if (down && up && [window containsEventTarget:down] && [window shareable:owner.number owner:owner.pid] &&
        window.focused && CGPreflightScreenCaptureAccess() && CGPreflightPostEventAccess()) {
        NSArray *rows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID));
        CGDirectDisplayID display;
        uint32_t count = 0;
        if (visibleAtPoint(shot, point, rows) && CGGetDisplaysWithPoint(point, 1, &display, &count) == kCGErrorSuccess &&
            count && birth(owner.pid) == owner.started && allowed()) {
            // Prepare both edges before posting either. Never activate, move
            // the cursor or post to the global session event tap.
            CGEventSetFlags(down, 0);
            CGEventSetFlags(up, 0);
            CGEventSetIntegerValueField(down, kCGMouseEventClickState, 1);
            CGEventSetIntegerValueField(up, kCGMouseEventClickState, 1);
            targetMouseEvent(down, owner.number);
            targetMouseEvent(up, owner.number);
            CGEventPostToPid(owner.pid, down);
            CGEventPostToPid(owner.pid, up);
            sent = YES;
        }
    }
    if (down) CFRelease(down);
    if (up) CFRelease(up);
    return sent ? @{@"ok": @YES} : failure(@"Mac window changed, covered, unfocused or unavailable. Take another screenshot.");
}

@interface SFAXSession : NSObject
@property(copy) BOOL (^allowed)(void);
@property(strong) NSDictionary<NSString *, SFAXWindow *> *windows;
@property(strong) SFAXSnapshot *snapshot;
@property(strong) NSMutableArray<NSMapTable<id, SFAXControl *> *> *pages;
@end

@implementation SFAXSession
- (NSDictionary *)listWindows {
    NSMutableArray *rows = [NSMutableArray array];
    NSMutableDictionary *current = [NSMutableDictionary dictionary];
    for (NSRunningApplication *app in NSWorkspace.sharedWorkspace.runningApplications) {
        if (app.activationPolicy == NSApplicationActivationPolicyProhibited) continue;
        for (id node in appWindows(app)) {
            if (!belongsTo(node, app.processIdentifier)) continue;
            NSArray *m = metadata(node);
            if (![m[Role] isEqual:NSAccessibilityWindowRole]) continue;
            NSString *key = nil;
            for (NSString *old in _windows) {
                SFAXWindow *window = _windows[old];
                if ([window.app isEqual:app] && [window.node isEqual:node]) {
                    key = old;
                    break;
                }
            }
            if (!key) key = NSUUID.UUID.UUIDString;
            SFAXWindow *window = [SFAXWindow new];
            window.app = app;
            window.node = node;
            current[key] = window;
            [rows addObject:@{@"window_id": key, @"name": protectedNode(m) ? @"" : nameOf(m), @"app": text(app.localizedName)}];
            if (rows.count == MaxWindows) break;
        }
        if (rows.count == MaxWindows) break;
    }
    _windows = current;
    return @{@"windows": rows};
}

// Move a live capability to the newest page. Repeated wait_for scans must
// not age out controls they still report, or transfer a handle on reparenting.
- (NSString *)record:(id)node windowID:(NSString *)key role:(NSString *)role actions:(NSArray *)actions
                page:(NSMapTable *)page {
    SFAXControl *control;
    for (NSMapTable *old in _pages.reverseObjectEnumerator) {
        control = [old objectForKey:node];
        if (!control) continue;
        [old removeObjectForKey:node];
        break;
    }
    if (!actions.count) return NSUUID.UUID.UUIDString;
    if (![control.windowID isEqual:key] || ![control.role isEqual:role] || ![control.actions isEqual:actions]) {
        control = [SFAXControl new];
        control.identifier = NSUUID.UUID.UUIDString;
        control.windowID = key;
        control.node = node;
        control.role = role;
        control.actions = actions;
    }
    [page setObject:control forKey:node];
    return control.identifier;
}

- (NSDictionary *)inspect:(NSString *)key window:(SFAXWindow *)window limit:(NSUInteger)limit {
    if (!liveWindow(window)) return failure(@"Stale or unknown Mac window.");
    NSMapTable *page = [NSMapTable strongToStrongObjectsMapTable];
    NSMutableArray *rows = [NSMutableArray array];
    NSMutableArray *queue = [NSMutableArray arrayWithObject:window.node];
    NSMutableSet *seen = [NSMutableSet setWithObject:window.node];
    NSUInteger depths[MaxElements] = {0}, parents[MaxElements] = {0};
    BOOL truncated = NO;
    for (NSUInteger i = 0; i < queue.count; i++) {
        id node = queue[i];
        NSArray *m = metadata(node);
        if (!m || (i && (![m[Parent] isEqual:queue[parents[i]]] ||
                         (!missing(m[Window]) && ![m[Window] isEqual:window.node]) ||
                         [m[Role] isEqual:NSAccessibilityWindowRole]))) {
            truncated = YES;
            continue;
        }
        BOOL secure = protectedNode(m);
        NSArray *actions = secure ? @[] : supportedActions(node, m, NULL);
        NSString *handle = [self record:node windowID:key role:m[Role] actions:actions page:page];
        NSMutableDictionary *row = [@{@"window_id": key, @"element_id": handle, @"depth": @(depths[i]),
                                      @"role": secure ? @"password" : commonRole(m[Role]),
                                      @"name": secure ? @"" : nameOf(m), @"enabled": @(enabled(m)),
                                      @"actions": actions} mutableCopy];
        [rows addObject:row];
        if (secure) continue; // Neither query AXValue nor descend into protected subtrees.
        id value = attributeValue(node, kAXValueAttribute);
        if ([value isKindOfClass:NSNumber.class]) value = [value stringValue];
        if ([value isKindOfClass:NSString.class]) row[@"value"] = text(value);
        NSArray *descendants = children(node, kAXChildrenAttribute, limit - queue.count + 1);
        if (!descendants) truncated = YES;
        for (id child in descendants) {
            if (queue.count == limit || depths[i] == MaxDepth) {
                truncated = YES;
                break;
            }
            if (!belongsTo(child, window.app.processIdentifier) || [seen containsObject:child]) continue;
            depths[queue.count] = depths[i] + 1;
            parents[queue.count] = i;
            [queue addObject:child];
            [seen addObject:child];
        }
    }
    if (!liveWindow(window)) return failure(@"Mac window closed during inspection.");
    [_pages addObject:page];
    if (_pages.count > 8) [_pages removeObjectAtIndex:0];
    return @{@"elements": rows, @"truncated": @(truncated)};
}

- (NSDictionary *)request:(NSDictionary *)request {
    NSString *op = request[@"op"];
    if ([op isEqual:@"list_windows"]) return [self listWindows];
    if ([op isEqual:@"click"]) {
        SFAXSnapshot *shot = _snapshot;
        _snapshot = nil;
        if (!shot) return failure(@"Stale Mac screenshot.");
        return click(shot, request, _windows[shot.windowID], _allowed);
    }
    if ([op isEqual:@"screenshot"]) _snapshot = nil;
    if ([op isEqual:@"inspect_window"] || [op isEqual:@"screenshot"]) {
        NSString *key = request[@"window_id"];
        SFAXWindow *window = [key isKindOfClass:NSString.class] ? _windows[key] : nil;
        if (!window) return failure(@"Stale or unknown Mac window.");
        if ([op isEqual:@"screenshot"]) {
            SFAXSnapshot *shot = [SFAXSnapshot new];
            shot.windowID = key;
            NSDictionary *reply = snapshot(window, shot, _allowed);
            if (shot.identifier) _snapshot = shot;
            return reply;
        }
        NSNumber *limit = request[@"limit"];
        if (![limit isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)limit) != CFNumberGetTypeID() ||
            CFNumberIsFloatType((__bridge CFNumberRef)limit) || limit.integerValue < 1 || limit.integerValue > MaxElements)
            return failure(@"Invalid inspection limit.");
        return [self inspect:key window:window limit:limit.unsignedIntegerValue];
    }
    if ([op isEqual:@"press"] || [op isEqual:@"set_value"]) {
        _snapshot = nil;
        NSString *key = request[@"element_id"];
        NSString *value = request[@"value"];
        if (![key isKindOfClass:NSString.class] || ([op isEqual:@"set_value"] && ![value isKindOfClass:NSString.class]))
            return failure(@"Invalid control request.");
        for (NSMapTable *page in _pages.reverseObjectEnumerator) {
            for (SFAXControl *control in page.objectEnumerator) {
                if (![key isEqual:control.identifier]) continue;
                SFAXWindow *window = _windows[control.windowID];
                NativeAction method;
                if (!actionable(control, window, op, &method) || !_allowed())
                    return failure(@"Mac control no longer available.");
                BOOL checkMinimize = method == Minimize &&
                    attributeValue(window.node, kAXMinimizedAttribute) == (__bridge id)kCFBooleanFalse;
                if (method == Minimize && !_allowed()) return failure(@"Mac session no longer available.");
                AXError status;
                if (method == Press || method == Minimize) status = mutate(control.node, NULL, NULL);
                else if (method == ReplaceSelection) status = replaceText(control, window, value, _allowed);
                else status = mutate(control.node, kAXValueAttribute, (__bridge CFStringRef)value);

                // An ambiguous reply is not permission to repeat a press. Only
                // credit a transition observed on the original live window.
                BOOL minimized = status == kAXErrorCannotComplete && checkMinimize && _allowed() &&
                    liveWindow(window) && !protectedNode(metadata(window.node)) &&
                    attributeValue(window.node, kAXMinimizedAttribute) == (__bridge id)kCFBooleanTrue;
                return actionResult(status, minimized);
            }
        }
        return failure(@"Stale, protected or unsupported Mac control.");
    }
    return failure(@"Unknown accessibility operation.");
}
@end

void SFServeAccessibility(int fd, BOOL (^allowed)(void)) {
    @autoreleasepool {
        SFAXSession *session = [SFAXSession new];
        session.pages = [NSMutableArray array];
        session.allowed = allowed;
        FILE *output = fdopen(fd, "w");
        if (!output) { close(fd); return; }
        int copy = dup(fd);
        FILE *input = fdopen(copy, "r");
        if (!input) { close(copy); fclose(output); return; }
        uint8_t line[MaxRequest];
        size_t used = 0;
        int c;
        while ((c = getc(input)) != EOF) {
            if (c != '\n' && used < sizeof line) {
                line[used++] = (uint8_t)c;
                continue;
            }
            @autoreleasepool {
                NSDictionary *reply;
                BOOL end = YES;
                if (c != '\n') reply = failure(@"Accessibility request too large.");
                else if (!allowed()) reply = failure(@"Unlock the Mac and allow Accessibility for Screenferry Host.");
                else {
                    NSData *data = [NSData dataWithBytesNoCopy:line length:used freeWhenDone:NO];
                    id request = memchr(line, 0, used) ? nil : [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
                    reply = [request isKindOfClass:NSDictionary.class] ? [session request:request] : failure(@"Invalid accessibility request.");
                    end = !allowed();
                    if (end) reply = failure(@"Mac session no longer available.");
                }
                NSData *json = [NSJSONSerialization dataWithJSONObject:reply options:NSJSONWritingWithoutEscapingSlashes error:NULL];
                if (!json.length || fwrite(json.bytes, 1, json.length, output) != json.length ||
                    fputc('\n', output) == EOF || fflush(output) || end) break;
            }
            used = 0;
        }
        fclose(output);
        fclose(input);
    }
}
