#pragma once
#include "video_rate.hpp"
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
// At most one outstanding frame per viewer. Only a rejected initial HEVC
// request can retry hardware; an established stream falls back to x264.
class Offload {
    using Clock = std::chrono::steady_clock;
    using Deadline = Clock::time_point;
    enum class Io { ok, closed, failed };
    int fd = -1;
    bool request_hevc;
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
    Io transfer(iovec *parts, size_t count, bool sending, Deadline end) const {
        msghdr msg{};
        while (count) {
            if (Clock::now() >= end) return Io::failed;
            msg.msg_iov = parts;
            msg.msg_iovlen = count;
            ssize_t n = sending ? sendmsg(fd, &msg, MSG_NOSIGNAL) : recvmsg(fd, &msg, 0);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0 && errno == EAGAIN) {
                if (!ready(sending ? POLLOUT : POLLIN, end)) return Io::failed;
                continue;
            }
            if (!n || (n < 0 && (errno == EPIPE || errno == ECONNRESET))) return Io::closed;
            if (n < 0) return Io::failed;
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
        return Io::ok;
    }

    Io send_frame(uint8_t *header, int w, int h, const x264_image_t& image, Deadline end) const {
        // Skip FFmpeg row padding: it isn't part of SFV1 or the visible image.
        iovec parts[256];
        parts[0] = {header, sizeof previous};
        size_t count = 1;
        for (int i = 0; i < 2; ++i) {
            const int rows = h >> i, stride = image.i_stride[i];
            const int step = stride == w ? rows : 1;
            for (int y = 0; y < rows; y += step) {
                if (count == std::size(parts)) {
                    auto status = transfer(parts, count, true, end);
                    if (status != Io::ok) return status;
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

    // Check the same decoder configuration as the relay, while the original
    // pixels are still available for x264. Only parameter-set prefixes and
    // the first few IDR bits are needed; never buffer a second access unit.
    struct HevcBits {
        uint8_t rbsp[128];
        size_t len = 0, bit = 0;

        bool load(const uint8_t *data, size_t size) {
            for (size_t i = 0; i < size; ++i) {
                if (i >= 2 && !data[i-1] && !data[i-2] && data[i] <= 3) {
                    if (data[i] != 3 || i + 1 == size || data[i+1] > 3) return false;
                    continue;
                }
                if (len < sizeof rbsp) rbsp[len++] = data[i];
            }
            return true;
        }

        int read(unsigned count) {
            if (bit + count > len * 8) return -1;
            int value = 0;
            for (unsigned i = 0; i < count; ++i, ++bit)
                value = value * 2 + ((rbsp[bit / 8] >> (7 - bit % 8)) & 1);
            return value;
        }

        int ue() {
            unsigned zeros = 0;
            while (true) {
                const int b = read(1);
                if (b == 1) break;
                if (b < 0 || ++zeros > 15) return -1;
            }
            const int tail = read(zeros);
            return tail < 0 ? -1 : (1 << zeros) - 1 + tail;
        }

        int sps_id(int vps, int max_layers, int w, int h) {
            if (len < 14 || read(4) != vps) return -1;
            const int layers = read(3);
            // Main profile or explicitly compatible with Main.
            if (layers > max_layers || (rbsp[1] & 0xc0) ||
                ((rbsp[1] & 31) != 1 && !(rbsp[2] & 0x40))) return -1;
            bit = 13 * 8; // SPS header and general profile_tier_level
            if (layers) {
                const int flags = read(16);
                if (flags < 0) return -1;
                for (int i = 0; i < layers; ++i) {
                    if (flags & (0x8000 >> (2 * i))) bit += 88;
                    if (flags & (0x4000 >> (2 * i))) bit += 8;
                }
            }
            const int id = ue();
            if (id < 0 || id > 15 || ue() != 1) return -1; // 4:2:0
            int width = ue(), height = ue();
            if (!supported(width, height) || height > 2304) return -1;
            if (read(1)) { // conformance window in chroma samples
                const int left = ue(), right = ue(), top = ue(), bottom = ue();
                if (left < 0 || right < 0 || top < 0 || bottom < 0) return -1;
                width -= 2 * (left + right);
                height -= 2 * (top + bottom);
            }
            return width == w && height == h && ue() == 0 && ue() == 0 ? id : -1;
        }
    };

    static bool valid_hevc(const uint8_t *data, size_t size, bool restart, int w, int h) {
        // Ordinary pictures start at the first slice. Every IDR must carry
        // ordered VPS/SPS/PPS; prefix SEI is allowed only after the VPS.
        const size_t limit = std::min<size_t>(size, 65536);
        int vps = -1, max_layers = 0, sps = -1, pps = -1, extra = 0;
        unsigned expected = 32;
        size_t pos = 0;
        for (int count = 0; count < 32 && pos + 7 <= limit; ++count) {
            if (!AV_RB24(data + pos)) ++pos;
            if (AV_RB24(data + pos) != 1) return false;
            pos += 3;
            const uint8_t *nal = data + pos;
            if (pos + 4 > size || (nal[0] & 0x81) || nal[1] < 1 || nal[1] > 7) return false;
            const unsigned type = nal[0] >> 1;
            if (type <= 5) return !count && !restart && (nal[2] & 0x80);
            pos += 2;
            HevcBits bits;
            if (type == 19 || type == 20) {
                if (expected != 35 || nal[1] != 1 || !(nal[2] & 0x80)) return false;
                bits.len = std::min<size_t>(size - pos, 4);
                std::memcpy(bits.rbsp, data + pos, bits.len);
                bits.bit = 2; // first_slice_segment and no_output_of_prior_pics
                return bits.ue() == pps && bits.read(extra) >= 0 && bits.ue() == 2;
            }
            const size_t payload = pos;
            while (pos + 3 <= limit && AV_RB24(data + pos) != 1) ++pos;
            if (pos + 3 > limit || pos == payload) return false;
            if (type == 39 && count) continue;
            if (type != expected || type > 34 || pos - payload + 2 > 4096) return false;
            size_t end = pos;
            while (end > payload && !data[end - 1]) --end;
            if (!bits.load(data + payload, end - payload)) return false;
            if (type == 32) {
                if (nal[1] != 1 || end - payload < 17 || bits.len < 16) return false;
                vps = bits.read(4);
                bits.bit = 12;
                max_layers = bits.read(3);
                if (max_layers > 6 || AV_RB16(bits.rbsp + 2) != 0xffff) return false;
            } else if (type == 33) {
                sps = bits.sps_id(vps, max_layers, w, h);
                if (nal[1] != 1 || sps < 0) return false;
            } else {
                pps = bits.ue();
                if (end - payload < 4 || pps < 0 || pps > 63 || bits.ue() != sps ||
                    bits.read(2) < 0) return false;
                extra = bits.read(3);
                if (extra < 0) return false;
            }
            ++expected;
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
    explicit Offload(bool hevc = false) : request_hevc(hevc) {}
    Offload(const Offload&) = delete;
    Offload& operator=(const Offload&) = delete;
    ~Offload() { if (fd >= 0) close(fd); }

    static constexpr int max_packet = 8 * 1024 * 1024;
    static bool supported(int w, int h) {
        return w >= 2 && h >= 2 && w <= 4096 && h <= 4096 && !((w | h) & 1)
            && w * h <= 4096 * 2304;
    }
    const uint8_t *data() const { return packet.get(); }
    bool hevc() const { return fd >= 0 && request_hevc; }

    int encode(int w, int h, int kbps, int fps, const x264_image_t& image) {
        const char *endpoint = nullptr;
        if (fd < 0) {
            if (attempted) return 0;
            attempted = true;
            endpoint = std::getenv("SCREENFERRY_ENCODER");
            if (!endpoint || !*endpoint) return 0;
        }
        if (!supported(w, h) || !supported_rate(fps, kbps))
            return disable("unsupported mode");
        if (endpoint && !connect_endpoint(endpoint)) return disable("invalid endpoint, bind or connection failure");
        uint8_t header[16] = {'S', 'F', 'V', '1'};
        AV_WB16(header + 4, w);
        AV_WB16(header + 6, h);
        AV_WB32(header + 8, kbps);
        header[12] = fps;
        header[13] = AVCOL_SPC_SMPTE170M;
        header[14] = request_hevc;
        // Allow for socket activation and driver startup on the first frame.
        auto end = Clock::now() + std::chrono::milliseconds(previous[0] ? 350 : 1500);
        uint32_t size;
        iovec length{&size, sizeof size};
        auto request = [&] {
            auto status = send_frame(header, w, h, image, end);
            return status == Io::ok ? transfer(&length, 1, false, end) : status;
        };
        auto status = request();
        // A legacy worker can close as soon as it reads the header, even
        // while we're still sending pixels. Retry only before any reply.
        if (endpoint && request_hevc && status == Io::closed && length.iov_len == sizeof size) {
            std::fprintf(stderr, "SFV1: HEVC rejected; trying hardware H.264\n");
            close(fd);
            fd = -1;
            if (!connect_endpoint(endpoint)) return disable("H.264 connection failure");
            request_hevc = false;
            header[14] = 0;
            status = request();
        }
        if (status != Io::ok) return disable("encoder I/O failure or timeout");
        size = ntohl(size);
        if (!size || size > max_packet) return disable("invalid packet size");
        if (size > capacity) {
            capacity = std::min<uint32_t>(max_packet, std::max(size, capacity * 2));
            packet.reset(new (std::nothrow) uint8_t[capacity]);
            if (!packet) return disable("cannot allocate packet");
        }
        iovec payload{packet.get(), size};
        if (transfer(&payload, 1, false, end) != Io::ok) return disable("incomplete encoder response");
        const bool restart = std::memcmp(header, previous, sizeof header) != 0;
        if (request_hevc) {
            if (!valid_hevc(packet.get(), size, restart, w, h)) return disable("invalid HEVC access unit");
        } else if (!valid_au(packet.get(), size, restart)) return disable("invalid H.264 access unit");
        if (!previous[0])
            std::fprintf(stderr, "SFV1: hardware %s active\n", request_hevc ? "HEVC" : "H.264");
        if (restart) std::memcpy(previous, header, sizeof header);
        return size;
    }
};
}
