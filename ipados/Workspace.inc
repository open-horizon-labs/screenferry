// A layout belongs to a frame epoch, not to the next packet to arrive. The
// broker coalesces updates and the decoder coalesces pictures independently.
static BOOL cropRect(id values, CGSize video, CGRect *out) {
    if (![values isKindOfClass:NSArray.class] || [values count]!=4) return NO;
    CGFloat p[4];
    for (int i=0;i<4;i++) {
        NSNumber *number=values[i];
        if (![number isKindOfClass:NSNumber.class]) return NO;
        p[i]=number.doubleValue;
        if (p[i]<0 || p[i]!=floor(p[i])) return NO;
    }
    *out=CGRectMake(p[0],p[1],p[2],p[3]);
    return !CGRectIsEmpty(*out) && CGRectContainsRect((CGRect){CGPointZero,video},*out);
}

@implementation Viewer (Workspace)
- (void)setupWorkspace {
    _appSurfaces=[NSHashTable weakObjectsHashTable];
    UIButtonConfiguration *config=UIButtonConfiguration.tintedButtonConfiguration;
    config.image=[UIImage systemImageNamed:@"square.grid.2x2"];
    config.imagePlacement=NSDirectionalRectEdgeTop;
    config.contentInsets=NSDirectionalEdgeInsetsMake(2,0,2,0);
    config.attributedTitle=[[NSAttributedString alloc] initWithString:@"Apps" attributes:@{NSFontAttributeName:[UIFont systemFontOfSize:11 weight:UIFontWeightMedium]}];
    __weak Viewer *viewer=self;
    _apps=[UIButton buttonWithConfiguration:config primaryAction:[UIAction actionWithHandler:^(UIAction *action){
        [viewer.spatial openPalette];
    }]];
    _apps.accessibilityLabel=@"Open Spatial Workspace";
    _apps.hidden=YES;
    [self.view addSubview:_apps];
}
- (void)receiveWorkspace:(NSData *)data {
    NSDictionary *state=[NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CGRect desktop;
    NSMutableDictionary *crops=[NSMutableDictionary dictionary];
    if (![state isKindOfClass:NSDictionary.class] || ![state[@"epoch"] isKindOfClass:NSNumber.class] ||
        ![state[@"apps"] isKindOfClass:NSArray.class] || [state[@"apps"] count]>8 ||
        [state[@"epoch"] unsignedIntegerValue]>UINT16_MAX || !cropRect(state[@"desktop"],_video,&desktop)) goto invalid;
    for (id item in state[@"apps"]) {
        if (![item isKindOfClass:NSDictionary.class]) goto invalid;
        NSNumber *identifier=item[@"id"];
        CGRect rect;
        if (![identifier isKindOfClass:NSNumber.class] || identifier.integerValue<1 || identifier.integerValue>UINT16_MAX ||
            crops[identifier] || !cropRect(item[@"rect"],_video,&rect) || CGRectIntersectsRect(desktop,rect)) goto invalid;
        for (NSValue *other in crops.allValues) if (CGRectIntersectsRect(other.CGRectValue,rect)) goto invalid;
        crops[identifier]=[NSValue valueWithCGRect:rect];
    }
    if (!_workspaceData || _epoch!=[state[@"epoch"] integerValue]) {
        for (AppPanel *panel in _appSurfaces) panel.hidden=YES;
        _lastImage=nil;
        _epoch=[state[@"epoch"] intValue];
        _desktopCrop=desktop;
        _crops=crops;
        _repaint=YES;
    } else if (![_crops isEqualToDictionary:crops] || !CGRectEqualToRect(_desktopCrop,desktop)) goto invalid;
    if (!_presented && !_workspaceData && !crops.count && !_volumeControls && !_canvas.window)
        [self.spatial restoreForFirstFrame];
    _workspaceData=data;
    if (_presented) [self.spatial workspaceState:data];
    [self updateOverlays];
    return;
invalid:
    _stream.failure=@"Invalid spatial window layout.";
    shutdown(_stream.fd,SHUT_RDWR);
}
- (void)workspaceCommand:(NSData *)json {
    if (!_workspaceData || !_presented || !_stream || _pendingPercent || !json.length || json.length>4096) return;
    uint16_t n=json.length;
    uint8_t header[]={14,0,0,0,0,n>>8,n&255};
    if (!sendAll(_stream.fd,header,sizeof header) || !sendAll(_stream.fd,json.bytes,n)) shutdown(_stream.fd,SHUT_RDWR);
}
- (void)appEvent:(uint8_t)type point:(CGPoint)p steps:(int)steps surface:(Canvas *)surface {
    if (!_workspaceData || !_presented || !_stream || _pendingPercent || !_crops[@(surface.appID)] || surface.superview.hidden) return;
    if (type==7) {
        if (steps<4) [self event:7 point:CGPointZero steps:steps];
        return;
    }
    CGSize size=surface.bounds.size;
    if (!size.width || !size.height) return;
    uint16_t x=lround(MAX(0,MIN(1,p.x/size.width))*65535), y=lround(MAX(0,MIN(1,p.y/size.height))*65535);
    uint16_t s=(int16_t)steps, i=surface.appID;
    uint8_t msg[]={15,i>>8,i&255,_epoch>>8,_epoch&255,0,7,type,x>>8,x&255,y>>8,y&255,s>>8,s&255};
    if (!sendAll(_stream.fd,msg,sizeof msg)) shutdown(_stream.fd,SHUT_RDWR);
}
- (UIView *)appSurface:(NSInteger)identifier {
    AppPanel *panel=[AppPanel new];
    panel.hidden=YES;
    Canvas *canvas=[Canvas new];
    canvas.appID=identifier;
    panel.canvas=canvas;
    [panel addSubview:canvas];
    CAMetalLayer *layer=(CAMetalLayer *)canvas.layer;
    layer.device=_commands.device;
    layer.framebufferOnly=NO;
    __weak Viewer *viewer=self;
    __weak Canvas *weakCanvas=canvas;
    [canvas setupPointer:^(uint8_t type, CGPoint p, int steps){
        [viewer appEvent:type point:p steps:steps surface:weakCanvas];
    }];
    [canvas setSharing:_sharePointer && !_resolution.hidden];
    UITapGestureRecognizer *tap=[[UITapGestureRecognizer alloc] initWithTarget:self action:@selector(tap:)];
    UIPanGestureRecognizer *pan=[[UIPanGestureRecognizer alloc] initWithTarget:self action:@selector(scroll:)];
    tap.allowedTouchTypes=pan.allowedTouchTypes=@[@(UITouchTypeDirect),@(UITouchTypeIndirect)];
    [tap requireGestureRecognizerToFail:pan];
    [canvas addGestureRecognizer:tap]; [canvas addGestureRecognizer:pan];
    [_appSurfaces addObject:panel];
    panel.attached=^{ Viewer *v=viewer; if (v) v->_repaint=YES; };
    _repaint=YES;
    return panel;
}
- (CIImage *)drawWorkspace:(CIImage *)atlas command:(id<MTLCommandBuffer>)cmd colorSpace:(CGColorSpaceRef)cs {
    for (AppPanel *panel in _appSurfaces) {
        NSValue *value=_crops[@(panel.canvas.appID)];
        if (!value || !panel.window || panel.window.windowScene.activationState==UISceneActivationStateBackground) continue;
        CGRect r=value.CGRectValue;
        CAMetalLayer *layer=(CAMetalLayer *)panel.canvas.layer;
        if (!CGSizeEqualToSize(panel.source,r.size)) {
            panel.source=r.size;
            [panel setNeedsLayout]; [panel layoutIfNeeded];
            layer.drawableSize=r.size;
        }
        id<CAMetalDrawable> surface=[layer nextDrawable];
        if (!surface) continue;
        [_context render:atlas toMTLTexture:surface.texture commandBuffer:cmd bounds:r colorSpace:cs];
        [cmd presentDrawable:surface];
        panel.hidden=NO;
    }
    CGRect r=_desktopCrop;
    if (CGSizeEqualToSize(r.size,_video)) return atlas;
    CIImage *desktop=[[atlas imageByCroppingToRect:r] imageByApplyingTransform:CGAffineTransformMakeTranslation(-r.origin.x,-r.origin.y)];
    return [desktop imageByApplyingTransform:CGAffineTransformMakeScale(_video.width/r.size.width,_video.height/r.size.height)];
}
@end
