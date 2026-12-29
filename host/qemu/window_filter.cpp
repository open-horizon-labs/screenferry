#include "encoder.hpp"
#include "receiver_timing.hpp"
#include <brotli/decode.h>
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <drm_fourcc.h>
#include <memory>
#include <poll.h>
#include <stdexcept>
#include <unistd.h>
extern "C" {
#include <libavutil/intreadwrite.h>
#include <libavutil/time.h>
}

namespace {
void apply_regions(const uint8_t *block, size_t compressed, uint8_t *scratch, uint8_t *pixels,
                   int width, int height, sf::WindowDamage& damage) {
    // Bound the whole expansion, including headers. Require exactly one
    // Brotli stream: the one-shot API doesn't report unused input.
    auto *decoder = BrotliDecoderCreateInstance(nullptr, nullptr, nullptr);
    if (!decoder) throw std::bad_alloc();
    size_t available = size_t(width) * height * 4;
    auto *end = scratch;
    const auto result = BrotliDecoderDecompressStream(decoder, &compressed, &block, &available, &end, nullptr);
    BrotliDecoderDestroyInstance(decoder);
    if (result != BROTLI_DECODER_RESULT_SUCCESS || compressed || end == scratch)
        throw std::runtime_error("Invalid window region block");

    int count = 0;
    while (scratch != end) {
        if (++count > 256 || end - scratch < 8) throw std::runtime_error("Invalid window region header");
        const int x = AV_RB16(scratch), y = AV_RB16(scratch + 2);
        const int w = AV_RB16(scratch + 4), h = AV_RB16(scratch + 6);
        scratch += 8;
        if (!w || !h || x + w > width || y + h > height || end - scratch < w * h * 4)
            throw std::runtime_error("Invalid window region");
        for (int row = y; row < y + h; ++row) {
            std::memcpy(pixels + (row * width + x) * 4, scratch, w * 4);
            scratch += w * 4;
        }
        damage.add(x, y, w, h);
    }
}

// Only EOF on a frame boundary is a normal end of the guest session.
template<class Wait>
bool read_exact(uint8_t *data, size_t size, Wait& wait, bool boundary = false) {
    while (size) {
        wait(boundary);
        ssize_t n = read(STDIN_FILENO, data, size);
        if (n < 0 && errno == EINTR) continue;
        if (!n && boundary) return false;
        if (n <= 0) throw std::runtime_error("Incomplete window frame");
        boundary = false;
        data += n;
        size -= n;
    }
    return true;
}
}

