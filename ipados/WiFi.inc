#import <Network/Network.h>
#import <Security/Security.h>
#import <CommonCrypto/CommonDigest.h>
#import <netdb.h>

static void sendNW(nw_connection_t conn, NSData *bytes, void (^completion)(nw_error_t)) {
    dispatch_data_t d=dispatch_data_create(bytes.bytes,bytes.length,dispatch_get_global_queue(0,0),^{ (void)bytes; });
    nw_connection_send(conn,d,NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT,true,completion);
}
static void lineNW(nw_connection_t conn, NSString *line) {
    sendNW(conn,[line dataUsingEncoding:NSUTF8StringEncoding],^(nw_error_t error){ if(error) nw_connection_cancel(conn); });
}

@interface WiFi : NSObject <NSNetServiceBrowserDelegate,NSNetServiceDelegate>
@property(nonatomic,copy) void (^changed)(void);
@property(nonatomic,copy) BOOL (^acceptStream)(int);
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSNetService *> *services;
// A computer is announced once per network it shares with this device, a USB cable's included.
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSMutableArray<NSNetService *> *> *sightings;
@property(nonatomic,strong) NSMutableDictionary<NSString *,nw_connection_t> *controls;
@property(nonatomic,strong) NSMutableSet<NSString *> *ready;
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSNumber *> *retryDelays;
@property(nonatomic,strong) NSNetServiceBrowser *browser;
@property(nonatomic,strong) dispatch_source_t pairing;
@property(nonatomic,copy) NSString *message;
#if !TARGET_OS_VISION
@property(nonatomic,strong) NSMutableSet<NSString *> *modeHosts;
@property(nonatomic,copy) NSString *selectedHost;
@property(nonatomic,copy) NSArray<NSDictionary *> *displays;
@property(nonatomic,strong) NSTimer *requestTimer;
@property(nonatomic) BOOL awaitingDisplays;
- (void)clearSelection;
- (void)requestMode:(NSString *)command;
#endif
@end

