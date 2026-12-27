#import <UIKit/UIKit.h>
#import <sys/resource.h>
#import <CoreImage/CoreImage.h>
#import <VideoToolbox/VideoToolbox.h>
#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#import <arpa/inet.h>
#import <sys/socket.h>
#import <unistd.h>
#import <fcntl.h>

#if TARGET_OS_VISION
#import <netinet/tcp.h>
#import "Spatial.h"
static const char kMagic[]="DCS9";
enum { kTileWidth=2560, kTileHeight=1440 };
@class RemoteCursor;
typedef struct { uint32_t pts; uint16_t decodeUS, epoch; } FrameReport;
#else
#import "TabletPicker.h"
#import "Tailnet.h"
static const char kMagic[]="DCS6";
typedef struct { uint32_t pts; uint16_t decodeUS; BOOL enabled; } FrameReport;
#endif
enum { kMaxAccessUnit=8*1024*1024 };
static BOOL readAll(int fd, void *dst, size_t length) {
    uint8_t *p = dst;
    while (length) {
        ssize_t n = recv(fd,p,length,0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return NO;
        p += n; length -= n;
    }
    return YES;
}
static BOOL sendAll(int fd, const void *src, size_t length) {
    const uint8_t *p = src;
    int flags=0;
#if TARGET_OS_VISION
    // Only the greeting and Wi-Fi bridge run on workers. Don't let upstream
    // congestion stall the display link, pointer or controls on the main queue.
    if (NSThread.isMainThread) flags=MSG_DONTWAIT;
#endif
    while (length) {
        ssize_t n = send(fd,p,length,flags);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) {
            if (flags && p!=src) shutdown(fd,SHUT_RDWR); // Never follow a partial record with another.
            return NO;
        }
        p += n; length -= n;
    }
    return YES;
}
static unsigned prefix(const uint8_t *p, NSUInteger n) {
    if (n >= 3 && !p[0] && !p[1]) {
        if (p[2] == 1) return 3;
        if (n >= 4 && !p[2] && p[3] == 1) return 4;
    }
    return 0;
}

@interface Stream : NSObject
@property(nonatomic,readonly) int fd;
@property(nonatomic,copy) NSString *viewerTicket;
@property(nonatomic,strong) CIImage *pending; // One complete picture. Never shared between connections.
@property(nonatomic) FrameReport report; // Protected by the same lock as pending.
#if TARGET_OS_VISION
@property(nonatomic,strong) RemoteCursor *cursor;
@property(nonatomic) BOOL fleet, trackpad;
#else
@property(nonatomic) BOOL fleet, guest;
@property(nonatomic) unsigned permittedInput, offeredInput, initialInput;
#endif
@property(atomic,copy) NSString *failure;
@property(nonatomic) BOOL ended; // one side said goodbye, so this is not a lost link
@property(nonatomic,copy) NSString *link; // "USB" or "Wi-Fi"
@property(atomic) uint64_t received; // bytes of video so far
- (instancetype)initWithFD:(int)fd;
@end

@implementation Stream
- (instancetype)initWithFD:(int)fd {
    if ((self=[super init])) _fd=fd;
    return self;
}
- (void)dealloc { close(_fd); }
@end

#if TARGET_OS_VISION
#include "Cursor.inc"
#endif

// All upstream records after startup share the main queue, including multipart
// clipboard sends. A full socket may lose a sample, never stall input or split a record.
static void feedback(int fd, uint8_t action, uint32_t tag, uint16_t us) {
    uint8_t msg[]={action,tag>>24,tag>>16,tag>>8,tag,us>>8,us};
#if TARGET_OS_VISION
    sendAll(fd,msg,sizeof msg);
#else
    ssize_t n=send(fd,msg,sizeof msg,MSG_DONTWAIT);
    if (n>0 && n!=sizeof msg) shutdown(fd,SHUT_RDWR);
#endif
}

// Each elementary stream has independent parameter sets and reference pictures.
@interface H264Decoder : NSObject
@property(nonatomic,copy) NSString *failure;
#if TARGET_OS_VISION
@property(nonatomic,strong) CIImage *tile;
#endif
- (CIImage *)decode:(const uint8_t *)p length:(NSUInteger)n timestamp:(uint64_t)pts;
@end
@implementation H264Decoder {
    NSData *_sps, *_pps;
    VTDecompressionSessionRef _decoder;
    CMVideoFormatDescriptionRef _format;
}
- (void)clearDecoder {
    if (_decoder) { VTDecompressionSessionInvalidate(_decoder); CFRelease(_decoder); _decoder=NULL; }
    if (_format) { CFRelease(_format); _format=NULL; }
}
- (void)dealloc { [self clearDecoder]; }
- (CIImage *)decode:(const uint8_t *)p length:(NSUInteger)n timestamp:(uint64_t)pts {
    NSUInteger offset=0;
    // Decode is synchronous, so the sample can borrow this storage until the call returns.
    __attribute__((objc_precise_lifetime)) NSMutableData *avcc=[NSMutableData dataWithCapacity:n];
    uint8_t picture=0;
    while (offset<n) {
        unsigned start=prefix(p+offset,n-offset);
        if (!start) { self.failure=@"Invalid H.264 packet."; return nil; }
        NSUInteger begin=offset+start, end=begin;
        while (end<n && !prefix(p+end,n-end)) end++;
        if (end==begin) { self.failure=@"Empty H.264 unit."; return nil; }
        uint8_t type=p[begin]&31;
        if (type==7 || type==8) {
            NSData *old=type==7 ? _sps : _pps;
            if (old.length!=end-begin || memcmp(old.bytes,p+begin,end-begin)) {
                [self clearDecoder];
                NSData *value=[NSData dataWithBytes:p+begin length:end-begin];
                if (type==7) _sps=value; else _pps=value;
            }
        } else {
            uint32_t length=htonl((uint32_t)(end-begin));
            [avcc appendBytes:&length length:4]; [avcc appendBytes:p+begin length:end-begin];
            if (type==1 || type==5) picture=type;
        }
        offset=end;
    }
    if (!picture || !_sps || !_pps) return nil;
    if (!_decoder) {
#if TARGET_OS_VISION
        if (picture!=5) { self.failure=@"Expected an H.264 keyframe."; return nil; }
#endif
        const uint8_t *sets[]={_sps.bytes,_pps.bytes};
        size_t sizes[]={_sps.length,_pps.length};
        OSStatus e=CMVideoFormatDescriptionCreateFromH264ParameterSets(NULL,2,sets,sizes,4,&_format);
        NSDictionary *spec=@{(__bridge NSString *)kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder:@YES};
        NSDictionary *attrs=@{(__bridge NSString *)kCVPixelBufferMetalCompatibilityKey:@YES};
        if (!e) e=VTDecompressionSessionCreate(NULL,_format,(__bridge CFDictionaryRef)spec,
                              (__bridge CFDictionaryRef)attrs,NULL,&_decoder);
        if (e) { self.failure=[NSString stringWithFormat:@"Hardware decoder could not start (%d).",(int)e]; return nil; }
    }
    CMBlockBufferRef block=NULL; CMSampleBufferRef sample=NULL;
    size_t len=avcc.length;
    OSStatus e=CMBlockBufferCreateWithMemoryBlock(NULL,avcc.mutableBytes,len,kCFAllocatorNull,NULL,0,len,0,&block);
    CMSampleTimingInfo timing={kCMTimeInvalid,CMTimeMake((int64_t)pts,1000000),kCMTimeInvalid};
    if (!e) e=CMSampleBufferCreateReady(NULL,block,_format,1,1,&timing,1,&len,&sample);
    __block OSStatus outputError=noErr;
    __block CIImage *result=nil;
    if (!e) e=VTDecompressionSessionDecodeFrameWithOutputHandler(_decoder,sample,0,NULL,
        ^(OSStatus err, VTDecodeInfoFlags flags, CVImageBufferRef image, CMTime t, CMTime duration) {
            outputError=err;
            if (!err && image && !(flags & kVTDecodeInfo_FrameDropped))
                result=[CIImage imageWithCVPixelBuffer:image];
        });
    if (sample) CFRelease(sample);
    if (block) CFRelease(block);
    if (e || outputError) self.failure=[NSString stringWithFormat:@"H.264 decoding failed (%d).",(int)(e ?: outputError)];
    return self.failure ? nil : result;
}
@end

#if TARGET_OS_VISION
// References advance on decode, not presentation: a superseded frame may
// supply the untouched tile of the next picture. Never resume on a failed pair.
static CIImage *decodePair(NSData *packet, uint64_t pts, H264Decoder *left, H264Decoder *right, Stream *stream) {
    const uint8_t *bytes=packet.bytes;
    uint32_t size=0;
    if (packet.length>=4) memcpy(&size,bytes,4);
    size=ntohl(size);
    if (packet.length<=4 || size>kMaxAccessUnit || size>packet.length-4 || packet.length-4-size>kMaxAccessUnit) {
        stream.failure=@"Invalid 5K frame size.";
        return nil;
    }
    NSUInteger other=packet.length-4-size;
    __block CIImage *a=nil, *b=nil;
    if (size && other) {
        dispatch_apply(2,dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^(size_t index) {
            @autoreleasepool {
                if (index==0) a=[left decode:bytes+4 length:size timestamp:pts];
                else b=[right decode:bytes+4+size length:other timestamp:pts];
            }
        });
    } else if (size && right.tile) {
        a=[left decode:bytes+4 length:size timestamp:pts];
        b=right.tile;
    } else if (other && left.tile) {
        a=left.tile;
        b=[right decode:bytes+4 length:other timestamp:pts];
    }
    if (!a || !b) { stream.failure=left.failure ?: right.failure ?: @"Incomplete 5K frame."; return nil; }
    CGRect tile=CGRectMake(0,0,kTileWidth,kTileHeight);
    if (!CGRectEqualToRect(a.extent,tile) || !CGRectEqualToRect(b.extent,tile)) {
        stream.failure=@"Unexpected 5K tile dimensions.";
        return nil;
    }
    left.tile=a; right.tile=b;
    return [a imageByCompositingOverImage:[b imageByApplyingTransform:CGAffineTransformMakeTranslation(kTileWidth,0)]];
}
#endif

@interface InputSurface : UIView <UIGestureRecognizerDelegate>
@property(nonatomic,readonly) BOOL buttonHeld;
#if TARGET_OS_VISION
@property(nonatomic) NSInteger appID;
@property(nonatomic,copy) NSUUID *owner;
- (void)cancelInteraction;
@property(nonatomic,weak) id<CurvedTarget> curve;
- (CGPoint)contentPoint:(CGPoint)p;
@property(nonatomic,strong) UIImageView *cursor;
#else
@property(nonatomic,copy) NSArray<UIGestureRecognizer *> *touchGestures;
@property(nonatomic,readonly) unsigned selectedInput;
@property(nonatomic,readonly) BOOL inputArmed;
- (void)selectInput:(unsigned)roles;
- (void)releaseInput;
#endif
- (void)setupPointer:(void (^)(uint8_t,CGPoint,int))input;
- (void)setSharing:(BOOL)enabled;
@end
@implementation InputSurface {
#if !TARGET_OS_VISION
    NSMutableIndexSet *_held;
#endif
    void (^_input)(uint8_t,CGPoint,int);
    UIHoverGestureRecognizer *_hover;
    UIPanGestureRecognizer *_wheel;
    BOOL _inside, _secondary;
    __weak UITouch *_button;
    CGPoint _point, _remainder;
}
#if !TARGET_OS_VISION
- (BOOL)canBecomeFirstResponder { return _selectedInput!=0; }
- (void)releaseInput {
    if (_inputArmed) _input(19,CGPointZero,0);
    _inputArmed=NO;
    [_held removeAllIndexes];
    _button=nil; _inside=NO;
}
- (BOOL)resignFirstResponder {
    [self releaseInput];
    return [super resignFirstResponder];
}
- (void)regainFocus:(NSNotification *)note {
    if (!_selectedInput || _inputArmed || !self.window.isKeyWindow ||
        self.window.windowScene.activationState!=UISceneActivationStateForegroundActive) return;
    if (self.isFirstResponder || [self becomeFirstResponder]) {
        _input(19,CGPointZero,_selectedInput);
        _inputArmed=YES;
    }
}
- (BOOL)keys:(NSSet<UIPress *> *)presses down:(BOOL)down {
    if (!_inputArmed || !(_selectedInput&SFKeyboard) || !self.isFirstResponder || !self.window.isKeyWindow ||
        self.window.windowScene.activationState!=UISceneActivationStateForegroundActive) return NO;
    BOOL handled=NO;
    // UIKit batches are unordered. Press modifiers first, release them last.
    for (int pass=0; pass<2; pass++) for (UIPress *press in presses) {
        NSUInteger usage=press.key.keyCode;
        BOOL modifier=usage>=224;
        if (usage<4 || usage>231 || modifier!=(pass==0 ? down : !down)) continue;
        handled=YES;
        if ([_held containsIndex:usage]==down) continue;
        if (down) [_held addIndex:usage]; else [_held removeIndex:usage];
        _input(down ? 17 : 18,CGPointZero,(int)usage);
    }
    return handled;
}
- (void)pressesBegan:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
    if (![self keys:presses down:YES]) [super pressesBegan:presses withEvent:event];
}
- (void)pressesEnded:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
    if (![self keys:presses down:NO]) [super pressesEnded:presses withEvent:event];
}
- (void)pressesCancelled:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
    [self releaseInput];
    [super pressesCancelled:presses withEvent:event];
    [self regainFocus:nil];
}
#endif
- (BOOL)buttonHeld { return _button!=nil; }
- (void)setupPointer:(void (^)(uint8_t,CGPoint,int))input {
    _input=[input copy];
    _hover=[[UIHoverGestureRecognizer alloc] initWithTarget:self action:@selector(hover:)];
    _hover.allowedTouchTypes=@[@(UITouchTypeIndirectPointer)];
    _hover.delegate=self;
    _wheel=[[UIPanGestureRecognizer alloc] initWithTarget:self action:@selector(wheel:)];
    _wheel.allowedTouchTypes=@[]; // Scroll events only, not drags or pinches.
    _wheel.allowedScrollTypesMask=UIScrollTypeMaskAll;
    _hover.enabled=_wheel.enabled=NO;
    [self addGestureRecognizer:_hover]; [self addGestureRecognizer:_wheel];
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center addObserver:self selector:@selector(lostFocus:) name:UIWindowDidResignKeyNotification object:nil];
    [center addObserver:self selector:@selector(lostFocus:) name:UISceneWillDeactivateNotification object:nil];
