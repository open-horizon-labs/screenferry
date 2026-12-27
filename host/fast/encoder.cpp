#include "engine.hpp"
#include "aquamarine.hpp"

#include <algorithm>
#include <arpa/inet.h>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <cinttypes>
#include <condition_variable>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <exception>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <mutex>
#include <poll.h>
#include <stdexcept>
#include <string>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <system_error>
#include <thread>
#include <unistd.h>
extern "C" {
#include <libavcodec/bsf.h>
}

namespace {
constexpr auto raw = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
constexpr auto coded = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
constexpr uint64_t timeout_us = 2000000;
constexpr uint64_t settle_us = 250000;
constexpr uint64_t refinement_us = 150000;
static_assert(std::atomic<bool>::is_always_lock_free);
std::atomic<bool> stopping{false}, request_idr{false};

uint64_t now_us() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<uint64_t>(ts.tv_sec) * 1000000 + ts.tv_nsec / 1000;
}

[[noreturn]] void fail(const char *what) {
    throw std::system_error(errno, std::generic_category(), what);
}

void nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0)
        fail("fcntl");
}

void wait_ready(int fd, short events, uint64_t deadline) {
    pollfd p{fd, events, 0};
    while (!stopping && now_us() < deadline) {
        int rc = poll(&p, 1, 50);
        if (rc > 0) {
            if (p.revents & events)
                return;
            throw std::runtime_error("encoder or broker disconnected");
        }
        if (rc < 0 && errno != EINTR)
            fail("poll");
    }
    throw std::runtime_error(fd == STDOUT_FILENO ? "broker write timeout" : "AVE timeout");
}

// Cursor and video use separate producers but a single byte stream. Keep the
// lock, and ownership of all mapped packets, across short writes.
class Sink {
    std::mutex mutex;
    bool incomplete = false;
public:
    void write(iovec *parts, int count) {
        std::lock_guard lock(mutex);
        if (incomplete)
            throw std::runtime_error("broken recorder stream");
        incomplete = true;
        const uint64_t deadline = now_us() + timeout_us;
        while (count) {
            ssize_t n = writev(STDOUT_FILENO, parts, count);
            if (n < 0) {
                if (errno == EAGAIN)
                    wait_ready(STDOUT_FILENO, POLLOUT, deadline);
                else if (errno != EINTR)
                    fail("writev");
                continue;
            }
            while (count && size_t(n) >= parts->iov_len) {
                n -= parts++->iov_len;
                --count;
            }
            if (n) {
                parts->iov_base = static_cast<uint8_t*>(parts->iov_base) + n;
                parts->iov_len -= n;
            }
        }
        incomplete = false;
    }
};

struct Mapping {
    uint8_t *data = nullptr;
    unsigned size = 0;
    int dma_fd = -1;

    ~Mapping() {
        if (dma_fd >= 0)
            close(dma_fd);
        if (data)
            munmap(data, size);
    }
};

// Both queues use the multiplanar API with one contiguous plane per buffer.
struct Buffer {
    v4l2_buffer buf{};
    v4l2_plane plane{};

    explicit Buffer(v4l2_buf_type type, unsigned index = 0) {
        buf.type = type;
        buf.memory = V4L2_MEMORY_MMAP;
        buf.index = index;
        buf.length = 1;
        buf.m.planes = &plane;
    }
};

class Engine final : public sf::Encoder {
    std::string path;
    int fd = -1;
    bool streaming = false;
    unsigned stride = 0, payload = 0, packet_index = 0;
    Mapping input[2], output[2];
    AVBSFContext *metadata = nullptr;
    AVPacket *tagged = nullptr;
    std::vector<uint8_t> headers;

