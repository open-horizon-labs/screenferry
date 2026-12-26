#import <ScreenCaptureKit/ScreenCaptureKit.h>

@class SFMacWindow;

@interface SFMacDisplay : NSObject
// One session per instance. Output runs serially off the main thread and may block.
- (instancetype)initWithOutput:(BOOL (^)(NSData *packet))output failure:(void (^)(NSString *message))failure;
- (void)start:(SCDisplay *)display;
- (void)startWindow:(SFMacWindow *)window;
- (void)maintainWindow:(CGSize)size;
- (void)stop;
@end
