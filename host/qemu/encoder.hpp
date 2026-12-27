#pragma once
#include "fast/pipeline.hpp"
#include "offload.hpp"
#include <array>
#include <atomic>
#include <x264.h>

struct AVFrame;
struct SwsContext;

namespace sf {
struct EncoderOptions {
    bool hevc = false, low_bandwidth = false;
    bool parse(int count, char **args);
};

// One mailbox per attachment. The control thread never waits for the encoder.
class QemuRate {
public:
    const int fps;
    explicit QemuRate(bool low_bandwidth = false, int normal_fps = 60)
        : fps(low_bandwidth ? low_fps : normal_fps), requested(ceiling_kbps(fps)) {}
    // Consume rate records (including malformed ones), not guest input.
    bool record(const uint8_t *seven);
    int kbps() const { return requested.load(std::memory_order_relaxed); }

private:
    std::atomic<int> requested;
};

// Per attachment, under the snapshot lock. The low-bandwidth cadence
// applies even before the first render ACK. Times are monotonic microseconds.
class QemuFlight {
    const int fps;
    int64_t next = 0;
    std::array<int64_t, 128> starts{};
    uint32_t sent = 0, shown = 0;
    int64_t best = 500000;
    unsigned window = 0;

public:
    explicit QemuFlight(int fps = 60) : fps(fps) {}
    void start(int64_t now) {
        starts[sent++ % starts.size()] = now;
        if (fps == low_fps) next = now + low_interval_us;
    }
    // Charge the actual access unit, not the encoder's nominal frame size.
    // While the relay meters it out, keep replacing the pending raw scanout.
    void encoded(int bytes, int kbps) {
        const auto start = starts[(sent - 1) % starts.size()];
        const int64_t due = start + (int64_t(bytes) * 8000 + kbps - 1) / kbps;
        if (due > next) next = due;
    }
    void presented(uint32_t sequence, int64_t now);
    int64_t delay(int64_t now) const;
};

// Full-range SMPTE 170M NV12, borrowed until frame() returns. The hardware
// and software paths share a single viewer stream, even across mode changes.
class Nv12Stream {
    int output_fd;
    const std::atomic<bool> &stopping;
    Offload offload;
    int width = 0, height = 0;
    x264_t *codec = nullptr;
    x264_picture_t picture{};
    int applied_kbps = 0;

    void send_bytes(const uint8_t *data, size_t size);
    void open_software(int fps);

public:
    Nv12Stream(int fd, const std::atomic<bool>& stop, bool hevc)
        : output_fd(fd), stopping(stop), offload(hevc) {}
    ~Nv12Stream() { if (codec) x264_encoder_close(codec); }

    int frame(int w, int h, uint8_t *y, int y_stride, uint8_t *uv, int uv_stride, const QemuRate& rate);
};

class QemuEncoder {
    Nv12Stream stream;
    int width = 0, height = 0;
    uint32_t fourcc = 0;
    SwsContext *sws = nullptr;
    AVFrame *source = nullptr, *nv12 = nullptr;

    void close();
    void open(const Image& image, int encoded_width, int encoded_height);
    void convert(const Image& image);

public:
    QemuEncoder(int fd, const std::atomic<bool> &stopping, bool hevc = false)
        : stream(fd, stopping, hevc) {}
    QemuEncoder(const QemuEncoder&) = delete;
    QemuEncoder& operator=(const QemuEncoder&) = delete;
    ~QemuEncoder() { close(); }

    // One damaged scanout in, one complete Annex B access unit on stdout.
    // Return its size so the producer can coalesce damage before encoding.
    int frame(const Image& image, const QemuRate& rate);
};
}
