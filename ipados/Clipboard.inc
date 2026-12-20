
// Upstream: 7-byte action 11, operation, three reserved bytes, big-endian length, then UTF-8.
// Downstream: a framed packet at reserved timestamp 2. First byte is the reply kind.
enum { ClipSend=1, ClipRequest, ClipWatch, ClipUnwatch, ClipChanged };
enum { ClipReceived=1, ClipUpdate, ClipSent, ClipError, ClipWatchFailed };

@interface ClipboardControls : NSObject
@property(nonatomic,strong) UIButton *send, *receive;
@property(nonatomic,strong) NSTimer *timer;
@property(nonatomic) NSInteger revision;
@property(nonatomic) BOOL enabled, watching, requested;
@end
@implementation ClipboardControls
@end

@implementation Viewer (Clipboard)
- (ClipboardControls *)clips {
    return _clips;
}
- (void)setupClipboard {
    ClipboardControls *c=[ClipboardControls new];
    _clips=c;
    __weak Viewer *viewer=self;
    for (int i=0;i<2;i++) {
        BOOL send=i==0;
        UIButtonConfiguration *config=UIButtonConfiguration.tintedButtonConfiguration;
        config.image=[UIImage systemImageNamed:send ? @"arrow.up.doc" : @"arrow.down.doc"];
        config.title=send ? @"Send" : @"Receive";
        config.imagePlacement=NSDirectionalRectEdgeTop;
        config.contentInsets=NSDirectionalEdgeInsetsMake(2,0,2,0);
        config.attributedTitle=[[NSAttributedString alloc] initWithString:config.title attributes:@{NSFontAttributeName:[UIFont systemFontOfSize:11 weight:UIFontWeightMedium]}];
        UIButton *button=[UIButton buttonWithConfiguration:config primaryAction:nil];
        button.accessibilityLabel=send ? @"Send clipboard text to Linux" : @"Receive clipboard text from Linux";
        button.hidden=YES;
        [button addAction:[UIAction actionWithHandler:^(UIAction *action){
            Viewer *v=viewer;
            if (send) [v sendClipboard:YES];
            else v.clips.requested=[v clipboardCommand:ClipRequest text:nil];
        }] forControlEvents:UIControlEventTouchUpInside];
        [self.view addSubview:button];
        if (send) c.send=button; else c.receive=button;
    }
}
- (void)moveClipboardTo:(UIView *)parent {
    BOOL inApps=[parent isKindOfClass:UIStackView.class];
    for (UIButton *button in @[self.clips.send,self.clips.receive]) {
        UIButtonConfiguration *config=button.configuration;
        config.imagePlacement=inApps ? NSDirectionalRectEdgeLeading : NSDirectionalRectEdgeTop;
        config.imagePadding=inApps ? 6 : 0;
        NSString *title=button==self.clips.send ? @"Send" : @"Receive";
        config.attributedTitle=[[NSAttributedString alloc] initWithString:title attributes:@{
            NSFontAttributeName:[UIFont systemFontOfSize:inApps ? 16 : 11 weight:UIFontWeightMedium]}];
        button.configuration=config;
        if (inApps) [(UIStackView *)parent addArrangedSubview:button];
        else [parent addSubview:button];
    }
}
- (void)layoutClipboard {
    ClipboardControls *c=self.clips;
    CGFloat x=_volumeControls ? 0 : self.view.bounds.size.width-kStrip;
    c.send.hidden=c.receive.hidden=_resolution.hidden;
    _apps.hidden=_resolution.hidden || !_workspaceData;
    _apps.frame=CGRectMake(x+4,kCorner+(_sessionBar ? 8 : 164),kStrip-8,46);
    if (_sessionBar) {
        _stats.hidden=_resolution.hidden || !_showStats;
        return;
    }
    c.send.frame=CGRectMake(x+4,kCorner+60,kStrip-8,46);
    c.receive.frame=CGRectMake(x+4,kCorner+112,kStrip-8,46);
    _stats.frame=CGRectMake(x+2,kCorner+(_apps.hidden ? 166 : 218),kStrip-4,64);
    _stats.hidden=_resolution.hidden || !_showStats || (!_volumeControls && CGRectGetMaxY(_stats.frame)+kCorner>self.view.bounds.size.height);
}
- (BOOL)clipboardCommand:(uint8_t)op text:(NSData *)text {
    if (!_presented || !_stream || _pendingPercent) return NO;
    uint16_t n=(uint16_t)text.length;
    uint8_t msg[]={11,op,0,0,0,n>>8,n&255};
    if (!sendAll(_stream.fd,msg,sizeof msg) || (n && !sendAll(_stream.fd,text.bytes,n))) {
        shutdown(_stream.fd,SHUT_RDWR);
        return NO;
    }
    return YES;
}
- (void)sendClipboard:(BOOL)manual {
    UIPasteboard *board=UIPasteboard.generalPasteboard;
    self.clips.revision=board.changeCount;
    NSData *data=board.hasStrings ? [board.string dataUsingEncoding:NSUTF8StringEncoding] : nil;
    if (!data.length || data.length>UINT16_MAX) {
        if (manual) [self resolutionNotice:data.length ? @"Text exceeds 65,535 bytes" : @"Copy some text first or allow Paste"];
        return;
    }
    [self clipboardCommand:manual ? ClipSend : ClipChanged text:data];
}
- (void)receiveClipboard:(NSData *)data {
    if (!data.length || !_presented || _pendingPercent) return;
    uint8_t kind=*(const uint8_t *)data.bytes;
    ClipboardControls *c=self.clips;
    if (kind==ClipSent) { [self resolutionNotice:@"Copied to Linux"]; return; }
    NSString *text=[[NSString alloc] initWithBytes:(const uint8_t *)data.bytes+1 length:data.length-1 encoding:NSUTF8StringEncoding];
    if (kind==ClipWatchFailed) {
        if (!c.watching) return;
        [self stopClipboard];
        [self configureResolution:_resolutionPercent];
        [self resolutionNotice:text ?: @"Clipboard sync unavailable"];
        return;
    }
    if (kind==ClipError) {
        c.requested=NO;
        [self resolutionNotice:text ?: @"Clipboard unavailable"];
        return;
    }
    if (!text.length || !((kind==ClipReceived && c.requested) || (kind==ClipUpdate && c.watching))) return;
    UIPasteboard *board=UIPasteboard.generalPasteboard;
    [board setItems:@[@{@"public.utf8-plain-text":text}] options:@{UIPasteboardOptionLocalOnly:@YES}];
    c.revision=board.changeCount;
    if (kind==ClipReceived) { c.requested=NO; [self resolutionNotice:@"Copied from Linux"]; }
}
- (void)stopClipboard {
    ClipboardControls *c=self.clips;
    [c.timer invalidate]; c.timer=nil; c.watching=NO; c.requested=NO;
    c.enabled=NO;
}
- (void)startClipboard {
    if (!self.clips.enabled || self.clips.watching) return;
    ClipboardControls *c=self.clips;
    c.revision=UIPasteboard.generalPasteboard.changeCount;
    if (![self clipboardCommand:ClipWatch text:nil]) return;
    c.watching=YES;
    __weak Viewer *viewer=self;
    c.timer=[NSTimer scheduledTimerWithTimeInterval:0.6 repeats:YES block:^(NSTimer *timer) {
        Viewer *v=viewer;
        if (v && v.clips.watching && UIApplication.sharedApplication.applicationState==UIApplicationStateActive &&
            UIPasteboard.generalPasteboard.changeCount!=v.clips.revision) [v sendClipboard:NO];
    }];
}
- (UIAction *)clipboardOption {
    BOOL sync=self.clips.enabled;
    __weak Viewer *viewer=self;
    UIAction *option=[UIAction actionWithTitle:@"Sync clipboard" image:[UIImage systemImageNamed:@"doc.on.clipboard"] identifier:nil handler:^(UIAction *action){
        Viewer *v=viewer;
        if (!v) return;
        v.clips.enabled=!sync;
        if (sync) { [v stopClipboard]; [v clipboardCommand:ClipUnwatch text:nil]; }
        else [v startClipboard];
        [v configureResolution:v->_resolutionPercent];
    }];
    option.subtitle=@"Share new text copies both ways for this session, including passwords.";
    option.state=sync ? UIMenuElementStateOn : UIMenuElementStateOff;
    return option;
}
@end
