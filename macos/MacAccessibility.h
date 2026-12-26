#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>

// The same exact AX-to-WindowServer bridge and protected-content rules as snapshots.
@interface SFAXWindow : NSObject
+ (instancetype)captureWindow:(CGWindowID)number owner:(pid_t)pid;
- (BOOL)shareable:(CGWindowID)number owner:(pid_t)pid;
- (BOOL)focused;
// Target membership alone does not establish focus or liveness.
- (BOOL)containsEventTarget:(CGEventRef)event;
@end

// Run on a worker queue. One connected relay socket owns one handle namespace.
void SFServeAccessibility(int fd, BOOL (^allowed)(void));
