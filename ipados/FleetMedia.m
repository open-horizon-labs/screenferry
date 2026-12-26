#import "FleetMedia.h"
#import "FleetConnection.h"
#import "PhoneAudio.h"
#import "AppleMedia.h"
#define SF_AUX_IMPLEMENTATION
#import "AuxChannels.h"

_Static_assert(SFPhoneMic == SFAppleMediaMic && SFPhoneSpeaker == SFAppleMediaSpeaker &&
               SFPhoneCamera == SFAppleMediaCamera, "media role masks disagree");

dispatch_block_t SFCheckTailnetMedia(NSDictionary *profile, void (^completion)(NSArray<NSString *> *roles)) {
    __block nw_connection_t connection=nil;
    __block dispatch_source_t timeout=nil;
    __block void (^pending)(NSArray<NSString *> *)=[completion copy];
    dispatch_block_t cancel=^{
        pending=nil;
        if (timeout) dispatch_source_cancel(timeout);
        timeout=nil;
        if (connection) nw_connection_force_cancel(connection);
        connection=nil;
    };
    void (^finish)(NSArray<NSString *> *)=^(NSArray<NSString *> *roles) {
        void (^callback)(NSArray<NSString *> *)=pending;
        cancel();
        if (callback) callback(roles);
    };

    NSDictionary *route=[profile isKindOfClass:NSDictionary.class] ? [profile copy] : nil;
    NSString *host=route[@"host"], *workspace=route[@"workspace"];
    char line[256];
    size_t n=0;
    if (SFFleetTailnet(route) && SFFleetMediaAllowed(route) && !route[@"roles"] &&
        [host isKindOfClass:NSString.class] && [host isEqual:route[@"address"]] &&
        [workspace isKindOfClass:NSString.class]) {
        n=SFTailnetMediaQuery(line,sizeof line,workspace.UTF8String,[route[@"target"] UTF8String]);
    }
    if (n) connection=SFFleetConnection(route);
    if (!connection) {
        dispatch_async(dispatch_get_main_queue(), ^{ finish(nil); });
        return cancel;
    }

    dispatch_data_t request=dispatch_data_create(line,n,dispatch_get_main_queue(),DISPATCH_DATA_DESTRUCTOR_DEFAULT);
    timeout=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_main_queue());
    dispatch_source_set_timer(timeout,dispatch_time(DISPATCH_TIME_NOW,8*NSEC_PER_SEC),DISPATCH_TIME_FOREVER,0);
    dispatch_source_set_event_handler(timeout, ^{ finish(nil); });
    dispatch_resume(timeout);
    __block BOOL requested=NO;
    nw_connection_set_state_changed_handler(connection,^(nw_connection_state_t state,nw_error_t error) {
        if (!connection) return;
        if (error || state==nw_connection_state_failed || state==nw_connection_state_cancelled) {
            finish(nil); return;
        }
        if (state!=nw_connection_state_ready || requested) return;
        if (!SFFleetPeer(connection,route)) { finish(nil); return; }
        requested=YES;
        nw_connection_send(connection,request,NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT,true,^(nw_error_t sendError) {
            if (!connection) return;
            if (sendError) { finish(nil); return; }
            // The listener closes after its single reply. Read through EOF or
            // one excess byte so even fragmented extra fields are rejected.
            nw_connection_receive(connection,SFMediaRolesReplyMax+1,SFMediaRolesReplyMax+1,
                ^(dispatch_data_t data,nw_content_context_t context,bool complete,nw_error_t readError) {
                    if (!connection) return;
                    if (readError || !complete) { finish(nil); return; }
                    NSData *reply=(NSData *)data;
                    int mask=SFTailnetMediaRoles(reply.bytes,reply.length,[route[@"target"] UTF8String]);
                    if (mask<=0) { finish(mask==0 ? @[] : nil); return; }
                    NSString *roles=[NSString stringWithUTF8String:SFMediaRoles(mask)];
                    finish([roles componentsSeparatedByString:@","]);
                });
        });
    });
    nw_connection_start(connection);
    return cancel;
}

// A controller owns its own authorization socket. Every completion also carries
// the initiating attempt: a late EOF, timeout or hardware fault can't stop a
// subsequent join, even if the workspace and paired identity are unchanged.
@interface SFFleetSession : NSObject <SFPhoneSession>
- (instancetype)initWithProfile:(NSDictionary *)profile roles:(unsigned)available;
@end

