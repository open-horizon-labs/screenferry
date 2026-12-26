#include "../host/qemu/encoder.hpp"
#include <cassert>
#include <cstdio>
#include <drm_fourcc.h>
#include <libavutil/intreadwrite.h>
#include <random>
#include <sys/mman.h>
#include <unistd.h>

namespace {
struct Head {
    int fd = memfd_create("qemu-rate", MFD_CLOEXEC);
    std::atomic<bool> stopped{false};
    sf::QemuRate rate;
    sf::QemuEncoder encoder{fd, stopped};
    bool first = true;
    ~Head() { close(fd); }

    void request(uint32_t bps, uint16_t reserved = 0) {
        uint8_t record[7] = {24};
        AV_WB32(record + 1, bps);
        AV_WB16(record + 5, reserved);
        const bool consumed = rate.record(record);
        assert(consumed);
    }

    // Repeat the same high-entropy workload. Allow VBV to settle, then count
    // one second of payload at the encoder's nominal 60 Hz, not wall time.
    double measure(int width, int height, bool resize = false) {
        std::vector<uint32_t> pixels(width * height);
        sf::Image image{width, height, width * 4, DRM_FORMAT_XRGB8888,
                        reinterpret_cast<const uint8_t *>(pixels.data())};
        std::mt19937 noise(42);
        size_t bytes = 0;
        constexpr int warmup = 66; // more than two VBV windows, off the 30-frame IDR cadence
        for (int i = 0; i < warmup + 60; ++i) {
            for (auto& pixel : pixels) pixel = noise();
            lseek(fd, 0, SEEK_SET);
            encoder.frame(image, rate);
            const off_t offset = first ? 12 : 0;
            const auto payload = lseek(fd, 0, SEEK_CUR) - offset - 12;
            if (!i) {
                uint8_t packet[17];
                const auto n = pread(fd, packet, sizeof packet, offset);
                assert(n == sizeof packet && AV_RB32(packet) == payload);
                assert(AV_RB32(packet + 12) == 1);
                // The rate changes land between periodic keyframes: a new
                // SPS instead of a P slice here would reveal a codec restart.
                assert((packet[16] & 31) == (first || resize ? 7 : 1));
            }
            first = false;
            if (i >= warmup) bytes += payload;
        }
        return bytes * 8 / 1e6;
    }
};
}

int main() {
    sf::QemuFlight flight;
    for (int i = 0; i < 150; ++i) {
        assert(!flight.delay(i * 17000)); // legacy viewer, no render reports
        flight.start(i * 17000);
    }
    constexpr int t = 150 * 17000;
    flight.presented(1, t);     // expired
    flight.presented(151, t);   // never sent
    assert(!flight.delay(t));
    flight.presented(150, t);   // 17 ms: two frames of transit, one extra
    for (int i = 0; i < 3; ++i) {
        assert(!flight.delay(t + i * 17000));
        flight.start(t + i * 17000);
    }
    flight.presented(149, t + 40000);
    flight.presented(150, t + 40000);
    assert(flight.delay(t + 40000) == 194000);
    assert(!flight.delay(t + 234000));
    flight.start(t + 234000);
    flight.presented(152, t + 235000); // cumulative, late; cannot inflate window
    assert(!flight.delay(t + 235000));
    flight.start(t + 235000);
    assert(flight.delay(t + 236000));
    flight.presented(155, t + 237000);
    assert(!flight.delay(t + 237000));

    sf::QemuFlight distant;
    distant.start(0);
    distant.presented(1, 300000);
    for (int i = 0; i < 19; ++i) {
        assert(!distant.delay(300000 + i * 16667));
        distant.start(300000 + i * 16667);
    }
    assert(distant.delay(620000));

    Head a, b;
    const uint8_t key[7] = {17, 0, 30};
    assert(!a.rate.record(key));
    const double initial = a.measure(512, 288);
    a.request(21345789);
    assert(a.rate.kbps() == 21345);
    a.request(10000000);
    a.request(40000001);
    a.request(9999999);
    a.request(40000000, 1);
    a.request(40000000, 256);
    assert(a.rate.kbps() == 10000);
    const double low = a.measure(512, 288);
    const double other = b.measure(512, 288);
    const double resized = a.measure(480, 270, true);
    a.request(40000000);
    const double recovered = a.measure(480, 270);
    std::printf("Mbps: default %.2f, low %.2f, peer %.2f, resized %.2f, recovered %.2f\n",
                initial, low, other, resized, recovered);
    for (double high : {initial, other, recovered}) assert(high > 28 && high < 45);
    for (double limited : {low, resized}) assert(limited > 6 && limited < 13);
}
