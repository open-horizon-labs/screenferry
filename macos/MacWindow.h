#import <ScreenCaptureKit/ScreenCaptureKit.h>

@interface SFMacWindow : NSObject
+ (NSData *)list:(NSArray<SCWindow *> *)windows;
+ (instancetype)select:(NSString *)identifier from:(NSArray<SCWindow *> *)windows;
// Nil if the selected source changed or the filter isn't window-only.
@property(readonly) SCContentFilter *captureFilter;
// Null when closed, replaced, protected or no longer on screen.
@property(readonly) CGRect bounds;
@property(readonly) BOOL focused;
- (void)post:(CGEventRef)event;
@end
