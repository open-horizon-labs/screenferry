// clang -std=c11 -Wall -Wextra -Werror AppleMediaTest.c -o /tmp/apple-media-test
#include "AppleMediaCore.h"
#include <assert.h>
#include <limits.h>
#include <stdio.h>

static void grants(void) {
    assert(sf_grant(3, 1, 0, true, false));  // phone first; no display grant
    assert(sf_grant(4, 1, 0, false, true));  // tablet camera, no mic permission
    assert(sf_grant(2, 1, 0, false, false)); // speaker alone
    assert(sf_grant(1, 2, 1, true, false));
    assert(!sf_grant(3, 1, 0, false, true));
    assert(!sf_grant(7, 1, 0, true, false));
    assert(!sf_grant(0, 1, 0, true, true));
    assert(!sf_grant(8, 1, 0, true, true));
    assert(!sf_grant(3, 0, 0, true, true));
    assert(!sf_grant(3, 9, 9, true, true));
    assert(!sf_grant(3, 8, 9, true, true));
}

static void capture(void) {
    SFQueue q = {0};
    int16_t samples[SFFrames * 2];
    for (int i = 0; i < SFFrames * 2; ++i) samples[i] = i - 1024;
    sf_capture(&q, samples, 480, 100, 0);
    assert(!sf_read_slot(&q));
    sf_capture(&q, samples + 480, 1440, 10000100, 0);
    const SFPacket *p = sf_read_slot(&q);
    assert(p && p->ns == 100 && !memcmp(p->pcm, samples, 1920));
    sf_consume(&q);
    p = sf_read_slot(&q);
    assert(p && p->ns == 20000100 && !memcmp(p->pcm, samples + 960, 1920));
    sf_consume(&q);
    for (int i = 0; i < SFDepth + 1; ++i) sf_capture(&q, samples, SFFrames, 40000100 + i * SFPacketNS, 0);
    for (int i = 0; i < SFDepth; ++i) {
        assert(sf_read_slot(&q)->ns == 40000100 + i * SFPacketNS);
        sf_consume(&q);
    }
    assert(!sf_read_slot(&q));
    sf_capture(&q, samples, SFFrames, 900000000, 0);
    assert(sf_read_slot(&q)->ns == 900000000);
    sf_consume(&q);

    sf_capture(&q, samples, 480, 920000000, 0);
    sf_capture(&q, samples, 480, 930000000, 1);
    p = sf_read_slot(&q);
    assert(!sf_audible(p->micEpoch, 1) && !sf_audible(p->micEpoch, 2));
    sf_consume(&q);
    sf_capture(&q, samples, SFFrames, 940000000, 1);
    p = sf_read_slot(&q);
    assert(!sf_audible(p->micEpoch, 1) && !sf_audible(p->micEpoch, 2));
    for (int i = 0; i < SFFrames; ++i) assert(p->pcm[i] == 0);
    sf_consume(&q);
    sf_capture(&q, samples, SFFrames, 960000000, 2);
    p = sf_read_slot(&q);
    assert(sf_audible(p->micEpoch, 2) && !memcmp(p->pcm, samples, 1920));
}

static void playback(void) {
    SFQueue q = {0};
    q.head = q.tail = UINT_MAX - 1;
    int16_t in[SFFrames] = {1}, out[SFFrames + 1];
    assert(!sf_enqueue(&q, false, true, true, 7, 7, 0, in, sizeof in, 0));
    assert(!sf_enqueue(&q, true, false, true, 7, 7, 0, in, sizeof in, 0));
    assert(!sf_enqueue(&q, true, true, false, 7, 7, 0, in, sizeof in, 0));
    assert(!sf_enqueue(&q, true, true, true, 7, 6, 0, in, sizeof in, 0));
    assert(!sf_enqueue(&q, true, true, true, 0, 0, 0, in, sizeof in, 0));
    assert(!sf_enqueue(&q, true, true, true, 7, 7, 0, in, sizeof in - 1, 0));
    assert(!sf_enqueue(&q, true, true, true, 7, 7, 0, in, sizeof in + 1, 0));
    for (int i = 0; i < SFDepth; ++i) {
        in[0] = i + 1;
        in[959] = -in[0];
        assert(sf_enqueue(&q, true, true, true, 7, 7, i, in, sizeof in, i));
    }
    assert(!sf_enqueue(&q, true, true, true, 7, 7, SFDepth, in, sizeof in, SFDepth));
    sf_play(&q, out, SFFrames + 1, SFDepth);
    assert(out[0] == 1 && out[959] == -1 && out[960] == 2);
    assert(!sf_enqueue(&q, true, true, true, 7, 7, SFDepth - 1, in, sizeof in, SFDepth));
    assert(!sf_enqueue(&q, true, true, true, 7, 7, 1, in, sizeof in, SFDepth));
    sf_play(&q, out, SFFrames, SFDepth);
    assert(out[958] == -2 && out[959] == 3);
    memset(out, 1, sizeof out);
    sf_play(&q, out, SFFrames + 1, SFDepth * SFPacketNS + 1);
    for (int i = 0; i <= SFFrames; ++i) assert(out[i] == 0);
    assert(!sf_read_slot(&q));
}

