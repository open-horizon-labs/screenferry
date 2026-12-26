#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>

// Local flags, not wire values. No display state or device substitution.
enum { SFPhoneMic=1, SFPhoneSpeaker=2, SFPhoneDuplex=3, SFPhoneCamera=4,
       SFPhoneRoles=SFPhoneDuplex | SFPhoneCamera, SFPhonePCMBytes=960*2 };
typedef enum { SFPhoneIdle, SFPhoneJoining, SFPhoneStarting, SFPhoneLive } SFPhonePhase;
typedef struct {
    uint64_t attempt; // Local cancellation fence, independent of host generation.
    SFPhonePhase phase;
    unsigned roles;
    bool micMuted;
} SFPhoneState;

static inline uint64_t SFPhoneJoin(SFPhoneState *s, unsigned roles) {
    if (s->phase!=SFPhoneIdle || !roles || (roles & ~SFPhoneRoles) || s->attempt==UINT64_MAX) return 0;
    s->phase=SFPhoneJoining;
    s->roles=roles;
    s->micMuted=true;
    return ++s->attempt;
}

static inline bool SFPhoneGrant(SFPhoneState *s, uint64_t attempt, unsigned granted) {
    if (s->attempt!=attempt || s->phase!=SFPhoneJoining || granted!=s->roles) return false;
    s->phase=SFPhoneStarting;
    return true;
}

static inline bool SFPhoneReady(SFPhoneState *s, uint64_t attempt) {
    if (s->attempt!=attempt || s->phase!=SFPhoneStarting) return false;
    s->phase=SFPhoneLive;
    s->micMuted=!(s->roles & SFPhoneMic);
    return true;
}

static inline bool SFPhoneMute(SFPhoneState *s, bool mute) {
    if (s->phase!=SFPhoneLive || !(s->roles & SFPhoneMic)) return false;
    s->micMuted=mute;
    return true;
}

static inline bool SFPhoneAllows(const SFPhoneState *s, uint64_t attempt, unsigned role, size_t bytes) {
    return s->phase==SFPhoneLive && s->attempt==attempt && bytes==SFPhonePCMBytes &&
        (s->roles & role) && (role==SFPhoneSpeaker || (role==SFPhoneMic && !s->micMuted));
}

// Invalidate both paths before invoking either adapter (including reentrant callbacks).
static inline bool SFPhoneEnd(SFPhoneState *s, uint64_t attempt) {
    if (s->phase==SFPhoneIdle || s->attempt!=attempt) return false;
    *s=(SFPhoneState){.attempt=attempt, .micMuted=true};
    return true;
}