    // AVE repeats the same SPS/PPS even on P pictures. An untagged copy
    // would undo the range fix and reset the client's decoder mid-GOP.
    // Rewrite only a changed header; leave the slice in the mapped buffer.
    size_t tag_headers(uint8_t *data, size_t size, iovec *parts) {
        if (headers.empty() || size < headers.size() ||
            std::memcmp(data, headers.data(), headers.size())) {
            bool sps = false;
            size_t end = 0;
            for (size_t i = 2; i + 1 < size; ++i) {
                if (data[i] != 1 || data[i-1] || data[i-2])
                    continue;
                unsigned type = data[i+1] & 31;
                if (type == 7)
                    sps = true;
                if (type == 1 || type == 5) {
                    end = i >= 3 && !data[i-3] ? i-3 : i-2;
                    break;
                }
            }
            if (!sps) {
                parts[1] = {data, size};
                return size;
            }
            if (!end)
                throw std::runtime_error("Missing H.264 picture after headers");
            headers.assign(data, data + end);
            av_packet_unref(tagged);
            if (av_new_packet(tagged, end) < 0)
                throw std::bad_alloc();
            std::memcpy(tagged->data, data, end);
            if (av_bsf_send_packet(metadata, tagged) < 0 || av_bsf_receive_packet(metadata, tagged) < 0)
                throw std::runtime_error("Cannot tag H.264 headers");
        }
        parts[0] = {tagged->data, static_cast<size_t>(tagged->size)};
        parts[1] = {data + headers.size(), size - headers.size()};
        return parts[0].iov_len + parts[1].iov_len;
    }

    int call(unsigned long op, void *arg) {
        int rc;
        do {
            rc = ioctl(fd, op, arg);
        } while (rc < 0 && errno == EINTR);
        return rc;
    }

    void request(unsigned long op, void *arg, const char *what) {
        if (call(op, arg) < 0)
            throw std::system_error(errno, std::generic_category(), path + ": " + what);
    }

    void control(unsigned id, int value, const char *name) {
        v4l2_control ctrl{id, value};
        request(VIDIOC_S_CTRL, &ctrl, name);
    }

    void format(v4l2_buf_type type, unsigned fourcc, unsigned width, unsigned height) {
        v4l2_format fmt{};
        fmt.type = type;
        auto& pix = fmt.fmt.pix_mp;
        pix.width = width;
        pix.height = height;
        pix.pixelformat = fourcc;
        pix.field = V4L2_FIELD_NONE;
        pix.num_planes = 1;
        pix.quantization = V4L2_QUANTIZATION_FULL_RANGE;
        pix.ycbcr_enc = V4L2_YCBCR_ENC_601;
        request(VIDIOC_S_FMT, &fmt, "S_FMT");
        if (pix.pixelformat != fourcc || pix.width != width || pix.height != height || pix.num_planes != 1)
            throw std::runtime_error(path + ": unsupported NV12/H264 layout");
        if (type == raw) {
            stride = pix.plane_fmt[0].bytesperline;
            uint64_t bytes = uint64_t(stride) * height * 3 / 2;
            if (stride < width || pix.plane_fmt[0].sizeimage < bytes)
                throw std::runtime_error(path + ": invalid NV12 stride or size");
            payload = static_cast<unsigned>(bytes);
        }
    }

    void allocate(v4l2_buf_type type, Mapping (&buffers)[2], bool export_dma) {
        v4l2_requestbuffers req{};
        req.type = type;
        req.memory = V4L2_MEMORY_MMAP;
        req.count = 2;
        request(VIDIOC_REQBUFS, &req, "REQBUFS");
        if (req.count < 2)
            throw std::runtime_error(path + ": insufficient AVE buffers");
        for (unsigned i = 0; i < 2; ++i) {
            Buffer b(type, i);
            request(VIDIOC_QUERYBUF, &b.buf, "QUERYBUF");
            auto& map = buffers[i];
            map.size = b.plane.length;
            if (type == raw && map.size < payload)
                throw std::runtime_error(path + ": short AVE input buffer");
            void *addr = mmap(nullptr, map.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, b.plane.m.mem_offset);
            if (addr == MAP_FAILED)
                fail("mmap AVE");
            map.data = static_cast<uint8_t*>(addr);
            if (export_dma) {
                // The GPU converter can stage into the mapping if export or import isn't supported.
                v4l2_exportbuffer exp{};
                exp.type = type;
                exp.index = i;
                exp.flags = O_RDWR | O_CLOEXEC;
                if (call(VIDIOC_EXPBUF, &exp) == 0)
                    map.dma_fd = exp.fd;
            }
            if (type == coded)
                queue_output(i);
        }
    }

