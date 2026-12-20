#import <UIKit/UIKit.h>
#import <Metal/Metal.h>

NS_ASSUME_NONNULL_BEGIN
static inline CGSize SFStripSize(void) { return CGSizeMake(128, 720); }
static inline CGFloat SFDesktopInset(void) { return 14; }

// UIKit owns the session, input and display link. SwiftUI owns only the scenes
// and the destination texture, never another decoder or network connection.
NS_SWIFT_UI_ACTOR
@protocol CurvedTarget <NSObject>
- (CGPoint)videoPoint:(CGPoint)hit;
- (nullable id<MTLTexture>)target:(CGSize)size using:(id<MTLCommandBuffer>)command;
- (void)invalidatePicture;
- (void)curveRenderFailed;
@end

NS_SWIFT_UI_ACTOR
@protocol SpatialDisplay <NSObject>
- (CGPoint)stripPoint:(CGPoint)video;
- (void)workspaceState:(NSData *)json NS_SWIFT_NAME(workspaceState(_:));
- (void)closeWorkspace;
@property(nonatomic,readonly) BOOL desktopRequested;
- (void)showWindowTools:(BOOL)visible apps:(BOOL)apps;
- (void)openCurve;
- (void)closeCurve;
- (void)curveRenderFailed;
- (void)notice:(nullable NSString *)message;
- (nullable id<MTLTexture>)target:(CGSize)size using:(id<MTLCommandBuffer>)command;
@end

@interface Viewer : UIViewController <UIGestureRecognizerDelegate>
@property(nonatomic,weak,nullable) id<SpatialDisplay> spatial;
- (BOOL)beginCurve;
- (void)fitDesktop:(BOOL)enabled chord:(CGFloat)fraction;
- (CGSize)desktopViewport;
- (CGFloat)desktopAspect;
- (UIButton *)settingsMenu;
- (void)mountSessionControls:(UIStackView *)bar;
- (void)unmountSessionControls:(UIStackView *)bar;
- (UIView *)inputStrip:(NSInteger)index count:(NSInteger)count app:(NSInteger)identifier curve:(id<CurvedTarget>)curve;
- (void)returnToFlat:(nullable NSString *)message NS_SWIFT_NAME(returnToFlat(_:));
@end
@interface Viewer (AppWindows)
- (void)workspaceCommand:(NSData *)json NS_SWIFT_NAME(workspaceCommand(_:));
- (UIView *)appSurface:(NSInteger)identifier curve:(nullable id<CurvedTarget>)curve NS_SWIFT_NAME(appSurface(_:curve:));
@end
NS_ASSUME_NONNULL_END
