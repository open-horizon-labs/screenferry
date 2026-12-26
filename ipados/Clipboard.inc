
// Upstream: 7-byte action 11, operation, three reserved bytes, big-endian length, then UTF-8.
// Downstream: a framed packet at reserved timestamp 2. First byte is the reply kind.
enum { ClipSend=1, ClipRequest, ClipWatch, ClipUnwatch, ClipChanged };
enum { ClipReceived=1, ClipUpdate, ClipSent, ClipError, ClipWatchFailed };

@interface ClipboardControls : NSObject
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
    _clips=[ClipboardControls new];
}
- (BOOL)clipboardSyncing { return self.clips.watching; }
- (void)copyToLinux { [self sendClipboard:YES]; }
- (void)copyFromLinux { self.clips.requested=[self clipboardCommand:ClipRequest text:nil]; }
- (BOOL)clipboardCommand:(uint8_t)op text:(NSData *)text {
    if (!_presented || !_stream || _stream.fleet || _pendingPercent) return NO;
    uint16_t n=(uint16_t)text.length;
    uint8_t msg[]={11,op,0,0,0,n>>8,n&255};
    if (!sendAll(_stream.fd,msg,sizeof msg) || (n && !sendAll(_stream.fd,text.bytes,n))) {
        shutdown(_stream.fd,SHUT_RDWR);
        return NO;
    }
    return YES;
}
- (void)sendClipboard:(BOOL)manual {
    if (_stream.fleet) return;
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
        [self updateOverlays];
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
- (void)syncClipboard:(BOOL)enabled {
    if (!_presented || _stream.fleet || _pendingPercent || enabled==self.clips.watching) return;
    if (enabled) {
        self.clips.enabled=YES;
        [self startClipboard];
    } else {
        [self stopClipboard];
        [self clipboardCommand:ClipUnwatch text:nil];
    }
    [self updateOverlays];
}
@end