    void queue_output(unsigned index) {
        Buffer b(coded, index);
        b.plane.length = output[index].size;
        request(VIDIOC_QBUF, &b.buf, "QBUF H264");
    }

    void dequeue(Buffer& b, uint64_t deadline) {
        while (call(VIDIOC_DQBUF, &b.buf) < 0) {
            if (errno != EAGAIN)
                throw std::system_error(errno, std::generic_category(), path + ": DQBUF");
            wait_ready(fd, b.buf.type == coded ? POLLIN : POLLOUT, deadline);
        }
        if ((b.buf.flags & V4L2_BUF_FLAG_ERROR) || b.buf.index >= 2)
            throw std::runtime_error(path + ": failed AVE buffer");
    }

public:
    ~Engine() override {
        av_packet_free(&tagged);
        av_bsf_free(&metadata);
        if (streaming) {
            ioctl(fd, VIDIOC_STREAMOFF, &raw);
            ioctl(fd, VIDIOC_STREAMOFF, &coded);
        }
        if (fd >= 0)
            close(fd);
    }

    void bitrate(int bps) override {
        control(V4L2_CID_MPEG_VIDEO_BITRATE, bps, "bitrate");
    }

    dev_t configure(const char *device, unsigned width, unsigned height, unsigned fps, int bps, bool gpu) {
        path = device;
        fd = open(device, O_RDWR | O_NONBLOCK | O_CLOEXEC);
        struct stat st{};
        if (fd < 0 || fstat(fd, &st) < 0)
            fail(device);
        format(raw, V4L2_PIX_FMT_NV12, width, height);
        format(coded, V4L2_PIX_FMT_H264, width, height);
        // AVE accepts full-range NV12 but can omit VUI entirely. Describe the
        // desktop's sRGB transfer and both converters' full-range 601 matrix.
        tagged = av_packet_alloc();
        if (!tagged || av_bsf_list_parse_str(
                "h264_metadata=video_full_range_flag=1:colour_primaries=1:"
                "transfer_characteristics=13:matrix_coefficients=6", &metadata) < 0)
            throw std::runtime_error("H.264 color metadata filter unavailable");
        metadata->par_in->codec_type = AVMEDIA_TYPE_VIDEO;
        metadata->par_in->codec_id = AV_CODEC_ID_H264;
        metadata->time_base_in = {1, 1000000};
        if (av_bsf_init(metadata) < 0)
            throw std::runtime_error("Cannot initialize H.264 color metadata");
        control(V4L2_CID_MPEG_VIDEO_B_FRAMES, 0, "B frames");
        control(V4L2_CID_MPEG_VIDEO_GOP_SIZE, 30, "GOP");
        control(V4L2_CID_MPEG_VIDEO_BITRATE_MODE, V4L2_MPEG_VIDEO_BITRATE_MODE_VBR, "VBR");
        bitrate(bps);
        control(V4L2_CID_MPEG_VIDEO_HEADER_MODE, V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME, "headers");
        v4l2_streamparm rate{};
        rate.type = raw;
        rate.parm.output.timeperframe = {1, fps};
        request(VIDIOC_S_PARM, &rate, "S_PARM");
        allocate(raw, input, gpu);
        allocate(coded, output, false);
        return st.st_rdev;
    }

    sf::Target target(unsigned slot) const override {
        return {input[slot].data, int(stride), input[slot].dma_fd};
    }