#if !TARGET_OS_VISION
    _held=[NSMutableIndexSet indexSet];
    [center addObserver:self selector:@selector(regainFocus:) name:UIWindowDidBecomeKeyNotification object:nil];
    [center addObserver:self selector:@selector(regainFocus:) name:UISceneDidActivateNotification object:nil];
#endif
}
// Scrolling under a stationary cursor must not cancel the hover that owns focus.
- (BOOL)gestureRecognizer:(UIGestureRecognizer *)gesture shouldRecognizeSimultaneouslyWithGestureRecognizer:(UIGestureRecognizer *)other {
    return gesture==_hover && other==_wheel;
}
- (void)exitPointer {
    if (_button) { _input(4,_point,0); _button=nil; }
    if (_inside) { _input(7,_point,0); _inside=NO; }
}
- (void)didMoveToWindow {
    [super didMoveToWindow];
#if TARGET_OS_VISION
    if (!self.window) [self exitPointer];
#else
    if (!self.window) [self releaseInput];
#endif
}
- (void)lostFocus:(NSNotification *)note {
    if (note.object!=self.window && note.object!=self.window.windowScene) return;
#if TARGET_OS_VISION
    if (_hover.enabled) { [self exitPointer]; _input(7,_point,3); }
#else
    [self releaseInput];
#endif
}
- (void)setSharing:(BOOL)enabled {
#if TARGET_OS_VISION
    if (enabled==_hover.enabled) return;
    if (!enabled) [self exitPointer];
    _input(7,_point,enabled ? 4 : 5);
    _hover.enabled=_wheel.enabled=enabled;
#else
    if (!enabled) [self selectInput:0];
#endif
}
#if !TARGET_OS_VISION
- (void)selectInput:(unsigned)roles {
    if (roles==_selectedInput) return;
    [self releaseInput];
    _selectedInput=roles;
    BOOL pointer=(roles&(SFMouse|SFTrackpad))!=0;
    for (UIGestureRecognizer *g in self.touchGestures)
        g.allowedTouchTypes=pointer ? @[@(UITouchTypeDirect),@(UITouchTypeIndirect),@(UITouchTypePencil)] :
            @[@(UITouchTypeDirect),@(UITouchTypeIndirect),@(UITouchTypeIndirectPointer),@(UITouchTypePencil)];
    _hover.enabled=_wheel.enabled=pointer;
    if (roles) [self regainFocus:nil]; else [self resignFirstResponder];
}
#endif
#if TARGET_OS_VISION
// Cancel recognizers while the old map is still installed. A delayed touch-up
// must not turn into a click, drag or inertial scroll on the new atlas.
- (void)cancelInteraction {
    [self exitPointer];
    for (UIGestureRecognizer *gesture in self.gestureRecognizers) {
        if (!gesture.enabled) continue;
        gesture.enabled=NO;
        gesture.enabled=YES;
    }
}
- (CGPoint)contentPoint:(CGPoint)p {
    if (!self.curve) return p;
    CGSize size=self.bounds.size;
    CGPoint uv=[self.curve videoPoint:CGPointMake(p.x/MAX(1,size.width),p.y/MAX(1,size.height))];
    return CGPointMake(uv.x*size.width,uv.y*size.height);
}
- (BOOL)pointInside:(CGPoint)p withEvent:(UIEvent *)event {
    if (![super pointInside:p withEvent:event]) return NO;
    return !self.curve || CGRectContainsPoint(self.bounds,[self contentPoint:p]);
}
#endif
- (BOOL)track:(CGPoint)p {
#if TARGET_OS_VISION
    if (!(_button && self.curve) && ![self pointInside:p withEvent:nil]) { [self exitPointer]; return NO; }
#else
    if (!_inputArmed || !self.window.isKeyWindow || self.window.windowScene.activationState!=UISceneActivationStateForegroundActive ||
        ![self pointInside:p withEvent:nil]) { [self exitPointer]; return NO; }
#endif
    _point=p;
    if (!_inside) { _inside=YES; _input(7,p,1); }
    return YES;
}
- (void)hover:(UIHoverGestureRecognizer *)g {
    // UIKit pauses hover while a button is down; the touch carries drag motion then.
    if (!_hover.enabled || _button) return;
    if (g.state==UIGestureRecognizerStateBegan || g.state==UIGestureRecognizerStateChanged) {
        if ([self track:[g locationInView:self]]) _input(0,_point,0);
    } else [self exitPointer];
}
- (void)touchesBegan:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    [super touchesBegan:touches withEvent:event];
    if (!_hover.enabled || _button) return;
    for (UITouch *touch in touches) {
        if (touch.type!=UITouchTypeIndirectPointer || ![self track:[touch locationInView:self]]) continue;
        _button=touch;
        _secondary=(event.buttonMask & UIEventButtonMaskSecondary)!=0;
        _input(7,_point,2);
        _input(_secondary ? 8 : 1,_point,0);
        break;
    }
}
- (void)touchesMoved:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    [super touchesMoved:touches withEvent:event];
    if (_button && [touches containsObject:_button] && [self track:[_button locationInView:self]])
        _input(0,_point,0);
}
- (void)touchesEnded:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    [super touchesEnded:touches withEvent:event];
    if (_button && [touches containsObject:_button] && [self track:[_button locationInView:self]]) {
        _input(_secondary ? 9 : 2,_point,0);
        _button=nil;
    }
}
- (void)touchesCancelled:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    [super touchesCancelled:touches withEvent:event];
    if (_button && [touches containsObject:_button]) [self exitPointer];
}
- (void)wheel:(UIPanGestureRecognizer *)g {
    if (!g.enabled || g.state==UIGestureRecognizerStateCancelled) return;
    if (g.state==UIGestureRecognizerStateBegan) {
        _remainder=CGPointZero;
        if (!_inside && ![self track:[g locationInView:self]]) return;
    }
    if (!_inside) return;
    CGPoint delta=[g translationInView:self]; [g setTranslation:CGPointZero inView:self];
    _remainder.x-=delta.x; _remainder.y-=delta.y;
    int x=(int)(_remainder.x/24), y=(int)(_remainder.y/24);
    if (x) { _input(10,_point,x); _remainder.x-=x*24; }
    if (y) { _input(3,_point,y); _remainder.y-=y*24; }
}
@end

// A pinch scroll belongs to the surface and point where it began. UIKit's
// translation includes motion before the pan passed its recognition threshold.
@interface ScrollPan : UIPanGestureRecognizer
@property(nonatomic) CGPoint origin;
@property(nonatomic) NSInteger sent;
#if TARGET_OS_VISION
@property(nonatomic) CFTimeInterval lastMotion;
#endif
@end
@implementation ScrollPan
@end

@interface Canvas : InputSurface
@end
@implementation Canvas
+ (Class)layerClass { return CAMetalLayer.class; }
@end

#if TARGET_OS_VISION
@interface AppPanel : UIView
@property(nonatomic) NSInteger appID;
@property(nonatomic,copy) NSUUID *owner;
@property(nonatomic,strong) Canvas *canvas;
@property(nonatomic,strong) id<CurvedTarget> curve;
@property(nonatomic) CGSize source;
@property(nonatomic) BOOL drawing, rendered;
@property(nonatomic,copy) void (^attached)(void);
@end
@implementation AppPanel
- (void)didMoveToWindow {
    [super didMoveToWindow];
    if (self.window && self.attached) self.attached();
}
- (void)setHidden:(BOOL)hidden {
    [super setHidden:hidden];
    if (hidden) [_curve invalidatePicture];
}
- (void)layoutSubviews {
    [super layoutSubviews];
    if (!_source.width || !_source.height) return;
    CGFloat s=MIN(self.bounds.size.width/_source.width,self.bounds.size.height/_source.height);
    _canvas.frame=CGRectMake((self.bounds.size.width-s*_source.width)/2,(self.bounds.size.height-s*_source.height)/2,
                             s*_source.width,s*_source.height);
}
@end
@interface Viewer (Workspace)
- (void)receiveWorkspace:(NSData *)data;
- (void)resetWorkspaceInput;
- (BOOL)acceptsSurface:(InputSurface *)surface;
- (void)spatialChoices;
- (void)reviewSpatialLink;
- (BOOL)hasCurvedApp;
- (void)appEvent:(uint8_t)type point:(CGPoint)p steps:(int)steps surface:(InputSurface *)surface;
- (BOOL)sendApp:(NSInteger)identifier type:(uint8_t)type uv:(CGPoint)uv steps:(int)steps;
- (CIImage *)drawWorkspace:(CIImage *)atlas command:(id<MTLCommandBuffer>)cmd colorSpace:(CGColorSpaceRef)cs;
@end
#endif

#include "WiFi.inc"
#include "ViewerChannel.inc"

#if TARGET_OS_VISION
static void SFSetDisplayAwake(BOOL awake) {
    UIApplication.sharedApplication.idleTimerDisabled=awake;
}
// Ornaments live outside the video viewport.
#define kCorner SFDesktopInset()
static const struct { const char *name; int width, height; } kShapes[]={
    {"Standard",2240,1260},{"Wide",2944,1260},{"Ultrawide",4096,1152},{"5K Ultrawide",2*kTileWidth,kTileHeight}
};
enum { kShapeCount=sizeof kShapes / sizeof kShapes[0] };

static void sizeWindow(UIWindowScene *scene, CGSize current, CGFloat aspect, BOOL flexible) {
    CGFloat minimum=2*kCorner+240;
    CGFloat height=MAX(minimum,current.height);
    CGFloat margins=2*kCorner;
    CGSize size=flexible ? current : CGSizeMake(margins+(height-2*kCorner)*aspect,height);
    UIWindowSceneGeometryPreferencesVision *geometry=[[UIWindowSceneGeometryPreferencesVision alloc] initWithSize:size];
    geometry.minimumSize=CGSizeMake(margins+(flexible ? 428 : 240*aspect),minimum);
    geometry.resizingRestrictions=flexible ? UIWindowSceneResizingRestrictionsFreeform : UIWindowSceneResizingRestrictionsUniform;
    [scene requestGeometryUpdateWithPreferences:geometry errorHandler:nil];
}
#endif

#if !TARGET_OS_VISION
#include "FleetProfiles.inc"

