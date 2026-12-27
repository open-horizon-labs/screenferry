#pragma once
#include <algorithm>
#include <arpa/inet.h>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <memory>
#include <new>
#include <net/if.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <string_view>
#include <sys/socket.h>
#include <unistd.h>
#include <x264.h>
extern "C" {
#include <libavutil/intreadwrite.h>
#include <libavutil/pixfmt.h>
}

namespace sf {
// One connection and at most one outstanding frame per viewer. Never reconnect
// into a running stream: after any failure x264 owns the rest of the session.
class Offload {
    using Clock = std::chrono::steady_clock;
    using Deadline = Clock::time_point;
    int fd = -1;
    bool attempted = false;
    uint8_t previous[16]{};
    std::unique_ptr<uint8_t[]> packet;
    uint32_t capacity = 0;

    bool ready(short events, Deadline end) const {
        pollfd p{fd, events, 0};
        for (;;) {
            auto left = std::chrono::ceil<std::chrono::milliseconds>(end - Clock::now());
            if (left.count() <= 0) return false;
            int rc = poll(&p, 1, left.count());
            if (rc < 0 && errno == EINTR) continue;
            return rc > 0 && (p.revents & events);
        }
    }

    bool connect_endpoint(std::string_view endpoint) {
        auto split = endpoint.find(':');
        if (!split || split >= IFNAMSIZ) return false;
        auto device = endpoint.substr(0, split);
        if (device == "." || device == ".." || device.find_first_not_of(
                "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") != device.npos)
            return false;
        endpoint.remove_prefix(split + 1);
        split = endpoint.find(':');
        if (!split || split >= INET_ADDRSTRLEN) return false;
        char ip[INET_ADDRSTRLEN]{};
        endpoint.copy(ip, split);
        endpoint.remove_prefix(split + 1);
        uint16_t port = 0;
        const auto *end = endpoint.data() + endpoint.size();
        auto parsed = std::from_chars(endpoint.data(), end, port);
        sockaddr_in addr{};
        if (parsed.ec != std::errc{} || parsed.ptr != end || !port
            || inet_pton(AF_INET, ip, &addr.sin_addr) != 1 || !addr.sin_addr.s_addr)
            return false;
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);

        fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
        int one = 1;
        // Plaintext pixels must never take a default route if the private
        // link disappears. Bind before even initiating the TCP connection.
        if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_BINDTODEVICE, device.data(), device.size()) < 0
            || setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one) < 0)
            return false;
        if (connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof addr) == 0) return true;
        if (errno != EINPROGRESS || !ready(POLLOUT, Clock::now() + std::chrono::milliseconds(250)))
            return false;
        int error = 0;
        socklen_t length = sizeof error;
        return getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) == 0 && !error;
    }

    // A single absolute deadline covers the request and response, including
    // partial progress. Advance the scatter list without copying pixel data.
    bool transfer(iovec *parts, size_t count, bool sending, Deadline end) const {
        msghdr msg{};
        while (count) {
            if (Clock::now() >= end) return false;
            msg.msg_iov = parts;
            msg.msg_iovlen = count;
            ssize_t n = sending ? sendmsg(fd, &msg, MSG_NOSIGNAL) : recvmsg(fd, &msg, 0);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0 && errno == EAGAIN && ready(sending ? POLLOUT : POLLIN, end)) continue;
            if (n <= 0) return false;
            size_t done = n;
            while (count && done >= parts->iov_len) {
                done -= parts->iov_len;
                ++parts;
                --count;
            }
            if (done) {
                parts->iov_base = static_cast<uint8_t *>(parts->iov_base) + done;
                parts->iov_len -= done;
            }
        }
        return true;
    }

    bool send_frame(uint8_t *header, int w, int h, const x264_image_t& image, Deadline end) const {
        // Skip FFmpeg row padding: it isn't part of SFV1 or the visible image.
        iovec parts[256];
        parts[0] = {header, sizeof previous};
        size_t count = 1;
        for (int i = 0; i < 2; ++i) {
            const int rows = h >> i, stride = image.i_stride[i];
            const int step = stride == w ? rows : 1;
            for (int y = 0; y < rows; y += step) {
                if (count == std::size(parts)) {
                    if (!transfer(parts, count, true, end)) return false;
                    count = 0;
                }
                parts[count++] = {image.plane[i] + y * stride, size_t(w) * step};
            }
        }
        return transfer(parts, count, true, end);
    }

    // Inspect only up to the first slice. A new encoder configuration cannot
    // rely on any reference pictures or parameter sets from the previous one.
    static bool valid_au(const uint8_t *data, size_t length, bool restart) {
        bool sps = false, pps = false, started = false;
        size_t zeros = 0;
        for (size_t i = 0; i + 2 < length; ++i) {
            if (!data[i]) { ++zeros; continue; }
            if (data[i] == 1 && zeros >= 2) {
                started = true;
                uint8_t nal = data[++i];
                if (nal & 0x80) return false;
                switch (nal & 31) {
                    case 7: sps = true; break;
                    case 8: pps = sps; break;
                    case 5: return !restart || pps;
                    case 1: return !restart;
                }
            } else if (!started) return false;
            zeros = 0;
        }
        return false;
    }

    int disable(const char *reason) {
        if (fd >= 0) close(fd);
        fd = -1;
        packet.reset();
        std::fprintf(stderr, "SFV1: %s; using x264 for this stream\n", reason);
        return 0;
    }