    void submit(unsigned slot, uint64_t pts, bool idr) override {
        if (idr)
            control(V4L2_CID_MPEG_VIDEO_FORCE_KEY_FRAME, 1, "force IDR");
        Buffer b(raw, slot);
        b.buf.field = V4L2_FIELD_NONE;
        b.buf.timestamp.tv_sec = pts / 1000000;
        b.buf.timestamp.tv_usec = pts % 1000000;
        b.plane.length = input[slot].size;
        b.plane.bytesused = payload;
        request(VIDIOC_QBUF, &b.buf, "QBUF NV12");
        if (!streaming) {
            auto type = raw;
            request(VIDIOC_STREAMON, &type, "STREAMON NV12");
            streaming = true;
            type = coded;
            request(VIDIOC_STREAMON, &type, "STREAMON H264");
        }
    }

    size_t receive(unsigned slot, uint64_t pts, bool& keyframe, iovec *parts) override {
        Buffer packet(coded), picture(raw);
        dequeue(packet, pts + timeout_us);
        dequeue(picture, pts + timeout_us);
        packet_index = packet.buf.index;
        const auto& ts = packet.buf.timestamp;
        const auto& plane = packet.plane;
        if (ts.tv_sec * 1000000ULL + ts.tv_usec != pts || picture.buf.index != slot ||
            plane.bytesused <= plane.data_offset || plane.bytesused > output[packet_index].size)
            throw std::runtime_error(path + ": missing or mismatched AVE picture");
        keyframe = packet.buf.flags & V4L2_BUF_FLAG_KEYFRAME;
        return tag_headers(output[packet_index].data + plane.data_offset, plane.bytesused - plane.data_offset, parts);
    }

    void release() override { queue_output(packet_index); }
};

int number(const char *first, const char *end) {
    int n;
    auto result = std::from_chars(first, end, n);
    if (result.ec != std::errc{} || result.ptr != end || n < 0)
        throw std::invalid_argument("expected a nonnegative decimal integer");
    return n;
}

struct Metrics {
    uint64_t capture = 0, conversion = 0, encode = 0, damage = 0, video = 0;
    unsigned frames = 0, conversions = 0, encoded = 0, skipped = 0, skipped_tiles = 0;
    bool readback = false;

    void report(uint64_t saved, int bps, bool gpu, bool cursor) const {
        std::fprintf(stderr, "SF {\"capture_ms\":%.3f,\"convert_ms\":%.3f,\"encode_ms\":%.3f,"
            "\"damage_pct\":%.3f,\"frames\":%u,\"skipped\":%u,\"skipped_tiles\":%u,"
            "\"saved_bytes\":%" PRIu64 ",\"video_bytes\":%" PRIu64 ",\"bitrate\":%d,\"gpu\":%s,\"cursor\":%s,\"readback\":%s}\n",
            frames ? capture / (1000.0 * frames) : 0, conversions ? conversion / (1000.0 * conversions) : 0,
            encoded ? encode / (1000.0 * encoded) : 0, frames ? damage / (10.0 * frames) : 0,
            frames, skipped, skipped_tiles, saved, video, bps, gpu ? "true" : "false", cursor ? "true" : "false",
            readback ? "true" : "false");
    }
};

class Recorder final : public sf::Consumer {
    const int width, height, fps, maximum;
    int target, bps;
    const bool gpu, separate, sparse, spatial, vaapi;
    unsigned since_idr = 0;
    const unsigned count, all;
    char **const paths;
    std::unique_ptr<sf::Encoder> engines[2];
    std::unique_ptr<sf::Converter> converter;
    std::vector<sf::Target> targets;
    sf::Image last{};
    unsigned cached = 0, dirty = 0, refinements = 0;
    uint64_t refresh_at = 0, next_report = now_us() + 1000000;
    uint64_t next_picture = 0;
    bool deferred = false;
    std::string commands;
    Sink sink;

    struct Job {
        unsigned mask = 0, slots = 0;
        uint64_t pts = 0;
        uint16_t epoch = 0;
    } pending;
    std::mutex mutex;
    std::condition_variable changed;
    std::thread worker;
    bool finished = false;
    std::exception_ptr failure;
    Metrics metrics;
    uint64_t inter_bytes = 0, inter_tiles = 0;

