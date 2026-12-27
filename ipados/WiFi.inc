#include <arpa/inet.h>
#include <stdbool.h>
#include <string.h>

// Literal IPv4 only: no DNS rebinding, public destinations or loopback.
// RFC1918 plus the shared range used by private mesh networks.
static bool privateIPv4(const char *address) {
    struct in_addr ip;
    if (!address || inet_pton(AF_INET,address,&ip)!=1) return false;
    uint32_t n=ntohl(ip.s_addr);
    return (n>>24)==10 || (n>>20)==0xac1 || (n>>16)==0xc0a8 || (n>>22)==0x191;
}

static bool pairedPin(const unsigned char digest[32],const char *pin) {
    static const char hex[]="0123456789abcdef";
    if (!pin || strlen(pin)!=64) return false;
    for (int i=0;i<32;i++)
        if (hex[digest[i]>>4]!=pin[2*i] || hex[digest[i]&15]!=pin[2*i+1]) return false;
    return true;
}

static inline bool validFleetHex(const char *text,size_t length,size_t required) {
    return text && length==required && strspn(text,"0123456789abcdef")==required;
}

static inline bool validWorkspace(const char *text,size_t length) {
    return text && length && length<=128 &&
        strspn(text,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-")==length;
}

#ifdef __OBJC__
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

static nw_connection_t tlsConnection(NSString *host,NSInteger port,nw_parameters_t params) {
    nw_protocol_stack_t stack=nw_parameters_copy_default_protocol_stack(params);
    if (port==47834) {
        // An authorized media control channel can be completely idle.
        nw_protocol_options_t tcp=nw_protocol_stack_copy_transport_protocol(stack);
        nw_tcp_options_set_enable_keepalive(tcp,true);
        nw_tcp_options_set_keepalive_idle_time(tcp,2);
        nw_tcp_options_set_keepalive_interval(tcp,1);
        nw_tcp_options_set_keepalive_count(tcp,3);
    }
    nw_protocol_options_t internet=nw_protocol_stack_copy_internet_protocol(stack);
    nw_ip_options_set_version(internet,nw_ip_version_4);
    nw_connection_t c=nw_connection_create(nw_endpoint_create_host(host.UTF8String,[@(port).stringValue UTF8String]),params);
    nw_connection_set_queue(c,dispatch_get_main_queue());return c;
}

static nw_connection_t pinnedConnection(NSString *host,NSInteger port,NSString *pin) {
    nw_parameters_t params=nw_parameters_create_secure_tcp(^(nw_protocol_options_t tls){
        sec_protocol_options_t options=nw_tls_copy_sec_protocol_options(tls);
        sec_protocol_options_set_verify_block(options,^(sec_protocol_metadata_t metadata,sec_trust_t trust,sec_protocol_verify_complete_t complete){
            SecTrustRef ref=sec_trust_copy_ref(trust);
            NSArray *chain=CFBridgingRelease(SecTrustCopyCertificateChain(ref));CFRelease(ref);
            NSData *cert=chain.count ? CFBridgingRelease(SecCertificateCopyData((__bridge SecCertificateRef)chain.firstObject)):nil;
            unsigned char digest[CC_SHA256_DIGEST_LENGTH];CC_SHA256(cert.bytes,(CC_LONG)cert.length,digest);
            complete(cert && pairedPin(digest,pin.UTF8String));
        },dispatch_get_global_queue(0,0));
    },NW_PARAMETERS_DEFAULT_CONFIGURATION);
    return tlsConnection(host,port,params);
}

#import "FleetConnection.h"
#if TARGET_OS_VISION
#import "SpatialRoute.h"
#endif

static BOOL fleetAddress(NSString *address) {
    return [address isKindOfClass:NSString.class] && privateIPv4(address.UTF8String) &&
        address.length==strlen(address.UTF8String);
}

nw_connection_t SFFleetConnection(NSDictionary *profile) {
    if (SFFleetTailnet(profile)) {
        NSString *host=profile[@"host"];
        if (!SFFleetHost(host) || !SFFleetWorkspace(profile[@"workspace"]) ||
            profile[@"pin"] || profile[@"token"] || profile[@"key"]) return nil;
        nw_parameters_t params=nw_parameters_create_secure_tcp(^(nw_protocol_options_t tls){
            // Retain Network.framework's system trust and hostname evaluation.
            sec_protocol_options_set_tls_server_name(nw_tls_copy_sec_protocol_options(tls),host.UTF8String);
        },NW_PARAMETERS_DEFAULT_CONFIGURATION);
        return tlsConnection(host,47834,params);
    }
    NSString *pin=profile[@"pin"];
    if (!fleetAddress(profile[@"address"]) || ![pin isKindOfClass:NSString.class] ||
        !validFleetHex(pin.UTF8String,pin.length,64)) return nil;
    return pinnedConnection(profile[@"address"],47834,pin);
}

static unsigned fleetInput(NSDictionary *profile) {
    NSArray *roles=profile[@"roles"];
    return ([roles containsObject:@"keyboard"] ? SFKeyboard : 0) |
           ([roles containsObject:@"mouse"] ? SFMouse : 0) |
           ([roles containsObject:@"trackpad"] ? SFTrackpad : 0);
}

static void tailnetDisplay(nw_connection_t c, NSDictionary *profile, NSString *ticket) {
    char line[256];
#if TARGET_OS_VISION
    size_t n=SFSpatialDisplay(line,sizeof line,[profile[@"workspace"] UTF8String],
                              fleetInput(profile),ticket.UTF8String);
#else
    size_t n=SFTailnetDisplay(line,sizeof line,[profile[@"workspace"] UTF8String],
                               [profile[@"target"] UTF8String],fleetInput(profile),ticket.UTF8String);
#endif
    if (!n || !SFFleetPeer(c,profile)) { nw_connection_cancel(c); return; }
    sendNW(c,[NSData dataWithBytes:line length:n],^(nw_error_t error){ if(error) nw_connection_cancel(c); });
}

@interface WiFi : NSObject <NSNetServiceBrowserDelegate,NSNetServiceDelegate>
@property(nonatomic,copy) void (^changed)(void);
@property(nonatomic,copy) BOOL (^acceptStream)(int,NSString *);
// Picker consumes only count/allKeys. A saved route takes precedence for that
// pairing until explicitly cleared, never silently retrying a denied route as LAN.
@property(nonatomic,readonly) NSDictionary *services;
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSNetService *> *discovered;
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSString *> *routes;
@property(nonatomic,strong) NSMutableDictionary<NSString *,nw_connection_t> *streams;
@property(nonatomic,strong) NSMutableSet<NSString *> *proved;
// Main queue. Pass nil to remove. Settings must retain the pairing identity
// displayed when editing began, not look it up again by computer name.
- (BOOL)setPrivateEndpoint:(NSString *)address forHost:(NSString *)name deviceID:(NSString *)key pin:(NSString *)pin;
- (NSString *)privateEndpointForHost:(NSString *)name;
// A computer is announced once per network it shares with this device, a USB cable's included.
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSMutableArray<NSNetService *> *> *sightings;
@property(nonatomic,strong) NSMutableDictionary<NSString *,nw_connection_t> *controls;
@property(nonatomic,strong) NSMutableSet<NSString *> *ready;
@property(nonatomic,strong) NSMutableDictionary<NSString *,NSNumber *> *retryDelays;
@property(nonatomic,strong) NSNetServiceBrowser *browser;
@property(nonatomic,strong) dispatch_source_t pairing;
@property(nonatomic,copy) NSString *message;
// A fleet choice has its own WiFi instance. Never resolve it via Bonjour,
// advertise it, or allow a same-named local pairing to replace its credentials.
@property(nonatomic,copy) NSDictionary *fleet;
- (void)retryFleet;
- (void)failFleet:(NSString *)message;
@property(nonatomic,strong) NSMutableSet<NSString *> *modeHosts;
@property(nonatomic,copy) NSString *selectedHost;
@property(nonatomic,copy) NSArray<NSDictionary *> *displays;
@property(nonatomic,strong) NSTimer *requestTimer;
@property(nonatomic) BOOL awaitingDisplays;
- (void)clearSelection;
- (void)requestMode:(NSString *)command;
@end

@implementation WiFi
- (instancetype)init {
    if ((self=[super init])) {
        _discovered=[NSMutableDictionary new]; _sightings=[NSMutableDictionary new]; _controls=[NSMutableDictionary new]; _ready=[NSMutableSet new]; _retryDelays=[NSMutableDictionary new];
        _routes=[NSMutableDictionary new]; _streams=[NSMutableDictionary new]; _proved=[NSMutableSet new];
#if !TARGET_OS_VISION
        _modeHosts=[NSMutableSet new];
#endif
    }
    return self;
}
- (NSDictionary *)credentials:(NSString *)name {
    if (_fleet) return _fleet;
    return [[NSUserDefaults standardUserDefaults] dictionaryForKey:@"pairedHosts"][name];
}
- (NSDictionary *)services {
    if (!_routes.count) return _discovered;
    NSMutableDictionary *all=[_discovered mutableCopy];
    [all addEntriesFromDictionary:_routes];
    return all;
}
- (NSString *)privateEndpointForHost:(NSString *)name {
    NSDictionary *v=[self credentials:name];
    if (!v) return nil;
    NSString *identity=[v[@"pin"] stringByAppendingString:v[@"key"]];
    NSString *address=[NSUserDefaults.standardUserDefaults dictionaryForKey:@"privateEndpoints"][identity];
    return privateIPv4(address.UTF8String) ? address : nil;
}
- (void)reloadRoute:(NSString *)name {
    NSString *address=[self privateEndpointForHost:name];
    if (address) _routes[name]=address; else [_routes removeObjectForKey:name];
    [_ready removeObject:name]; [_proved removeObject:name];
    if (_streams[name]) { nw_connection_cancel(_streams[name]); [_streams removeObjectForKey:name]; }
    if (_controls[name]) { nw_connection_cancel(_controls[name]); [_controls removeObjectForKey:name]; }
#if !TARGET_OS_VISION
    [_modeHosts removeObject:name];
    if ([_selectedHost isEqual:name]) [self clearSelection];
#endif
    [_retryDelays removeObjectForKey:name];
    [self connectHost:name];
    self.changed();
}
- (BOOL)setPrivateEndpoint:(NSString *)address forHost:(NSString *)name deviceID:(NSString *)key pin:(NSString *)pin {
    NSDictionary *v=[self credentials:name];
    if (![v[@"key"] isEqual:key] || ![v[@"pin"] isEqual:pin]) return NO;
    if (address && (!privateIPv4(address.UTF8String) || address.length!=strlen(address.UTF8String))) return NO;
    NSString *identity=[pin stringByAppendingString:key];
    NSUserDefaults *defaults=NSUserDefaults.standardUserDefaults;
    NSMutableDictionary *saved=[[defaults dictionaryForKey:@"privateEndpoints"] mutableCopy] ?: [NSMutableDictionary new];
    if (address) saved[identity]=address;
    else [saved removeObjectForKey:identity];
    [defaults setObject:saved forKey:@"privateEndpoints"];
    if (_browser) [self reloadRoute:name];
    return YES;
}
- (void)start {
    if (_browser) return;
    _browser=[NSNetServiceBrowser new]; _browser.delegate=self;
    [_browser searchForServicesOfType:@"_sfr-ipad._tcp." inDomain:@"local."];
    for (NSString *name in [NSUserDefaults.standardUserDefaults dictionaryForKey:@"pairedHosts"]) {
        NSString *address=[self privateEndpointForHost:name];
        if (address) { _routes[name]=address; [self connectHost:name]; }
    }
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
                    if (![all[v[@"host"]] isEqual:v]) {
                        all[v[@"host"]]=v; [defaults setObject:all forKey:@"pairedHosts"];
                        [self reloadRoute:v[@"host"]];
                    }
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
    [self clearSelection];
    [_modeHosts removeAllObjects];
    if(_pairing){dispatch_source_cancel(_pairing);_pairing=nil;}
    for(nw_connection_t c in _controls.allValues) nw_connection_cancel(c);
    for(nw_connection_t c in _streams.allValues) nw_connection_cancel(c);
    [_streams removeAllObjects]; [_proved removeAllObjects]; [_routes removeAllObjects];
    [_retryDelays removeAllObjects];[_discovered removeAllObjects];[_sightings removeAllObjects];[_controls removeAllObjects];[_ready removeAllObjects];
}
- (void)netServiceBrowser:(NSNetServiceBrowser *)b didFindService:(NSNetService *)s moreComing:(BOOL)more {
    if(!_sightings[s.name])_sightings[s.name]=[NSMutableArray new];
    [_sightings[s.name] addObject:s];
    if(!_discovered[s.name])_discovered[s.name]=s;
    s.delegate=self;[s resolveWithTimeout:8];self.changed();
}
- (void)netServiceBrowser:(NSNetServiceBrowser *)b didRemoveService:(NSNetService *)s moreComing:(BOOL)more {
    [_sightings[s.name] removeObject:s];
    if(_sightings[s.name].count){
        // Still reachable on another network, so the link to the computer stays up.
        if(_discovered[s.name]==s){
            _discovered[s.name]=_sightings[s.name].firstObject;
            for(NSNetService *other in _sightings[s.name])if(other.hostName){_discovered[s.name]=other;break;}
        }
        return;
    }
    [_sightings removeObjectForKey:s.name];
    [_discovered removeObjectForKey:s.name];
    if (_routes[s.name]) return;
    [_retryDelays removeObjectForKey:s.name];
    nw_connection_t c=_controls[s.name];if(c)nw_connection_cancel(c);self.changed();
}
- (void)netServiceDidResolveAddress:(NSNetService *)s { _discovered[s.name]=s;[self connectHost:s.name]; }
- (void)netServiceBrowser:(NSNetServiceBrowser *)b didNotSearch:(NSDictionary *)error {
    self.message=@"Allow Local Network access in Settings to find computers.";self.changed();
}
- (nw_connection_t)connection:(NSString *)name {
    if (_fleet) return SFFleetConnection(_fleet);
    NSNetService *s=_discovered[name];NSDictionary *auth=[self credentials:name];
    NSString *host=_routes[name] ?: s.hostName;
    NSInteger port=_routes[name] ? 47834 : s.port;
    if(!auth || !host || port<=0)return nil;
    return pinnedConnection(host,port,auth[@"pin"]);
}
- (void)retryFleet {
    [self stop];
    self.selectedHost=_fleet[@"host"];
    _routes[_selectedHost]=_fleet[@"address"];
    self.message=SFFleetTailnet(_fleet) ? @"Checking the Tailscale connection…" : @"Checking the private connection…";
    [self connectHost:_selectedHost];
    self.changed();
}
- (void)failFleet:(NSString *)message {
    [self stop]; // Cancel both channels and discard the proof and pending request.
    self.message=message;
    self.changed();
}
- (void)connectHost:(NSString *)name {
    if(_controls[name])return;
    NSDictionary *v=[self credentials:name];
    NSString *suffix=_routes[name] ? @" PRIVATE" : @"";
    if (_fleet) {
        if (!SFFleetTailnet(_fleet)) suffix=[NSString stringWithFormat:@" PRIVATE %@ %@",v[@"workspace"],v[@"target"]];
    } else if (!_browser) return;
    nw_connection_t c=[self connection:name];if(!c)return;
    _controls[name]=c;
    if (_routes[name]) dispatch_after(dispatch_time(DISPATCH_TIME_NOW,20*NSEC_PER_SEC),dispatch_get_main_queue(),^{
        if(self.controls[name]==c && ![self.ready containsObject:name])nw_connection_cancel(c);
    });
    nw_connection_set_state_changed_handler(c,^(nw_connection_state_t state,nw_error_t err){
        if(state==nw_connection_state_ready){
            if(self.controls[name]!=c)return;
            if (SFFleetTailnet(self.fleet)) tailnetDisplay(c,v,nil);
            else
                lineNW(c,[NSString stringWithFormat:@"CONTROL %@ %@%@\n",v[@"key"],v[@"token"],suffix]);
            [self readControl:c name:name buffer:[NSMutableData new]];
        } else if(state==nw_connection_state_failed || state==nw_connection_state_cancelled) {
            if(self.controls[name]!=c)return;
            if (self.fleet) {
                [self failFleet:SFFleetTailnet(self.fleet) ?
                    @"Couldn’t verify the host. Check Tailscale, the full host name and workspace, then retry." :
                    @"Couldn’t verify the private connection. Check the network and pairing, then retry."];
                return;
            }
            [self.controls removeObjectForKey:name];[self.ready removeObject:name];
            [self.proved removeObject:name];
            if(self.streams[name])nw_connection_cancel(self.streams[name]);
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
    if (_fleet && (![command isEqual:@"REQUEST"] || !connection || ![_ready containsObject:_selectedHost] ||
                   ![_proved containsObject:_selectedHost] || _streams[_selectedHost])) return;
    if (!connection || ![_ready containsObject:_selectedHost]) {
        [self clearSelection];
        self.message=@"Computer disconnected. Choose it again to retry.";
        self.changed();
        return;
    }
    _displays=nil;
    _awaitingDisplays=[command isEqual:@"REQUEST MIRROR"];
    lineNW(connection,[command stringByAppendingString:@"\n"]);
    self.message=_fleet || [command hasPrefix:@"MIRROR "] ? @"Connecting…" : @"Waiting for approval on the computer…";
    __weak WiFi *weakSelf=self;
    _requestTimer=[NSTimer scheduledTimerWithTimeInterval:65 repeats:NO block:^(NSTimer *timer){
        WiFi *wifi=weakSelf;
        if (wifi.requestTimer!=timer) return;
        if (wifi.fleet) { [wifi failFleet:@"No response from the workspace. Retry the connection."]; return; }
        [wifi finishRequest:@"No response from the computer. Try again."];
        wifi.changed();
    }];
    self.changed();
}
- (void)fleetLine:(NSString *)line name:(NSString *)name {
    if ([line isEqual:@"DENIED"] || [line isEqual:@"DECLINED"]) {
        [self failFleet:@"Access denied. Check the workspace and display permissions on the host."];
        return;
    } else if ([line hasPrefix:@"ERROR "]) {
        [self failFleet:@"The host couldn’t start this display. Check the workspace and retry."];
        return;
    } else if ([line isEqual:@"READY"] && [_proved containsObject:name] && ![_ready containsObject:name]) {
        [_ready addObject:name]; self.message=@"Private connection verified.";
    } else {
        BOOL probe=[line hasPrefix:@"PROBE "] && ![_proved containsObject:name];
        BOOL start=[line hasPrefix:@"START "] && _requestTimer && [_ready containsObject:name] &&
            [_proved containsObject:name] && [_selectedHost isEqual:name];
        NSString *ticket=(probe || start) ? [line substringFromIndex:6] : nil;
        if (_streams[name] || !validFleetHex(ticket.UTF8String,ticket.length,32)) {
            [self failFleet:@"Unexpected host response. Check the selected workspace and retry."];
            return;
        }
        [self openData:name ticket:ticket probe:probe];
    }
    self.changed();
}
#if !TARGET_OS_VISION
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
            if (self.fleet) {
                [self fleetLine:line name:name];
                if (self.controls[name]!=c) return;
                continue;
            }
            if([line isEqual:@"DENIED"]){
                self.message=@"Private network access denied. Check permissions on the computer.";
                self.changed();nw_connection_cancel(c);return;
            }
            if([line hasPrefix:@"PROBE "] && self.routes[name]){
                [self openData:name ticket:[line substringFromIndex:6] probe:YES];
            } else if([line isEqual:@"READY"]){
                if(self.routes[name] && ![self.proved containsObject:name]){nw_connection_cancel(c);return;}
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
            else if([line hasPrefix:@"START "] && [self.ready containsObject:name]){
                [self openData:name ticket:[line substringFromIndex:6] probe:NO];
            }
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
- (void)openData:(NSString *)name ticket:(NSString *)ticket probe:(BOOL)probe {
    nw_connection_t control=_controls[name];
    if(!control || _streams[name])return;
    nw_connection_t c=[self connection:name];if(!c)return;
    _streams[name]=c;
    NSDictionary *v=[self credentials:name];
    BOOL routed=_routes[name]!=nil;
    __block BOOL acknowledged=NO;
    if(routed)dispatch_after(dispatch_time(DISPATCH_TIME_NOW,12*NSEC_PER_SEC),dispatch_get_main_queue(),^{
        if(!acknowledged && self.streams[name]==c)nw_connection_cancel(c);
    });
    nw_connection_set_state_changed_handler(c,^(nw_connection_state_t state,nw_error_t err){
        if(state==nw_connection_state_failed || state==nw_connection_state_cancelled){
            if (self.fleet && !acknowledged && self.streams[name]==c) {
                [self failFleet:@"Couldn’t verify the display connection. Check the private network and retry."];
                return;
            }
            if(self.streams[name]==c)[self.streams removeObjectForKey:name];
            if(state==nw_connection_state_failed)nw_connection_cancel(c);
            return;
        }
        if(state!=nw_connection_state_ready)return;
        if(self.controls[name]!=control || self.streams[name]!=c){nw_connection_cancel(c);return;}
        if (SFFleetTailnet(self.fleet)) tailnetDisplay(c,v,ticket);
        else
            lineNW(c,[NSString stringWithFormat:@"DATA %@ %@ %@%@\n",v[@"key"],v[@"token"],ticket,routed ? @" PRIVATE" : @""]);
        if(!routed){[self bridgeData:c ticket:nil];return;}
        // Consume only the fixed-size handshake; leave any coalesced display bytes queued.
        uint32_t length=probe ? 39 : 3;
        nw_connection_receive(c,length,length,^(dispatch_data_t data,nw_content_context_t ctx,bool end,nw_error_t error){
            NSData *bytes=(NSData *)data;
            if(error || bytes.length!=length || self.controls[name]!=control || self.streams[name]!=c){
                nw_connection_cancel(c);return;
            }
            if(probe){
                NSString *proof=[[NSString alloc] initWithData:bytes encoding:NSASCIIStringEncoding];
                if([proof hasPrefix:@"PROOF "] && [proof hasSuffix:@"\n"] &&
                   [proof rangeOfCharacterFromSet:[NSCharacterSet characterSetWithCharactersInString:@"0123456789abcdef"].invertedSet
                                          options:0 range:NSMakeRange(6,32)].location==NSNotFound){
                    [self.proved addObject:name];lineNW(control,proof);
                    acknowledged=YES;
                }
                if (acknowledged) [self.streams removeObjectForKey:name];
                nw_connection_cancel(c);
            } else if(!end && !memcmp(bytes.bytes,"OK\n",3)){
                acknowledged=YES;
                [self bridgeData:c ticket:SFFleetTailnet(self.fleet) ? ticket : nil];
            } else nw_connection_cancel(c);
        });
    });nw_connection_start(c);
}
- (void)bridgeData:(nw_connection_t)c ticket:(NSString *)ticket {
        int pair[2];if(socketpair(AF_UNIX,SOCK_STREAM,0,pair)){nw_connection_cancel(c);return;}
        int yes=1;for(int i=0;i<2;i++)setsockopt(pair[i],SOL_SOCKET,SO_NOSIGPIPE,&yes,sizeof yes);
        if(!self.acceptStream(pair[0],ticket)){close(pair[0]);close(pair[1]);nw_connection_cancel(c);return;}
        int fd=pair[1],rd=dup(fd);[self readData:c fd:rd];
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
            uint8_t buf[4096];ssize_t n;
            while((n=recv(fd,buf,sizeof buf,0))>0){
                sendNW(c,[NSData dataWithBytes:buf length:n],^(nw_error_t error){if(error)nw_connection_cancel(c);});
            }
            // Let what was just written reach the computer before closing.
            close(fd);nw_connection_send(c,NULL,NW_CONNECTION_FINAL_MESSAGE_CONTEXT,true,^(nw_error_t error){nw_connection_cancel(c);});
        });
}
@end
#endif
