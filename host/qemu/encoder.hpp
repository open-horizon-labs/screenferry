#pragma once
#include "fast/pipeline.hpp"
#include "offload.hpp"
#include <array>
#include <atomic>
#include <vector>
#include <x264.h>

struct AVFrame;
struct SwsContext;

namespace sf {
struct EncoderOptions {
    bool hevc = false, low_bandwidth = false, text_clarity = false;
    bool parse(int count, char **args);
};

int probe_text_clarity();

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
        // An optional correction can be discarded before writing any bytes.
        // The receiver counts only pictures it actually received.
        if (!bytes) {
            --sent;
            return;
        }
        const auto start = starts[(sent - 1) % starts.size()];
        const int64_t due = start + (int64_t(bytes) * 8000 + kbps - 1) / kbps;
        if (due > next) next = due;
    }
    void presented(uint32_t sequence, int64_t now);
    int64_t delay(int64_t now) const;
};

// Union of the validated window updates since the last encoded picture.
// A pending full frame (including a resize) always wins over later tiles.
struct WindowDamage {
    static constexpr int tile_width = 128, tile_height = 32;
    static_assert(desktop_max_width <= 64 * tile_width);
    std::array<uint64_t, (desktop_max_height + tile_height - 1) / tile_height> rows{};
    bool full = false;

    void add(int x, int y, int w, int h);
};

// One full-range SMPTE 170M stream per viewer. SFV1 accepts NV12 only;
// text clarity goes directly from captured RGB to software I444.
class QemuEncoder {
    int output_fd;
    const std::atomic<bool> &stopping;
    const bool text_clarity;
    Offload offload;
    int width = 0, height = 0;
    x264_t *codec = nullptr;
    x264_picture_t picture{};
    int applied_kbps = 0;
    int64_t refine_at = 0;
    int64_t encoded_at = 0;
    std::vector<float> motion_offsets, still_offsets;

    void send_bytes(const uint8_t *data, size_t size);
    int encode(int w, int h, uint8_t *const planes[], const int strides[], const QemuRate& rate,
               bool refining = false);

    int source_width = 0, source_height = 0;
    uint32_t fourcc = 0;
    SwsContext *sws = nullptr;
    SwsContext *tile_sws = nullptr, *edge_sws = nullptr;
    AVFrame *source = nullptr, *converted = nullptr;

    void close();
    void open(const Image& image, int encoded_width, int encoded_height);
    void convert(const Image& image);
    bool convert_tiles(const Image& image, const WindowDamage& damage);

public:
    QemuEncoder(int fd, const std::atomic<bool>& stop, const EncoderOptions& options = {})
        : output_fd(fd), stopping(stop), text_clarity(options.text_clarity), offload(options.hevc) {}
    QemuEncoder(const QemuEncoder&) = delete;
    QemuEncoder& operator=(const QemuEncoder&) = delete;
    ~QemuEncoder() {
        close();
        if (codec) x264_encoder_close(codec);
    }

    // One damaged scanout in, one complete Annex B access unit on stdout.
    // Return its size so the producer can coalesce damage before encoding.
    int frame(const Image& image, const QemuRate& rate, const WindowDamage *damage = nullptr);
    // Monotonic microseconds, zero when there is no outstanding correction.
    int64_t refinement() const { return refine_at; }
    // The display packet carries the low 48 bits of this monotonic time.
    int64_t encodedAt() const { return encoded_at; }
    int refine(const QemuRate& rate);
    // SFNB already carries tightly packed NV12. Borrow it without conversion.
    int frame_nv12(int w, int h, uint8_t *pixels, const QemuRate& rate);
};
}