    // Trade motion for detail only on a constrained flat display. Keep the
    // encoder's nominal clock and spend the saved frames on each picture.
    int stride() const {
        if (spatial || target == maximum) return 1;
        const int factor = target <= maximum / 8 ? 4 : target <= maximum / 3 ? 2 : 1;
        return std::min(factor, std::max(1, fps / 15));
    }

    int tile_rate(unsigned i) const { return i ? bps / 2 : bps - (count == 2 ? bps / 2 : 0); }

    void start() {
        dev_t first = 0;
        for (unsigned i = 0; i < count; ++i) {
            if (vaapi) {
                engines[i] = sf::vaapi_encoder(paths[i], width / count, height, fps, tile_rate(i));
            } else {
                auto ave = std::make_unique<Engine>();
                auto node = ave->configure(paths[i], width / count, height, fps, tile_rate(i), gpu);
                if (i && node == first) throw std::runtime_error("two distinct AVEs required");
                first = node;
                engines[i] = std::move(ave);
            }
        }
        worker = std::thread(&Recorder::drain, this);
    }

    // Exactly one picture per active tile is outstanding. Poll it as soon as
    // submitted, independently of the compositor, and emit the pair atomically.
    void drain() {
        try {
            std::unique_lock lock(mutex);
            for (;;) {
                changed.wait(lock, [this] { return pending.mask || finished; });
                if (!pending.mask)
                    return;
                Job job = pending;
                lock.unlock();
                uint32_t lengths[3]{0, 0, htonl(job.epoch)};
                iovec parts[5]{{lengths, spatial ? 12u : 8u}};
                uint64_t bytes = 0, delta_bytes = 0;
                unsigned deltas = 0;
                for (unsigned i = 0; i < count; ++i) {
                    if (!(job.mask & (1u << i)))
                        continue;
                    bool keyframe;
                    size_t size = engines[i]->receive((job.slots >> i) & 1, job.pts, keyframe, parts + 1 + 2*i);
                    lengths[i] = htonl(size);
                    bytes += size;
                    if (!keyframe) {
                        delta_bytes += size;
                        ++deltas;
                    }
                }
                uint64_t elapsed = now_us() - job.pts;
                sink.write(parts, 2 * count + 1);
                for (unsigned i = 0; i < count; ++i)
                    if (job.mask & (1u << i))
                        engines[i]->release();
                if (vaapi) alarm(0);
                lock.lock();
                metrics.video += bytes;
                metrics.encode += elapsed;
                ++metrics.encoded;
                inter_bytes += delta_bytes;
                inter_tiles += deltas;
                pending.mask = 0;
                changed.notify_one();
            }
        } catch (...) {
            std::lock_guard lock(mutex);
            failure = std::current_exception();
            changed.notify_one();
        }
    }

    void wait_idle(std::unique_lock<std::mutex>& lock) {
        changed.wait(lock, [this] { return !pending.mask || failure; });
        if (failure)
            std::rethrow_exception(failure);
    }

    void submit(unsigned mask, bool idr, bool refine = false) {
        std::unique_lock lock(mutex);
        wait_idle(lock);
        // AVE can raise the rate temporarily for a still correction. A
        // VAAPI rate change instead reopens both codecs on a common IDR.
        const int step = stride();
        int rate = refine && !idr && !vaapi ? maximum : target * step;
        if (vaapi) {
            // libavcodec can block inside a driver instead of returning
            // EAGAIN. Kill only this recorder if a submission never drains.
            alarm(3);
            if (++since_idr >= 30 || rate != bps) idr = true;
            if (idr) since_idr = 0;
        }
        if (idr || !sparse)
            mask = all;
        if (rate != bps) {
            bps = rate;
            for (unsigned i = 0; i < count; ++i)
                engines[i]->bitrate(tile_rate(i));
        }
        const auto pts = now_us();
        next_picture = step > 1 ? pts + (1000000 * step + fps - 1) / fps : 0;
        for (unsigned i = 0; i < count; ++i)
            if (mask & (1u << i))
                engines[i]->submit((cached >> i) & 1, pts, idr);
        pending = {mask, cached, pts, last.epoch};
        if (mask != all)
            ++metrics.skipped_tiles;
        changed.notify_one();
    }