@interface Viewer : UIViewController <UIGestureRecognizerDelegate,UIAdaptivePresentationControllerDelegate>
- (void)showWorkspace:(NSDictionary *)destination;
- (void)listen;
- (void)stop;
@end
#else
@class ClipboardControls;
@interface Viewer (Clipboard)
- (void)setupClipboard;
- (BOOL)clipboardSyncing;
- (void)startClipboard;
- (void)stopClipboard;
- (void)receiveClipboard:(NSData *)text;
@end
#endif
@implementation Viewer {
    Canvas *_canvas;
    UILabel *_status;
    WiFi *_fleet;
#if !TARGET_OS_VISION
    UILabel *_stats;
    UIButton *_resolution;
    UIButton *_appsButton;
    NSDictionary *_mediaProfile;
    UINavigationController *_mediaNav;
    __weak UINavigationController *_workspaceSheet;
    UIButton *_mediaButton;
    unsigned _resumeInput;
    UIScrollView *_computers;
    __weak SFTabletPicker *_appPicker;
    BOOL _canPickApps, _appsEmpty, _appRequest;
    CGSize _windowPixels;
    double _resizeAfter;
#endif
    uint64_t _receivedStart;
    UIActivityIndicatorView *_switching;
    NSTimer *_switchTimeout;
    int _pendingPercent, _resolutionPercent;
    NSUInteger _frames;
    double _sampleStart, _cpuStart;

    WiFi *_wifi; UIStackView *_picker;
    dispatch_source_t _listener;
    Stream *_stream;
    SFViewerChannel *_viewerChannel;
    id<MTLCommandQueue> _commands;
    CIContext *_context;
    CGSize _video;
    CADisplayLink *_display;
    BOOL _presented, _drawing, _pressed, _overlaysHidden, _pointer, _scrolls, _showStats;
#if TARGET_OS_VISION
    int _shape, _previousShape;
    BOOL _sharePointer;
    UIImageView *_cursorView;
    NSDictionary *_pendingSpatialLink;
    BOOL _curved;
    NSHashTable<InputSurface *> *_curveInputs;
    __weak InputSurface *_desktopInput;
    CIImage *_lastImage;
    BOOL _repaint;
    ClipboardControls *_clips;
    NSHashTable<AppPanel *> *_appSurfaces;
    NSData *_workspaceData;
    NSNumber *_focusedOutput;
    BOOL _desktopRendered;
    NSDictionary<NSNumber *,NSValue *> *_crops;
    CGRect _desktopCrop;
    CGSize _desktopMode;
    BOOL _fitDesktop;
    CGFloat _desktopChord;
    uint16_t _epoch;
    BOOL _reshaping, _reshapeTried; // a shape was asked for; the computer has connected again since
#endif
}
- (void)viewDidLoad {
    [super viewDidLoad];
    self.view.backgroundColor=UIColor.blackColor;
    _canvas=[Canvas new]; [self.view addSubview:_canvas];
    CAMetalLayer *layer=(CAMetalLayer *)_canvas.layer;
    layer.device=MTLCreateSystemDefaultDevice(); layer.framebufferOnly=NO;
    _commands=[layer.device newCommandQueue];
    _context=[CIContext contextWithMTLDevice:layer.device];
    _status=[UILabel new]; _status.numberOfLines=0; _status.textAlignment=NSTextAlignmentCenter;
    _status.textColor=UIColor.whiteColor; _status.font=[UIFont preferredFontForTextStyle:UIFontTextStyleTitle2];
    [self.view addSubview:_status];
    _switching=[[UIActivityIndicatorView alloc] initWithActivityIndicatorStyle:UIActivityIndicatorViewStyleLarge];
    _switching.color=UIColor.whiteColor;
    [self.view addSubview:_switching];
    _picker=[UIStackView new];_picker.axis=UILayoutConstraintAxisVertical;_picker.spacing=10;
#if TARGET_OS_VISION
    [self.view addSubview:_picker];
    _canvas.clipsToBounds=YES;
    _curveInputs=[NSHashTable weakObjectsHashTable];
    _cursorView=[UIImageView new];
    [_canvas addSubview:_cursorView];
    // The computer's own keyboard and pointer drive the desktop; stray pinches while typing must not click.
    _pointer=[NSUserDefaults.standardUserDefaults boolForKey:@"pinchPointer"];
    [NSUserDefaults.standardUserDefaults registerDefaults:@{@"pinchScroll":@YES}];
    _scrolls=[NSUserDefaults.standardUserDefaults boolForKey:@"pinchScroll"];
    _shape=(int)MAX(0,MIN(kShapeCount-1,[NSUserDefaults.standardUserDefaults integerForKey:@"shape"]));
    _sharePointer=[NSUserDefaults.standardUserDefaults boolForKey:@"sharePointer"];
#else
    _computers=[UIScrollView new];
    _computers.contentInsetAdjustmentBehavior=UIScrollViewContentInsetAdjustmentNever;
    [_computers addSubview:_picker];
    [self.view addSubview:_computers];
    _pointer=_scrolls=YES;
    _overlaysHidden=[NSUserDefaults.standardUserDefaults boolForKey:@"hideStreamOverlays"];
    _resolution=[UIButton buttonWithType:UIButtonTypeSystem];
    _resolution.configuration=UIButtonConfiguration.tintedButtonConfiguration;
    _resolution.showsMenuAsPrimaryAction=YES; _resolution.hidden=YES;
    [self.view addSubview:_resolution];
    _appsButton=[UIButton buttonWithType:UIButtonTypeSystem];
    UIButtonConfiguration *apps=UIButtonConfiguration.filledButtonConfiguration;
    apps.title=@"Apps"; apps.image=[UIImage systemImageNamed:@"square.grid.2x2"];
    apps.imagePadding=6;
    _appsButton.configuration=apps;
    _appsButton.accessibilityIdentifier=@"stream.apps";
    _appsButton.hidden=YES;
    [_appsButton addTarget:self action:@selector(showApps) forControlEvents:UIControlEventTouchUpInside];
    [self.view addSubview:_appsButton];
#endif
    _wifi=[WiFi new];__weak Viewer *viewer=self;
    _wifi.changed=^{
        Viewer *v=viewer;
        if (!v || v->_fleet) return;
        [viewer refreshPicker];
    };
    _wifi.acceptStream=^BOOL(int fd,NSString *ticket){
        Viewer *v=viewer;
        if (!v || v->_fleet || v.presentedViewController) return NO;
        Stream *s=[[Stream alloc] initWithFD:fd]; s.link=@"Wi-Fi"; [v receive:s]; return YES;
    };
#if TARGET_OS_VISION
    [NSUserDefaults.standardUserDefaults registerDefaults:@{@"showStats":@YES}];
#else
    _stats=[UILabel new]; _stats.numberOfLines=0; _stats.textAlignment=NSTextAlignmentCenter; _stats.hidden=YES;
    _stats.font=[UIFont monospacedDigitSystemFontOfSize:11 weight:UIFontWeightMedium];
    _stats.textColor=UIColor.whiteColor; _stats.backgroundColor=[UIColor colorWithWhite:0 alpha:0.55];
    _stats.layer.cornerRadius=6; _stats.clipsToBounds=YES;
#endif
    _showStats=[NSUserDefaults.standardUserDefaults boolForKey:@"showStats"];
#if !TARGET_OS_VISION
    [self.view addSubview:_stats];
    _mediaButton=[UIButton buttonWithConfiguration:UIButtonConfiguration.filledButtonConfiguration primaryAction:nil];
    [_mediaButton setTitle:@"Media" forState:UIControlStateNormal];
    _mediaButton.accessibilityIdentifier=@"media.show";
    _mediaButton.accessibilityHint=@"Show media controls to mute or leave.";
    [_mediaButton addTarget:self action:@selector(showMedia) forControlEvents:UIControlEventTouchUpInside];
    _mediaButton.hidden=YES;
    [self.view addSubview:_mediaButton];
#endif
    _canvas.multipleTouchEnabled=YES;
    UITapGestureRecognizer *tap=[[UITapGestureRecognizer alloc] initWithTarget:self action:@selector(tap:)];
    [_canvas addGestureRecognizer:tap];
#if TARGET_OS_VISION
    // A pinch and drag scrolls, as it does everywhere on visionOS; the computer's pointer does the dragging.
    ScrollPan *drag=[[ScrollPan alloc] initWithTarget:self action:@selector(scroll:)];
#else
    UIPanGestureRecognizer *drag=[[UIPanGestureRecognizer alloc] initWithTarget:self action:@selector(drag:)];
#endif
    drag.maximumNumberOfTouches=1; [_canvas addGestureRecognizer:drag]; [tap requireGestureRecognizerToFail:drag];
    ScrollPan *scroll=[[ScrollPan alloc] initWithTarget:self action:@selector(scroll:)];
    scroll.minimumNumberOfTouches=2; scroll.maximumNumberOfTouches=2; [_canvas addGestureRecognizer:scroll];
#if TARGET_OS_VISION
    // Reserve indirect pointer touches for real button edges, never also a pinch tap/pan.
    tap.allowedTouchTypes=drag.allowedTouchTypes=scroll.allowedTouchTypes=@[@(UITouchTypeDirect),@(UITouchTypeIndirect)];
    drag.delegate=scroll.delegate=self;
    [_canvas setupPointer:^(uint8_t action,CGPoint point,int steps){
        if (action!=7 || steps<4) [viewer.spatial cancelMomentum];
        [viewer event:action point:point steps:steps];
    }];
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center addObserver:self selector:@selector(stopMomentum:) name:UIWindowDidResignKeyNotification object:nil];
    [center addObserver:self selector:@selector(stopMomentum:) name:UISceneWillDeactivateNotification object:nil];
    [self setupClipboard];
    _appSurfaces=[NSHashTable weakObjectsHashTable];
    _desktopChord=1;
#else
    UITapGestureRecognizer *toggle=[[UITapGestureRecognizer alloc] initWithTarget:self action:@selector(toggleOverlays)];
    toggle.numberOfTouchesRequired=2;
    [_canvas addGestureRecognizer:toggle];
    [toggle requireGestureRecognizerToFail:scroll];
    [tap requireGestureRecognizerToFail:toggle];
    _canvas.touchGestures=@[tap,drag,scroll,toggle];
    [_canvas setupPointer:^(uint8_t action,CGPoint point,int steps){
        if (action!=7) [viewer event:action point:point steps:steps];
    }];
#endif
#if TARGET_OS_VISION
    [[NSNotificationCenter defaultCenter] addObserver:self selector:@selector(listen) name:UIApplicationDidBecomeActiveNotification object:nil];
    [[NSNotificationCenter defaultCenter] addObserver:self selector:@selector(stop) name:UIApplicationDidEnterBackgroundNotification object:nil];
