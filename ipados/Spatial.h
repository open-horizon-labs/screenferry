#import <UIKit/UIKit.h>
#import <Metal/Metal.h>

NS_ASSUME_NONNULL_BEGIN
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
- (CGPoint)surfacePoint:(CGPoint)video;
- (BOOL)ownsApp:(NSInteger)app owner:(nullable NSUUID *)owner NS_SWIFT_NAME(ownsApp(_:owner:));
- (void)startMomentum:(NSInteger)app owner:(nullable NSUUID *)owner at:(CGPoint)point velocity:(CGFloat)velocity remainder:(CGFloat)remainder
    NS_SWIFT_NAME(startMomentum(_:owner:at:velocity:remainder:));
- (void)advanceMomentum:(double)time;
- (void)cancelMomentum;
- (void)workspaceState:(NSData *)json NS_SWIFT_NAME(workspaceState(_:));
- (void)closeWorkspace;
@property(nonatomic,readonly) BOOL desktopRequested;
- (void)showWindowTools:(BOOL)visible apps:(BOOL)apps;
- (void)openCurve;
- (void)closeCurve;
- (void)curveRenderFailed;
- (void)notice:(nullable NSString *)message;
- (void)sessionReady:(BOOL)ready quality:(NSInteger)quality shape:(NSInteger)shape syncing:(BOOL)syncing
    NS_SWIFT_NAME(sessionReady(_:quality:shape:syncing:));
- (void)connectionStats:(NSString *)stats;
- (nullable id<MTLTexture>)target:(CGSize)size using:(id<MTLCommandBuffer>)command;
@end

@interface Viewer : UIViewController <UIGestureRecognizerDelegate>
@property(nonatomic,weak,nullable) id<SpatialDisplay> spatial;
- (BOOL)beginCurve;
- (void)fitDesktop:(BOOL)enabled chord:(CGFloat)fraction;
- (CGSize)desktopViewport;
- (CGFloat)desktopAspect;
@property(nonatomic,readonly) NSArray<NSString *> *desktopShapes;
- (void)requestShape:(NSInteger)shape;
- (void)requestQuality:(NSInteger)percent;
- (void)applyPreferences;
- (void)disconnectSession;
@property(nonatomic,readonly) BOOL fleetSpatial;
@property(nonatomic,readonly) BOOL appInputEnabled;
- (UIView *)curveInput:(NSInteger)identifier owner:(nullable NSUUID *)owner curve:(id<CurvedTarget>)curve;
- (BOOL)pinchAction:(uint8_t)type app:(NSInteger)identifier at:(CGPoint)uv steps:(int)steps
    NS_SWIFT_NAME(pinchAction(_:app:at:steps:));
- (void)updateCurveCursor;
- (void)returnToFlat:(nullable NSString *)message NS_SWIFT_NAME(returnToFlat(_:));
@end
@interface Viewer (ClipboardActions)
- (void)copyToLinux;
- (void)copyFromLinux;
- (void)syncClipboard:(BOOL)enabled;
@end

@interface Viewer (AppWindows)
- (void)openSpatialWorkspace:(NSURL *)url NS_SWIFT_NAME(openSpatialWorkspace(_:));
- (void)rejectWorkspace;
- (void)appMounted;
- (void)workspaceCommand:(NSData *)json NS_SWIFT_NAME(workspaceCommand(_:));
- (UIView *)appSurface:(NSInteger)identifier owner:(NSUUID *)owner curve:(nullable id<CurvedTarget>)curve NS_SWIFT_NAME(appSurface(_:owner:curve:));
@end
NS_ASSUME_NONNULL_END