static void speaker_delay(void) {
    SFPlaybackClock clock = {.arrival = 4000000000};
    SFQueue q = {0};
    int16_t in[SFFrames] = {827, 901}, out[SFFrames];
    // Distinct host and handset clock origins. A delayed first read and
    // the rest of its backlog don't get a new playback budget at arrival.
    assert(!sf_speaker_arrival(&clock, 1000000000, 4350000000));
    assert(!sf_speaker_arrival(&clock, 1020000000, 4350000000));
    assert(sf_speaker_arrival(&clock, 1320000000, 4350000000));
    assert(!sf_speaker_arrival(&clock, 1320000000, 4350000001));
    assert(!sf_speaker_arrival(&clock, 1340000000, 4700000000));
    assert(sf_speaker_arrival(&clock, 1660000000, 4700000000));
    assert(sf_enqueue(&q, true, true, true, 7, 7, clock.local, in, sizeof in, 4700000000));
    sf_play(&q, out, 1, clock.local + SFPlaybackBudgetNS);
    assert(out[0] == 827);
    sf_play(&q, out, 1, clock.local + SFPlaybackBudgetNS + 1);
    assert(out[0] == 0 && !sf_read_slot(&q));
    assert(!sf_enqueue(&q, true, true, true, 7, 7, 5000000000, in, sizeof in, 4900000000));
    assert(!sf_enqueue(&q, true, true, true, 7, 7, 5000000000, in, sizeof in, 5060000001));
    // A new grant has its own epoch, including a sender clock ahead of ours.
    clock = (SFPlaybackClock){.arrival = 10};
    for (uint64_t i = 1; i <= 6000; ++i)
        assert(sf_speaker_arrival(&clock, UINT64_C(1000000000000) + i * SFPacketNS,
                                 10 + i * (SFPacketNS + 15000)));
    assert(!sf_speaker_arrival(&clock, clock.source + SFPacketNS, clock.arrival + 100000000));
}

static void camera(void) {
    SFCameraFormat target = {1280, 720, 15, true};
    assert(sf_camera_valid(target));
    assert(sf_camera_mode(target, 1280, 720));
    assert(sf_camera_mode(target, 1920, 1080));
    assert(!sf_camera_mode(target, 640, 360));   // no upscale
    assert(!sf_camera_mode(target, 1920, 1440)); // no stretch
    assert(!sf_camera_mode(target, 720, 1280));
    assert(!sf_camera_valid((SFCameraFormat){1920, 1200, 30, false}));
    assert(!sf_camera_valid((SFCameraFormat){640, 479, 30, false}));
    assert(!sf_camera_valid((SFCameraFormat){640, 480, 0, false}));
    assert(!sf_camera_valid((SFCameraFormat){640, 480, 61, false}));
    assert(sf_picture_fresh(100, 250000099));
    assert(!sf_picture_fresh(100, 250000100));
    assert(!sf_picture_fresh(100, 99));
    assert(sf_picture_fresh(UINT64_MAX - 20, UINT64_MAX));
    assert(!sf_picture_follows(0, 1, false));  // No reference at startup.
    assert(sf_picture_follows(0, 2, true));    // First picture arrived too late.
    assert(sf_picture_follows(2, 3, false));
    assert(!sf_picture_follows(2, 4, false));  // AUX refused picture 3.
    assert(sf_picture_follows(2, 5, true));
    assert(!sf_picture_follows(5, 4, true));   // Late completion of an older IDR.
    assert(sf_picture_follows(5, 6, false));
}

