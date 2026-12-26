#import "PhoneInputPad.h"
#import <GameController/GameController.h>
#import <QuartzCore/CALayer.h>
#import <math.h>

typedef NS_ENUM(unsigned, SFGesture) {
    SFIdle, SFTap, SFMove, SFDrag, SFTwoTap, SFScroll, SFLastFinger
};

// Match the Android pad and fleet_pointer's virtual pointing surface. Lifting
// to reposition a finger doesn't reset the cursor.
static const CGFloat Width=1920, Height=1080, Speed=3, WheelStep=32, Slop=8;
static const NSTimeInterval HoldTime=0.5;

@implementation SFPhoneInputPad {
    BOOL _keyboard, _armed;
    BOOL (^_send)(NSData *);
    dispatch_block_t _stopped;
    id _disconnect;
    BOOL _held[232];
    NSUInteger _heldCount;
    UIImageView *_indicator;
    CGPoint _cursor;
    CGSize _padSize;
    SFGesture _gesture;
    NSTimer *_hold;
    NSTimeInterval _started;
    NSUInteger _contacts;
    __weak UITouch *_first;
    __weak UITouch *_second;
    CGPoint _firstStart, _secondStart, _last, _wheel;
}

- (instancetype)initWithKeyboard:(BOOL)keyboard send:(BOOL (^)(NSData *))send stopped:(dispatch_block_t)stopped {
    if ((self=[super initWithFrame:CGRectZero])) {
        _keyboard=keyboard;
        _send=[send copy];
        _stopped=[stopped copy];
        _cursor=CGPointMake(Width/2,Height/2);
        self.userInteractionEnabled=NO;
        self.multipleTouchEnabled=!keyboard;
        self.backgroundColor=UIColor.secondarySystemBackgroundColor;
        self.layer.cornerRadius=16;
        self.layer.cornerCurve=kCACornerCurveContinuous;
        self.clipsToBounds=YES;
        _indicator=[[UIImageView alloc] initWithImage:[UIImage systemImageNamed:keyboard ? @"keyboard" : @"cursorarrow"]
                                    highlightedImage:[UIImage systemImageNamed:keyboard ? @"keyboard.fill" : @"cursorarrow.click"]];
        _indicator.contentMode=UIViewContentModeScaleAspectFit;
        _indicator.tintColor=UIColor.secondaryLabelColor;
        [self addSubview:_indicator];
        self.isAccessibilityElement=YES;
        self.accessibilityLabel=keyboard ? @"Physical keyboard" : @"Remote touchpad";
        self.accessibilityTraits=keyboard ? UIAccessibilityTraitStaticText : UIAccessibilityTraitAllowsDirectInteraction;
    }
    return self;
}

- (void)placeIndicator {
    CGRect area=self.bounds;
    CGFloat size=MIN(_keyboard ? 56 : 28,MIN(area.size.width,area.size.height));
    _indicator.frame=CGRectMake(area.origin.x+(area.size.width-size)*_cursor.x/Width,
                                area.origin.y+(area.size.height-size)*_cursor.y/Height,size,size);
}

- (void)layoutSubviews {
    [super layoutSubviews];
    if (!CGSizeEqualToSize(_padSize,self.bounds.size)) {
        _padSize=self.bounds.size;
        [self cancelGesture];
    }
    [self placeIndicator];
}

- (NSString *)accessibilityValue {
    if (!_armed) return @"Inactive";
    return _gesture==SFDrag ? @"Dragging" : @"Active";
}

- (BOOL)foreground {
    UIWindow *window=self.window;
    return window.isKeyWindow && window.windowScene &&
           window.windowScene.activationState==UISceneActivationStateForegroundActive;
}

- (BOOL)canBecomeFirstResponder { return self.userInteractionEnabled && _send!=nil; }

- (BOOL)arm {
    if (!_send || _armed) return NO;
    self.userInteractionEnabled=YES;
    if (![self foreground] || ![self becomeFirstResponder] || !self.isFirstResponder || ![self foreground]) {
        [self stop];
        return NO;
    }
    _armed=YES;
    _padSize=self.bounds.size;
    _indicator.tintColor=nil;
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center addObserver:self selector:@selector(lostFocus:) name:UIWindowDidResignKeyNotification object:self.window];
    [center addObserver:self selector:@selector(lostFocus:) name:UISceneWillDeactivateNotification object:self.window.windowScene];
    if (_keyboard) {
        __weak SFPhoneInputPad *weakSelf=self;
        _disconnect=[center addObserverForName:GCKeyboardDidDisconnectNotification object:nil
                                        queue:NSOperationQueue.mainQueue usingBlock:^(NSNotification *note) {
            [weakSelf lostFocus:note];
        }];
    }
    return YES;
}