#endif
}
#if TARGET_OS_VISION
- (CGSize)desktopMode {
    return _desktopMode.width ? _desktopMode : _video;
}
- (CGFloat)desktopAspect {
    return _video.height ? _video.width/_video.height : 0;
}
- (void)sizeDesktopWindow {
    if (self.view.window && _video.width)
        sizeWindow(self.view.window.windowScene,self.view.window.bounds.size,_desktopChord*self.desktopAspect,_fitDesktop);
}
- (void)fitDesktop:(BOOL)enabled chord:(CGFloat)fraction {
    if (_fitDesktop==enabled && _desktopChord==fraction) return;
    _fitDesktop=enabled;
    _desktopChord=fraction;
    [self sizeDesktopWindow];
}
- (CGSize)desktopViewport {
    CGSize size=self.view.bounds.size;
    return CGSizeMake(MAX(0,size.width-2*kCorner),MAX(0,size.height-2*kCorner));
}
- (NSArray<NSString *> *)desktopShapes {
    NSMutableArray *names=[NSMutableArray arrayWithCapacity:kShapeCount];
    for (int i=0;i<kShapeCount;i++)
        [names addObject:[NSString stringWithFormat:@"%s · %d × %d",kShapes[i].name,kShapes[i].width,kShapes[i].height]];
    return names;
}
- (BOOL)fleetSpatial { return _stream.fleet; }
- (BOOL)appInputEnabled { return !_stream.fleet || _stream.trackpad; }
- (void)requestShape:(NSInteger)i {
    if (_stream.fleet) return;
    if (!_presented || _pendingPercent || i<0 || i>=kShapeCount || i==_shape) return;
    uint8_t request[]={5,0,0,0,0,0,1};
    if (!sendAll(_stream.fd,request,sizeof request)) { [self resolutionNotice:@"Couldn’t request the new shape"]; return; }
    _previousShape=_shape; _shape=(int)i; _reshaping=YES; _reshapeTried=NO;
    [NSUserDefaults.standardUserDefaults setInteger:i forKey:@"shape"];
    [self beginSwitch:100 status:[NSString stringWithFormat:@"Switching to %s…",kShapes[i].name]];
}
- (void)requestQuality:(NSInteger)percent {
    if (_stream.fleet) return;
    if (!_presented || _pendingPercent || percent==_resolutionPercent || (percent!=100 && percent!=75 && percent!=50)) return;
    uint8_t request[]={5,0,0,0,0,0,(uint8_t)percent};
    if (sendAll(_stream.fd,request,sizeof request))
        [self beginSwitch:(int)percent status:@"Changing stream resolution…"];
    else [self resolutionNotice:@"Couldn’t request resolution change"];
}
- (void)applyPreferences {
    [_viewerChannel invalidateClick];
    NSUserDefaults *prefs=NSUserDefaults.standardUserDefaults;
    _pointer=[prefs boolForKey:@"pinchPointer"];
    _scrolls=[prefs boolForKey:@"pinchScroll"];
    _sharePointer=[prefs boolForKey:@"sharePointer"];
    _showStats=[prefs boolForKey:@"showStats"];
    if (!_scrolls) [self.spatial cancelMomentum];
    [self updateOverlays];
}
- (void)disconnectSession {
    if (_presented && !_pendingPercent) [self leave];
}
- (BOOL)beginCurve {
    if (!_stream || !_presented || _pendingPercent) return NO;
    [self.spatial cancelMomentum];
    [_canvas exitPointer];
    _curved=YES;
    _canvas.hidden=YES;
    self.view.backgroundColor=UIColor.clearColor;
    [self updateOverlays];
    _repaint=YES;
    return YES;
}
- (void)returnToFlat:(NSString *)message {
    [_desktopInput setSharing:NO];
    _curved=NO;
    _canvas.hidden=!_stream;
    [self updateOverlays];
    _repaint=YES;
    if (message) [self resolutionNotice:message];
}
- (CGPoint)desktopPoint:(CGPoint)p inSurface:(InputSurface *)surface {
    if (!surface.curve || surface.appID) return p;
    p=[surface contentPoint:p];
    CGSize size=surface.bounds.size, canvas=_canvas.bounds.size;
    return CGPointMake(p.x*canvas.width/MAX(1,size.width), p.y*canvas.height/MAX(1,size.height));
}
- (UIView *)curveInput:(NSInteger)identifier owner:(NSUUID *)owner curve:(id<CurvedTarget>)curve {
    InputSurface *input=[InputSurface new];
    input.owner=owner;
    input.curve=curve;
    input.appID=identifier;
    input.clipsToBounds=YES;
    if (!identifier) {
        _desktopInput=input;
        input.cursor=[UIImageView new];
        [input addSubview:input.cursor];
    }
    [_curveInputs addObject:input];
    __weak InputSurface *weakInput=input;
    __weak Viewer *weakSelf=self;
    [input setupPointer:^(uint8_t action, CGPoint p, int steps) {
        Viewer *v=weakSelf;
        InputSurface *s=weakInput;
        if (!v || !s || (!s.appID && !v->_curved)) return;
        if (action==7 && steps>=4) return; // Canvas announces sharing once per session.
        [v.spatial cancelMomentum];
        if (s.appID) [v appEvent:action point:p steps:steps surface:s];
        else [v event:action point:[v desktopPoint:p inSurface:s] steps:steps];
    }];
    [input setSharing:_sharePointer && _presented && !_pendingPercent];
    return input;
}
- (void)stopMomentum:(NSNotification *)note {
    [self.spatial cancelMomentum];
}
- (BOOL)gestureRecognizer:(UIGestureRecognizer *)recognizer shouldReceiveTouch:(UITouch *)touch {
    // Stop at pinch-down, not after the system recognizes the pan or tap.
    [self.spatial cancelMomentum];
    return YES;
}
- (BOOL)pinchAction:(uint8_t)type app:(NSInteger)identifier at:(CGPoint)uv steps:(int)steps {
    if (_stream.fleet && (!identifier || !_stream.trackpad)) return NO;
    if (!_stream || !_presented || _pendingPercent || (type==1 ? !_pointer : !_scrolls)) return NO;
    if (!identifier && (CGRectIsEmpty(_canvas.bounds) || (_workspaceData && !self.spatial.desktopRequested))) return NO;
    if (type==1 && _sharePointer) [self event:7 point:CGPointZero steps:2];
    if (identifier) {
        if (![self sendApp:identifier type:type uv:uv steps:steps]) return NO;
        return type!=1 || [self sendApp:identifier type:2 uv:uv steps:0];
    }
    CGPoint p=CGPointMake(uv.x*_canvas.bounds.size.width,uv.y*_canvas.bounds.size.height);
    [self event:type point:p steps:steps];
    if (type==1) [self event:2 point:p steps:0];
    return YES;
}
- (void)attachPinch:(InputSurface *)input {
    UITapGestureRecognizer *tap=[[UITapGestureRecognizer alloc] initWithTarget:self action:@selector(tap:)];
    ScrollPan *pan=[[ScrollPan alloc] initWithTarget:self action:@selector(scroll:)];
    tap.allowedTouchTypes=pan.allowedTouchTypes=@[@(UITouchTypeDirect),@(UITouchTypeIndirect)];
    pan.delegate=self;
    [tap requireGestureRecognizerToFail:pan];
    [input addGestureRecognizer:tap]; [input addGestureRecognizer:pan];
}
- (void)updateCurveCursor {
    InputSurface *input=_desktopInput;
    CGSize bounds=_canvas.bounds.size, plane=input.bounds.size;
    if (!input || !bounds.width || !bounds.height || !plane.width || !plane.height) return;
    CGRect cursor=_cursorView.frame;
    CGPoint a=[self.spatial surfacePoint:CGPointMake(CGRectGetMinX(cursor)/bounds.width,CGRectGetMinY(cursor)/bounds.height)];
    CGPoint b=[self.spatial surfacePoint:CGPointMake(CGRectGetMaxX(cursor)/bounds.width,CGRectGetMaxY(cursor)/bounds.height)];
    input.cursor.image=_cursorView.image;
    input.cursor.frame=CGRectMake(a.x*plane.width,a.y*plane.height,(b.x-a.x)*plane.width,(b.y-a.y)*plane.height);
}
#endif
- (BOOL)prefersStatusBarHidden { return _presented && _overlaysHidden; }
- (BOOL)prefersHomeIndicatorAutoHidden { return _presented && _overlaysHidden; }
- (void)updateOverlays {
#if TARGET_OS_VISION
    BOOL ready=_presented && !_pendingPercent;
    BOOL sharing=ready && _sharePointer;
    [_canvas setSharing:sharing];
    for (AppPanel *panel in _appSurfaces) [panel.canvas setSharing:sharing];
    for (InputSurface *input in _curveInputs) [input setSharing:(input.appID || _curved) && sharing];
    [self.spatial showWindowTools:ready && (!_workspaceData || self.spatial.desktopRequested) apps:_workspaceData!=nil];
    [self.spatial sessionReady:ready quality:_resolutionPercent shape:_shape syncing:self.clipboardSyncing];
    [self.spatial notice:_status.text];
#else
    BOOL hidden=!_presented || _overlaysHidden || _pendingPercent;
    _resolution.hidden=hidden && !_appsEmpty;
    _appsButton.hidden=!_canPickApps || (hidden && !_appsEmpty);
    _appsButton.enabled=!_appRequest;
    _stats.hidden=_resolution.hidden || !_showStats;
    [self setNeedsStatusBarAppearanceUpdate];
    [self setNeedsUpdateOfHomeIndicatorAutoHidden];
#endif
}
- (void)toggleOverlays {
    if (!_presented) return;
    _overlaysHidden=!_overlaysHidden;
    [NSUserDefaults.standardUserDefaults setBool:_overlaysHidden forKey:@"hideStreamOverlays"];
    [self updateOverlays];
}
- (void)clearSwitch {
    [_switchTimeout invalidate]; _switchTimeout=nil;
    _pendingPercent=0;
    [_switching stopAnimating];
    _canvas.alpha=1;
    _status.text=nil;
    [self updateOverlays];
}
- (void)beginSwitch:(int)percent status:(NSString *)status {
#if TARGET_OS_VISION
    [self.spatial cancelMomentum];
#else
    [_canvas releaseInput];
#endif
    _pendingPercent=percent;
    _canvas.alpha=0.2;
    _status.text=status;
    [_switching startAnimating];
    [self updateOverlays];
    __weak Viewer *viewer=self;
    _switchTimeout=[NSTimer scheduledTimerWithTimeInterval:20 repeats:NO block:^(NSTimer *timer) {
        Viewer *v=viewer;
        if (!v || v->_switchTimeout!=timer) return;
#if TARGET_OS_VISION
        [v revertShape];
#endif
        [v clearSwitch];
        if (!v->_stream) {
            v->_canvas.hidden=YES;
            v->_wifi.message=@"Couldn’t resume the display. Select a computer to reconnect.";
            [v refreshPicker];
        } else if (!v->_presented) {
            v->_status.text=@"Connecting…";
        } else {
            [v resolutionNotice:@"Resolution unchanged"];
        }
    }];
}
#if TARGET_OS_VISION
// A shape the computer could not deliver must not be what every later connection asks for.
- (void)revertShape {
    if (!_reshaping) return;
    _reshaping=NO; _shape=_previousShape;
    [NSUserDefaults.standardUserDefaults setInteger:_shape forKey:@"shape"];
}
#endif
- (void)resolutionNotice:(NSString *)message {
    _status.text=message;
#if TARGET_OS_VISION
    [self.spatial notice:message];
#endif
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW,2*NSEC_PER_SEC),dispatch_get_main_queue(),^{
        if (![self->_status.text isEqualToString:message]) return;
        self->_status.text=nil;
#if TARGET_OS_VISION
        [self.spatial notice:nil];
#endif
    });
}
#if !TARGET_OS_VISION
- (void)selectDisplay:(NSDictionary *)profile {
    if (_stream || _fleet || !_wifi.browser) return;
    WiFi *route=[WiFi new];
    route.fleet=profile;
    _fleet=route;
    __weak Viewer *viewer=self;
    __weak WiFi *source=route;
    // One explicit selection, not a preference to re-arm after a disconnect.
    __block unsigned initialInput=SFFleetTailnet(profile) ? fleetInput(profile) : 0;
    route.changed=^{
        Viewer *v=viewer;
        if (v && v->_fleet==source) [v refreshPicker];
    };
    route.acceptStream=^BOOL(int fd,NSString *ticket){
        Viewer *v=viewer;
        WiFi *wifi=source;
        if (!v || !wifi || v->_fleet!=wifi || v->_stream || !wifi.requestTimer) return NO;
        Stream *s=[[Stream alloc] initWithFD:fd];
        s.fleet=YES;
        s.guest=![wifi.fleet[@"target"] isEqual:@"linux"];
        s.link=fleetTargetName(wifi.fleet);
        s.permittedInput=fleetInput(wifi.fleet);
        s.viewerTicket=ticket;
        s.initialInput=initialInput;
        initialInput=0;
        [wifi clearSelection];
        [v receive:s];
        return YES;
    };
    [route retryFleet];
}
- (void)pauseInput {
    [_viewerChannel invalidateClick];
    _resumeInput=_canvas.selectedInput;
    [_canvas selectInput:0];
    _pressed=NO;
}
- (void)resumeInput {
    if (_resumeInput && _stream.fleet && _presented) [_canvas selectInput:_resumeInput & _stream.offeredInput];
    _resumeInput=0;
}
- (void)finishWorkspace:(NSDictionary *)profile {
    _workspaceSheet=nil;
    if (self.view.window.windowScene.activationState!=UISceneActivationStateForegroundActive) return;
    [self listen];
    if (profile) [self selectDisplay:profile];
}
- (void)presentationControllerDidDismiss:(UIPresentationController *)controller {
    if (controller.presentedViewController==_workspaceSheet) [self finishWorkspace:nil];
    else [self resumeInput];
}
- (void)showWorkspace:(NSDictionary *)destination {
    // Never interrupt a display, a pending request, media, or a manual sheet.
    if (_stream || _fleet || _pendingPercent || _wifi.requestTimer || _mediaNav ||
        self.presentedViewController!=_workspaceSheet || _workspaceSheet.isBeingDismissed) return;
    SFTailnetDestination *form=[[SFTailnetDestination alloc] initWithStyle:UITableViewStyleInsetGrouped];
    form.prefill=destination;
    __weak Viewer *viewer=self;
    form.choose=^(NSDictionary *profile) {
        [viewer dismissViewControllerAnimated:YES completion:^{ [viewer finishWorkspace:profile]; }];
    };
    if (_workspaceSheet) {
        // A second handoff starts with fresh controls, including no input.
        [_workspaceSheet setViewControllers:@[form] animated:NO];
        return;
    }
    UINavigationController *nav=[[UINavigationController alloc] initWithRootViewController:form];
    nav.modalPresentationStyle=UIModalPresentationFormSheet;
    nav.presentationController.delegate=self;
    _workspaceSheet=nav;
    [self presentViewController:nav animated:YES completion:nil];
}
- (void)chooseProfile:(BOOL)media {
    if (self.presentedViewController) return;
    [self pauseInput];
    SFFleetProfiles *profiles=[[SFFleetProfiles alloc] initWithStyle:UITableViewStyleInsetGrouped];
    profiles.media=media;
    NSMutableArray *inUse=[NSMutableArray new];
    if (_mediaProfile) [inUse addObject:_mediaProfile];
    if (_fleet) [inUse addObject:_fleet.fleet];
    profiles.inUse=inUse;
    __weak Viewer *viewer=self;
    profiles.choose=^(NSDictionary *profile){
        Viewer *v=viewer;
        if (!v) return;
        if (!profile) { [v resumeInput]; return; }
        if (media) [v openMedia:profile]; else [v selectDisplay:profile];
    };
    UINavigationController *nav=[[UINavigationController alloc] initWithRootViewController:profiles];
    // A compact-width sheet can become full screen and make UIKit send
    // viewWillDisappear to the media child. Choosing a display must not leave it.
    nav.modalPresentationStyle=_mediaNav ? UIModalPresentationOverFullScreen : UIModalPresentationFormSheet;
    nav.presentationController.delegate=self;
    [self presentViewController:nav animated:YES completion:nil];
}
- (void)openMedia:(NSDictionary *)profile {
    if (_mediaNav) return;
    _mediaProfile=profile;
    UIViewController *controls=SFFleetMediaController(profile);
    controls.navigationItem.leftBarButtonItem=[[UIBarButtonItem alloc] initWithTitle:@"Hide" style:UIBarButtonItemStylePlain target:self action:@selector(hideMedia)];
    controls.navigationItem.rightBarButtonItem=[[UIBarButtonItem alloc] initWithTitle:@"Leave & close" style:UIBarButtonItemStyleDone target:self action:@selector(closeMedia)];
    _mediaNav=[[UINavigationController alloc] initWithRootViewController:controls];
    [self addChildViewController:_mediaNav];
    _mediaNav.view.frame=self.view.bounds;
    _mediaNav.view.autoresizingMask=UIViewAutoresizingFlexibleWidth|UIViewAutoresizingFlexibleHeight;
    _mediaNav.view.accessibilityViewIsModal=YES;
    [self.view addSubview:_mediaNav.view];
    [_mediaNav didMoveToParentViewController:self];
    UIAccessibilityPostNotification(UIAccessibilityScreenChangedNotification,nil);
}
- (void)showMedia {
    if (!_mediaNav) { [self chooseProfile:YES]; return; }
    [self pauseInput];
    _mediaNav.view.hidden=NO;
    _mediaButton.hidden=YES;
    UIAccessibilityPostNotification(UIAccessibilityScreenChangedNotification,nil);
}
- (void)hideMedia {
    _mediaNav.view.hidden=YES;
    _mediaButton.hidden=NO;
    [self.view setNeedsLayout];
    [self resumeInput];
    UIAccessibilityPostNotification(UIAccessibilityScreenChangedNotification,_mediaButton);
}
- (void)closeMedia {
    if (!_mediaNav) return;
    [(SFPhoneAudio *)_mediaNav.topViewController leave];
    [_mediaNav willMoveToParentViewController:nil];
    [_mediaNav.view removeFromSuperview];
    [_mediaNav removeFromParentViewController];
    _mediaNav=nil; _mediaProfile=nil;
    _mediaButton.hidden=YES;
    [self resumeInput];
    UIAccessibilityPostNotification(UIAccessibilityScreenChangedNotification,nil);
}
- (void)choice:(NSString *)title symbol:(NSString *)symbol identifier:(NSString *)identifier action:(void (^)(WiFi *))action {
    UIButtonConfiguration *style=UIButtonConfiguration.tintedButtonConfiguration;
    style.title=title; style.image=[UIImage systemImageNamed:symbol]; style.imagePadding=12;
    style.buttonSize=UIButtonConfigurationSizeLarge;
    style.titleLineBreakMode=NSLineBreakByWordWrapping;
    __weak WiFi *wifi=_fleet ?: _wifi;
    UIButton *button=[UIButton buttonWithConfiguration:style primaryAction:[UIAction actionWithHandler:^(UIAction *a){
        WiFi *connection=wifi;
        if (connection && (connection.fleet || !connection.requestTimer)) action(connection);
    }]];
    button.accessibilityIdentifier=identifier;
    button.contentHorizontalAlignment=UIControlContentHorizontalAlignmentLeading;
    [button.heightAnchor constraintGreaterThanOrEqualToConstant:48].active=YES;
    [_picker addArrangedSubview:button];
}
- (void)computerChoices {
    NSString *host=_wifi.selectedHost;
    UILabel *heading=[UILabel new];
    heading.text=_fleet ? fleetTitle(_fleet.fleet) : host ?: @"Choose a computer";
    heading.textAlignment=NSTextAlignmentCenter;
    heading.font=[UIFont preferredFontForTextStyle:UIFontTextStyleTitle2];
    heading.textColor=UIColor.whiteColor;
    heading.adjustsFontForContentSizeCategory=YES;
    heading.numberOfLines=0;
    heading.accessibilityTraits=UIAccessibilityTraitHeader;
    [_picker addArrangedSubview:heading];
    [_picker setCustomSpacing:20 afterView:heading];
    NSString *message=_wifi.message;
    if (!message && !host && !_wifi.services.count) message=@"Looking for computers on Wi-Fi… You can also connect by USB.";
    if (!message && _wifi.displays) message=@"Choose a display to mirror";
    if (_fleet) message=[NSString stringWithFormat:@"%@\n%@",_fleet.fleet[@"workspace"],_fleet.message];
    if (message) {
        UILabel *notice=[UILabel new];
        notice.text=message; notice.numberOfLines=0; notice.textAlignment=NSTextAlignmentCenter;
        notice.font=[UIFont preferredFontForTextStyle:UIFontTextStyleBody];
        notice.adjustsFontForContentSizeCategory=YES;
        notice.textColor=UIColor.lightGrayColor;
        [_picker addArrangedSubview:notice];
    }
    __weak Viewer *viewer=self;
    if (_fleet) {
        NSString *name=_fleet.fleet[@"host"];
        if (!_fleet.controls[name]) {
            [self choice:@"Retry" symbol:@"arrow.clockwise" identifier:@"fleet.retry" action:^(WiFi *wifi){ [wifi retryFleet]; }];
        } else if (!_fleet.requestTimer && [_fleet.ready containsObject:name] && [_fleet.proved containsObject:name]) {
            NSString *action=[_fleet.fleet[@"target"] isEqual:@"linux"] ? @"Extend Linux desktop" :
                [@"Connect to " stringByAppendingString:fleetTargetName(_fleet.fleet)];
            [self choice:action symbol:@"rectangle.badge.plus" identifier:@"fleet.extend" action:^(WiFi *wifi){
                [wifi requestMode:@"REQUEST"];
            }];
        }
        [self choice:@"Computers" symbol:@"chevron.left" identifier:@"fleet.back" action:^(WiFi *wifi){
            Viewer *v=viewer;
            if (!v || v->_fleet!=wifi || v->_stream) return;
            [wifi stop]; v->_fleet=nil; [v refreshPicker];
        }];
    } else if (_wifi.requestTimer) {
        UIActivityIndicatorView *busy=[[UIActivityIndicatorView alloc] initWithActivityIndicatorStyle:UIActivityIndicatorViewStyleMedium];
        busy.color=UIColor.whiteColor; [busy startAnimating]; [_picker addArrangedSubview:busy];
    } else if (!host) {
        [self choice:@"Private displays" symbol:@"lock.shield" identifier:@"fleet.displays" action:^(WiFi *wifi){
            [viewer chooseProfile:NO];
        }];
        [self choice:@"Media" symbol:@"waveform" identifier:@"fleet.media" action:^(WiFi *wifi){
            [viewer showMedia];
        }];
        for (NSString *name in [_wifi.services.allKeys sortedArrayUsingSelector:@selector(localizedStandardCompare:)]) {
            [self choice:name symbol:@"desktopcomputer" identifier:@"connect.host" action:^(WiFi *wifi){
                if ([wifi.ready containsObject:name]) { wifi.selectedHost=name; wifi.message=nil; }
                else wifi.message=@"Connect by USB once to pair this computer for Wi-Fi.";
                wifi.changed();
            }];
        }
    } else if (_wifi.displays) {
        for (NSDictionary *row in _wifi.displays) {
            [self choice:row[@"name"] symbol:@"display" identifier:@"connect.display" action:^(WiFi *wifi){
                [wifi requestMode:[@"MIRROR " stringByAppendingString:row[@"id"]]];
            }];
        }
        [self choice:@"Back" symbol:@"chevron.left" identifier:@"connect.back" action:^(WiFi *wifi){
            wifi.displays=nil; wifi.changed();
        }];
    } else {
        BOOL modes=[_wifi.modeHosts containsObject:host];
        if (modes) [self choice:@"Send apps" symbol:@"square.grid.2x2" identifier:@"connect.apps" action:^(WiFi *wifi){
            [wifi requestMode:@"REQUEST APPS"];
        }];
        [self choice:@"Extend desktop" symbol:@"rectangle.badge.plus" identifier:@"connect.extend" action:^(WiFi *wifi){
            [wifi requestMode:@"REQUEST"];
        }];
        if (modes) [self choice:@"Mirror display" symbol:@"rectangle.on.rectangle" identifier:@"connect.mirror" action:^(WiFi *wifi){
            [wifi requestMode:@"REQUEST MIRROR"];
        }];
        [self choice:@"Computers" symbol:@"chevron.left" identifier:@"connect.back" action:^(WiFi *wifi){
            [wifi clearSelection]; wifi.changed();
        }];
    }
}
#endif
- (void)refreshPicker {
    _picker.hidden=(_stream!=nil || _pendingPercent);
#if !TARGET_OS_VISION
    _computers.hidden=_picker.hidden;
#endif
    if (_picker.hidden) return;
#if TARGET_OS_VISION
    _lastImage=nil;
    self.view.backgroundColor=UIColor.blackColor;
    _workspaceData=nil; _crops=nil; _epoch=0; _desktopMode=CGSizeZero;
    _focusedOutput=nil; _desktopRendered=NO;
    [self.spatial closeWorkspace];
    if (_curved) [self.spatial closeCurve];
#endif
    for(UIView *v in _picker.arrangedSubviews)[v removeFromSuperview];
#if TARGET_OS_VISION
    [self spatialChoices];
    if (!_fleet) for(NSString *host in [_wifi.services.allKeys sortedArrayUsingSelector:@selector(compare:)]){
        UIButton *button=[UIButton buttonWithType:UIButtonTypeSystem];button.configuration=UIButtonConfiguration.tintedButtonConfiguration;
        [button setTitle:host forState:UIControlStateNormal];[button addAction:[UIAction actionWithHandler:^(UIAction *a){[self->_wifi request:host];}] forControlEvents:UIControlEventTouchUpInside];
        [_picker addArrangedSubview:button];
    }
#else
    _status.text=nil;
    [self computerChoices];
    _computers.contentOffset=CGPointZero;
#endif
    [self.view setNeedsLayout];
}
- (void)viewDidAppear:(BOOL)animated {
    [super viewDidAppear:animated];
#if TARGET_OS_VISION
    _repaint=YES; // A reopened desktop needs its own drawable even when idle.
    [self updateOverlays];
    if (_presented && (!_workspaceData || self.spatial.desktopRequested)) [self sizeDesktopWindow];
    [self listen];
#endif
}
#if !TARGET_OS_VISION
- (void)resetApps {
    [_appPicker.navigationController dismissViewControllerAnimated:NO completion:nil];
    _appPicker=nil;
    _canPickApps=_appsEmpty=_appRequest=NO;
    _appsButton.hidden=YES;
}
- (BOOL)sendAppRequest:(NSDictionary *)request {
    if (!_presented || !_canPickApps || _appRequest || !_stream) return NO;
    NSData *json=[NSJSONSerialization dataWithJSONObject:request options:0 error:nil];
    if (!json.length || json.length>4096) return NO;
    uint8_t header[]={16,0,0,0,0,json.length>>8,json.length&255};
    if (!sendAll(_stream.fd,header,sizeof header) || !sendAll(_stream.fd,json.bytes,json.length)) {
        shutdown(_stream.fd,SHUT_RDWR);
        return NO;
    }
    _appRequest=YES;
    _appsButton.enabled=NO;
    return YES;
}
- (void)showApps {
    if (self.presentedViewController || !_canPickApps) return;
    __weak Viewer *viewer=self;
    SFTabletPicker *picker=[[SFTabletPicker alloc] initWithSend:^BOOL(NSDictionary *request){
        return [viewer sendAppRequest:request];
    }];
    _appPicker=picker;
    UINavigationController *nav=[[UINavigationController alloc] initWithRootViewController:picker];
    nav.modalPresentationStyle=UIModalPresentationPageSheet;
    [self presentViewController:nav animated:YES completion:nil];
}
- (void)appAvailability:(BOOL)empty stream:(Stream *)stream {
    if (_stream!=stream || stream.guest) return;
    if (!_canPickApps) {
        _canPickApps=YES;
        [self configureResolution:_resolutionPercent];
    }
    BOOL startPicking=empty && !_presented;
    if (startPicking) [self shown:stream]; // The picker is the first screen, not a video frame.
    _appsEmpty=empty;
    _canvas.hidden=empty;
    if (empty) {
        @synchronized(stream) { stream.pending=nil; }
        _status.text=@"Choose a window to bring here.";
    } else _status.text=nil;
    [self updateOverlays];
    [self.view setNeedsLayout];
    if (startPicking && _presented) [self showApps];
}
- (void)appReply:(NSDictionary *)state stream:(Stream *)stream {
    if (_stream!=stream || !_appRequest) return;
    _appRequest=NO;
    _appsButton.enabled=YES;
    [_appPicker applyState:state];
}
- (CGSize)windowPixels {
    CGFloat scale=self.view.window.screen.nativeScale;
    CGSize size=self.view.bounds.size;
    return CGSizeMake(round(size.width*scale),round(size.height*scale));
}
#endif
- (void)viewDidLayoutSubviews {
    [super viewDidLayoutSubviews];
    CGRect bounds=self.view.bounds;
#if TARGET_OS_VISION
    bounds=CGRectInset(bounds,kCorner,kCorner);
#else
    CGSize pixels=[self windowPixels];
    if (!CGSizeEqualToSize(pixels,_windowPixels)) {
        [_viewerChannel invalidateClick];
        _windowPixels=pixels;
        _resizeAfter=CACurrentMediaTime()+0.25;
    }
    _resolution.frame=CGRectMake(bounds.size.width-self.view.safeAreaInsets.right-165,self.view.safeAreaInsets.top+6,155,44);
    CGFloat mediaY=_canPickApps && !_appsEmpty && self.view.safeAreaLayoutGuide.layoutFrame.size.width<380 ? 58 : 6;
    _mediaButton.frame=CGRectMake(self.view.safeAreaInsets.left+10,self.view.safeAreaInsets.top+mediaY,92,44);
    _appsButton.frame=_appsEmpty ? CGRectMake(CGRectGetMidX(bounds)-56,CGRectGetMidY(bounds)+8,112,48)
        : CGRectMake(CGRectGetMinX(_resolution.frame)-106,CGRectGetMinY(_resolution.frame),98,44);
    _stats.frame=CGRectMake(CGRectGetMaxX(_resolution.frame)-250,CGRectGetMaxY(_resolution.frame)+6,250,20);
#endif
    _status.frame=CGRectMake(bounds.origin.x+20,CGRectGetMidY(bounds)-105,bounds.size.width-40,100);
    _switching.center=CGPointMake(CGRectGetMidX(bounds),CGRectGetMidY(bounds));
#if TARGET_OS_VISION
    _picker.frame=CGRectMake(CGRectGetMidX(bounds)-180,CGRectGetMidY(bounds)+12,360,MAX(48,_picker.arrangedSubviews.count*52));
#else
    if (!_computers.hidden) {
        CGRect safe=self.view.safeAreaLayoutGuide.layoutFrame;
        if (!_mediaButton.hidden) { safe.origin.y+=56; safe.size.height=MAX(0,safe.size.height-56); }
        CGFloat width=MIN(380,MAX(1,safe.size.width-40));
        CGFloat height=[_picker systemLayoutSizeFittingSize:CGSizeMake(width,0)
            withHorizontalFittingPriority:UILayoutPriorityRequired verticalFittingPriority:UILayoutPriorityFittingSizeLevel].height;
        _computers.frame=safe;
        _picker.frame=CGRectMake((safe.size.width-width)/2,MAX(16,(safe.size.height-height)/2),width,height);
        _computers.contentSize=CGSizeMake(safe.size.width,CGRectGetMaxY(_picker.frame)+16);
    }
#endif
    CGSize mode=_video;
#if TARGET_OS_VISION
    mode=self.desktopMode;
#endif
    CGFloat scale=mode.width ? MIN(bounds.size.width/mode.width,bounds.size.height/mode.height) : 1;
    CGSize size=CGSizeMake(mode.width*scale,mode.height*scale);
    _canvas.frame=CGRectMake(bounds.origin.x+(bounds.size.width-size.width)/2,bounds.origin.y+(bounds.size.height-size.height)/2,size.width,size.height);
    if (_video.width) ((CAMetalLayer *)_canvas.layer).drawableSize=_video;
#if TARGET_OS_VISION
    [_stream.cursor displayIn:_cursorView video:mode relayout:YES];
    if (_curved) [self updateCurveCursor];
#endif
}
- (void)listen {
#if !TARGET_OS_VISION
    // A cold handoff needs only the review sheet, not discovery or saved routes.
    if (_workspaceSheet) return;
#endif
    [_wifi start]; [self refreshPicker];
#if TARGET_OS_VISION
    [self reviewSpatialLink];
#endif
    if (_listener) return;
    int fd=socket(AF_INET,SOCK_STREAM,0), yes=1;
    if (fd<0) { _status.text=@"USB listener unavailable."; return; }
    setsockopt(fd,SOL_SOCKET,SO_REUSEADDR,&yes,sizeof yes);
    struct sockaddr_in addr={.sin_len=sizeof(addr),.sin_family=AF_INET,.sin_port=htons(47832),.sin_addr={htonl(INADDR_LOOPBACK)}};
    if (bind(fd,(struct sockaddr *)&addr,sizeof addr) || listen(fd,2)) {
        close(fd); _status.text=@"Could not open the USB receiver. Reopen Screenferry."; return;
    }
    fcntl(fd,F_SETFL,O_NONBLOCK);
    [self refreshPicker];
    _listener=dispatch_source_create(DISPATCH_SOURCE_TYPE_READ,fd,0,dispatch_get_main_queue());
    dispatch_source_set_cancel_handler(_listener, ^{ close(fd); });
    dispatch_source_set_event_handler(_listener, ^{
        int peer=accept(fd,NULL,NULL);
        if (peer<0) return;
        if (self->_fleet || self.presentedViewController) { close(peer); return; }
        fcntl(peer,F_SETFL,0);
        setsockopt(peer,SOL_SOCKET,SO_NOSIGPIPE,&yes,sizeof yes);
#if TARGET_OS_VISION
        setsockopt(peer,IPPROTO_TCP,TCP_NODELAY,&yes,sizeof yes);
#endif
        struct timeval timeout={2,0}; setsockopt(peer,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout);
        Stream *stream=[[Stream alloc] initWithFD:peer]; stream.link=@"USB";
        [self receive:stream];
    });
    dispatch_resume(_listener);
}
- (void)stop {
    [self clearSwitch];
    SFSetDisplayAwake(NO);
    [_wifi stop];
#if TARGET_OS_VISION
    _pendingSpatialLink=nil;
#else
    _resumeInput=0;
    [self closeMedia];
#endif
    [_fleet stop]; _fleet=nil;
    if (_listener) { dispatch_source_cancel(_listener); _listener=nil; }
    [self leave];
}
// End the stream on purpose. A request for no picture tells the computer not to reconnect.
- (void)leave {
    if (!_stream) return;
    [_viewerChannel close]; _viewerChannel=nil;
#if TARGET_OS_VISION
    [self.spatial cancelMomentum];
    [self stopClipboard];
#endif
    [_canvas setSharing:NO];
    uint8_t request[]={5,0,0,0,0,0,0};
    if (_presented) sendAll(_stream.fd,request,sizeof request);
    _stream.ended=YES;
    shutdown(_stream.fd,SHUT_RDWR);
}
static BOOL viewerActive(UIView *view) {
    UIWindow *window=view.window;
    return window.isKeyWindow && window.windowScene.activationState==UISceneActivationStateForegroundActive &&
        !window.hidden && !window.rootViewController.presentedViewController && !CGRectIsEmpty(view.bounds);
}
- (UIView *)viewerSurface:(CGRect *)crop clickable:(BOOL *)clickable {
    if (!_presented || !_viewerChannel.attached || !_stream.fleet || _stream.ended || _stream.failure || _pendingPercent ||
        UIApplication.sharedApplication.applicationState!=UIApplicationStateActive || self.presentedViewController) return nil;
#if TARGET_OS_VISION
    if (!_workspaceData || !_lastImage) return nil;
    // Multiple spatial scenes may be active. Only expose one mounted, rendered
    // output; the workspace palette and packed atlas are never MCP targets.
    UIView *surface=nil;
    if (_desktopRendered && self.spatial.desktopRequested && viewerActive(_canvas) &&
        (_curved || !_canvas.hidden) && (!_focusedOutput || _focusedOutput.integerValue==0)) {
        surface=_canvas;
        *crop=_desktopCrop;
    }
    for (AppPanel *panel in _appSurfaces) {
        if (!panel.rendered || (!panel.curve && panel.hidden) || !viewerActive(panel) ||
            (_focusedOutput && _focusedOutput.integerValue!=panel.appID) ||
            !_crops[@(panel.appID)] || ![self.spatial ownsApp:panel.appID owner:panel.owner]) continue;
        if (surface) return nil;
        surface=panel;
        *crop=_crops[@(panel.appID)].CGRectValue;
        *clickable=self.appInputEnabled && (_pointer || _sharePointer) && !panel.canvas.buttonHeld;
        for (InputSurface *input in _curveInputs) if (input.buttonHeld) *clickable=NO;
    }
    return surface;
#else
    if (_appsEmpty || _canvas.hidden || !viewerActive(_canvas) || (_mediaNav && !_mediaNav.view.hidden)) return nil;
    *crop=(CGRect){CGPointZero,_video};
    *clickable=_canvas.inputArmed && _canvas.isFirstResponder && !_pressed && !_canvas.buttonHeld &&
        (_canvas.selectedInput & _stream.offeredInput & (SFMouse|SFTrackpad));
    return _canvas;
#endif
}
- (void)startViewerChannel:(Stream *)stream {
    _viewerChannel=[SFViewerChannel new];
    _viewerChannel.context=_context;
    __weak Viewer *weakSelf=self;
    _viewerChannel.surface=^UIView *(CGRect *crop, BOOL *clickable){
        return [weakSelf viewerSurface:crop clickable:clickable];
    };
    _viewerChannel.click=^BOOL(UIView *surface,CGPoint uv){
        Viewer *viewer=weakSelf;
#if TARGET_OS_VISION
        [viewer.spatial cancelMomentum];
        NSInteger app=((AppPanel *)surface).appID;
        return [viewer sendApp:app type:1 uv:uv steps:0] && [viewer sendApp:app type:2 uv:uv steps:0];
#else
        CGPoint point=CGPointMake(uv.x*surface.bounds.size.width,uv.y*surface.bounds.size.height);
        return [viewer event:1 point:point steps:0] && [viewer event:2 point:point steps:0];
#endif
    };
    [_viewerChannel start:_fleet.fleet ticket:stream.viewerTicket];
}
- (void)receive:(Stream *)stream {
    [_viewerChannel close]; _viewerChannel=nil;
    // The computer reconnects when a link drops, sometimes before this side notices: the new stream takes over.
    BOOL replacing=_stream && _presented;
#if TARGET_OS_VISION
    [self stopClipboard];
    [self resetWorkspaceInput];
    [_canvas setSharing:NO];
    _cursorView.image=nil;
    _lastImage=nil;
    _workspaceData=nil; _crops=nil; _epoch=0; _desktopMode=CGSizeZero;
    _focusedOutput=nil; _desktopRendered=NO;
    for (AppPanel *panel in _appSurfaces) panel.hidden=YES;
    if (_curved) [self updateCurveCursor];
    stream.cursor=[RemoteCursor new];
#else
    [self resetApps];
    _resumeInput=0;
    if (stream.fleet) _overlaysHidden=NO;
    else _overlaysHidden=[NSUserDefaults.standardUserDefaults boolForKey:@"hideStreamOverlays"];
    [_wifi clearSelection];
    _computers.hidden=YES;
#endif
#if !TARGET_OS_VISION
    [_canvas setSharing:NO];
#endif
    if (_stream) shutdown(_stream.fd,SHUT_RDWR);
    [_display invalidate];
#if TARGET_OS_VISION
    [self.spatial cancelMomentum];
#endif
    _stream=stream; _picker.hidden=YES; _presented=NO; _pressed=NO;
#if TARGET_OS_VISION
    if (stream.fleet) {
        // A DCS9 greeting alone is not proof that this sender has an atlas.
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW,20*NSEC_PER_SEC),dispatch_get_main_queue(),^{
            if (self->_stream==stream && !self->_presented) {
                stream.failure=@"No spatial picture received. Check the Linux workspace and retry.";
                shutdown(stream.fd,SHUT_RDWR);
            }
        });
    }
