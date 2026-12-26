#import "PhoneInputWire.h"
#import "PhoneInputPackets.h"
#import "FleetConnection.h"
#include <time.h>

@implementation SFInputScreen
- (instancetype)initWithRow:(const uint8_t *)row {
    if ((self=[super init])) {
        _device=[[NSString alloc] initWithBytes:row+SFPhoneInputDevice length:16 encoding:NSASCIIStringEncoding];
        _attachment=[[NSString alloc] initWithBytes:row+SFPhoneInputAttachment length:32 encoding:NSASCIIStringEncoding];
        _head=row[57]=='-' ? -1 : row[57]-'0';
    }
    return self;
}
@end

@implementation SFPhoneInputWire {
    NSDictionary *_destination;
    BOOL _keyboard, _windows, _searched, _cancelled, _requested, _active;
    nw_connection_t _connection;
    dispatch_source_t _timer;
    uint64_t _attempt, _deadline, _nextBeat;
    unsigned _pending, _outstanding;
    uint8_t _line[SFPhoneInputRowBytes];
    size_t _used;
    NSMutableArray<SFInputScreen *> *_found;
    NSMutableSet<NSString *> *_devices, *_attachments;
    unsigned _heads;
    NSArray<SFInputScreen *> *_choices;
    void (^_discovery)(NSArray<SFInputScreen *> *);
    dispatch_block_t _ready, _ended;
}

- (instancetype)initWithDestination:(NSDictionary *)destination keyboard:(BOOL)keyboard {
    if ((self=[super init])) {
        _keyboard=keyboard;
        if (![destination isKindOfClass:NSDictionary.class] || destination.count!=5 ||
            !SFFleetTailnet(destination)) return self;
        NSString *host=destination[@"host"], *workspace=destination[@"workspace"], *target=destination[@"target"];
        _windows=[target isEqual:@"windows"];
        if ([host isKindOfClass:NSString.class] && [host isEqual:destination[@"address"]] && SFFleetHost(host) &&
            [workspace isKindOfClass:NSString.class] && SFFleetWorkspace(workspace) &&
            (_windows || [target isEqual:@"linux"])) {
            // Snapshot only the destination. A mutable profile cannot change the route after discovery.
            host=[host copy];
            _destination=@{@"tailnet":@YES, @"host":host, @"address":host,
                           @"workspace":[workspace copy], @"target":[target copy]};
        }
    }
    return self;
}

- (void)dealloc {
    if (_timer) dispatch_source_cancel(_timer);
    if (_connection) nw_connection_force_cancel(_connection);
}

// Invalidate every pending callback before closing. Discovery completion may
// immediately start the second connection, even before the first reports EOF.
- (void)closeTransport {
    ++_attempt;
    if (_timer) dispatch_source_cancel(_timer);
    if (_connection) nw_connection_force_cancel(_connection);
    _timer=nil;
    _connection=nil;
    _active=_requested=NO;
    _discovery=nil;
    _ready=_ended=nil;
    _found=nil;
    _devices=_attachments=nil;
    _choices=nil;
}

- (void)cancel {
    _cancelled=YES;
    [self closeTransport];
}

- (void)failed {
    void (^discovery)(NSArray<SFInputScreen *> *)=_discovery;
    dispatch_block_t ended=_ended;
    [self closeTransport];
    if (discovery) discovery(nil);
    if (ended) ended();
}

- (void)writeBytes:(const void *)bytes length:(size_t)length event:(BOOL)event {
    // Network.framework takes a snapshot; count outstanding writes, not just queued UI events.
    dispatch_data_t data=dispatch_data_create(bytes,length,dispatch_get_main_queue(),DISPATCH_DATA_DESTRUCTOR_DEFAULT);
    uint64_t attempt=_attempt;
    __weak SFPhoneInputWire *weak=self;
    if (event) ++_pending;
    nw_connection_send(_connection,data,NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT,true,^(nw_error_t error) {
        SFPhoneInputWire *s=weak;
        if (!s || s->_attempt!=attempt) return;
        if (error) { [s failed]; return; }
        if (event) --s->_pending;
    });
}

- (BOOL)send:(NSData *)record {
    if (!_active || !SFPhoneInputAccepts(record.bytes,record.length,_keyboard)) return NO;
    if (_pending>=SFPhoneInputBacklog || clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW)>=_deadline) {
        // Never drop just the release of a held key or drag.
        [self failed];
        return NO;
    }
    [self writeBytes:record.bytes length:record.length event:YES];
    return YES;
}

// One timer covers the entire handshake, then both heartbeat and ack deadlines.
// Neither user activity nor an outbound write renews the lease.
- (void)tick:(uint64_t)now {
    if (now>=_deadline) { [self failed]; return; }
    uint64_t due=_deadline;
    if (_active) {
        if (now>=_nextBeat) {
            static const uint8_t heartbeat[SFPhoneInputRecordBytes]={255};
            _nextBeat=now+NSEC_PER_SEC;
            ++_outstanding;
            [self writeBytes:heartbeat length:sizeof heartbeat event:NO];
        }
        due=MIN(_deadline,_nextBeat);
    }
    dispatch_source_set_timer(_timer,dispatch_time(DISPATCH_TIME_NOW,due-now),DISPATCH_TIME_FOREVER,0);
}

