#import <AppKit/AppKit.h>
#import <sys/socket.h>
#import <sys/un.h>
#import <unistd.h>
#import "MacAccessibility.h"
#import "MacDisplay.h"
#import "MacInput.h"
#import "MacWindow.h"

// Only serve the logged-in console, never a login window or another user's session.
static BOOL activeConsole(void) {
    NSDictionary *s = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    return [s[(__bridge NSString *)kCGSessionOnConsoleKey] boolValue] &&
           [s[(__bridge NSString *)kCGSessionLoginDoneKey] boolValue] &&
           [s[(__bridge NSString *)kCGSessionUserIDKey] unsignedIntValue] == getuid() &&
           ![s[@"CGSSessionScreenIsLocked"] boolValue];
}

static NSString *displayName(CGDirectDisplayID display) {
    CFUUIDRef uuid = CGDisplayCreateUUIDFromDisplayID(display);
    if (!uuid) return nil;
    NSString *value = CFBridgingRelease(CFUUIDCreateString(NULL, uuid));
    CFRelease(uuid);
    return [@"Mac-" stringByAppendingString:value];
}

static BOOL sendBytes(int fd, const void *bytes, size_t size) {
    const uint8_t *p = bytes;
    while (size) {
        ssize_t n = write(fd, p, size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return NO;
        p += n;
        size -= n;
    }
    return YES;
}

// All input and teardown are serialized on the main queue. The video queue
// writes to the socket directly, so a blocked receiver cannot queue frames here.
static int linkFD;
static SFMacDisplay *capture;
static SFMacInput *input;
static dispatch_source_t reader, guardTimer;

static void finish(NSString *reason) {
    if (reason && !capture) {
        NSData *error = [reason dataUsingEncoding:NSUTF8StringEncoding];
        sendBytes(linkFD, "!", 1);
        sendBytes(linkFD, error.bytes, error.length);
    }
    shutdown(linkFD, SHUT_RDWR);
    [input releaseAll];
    [capture stop];
    exit(reason ? 1 : 0);
}

static BOOL windowAllowed(unsigned mask) {
    return getuid() != 0 && activeConsole() && CGPreflightScreenCaptureAccess() &&
           AXIsProcessTrusted() && (!mask || CGPreflightPostEventAccess());
}

static void serve(SCDisplay *screen, SFMacWindow *window, unsigned mask) {
    CGDirectDisplayID display = screen.displayID;
    CGRect bounds;
    if (window) {
        bounds = window.bounds;
        if (CGRectIsNull(bounds) || !windowAllowed(mask)) finish(@"Mac window unavailable. Find windows again.");
        if (mask && !window.focused)
            finish(@"Focus that exact window on the Mac before connecting with input, or choose view only.");
        if (mask) input = [[SFMacInput alloc] initWithBounds:bounds post:^(CGEventRef event) {
            if (windowAllowed(mask)) [window post:event];
        }];
    } else {
        if (!screen || !activeConsole()) finish(@"That Mac display is no longer available. Find displays again.");
        bounds = CGDisplayBounds(display);
        input = [[SFMacInput alloc] initWithBounds:bounds post:^(CGEventRef event) {
            CGEventPost(kCGSessionEventTap, event);
        }];
    }
    if (!sendBytes(linkFD, "+", 1)) finish(nil);
    capture = [[SFMacDisplay alloc] initWithOutput:^BOOL(NSData *packet) {
        if (window && (!windowAllowed(mask) || CGRectIsNull(window.bounds))) return NO;
        return sendBytes(linkFD, packet.bytes, packet.length);
    } failure:^(NSString *reason) {
        dispatch_async(dispatch_get_main_queue(), ^{ finish(reason); });
    }];
    reader = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, linkFD, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(reader, ^{
        static uint8_t records[7 * 64];
        static size_t used;
        ssize_t n = recv(linkFD, records + used, sizeof records - used, MSG_DONTWAIT);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) return;
        if (n <= 0 || !activeConsole()) finish(nil);
        used += n;
        size_t i = 0;
        while (used - i >= 7) {
            if (window) {
                if (input && !window.focused) [input releaseAll];
                else if (input && ![input consume:records + i windowBounds:window.bounds mask:mask]) finish(nil);
            } else if (![input consume:records + i]) finish(nil);
            i += 7;
        }
        used -= i;
        memmove(records, records + i, used);
    });
    guardTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(guardTimer, DISPATCH_TIME_NOW, NSEC_PER_SEC / 2, NSEC_PER_SEC / 20);
    dispatch_source_set_event_handler(guardTimer, ^{
        if (window) {
            if (!windowAllowed(mask)) finish(nil);
            CGRect current = window.bounds;
            if (CGRectIsNull(current)) finish(nil);
            if (input && !window.focused) [input releaseAll];
            [capture maintainWindow:current.size];
            return;
        }
        if (!activeConsole() || !CGDisplayIsActive(display) || !CGRectEqualToRect(bounds, CGDisplayBounds(display)) ||
            !CGPreflightPostEventAccess() || !CGPreflightScreenCaptureAccess()) finish(nil);
    });
    dispatch_resume(guardTimer);
    dispatch_resume(reader);
    if (window) [capture startWindow:window];
    else [capture start:screen];
}