#endif
    if (replacing && !_pendingPercent) [self beginSwitch:_resolutionPercent status:@"Reconnecting…"];
    else if (!_pendingPercent) _status.text=@"Connecting…";
    struct timeval startup={20,0}, writeTimeout={2,0};
    setsockopt(stream.fd,SOL_SOCKET,SO_RCVTIMEO,&startup,sizeof startup);
    setsockopt(stream.fd,SOL_SOCKET,SO_SNDTIMEO,&writeTimeout,sizeof writeTimeout);
#if TARGET_OS_VISION
    if (_reshaping) _reshapeTried=YES;
    CGSize pixels=CGSizeMake(kShapes[_shape].width,kShapes[_shape].height);
#else
    _windowPixels=[self windowPixels];
    CGSize pixels=_windowPixels;
#endif
    uint16_t w=pixels.width, h=pixels.height;
    uint8_t hello[]={kMagic[3]-'0',w>>8,w&255,h>>8,h&255};
    NSData *greeting=[NSData dataWithBytes:hello length:sizeof hello];
#if TARGET_OS_VISION
    // Don't expose the previous picture in the picker before the new
    // stream identifies itself as spatial or desktop-only.
    _canvas.hidden=YES;
#else
    _canvas.hidden=NO;
#endif
    _display=[CADisplayLink displayLinkWithTarget:self selector:@selector(draw)];
    [_display addToRunLoop:NSRunLoop.mainRunLoop forMode:NSRunLoopCommonModes];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0), ^{
        uint8_t header[9];
        if (sendAll(stream.fd,greeting.bytes,greeting.length) && readAll(stream.fd,header,sizeof header) && !memcmp(header,kMagic,4)) {
            int width=header[4]*256+header[5], height=header[6]*256+header[7];
            BOOL valid=width>=2 && width<=4096 && height>=2 && height<=2304;
            uint32_t limit=kMaxAccessUnit;
#if TARGET_OS_VISION
            BOOL tiled=width==2*kTileWidth && height==kTileHeight;
            if (tiled) { valid=YES; limit=4+2*kMaxAccessUnit; }
            valid=valid && (header[8]==100 || header[8]==75 || header[8]==50);
#endif
            int headerPercent=header[8];
            if (valid) dispatch_sync(dispatch_get_main_queue(), ^{
                if (self->_stream!=stream) return;
                self->_video=CGSizeMake(width,height); [self configureResolution:headerPercent];
                if (stream.viewerTicket && !stream.ended) [self startViewerChannel:stream];
                [self.view setNeedsLayout]; [self.view layoutIfNeeded];
            });
            if (sendAll(stream.fd,valid?"Y":"N",1) && valid) {
                H264Decoder *left=[H264Decoder new];
#if TARGET_OS_VISION
                H264Decoder *right=tiled ? [H264Decoder new] : nil;
#else
                BOOL reports=NO;
#endif
                BOOL receiving=NO;
                for (;;) { @autoreleasepool {
                    uint32_t length; uint64_t pts;
                    if (!readAll(stream.fd,&length,4) || !readAll(stream.fd,&pts,8)) break;
                    if (!receiving) {
                        struct timeval idle={10,0};
                        setsockopt(stream.fd,SOL_SOCKET,SO_RCVTIMEO,&idle,sizeof idle);
                        receiving=YES;
                    }
                    length=ntohl(length);
                    pts=CFSwapInt64BigToHost(pts);
                    if (!length) {
#if TARGET_OS_VISION
                        if (pts>1) { stream.failure=@"Empty stream packet."; break; }
#else
                        if (pts==UINT64_C(0x5346460100)) {
                            // DCS6 only sends feedback after a fleet sender opts in.
                            if (stream.fleet && !reports) {
                                __block BOOL ready=NO;
                                dispatch_sync(dispatch_get_main_queue(), ^{
                                    if (self->_stream!=stream || !self->_presented) return;
                                    feedback(stream.fd,12,0,0);
                                    ready=YES;
                                });
                                reports=ready;
                            }
                            continue;
                        }
                        if ((pts&~UINT64_C(7))==UINT64_C(0x5346490200)) {
                            if (!stream.fleet) continue;
                            dispatch_async(dispatch_get_main_queue(), ^{
                                if (self->_stream!=stream || !self->_presented) return;
                                unsigned roles=(unsigned)pts & stream.permittedInput;
                                unsigned initial=stream.initialInput & roles;
                                stream.initialInput=0;
                                if (roles==stream.offeredInput) return;
                                stream.offeredInput=roles;
                                [self->_viewerChannel invalidateClick];
                                self->_resumeInput&=roles;
                                if (self.presentedViewController || (self->_mediaNav && !self->_mediaNav.view.hidden))
                                    initial=0;
                                [self->_canvas selectInput:(self->_canvas.selectedInput & roles) | initial];
                                [self configureResolution:self->_resolutionPercent];
                                if (roles) [self resolutionNotice:initial ? @"Input on · Change in Options" : @"Choose input in Options"];
                            });
                            continue;
                        }
                        if (pts==6 || pts==7) {
                            if (stream.fleet) { stream.failure=@"Unexpected display mode."; break; }
                            dispatch_async(dispatch_get_main_queue(), ^{ [self appAvailability:pts==7 stream:stream]; });
                            continue;
                        }
                        // The host announces the aligned encoder dimensions
                        // before the keyframe with new H.264 parameter sets.
                        if (pts>>48) {
                            uint16_t w=pts>>16, h=pts;
                            if (w<2 || w>4096 || h<2 || h>2304) { stream.failure=@"Invalid window size."; break; }
                            dispatch_sync(dispatch_get_main_queue(), ^{
                                if (self->_stream!=stream) return;
                                @synchronized(stream) { stream.pending=nil; }
                                [self->_viewerChannel resetFrame];
                                self->_video=CGSizeMake(w,h);
                                [self.view setNeedsLayout];
                                [self.view layoutIfNeeded];
                            });
                            continue;
                        }
#endif
                        if (pts!=1) continue; // Heartbeat while the desktop is static.
                        stream.ended=YES; // The computer ended the session.
                        break;
                    }
#if TARGET_OS_VISION
                    if (pts==3) {
                        if (![stream.cursor readFrom:stream length:length]) break;
                        continue;
                    }
                    if (pts==4 && length==4) {
#else
                    if (reports && pts==4 && length==4) {
#endif
                        uint32_t token;
                        if (!readAll(stream.fd,&token,sizeof token)) break;
                        dispatch_async(dispatch_get_main_queue(), ^{
                            if (self->_stream==stream && self->_presented) feedback(stream.fd,12,ntohl(token),0);
                        });
                        continue;
                    }
#if TARGET_OS_VISION
                    if (pts<=10 && pts!=2 && pts!=5) { stream.failure=@"Invalid stream packet."; break; }
                    if (pts==5 && length>512*1024) { stream.failure=@"Invalid workspace packet size."; break; }
                    if (pts==2 && length>65536) { stream.failure=@"Invalid clipboard packet size."; break; }
                    if (pts==2 && stream.fleet) { stream.failure=@"Unexpected clipboard packet."; break; }
#else
                    if (stream.fleet && pts==6) { stream.failure=@"Unexpected display mode."; break; }
                    if (pts==6 && length>2*1024*1024) { stream.failure=@"App list too large."; break; }
#endif
                    if (length>limit) { stream.failure=@"Video packet too large."; break; }
                    NSMutableData *data=[NSMutableData dataWithLength:length];
                    if (!readAll(stream.fd,data.mutableBytes,length)) break;
#if !TARGET_OS_VISION
                    if (pts==6) {
                        NSDictionary *state=[NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
                        if (![SFTabletPicker validState:state]) { stream.failure=@"Invalid app list."; break; }
                        dispatch_async(dispatch_get_main_queue(), ^{ [self appReply:state stream:stream]; });
                        continue;
                    }
#endif
                    CIImage *image;
#if TARGET_OS_VISION
                    if (pts==2) {
                        dispatch_async(dispatch_get_main_queue(), ^{
                            if (self->_stream==stream) [self receiveClipboard:data];
                        });
                        continue;
                    }
                    if (pts==5) {
                        dispatch_async(dispatch_get_main_queue(), ^{
                            if (self->_stream==stream) [self receiveWorkspace:data];
                        });
                        continue;
                    }
                    uint16_t epoch=pts>>48;
                    pts&=UINT64_C(0x0000ffffffffffff);
                    double start=CACurrentMediaTime();
                    if (tiled) image=decodePair(data,pts,left,right,stream);
                    else
#else
                    double start=reports ? CACurrentMediaTime() : 0;
#endif
                    image=[left decode:data.bytes length:length timestamp:pts];
#if TARGET_OS_VISION
                    double elapsed=(CACurrentMediaTime()-start)*1e6;
                    FrameReport report={(uint32_t)pts,(uint16_t)MIN(UINT16_MAX,lround(elapsed)),epoch};
#else
                    double elapsed=reports ? (CACurrentMediaTime()-start)*1e6 : 0;
                    FrameReport report={(uint32_t)pts,(uint16_t)MIN(UINT16_MAX,lround(elapsed)),reports};
#endif
                    stream.received+=length;
                    if (!image) {
#if TARGET_OS_VISION
                        stream.failure=stream.failure ?: left.failure ?: @"Incomplete video frame.";
                        break;
#else
                        if (left.failure) stream.failure=left.failure;
                        if (stream.failure) break;
                        continue;
#endif
                    }
                    @synchronized(stream) {
                        stream.pending=image;
                        stream.report=report;
                    }
                }}
            }
        }
        dispatch_async(dispatch_get_main_queue(), ^{
#if !TARGET_OS_VISION
            if (self->_stream==stream) [self->_canvas setSharing:NO];
#endif
            shutdown(stream.fd,SHUT_RDWR);
            if (self->_stream!=stream) return; // A newer connection took over.
            [self->_viewerChannel close]; self->_viewerChannel=nil;
            // A stream that ended without a goodbye lost its link. The computer reconnects over the other one, so keep the picture.
            BOOL resume=self->_presented && !stream.ended && !stream.failure && !self->_pendingPercent && UIApplication.sharedApplication.applicationState==UIApplicationStateActive;
#if TARGET_OS_VISION
            [self stopClipboard];
            self->_cursorView.image=nil;
            if (!self->_presented) {
                if (self->_reshapeTried && self->_reshaping) [self revertShape];
                else if (stream.failure && self->_shape==kShapeCount-1 && self->_video.width==2*kTileWidth) {
                    // If a saved 5K shape can't start both decoders, don't strand the next connection.
                    self->_shape=kShapeCount-2;
                    [NSUserDefaults.standardUserDefaults setInteger:self->_shape forKey:@"shape"];
                }
                if (stream.failure) [self clearSwitch];
            }
#endif
            [self->_display invalidate]; self->_display=nil; self->_stream=nil; self->_canvas.hidden=!resume; self->_presented=NO; self->_pressed=NO;
#if TARGET_OS_VISION
            if (self->_curved) self->_canvas.hidden=YES;
            if (stream.fleet) {
                resume=NO;
                self->_canvas.hidden=YES;
                [self resetWorkspaceInput];
                [self->_fleet failFleet:stream.failure ?: (stream.ended ? @"Spatial Workspace disconnected." :
                    @"Lost the spatial connection. Retry to reconnect.")];
            }
#else
            [self resetApps];
            self->_resumeInput=0;
            if (stream.fleet) {
                resume=NO;
                self->_canvas.hidden=YES;
                NSString *message=stream.failure ?: (stream.ended ? @"Display disconnected." : @"Display connection lost. Retry to reconnect.");
                [self->_fleet failFleet:message];
            }
#endif
            if (resume) [self beginSwitch:self->_resolutionPercent status:@"Reconnecting…"];
            [self updateOverlays]; self->_wifi.message=stream.failure; [self refreshPicker];
            SFSetDisplayAwake(NO);
        });
    });
}
static double appCPU(void) {
    struct rusage u;
    if(getrusage(RUSAGE_SELF,&u)) return 0;
    return u.ru_utime.tv_sec+u.ru_stime.tv_sec+(u.ru_utime.tv_usec+u.ru_stime.tv_usec)/1e6;
}
- (void)configureResolution:(int)percent {
    _resolutionPercent=percent;
#if !TARGET_OS_VISION
    NSString *current=percent==100 ? @"Native" : [NSString stringWithFormat:@"%d%%", percent];
    BOOL quality=!_canPickApps && !_stream.fleet;
    [_resolution setTitle:quality ? [@"Resolution · " stringByAppendingString:current] : @"Options" forState:UIControlStateNormal];
    NSMutableArray *items=[NSMutableArray new];
    if (quality) for(NSNumber *value in @[@100,@75,@50]){
        NSString *label=value.intValue==100 ? @"Native" : [NSString stringWithFormat:@"%@%%",value];
        __weak Viewer *viewer=self;
        UIAction *action=[UIAction actionWithTitle:label image:nil identifier:nil handler:^(UIAction *unused){
            Viewer *v=viewer;
            if(!v || !v->_presented || v->_pendingPercent || value.intValue==percent)return;
            uint8_t request[]={5,0,0,0,0,0,value.unsignedCharValue};
            if (sendAll(v->_stream.fd,request,sizeof request))
                [v beginSwitch:value.intValue status:[NSString stringWithFormat:@"Switching to %@…",label]];
            else [v resolutionNotice:@"Couldn’t request resolution change"];
        }];
        action.state=value.intValue==percent ? UIMenuElementStateOn : UIMenuElementStateOff;
        [items addObject:action];
    }
    __weak Viewer *viewer=self;
    if (_stream.fleet) {
        __weak Stream *session=_stream;
        NSArray *names=@[@"Keyboard",@"Mouse",@"Trackpad and touch"];
        for (unsigned i=0;i<3;i++) {
            unsigned role=1u<<i;
            if (!(_stream.offeredInput & role)) continue;
            UIAction *toggle=[UIAction actionWithTitle:names[i] image:nil identifier:nil handler:^(UIAction *action){
                Viewer *v=viewer;
                if (!v || !session || v->_stream!=session || !v->_presented || !(session.offeredInput&role)) return;
                unsigned selected=v->_canvas.selectedInput;
                if (role!=SFKeyboard && !(selected&role)) selected&=SFKeyboard;
                [v->_canvas selectInput:selected^role];
                [v configureResolution:percent];
            }];
            toggle.state=(_canvas.selectedInput&role) ? UIMenuElementStateOn : UIMenuElementStateOff;
            if (role!=SFKeyboard) toggle.subtitle=@"Use one pointer route at a time";
            [items addObject:toggle];
        }
        UIAction *media=[UIAction actionWithTitle:@"Media" image:[UIImage systemImageNamed:@"waveform"] identifier:nil handler:^(UIAction *action){
            [viewer showMedia];
        }];
        [items addObject:media];
    }
    UIAction *stats=[UIAction actionWithTitle:@"Connection stats" image:[UIImage systemImageNamed:@"chart.bar"] identifier:nil handler:^(UIAction *action){
        Viewer *v=viewer;
        if(!v)return;
        v->_showStats=!v->_showStats;
        [NSUserDefaults.standardUserDefaults setBool:v->_showStats forKey:@"showStats"];
        [v configureResolution:percent]; [v updateOverlays];
    }];
    stats.state=_showStats ? UIMenuElementStateOn : UIMenuElementStateOff;
    UIAction *option=[UIAction actionWithTitle:@"Hide overlays" image:[UIImage systemImageNamed:@"eye.slash"] identifier:nil handler:^(UIAction *action){
        [viewer toggleOverlays];
    }];
    option.subtitle=@"Tap with two fingers to show again";
    NSArray *options=@[option,stats];
    UIMenu *visibility=[UIMenu menuWithTitle:@"" image:nil identifier:nil options:UIMenuOptionsDisplayInline children:options];
    [items addObject:visibility];
    UIAction *disconnect=[UIAction actionWithTitle:@"Disconnect" image:[UIImage systemImageNamed:@"xmark.circle"] identifier:nil handler:^(UIAction *unused){
        [viewer leave];
    }];
    disconnect.attributes=UIMenuElementAttributesDestructive;
    disconnect.accessibilityIdentifier=@"stream.disconnect";
    [items addObject:disconnect];
    _resolution.menu=[UIMenu menuWithTitle:quality ? @"Stream resolution" : @"" children:items];
#endif
}
- (void)shown:(Stream *)stream {
    if (_stream!=stream) return;
    _frames++;
    if (_presented) return;
    _presented=sendAll(stream.fd,"R",1);
    if (_presented) {
#if TARGET_OS_VISION
        _reshaping=NO;
#else
        // Pre-picker hosts ignore this resolution subcommand. Don't send
        // variable-length commands until the Send apps owner responds.
        uint8_t probe[]={5,0,0,0,0,0,3};
        if (!stream.fleet && !sendAll(stream.fd,probe,sizeof probe)) shutdown(stream.fd,SHUT_RDWR);
        // A replacement link may have joined the previous window's capture.
        _resizeAfter=CACurrentMediaTime()+0.25;
#endif
        BOOL restored=_pendingPercent && _pendingPercent!=_resolutionPercent;
        [self clearSwitch];
        if (restored) [self resolutionNotice:@"Previous resolution restored"];
#if TARGET_OS_VISION
        else if (_resolutionPercent==100 && kShapes[_shape].width==2*kTileWidth && _video.width!=2*kTileWidth)
            [self resolutionNotice:[NSString stringWithFormat:@"5K unavailable. Streaming %.0f × %.0f.",_video.width,_video.height]];
        if (stream.fleet) {
            NSUserDefaults *prefs=NSUserDefaults.standardUserDefaults;
            [prefs setObject:_fleet.fleet[@"host"] forKey:@"spatialHost"];
            [prefs setObject:_fleet.fleet[@"workspace"] forKey:@"spatialWorkspace"];
        } else [self startClipboard];
        if (_workspaceData) [self.spatial workspaceState:_workspaceData];
        else [self.spatial closeWorkspace];
#endif
    }
    SFSetDisplayAwake(_presented && UIApplication.sharedApplication.applicationState==UIApplicationStateActive);
#if TARGET_OS_VISION
    [self.spatial connectionStats:stream.link];
#else
    _stats.text=stream.link;
#endif
    _receivedStart=stream.received;
    [self updateOverlays];
    _sampleStart=CACurrentMediaTime(); _cpuStart=appCPU(); _frames=0;
}
- (void)draw {
    double now=CACurrentMediaTime();
#if TARGET_OS_VISION
    [self.spatial advanceMomentum:now];
#else
    if (_presented && !_pendingPercent && _resizeAfter && now>=_resizeAfter) {
        _resizeAfter=0;
        if (!_stream.guest && _windowPixels.width>=320 && _windowPixels.height>=240) {
            uint16_t w=_windowPixels.width, h=_windowPixels.height;
            // Resolution subcommand 2 is ignored by pre-windowing hosts.
            uint8_t msg[]={5,w>>8,w&255,h>>8,h&255,0,2};
            if (!sendAll(_stream.fd,msg,sizeof msg)) shutdown(_stream.fd,SHUT_RDWR);
        }
    }
#endif
    if(_presented && now-_sampleStart>=1){
        double cpu=appCPU();
        uint16_t stats[]={htons(MIN(_frames,65535)),htons(MIN(65535,lround((now-_sampleStart)*1000))),htons(MIN(65535,lround((cpu-_cpuStart)*1000)))};
        uint8_t msg[7]={6};memcpy(msg+1,stats,sizeof stats);
        sendAll(_stream.fd,msg,sizeof msg);
        uint64_t received=_stream.received;
#if TARGET_OS_VISION
        if (_sharePointer && !_pendingPercent) [self event:7 point:CGPointZero steps:4];
#endif
        NSString *format=@"%@ · %.0f fps · %.1f Mb/s · %d×%d";
#if TARGET_OS_VISION
        // A spatial frame packs multiple windows. SwiftUI adds the Linux
        // desktop mode when that scene is visible, independently of sampling.
        if (_workspaceData) format=@"%@ · %.0f fps · %.1f Mb/s";
#endif
        NSString *summary=[NSString stringWithFormat:format,_stream.link,_frames/(now-_sampleStart),(received-_receivedStart)*8/(now-_sampleStart)/1e6,(int)_video.width,(int)_video.height];
#if TARGET_OS_VISION
        if (_showStats) [self.spatial connectionStats:summary];
#else
        _stats.text=summary;
#endif
        _receivedStart=received;
        _sampleStart=now;_cpuStart=cpu;_frames=0;
    }
#if TARGET_OS_VISION
    if ([_stream.cursor displayIn:_cursorView video:self.desktopMode relayout:NO] && _curved)
        [self updateCurveCursor];
#endif
    if (_drawing || !_stream || !_video.width) return;
    Stream *stream=_stream;
    BOOL repaint=NO;
#if TARGET_OS_VISION
    repaint=_repaint && _lastImage!=nil;
#endif
    @synchronized(stream) {
        if (!stream.pending && !repaint) return;
#if TARGET_OS_VISION
        // Never show an atlas as the desktop or crop a picture with a stale
        // layout. Either the new frame or its map can arrive first.
        if (stream.pending && stream.report.epoch!=_epoch) return;
#endif
    }
#if TARGET_OS_VISION
    if (stream.fleet && !_workspaceData) return;
    BOOL desktop=!_workspaceData || self.spatial.desktopRequested;
    if (!_workspaceData && !_canvas.window) {
        // A replacement stream may no longer support spatial windows.
        [self.spatial closeWorkspace];
        return;
    }
    BOOL controlsOnly=!desktop && !_crops.count;
    id<MTLCommandBuffer> cmd=controlsOnly ? nil : [_commands commandBuffer];
    id<CAMetalDrawable> drawable=nil;
    id<MTLTexture> target=nil;
    if (desktop && _canvas.window) {
        if (!_presented) [self sizeDesktopWindow];
        if (_curved) target=[self.spatial target:_video using:cmd];
        else {
            if (_canvas.hidden) {
                self.view.backgroundColor=UIColor.clearColor;
                _canvas.hidden=NO;
            }
            drawable=[(CAMetalLayer *)_canvas.layer nextDrawable];
            target=drawable.texture;
        }
        if (!target) return;
    }
#else
    id<MTLCommandBuffer> cmd=[_commands commandBuffer];
    id<CAMetalDrawable> drawable=[(CAMetalLayer *)_canvas.layer nextDrawable];
    id<MTLTexture> target=drawable.texture;
    if (!target) return;
#endif
    CIImage *image;
    FrameReport report;
    @synchronized(stream) {
#if TARGET_OS_VISION
        if (stream.pending && stream.report.epoch!=_epoch) return;
#endif
        image=stream.pending; stream.pending=nil;
        report=stream.report;
#if TARGET_OS_VISION
        repaint=image==nil;
        if (repaint) image=_lastImage;
        else _lastImage=image;
        _repaint=NO;
#endif
    }
#if TARGET_OS_VISION
    // No GPU target exists with just the workspace panel. The decoder has delivered a
    // complete frame for this epoch; retain it for an idle Open Desktop and
    // keep the normal ready/feedback ordering, even across link replacement.
    if (controlsOnly) {
        [_viewerChannel resetFrame];
        if (!repaint) {
            [self shown:stream];
            if (_presented) feedback(stream.fd,13,report.pts,report.decodeUS);
        }
        return;
    }
#endif
    CGColorSpaceRef cs=CGColorSpaceCreateDeviceRGB();
    CIImage *scaled=[image imageByApplyingTransform:CGAffineTransformMakeScale(_video.width/image.extent.size.width,_video.height/image.extent.size.height)];
    CIImage *video=_viewerChannel.attached ? scaled : nil;
    NSUInteger generation=_viewerChannel.generation;
#if TARGET_OS_VISION
    // The same render lands upside down in a visionOS window.
    scaled=[scaled imageByApplyingTransform:CGAffineTransformMake(1,0,0,-1,0,_video.height)];
    if (_workspaceData) scaled=[self drawWorkspace:scaled command:cmd colorSpace:cs];
#endif
    if (target)
        [_context render:scaled toMTLTexture:target commandBuffer:cmd bounds:CGRectMake(0,0,_video.width,_video.height) colorSpace:cs];
    CGColorSpaceRelease(cs);
    _drawing=YES;
#if TARGET_OS_VISION
    // A visionOS window's drawable never reports a presentation time, so the finished render confirms the frame.
    BOOL curved=_curved;
    BOOL desktopRendered=target!=nil;
    [cmd addCompletedHandler:^(id<MTLCommandBuffer> c) {
        dispatch_async(dispatch_get_main_queue(), ^{
            self->_drawing=NO;
            if (self->_stream!=stream) return;
            if (c.status==MTLCommandBufferStatusCompleted) {
                if (video && report.epoch==self->_epoch && generation==self->_viewerChannel.generation) {
                    self->_desktopRendered=desktopRendered;
                    for (AppPanel *panel in self->_appSurfaces) panel.rendered=panel.drawing;
                    [self->_viewerChannel record:video generation:generation];
                }
                if (repaint) return; // Switching surfaces isn't a new host frame.
                [self shown:stream]; // R must precede all seven-byte records.
                if (self->_presented) feedback(stream.fd,13,report.pts,report.decodeUS);
            } else if (curved || [self hasCurvedApp]) {
                // Redraw on the flat surface even if the desktop has gone idle.
                @synchronized(stream) {
                    if (!repaint && !stream.pending) { stream.pending=image; stream.report=report; }
                }
                if (curved && self->_curved) [self.spatial curveRenderFailed];
                for (AppPanel *panel in self->_appSurfaces) [panel.curve curveRenderFailed];
            } else { stream.failure=@"Couldn’t render the display."; shutdown(stream.fd,SHUT_RDWR); }
        });
    }];
#else
#if !TARGET_OS_SIMULATOR
    [drawable addPresentedHandler:^(id<MTLDrawable> d) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (d.presentedTime>0) [self presented:stream report:report video:video generation:generation];
        });
    }];