@implementation WiFi
- (instancetype)init {
    if ((self=[super init])) {
        _services=[NSMutableDictionary new]; _sightings=[NSMutableDictionary new]; _controls=[NSMutableDictionary new]; _ready=[NSMutableSet new]; _retryDelays=[NSMutableDictionary new];
#if !TARGET_OS_VISION
        _modeHosts=[NSMutableSet new];
#endif
    }
    return self;
}
- (NSDictionary *)credentials:(NSString *)name {
    return [[NSUserDefaults standardUserDefaults] dictionaryForKey:@"pairedHosts"][name];
}
- (void)start {
    if (_browser) return;
    _browser=[NSNetServiceBrowser new]; _browser.delegate=self;
    [_browser searchForServicesOfType:@"_sfr-ipad._tcp." inDomain:@"local."];
    int fd=socket(AF_INET,SOCK_STREAM,0),yes=1;
    if(fd<0)return;
    setsockopt(fd,SOL_SOCKET,SO_REUSEADDR,&yes,sizeof yes);
    struct sockaddr_in addr={.sin_len=sizeof(addr),.sin_family=AF_INET,.sin_port=htons(47833),.sin_addr={htonl(INADDR_LOOPBACK)}};
    if(bind(fd,(struct sockaddr *)&addr,sizeof addr)||listen(fd,4)){close(fd);return;}
    fcntl(fd,F_SETFL,O_NONBLOCK);
    self.pairing=dispatch_source_create(DISPATCH_SOURCE_TYPE_READ,fd,0,dispatch_get_main_queue());
    dispatch_source_set_cancel_handler(_pairing,^{close(fd);});
    dispatch_source_set_event_handler(_pairing,^{
        int p=accept(fd,NULL,NULL); if(p<0)return;
        dispatch_async(dispatch_get_global_queue(0,0),^{
            struct timeval timeout={2,0};setsockopt(p,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout);
            setsockopt(p,SOL_SOCKET,SO_NOSIGPIPE,&yes,sizeof yes);
            fcntl(p,F_SETFL,0);
            char buf[2048];size_t n=0;
            while(n<sizeof buf && readAll(p,buf+n,1)){if(buf[n++]=='\n')break;}
            NSDictionary *v=n ? [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:buf length:n] options:0 error:nil]:nil;
            if([v isKindOfClass:NSDictionary.class] && [v[@"host"] isKindOfClass:NSString.class] && [v[@"token"] length]==64 && [v[@"key"] length]==16 && [v[@"pin"] length]==64){
                dispatch_sync(dispatch_get_main_queue(),^{
                    NSUserDefaults *defaults=NSUserDefaults.standardUserDefaults;
                    NSMutableDictionary *all=[[defaults dictionaryForKey:@"pairedHosts"] mutableCopy] ?: [NSMutableDictionary new];
                    all[v[@"host"]]=v; [defaults setObject:all forKey:@"pairedHosts"];
                    [self connectHost:v[@"host"]]; self.changed();
                });
                sendAll(p,"OK\n",3);
            }
            close(p);
        });
    });
    dispatch_resume(_pairing);
}
- (void)stop {
    [_browser stop]; _browser=nil;
#if !TARGET_OS_VISION
    [self clearSelection];
    [_modeHosts removeAllObjects];
#endif
    if(_pairing){dispatch_source_cancel(_pairing);_pairing=nil;}
    for(nw_connection_t c in _controls.allValues) nw_connection_cancel(c);
    [_retryDelays removeAllObjects];[_services removeAllObjects];[_sightings removeAllObjects];[_controls removeAllObjects];[_ready removeAllObjects];
}
- (void)netServiceBrowser:(NSNetServiceBrowser *)b didFindService:(NSNetService *)s moreComing:(BOOL)more {
    if(!_sightings[s.name])_sightings[s.name]=[NSMutableArray new];
    [_sightings[s.name] addObject:s];
    if(!_services[s.name])_services[s.name]=s;
    s.delegate=self;[s resolveWithTimeout:8];self.changed();
}
- (void)netServiceBrowser:(NSNetServiceBrowser *)b didRemoveService:(NSNetService *)s moreComing:(BOOL)more {
    [_sightings[s.name] removeObject:s];
    if(_sightings[s.name].count){
        // Still reachable on another network, so the link to the computer stays up.
        if(_services[s.name]==s){
            _services[s.name]=_sightings[s.name].firstObject;
            for(NSNetService *other in _sightings[s.name])if(other.hostName){_services[s.name]=other;break;}
        }
        return;
    }
    [_sightings removeObjectForKey:s.name];
    [_retryDelays removeObjectForKey:s.name];
    [_services removeObjectForKey:s.name];nw_connection_t c=_controls[s.name];if(c)nw_connection_cancel(c);self.changed();
}
- (void)netServiceDidResolveAddress:(NSNetService *)s { _services[s.name]=s;[self connectHost:s.name]; }
- (void)netServiceBrowser:(NSNetServiceBrowser *)b didNotSearch:(NSDictionary *)error {
    self.message=@"Allow Local Network access in Settings to find computers.";self.changed();
}
- (nw_connection_t)connection:(NSString *)name {
    NSNetService *s=_services[name];NSDictionary *auth=[self credentials:name];
    if(!s || !auth || !s.hostName || s.port<=0)return nil;
    nw_parameters_t params=nw_parameters_create_secure_tcp(^(nw_protocol_options_t tls){
        sec_protocol_options_t options=nw_tls_copy_sec_protocol_options(tls);
        sec_protocol_options_set_verify_block(options,^(sec_protocol_metadata_t metadata,sec_trust_t trust,sec_protocol_verify_complete_t complete){
            SecTrustRef ref=sec_trust_copy_ref(trust);
            NSArray *chain=CFBridgingRelease(SecTrustCopyCertificateChain(ref));CFRelease(ref);
            NSData *cert=chain.count ? CFBridgingRelease(SecCertificateCopyData((__bridge SecCertificateRef)chain.firstObject)):nil;
            unsigned char digest[CC_SHA256_DIGEST_LENGTH];CC_SHA256(cert.bytes,(CC_LONG)cert.length,digest);
            NSMutableString *hex=[NSMutableString new];for(unsigned i=0;i<sizeof digest;i++)[hex appendFormat:@"%02x",digest[i]];
            complete(cert && [hex isEqual:auth[@"pin"]]);
        },dispatch_get_global_queue(0,0));
    },NW_PARAMETERS_DEFAULT_CONFIGURATION);
    // The computer listens on IPv4. Its name is looked up on every network, so a sighting over a
    // USB cable's IPv6-only link still leads to its Wi-Fi address.
    nw_protocol_stack_t stack=nw_parameters_copy_default_protocol_stack(params);
    nw_protocol_options_t internet=nw_protocol_stack_copy_internet_protocol(stack);
    nw_ip_options_set_version(internet,nw_ip_version_4);
    nw_connection_t c=nw_connection_create(nw_endpoint_create_host(s.hostName.UTF8String,[@(s.port).stringValue UTF8String]),params);
    nw_connection_set_queue(c,dispatch_get_main_queue());return c;
}
- (void)connectHost:(NSString *)name {
    if(_controls[name])return;
    nw_connection_t c=[self connection:name];if(!c)return;
    _controls[name]=c;
    nw_connection_set_state_changed_handler(c,^(nw_connection_state_t state,nw_error_t err){
        if(state==nw_connection_state_ready){
            NSDictionary *v=[self credentials:name];lineNW(c,[NSString stringWithFormat:@"CONTROL %@ %@\n",v[@"key"],v[@"token"]]);
            [self readControl:c name:name buffer:[NSMutableData new]];
        } else if(state==nw_connection_state_failed || state==nw_connection_state_cancelled) {
            if(self.controls[name]!=c)return;
            [self.controls removeObjectForKey:name];[self.ready removeObject:name];
#if !TARGET_OS_VISION
            [self.modeHosts removeObject:name];
            if ([self.selectedHost isEqual:name]) {
                [self clearSelection];
                self.message=@"Computer disconnected. Choose it again to retry.";
            }
#endif
            self.changed();
            if (!self.services[name]) return;
            NSInteger delay=MIN(60,MAX(5,self.retryDelays[name].integerValue*2));
            self.retryDelays[name]=@(delay);
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW,delay*NSEC_PER_SEC),dispatch_get_main_queue(),^{
                if (self.services[name]) [self connectHost:name];
            });
        }
    });nw_connection_start(c);
}
#if !TARGET_OS_VISION
- (void)finishRequest:(NSString *)message {
    [_requestTimer invalidate]; _requestTimer=nil;
    _awaitingDisplays=NO;
    _message=message;
}
- (void)clearSelection {
    [self finishRequest:nil];
    _selectedHost=nil; _displays=nil;
}
- (void)requestMode:(NSString *)command {
    if (_requestTimer || !_selectedHost) return;
    nw_connection_t connection=_controls[_selectedHost];
    if (!connection || ![_ready containsObject:_selectedHost]) {
        [self clearSelection];
        self.message=@"Computer disconnected. Choose it again to retry.";
        self.changed();
        return;
    }
    _displays=nil;
    _awaitingDisplays=[command isEqual:@"REQUEST MIRROR"];
    lineNW(connection,[command stringByAppendingString:@"\n"]);
    self.message=[command hasPrefix:@"MIRROR "] ? @"Connecting…" : @"Waiting for approval on the computer…";
    __weak WiFi *weakSelf=self;
    _requestTimer=[NSTimer scheduledTimerWithTimeInterval:65 repeats:NO block:^(NSTimer *timer){
        WiFi *wifi=weakSelf;
        if (wifi.requestTimer!=timer) return;
        [wifi finishRequest:@"No response from the computer. Try again."];
        wifi.changed();
    }];
    self.changed();
}
- (void)receiveDisplays:(NSString *)json {
    if (!_awaitingDisplays) return;
    NSArray *rows=[NSJSONSerialization JSONObjectWithData:[json dataUsingEncoding:NSUTF8StringEncoding] options:0 error:nil];
    BOOL valid=[rows isKindOfClass:NSArray.class] && rows.count>0;
    NSCharacterSet *invalid=[NSCharacterSet characterSetWithCharactersInString:@"0123456789abcdef"].invertedSet;
    if (valid) for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class] || ![row[@"name"] isKindOfClass:NSString.class] ||
            ![row[@"name"] length] || ![row[@"id"] isKindOfClass:NSString.class] ||
            [row[@"id"] length]!=32 || [row[@"id"] rangeOfCharacterFromSet:invalid].location!=NSNotFound) {
            valid=NO; break;
        }
    }
    [self finishRequest:valid ? nil : @"No displays available. Try Mirror display again."];
    _displays=valid ? rows : nil;
}
#endif
- (void)readControl:(nw_connection_t)c name:(NSString *)name buffer:(NSMutableData *)buffer {
    nw_connection_receive(c,1,4096,^(dispatch_data_t data,nw_content_context_t ctx,bool end,nw_error_t err){
        if(self.controls[name]!=c)return;
        if(data)[buffer appendData:(NSData *)data];
        while(buffer.length){
            const uint8_t *p=buffer.bytes,*nl=memchr(p,'\n',buffer.length);if(!nl)break;
            NSUInteger n=nl-p;NSString *line=[[NSString alloc] initWithBytes:p length:n encoding:NSUTF8StringEncoding];
            [buffer replaceBytesInRange:NSMakeRange(0,n+1) withBytes:NULL length:0];
            if(!line || n>16384){nw_connection_cancel(c);return;}
            if([line isEqual:@"READY"]){
                [self.retryDelays removeObjectForKey:name];[self.ready addObject:name];
#if !TARGET_OS_VISION
                if (!self.selectedHost)
#endif
                    self.message=nil;
            }
#if TARGET_OS_VISION
            else if([line isEqual:@"DECLINED"]){self.message=@"Connection request declined.";}
#else
            else if([line isEqual:@"MODES"]){[self.modeHosts addObject:name];}
            else if([self.selectedHost isEqual:name] && [line hasPrefix:@"DISPLAYS "]){
                [self receiveDisplays:[line substringFromIndex:9]];
            } else if([self.selectedHost isEqual:name] && [line isEqual:@"DECLINED"]){
                [self finishRequest:@"Connection request declined."];
            } else if([self.selectedHost isEqual:name] && [line hasPrefix:@"ERROR "]){
                [self finishRequest:[line substringFromIndex:6]];
            }
#endif
            else if([line hasPrefix:@"START "]){[self openData:name ticket:[line substringFromIndex:6]];}
            self.changed();
        }
        if(end||err||buffer.length>16384)nw_connection_cancel(c);else [self readControl:c name:name buffer:buffer];
    });
}
#if TARGET_OS_VISION
- (void)request:(NSString *)name {
    if(![_ready containsObject:name]){self.message=@"Connect by USB once to pair this computer for Wi-Fi.";self.changed();return;}
    lineNW(_controls[name],@"REQUEST\n");self.message=@"Waiting for approval on the computer…";self.changed();
}
#endif
- (void)readData:(nw_connection_t)c fd:(int)fd {
    nw_connection_receive(c,1,128*1024,^(dispatch_data_t data,nw_content_context_t ctx,bool end,nw_error_t err){
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
            NSData *bytes=(NSData *)data;
            if((bytes.length && !sendAll(fd,bytes.bytes,bytes.length)) || end || err) {
                shutdown(fd,SHUT_RDWR); close(fd); nw_connection_cancel(c);
            } else [self readData:c fd:fd];
        });
    });
}
- (void)openData:(NSString *)name ticket:(NSString *)ticket {
    nw_connection_t c=[self connection:name];if(!c)return;
    nw_connection_set_state_changed_handler(c,^(nw_connection_state_t state,nw_error_t err){
        if(state==nw_connection_state_failed){nw_connection_cancel(c);return;}
        if(state!=nw_connection_state_ready)return;
        int pair[2];if(socketpair(AF_UNIX,SOCK_STREAM,0,pair)){nw_connection_cancel(c);return;}
        int yes=1;for(int i=0;i<2;i++)setsockopt(pair[i],SOL_SOCKET,SO_NOSIGPIPE,&yes,sizeof yes);
        if(!self.acceptStream(pair[0])){close(pair[0]);close(pair[1]);nw_connection_cancel(c);return;}
        NSDictionary *v=[self credentials:name];lineNW(c,[NSString stringWithFormat:@"DATA %@ %@ %@\n",v[@"key"],v[@"token"],ticket]);
        int fd=pair[1],rd=dup(fd);[self readData:c fd:rd];
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
            uint8_t buf[4096];ssize_t n;
            while((n=recv(fd,buf,sizeof buf,0))>0){
                sendNW(c,[NSData dataWithBytes:buf length:n],^(nw_error_t error){if(error)nw_connection_cancel(c);});
            }
            // Let what was just written reach the computer before closing.
            close(fd);nw_connection_send(c,NULL,NW_CONNECTION_FINAL_MESSAGE_CONTEXT,true,^(nw_error_t error){nw_connection_cancel(c);});
        });
    });nw_connection_start(c);
}
@end
