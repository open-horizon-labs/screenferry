#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "Tailnet.h"

// AUX1 is private to this connection. No CONTROL/DATA or display preflight.
typedef enum { SFAuxMic = 1, SFAuxSpeaker, SFAuxCamera } SFAuxRole;
enum { SFAuxPCMBytes = 1920, SFAuxMaxCamera = 2097152, SFAuxHeaderBytes = 12 };

static inline bool SFAuxID(const char *s) {
    if (!s || !*s) return false;
    size_t n = strspn(s, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-");
    return n <= 128 && !s[n];
}

static inline bool SFAuxCredentials(const char *key, const char *token, const char *workspace) {
    const char *hex = "0123456789abcdef";
    return key && token && strlen(key) == 16 && strspn(key, hex) == 16 &&
           strlen(token) == 64 && strspn(token, hex) == 64 && SFAuxID(workspace);
}

static inline const char *SFMediaRoles(unsigned roles) {
    static const char *const names[] = {NULL, "mic", "speaker", "mic,speaker", "camera",
                                         "mic,camera", "speaker,camera", "mic,speaker,camera"};
    return roles <= 7 ? names[roles] : NULL;
}

static inline unsigned SFMediaTargetRoles(const char *target, bool tailnet) {
    if (target && !strcmp(target, "linux")) return 7;
    if (tailnet && target && !strcmp(target, "windows")) return 7;
    return 0;
}

static inline size_t SFTailnetMediaID(char *out, size_t cap, const char *workspace, const char *target) {
    if (!SFTailnetWorkspace(workspace) || !SFMediaTargetRoles(target, true)) return 0;
    int n = snprintf(out, cap, "TAILNET ID %s %s\n", workspace, target);
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

// This no-role query never requests a grant. A join always needs a nonempty selection.
static inline size_t SFTailnetMediaQuery(char *out, size_t cap, const char *workspace, const char *target) {
    if (!SFTailnetWorkspace(workspace) || !SFMediaTargetRoles(target, true)) return 0;
    int n = snprintf(out, cap, "TAILNET MEDIA1 %s %s\n", workspace, target);
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

enum { SFMediaRolesReplyMax = sizeof "ROLES mic,speaker,camera\n" - 1 };
static inline int SFTailnetMediaRoles(const uint8_t *p, size_t n, const char *target) {
    unsigned allowed = SFMediaTargetRoles(target, true);
    if (!allowed || !p || n < 8 || n > SFMediaRolesReplyMax || memcmp(p, "ROLES ", 6) || p[n-1] != '\n') return -1;
    if (n == 8 && p[6] == '-') return 0;
    for (unsigned mask = allowed; mask; mask = (mask-1) & allowed) {
        const char *roles = SFMediaRoles(mask);
        if (strlen(roles) == n-7 && !memcmp(p+6, roles, n-7)) return mask;
    }
    return -1;
}

static inline size_t SFTailnetMedia(char *out, size_t cap, const char *workspace, const char *target,
                                   unsigned roles) {
    if (!SFTailnetWorkspace(workspace) || !roles || (roles & ~SFMediaTargetRoles(target, true))) return 0;
    int n = snprintf(out, cap, "TAILNET MEDIA1 %s %s %s\n", workspace, target, SFMediaRoles(roles));
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

static inline size_t SFMediaRequest(char *out, size_t cap, const char *key, const char *token,
                                    const char *workspace, unsigned roles) {
    if (!SFAuxCredentials(key, token, workspace) || !SFMediaRoles(roles)) return 0;
    int n = snprintf(out, cap, "MEDIA1 %s %s %s %s\n", key, token, workspace, SFMediaRoles(roles));
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

// An exact canonical decimal grant. Never interpret a partial line or a prefix.
enum { SFMediaReplyMax = 8 + 20 + 1 };
static inline uint64_t SFMediaGrant(const uint8_t *p, size_t n) {
    if (n < 10 || n > SFMediaReplyMax || memcmp(p, "GRANTED ", 8) ||
        p[8] == '0' || p[n-1] != '\n') return 0;
    uint64_t result = 0;
    for (size_t i = 8; i < n-1; ++i) {
        unsigned digit = p[i] - '0';
        if (digit > 9 || result > (UINT64_MAX - digit) / 10) return 0;
        result = result * 10 + digit;
    }
    return result;
}

static inline size_t SFTailnetAux(char *out, size_t cap, const char *workspace, const char *target,
                                 uint64_t generation, SFAuxRole role) {
    if (!SFTailnetWorkspace(workspace) || !generation || role < SFAuxMic || role > SFAuxCamera) return 0;
    unsigned bit = 1u << (role-1);
    if (!(SFMediaTargetRoles(target, true) & bit)) return 0;
    int n = snprintf(out, cap, "TAILNET AUX1 %s %s %llu %s\n", workspace, target,
                     (unsigned long long)generation, SFMediaRoles(bit));
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

static inline size_t SFAuxRequest(char *out, size_t cap, const char *key, const char *token,
                                  const char *workspace, const char *device, uint64_t generation,
                                  SFAuxRole role) {
    if (!SFAuxCredentials(key, token, workspace) ||
        !SFAuxID(device) || role < SFAuxMic || role > SFAuxCamera) return 0;
    int n = snprintf(out, cap, "AUX1 %s %s %s %s %llu %s\n", key, token, workspace, device,
                     (unsigned long long)generation,
                     SFMediaRoles(1u << (role-1)));
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

static inline bool SFAuxPayload(SFAuxRole role, const uint8_t *p, size_t n) {
    if (!p) return false;
    if (role == SFAuxCamera)
        return n >= 4 && n <= SFAuxMaxCamera && !p[0] && !p[1] &&
               (p[2] == 1 || (n >= 5 && !p[2] && p[3] == 1));
    return (role == SFAuxMic || role == SFAuxSpeaker) && n == SFAuxPCMBytes;
}

// Big-endian monotonic microseconds and length. PCM samples remain little-endian.
static inline void SFAuxHeader(uint8_t *out, uint64_t us, uint32_t size) {
    for (int i = 7; i >= 0; --i, us >>= 8) out[i] = (uint8_t)us;
    for (int i = 11; i >= 8; --i, size >>= 8) out[i] = (uint8_t)size;
}

static inline bool SFAuxSpeakerHeader(const uint8_t *p, size_t n, uint64_t *us) {
    if (n != SFAuxHeaderBytes || memcmp(p + 8, "\0\0\x07\x80", 4)) return false;
    *us = 0;
    for (int i = 0; i < 8; ++i) *us = (*us << 8) | p[i];
    return true;
}

#if defined(__OBJC__) && defined(__APPLE__)
#import <Foundation/Foundation.h>
#import <Network/Network.h>
#import "FleetConnection.h"

// Define SF_AUX_IMPLEMENTATION in one ARC translation unit before importing.
// Main queue only. Every role owns a fresh verified TLS connection.
// Speaker receive delivers the estimated local capture time in nanoseconds.
@interface SFAuxChannel : NSObject
- (instancetype)initWithProfile:(NSDictionary *)profile generation:(uint64_t)generation role:(SFAuxRole)role
    ready:(void (^)(void))ready receive:(void (^)(uint64_t, NSData *))receive
    closed:(void (^)(void))closed;
// NO while busy: drop this frame, never enqueue a retry. Use immutable data.
- (BOOL)send:(NSData *)payload timestampUS:(uint64_t)us;
- (void)cancel;
@end

#ifdef SF_AUX_IMPLEMENTATION
#import "AppleMediaCore.h"
#include <time.h>

static inline unsigned SFFleetMediaAllowed(NSDictionary *profile) {
    NSString *target = profile[@"target"];
    if (![target isKindOfClass:NSString.class]) return 0;
    const char *name = target.UTF8String;
    if (!name || strlen(name) != target.length) return 0;
    return SFMediaTargetRoles(name, SFFleetTailnet(profile));
}

@implementation SFAuxChannel {
    nw_connection_t _connection;
    dispatch_source_t _deadline;
    SFAuxRole _role;
    BOOL _requested, _ready, _busy, _hasTime;
    uint64_t _last;
    SFPlaybackClock _playback;
    void (^_receive)(uint64_t, NSData *);
    void (^_opened)(void);
    void (^_closed)(void);
}
- (void)arm {
    dispatch_source_set_timer(_deadline, dispatch_time(DISPATCH_TIME_NOW, (_hasTime ? 5 : 8) * NSEC_PER_SEC),
                              DISPATCH_TIME_FOREVER, 0);
}
- (void)cancel {
    if (!_connection) return;
    _opened = nil;
    nw_connection_force_cancel(_connection);
    _connection = nil;
    dispatch_source_cancel(_deadline);
    _receive = nil;
    void (^closed)(void) = _closed;
    _closed = nil;
    closed();
}
- (void)dealloc {
    if (_connection) nw_connection_force_cancel(_connection);
    if (_deadline) dispatch_source_cancel(_deadline);
}
- (void)readExactly:(uint32_t)n then:(void (^)(NSData *))next {
    __weak SFAuxChannel *weak = self;
    // Network.framework coalesces partial TCP reads up to minimum == maximum.
    nw_connection_receive(_connection, n, n, ^(dispatch_data_t data, nw_content_context_t context,
                                               bool complete, nw_error_t error) {
        SFAuxChannel *channel = weak;
        if (!channel || !channel->_connection) return;
        if (error || complete || !data || dispatch_data_get_size(data) != n) { [channel cancel]; return; }
        next((NSData *)data);
    });
}
- (void)writeData:(dispatch_data_t)bytes then:(void (^)(void))next {
    __weak SFAuxChannel *weak = self;
    nw_connection_send(_connection, bytes, NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT, true, ^(nw_error_t error) {
        SFAuxChannel *channel = weak;
        if (!channel || !channel->_connection) return;
        if (error) [channel cancel]; else next();
    });
}
- (BOOL)advance:(uint64_t)us {
    if (_hasTime && us <= _last) { [self cancel]; return NO; }
    _hasTime = YES;
    _last = us;
    return YES;
}
- (void)readSpeaker {
    __weak SFAuxChannel *weak = self;
    [self readExactly:SFAuxHeaderBytes then:^(NSData *header) {
        uint64_t us;
        if (!SFAuxSpeakerHeader(header.bytes, header.length, &us) || us > UINT64_MAX / 1000) {
            [weak cancel]; return;
        }
        if (![weak advance:us]) return;
        [weak readExactly:SFAuxPCMBytes then:^(NSData *pcm) {
            SFAuxChannel *channel = weak;
            if (!channel) return;
            if (sf_speaker_arrival(&channel->_playback, us * 1000, clock_gettime_nsec_np(CLOCK_UPTIME_RAW))) {
                [channel arm];
                channel->_receive(channel->_playback.local, pcm);
            }
            if (channel->_connection) [channel readSpeaker];
        }];
    }];
}
- (BOOL)send:(NSData *)payload timestampUS:(uint64_t)us {
    if (!_connection || !_ready || _busy || _role == SFAuxSpeaker ||
        !SFAuxPayload(_role, payload.bytes, payload.length) || ![self advance:us]) return NO;
    _busy = YES;
    uint8_t header[SFAuxHeaderBytes];
    SFAuxHeader(header, us, (uint32_t)payload.length);
    dispatch_queue_t main = dispatch_get_main_queue();
    dispatch_data_t prefix = dispatch_data_create(header, sizeof header, main, DISPATCH_DATA_DESTRUCTOR_DEFAULT);
    dispatch_data_t body = dispatch_data_create(payload.bytes, payload.length, main, ^{ (void)payload; });
    __weak SFAuxChannel *weak = self;
    [self writeData:dispatch_data_create_concat(prefix, body) then:^{
        SFAuxChannel *channel = weak;
        if (channel) { channel->_busy = NO; [channel arm]; }
    }];
    return YES;
}
- (instancetype)initWithProfile:(NSDictionary *)profile generation:(uint64_t)generation role:(SFAuxRole)role
    ready:(void (^)(void))ready receive:(void (^)(uint64_t, NSData *))receive
    closed:(void (^)(void))closed {
    if (!(self = [super init])) return nil;
    if (!SFFleetMediaAllowed(profile) || !ready || !closed || (role == SFAuxSpeaker && !receive)) return nil;
    NSString *key=profile[@"key"], *token=profile[@"token"], *workspace=profile[@"workspace"];
    char line[384];
    size_t n = SFFleetTailnet(profile)
        ? SFTailnetAux(line, sizeof line, workspace.UTF8String, [profile[@"target"] UTF8String], generation, role)
        : SFAuxRequest(line, sizeof line, key.UTF8String, token.UTF8String, workspace.UTF8String,
                       key.UTF8String, generation, role);
    if (!n || strlen(workspace.UTF8String) != workspace.length ||
        (!SFFleetTailnet(profile) && (key.length!=16 || token.length!=64))) return nil;
    nw_connection_t connection = SFFleetConnection(profile);
    if (!connection) return nil;
    dispatch_data_t request = dispatch_data_create(line, n, dispatch_get_main_queue(), DISPATCH_DATA_DESTRUCTOR_DEFAULT);
    _role = role;
    _receive = [receive copy];
    _opened = [ready copy];
    _closed = [closed copy];
    _connection = connection;
    __weak SFAuxChannel *weak = self;
    _deadline = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(_deadline, ^{ [weak cancel]; });
    [self arm];
    dispatch_resume(_deadline);
    nw_connection_set_state_changed_handler(connection, ^(nw_connection_state_t state, nw_error_t error) {
        SFAuxChannel *channel = weak;
        if (!channel || !channel->_connection) return;
        if (state == nw_connection_state_failed || state == nw_connection_state_cancelled || error) {
            [channel cancel]; return;
        }
        if (state != nw_connection_state_ready || channel->_requested) return;
        if (!SFFleetPeer(channel->_connection, profile)) { [channel cancel]; return; }
        channel->_requested = YES;
        [channel writeData:request then:^{
            [weak readExactly:8 then:^(NSData *reply) {
                SFAuxChannel *active = weak;
                if (!active || memcmp(reply.bytes, "AUX1 OK\n", 8)) { [active cancel]; return; }
                active->_ready = YES;
                [active arm];
                if (role == SFAuxSpeaker) {
                    active->_playback.arrival = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
                    [active readSpeaker];
                } else [active readExactly:1 then:^(NSData *unexpected) { [weak cancel]; }];
                void (^opened)(void) = active->_opened;
                active->_opened = nil;
                opened();
            }];
        }];
    });
    nw_connection_start(connection);
    return self;
}
@end
#endif
#endif