#endif
    [cmd addCompletedHandler:^(id<MTLCommandBuffer> c) {
        dispatch_async(dispatch_get_main_queue(), ^{
            self->_drawing=NO;
#if TARGET_OS_SIMULATOR
            // Simulator drawables do not expose presentation callbacks.
            if (c.status==MTLCommandBufferStatusCompleted) [self presented:stream report:report video:video generation:generation];
#endif
        });
    }];
#endif
    if (drawable) [cmd presentDrawable:drawable];
    [cmd commit];
}
#if !TARGET_OS_VISION
- (void)presented:(Stream *)stream report:(FrameReport)report video:(CIImage *)video generation:(NSUInteger)generation {
    if (_stream!=stream) return;
    [_viewerChannel record:video generation:generation];
    [self shown:stream];
    if (_presented && report.enabled) feedback(stream.fd,13,report.pts,report.decodeUS);
}
#endif
- (BOOL)event:(uint8_t)type point:(CGPoint)p steps:(int)steps {
    CGSize size=_canvas.bounds.size;
    if (!_presented || !_stream || !size.width || !size.height) return NO;
#if TARGET_OS_VISION
    // Fleet gestures are scoped to an app and epoch (15), never the seat (7)
    // or an implicitly selected desktop.
    if (_stream.fleet) return NO;
#else
    if (_appsEmpty && type!=2) return NO;
    if (_stream.fleet && type!=19 && !_canvas.inputArmed) return NO;
    if (type==19) [_viewerChannel invalidateClick];
#endif
    if (_pendingPercent && type!=4 && type!=7 && type!=19) return NO;
    uint16_t x=lround(MAX(0,MIN(1,p.x/size.width))*65535), y=lround(MAX(0,MIN(1,p.y/size.height))*65535);
    uint16_t s=(uint16_t)(int16_t)steps;
    uint8_t msg[]={type,x>>8,x&255,y>>8,y&255,s>>8,s&255};
    if (sendAll(_stream.fd,msg,sizeof msg)) return YES;
    shutdown(_stream.fd,SHUT_RDWR);
    return NO;
}
- (void)tap:(UITapGestureRecognizer *)g {
    if (!_pointer || _pendingPercent) return;
#if !TARGET_OS_VISION
    if (_stream.fleet && !(_canvas.selectedInput&SFTrackpad)) return;
#endif
    CGPoint p=[g locationInView:g.view];
#if TARGET_OS_VISION
    if (((InputSurface *)g.view).appID) {
        if (![self acceptsSurface:(InputSurface *)g.view]) return;
        if (_sharePointer) [self event:7 point:CGPointZero steps:2];
        [self appEvent:1 point:p steps:0 surface:(InputSurface *)g.view];
        [self appEvent:2 point:p steps:0 surface:(InputSurface *)g.view];
        return;
    }
    p=[self desktopPoint:p inSurface:(InputSurface *)g.view];
    if (_sharePointer) [self event:7 point:p steps:2];
#endif
    [self event:1 point:p steps:0]; [self event:2 point:p steps:0];
}
- (void)drag:(UIPanGestureRecognizer *)g {
    if (!_pointer) return;
#if !TARGET_OS_VISION
    if (_stream.fleet && !(_canvas.selectedInput&SFTrackpad)) return;
#endif
    CGPoint p=[g locationInView:_canvas];
    if (g.state==UIGestureRecognizerStateBegan) {
        CGPoint delta=[g translationInView:_canvas]; [self event:1 point:CGPointMake(p.x-delta.x,p.y-delta.y) steps:0]; _pressed=YES;
    } else if (g.state==UIGestureRecognizerStateChanged && _pressed) [self event:0 point:p steps:0];
    else if (_pressed) { [self event:2 point:p steps:0]; _pressed=NO; }
}
- (void)scroll:(ScrollPan *)g {
    if (!_scrolls || _pendingPercent || (g.state!=UIGestureRecognizerStateBegan &&
        g.state!=UIGestureRecognizerStateChanged && g.state!=UIGestureRecognizerStateEnded)) return;
    CGPoint delta=[g translationInView:g.view];
    BOOL began=g.state==UIGestureRecognizerStateBegan;
    if (began) {
        CGPoint point=[g locationInView:g.view];
        g.origin=CGPointMake(point.x-delta.x,point.y-delta.y);
        g.sent=0;
    }
#if TARGET_OS_VISION
    InputSurface *surface=(InputSurface *)g.view;
    if (surface.appID && ![self acceptsSurface:surface]) return;
    CGPoint target=[self desktopPoint:g.origin inSurface:surface];
    if (began) {
        if (surface.appID) [self appEvent:0 point:target steps:0 surface:surface];
        else [self event:0 point:target steps:0];
    }
    CGFloat distance=-delta.y;
    const int step=16;
#else
    if (_stream.fleet && !(_canvas.selectedInput&SFTrackpad)) return;
    // iPad two-finger scrolling follows the fingers, not a gaze target.
    if (began) { [g setTranslation:CGPointZero inView:g.view]; return; }
    CGPoint target=[g locationInView:g.view];
    CGFloat distance=-delta.y;
    const int step=24;
#endif
    int steps=(int)((distance-g.sent*step)/step);
    g.sent+=steps;
#if TARGET_OS_VISION
    if (g.state!=UIGestureRecognizerStateEnded) {
        g.lastMotion=CACurrentMediaTime();
    } else if (CACurrentMediaTime()-g.lastMotion<0.10) {
        CGSize size=surface.bounds.size;
        if (size.width>0 && size.height>0) {
            CGPoint uv=CGPointMake(target.x/size.width,target.y/size.height);
            [self.spatial startMomentum:surface.appID owner:surface.owner at:uv velocity:-[g velocityInView:surface].y
                              remainder:distance-g.sent*step];
        }
    }
    if (steps && surface.appID) [self appEvent:3 point:target steps:steps surface:surface];
    else
#endif
    if (steps) [self event:3 point:target steps:steps];
}
@end

