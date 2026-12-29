// The launcher alone holds the libvirt connection. This process can only
// read snapshots in its private tmpfs directory and encode to SSH stdout.
#include "encoder.hpp"
#include <drm_fourcc.h>
#include <glib.h>
#include <linux/magic.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <fcntl.h>
#include <poll.h>
#include <unistd.h>
#include <algorithm>
#include <cerrno>
#include <charconv>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <string_view>
extern "C" {
#include <libavutil/intreadwrite.h>
}

namespace {
constexpr int padding = 64; // libswscale SIMD loads may run past the last pixel.

GMappedFile *snapshot(int sync) {
    char token = 0;
    if (write(sync, &token, 1) != 1 || read(sync, &token, 1) != 1)
        throw std::runtime_error("VM capture disconnected");
    int fd = open("primary.ppm", O_RDWR | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    struct stat info{};
    if (fd < 0 || fstat(fd, &info) || !S_ISREG(info.st_mode) || info.st_uid != geteuid() ||
        info.st_nlink != 1 || info.st_size < 11 || info.st_size > sf::desktop_max_pixels * 3 + 64 ||
        unlink("primary.ppm") || ftruncate(fd, info.st_size + padding)) {
        if (fd >= 0) close(fd);
        throw std::runtime_error("Invalid VM snapshot file");
    }
    auto *mapped = g_mapped_file_new_from_fd(fd, false, nullptr);
    close(fd);
    if (!mapped) throw std::runtime_error("Cannot map VM snapshot");
    return mapped;
}

sf::Image image(GMappedFile *file) {
    // Parse QEMU's binary PPM, not arbitrary Netpbm input. Never consume
    // whitespace from the raster: the first RGB byte may itself be a newline.
    std::string_view data(g_mapped_file_get_contents(file), g_mapped_file_get_length(file) - padding);
    auto take = [&](std::string_view token) {
        if (data.substr(0, token.size()) != token) throw std::runtime_error("Invalid VM snapshot header");
        data.remove_prefix(token.size());
    };
    auto dimension = [&](int limit) {
        int value;
        auto result = std::from_chars(data.data(), data.data() + data.size(), value);
        if (result.ec != std::errc() || value < 2 || value > limit)
            throw std::runtime_error("Unsupported VM snapshot dimensions");
        data.remove_prefix(result.ptr - data.data());
        return value;
    };
    take("P6\n");
    int width = dimension(sf::desktop_max_width);
    take(" ");
    int height = dimension(sf::desktop_max_height);
    if (width * height > sf::desktop_max_pixels)
        throw std::runtime_error("Unsupported VM snapshot dimensions");
    take("\n255\n");
    if (data.size() != size_t(width) * height * 3) throw std::runtime_error("Invalid VM snapshot size");
    return {width, height, width * 3, DRM_FORMAT_BGR888, reinterpret_cast<const uint8_t *>(data.data())};
}

void serve(int sync, const sf::EncoderOptions& options) {
    struct statfs fs{};
    if (statfs(".", &fs) || fs.f_type != TMPFS_MAGIC)
        throw std::runtime_error("VM mirror requires a tmpfs runtime directory");
    std::atomic<bool> stopping{false};
    sf::QemuEncoder encoder(STDOUT_FILENO, stopping, options);
    sf::QemuRate rate(options.low_bandwidth);
    sf::QemuFlight flight(rate.fps);
    const int interval = options.low_bandwidth ? sf::low_interval_us : 41667;
    g_autoptr(GMappedFile) previous = nullptr;
    sf::Image last{};
    uint8_t record[7];
    size_t used = 0;
    int idle = 0;
    int64_t next = 0;
    for (;;) {
        const auto now = g_get_monotonic_time();
        const auto delay = std::max(next - now, flight.delay(now));
        pollfd input{STDIN_FILENO, POLLIN, 0};
        if (poll(&input, 1, (delay + 999) / 1000) < 0) {
            if (errno == EINTR) continue;
            throw std::runtime_error("Cannot poll VM delivery feedback");
        }
        if (input.revents) {
            auto n = read(input.fd, record + used, sizeof record - used);
            if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
            if (n <= 0) return;
            if ((used += n) == sizeof record) {
                used = 0;
                // No guest input path, even for an unexpected input grant.
                if (!rate.record(record) && record[0] == 25 && !AV_RB16(record + 5))
                    flight.presented(AV_RB32(record + 1), g_get_monotonic_time());
            }
            if (delay) continue;
        }
        const auto start = g_get_monotonic_time();
        g_autoptr(GMappedFile) current = snapshot(sync);
        auto frame = image(current);
        if (frame.width != last.width || frame.height != last.height ||
            memcmp(frame.pixels, last.pixels, size_t(frame.stride) * frame.height)) {
            flight.start(start);
            flight.encoded(encoder.frame(frame, rate), rate.kbps());
            last = frame;
            std::swap(previous, current);
            idle = 0;
        } else {
            if (encoder.refinement() && start >= encoder.refinement()) {
                flight.start(start);
                flight.encoded(encoder.refine(rate), rate.kbps());
            }
            idle = std::min(6, idle + 1);
        }
        // At most 24 Hz (15 on low bandwidth) in motion, 4 Hz at rest.
        // No catch-up burst after a blocked encode/write.
        next = start + std::min(250000, interval << std::max(0, idle - 3));
    }
}
}

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--probe-text-clarity")) return sf::probe_text_clarity();
    sf::EncoderOptions options;
    if (argc < 2 || !options.parse(argc - 2, argv + 2) || prctl(PR_SET_PDEATHSIG, SIGTERM)) return 1;
    int sync;
    auto end = argv[1] + strlen(argv[1]);
    auto parsed = std::from_chars(argv[1], end, sync);
    if (parsed.ec != std::errc() || parsed.ptr != end || sync < 3) return 1;
    try {
        serve(sync, options);
        return 0;
    } catch (const std::exception& e) {
        fprintf(stderr, "Screenferry: %s\n", e.what());
        return 1;
    }
}
