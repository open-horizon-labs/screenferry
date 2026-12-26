#pragma once
#import <Foundation/Foundation.h>
#import "AppleMediaCore.h"

NS_ASSUME_NONNULL_BEGIN

// Local options, not wire values. Display and USB have no authority here.
typedef NS_OPTIONS(NSUInteger, SFAppleMediaRoles) {
    SFAppleMediaMic = 1 << 0,
    SFAppleMediaSpeaker = 1 << 1,
    SFAppleMediaCamera = 1 << 2,
};

// One mic packet (960 mono S16LE samples at 48 kHz) or one Annex B access unit.
// Timestamps are monotonic nanoseconds, not wall clock time.
typedef BOOL (^SFAppleMediaSend)(NSString *workspaceID, NSString *deviceID, uint64_t generation,
                                 NSString *role, uint64_t timestampNS, NSData *payload);
typedef void (^SFAppleMediaStopped)(NSError *error);

// One directional converter per AUX lane. Initialization tests the raw packet
// path before the channel advertises support. Never called from the audio unit.
@interface SFAppleOpus : NSObject
- (nullable instancetype)initForEncoding:(BOOL)encode;
- (nullable NSData *)convert:(NSData *)packet;
- (BOOL)reset;
@end

// Calls and callbacks on main. Hardware setup and teardown run serially off
// main. Return NO from send on backpressure, never queue a retry.
@interface SFAppleMedia : NSObject
// Pass only authenticated, explicitly granted roles. Never requests permission.
// Stop before changing grants; use a fresh, increasing nonzero generation on
// every successful start. Interruption or runtime failure stops this entire
// grant, then invokes stopped; no automatic restart or fallback.
- (BOOL)startWithWorkspaceID:(NSString *)workspaceID deviceID:(NSString *)deviceID
                  generation:(uint64_t)generation roles:(SFAppleMediaRoles)roles
                cameraFormat:(SFCameraFormat)format demanded:(BOOL)demanded
                        send:(SFAppleMediaSend)send ready:(dispatch_block_t)ready
                     stopped:(SFAppleMediaStopped)stopped;
// Silences partial and queued mic frames too. Continue sending 20 ms silence
// while muted; this keeps the route alive without substituting another mic.
- (BOOL)setMicMuted:(BOOL)muted;
// Gate queued video immediately. Stop/start the device off main, without
// revoking the user's camera grant or changing other lanes.
- (void)setCameraDemanded:(BOOL)demanded;
// Only for authenticated "speaker" packets, mapped to local uptime by AUX.
// NO on mismatch, stale timestamp,
// malformed packet, stopped session or backpressure (drop; do not retry).
- (BOOL)playPCM16:(NSData *)pcm timestampNS:(uint64_t)timestampNS
      workspaceID:(NSString *)workspaceID deviceID:(NSString *)deviceID generation:(uint64_t)generation;
// Synchronously gate capture, pending sends and playback before cleanup.
- (void)stop;
@end

NS_ASSUME_NONNULL_END