// AVAudioSession is process-wide, including across iPad scenes.
static __weak SFFleetSession *activeSession;
static BOOL displayAwake;

void SFSetDisplayAwake(BOOL awake) {
    displayAwake=awake;
    UIApplication.sharedApplication.idleTimerDisabled=displayAwake || activeSession!=nil;
}

@implementation SFFleetSession {
    NSDictionary *_profile;
    NSString *_device;
    unsigned _available, _opened;
    SFPhoneState _state;
    void (^_changed)(NSString *failure);
    nw_connection_t _control;
    dispatch_source_t _timeout;
    uint8_t _reply[SFMediaReplyMax];
    size_t _used;
    BOOL _requested;
    uint64_t _generation;
    SFAuxChannel *_channels[SFAuxCamera+1];
    SFAppleMedia *_media;
}

- (instancetype)initWithProfile:(NSDictionary *)profile roles:(unsigned)available {
    if ((self=[super init])) {
        _profile=[profile copy];
        _available=available;
    }
    return self;
}

- (SFPhoneState)state { return _state; }

- (void)end:(uint64_t)attempt failure:(NSString *)failure {
    if (!SFPhoneEnd(&_state,attempt)) return;
    [_media stop];
    _media=nil;
    if (_timeout) dispatch_source_cancel(_timeout);
    _timeout=nil;
    if (_control) nw_connection_force_cancel(_control);
    _control=nil;
    _device=nil;
    for (int role=SFAuxMic; role<=SFAuxCamera; ++role) {
        [_channels[role] cancel];
        _channels[role]=nil;
    }
    activeSession=nil;
    SFSetDisplayAwake(displayAwake);
    void (^changed)(NSString *)=_changed;
    _changed=nil;
    changed(failure);
}

- (void)leave { [self end:_state.attempt failure:nil]; }

- (void)lost:(uint64_t)attempt {
    [self end:attempt failure:@"Connection or access lost. Check the host and join again."];
}

- (void)toggleMute {
    if (!SFPhoneMute(&_state,!_state.micMuted)) return;
    // Opus lookahead must not leak pre-mute samples into silence.
    if ([_media setMicMuted:_state.micMuted] && [_channels[SFAuxMic] resetMicCodec]) _changed(nil);
    else [self lost:_state.attempt];
}

- (void)play:(NSData *)pcm localNS:(uint64_t)ns attempt:(uint64_t)attempt {
    if (!SFPhoneAllows(&_state,attempt,SFPhoneSpeaker,pcm.length)) return;
    // The playback ring drops a full or late packet; never queue a retry.
    [_media playPCM16:pcm timestampNS:ns workspaceID:_profile[@"workspace"]
             deviceID:_device generation:_generation];
}

- (void)opened:(unsigned)bit attempt:(uint64_t)attempt {
    if (_state.attempt!=attempt || _state.phase!=SFPhoneJoining) return;
    _opened|=bit;
    if (!SFPhoneGrant(&_state,attempt,_opened)) return;
    _changed(nil);
    __weak SFFleetSession *weak=self;
    // Generations may restart when the host restarts. Each engine belongs
    // to exactly one authenticated attempt and never accepts a second grant.
    _media=[SFAppleMedia new];
    SFAuxChannel *camera=_channels[SFAuxCamera];
    BOOL started=[_media startWithWorkspaceID:_profile[@"workspace"] deviceID:_device
        generation:_generation roles:_opened cameraFormat:camera.cameraFormat demanded:camera.cameraDemanded
        send:^BOOL(NSString *workspace, NSString *device, uint64_t generation,
                   NSString *role, uint64_t ns, NSData *data) {
            SFFleetSession *s=weak;
            if (!s || s->_state.attempt!=attempt || s->_state.phase!=SFPhoneLive ||
                s->_generation!=generation || ![workspace isEqual:s->_profile[@"workspace"]] ||
                ![device isEqual:s->_device]) return NO;
            if ([role isEqual:@"camera"] && (s->_state.roles & SFPhoneCamera))
                return [s->_channels[SFAuxCamera] send:data timestampUS:ns/1000];
            if (![role isEqual:@"mic"] || !(s->_state.roles & SFPhoneMic)) return NO;
            // The engine replaces muted or pre-mute samples with silence.
            return [s->_channels[SFAuxMic] send:data timestampUS:ns/1000];
        } ready:^{
            SFFleetSession *s=weak;
            if (!s || !SFPhoneReady(&s->_state,attempt)) return;
            dispatch_source_cancel(s->_timeout);
            s->_timeout=nil;
            s->_changed(nil);
        } stopped:^(NSError *error) {
            [weak end:attempt failure:@"Sharing stopped. Check built-in devices and permissions, then join again."];
        }];
    if (!started) [self end:attempt failure:@"Could not start sharing. Check permissions and reconnect."];
}