- (void)stop {
    if (!_send) return;
    _armed=NO;
    _send=nil;
    _stopped=nil;
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center removeObserver:self name:UIWindowDidResignKeyNotification object:nil];
    [center removeObserver:self name:UISceneWillDeactivateNotification object:nil];
    if (_disconnect) [center removeObserver:_disconnect];
    _disconnect=nil;
    // Closing the lease releases this source's keys/buttons on the host. Do
    // not queue even a release after focus loss or a failed send.
    [self cancelGesture];
    self.userInteractionEnabled=NO;
    _indicator.tintColor=UIColor.secondaryLabelColor;
    if (self.isFirstResponder) [super resignFirstResponder];
}

- (void)lostFocus:(NSNotification *)note {
    if (!_armed) return;
    dispatch_block_t stopped=_stopped;
    [self stop];
    stopped();
}

- (BOOL)resignFirstResponder {
    BOOL result=[super resignFirstResponder];
    [self lostFocus:nil];
    return result;
}

- (void)didMoveToWindow {
    [super didMoveToWindow];
    if (_armed) [self lostFocus:nil];
}

- (BOOL)focused {
    if (_armed && (!self.isFirstResponder || ![self foreground])) [self lostFocus:nil];
    return _armed;
}

- (BOOL)emit:(uint8_t)action value:(int)value {
    if (![self focused]) return NO;
    uint16_t x=0, y=0, v=(uint16_t)value;
    if (!_keyboard && action!=4) {
        x=lround(_cursor.x*65535/Width);
        y=lround(_cursor.y*65535/Height);
    }
    const uint8_t bytes[]={action,x>>8,x,y>>8,y,v>>8,v};
    if (!_send([NSData dataWithBytes:bytes length:sizeof(bytes)])) [self lostFocus:nil];
    return _armed;
}

- (BOOL)keys:(NSSet<UIPress *> *)presses down:(BOOL)down {
    if (!_keyboard || ![self focused]) return NO;
    // Escape consumes the entire batch, even when it includes a modifier.
    for (UIPress *press in presses) if (press.key.keyCode==UIKeyboardHIDUsageKeyboardEscape) {
        [self lostFocus:nil];
        return YES;
    }
    BOOL handled=NO;
    // UIKit batches are unordered. Press modifiers first, release them last.
    for (int pass=0; pass<2; pass++) for (UIPress *press in presses) {
        NSUInteger usage=press.key.keyCode;
        BOOL modifier=usage>=224 && usage<=231;
        if (!modifier && usage!=103 && (usage<4 || usage>101)) continue;
        if (modifier!=(pass==0 ? down : !down)) continue;
        handled=YES;
        if (_held[usage]==down) continue;
        _held[usage]=down;
        if (down) _heldCount++; else _heldCount--;
        if (![self emit:down ? 17 : 18 value:(int)usage]) return YES;
    }
    _indicator.highlighted=_heldCount!=0;
    return handled;
}

- (void)pressesBegan:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
    if (![self keys:presses down:YES]) [super pressesBegan:presses withEvent:event];
}
- (void)pressesEnded:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
    if (![self keys:presses down:NO]) [super pressesEnded:presses withEvent:event];
}
- (void)pressesCancelled:(NSSet<UIPress *> *)presses withEvent:(UIPressesEvent *)event {
    if (_keyboard && _armed && _heldCount) [self lostFocus:nil];
    else [super pressesCancelled:presses withEvent:event];
}

- (SFGesture)endGesture {
    SFGesture previous=_gesture;
    [_hold invalidate];
    _hold=nil;
    _gesture=SFIdle;
    _indicator.highlighted=NO;
    return previous;
}

- (void)cancelGesture {
    if ([self endGesture]==SFDrag && _armed) [self emit:4 value:0];
}

- (void)hold:(NSTimer *)timer {
    if (_gesture!=SFTap || ![self focused]) return;
    _hold=nil;
    _gesture=SFDrag;
    _indicator.highlighted=YES;
    [self emit:1 value:0];
}

- (BOOL)accessibilityActivate {
    return !_keyboard && !_contacts && [self emit:1 value:0] && [self emit:2 value:0];
}

static BOOL outsideSlop(CGPoint a, CGPoint b) {
    CGFloat dx=a.x-b.x, dy=a.y-b.y;
    return dx*dx+dy*dy>Slop*Slop;
}

