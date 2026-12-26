#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "Tailnet.h"
#include "AppleMediaCore.h"

// AUX1 is private to this connection. No CONTROL/DATA or display preflight.
typedef enum { SFAuxMic = 1, SFAuxSpeaker, SFAuxCamera } SFAuxRole;
enum { SFAuxPCMBytes = SFFrames * 2, SFAuxMaxCamera = SFMaxVideo, SFAuxHeaderBytes = 12,
       SFAuxReplyMax = 48, SFAuxDemandBytes = 9 };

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
                     (unsigned long long)generation, role == SFAuxCamera ? "camera cam hevc" : SFMediaRoles(bit));
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

static inline size_t SFAuxRequest(char *out, size_t cap, const char *key, const char *token,
                                  const char *workspace, const char *device, uint64_t generation,
                                  SFAuxRole role) {
    if (!SFAuxCredentials(key, token, workspace) ||
        !SFAuxID(device) || role < SFAuxMic || role > SFAuxCamera) return 0;
    int n = snprintf(out, cap, "AUX1 %s %s %s %s %llu %s\n", key, token, workspace, device,
                     (unsigned long long)generation,
                     role == SFAuxCamera ? "camera cam hevc" : SFMediaRoles(1u << (role-1)));
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

static inline size_t SFAuxOfferOpus(char *line, size_t cap, size_t n) {
    if (!n || n >= cap || cap - n <= 5) return 0;
    memcpy(line + n - 1, " opus\n", 7);
    return n + 5;
}

typedef struct {
    SFCameraFormat camera;
    bool negotiated, opus;
} SFAuxFormat;

static inline int SFAuxNumber(const uint8_t **p, const uint8_t *end) {
    if (*p == end || **p < '1' || **p > '9') return 0;
    int value = 0;
    while (*p < end && **p >= '0' && **p <= '9') {
        if (value >= 1000) return 0;
        value = value * 10 + *(*p)++ - '0';
    }
    return value;
}

static inline bool SFAuxReply(SFAuxRole role, bool offeredOpus, const uint8_t *p, size_t n,
                              SFAuxFormat *out) {
    if (!p || n < 8 || n > SFAuxReplyMax || memcmp(p, "AUX1 OK", 7) || p[n-1] != '\n' ||
        role < SFAuxMic || role > SFAuxCamera) return false;
    *out = (SFAuxFormat){0};
    if (n == 8) {
        if (role == SFAuxCamera) out->camera = (SFCameraFormat){1280, 720, 15, false};
        return true;
    }
    if (role != SFAuxCamera) {
        out->opus = offeredOpus && n == 13 && !memcmp(p + 7, " opus\n", 6);
        return out->opus;
    }
    // FleetMedia sends "hevc cam=..." or just "cam=..." for H.264.
    const uint8_t *end = p + n - 1;
    p += 7;
    bool hevc = end - p >= 5 && !memcmp(p, " hevc", 5);
    if (hevc) p += 5;
    if (end - p < 5 || memcmp(p, " cam=", 5)) return false;
    p += 5;
    int width = SFAuxNumber(&p, end);
    if (p == end || *p++ != 'x') return false;
    int height = SFAuxNumber(&p, end);
    if (p == end || *p++ != '@') return false;
    int fps = SFAuxNumber(&p, end);
    if (p != end) {
        if (hevc || end - p != 11) return false;
        if (!memcmp(p, " codec=hevc", 11)) hevc = true;
        else if (memcmp(p, " codec=h264", 11)) return false;
    }
    SFCameraFormat f = {width, height, fps, hevc};
    if (!sf_camera_valid(f)) return false;
    out->camera = f;
    out->negotiated = true;
    return true;
}

static inline int SFAuxDemand(const uint8_t *p, size_t n) {
    if (!p || n != SFAuxDemandBytes || memcmp(p, "DEMAND ", 7) || p[8] != '\n') return -1;
    return p[7] == '0' ? 0 : p[7] == '1' ? 1 : -1;
}

static inline bool SFAuxPayload(SFAuxRole role, const uint8_t *p, size_t n, bool opus) {
    if (!p) return false;
    if (opus) return (role == SFAuxMic || role == SFAuxSpeaker) && n && n <= SFMaxOpus;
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

static inline uint32_t SFAuxSpeakerHeader(const uint8_t *p, size_t n, uint64_t *us, bool opus) {
    if (!p || n != SFAuxHeaderBytes) return 0;
    uint32_t size = 0;
    for (int i = 8; i < 12; ++i) size = (size << 8) | p[i];
    if (opus ? !size || size > SFMaxOpus : size != SFAuxPCMBytes) return 0;
    *us = 0;
    for (int i = 0; i < 8; ++i) *us = (*us << 8) | p[i];
    return size;
}

#if defined(__OBJC__) && defined(__APPLE__)
#import <Foundation/Foundation.h>
#import <Network/Network.h>
#import "FleetConnection.h"

// Define SF_AUX_IMPLEMENTATION in one ARC translation unit before importing.
// Main queue only. Every role owns a fresh verified TLS connection.
// Speaker receive delivers the estimated local capture time in nanoseconds.
@interface SFAuxChannel : NSObject
@property(nonatomic, readonly) SFCameraFormat cameraFormat;
@property(nonatomic, readonly) BOOL cameraDemanded;
- (instancetype)initWithProfile:(NSDictionary *)profile generation:(uint64_t)generation role:(SFAuxRole)role
    ready:(void (^)(void))ready receive:(void (^)(uint64_t, NSData *))receive
    demand:(void (^)(BOOL))demand closed:(void (^)(void))closed;
- (BOOL)resetMicCodec;
// NO while busy: drop this frame, never enqueue a retry. Use immutable data.
- (BOOL)send:(NSData *)payload timestampUS:(uint64_t)us;
- (void)cancel;
@end

#ifdef SF_AUX_IMPLEMENTATION
#import "AppleMedia.h"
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
    SFAppleOpus *_opus;
    uint8_t _reply[SFAuxReplyMax];
    BOOL _readingDemand;
    void (^_demand)(BOOL);
    void (^_receive)(uint64_t, NSData *);
    void (^_opened)(void);
    void (^_closed)(void);
}
- (void)arm {
    // A send completion may arrive after DEMAND 0. Never re-arm idle capture.
    BOOL paused = _role == SFAuxCamera && _ready && !_cameraDemanded;
    dispatch_time_t when = paused ? DISPATCH_TIME_FOREVER :
        dispatch_time(DISPATCH_TIME_NOW, (_hasTime ? 5 : 8) * NSEC_PER_SEC);
    dispatch_source_set_timer(_deadline, when, DISPATCH_TIME_FOREVER, 0);
}
- (void)cancel {
    if (!_connection) return;
    _opened = nil;
    nw_connection_force_cancel(_connection);
    _connection = nil;
    dispatch_source_cancel(_deadline);
    _receive = nil;
    _demand = nil;
    _opus = nil;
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
        SFAuxChannel *lane = weak;
        if (!lane) return;
        uint32_t size = SFAuxSpeakerHeader(header.bytes, header.length, &us, lane->_opus != nil);
        if (!size || us > UINT64_MAX / 1000) { [lane cancel]; return; }
        if (![lane advance:us]) return;
        [lane readExactly:size then:^(NSData *packet) {
            SFAuxChannel *channel = weak;
            if (!channel) return;
            if (sf_speaker_arrival(&channel->_playback, us * 1000, clock_gettime_nsec_np(CLOCK_UPTIME_RAW))) {
                NSData *pcm = channel->_opus ? [channel->_opus convert:packet] : packet;
                if (!pcm) { [channel cancel]; return; }
                [channel arm];
                channel->_receive(channel->_playback.local, pcm);
            }
            if (channel->_connection) [channel readSpeaker];
        }];
    }];
}
- (BOOL)resetMicCodec {
    return !_opus || [_opus reset];
}
- (BOOL)send:(NSData *)payload timestampUS:(uint64_t)us {
    if (!_connection || !_ready || _busy || _role == SFAuxSpeaker ||
        (_role == SFAuxCamera && !_cameraDemanded) ||
        !SFAuxPayload(_role, payload.bytes, payload.length, false) || ![self advance:us]) return NO;
    if (_opus) {
        payload = [_opus convert:payload];
        if (!SFAuxPayload(_role, payload.bytes, payload.length, true)) { [self cancel]; return NO; }
    }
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
- (void)opened {
    _ready = YES;
    [self arm];
    void (^opened)(void) = _opened;
    _opened = nil;
    opened();
}
- (void)readDemand {
    __weak SFAuxChannel *weak = self;
    [self readExactly:1 then:^(NSData *first) {
        SFAuxChannel *lane = weak;
        if (!lane) return;
        if (*(const uint8_t *)first.bytes != 'D') { [lane cancel]; return; }
        lane->_readingDemand = YES;
        [lane readExactly:SFAuxDemandBytes-1 then:^(NSData *rest) {
            SFAuxChannel *channel = weak;
            if (!channel) return;
            uint8_t line[SFAuxDemandBytes];
            line[0] = *(const uint8_t *)first.bytes;
            memcpy(line + 1, rest.bytes, rest.length);
            int demand = SFAuxDemand(line, sizeof line);
            if (demand < 0) { [channel cancel]; return; }
            channel->_readingDemand = NO;
            channel->_cameraDemanded = demand;
            [channel readDemand];
            if (!channel->_ready) [channel opened];
            else {
                [channel arm];
                channel->_demand(demand);
            }
        }];
    }];
}
- (void)readReply:(size_t)used {
    // Do not consume the beginning of a coalesced DEMAND line or audio frame.
    __weak SFAuxChannel *weak = self;
    [self readExactly:used ? 1 : 8 then:^(NSData *part) {
        SFAuxChannel *lane = weak;
        if (!lane) return;
        memcpy(lane->_reply + used, part.bytes, part.length);
        size_t n = used + part.length;
        if (lane->_reply[n-1] != '\n' && n < sizeof lane->_reply) {
            [lane readReply:n];
            return;
        }
        SFAuxFormat format;
        if (!SFAuxReply(lane->_role, lane->_opus != nil, lane->_reply, n, &format)) {
            [lane cancel]; return;
        }
        if (!format.opus) lane->_opus = nil;
        lane->_cameraFormat = format.camera;
        lane->_cameraDemanded = lane->_role == SFAuxCamera;
        if (format.negotiated) {
            [lane readDemand];
            // Loopback writes its initial state alongside OK. PipeWire has
            // no demand signal: use the same grace period as fleet_endpoint.
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 150 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
                SFAuxChannel *channel = weak;
                if (channel && channel->_connection && !channel->_ready && !channel->_readingDemand)
                    [channel opened];
            });
            return;
        }
        if (lane->_role == SFAuxSpeaker) {
            lane->_playback.arrival = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
            [lane readSpeaker];
        } else [lane readExactly:1 then:^(NSData *unexpected) { [weak cancel]; }];
        [lane opened];
    }];
}
- (instancetype)initWithProfile:(NSDictionary *)profile generation:(uint64_t)generation role:(SFAuxRole)role
    ready:(void (^)(void))ready receive:(void (^)(uint64_t, NSData *))receive
    demand:(void (^)(BOOL))demand closed:(void (^)(void))closed {
    if (!(self = [super init])) return nil;
    if (!SFFleetMediaAllowed(profile) || !ready || !closed || (role == SFAuxSpeaker && !receive) ||
        (role == SFAuxCamera && !demand)) return nil;
    NSString *key=profile[@"key"], *token=profile[@"token"], *workspace=profile[@"workspace"];
    char line[384];
    size_t n = SFFleetTailnet(profile)
        ? SFTailnetAux(line, sizeof line, workspace.UTF8String, [profile[@"target"] UTF8String], generation, role)
        : SFAuxRequest(line, sizeof line, key.UTF8String, token.UTF8String, workspace.UTF8String,
                       key.UTF8String, generation, role);
    if (n && role != SFAuxCamera) {
        _opus = [[SFAppleOpus alloc] initForEncoding:role == SFAuxMic];
        if (_opus) n = SFAuxOfferOpus(line, sizeof line, n);
    }
    if (!n || strlen(workspace.UTF8String) != workspace.length ||
        (!SFFleetTailnet(profile) && (key.length!=16 || token.length!=64))) return nil;
    nw_connection_t connection = SFFleetConnection(profile);
    if (!connection) return nil;
    dispatch_data_t request = dispatch_data_create(line, n, dispatch_get_main_queue(), DISPATCH_DATA_DESTRUCTOR_DEFAULT);
    _role = role;
    _receive = [receive copy];
    _demand = [demand copy];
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
        [channel writeData:request then:^{ [weak readReply:0]; }];
    });
    nw_connection_start(connection);
    return self;
}
@end
#endif
#endif
