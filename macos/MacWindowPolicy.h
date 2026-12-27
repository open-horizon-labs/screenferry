#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <libproc.h>
#import <unistd.h>

// CGWindowID is unique within a WindowServer session. Bind it to the owning
// process's full birth stamp, not just a reusable PID or a mutable title.
static inline uint64_t birth(pid_t pid) {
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

static inline BOOL sameWindow(WindowIdentity selected, WindowIdentity current) {
    return selected.number && selected.pid > 0 && selected.started &&
           current.number == selected.number && current.pid == selected.pid && current.started == selected.started;
}

static inline CGRect windowFrame(NSDictionary *row) {
    NSDictionary *bounds = row[(__bridge NSString *)kCGWindowBounds];
    CGRect rect;
    if (!bounds || !CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)bounds, &rect) ||
        CGRectIsInfinite(rect)) return CGRectNull;
    return rect;
}

static inline CGRect checkedBounds(NSDictionary *row, CGWindowID number, pid_t pid) {
    NSInteger sharing = [row[(__bridge NSString *)kCGWindowSharingState] integerValue];
    CGRect rect = windowFrame(row);
    if ((sharing != kCGWindowSharingReadOnly && sharing != kCGWindowSharingReadWrite) ||
        ![row[(__bridge NSString *)kCGWindowNumber] isEqual:@(number)] ||
        ![row[(__bridge NSString *)kCGWindowOwnerPID] isEqual:@(pid)] ||
        ![row[(__bridge NSString *)kCGWindowLayer] isEqual:@0] ||
        ![row[(__bridge NSString *)kCGWindowIsOnscreen] boolValue] ||
        !([row[(__bridge NSString *)kCGWindowAlpha] doubleValue] > 0) ||
        !(rect.size.width >= 2 && rect.size.height >= 2)) return CGRectNull;
    return rect;
}

static inline void targetMouseEvent(CGEventRef event, CGWindowID number) {
    CGEventSetIntegerValueField(event, kCGMouseEventWindowUnderMousePointer, number);
    CGEventSetIntegerValueField(event, kCGMouseEventWindowUnderMousePointerThatCanHandleThisEvent, number);
}