- (BOOL)moved:(UITouch *)touch from:(CGPoint)start event:(UIEvent *)event {
    if (outsideSlop([touch locationInView:self],start)) return YES;
    for (UITouch *sample in [event coalescedTouchesForTouch:touch])
        if (outsideSlop([sample locationInView:self],start)) return YES;
    return NO;
}

- (CGPoint)midpoint {
    CGPoint a=[_first locationInView:self], b=[_second locationInView:self];
    return CGPointMake((a.x+b.x)/2,(a.y+b.y)/2);
}

- (void)touchesBegan:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    if (_keyboard || ![self focused]) return;
    for (UITouch *touch in touches) {
        _contacts++;
        if (touch.type!=UITouchTypeDirect || _contacts>2) {
            [self cancelGesture];
        } else if (_contacts==1) {
            _first=touch;
            _last=_firstStart=[touch locationInView:self];
            _started=touch.timestamp;
            _gesture=SFTap;
            _hold=[NSTimer timerWithTimeInterval:HoldTime target:self selector:@selector(hold:) userInfo:nil repeats:NO];
            [NSRunLoop.mainRunLoop addTimer:_hold forMode:NSRunLoopCommonModes];
        } else if (_gesture==SFTap || _gesture==SFMove || _gesture==SFDrag) {
            BOOL tap=_gesture==SFTap && ![self moved:_first from:_firstStart event:event];
            [self cancelGesture];
            if (!_armed) return;
            _second=touch;
            _secondStart=[touch locationInView:self];
            _last=[self midpoint];
            _wheel=CGPointZero;
            _gesture=tap ? SFTwoTap : SFScroll;
        } else [self cancelGesture];
    }
}

- (void)wheel:(uint8_t)action remainder:(CGFloat *)amount {
    int steps=(int)(*amount/WheelStep);
    if (!steps) return;
    *amount-=steps*WheelStep;
    [self emit:action value:MAX(-16,MIN(16,steps))];
}

- (void)track:(UIEvent *)event {
    if (_gesture==SFIdle) return;
    if (_gesture==SFLastFinger) {
        if ([self moved:_first from:_firstStart event:event]) [self cancelGesture];
        return;
    }
    if (_gesture==SFTwoTap || _gesture==SFScroll) {
        // A pinch moves both contacts even if the centroid stays still.
        if (_gesture==SFTwoTap && ![self moved:_first from:_firstStart event:event] &&
            ![self moved:_second from:_secondStart event:event]) return;
        _gesture=SFScroll;
        CGPoint mid=[self midpoint];
        _wheel.x+=_last.x-mid.x;
        _wheel.y+=_last.y-mid.y;
        _last=mid;
        [self wheel:3 remainder:&_wheel.y];
        [self wheel:10 remainder:&_wheel.x];
        return;
    }
    if (_gesture==SFTap) {
        if (![self moved:_first from:_firstStart event:event]) return;
        [self cancelGesture];
        _gesture=SFMove;
    }
    CGPoint p=[_first locationInView:self];
    CGFloat x=_cursor.x+(p.x-_last.x)*Speed, y=_cursor.y+(p.y-_last.y)*Speed;
    _last=p;
    CGPoint next=CGPointMake(MAX(0,MIN(Width,x)),MAX(0,MIN(Height,y)));
    if (CGPointEqualToPoint(next,_cursor)) return;
    _cursor=next;
    [self placeIndicator];
    [self emit:0 value:0];
}

- (void)touchesMoved:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    if (!_keyboard && [self focused]) [self track:event];
}

- (void)touchesEnded:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    if (_keyboard || ![self focused]) return;
    [self track:event];
    _contacts-=touches.count;
    if (_gesture==SFTwoTap && _contacts==1) {
        // The remaining contact can still move or cancel the secondary tap.
        if ([touches containsObject:_first]) {
            _first=_second;
            _firstStart=_secondStart;
        }
        _gesture=SFLastFinger;
        return;
    }
    SFGesture previous=[self endGesture];
    if (previous==SFTap) [self accessibilityActivate];
    else if (previous==SFDrag) [self emit:2 value:0];
    else if ((previous==SFTwoTap || previous==SFLastFinger) && touches.anyObject.timestamp-_started<HoldTime) {
        if ([self emit:8 value:0]) [self emit:9 value:0];
    }
}

- (void)touchesCancelled:(NSSet<UITouch *> *)touches withEvent:(UIEvent *)event {
    if (_keyboard || ![self focused]) return;
    _contacts-=touches.count;
    [self cancelGesture];
}
@end