- (BOOL)addScreen:(size_t)length {
    if (_found.count>=SFPhoneInputMaxScreens || !SFPhoneInputRow(_line,length,_windows)) return NO;
    SFInputScreen *screen=[[SFInputScreen alloc] initWithRow:_line];
    unsigned head=_windows ? 1u<<screen.head : 0;
    if ((_heads & head) || [_devices containsObject:screen.device] || [_attachments containsObject:screen.attachment])
        return NO;
    _heads|=head;
    [_devices addObject:screen.device];
    [_attachments addObject:screen.attachment];
    [_found addObject:screen];
    return YES;
}

- (void)received:(NSData *)reply complete:(BOOL)complete {
    const uint8_t *p=reply.bytes;
    size_t count=reply.length;
    uint64_t now=clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
    if (!count || now>=_deadline) { [self failed]; return; }
    if (_active) {
        if (complete || count>_outstanding) { [self failed]; return; }
        for (size_t i=0;i<count;i++) if (p[i]!=6) { [self failed]; return; }
        _outstanding-=count;
        _deadline=now+3*NSEC_PER_SEC;
    } else {
        for (size_t i=0;i<count;i++) {
            if (_used==sizeof _line) { [self failed]; return; }
            _line[_used++]=p[i];
            if (p[i]!='\n') continue;
            size_t length=_used;
            _used=0;
            if (_discovery) {
                if (length==4 && !memcmp(_line,"END\n",4)) {
                    if (i+1!=count) { [self failed]; return; }
                    void (^completion)(NSArray<SFInputScreen *> *)=_discovery;
                    NSArray *screens=[_found copy];
                    [self closeTransport];
                    _choices=screens;
                    completion(screens);
                    return;
                }
                if (![self addScreen:length]) { [self failed]; return; }
            } else {
                if (complete || i+1!=count || !SFPhoneInputGrant(_line,length,_windows)) { [self failed]; return; }
                _active=YES;
                _deadline=now+3*NSEC_PER_SEC;
                [self tick:now]; // First heartbeat precedes any records from ready().
                [self readReply];
                dispatch_block_t ready=_ready;
                _ready=nil;
                ready();
                return;
            }
        }
        if (complete) { [self failed]; return; }
    }
    [self readReply];
}

- (void)readReply {
    __weak SFPhoneInputWire *weak=self;
    uint64_t attempt=_attempt;
    nw_connection_receive(_connection,1,4096,^(dispatch_data_t data,nw_content_context_t context,bool complete,nw_error_t error) {
        SFPhoneInputWire *s=weak;
        if (!s || s->_attempt!=attempt) return;
        if (error) { [s failed]; return; }
        [s received:(NSData *)data complete:complete];
    });
}

- (void)start:(NSString *)line {
    __weak SFPhoneInputWire *weak=self;
    uint64_t attempt=_attempt;
    if (_destination) _connection=SFFleetConnection(_destination);
    if (!_connection) {
        dispatch_async(dispatch_get_main_queue(), ^{
            SFPhoneInputWire *s=weak;
            if (s && s->_attempt==attempt) [s failed];
        });
        return;
    }
    uint64_t now=clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
    _deadline=now+8*NSEC_PER_SEC;
    _timer=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_main_queue());
    dispatch_source_set_event_handler(_timer, ^{
        SFPhoneInputWire *s=weak;
        if (s && s->_attempt==attempt) [s tick:clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW)];
    });
    [self tick:now];
    dispatch_resume(_timer);
    nw_connection_set_state_changed_handler(_connection,^(nw_connection_state_t state,nw_error_t error) {
        SFPhoneInputWire *s=weak;
        if (!s || s->_attempt!=attempt) return;
        if (error || state==nw_connection_state_failed || state==nw_connection_state_cancelled ||
            state==nw_connection_state_waiting) { [s failed]; return; }
        if (state!=nw_connection_state_ready || s->_requested) return;
        if (clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW)>=s->_deadline || !SFFleetPeer(s->_connection,s->_destination)) {
            [s failed]; return;
        }
        s->_requested=YES;
        [s writeBytes:line.UTF8String length:line.length event:NO];
        [s readReply];
    });
    nw_connection_start(_connection);
}

- (void)discover:(void (^)(NSArray<SFInputScreen *> *))completion {
    if (_cancelled) return;
    if (_searched) { completion(nil); return; }
    _searched=YES;
    _discovery=[completion copy];
    _found=[NSMutableArray array];
    _devices=[NSMutableSet set];
    _attachments=[NSMutableSet set];
    [self start:[NSString stringWithFormat:@"TAILNET SCREENS1 %@ %@%@\n",
        _destination[@"workspace"],_destination[@"target"],_keyboard ? @"" : @" mouse"]];
}

- (void)connect:(SFInputScreen *)screen ready:(dispatch_block_t)ready ended:(dispatch_block_t)ended {
    if (_cancelled) return;
    if (!_choices || !screen || [_choices indexOfObjectIdenticalTo:screen]==NSNotFound) { ended(); return; }
    _choices=nil;
    _ready=[ready copy];
    _ended=[ended copy];
    [self start:[NSString stringWithFormat:@"TAILNET %@ %@ %@%@ %@ %@\n",
        _keyboard ? @"KEYBOARD1" : @"POINTER1",_destination[@"workspace"],_destination[@"target"],
        _keyboard ? @"" : @" mouse",screen.device,screen.attachment]];
}
@end
