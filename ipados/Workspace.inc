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
- (void)selectSpatialHost:(NSString *)host workspace:(NSString *)workspace input:(BOOL)input {
    if (_stream || _fleet || !_wifi.browser) return;
    if (!SFFleetHost(host) || !SFFleetWorkspace(workspace)) {
        _wifi.message=@"Enter a full machine.tailnet.ts.net name and a workspace ID.";
        [self refreshPicker];
        return;
    }
    WiFi *route=[WiFi new];
    route.fleet=@{@"tailnet":@YES,@"target":@"linux",@"host":host,@"address":host,
                  @"workspace":workspace,@"roles":input ? @[@"trackpad"] : @[]};
    _fleet=route;
    __weak Viewer *viewer=self;
    __weak WiFi *source=route;
    route.changed=^{
        Viewer *v=viewer;
        WiFi *wifi=source;
        if (!v || !wifi || v->_fleet!=wifi) return;
        if (v->_stream) {
            if (!wifi.controls.count) {
                v->_stream.failure=wifi.message;
                shutdown(v->_stream.fd,SHUT_RDWR);
            }
            return;
        }
        // The explicit Connect action covers this one request, not a future
        // reconnect. The shared route checks both CONTROL and the DATA proof.
        if ([wifi.ready containsObject:host] && !wifi.requestTimer && wifi.selectedHost) {
            [wifi requestMode:@"REQUEST"];
        } else [v refreshPicker];
    };
    route.acceptStream=^BOOL(int fd,NSString *ticket){
        Viewer *v=viewer;
        WiFi *wifi=source;
        if (!v || !wifi || v->_fleet!=wifi || v->_stream || !wifi.requestTimer) return NO;
        Stream *stream=[[Stream alloc] initWithFD:fd];
        stream.fleet=YES;
        stream.trackpad=input;
        stream.viewerTicket=ticket;
        stream.link=[NSString stringWithFormat:@"%@ · %@",host,workspace];
        [wifi clearSelection];
        [v receive:stream];
        return YES;
    };
    [route retryFleet];
}
- (void)openSpatialWorkspace:(NSURL *)url {
    // A cold link can precede viewDidAppear. Never queue a replacement for
    // the current sheet, a connection attempt or a running spatial session.
    if (_pendingSpatialLink || _stream || _fleet || _pendingPercent || self.presentedViewController) return;
    _pendingSpatialLink=SFWorkspaceLink(url);
    [self reviewSpatialLink];
}
- (void)reviewSpatialLink {
    if (!_pendingSpatialLink || !_wifi.browser || !self.viewIfLoaded.window) return;
    NSDictionary *destination=_pendingSpatialLink;
    _pendingSpatialLink=nil;
    if (_stream || _fleet || _pendingPercent || self.presentedViewController) return;
    if (![destination[@"target"] isEqual:@"linux"]) {
        UIAlertController *alert=[UIAlertController alertControllerWithTitle:@"Spatial Workspace needs Linux"
            message:@"Choose a Linux workspace in wm³. This Windows link won’t open a spatial desktop."
            preferredStyle:UIAlertControllerStyleAlert];
        [alert addAction:[UIAlertAction actionWithTitle:@"OK" style:UIAlertActionStyleCancel handler:nil]];
        [self presentViewController:alert animated:YES completion:nil];
        return;
    }
    [self chooseSpatialHost:destination];
}
- (void)chooseSpatialHost:(NSDictionary *)destination {
    UIAlertController *alert=[UIAlertController alertControllerWithTitle:@"Linux Spatial Workspace"
        message:@"Bring running Linux windows into space over Tailscale. Choose whether to send pinch and trackpad input to those windows."
        preferredStyle:UIAlertControllerStyleAlert];
    NSUserDefaults *prefs=NSUserDefaults.standardUserDefaults;
    for (NSString *key in @[@"spatialHost",@"spatialWorkspace"]) {
        [alert addTextFieldWithConfigurationHandler:^(UITextField *field){
            field.placeholder=[key isEqual:@"spatialHost"] ? @"machine.tailnet.ts.net" : @"Workspace ID";
            field.accessibilityLabel=field.placeholder;
            field.text=destination ? destination[[key isEqual:@"spatialHost"] ? @"host" : @"workspace"] : [prefs stringForKey:key];
            field.autocapitalizationType=UITextAutocapitalizationTypeNone;
            field.autocorrectionType=UITextAutocorrectionTypeNo;
            field.keyboardType=UIKeyboardTypeASCIICapable;
        }];
    }
    __weak UIAlertController *form=alert;
    for (NSNumber *choice in @[@YES,@NO]) {
        [alert addAction:[UIAlertAction actionWithTitle:choice.boolValue ? @"Connect with Input" : @"Connect without Input"
            style:UIAlertActionStyleDefault handler:^(UIAlertAction *action){
                NSArray<UITextField *> *fields=form.textFields;
                NSCharacterSet *space=NSCharacterSet.whitespaceAndNewlineCharacterSet;
                NSString *host=[fields.firstObject.text stringByTrimmingCharactersInSet:space].lowercaseString;
                NSString *workspace=[fields.lastObject.text stringByTrimmingCharactersInSet:space];
                [self selectSpatialHost:host workspace:workspace input:choice.boolValue];
            }]];
    }
    [alert addAction:[UIAlertAction actionWithTitle:@"Cancel" style:UIAlertActionStyleCancel handler:nil]];
    [self presentViewController:alert animated:YES completion:nil];
}
- (void)spatialChoices {
    __weak Viewer *viewer=self;
    void (^choice)(NSString *,void (^)(Viewer *))=^(NSString *title,void (^select)(Viewer *)){
        UIButton *button=[UIButton buttonWithConfiguration:UIButtonConfiguration.tintedButtonConfiguration
            primaryAction:[UIAction actionWithHandler:^(UIAction *a){
                Viewer *v=viewer;
                if (v && !v->_stream) select(v);
            }]];
        [button setTitle:title forState:UIControlStateNormal];
        [self->_picker addArrangedSubview:button];
    };
    if (_fleet) {
        _status.text=_fleet.message;
        if (!_fleet.controls.count) {
            NSString *retry=fleetInput(_fleet.fleet) ? @"Retry with Input" : @"Retry without Input";
            choice(retry,^(Viewer *v){ [v->_fleet retryFleet]; });
        }
        choice(_fleet.controls.count ? @"Cancel" : @"Computers",^(Viewer *v){
            [v->_fleet stop]; v->_fleet=nil;
            [v refreshPicker];
        });
    } else {
        _status.text=_wifi.message ?: (_wifi.services.count ? @"Choose a computer" : @"Choose a workspace or connect by USB.");
        choice(@"Spatial Workspace via Tailscale",^(Viewer *v){ [v chooseSpatialHost:nil]; });
    }
}
- (void)rejectWorkspace {
    _stream.failure=@"Invalid spatial window layout.";
    shutdown(_stream.fd,SHUT_RDWR);
}
- (void)appMounted {
    // A still frame may already have been drawn before SwiftUI assigned the
    // new scene owner. Reuse it rather than waiting for Linux to change.
    _repaint=YES;
}
- (void)resetWorkspaceInput {
    [self.spatial cancelMomentum];
    for (AppPanel *panel in _appSurfaces) {
        [panel.canvas cancelInteraction];
        panel.hidden=YES;
    }
    for (InputSurface *input in _curveInputs) if (input.appID) [input cancelInteraction];
}
- (BOOL)acceptsSurface:(InputSurface *)surface {
    return self.appInputEnabled && _workspaceData && _presented && _stream && !_pendingPercent &&
        _lastImage && _crops[@(surface.appID)] && surface.window &&
        (surface.curve || !surface.superview.hidden) && [self.spatial ownsApp:surface.appID owner:surface.owner];
}
- (BOOL)hasCurvedApp {
    for (AppPanel *panel in _appSurfaces) if (panel.curve && panel.window) return YES;
    return NO;
}
- (void)receiveWorkspace:(NSData *)data {
    NSDictionary *state=[NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    CGRect desktop;
    CGSize mode=CGSizeZero;
    NSArray *size=nil;
    NSNumber *focus=nil;
    NSMutableDictionary *crops=[NSMutableDictionary dictionary];
    if (![state isKindOfClass:NSDictionary.class] || ![state[@"epoch"] isKindOfClass:NSNumber.class] ||
        ![state[@"apps"] isKindOfClass:NSArray.class] || [state[@"apps"] count]>8 ||
        [state[@"epoch"] unsignedIntegerValue]>UINT16_MAX || !cropRect(state[@"desktop"],_video,&desktop)) goto invalid;
    size=state[@"desktopSize"];
    if (size) {
        if (![size isKindOfClass:NSArray.class] || size.count!=2 ||
            ![size[0] isKindOfClass:NSNumber.class] || ![size[1] isKindOfClass:NSNumber.class]) goto invalid;
        mode=CGSizeMake([size[0] integerValue],[size[1] integerValue]);
        if (mode.width<1 || mode.height<1 || mode.width>16384 || mode.height>16384) goto invalid;
    }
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
        [_viewerChannel resetFrame];
        if (_workspaceData && [state[@"epoch"] integerValue]<_epoch) goto invalid;
        [self resetWorkspaceInput];
        _lastImage=nil;
        _epoch=[state[@"epoch"] intValue];
        _desktopCrop=desktop;
        _crops=crops;
        _repaint=YES;
    } else if (![_crops isEqualToDictionary:crops] || !CGRectEqualToRect(_desktopCrop,desktop)) goto invalid;
    if (!CGSizeEqualToSize(mode,_desktopMode)) {
        _desktopMode=mode;
        [self.view setNeedsLayout];
    }
    focus=state[@"focusedOutput"];
    if (![focus isKindOfClass:NSNumber.class]) focus=nil;
    if (_focusedOutput!=focus && ![_focusedOutput isEqual:focus]) [_viewerChannel invalidateClick];
    _focusedOutput=focus;
    _workspaceData=data;
    if (_presented) [self.spatial workspaceState:data];
    [self updateOverlays];
    return;
invalid:
    [self rejectWorkspace];
}
- (void)workspaceCommand:(NSData *)json {
    [self.spatial cancelMomentum];
    if (!_workspaceData || !_presented || !_stream || _pendingPercent || !json.length || json.length>4096) return;
    uint16_t n=json.length;
    uint8_t header[]={14,0,0,0,0,n>>8,n&255};
    if (!sendAll(_stream.fd,header,sizeof header) || !sendAll(_stream.fd,json.bytes,n)) shutdown(_stream.fd,SHUT_RDWR);
}
- (void)appEvent:(uint8_t)type point:(CGPoint)p steps:(int)steps surface:(InputSurface *)surface {
    if (![self acceptsSurface:surface]) return;
    if (type==7) {
        if (steps<4) [self event:7 point:CGPointZero steps:steps];
        return;
    }
    CGSize size=surface.bounds.size;
    if (!size.width || !size.height) return;
    p=[surface contentPoint:p];
    [self sendApp:surface.appID type:type uv:CGPointMake(p.x/size.width,p.y/size.height) steps:steps];
}
- (BOOL)sendApp:(NSInteger)identifier type:(uint8_t)type uv:(CGPoint)uv steps:(int)steps {
    if (!self.appInputEnabled || !_workspaceData || !_lastImage || !_crops[@(identifier)]) return NO;
    uint16_t x=lround(MAX(0,MIN(1,uv.x))*65535), y=lround(MAX(0,MIN(1,uv.y))*65535);
    uint16_t s=(int16_t)steps, i=identifier;
    uint8_t msg[]={15,i>>8,i&255,_epoch>>8,_epoch&255,0,7,type,x>>8,x&255,y>>8,y&255,s>>8,s&255};
    if (sendAll(_stream.fd,msg,sizeof msg)) return YES;
    shutdown(_stream.fd,SHUT_RDWR);
    return NO;
}
- (UIView *)appSurface:(NSInteger)identifier owner:(NSUUID *)owner curve:(id<CurvedTarget>)curve {
    AppPanel *panel=[AppPanel new];
    panel.appID=identifier;
    panel.owner=owner;
    panel.curve=curve;
    panel.hidden=YES;
    [_appSurfaces addObject:panel];
    __weak Viewer *viewer=self;
    panel.attached=^{ Viewer *v=viewer; if (v) v->_repaint=YES; };
    if (curve) return panel; // The RealityView owns both the texture and hit surfaces.
    Canvas *canvas=[Canvas new];
    canvas.appID=identifier;
    canvas.owner=owner;
    panel.canvas=canvas;
    [panel addSubview:canvas];
    CAMetalLayer *layer=(CAMetalLayer *)canvas.layer;
    layer.device=_commands.device;
    layer.framebufferOnly=NO;
    __weak Canvas *weakCanvas=canvas;
    [canvas setupPointer:^(uint8_t type, CGPoint p, int steps){
        if (type!=7 || steps<4) [viewer.spatial cancelMomentum];
        [viewer appEvent:type point:p steps:steps surface:weakCanvas];
    }];
    [canvas setSharing:_sharePointer && _presented && !_pendingPercent];
    [self attachPinch:canvas];
    return panel;
}
- (CIImage *)drawWorkspace:(CIImage *)atlas command:(id<MTLCommandBuffer>)cmd colorSpace:(CGColorSpaceRef)cs {
    for (AppPanel *panel in _appSurfaces) {
        panel.drawing=NO;
        NSValue *value=_crops[@(panel.appID)];
        if (!value || !panel.window || panel.window.windowScene.activationState==UISceneActivationStateBackground) continue;
        if (![self.spatial ownsApp:panel.appID owner:panel.owner]) continue;
        CGRect r=value.CGRectValue;
        if (panel.curve) {
            id<MTLTexture> target=[panel.curve target:r.size using:cmd];
            if (target) [_context render:atlas toMTLTexture:target commandBuffer:cmd bounds:r colorSpace:cs];
            panel.drawing=target!=nil;
            continue;
        }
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
        panel.drawing=YES;
    }
    CGRect r=_desktopCrop;
    if (CGSizeEqualToSize(r.size,_video)) return atlas;
    CIImage *desktop=[[atlas imageByCroppingToRect:r] imageByApplyingTransform:CGAffineTransformMakeTranslation(-r.origin.x,-r.origin.y)];
    return [desktop imageByApplyingTransform:CGAffineTransformMakeScale(_video.width/r.size.width,_video.height/r.size.height)];
}
@end