public:
    Offload() = default;
    Offload(const Offload&) = delete;
    Offload& operator=(const Offload&) = delete;
    ~Offload() { if (fd >= 0) close(fd); }

    static constexpr int max_packet = 8 * 1024 * 1024;
    static bool supported(int w, int h) {
        return w >= 2 && h >= 2 && w <= 4096 && h <= 4096 && !((w | h) & 1)
            && w * h <= 4096 * 2304;
    }
    const uint8_t *data() const { return packet.get(); }

    int encode(int w, int h, int kbps, int fps, const x264_image_t& image) {
        if (fd < 0) {
            if (attempted) return 0;
            attempted = true;
            const char *endpoint = std::getenv("SCREENFERRY_ENCODER");
            if (!endpoint || !*endpoint) return 0;
            if (!connect_endpoint(endpoint)) return disable("invalid endpoint, bind or connection failure");
        }
        if (!supported(w, h) || kbps < 10000 || kbps > 40000 || (fps != 30 && fps != 60))
            return disable("unsupported mode");
        uint8_t header[16] = {'S', 'F', 'V', '1'};
        AV_WB16(header + 4, w);
        AV_WB16(header + 6, h);
        AV_WB32(header + 8, kbps);
        header[12] = fps;
        header[13] = AVCOL_SPC_SMPTE170M;
        bool restart = std::memcmp(header, previous, sizeof header) != 0;
        // Allow for socket activation and driver startup on the first frame.
        auto end = Clock::now() + std::chrono::milliseconds(previous[0] ? 350 : 1500);
        uint32_t size;
        iovec length{&size, sizeof size};
        if (!send_frame(header, w, h, image, end) || !transfer(&length, 1, false, end))
            return disable("encoder I/O failure or timeout");
        size = ntohl(size);
        if (!size || size > max_packet) return disable("invalid packet size");
        if (size > capacity) {
            capacity = std::min<uint32_t>(max_packet, std::max(size, capacity * 2));
            packet.reset(new (std::nothrow) uint8_t[capacity]);
            if (!packet) return disable("cannot allocate packet");
        }
        iovec payload{packet.get(), size};
        if (!transfer(&payload, 1, false, end)) return disable("incomplete encoder response");
        if (!valid_au(packet.get(), size, restart)) return disable("invalid H.264 access unit");
        if (!previous[0]) std::fprintf(stderr, "SFV1: hardware H.264 active\n");
        if (restart) std::memcpy(previous, header, sizeof header);
        return size;
    }
};
}