    // 'cached' has a separate slot bit per tile. Only the opposite slots are
    // writable during encode. Keep skipped tiles intact for a later full IDR.
    sf::Changes convert(unsigned force, bool sharpen) {
        for (unsigned i = 0; i < count; ++i)
            targets[i] = engines[i]->target(1 - ((cached >> i) & 1));
        uint64_t start = now_us();
        auto changes = converter->convert(last, targets, force, sharpen);
        metrics.conversion += now_us() - start;
        metrics.readback = changes.readback;
        ++metrics.conversions;
        cached ^= changes.mask | force;
        return changes;
    }

    void control() {
        char bytes[256];
        ssize_t n = read(STDIN_FILENO, bytes, sizeof(bytes));
        if (n < 0 && errno != EAGAIN && errno != EINTR)
            fail("read bitrate");
        if (n <= 0)
            return;
        commands.append(bytes, n);
        int desired = target;
        for (;;) {
            size_t end = commands.find('\n');
            if (end == std::string::npos)
                break;
            if (end < 3 || commands.compare(0, 2, "B ") != 0)
                throw std::invalid_argument("expected B <bitrate>");
            desired = number(commands.data() + 2, commands.data() + end);
            commands.erase(0, end + 1);
        }
        if (commands.size() > sizeof(bytes) || desired < int(count))
            throw std::invalid_argument("invalid bitrate");
        target = desired;
    }

public:
    Recorder(int w, int h, int rate, int bitrate, int flags, unsigned n, char **devices) :
        width(w), height(h), fps(rate), maximum(bitrate), target(bitrate), bps(bitrate),
        gpu(flags & 1), separate(flags & 2), sparse(flags & 4),
        spatial(flags & 16), vaapi(flags & 32),
        count(n), all((1u << n) - 1), paths(devices), converter(gpu ? sf::gpu_converter() : sf::cpu_converter()),
        targets(n) {}

    ~Recorder() override {
        if (worker.joinable()) {
            {
                std::lock_guard lock(mutex);
                finished = true;
                changed.notify_one();
            }
            worker.join();
        }
    }

    void probe() {
        unsigned rate = sf::probe_atlas(paths[0], width, height, *this);
        // Prove the feedback path too, with no new compositor frame.
        target = maximum * 3 / 4;
        submit(all, false);
        std::unique_lock lock(mutex);
        wait_idle(lock);
        if (metrics.encoded != 13)
            throw std::runtime_error("missing VAAPI probe pictures");
        std::fprintf(stderr, "VAAPI probe fps=%u\n", rate);
    }

    void frame(const sf::Image& image) override {
        if (image.width != width || image.height != height)
            throw std::runtime_error("capture size changed");
        bool first = !last.width;
        if (first)
            start(); // Do not open encoders for failed cursor or source negotiation.
        // Even identical pixels must carry the new crop map, including both
        // halves of a sparse pair. Never let an old tile cross a layout change.
        bool layout = image.epoch != last.epoch;
        bool idr = request_idr.exchange(false) || first || layout;
        if (layout)
            refinements = image.epoch ? 3 : 0;
        last = image;
        // Capture retains this image until the next one or an idle tick.
        // Coalesce before conversion; never skip an encoded reference.
        deferred = !idr && next_picture && now_us() < next_picture;
        if (deferred) return;
        unsigned force = idr ? all : 0;
        auto changes = convert(force, false);
        ++metrics.frames;
        metrics.capture += image.capture_us;
        metrics.damage += changes.permille;
        unsigned mask = changes.mask | force;
        if (!mask) {
            ++metrics.skipped;
            return;
        }
        dirty |= mask;
        refresh_at = now_us() + settle_us;
        submit(mask, idr);
    }

