#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <string.h>

// Power of two so indexing stays continuous when unsigned counters wrap.
enum { SFFrames = 960, SFDepth = 4, SFMaxSlice = 4096, SFMaxVideo = 2 * 1024 * 1024,
       SFMaxOpus = 4000 };
#define SFPacketNS UINT64_C(20000000)

// Opus TOC (RFC 6716 §3.1): exactly one 20 ms quantum, even for packets
// containing multiple frames. Do not let a longer packet spill into the next.
static inline bool sf_opus_quantum(const uint8_t *p, size_t n) {
    if (!n || n > SFMaxOpus) return false;
    unsigned config = p[0] >> 3, code = p[0] & 3;
    unsigned count = code == 0 ? 1 : code != 3 ? 2 : n > 1 ? p[1] & 63 : 0;
    unsigned samples = config >= 16 ? 120u << (config & 3) :
                       config >= 12 ? 480u << (config & 1) :
                       (config & 3) == 3 ? 2880 : 480u << (config & 3);
    return count * samples == SFFrames;
}

static inline bool sf_grant(uint64_t roles, uint64_t generation, uint64_t previous,
                            bool micAllowed, bool cameraAllowed) {
    return roles && !(roles & ~UINT64_C(7)) && generation > previous &&
           (!(roles & 1) || micAllowed) && (!(roles & 4) || cameraAllowed);
}

typedef struct {
    uint64_t ns, micEpoch;
    int16_t pcm[SFFrames];
} SFPacket;

// Single producer and single consumer. The producer publishes only complete
// packets. No locks, allocation, dispatch or Objective-C in the audio unit.
typedef struct {
    SFPacket slots[SFDepth];
    _Atomic unsigned head, tail;
    unsigned partial;
    bool seen;
    uint64_t last;
} SFQueue;

static inline SFPacket *sf_write_slot(SFQueue *q) {
    unsigned head = atomic_load_explicit(&q->head, memory_order_relaxed);
    if (head - atomic_load_explicit(&q->tail, memory_order_acquire) >= SFDepth) return NULL;
    return &q->slots[head % SFDepth];
}
static inline const SFPacket *sf_read_slot(SFQueue *q) {
    unsigned tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
    if (tail == atomic_load_explicit(&q->head, memory_order_acquire)) return NULL;
    return &q->slots[tail % SFDepth];
}
static inline void sf_publish(SFQueue *q) { atomic_fetch_add_explicit(&q->head, 1, memory_order_release); }
static inline void sf_consume(SFQueue *q) { atomic_fetch_add_explicit(&q->tail, 1, memory_order_release); }

// Odd epochs mean muted. Even after a rapid mute/unmute, discard any packet
// containing samples from a previous epoch (including a partial packet).
static inline bool sf_audible(uint64_t captured, uint64_t current) {
    return captured == current && !(current & 1);
}

static inline void sf_capture(SFQueue *q, const int16_t *src, unsigned count, uint64_t ns,
                              uint64_t micEpoch) {
    unsigned offset = 0;
    while (offset < count) {
        SFPacket *p = sf_write_slot(q);
        if (!p) return;
        if (!q->partial) {
            uint64_t start = ns + (uint64_t)offset * 1000000000 / 48000;
            if (!q->seen || start > q->last + SFPacketNS + 1000000) q->last = start;
            else q->last += SFPacketNS;
            q->seen = true;
            p->ns = q->last;
            p->micEpoch = micEpoch;
        }
        unsigned n = SFFrames - q->partial;
        if (n > count - offset) n = count - offset;
        if (sf_audible(p->micEpoch, micEpoch))
            memcpy(p->pcm + q->partial, src + offset, n * sizeof(*src));
        else
            memset(p->pcm + q->partial, 0, n * sizeof(*src));
        offset += n;
        q->partial += n;
        if (q->partial == SFFrames) {
            q->partial = 0;
            sf_publish(q);
        }
    }
}

#define SFPlaybackBudgetNS (3 * SFPacketNS)

// One clock per speaker lane. Anchor the first packet to AUX readiness plus
// one host tick. Thereafter use the least delayed arrival, allowing 1000 ppm
// of drift. Keep advancing through late traffic so the next live packet works.
typedef struct {
    uint64_t arrival, source, local;
    bool seen;
} SFPlaybackClock;

static inline bool sf_speaker_arrival(SFPlaybackClock *clock, uint64_t source, uint64_t now) {
    if (now < clock->arrival || (clock->seen && source <= clock->source)) return false;
    uint64_t elapsed = now - clock->arrival;
    uint64_t age;
    if (!clock->seen) {
        age = elapsed > SFPacketNS ? elapsed - SFPacketNS : 0;
    } else {
        uint64_t advance = source - clock->source;
        uint64_t gap = now - clock->local;
        age = gap > advance ? gap - advance : 0;
        uint64_t drift = elapsed / 1000;
        age = age > drift ? age - drift : 0;
    }
    clock->seen = true;
    clock->arrival = now;
    clock->source = source;
    clock->local = now - age;
    return age <= SFPlaybackBudgetNS;
}

