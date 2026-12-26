#import <UIKit/UIKit.h>

// One foreground input lease. Call on the main queue, after the host grants
// control. Loss calls stopped once; a failed arm or an explicit stop does not.
@interface SFPhoneInputPad : UIView
- (instancetype)initWithKeyboard:(BOOL)keyboard send:(BOOL (^)(NSData *record))send
                         stopped:(dispatch_block_t)stopped;
- (BOOL)arm;
- (void)stop;
@end