    bool tick() override {
        if (stopping)
            return false;
        control();
        uint64_t now = now_us();
        if (deferred) {
            if (now >= next_picture || request_idr.load()) frame(last);
        } else if (last.width) {
            bool idr = request_idr.exchange(false);
            if (idr) {
                submit(all, true);
            } else if (dirty && now >= refresh_at) {
                // One P picture isn't enough to repair glyphs after a burst
                // of layout IDRs. Space the corrections out, reuse the current
                // filtered atlas, and stop entirely once the burst is done.
                if (!last.epoch)
                    convert(dirty, true);
                submit(dirty, false, refinements != 0);
                if (refinements && --refinements)
                    refresh_at = now + refinement_us;
                else
                    dirty = 0;
            }
        }
        std::unique_lock lock(mutex);
        if (failure)
            std::rethrow_exception(failure);
        if (now >= next_report) {
            // Estimate each omitted equal-sized tile at the stream's mean non-key AU size.
            auto omitted = uint64_t(metrics.skipped) * count + metrics.skipped_tiles;
            uint64_t saved = inter_tiles ? omitted * inter_bytes / inter_tiles : 0;
            Metrics interval = metrics;
            metrics = {};
            metrics.readback = interval.readback;
            lock.unlock();
            interval.report(saved, target, gpu, separate);
            next_report = now + 1000000;
        }
        return true;
    }

    void cursor(const uint8_t *data, unsigned size) override {
        uint32_t header[]{0, 0, htonl(size)};
        iovec parts[]{{header, sizeof(header)}, {const_cast<uint8_t*>(data), size}};
        sink.write(parts, 2);
    }
};
} // namespace

int main(int argc, char **argv) {
    std::signal(SIGUSR1, [](int) { request_idr = true; });
    std::signal(SIGTERM, [](int) { stopping = true; });
    std::signal(SIGINT, [](int) { stopping = true; });
    std::signal(SIGPIPE, SIG_IGN);
    try {
        if (argc != 8 && argc != 9)
            throw std::invalid_argument("usage: screenferry-capture output width height fps bitrate flags path1 [path2]");
        auto arg = [argv](int i) { return number(argv[i], argv[i] + std::strlen(argv[i])); };
        int width = arg(2), height = arg(3), fps = arg(4), bps = arg(5), flags = arg(6), count = argc - 7;
        const bool atlas = flags == 61; // native GPU atlas (29) + VAAPI (32)
        const bool flat = flags == 32;  // single SHM screencopy with composited cursor
        const bool probe = atlas && !std::strcmp(argv[1], "--probe-vaapi");
        bool display = flags == 9 || flags == 13 || flags == 29 || atlas;
        if (flat && (count != 1 || width > 4096 || height > 2304 || fps > 60))
            throw std::invalid_argument("invalid flat VAAPI geometry");
        if (atlas && (width < 16 || width % 16 || height > 2304 || fps > 60 ||
                      (count == 1 ? width > 4096 : width != 5120 || height != 1440 || std::strcmp(argv[7], argv[8]))))
            throw std::invalid_argument("invalid VAAPI atlas or tile geometry");
        if (!width || width % (count * 2) || !height || height % 2 || !fps || bps < count ||
            (flags > 7 && !display && !flat))
            throw std::invalid_argument("invalid NV12 layout, frame rate, bitrate or flags");
        nonblocking(STDIN_FILENO);
        nonblocking(STDOUT_FILENO);
        Recorder recorder(width, height, fps, bps, flags, count, argv + 7);
        if (probe) {
            recorder.probe();
            return 0;
        }
        if (display)
            sf::aq::receive(arg(1), width, height, recorder);
        else
            sf::capture(argv[1], width, height, flags & 1, flags & 2, recorder);
        if (!stopping)
            throw std::runtime_error("capture ended");
    } catch (const std::exception& error) {
        if (!stopping) {
            std::fprintf(stderr, "screenferry-capture: %s\n", error.what());
            return 1;
        }
    }
    return 0;
}
