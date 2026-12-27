#include "encoder.hpp"
#include <brotli/decode.h>
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <unistd.h>
extern "C" {
#include <libavutil/intreadwrite.h>
}

namespace {
// Only EOF on a frame boundary is a normal end of the guest session.
bool read_exact(uint8_t *data, size_t size, bool boundary = false) {
    while (size) {
        ssize_t n = read(STDIN_FILENO, data, size);
        if (n < 0 && errno == EINTR) continue;
        if (!n && boundary) return false;
        if (n <= 0) throw std::runtime_error("Incomplete SFNB frame");
        boundary = false;
        data += n;
        size -= n;
    }
    return true;
}
}

int main(int argc, char **argv) {
    const bool hevc = argc == 2 && !std::strcmp(argv[1], "--hevc");
    if (argc != 1 && !hevc) return 1;
    std::signal(SIGPIPE, SIG_IGN);
    try {
        const std::atomic<bool> stopping{false};
        sf::Nv12Stream stream(STDOUT_FILENO, stopping, 30, hevc);
        std::unique_ptr<uint8_t[]> pixels, delta, block;
        size_t capacity = 0, block_capacity = 0;
        int width = 0, height = 0;
        uint8_t header[12];
        while (read_exact(header, sizeof header, true)) {
            const int w = AV_RB16(header + 4), h = AV_RB16(header + 6);
            if (std::memcmp(header, "SFNB", 4) || !sf::Offload::supported(w, h) || h > 2304)
                throw std::runtime_error("Invalid SFNB header");
            const size_t luma = size_t(w) * h, bytes = luma + luma / 2;
            const size_t compressed = AV_RB32(header + 8);
            if (!compressed || compressed > bytes + 65536)
                throw std::runtime_error("Invalid SFNB length");
            if (bytes > capacity) {
                pixels.reset(new uint8_t[bytes]);
                delta.reset(new uint8_t[bytes]);
                capacity = bytes;
            }
            if (compressed > block_capacity) {
                block_capacity = bytes + 65536;
                block.reset(new uint8_t[block_capacity]);
            }
            read_exact(block.get(), compressed);
            const bool reset = width != w || height != h;
            size_t decoded = bytes;
            if (BrotliDecoderDecompress(compressed, block.get(), &decoded, reset ? pixels.get() : delta.get())
                    != BROTLI_DECODER_RESULT_SUCCESS || decoded != bytes)
                throw std::runtime_error("Invalid SFNB block");
            if (!reset)
                for (size_t i = 0; i < bytes; ++i) pixels[i] ^= delta[i];
            width = w;
            height = h;
            stream.frame(w, h, pixels.get(), w, pixels.get() + luma, w, sf::QemuRate::ceiling_kbps);
        }
    } catch (const std::exception& e) {
        std::fprintf(stderr, "Window filter: %s\n", e.what());
        return 1;
    }
}