int main(int argc, char **argv) {
    if (argc == 2 && !std::strcmp(argv[1], "--probe-text-clarity")) return sf::probe_text_clarity();
    if (argc == 2 && !std::strcmp(argv[1], "--probe-click-receipts")) {
        std::puts("CLICKS");
        return 0;
    }
    if (argc == 2 && !std::strcmp(argv[1], "--probe-window-regions")) {
        std::puts("REGIONS");
        return 0;
    }
    sf::EncoderOptions options;
    if (!options.parse(argc - 1, argv + 1)) return 1;
    std::signal(SIGPIPE, SIG_IGN);
    try {
        const std::atomic<bool> stopping{false};
        sf::QemuEncoder encoder(STDOUT_FILENO, stopping, options);
        const sf::QemuRate rate(options.low_bandwidth, 30);
        sf::Timing timing;
        if (options.text_clarity) timing.open("filter");
        int64_t sequence = 0;
        std::unique_ptr<uint8_t[]> pixels, delta, block;
        size_t capacity = 0, block_capacity = 0;
        int width = 0, height = 0;
        // Apply every delta, but only encode the latest complete image.
        // An idle or partially transmitted next frame must not strand it.
        int64_t next = 0;
        bool pending = false;
        sf::WindowDamage damage;
        auto emit = [&] {
            if (options.low_bandwidth) next = av_gettime_relative() + sf::low_interval_us;
            if (options.text_clarity) {
                // Like the VM bridge, pay for a large redraw before encoding
                // another one. Keep applying raw deltas during that interval.
                const auto start = av_gettime_relative();
                const int bytes = pending
                    ? encoder.frame({width, height, width * 4, DRM_FORMAT_XRGB8888, pixels.get()}, rate, &damage)
                    : encoder.refine(rate);
                if (pending) damage = {};
                // Delta sequence joins the guest trace. The encoder timestamp
                // joins the picture actually presented, even after coalescing.
                if (bytes && timing.enabled())
                    timing.record(pending ? 'E' : 'R',
                                  {sequence, start, encoder.encodedAt(), av_gettime_relative(), bytes});
                const auto cost = int64_t(bytes) * 8000 / rate.kbps();
                if (cost > 1000000 / rate.fps) next = start + cost;
            } else
                encoder.frame_nv12(width, height, pixels.get(), rate);
            pending = false;
        };
        auto wait = [&](bool boundary, bool eof = false) {
            while (pending || (boundary && encoder.refinement())) {
                const auto due = pending ? next : std::max(next, encoder.refinement());
                const auto remaining = due - av_gettime_relative();
                if (pending && remaining <= 0) {
                    emit();
                    continue;
                }
                // Give queued input (including EOF) priority over an idle pass.
                pollfd input{STDIN_FILENO, POLLIN, 0};
                int n = poll(&input, eof ? 0 : 1, remaining > 0 ? (remaining + 999) / 1000 : 0);
                if (n > 0) return;
                if (!n && !pending) emit();
                if (n < 0 && errno != EINTR) throw std::runtime_error("Cannot poll SFNB input");
            }
        };
        uint8_t header[12];
        while (read_exact(header, sizeof header, wait, true)) {
            if (!AV_RB32(header)) {
                // Only READY or a nonzero 15-bit press tag plus its result.
                // A receipt neither flushes pending damage nor waits for a redraw.
                const uint64_t receipt = AV_RB64(header + 4);
                if (!encoder.encodedAt() || (receipt >> 16) != 0x534643040000ULL ||
                    (receipt & 0xffff) == 1)
                    throw std::runtime_error("Invalid window click receipt");
                size_t sent = 0;
                while (sent < sizeof header) {
                    const ssize_t n = write(STDOUT_FILENO, header + sent, sizeof header - sent);
                    if (n < 0 && errno == EINTR) continue;
                    if (n <= 0) throw std::runtime_error("Cannot write window click receipt");
                    sent += n;
                }
                continue;
            }
            const auto header_at = timing.enabled() ? av_gettime_relative() : 0;
            const int w = AV_RB16(header + 4), h = AV_RB16(header + 6);
            const bool reset = width != w || height != h;
            const bool regions = options.text_clarity && !std::memcmp(header, "SFBR", 4);
            if ((regions ? reset : std::memcmp(header, options.text_clarity ? "SFBG" : "SFNB", 4)) ||
                !sf::supported_size(w, h) ||
                // x264 signals the padded macroblocks before the visible crop.
                ((w + 15) & ~15) * ((h + 15) & ~15) > sf::desktop_max_pixels)
                throw std::runtime_error("Invalid window frame header");
            const size_t luma = size_t(w) * h;
            const size_t bytes = options.text_clarity ? luma * 4 : luma + luma / 2;
            const size_t compressed = AV_RB32(header + 8);
            if (!compressed || compressed > bytes + 65536)
                throw std::runtime_error("Invalid window frame length");
            if (compressed > block_capacity) {
                block_capacity = bytes + 65536;
                block.reset(new uint8_t[block_capacity]);
            }
            read_exact(block.get(), compressed, wait);
            const auto received_at = header_at ? av_gettime_relative() : 0;
            if (bytes > capacity) {
                // libswscale SIMD loads may extend beyond the last BGRA pixel.
                pixels.reset(new uint8_t[bytes + (options.text_clarity ? 64 : 0)]);
                delta.reset(new uint8_t[bytes]);
                capacity = bytes;
            }
            if (regions) {
                apply_regions(block.get(), compressed, delta.get(), pixels.get(), w, h, damage);
            } else {
                size_t decoded = bytes;
                if (BrotliDecoderDecompress(compressed, block.get(), &decoded, reset ? pixels.get() : delta.get())
                        != BROTLI_DECODER_RESULT_SUCCESS || decoded != bytes)
                    throw std::runtime_error("Invalid window frame block");
                if (!reset)
                    for (size_t i = 0; i < bytes; ++i) pixels[i] ^= delta[i];
                if (options.text_clarity) damage.full = true;
            }
            width = w;
            height = h;
            if (header_at)
                timing.record('D', {++sequence, int64_t(compressed), header_at, received_at, av_gettime_relative()});
            if (options.low_bandwidth || options.text_clarity) pending = true;
            else emit();
        }
        wait(false, true);
    } catch (const std::exception& e) {
        std::fprintf(stderr, "Window filter: %s\n", e.what());
        return 1;
    }
}
