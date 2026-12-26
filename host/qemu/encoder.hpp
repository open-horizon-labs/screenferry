#pragma once
#include "fast/pipeline.hpp"
#include <array>
#include <atomic>
#include <x264.h>

struct AVFrame;
struct SwsContext;

namespace sf {
// One mailbox per attachment. The control thread never waits for the encoder.
class QemuRate {
public:
    static constexpr int ceiling_kbps = 40000;
    // Consume rate records (including malformed ones), not guest input.
    bool record(const uint8_t *seven);
    int kbps() const { return requested.load(std::memory_order_relaxed); }

private:
    std::atomic<int> requested{ceiling_kbps};
};

// Per attachment, under the snapshot lock. No pacing until the relay
// confirms an actual presentation. Times are local monotonic microseconds.
class QemuFlight {
    std::array<int64_t, 128> starts{};
    uint32_t sent = 0, shown = 0;
    int64_t best = 500000;
    unsigned window = 0;

public:
    void start(int64_t now) { starts[sent++ % starts.size()] = now; }
    void presented(uint32_t sequence, int64_t now);
    int64_t delay(int64_t now) const;
};

class QemuEncoder {
    int output_fd;
    const std::atomic<bool> &stopping;
    void send_bytes(const uint8_t *data, size_t size);
    int width = 0, height = 0;
    uint32_t fourcc = 0;
    SwsContext *sws = nullptr;
    AVFrame *source = nullptr, *nv12 = nullptr;
    x264_t *codec = nullptr;
    x264_picture_t picture{};
    int applied_kbps = 0;

    void close();
    void open(const Image& image, int encoded_width, int encoded_height);
    void convert(const Image& image);

public:
    QemuEncoder(int fd, const std::atomic<bool> &stopping) : output_fd(fd), stopping(stopping) {}
    QemuEncoder(const QemuEncoder&) = delete;
    QemuEncoder& operator=(const QemuEncoder&) = delete;
    ~QemuEncoder() { close(); }

    // One damaged scanout in, one complete Annex B access unit on stdout.
    void frame(const Image& image, const QemuRate& rate);
};
}