static inline bool sf_enqueue(SFQueue *q, bool speaker, bool workspaceMatches, bool deviceMatches,
                              uint64_t active, uint64_t generation, uint64_t timestamp,
                              const void *bytes, size_t size, uint64_t now) {
    if (!speaker || !workspaceMatches || !deviceMatches || !active || active != generation ||
        size != sizeof(q->slots[0].pcm) || (q->seen && timestamp <= q->last) ||
        timestamp > now || now - timestamp > SFPlaybackBudgetNS) return false;
    SFPacket *p = sf_write_slot(q);
    if (!p) return false;
    memcpy(p->pcm, bytes, size);
    p->ns = timestamp;
    q->last = timestamp;
    q->seen = true;
    sf_publish(q);
    return true;
}

static inline void sf_play(SFQueue *q, int16_t *dst, unsigned count, uint64_t now) {
    while (count) {
        const SFPacket *p = sf_read_slot(q);
        if (!p) {
            memset(dst, 0, count * sizeof(*dst));
            return;
        }
        if (now < p->ns || now - p->ns > SFPlaybackBudgetNS) {
            q->partial = 0;
            sf_consume(q);
            continue;
        }
        unsigned n = SFFrames - q->partial;
        if (n > count) n = count;
        memcpy(dst, p->pcm + q->partial, n * sizeof(*dst));
        count -= n;
        dst += n;
        q->partial += n;
        if (q->partial == SFFrames) {
            q->partial = 0;
            sf_consume(q);
        }
    }
}

typedef struct {
    int width, height, fps;
    bool hevc;
} SFCameraFormat;

static inline bool sf_camera_valid(SFCameraFormat f) {
    return f.width > 0 && f.height > 0 && f.width <= 1920 && f.height <= 1920 &&
           !((f.width | f.height) & 1) && f.width * f.height <= 1920 * 1080 &&
           f.fps > 0 && f.fps <= 60 && (!f.hevc || (f.width >= 16 && f.height >= 16));
}

// For equal aspect ratios, ordering by width orders by area as well.
static inline bool sf_camera_mode(SFCameraFormat f, int width, int height) {
    return width >= f.width && height >= f.height &&
           (int64_t)width * f.height == (int64_t)height * f.width;
}

// Camera timestamps are converted to the host clock before compression.
// Compare by subtraction to avoid wrapping a deadline near UINT64_MAX.
static inline bool sf_picture_fresh(uint64_t captured, uint64_t now) {
    return captured <= now && now - captured < UINT64_C(250000000);
}

// A forced IDR is only a request. After a skipped or refused encoded picture,
// wait for a real restart, even when another completion was already in flight.
static inline bool sf_picture_follows(uint64_t accepted, uint64_t sequence, bool idr) {
    return sequence > accepted && (idr || (accepted && sequence == accepted + 1));
}

// VideoToolbox supplies parameter sets separately from the encoded sample.
static inline bool sf_video_parameter(bool hevc, uint8_t *dst, size_t capacity, size_t *used,
                                      const uint8_t *src, size_t n, unsigned *seen) {
    if (!n || *used > capacity || capacity - *used < 4 || n > capacity - *used - 4 ||
        (*src & 0x80) || (hevc && (n < 2 || !(src[1] & 7)))) return false;
    unsigned kind = hevc ? (*src >> 1) & 63 : *src & 31;
    if (hevc && kind == 32) *seen |= 4;
    if (kind == (hevc ? 33u : 7u) && (!hevc || (*seen & 4))) *seen |= 1;
    if (kind == (hevc ? 34u : 8u) && (*seen & 1)) *seen |= 2;
    memcpy(dst + *used, "\0\0\0\1", 4);
    memcpy(dst + *used + 4, src, n);
    *used += 4 + n;
    return true;
}

// Validate before publishing. Each sample is one length-prefixed access unit.
static inline bool sf_video_annex(bool hevc, const uint8_t *src, size_t size, unsigned width,
                                  uint8_t *dst, size_t capacity, size_t *used, bool *idr) {
    *used = 0;
    *idr = false;
    if (!size || (width != 1 && width != 2 && width != 4)) return false;
    while (size) {
        if (size < width) return false;
        uint32_t n = 0;
        for (unsigned i = 0; i < width; i++) n = (n << 8) | *src++;
        size -= width;
        if (!n || n > size || capacity < 4 || n > capacity - 4 || (*src & 0x80)) return false;
        if (hevc) {
            if (n < 2 || !(src[1] & 7)) return false;
            unsigned kind = (*src >> 1) & 63;
            if (kind == 19 || kind == 20 || kind == 21) *idr = true;
        } else if ((*src & 31) == 5) *idr = true;
        memcpy(dst, "\0\0\0\1", 4);
        memcpy(dst + 4, src, n);
        *used += 4 + n;
        capacity -= 4 + n;
        dst += 4 + n;
        src += n;
        size -= n;
    }
    return true;
}

// The macOS display sender uses H.264 exclusively.
static inline bool sf_parameter(uint8_t *dst, size_t capacity, size_t *used,
                                const uint8_t *src, size_t n, unsigned *seen) {
    return sf_video_parameter(false, dst, capacity, used, src, n, seen);
}
static inline bool sf_annex(const uint8_t *src, size_t size, unsigned width,
                            uint8_t *dst, size_t capacity, size_t *used, bool *idr) {
    return sf_video_annex(false, src, size, width, dst, capacity, used, idr);
}
