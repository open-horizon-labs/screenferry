// A single, optional return channel for one accepted TAILNET DATA attachment.
// State and input stay on the main queue. Only PNG encoding runs off queue.
@interface SFViewerChannel : NSObject
@property(nonatomic,readonly) NSUInteger generation;
- (void)record:(CIImage *)frame generation:(NSUInteger)generation;
@property(nonatomic,copy) UIView *(^surface)(CGRect *crop, BOOL *clickable);
@property(nonatomic,copy) BOOL (^click)(UIView *surface, CGPoint uv);
@property(nonatomic,strong) CIContext *context;
@property(nonatomic,readonly) BOOL attached;
- (void)start:(NSDictionary *)profile ticket:(NSString *)ticket;
- (void)invalidateClick;
- (void)resetFrame;
- (void)close;
@end

static BOOL viewerInteger(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value)==CFNumberGetTypeID() &&
        !CFNumberIsFloatType((__bridge CFNumberRef)value);
}

@implementation SFViewerChannel {
    nw_connection_t _connection;
    BOOL _started;
    CIImage *_frame;
    NSUInteger _exchange;
    NSString *_token;
    __weak UIView *_surfaceAtCapture;
    CGRect _crop, _bounds;
}
- (BOOL)attached { return _connection!=nil; }
- (void)record:(CIImage *)frame generation:(NSUInteger)generation {
    if (_connection && generation==_generation) _frame=frame;
}
- (void)invalidateClick { _token=nil; }
- (void)blur:(NSNotification *)note { [self invalidateClick]; }
- (void)resetFrame {
    _generation++;
    _frame=nil;
    [self invalidateClick];
}
- (void)close {
    [self resetFrame];
    if (_connection) nw_connection_cancel(_connection);
    _connection=nil;
}
- (void)deadline {
    NSUInteger exchange=++_exchange;
    __weak SFViewerChannel *weakSelf=self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW,12*NSEC_PER_SEC),dispatch_get_main_queue(),^{
        SFViewerChannel *channel=weakSelf;
        if (channel && channel->_exchange==exchange) [channel close];
    });
}
- (void)read:(uint32_t)length then:(void (^)(NSData *))done {
    nw_connection_receive(_connection,length,length,^(dispatch_data_t bytes,nw_content_context_t ctx,bool end,nw_error_t error){
        NSData *data=(NSData *)bytes;
        if (!self->_connection || error || end || data.length!=length) { [self close]; return; }
        done(data);
    });
}
- (void)start:(NSDictionary *)profile ticket:(NSString *)ticket {
    if (!SFFleetTailnet(profile) || !(_connection=SFFleetConnection(profile))) return;
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    for (NSNotificationName name in @[UIWindowDidResignKeyNotification, UISceneWillDeactivateNotification,
                                      UIApplicationWillResignActiveNotification])
        [center addObserver:self selector:@selector(blur:) name:name object:nil];
    [self deadline];
    __weak SFViewerChannel *weakSelf=self;
    nw_connection_set_state_changed_handler(_connection,^(nw_connection_state_t state,nw_error_t error){
        SFViewerChannel *channel=weakSelf;
        if (!channel || !channel->_connection) return;
        if (state==nw_connection_state_failed || state==nw_connection_state_cancelled) { [channel close]; return; }
        if (state!=nw_connection_state_ready || channel->_started) return;
        channel->_started=YES;
        nw_connection_t connection=channel->_connection;
        if (!SFFleetPeer(connection,profile)) { [channel close]; return; }
        lineNW(connection,[NSString stringWithFormat:@"TAILNET VIEWER1 %@ %@ %@\n",profile[@"workspace"],profile[@"target"],ticket]);
        [channel read:3 then:^(NSData *reply){
            if (memcmp(reply.bytes,"OK\n",3)) { [channel close]; return; }
            [channel next];
        }];
    });
    nw_connection_start(_connection);
}
- (void)next {
    _exchange++; // No deadline between operations, even on a static desktop.
    [self read:1 then:^(NSData *first){
        [self deadline];
        [self read:3 then:^(NSData *rest){
            uint32_t length;
            memcpy(&length,first.bytes,1);
            memcpy((uint8_t *)&length+1,rest.bytes,3);
            length=ntohl(length);
            if (!length || length>1024) { [self close]; return; }
            [self read:length then:^(NSData *body){
                id request=memchr(body.bytes,0,body.length) ? nil : [NSJSONSerialization JSONObjectWithData:body options:0 error:NULL];
                [self handle:[request isKindOfClass:NSDictionary.class] ? request : nil];
            }];
        }];
    }];
}
- (void)reply:(NSDictionary *)reply png:(NSData *)png {
    if (!_connection) return;
    NSData *json=[NSJSONSerialization dataWithJSONObject:reply options:0 error:NULL];
    uint32_t n=htonl((uint32_t)json.length);
    NSMutableData *header=[NSMutableData dataWithBytes:&n length:4];
    [header appendData:json];
    if (png) {
        n=htonl((uint32_t)png.length);
        [header appendBytes:&n length:4];
        sendNW(_connection,header,^(nw_error_t error){ if (error) [self close]; });
    }
    sendNW(_connection,png ?: header,^(nw_error_t error){
        if (error || !self->_connection) [self close];
        else [self next];
    });
}
- (void)fail:(NSString *)message { [self reply:@{@"error":message} png:nil]; }
- (BOOL)matches:(UIView *)surface crop:(CGRect)crop {
    return surface && surface==_surfaceAtCapture && CGRectEqualToRect(surface.bounds,_bounds) && CGRectEqualToRect(crop,_crop);
}
- (void)handle:(NSDictionary *)request {
    CGRect crop=CGRectZero;
    BOOL clickable=NO;
    UIView *surface=_frame ? _surface(&crop,&clickable) : nil;
    if ([request[@"op"] isEqual:@"click"]) {
        BOOL valid=_token && [_token isEqual:request[@"screenshot_id"]];
        [self invalidateClick];
        if (!valid || !clickable || ![self matches:surface crop:crop]) { [self fail:@"Stale or view-only screenshot"]; return; }
        NSNumber *x=request[@"x"], *y=request[@"y"];
        if (request.count!=4 || !viewerInteger(x) || !viewerInteger(y) || x.doubleValue<0 || y.doubleValue<0 ||
            x.doubleValue>=crop.size.width || y.doubleValue>=crop.size.height) { [self fail:@"Invalid screenshot coordinates"]; return; }
        // The host maps 0...65535 onto 0...(extent-1), inclusive.
        CGPoint uv=CGPointMake(x.doubleValue/MAX(1,crop.size.width-1),y.doubleValue/MAX(1,crop.size.height-1));
        if (_click(surface,uv)) [self reply:@{@"ok":@YES} png:nil];
        else [self fail:@"Pointer unavailable"];
        return;
    }
    if (![request[@"op"] isEqual:@"screenshot"] || request.count!=1) { [self fail:@"Invalid viewer request"]; return; }
    [self invalidateClick];
    if (!surface || CGRectIsEmpty(crop)) { [self fail:@"No active remote video"]; return; }
    _surfaceAtCapture=surface;
    _bounds=surface.bounds;
    _crop=crop;
    NSString *token=_token=[NSUUID.UUID.UUIDString stringByReplacingOccurrencesOfString:@"-" withString:@""];
    // Wire crops start at the top left. Core Image's origin is bottom left;
    // use the decoder image, not the flipped Metal texture or the UIKit tree.
    CGRect rect=crop;
    rect.origin.y=CGRectGetHeight(_frame.extent)-CGRectGetMaxY(crop);
    CIImage *picture=[_frame imageByCroppingToRect:rect];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0),^{
        CGColorSpaceRef rgb=CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        NSData *png=[self.context PNGRepresentationOfImage:picture format:kCIFormatRGBA8 colorSpace:rgb options:@{}];
        CGColorSpaceRelease(rgb);
        dispatch_async(dispatch_get_main_queue(),^{
            CGRect current=CGRectZero;
            BOOL allowed=NO;
            UIView *active=self.surface(&current,&allowed);
            if (self->_token!=token || ![self matches:active crop:current]) {
                [self fail:@"Remote video changed"]; return;
            }
            if (!png.length || png.length>32*1024*1024) {
                [self invalidateClick]; [self fail:@"PNG unavailable or too large"]; return;
            }
            if (!clickable || !allowed) [self invalidateClick];
            [self reply:@{@"screenshot_id":token,@"width":@((int)crop.size.width),@"height":@((int)crop.size.height),
                          @"clickable":@(clickable && allowed)} png:png];
        });
    });
}
@end
