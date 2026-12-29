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
    explicit Head(bool low_bandwidth = false) : rate(low_bandwidth) {}
    ~Head() { close(fd); }

    void request(uint32_t bps, uint16_t reserved = 0) {
        uint8_t record[7] = {24};
        AV_WB32(record + 1, bps);
        AV_WB16(record + 5, reserved);
        const bool consumed = rate.record(record);
        assert(consumed);
    }

    // Repeat the same high-entropy workload. Allow VBV to settle, then count
    // one second of payload at the encoder's nominal cadence, not wall time.
    double measure(int width, int height, bool resize = false) {
        std::vector<uint32_t> pixels(width * height);
        sf::Image image{width, height, width * 4, DRM_FORMAT_XRGB8888,
                        reinterpret_cast<const uint8_t *>(pixels.data())};
        std::mt19937 noise(42);
        size_t bytes = 0;
        const int warmup = rate.fps + 6; // more than two VBV windows, off the 30-frame IDR cadence
        for (int i = 0; i < warmup + rate.fps; ++i) {
            for (auto& pixel : pixels) pixel = noise();
            lseek(fd, 0, SEEK_SET);
            encoder.frame(image, rate);
            const off_t offset = first ? 12 : 0;
            const auto payload = lseek(fd, 0, SEEK_CUR) - offset - 12;
            if (first) {
                uint8_t dimensions[4];
                assert(pread(fd, dimensions, sizeof dimensions, 0) == sizeof dimensions);
                assert(AV_RB16(dimensions) == width && AV_RB16(dimensions + 2) == height);
            }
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

    // A rejected idle correction never reached the receiver. Its ACK
    // number belongs to the next real frame, even after a lost report.
    sf::QemuFlight repair;
    repair.start(0);
    repair.presented(1, 1000);
    repair.start(300000);
    repair.encoded(0, 40000);
    repair.start(310000);
    repair.encoded(1000, 40000);
    repair.presented(2, 311000);
    repair.start(312000);
    assert(!repair.delay(313000));

    sf::QemuFlight distant;
    distant.start(0);
    distant.presented(1, 300000);
    for (int i = 0; i < 19; ++i) {
        assert(!distant.delay(300000 + i * 16667));
        distant.start(300000 + i * 16667);
    }
    assert(distant.delay(620000));

    Head tether(true);
    sf::QemuFlight paced(tether.rate.fps);
    assert(!paced.delay(0));
    paced.start(0);
    assert(paced.delay(66000) == 667); // even before feedback
    paced.presented(1, 17000);
    assert(paced.delay(17000) == 49667); // a fast ACK cannot remove the cap
    assert(!paced.delay(66667));
    paced.start(66667);
    assert(!paced.delay(133334));
    paced.start(133334);
    assert(paced.delay(200001) == 133333); // two pictures in flight at 15 Hz
    assert(!paced.delay(333334)); // final picture after a lost ACK
    paced.start(500000);
    paced.presented(4, 501000);
    assert(paced.delay(501000) == 65667); // no catch-up burst

    // An oversized IDR is not one ordinary frame of credit. Even a fast
    // ACK (or a lost ACK probe) must not queue deltas behind it.
    sf::QemuFlight costly(15);
    costly.start(0);
    costly.encoded(25000, 500);
    costly.presented(1, 10000);
    assert(costly.delay(10000) == 390000);
    assert(!costly.delay(400000));
    costly.start(400000);
    costly.encoded(1000, 500);
    assert(costly.delay(400000) == 66667);
    costly.start(466667);
    costly.encoded(25000, 500);
    assert(costly.delay(666667) == 200000);
    costly.start(866667);
    costly.encoded(500, 500);
    assert(costly.delay(1066667) == 200000);
    costly.presented(4, 1066667);
    assert(!costly.delay(1066667));

    assert(sf::supported_rate(15, 1000) && sf::supported_rate(15, 4000));
    assert(!sf::supported_rate(15, 999) && !sf::supported_rate(15, 4001));
    assert(!sf::supported_rate(30, 4000) && !sf::supported_rate(60, 4000));
    assert(!sf::supported_rate(15, 40000) && !sf::supported_rate(14, 4000));

    const double metered = tether.measure(512, 288);
    tether.request(21345789);
    assert(tether.rate.kbps() == 2134);
    tether.request(5000000);
    assert(tether.rate.kbps() == 500);
    tether.request(10000000);
    tether.request(4999999);
    tether.request(40000001);
    tether.request(40000000, 1);
    assert(tether.rate.kbps() == 1000);
    const double congested = tether.measure(512, 288);
    tether.request(40000000);
    assert(tether.rate.kbps() == 4000);
    const double restored = tether.measure(480, 270, true);
    std::printf("Tether Mbps: initial %.2f, congested %.2f, resized/recovered %.2f\n",
                metered, congested, restored);
    for (double limited : {metered, restored}) assert(limited > 2.5 && limited < 4.6);
    assert(congested > .5 && congested < 1.4);

    Head a, b;
    const uint8_t key[7] = {17, 0, 30};
    assert(!a.rate.record(key));
    const double initial = a.measure(512, 288);
    a.request(21345789);
    assert(a.rate.kbps() == 21345);
    a.request(750000);
    assert(a.rate.kbps() == 750);
    a.request(10000000);
    a.request(40000001);
    a.request(499999);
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