static int connectLocal(const char *path) {
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    if (strlcpy(addr.sun_path, path, sizeof addr.sun_path) >= sizeof addr.sun_path) return -1;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    uid_t uid;
    gid_t gid;
    if (fd < 0 || connect(fd, (struct sockaddr *)&addr, SUN_LEN(&addr)) ||
        getpeereid(fd, &uid, &gid) || uid != getuid()) return -1;
    return fd;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        signal(SIGPIPE, SIG_IGN);
        if (argc == 1) {
            // Only an explicit, local launch can ask for macOS privacy grants.
            if (!activeConsole()) return 1;
            if (!CGPreflightScreenCaptureAccess()) CGRequestScreenCaptureAccess();
            if (!CGPreflightPostEventAccess()) CGRequestPostEventAccess();
            return 0;
        }
        if ((argc != 4 && argc != 6) || strcmp(argv[1], "--session")) return 2;
        BOOL selecting = !strcmp(argv[3], "--window");
        if (selecting != (argc == 6)) return 2;
        unsigned mask = 0;
        if (selecting) {
            if (strlen(argv[4]) != 32 || strspn(argv[4], "0123456789abcdef") != 32 ||
                strlen(argv[5]) != 1 || argv[5][0] < '0' || argv[5][0] > '3') return 2;
            mask = argv[5][0] - '0';
        }
        linkFD = connectLocal(argv[2]);
        if (linkFD < 0) return 1;
        NSString *name = @(argv[3]);
        if ([name isEqualToString:@"--accessibility"]) {
            if (!sendBytes(linkFD, "+", 1)) return 1;
            [NSApplication sharedApplication];
            // Keep AppKit's run loop live while AX calls and JSON I/O block.
            dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
                AXUIElementRef system = AXUIElementCreateSystemWide();
                AXUIElementSetMessagingTimeout(system, 0.35);
                CFRelease(system);
                SFServeAccessibility(linkFD, ^BOOL {
                    return getuid() != 0 && activeConsole() && AXIsProcessTrusted();
                });
                exit(0);
            });
            [NSApplication.sharedApplication run];
            return 0;
        }
        if (!activeConsole()) finish(@"Sign in to the Mac guest and unlock it first.");
        [NSApplication sharedApplication];
        if ([name isEqualToString:@"--list"]) {
            NSMutableArray *names = [NSMutableArray array];
            for (NSScreen *screen in NSScreen.screens) {
                NSString *key = displayName([screen.deviceDescription[@"NSScreenNumber"] unsignedIntValue]);
                if (key) [names addObject:key];
            }
            NSData *json = [NSJSONSerialization dataWithJSONObject:names options:0 error:NULL];
            if (!json.length) finish(@"Unable to list Mac displays.");
            sendBytes(linkFD, "+", 1);
            sendBytes(linkFD, json.bytes, json.length);
            return 0;
        }
        BOOL listWindows = [name isEqualToString:@"--list-windows"];
        BOOL windows = selecting || listWindows;
        NSString *identifier = selecting ? @(argv[4]) : nil;
        if (windows) {
            if (!windowAllowed(mask))
                finish(@"Allow Screen Recording and Accessibility for Screenferry Host on the Mac, then reconnect.");
            AXUIElementRef system = AXUIElementCreateSystemWide();
            AXUIElementSetMessagingTimeout(system, 0.35);
            CFRelease(system);
        } else if (!CGPreflightScreenCaptureAccess() || !CGPreflightPostEventAccess())
            finish(@"Open Screenferry Host inside the Mac guest. Allow Screen Recording and Accessibility, then reconnect.");
        [SCShareableContent getShareableContentExcludingDesktopWindows:YES onScreenWindowsOnly:YES
            completionHandler:^(SCShareableContent *content, NSError *error) {
                dispatch_async(dispatch_get_main_queue(), ^{
                    if (error) finish(error.localizedDescription);
                    if (windows) {
                        if (!windowAllowed(mask)) finish(@"Mac window access is no longer available.");
                        if (listWindows) {
                            NSData *json = [SFMacWindow list:content.windows];
                            if (!windowAllowed(0)) finish(@"Mac window access is no longer available.");
                            sendBytes(linkFD, "+", 1);
                            sendBytes(linkFD, json.bytes, json.length);
                            finish(nil);
                        }
                        SFMacWindow *window = [SFMacWindow select:identifier from:content.windows];
                        if (!window) finish(@"Mac window unavailable. Find windows again.");
                        serve(nil, window, mask);
                        return;
                    }
                    for (SCDisplay *screen in content.displays) {
                        if ([displayName(screen.displayID) isEqualToString:name]) {
                            serve(screen, nil, 0);
                            return;
                        }
                    }
                    finish(@"Mac display not found. Find displays again.");
                });
            }];
        [NSApplication.sharedApplication run];
    }
    return 0;
}