#if TARGET_OS_VISION
#include "Clipboard.inc"
#include "Workspace.inc"

#else
@interface ReceiverScene : UIResponder <UIWindowSceneDelegate>
@property(nonatomic,strong) UIWindow *window;
@property(nonatomic,copy) NSDictionary *pendingWorkspace;
@end
@implementation ReceiverScene
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {
    self.window=[[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    if (UIDevice.currentDevice.userInterfaceIdiom==UIUserInterfaceIdiomPhone) {
        SFFleetProfiles *profiles=[[SFFleetProfiles alloc] initWithStyle:UITableViewStyleInsetGrouped];
        profiles.media=YES;
        UINavigationController *nav=[[UINavigationController alloc] initWithRootViewController:profiles];
        nav.navigationBar.prefersLargeTitles=YES;
        self.window.rootViewController=nav;
    } else
        self.window.rootViewController=[Viewer new];
    [self.window makeKeyAndVisible];
    [self scene:scene openURLContexts:options.URLContexts];
}
- (void)showPendingWorkspace {
    NSDictionary *destination=_pendingWorkspace;
    if (!destination) return;
    _pendingWorkspace=nil;
    UIViewController *root=self.window.rootViewController;
    if ([root isKindOfClass:Viewer.class]) [(Viewer *)root showWorkspace:destination];
    else {
        UINavigationController *nav=(UINavigationController *)root;
        [(SFFleetProfiles *)nav.viewControllers.firstObject showTailnet:destination];
    }
}
- (void)scene:(UIScene *)scene openURLContexts:(NSSet<UIOpenURLContext *> *)contexts {
    _pendingWorkspace=contexts.count==1 ? SFWorkspaceLink(contexts.anyObject.URL) : nil;
    if (scene.activationState==UISceneActivationStateForegroundActive) [self showPendingWorkspace];
}
- (void)sceneDidBecomeActive:(UIScene *)scene {
    [self showPendingWorkspace];
    UIViewController *root=self.window.rootViewController;
    if ([root isKindOfClass:Viewer.class]) [(Viewer *)root listen];
}
- (void)stopEndpoint {
    _pendingWorkspace=nil;
    UIViewController *root=self.window.rootViewController;
    if ([root isKindOfClass:Viewer.class]) [(Viewer *)root stop];
    else {
        UIViewController *top=[(UINavigationController *)root topViewController];
        if ([top isKindOfClass:SFPhoneAudio.class]) [(SFPhoneAudio *)top leave];
    }
}
- (void)sceneDidEnterBackground:(UIScene *)scene {
    [self stopEndpoint];
}
- (void)sceneDidDisconnect:(UIScene *)scene {
    [self stopEndpoint];
    self.window=nil;
}
@end

@interface App : UIResponder <UIApplicationDelegate>
@end
@implementation App
- (UISceneConfiguration *)application:(UIApplication *)app configurationForConnectingSceneSession:(UISceneSession *)session options:(UISceneConnectionOptions *)options {
    UISceneConfiguration *config=[[UISceneConfiguration alloc] initWithName:nil sessionRole:session.role];
    config.delegateClass=ReceiverScene.class;
    return config;
}
@end
int main(int argc,char **argv) { @autoreleasepool { return UIApplicationMain(argc,argv,nil,NSStringFromClass(App.class)); } }
#endif