- (void)openChannels:(uint64_t)attempt {
    __weak SFFleetSession *weak=self;
    // Any control byte, clean EOF or transport error revokes the whole grant.
    nw_connection_receive(_control,1,1,^(dispatch_data_t data, nw_content_context_t context, bool complete, nw_error_t error) {
        [weak lost:attempt];
    });
    dispatch_source_set_timer(_timeout,dispatch_time(DISPATCH_TIME_NOW,8*NSEC_PER_SEC),DISPATCH_TIME_FOREVER,0);
    for (int role=SFAuxMic; role<=SFAuxCamera; ++role) {
        unsigned bit=1u<<(role-1);
        if (!(_state.roles & bit)) continue;
        _channels[role]=[[SFAuxChannel alloc] initWithProfile:_profile generation:_generation role:role
            ready:^{ [weak opened:bit attempt:attempt]; }
            receive:^(uint64_t ns, NSData *pcm) { [weak play:pcm localNS:ns attempt:attempt]; }
            demand:^(BOOL demanded) {
                SFFleetSession *s=weak;
                if (s && s->_state.attempt==attempt) [s->_media setCameraDemanded:demanded];
            }
            closed:^{ [weak lost:attempt]; }];
        if (!_channels[role]) { [self lost:attempt]; return; }
    }
}

- (void)readGrant:(uint64_t)attempt {
    __weak SFFleetSession *weak=self;
    nw_connection_receive(_control,1,(uint32_t)(sizeof _reply-_used),
        ^(dispatch_data_t data, nw_content_context_t context, bool complete, nw_error_t error) {
            SFFleetSession *s=weak;
            if (!s || s->_state.attempt!=attempt || s->_state.phase!=SFPhoneJoining) return;
            if (error || !data || !dispatch_data_get_size(data)) { [s lost:attempt]; return; }
            NSData *part=(NSData *)data;
            memcpy(s->_reply+s->_used,part.bytes,part.length);
            s->_used+=part.length;
            if (!complete && !memchr(s->_reply,'\n',s->_used) && s->_used<sizeof s->_reply) {
                [s readGrant:attempt];
                return;
            }
            s->_generation=SFMediaGrant(s->_reply,s->_used);
            if (!s->_generation || complete) {
                [s end:attempt failure:@"Access denied. Check the selected devices and host permissions."];
                return;
            }
            [s openChannels:attempt];
        });
}

// The ID is a local media fence, not a credential. Ask afresh on every join;
// the server identifies the peer independently on MEDIA1 and every AUX1.
- (void)startControl:(uint64_t)attempt mediaRequest:(dispatch_data_t)media {
    BOOL identify=!_device;
    dispatch_data_t request=media;
    if (identify) {
        char line[256];
        size_t n=SFTailnetMediaID(line,sizeof line,[_profile[@"workspace"] UTF8String],[_profile[@"target"] UTF8String]);
        if (!n) { [self lost:attempt]; return; }
        request=dispatch_data_create(line,n,dispatch_get_main_queue(),DISPATCH_DATA_DESTRUCTOR_DEFAULT);
    }
    _requested=NO;
    _control=SFFleetConnection(_profile);
    if (!_control) { [self lost:attempt]; return; }
    __weak SFFleetSession *weak=self;
    __weak nw_connection_t channel=_control;
    nw_connection_set_state_changed_handler(_control,^(nw_connection_state_t state,nw_error_t error) {
        SFFleetSession *s=weak;
        if (!s || s->_state.attempt!=attempt || s->_state.phase==SFPhoneIdle || s->_control!=channel) return;
        if (error || state==nw_connection_state_failed || state==nw_connection_state_cancelled) {
            [s lost:attempt]; return;
        }
        if (state!=nw_connection_state_ready || s->_requested) return;
        if (!SFFleetPeer(s->_control,s->_profile)) { [s lost:attempt]; return; }
        s->_requested=YES;
        nw_connection_send(s->_control,request,NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT,true,^(nw_error_t sendError) {
            SFFleetSession *current=weak;
            if (!current || current->_state.attempt!=attempt || current->_state.phase!=SFPhoneJoining) return;
            if (sendError) { [current lost:attempt]; return; }
            if (!identify) { [current readGrant:attempt]; return; }
            nw_connection_receive(current->_control,SFTailnetIDBytes,SFTailnetIDBytes+1,
                ^(dispatch_data_t data,nw_content_context_t context,bool complete,nw_error_t readError) {
                    SFFleetSession *session=weak;
                    if (!session || session->_state.attempt!=attempt || session->_state.phase!=SFPhoneJoining ||
                        session->_control!=channel) return;
                    NSData *reply=(NSData *)data;
                    if (readError || !SFTailnetIdentity(reply.bytes,reply.length)) {
                        [session end:attempt failure:@"Couldn’t verify this device. Check Tailscale and the workspace."];
                        return;
                    }
                    session->_device=[[NSString alloc] initWithBytes:(const uint8_t *)reply.bytes+3
                                                             length:16 encoding:NSASCIIStringEncoding];
                    nw_connection_cancel(session->_control);
                    [session startControl:attempt mediaRequest:media];
                });
        });
    });
    nw_connection_start(_control);
}