static void framing(void) {
    uint8_t dst[64];
    const uint8_t avcc[] = {0,0,0,1,0x06, 0,0,0,2,0x65,0x42};
    const uint8_t expected[] = {0,0,0,1,0x67, 0,0,0,1,0x68, 0,0,0,1,0x06, 0,0,0,1,0x65,0x42};
    size_t prefix = 0, n;
    unsigned seen = 0;
    bool idr;
    assert(sf_parameter(dst, sizeof dst, &prefix, expected + 4, 1, &seen) && seen == 1);
    assert(!sf_parameter(dst, 9, &prefix, expected + 9, 1, &seen));
    assert(sf_parameter(dst, sizeof dst, &prefix, expected + 9, 1, &seen) && seen == 3);
    assert(sf_annex(avcc, sizeof avcc, 4, dst + prefix, sizeof dst - prefix, &n, &idr));
    assert(idr && n + prefix == sizeof expected && !memcmp(dst, expected, sizeof expected));
    assert(sf_annex((uint8_t[]){1,0x41}, 2, 1, dst, 5, &n, &idr) && !idr && n == 5);
    assert(sf_annex((uint8_t[]){0,1,0x65}, 3, 2, dst, 5, &n, &idr) && idr);
    assert(!sf_annex(avcc, 0, 4, dst, sizeof dst, &n, &idr));
    assert(!sf_annex(avcc, 3, 4, dst, sizeof dst, &n, &idr));
    assert(!sf_annex(avcc, sizeof avcc - 1, 4, dst, sizeof dst, &n, &idr));
    assert(!sf_annex(avcc, sizeof avcc, 3, dst, sizeof dst, &n, &idr));
    assert(!sf_annex(avcc, sizeof avcc, 4, dst, 10, &n, &idr));
    assert(!sf_annex(avcc, 2, 1, dst, sizeof dst, &n, &idr));
    assert(!sf_annex((uint8_t[]){1,0xff}, 2, 1, dst, sizeof dst, &n, &idr));

    prefix = seen = 0;
    const uint8_t hevc[] = {0x40,1,0x81, 0x42,1,0x82, 0x44,1,0x83};
    const uint8_t hvcc[] = {0,3,0x26,1,0x80};
    const uint8_t restart[] = {0,0,0,1,0x40,1,0x81, 0,0,0,1,0x42,1,0x82,
                               0,0,0,1,0x44,1,0x83, 0,0,0,1,0x26,1,0x80};
    for (unsigned i = 0; i < sizeof hevc; i += 3)
        assert(sf_video_parameter(true, dst, sizeof dst, &prefix, hevc+i, 3, &seen));
    assert(seen == 7);
    assert(sf_video_annex(true, hvcc, sizeof hvcc, 2, dst+prefix, sizeof dst-prefix, &n, &idr));
    assert(idr && n + prefix == sizeof restart && !memcmp(dst, restart, sizeof restart));
    assert(sf_video_annex(true, (uint8_t[]){3,2,1,0x80}, 4, 1, dst, sizeof dst, &n, &idr) && !idr);
    assert(!sf_video_annex(true, (uint8_t[]){1,0x28}, 2, 1, dst, sizeof dst, &n, &idr));
    assert(!sf_video_annex(true, (uint8_t[]){2,0x28,0}, 3, 1, dst, sizeof dst, &n, &idr));
}

static void opus(void) {
    assert(sf_opus_quantum((uint8_t[]){0xf8,0xff,0xfe}, 3)); // 20 ms silence
    assert(sf_opus_quantum((uint8_t[]){0x78}, 1));           // 20 ms hybrid
    assert(sf_opus_quantum((uint8_t[]){0xf1}, 1));           // 2 x 10 ms
    assert(sf_opus_quantum((uint8_t[]){0xe3,8}, 2));         // 8 x 2.5 ms
    assert(!sf_opus_quantum((uint8_t[]){0xf0}, 1));          // 10 ms
    assert(!sf_opus_quantum((uint8_t[]){0xf9}, 1));          // 40 ms
    assert(!sf_opus_quantum((uint8_t[]){0xe3}, 1));          // missing count
    assert(!sf_opus_quantum(NULL, 0));
}

int main(void) {
    grants();
    capture();
    playback();
    speaker_delay();
    camera();
    framing();
    opus();
    puts("AppleMedia: grants, packet timing, bounded playback and camera recovery passed");
}
