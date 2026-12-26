#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>

// One serial receiver stream. The post block borrows each event for the call.
@interface SFMacInput : NSObject
- (instancetype)initWithBounds:(CGRect)bounds post:(void (^)(CGEventRef))post;
// Supply exactly one seven-byte receiver record. NO ends the session.
- (BOOL)consume:(const uint8_t *)record;
// Window sessions map into current bounds, not the bounds at connection time.
- (BOOL)consume:(const uint8_t *)record windowBounds:(CGRect)bounds mask:(unsigned)mask;
// Call on every disconnect, including EOF in a partial record.
- (void)releaseAll;
@end