- (void)joinRoles:(unsigned)roles changed:(void (^)(NSString *))changed {
    if (activeSession) { changed(@"Leave the other media session first."); return; }
    NSString *key=_profile[@"key"], *token=_profile[@"token"], *workspace=_profile[@"workspace"];
    BOOL tailnet=SFFleetTailnet(_profile);
    char line[256];
    if (!roles || (roles & ~_available) || (roles & ~SFFleetMediaAllowed(_profile))) {
        changed(@"Check the workspace and the selected devices."); return;
    }
    size_t length=tailnet ? SFTailnetMedia(line,sizeof line,workspace.UTF8String,[_profile[@"target"] UTF8String],roles) :
        SFMediaRequest(line,sizeof line,key.UTF8String,token.UTF8String,workspace.UTF8String,roles);
    if (!length || workspace.length!=strlen(workspace.UTF8String) || (!tailnet && (key.length!=16 || token.length!=64))) {
        changed(@"Check the workspace and the selected devices."); return;
    }
    uint64_t attempt=SFPhoneJoin(&_state,roles);
    if (!attempt) return;
    activeSession=self;
    SFSetDisplayAwake(displayAwake);
    _changed=[changed copy];
    _device=tailnet ? nil : key;
    _opened=0;
    _used=0;
    __weak SFFleetSession *weak=self;
    _timeout=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_main_queue());
    dispatch_source_set_timer(_timeout,dispatch_time(DISPATCH_TIME_NOW,15*NSEC_PER_SEC),DISPATCH_TIME_FOREVER,0);
    dispatch_source_set_event_handler(_timeout,^{ [weak lost:attempt]; });
    dispatch_resume(_timeout);
    _changed(nil);
    [self startControl:attempt mediaRequest:dispatch_data_create(line,length,dispatch_get_main_queue(),DISPATCH_DATA_DESTRUCTOR_DEFAULT)];
}
@end

UIViewController *SFFleetMediaController(NSDictionary *profile) {
    NSArray *roles=profile[@"roles"];
    unsigned available=([roles containsObject:@"mic"] ? SFPhoneMic : 0) |
                       ([roles containsObject:@"speaker"] ? SFPhoneSpeaker : 0) |
                       ([roles containsObject:@"camera"] ? SFPhoneCamera : 0);
    available&=SFFleetMediaAllowed(profile);
    BOOL windows=SFFleetTailnet(profile) && [profile[@"target"] isEqual:@"windows"];
    NSString *destination=[NSString stringWithFormat:@"%@%@ · %@",windows ? @"Windows · " : @"",
                           profile[@"host"],profile[@"workspace"]];
    SFFleetSession *session=[[SFFleetSession alloc] initWithProfile:profile roles:available];
    SFPhoneAudio *controller=[[SFPhoneAudio alloc] initWithDestination:destination availableRoles:available session:session];
    if (SFFleetTailnet(profile) && UIDevice.currentDevice.userInterfaceIdiom==UIUserInterfaceIdiomPhone)
        controller.inputDestination=profile;
    return controller;
}
