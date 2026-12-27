// One blocking, connected systemd socket per stream. Only SFV1 replies go to stdout.
#include <cerrno>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <new>
#include <stdexcept>
#include <string>
#include <system_error>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/uio.h>
#include <unistd.h>
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavcodec/bsf.h>
#include <libavutil/hwcontext.h>
#include <libavutil/intreadwrite.h>
#include <libavutil/opt.h>
}

namespace {
constexpr int key_interval = 30;
constexpr int max_packet = 8 * 1024 * 1024;

void check(int rc, const char *what) {
    if (rc >= 0) return;
    char message[AV_ERROR_MAX_STRING_SIZE];
    av_strerror(rc, message, sizeof(message));
    throw std::runtime_error(std::string(what) + ": " + message);
}

// A static desktop can stay connected indefinitely between requests.
bool read_exact(uint8_t *dst, size_t size, bool allow_eof = false) {
    while (size) {
        ssize_t n = read(STDIN_FILENO, dst, size);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) throw std::system_error(errno, std::generic_category(), "read");
        if (!n && allow_eof) return false;
        if (!n) throw std::runtime_error("truncated SFV1 request");
        allow_eof = false;
        dst += n;
        size -= n;
    }
    return true;
}

void reply(const AVPacket *packet) {
    uint8_t length[4];
    AV_WB32(length, packet->size);
    // Don't leave a four-byte TCP write waiting for a delayed ACK.
    iovec parts[] = {{length, sizeof(length)}, {packet->data, size_t(packet->size)}};
    int first = 0;
    while (first < 2) {
        ssize_t n = writev(STDOUT_FILENO, parts + first, 2 - first);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) throw std::system_error(n ? errno : EIO, std::generic_category(), "writev");
        size_t sent = n;
        while (sent) {
            auto& part = parts[first];
            if (sent < part.iov_len) {
                part.iov_base = static_cast<uint8_t *>(part.iov_base) + sent;
                part.iov_len -= sent;
                break;
            }
            sent -= part.iov_len;
            ++first;
        }
    }
}

struct Mode {
    int width, height, fps;
    uint32_t kbps;
    AVColorSpace matrix;

    bool operator!=(const Mode& m) const {
        return width != m.width || height != m.height || fps != m.fps || kbps != m.kbps || matrix != m.matrix;
    }
};

Mode parse(const uint8_t *header) {
    const int width = AV_RB16(header + 4), height = AV_RB16(header + 6);
    const uint32_t kbps = AV_RB32(header + 8);
    const int fps = header[12], matrix = header[13];
    if (memcmp(header, "SFV1", 4) || AV_RB16(header + 14) ||
        width < 2 || width > 4096 || height < 2 || height > 4096 ||
        ((width | height) & 1) || width * height > 4096 * 2304 ||
        kbps < 10000 || kbps > 40000 || (fps != 30 && fps != 60) ||
        (matrix != AVCOL_SPC_BT709 && matrix != AVCOL_SPC_SMPTE170M))
        throw std::runtime_error("invalid SFV1 request");
    return {width, height, fps, kbps, static_cast<AVColorSpace>(matrix)};
}

// Check the actual in-band headers, not just the driver-supplied key flag.
// Stop at the first slice; the encoded picture can be several megabytes.
bool independent(const AVPacket *packet) {
    bool sps = false, pps = false;
    for (int i = 0; i + 3 < packet->size; ++i) {
        if (AV_RB24(packet->data + i) != 1) continue;
        i += 3;
        switch (packet->data[i] & 31) {
            case 7: sps = true; break;
            case 8: pps = sps; break;
            case 5: return pps;
            case 1: return false;
        }
    }
    return false;
}

class Worker {
    AVBufferRef *device = nullptr;
    AVFrame *upload = av_frame_alloc(), *surface = av_frame_alloc();
    AVPacket *packet = av_packet_alloc();
    AVCodecContext *codec = nullptr;
    AVBSFContext *metadata = nullptr;
    Mode mode{};
    int64_t sequence = 0;

    void resize(const Mode& m) {
        av_frame_unref(upload);
        upload->width = m.width;
        upload->height = m.height;
        upload->format = AV_PIX_FMT_NV12;
        // Receive directly into one packed buffer, without AVFrame plane padding.
        const int pixels = m.width * m.height;
        upload->buf[0] = av_buffer_alloc(pixels * 3 / 2);
        if (!upload->buf[0]) throw std::bad_alloc();
        upload->data[0] = upload->buf[0]->data;
        upload->data[1] = upload->data[0] + pixels;
        upload->linesize[0] = upload->linesize[1] = m.width;
    }

    void configure(const Mode& m) {
        // VAAPI latches rate control at open. Each request already drained its
        // picture, so reopening cannot strand a frame or require a flush packet.
        av_bsf_free(&metadata);
        avcodec_free_context(&codec);
        const auto *encoder = avcodec_find_encoder_by_name("h264_vaapi");
        if (!encoder) throw std::runtime_error("h264_vaapi unavailable");
        codec = avcodec_alloc_context3(encoder);
        if (!codec) throw std::bad_alloc();
        codec->hw_frames_ctx = av_hwframe_ctx_alloc(device);
        if (!codec->hw_frames_ctx) throw std::bad_alloc();
        auto *pool = reinterpret_cast<AVHWFramesContext *>(codec->hw_frames_ctx->data);
        pool->format = codec->pix_fmt = AV_PIX_FMT_VAAPI;
        pool->sw_format = AV_PIX_FMT_NV12;
        pool->width = codec->width = m.width;
        pool->height = codec->height = m.height;
        check(av_hwframe_ctx_init(codec->hw_frames_ctx), "VAAPI surface pool");
        codec->time_base = {1, m.fps};
        codec->framerate = {m.fps, 1};
        codec->max_b_frames = 0;
        codec->gop_size = key_interval;
        codec->color_range = AVCOL_RANGE_JPEG;
        codec->color_primaries = AVCOL_PRI_BT709;
        codec->color_trc = AVCOL_TRC_IEC61966_2_1;
        codec->colorspace = m.matrix;
        // The viewer sends a ceiling, not a constant traffic target. Give VCN
        // headroom for detailed text and the same 400 ms VBV budget as x264.
        // Explicit VBR: fail rather than let auto select unbounded constant QP.
        codec->rc_max_rate = m.kbps * 1000;
        codec->bit_rate = codec->rc_max_rate * 9 / 10;
        codec->rc_buffer_size = codec->rc_max_rate * 2 / 5;
        check(av_opt_set(codec->priv_data, "rc_mode", "VBR", 0), "VBR rate control");
        check(av_opt_set_int(codec->priv_data, "async_depth", 1, 0), "async depth");
        check(av_opt_set_int(codec->priv_data, "idr_interval", 0, 0), "IDR interval");
        // DCS6 requires P access units to start with a slice, not timing SEI.
        check(av_opt_set_int(codec->priv_data, "sei", 0, 0), "disable leading SEI");
        check(avcodec_open2(codec, encoder, nullptr), "open h264_vaapi");

        // Drivers can generate their own SPS instead of using FFmpeg's packed
        // headers. Stamp the VUI on keyframes without touching the picture data.
        const auto *filter = av_bsf_get_by_name("h264_metadata");
        if (!filter) throw std::runtime_error("h264_metadata unavailable");
        check(av_bsf_alloc(filter, &metadata), "allocate H.264 metadata filter");
        check(avcodec_parameters_from_context(metadata->par_in, codec), "H.264 parameters");
        metadata->time_base_in = codec->time_base;
        check(av_opt_set_int(metadata->priv_data, "video_full_range_flag", 1, 0), "full range");
        check(av_opt_set_int(metadata->priv_data, "colour_primaries", codec->color_primaries, 0), "primaries");
        check(av_opt_set_int(metadata->priv_data, "transfer_characteristics", codec->color_trc, 0), "transfer");
        check(av_opt_set_int(metadata->priv_data, "matrix_coefficients", m.matrix, 0), "matrix");
        check(av_bsf_init(metadata), "initialize H.264 metadata filter");
        mode = m;
        sequence = 0;
    }

    void encode() {
        const bool idr = sequence % key_interval == 0;
        check(av_hwframe_get_buffer(codec->hw_frames_ctx, surface, 0), "allocate surface");
        check(av_hwframe_transfer_data(surface, upload, 0), "upload NV12");
        surface->pts = sequence;
        surface->pict_type = idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
        check(avcodec_send_frame(codec, surface), "submit picture");
        av_frame_unref(surface);
        // EAGAIN is a failure: the sender waits for this reply before sending
        // another request, and an idle window may never change again.
        check(avcodec_receive_packet(codec, packet), "receive low-delay picture");
        if (packet->pts != sequence || packet->size <= 0 || packet->size > max_packet)
            throw std::runtime_error("invalid or reordered VAAPI picture");
        if (idr || (packet->flags & AV_PKT_FLAG_KEY)) {
            check(av_bsf_send_packet(metadata, packet), "submit keyframe");
            check(av_bsf_receive_packet(metadata, packet), "receive keyframe");
            if (packet->size > max_packet || !independent(packet))
                throw std::runtime_error("missing or invalid Annex B SPS/PPS/IDR");
        }
        reply(packet);
        av_packet_unref(packet);
        ++sequence;
    }

public:
    ~Worker() {
        av_packet_free(&packet);
        av_frame_free(&surface);
        av_frame_free(&upload);
        av_bsf_free(&metadata);
        avcodec_free_context(&codec);
        av_buffer_unref(&device);
    }

    void run(const char *node) {
        if (!upload || !surface || !packet) throw std::bad_alloc();
        uint8_t header[16];
        while (read_exact(header, sizeof(header), true)) {
            const Mode next = parse(header);
            if (next.width != mode.width || next.height != mode.height) resize(next);
            read_exact(upload->data[0], upload->buf[0]->size);
            if (!device)
                check(av_hwdevice_ctx_create(&device, AV_HWDEVICE_TYPE_VAAPI, node, nullptr, 0), "open render node");
            if (next != mode) configure(next);
            encode();
        }
    }
};
} // namespace

int main(int argc, char **argv) {
    struct stat st{};
    if (argc != 2 || stat(argv[1], &st) || !S_ISCHR(st.st_mode) ||
        major(st.st_rdev) != 226 || minor(st.st_rdev) < 128 || minor(st.st_rdev) >= 192) {
        fprintf(stderr, "Usage: %s /dev/dri/renderD<number>\n", argv[0]);
        return 2;
    }
    std::signal(SIGPIPE, SIG_IGN);
    try {
        Worker worker;
        worker.run(argv[1]);
        return 0;
    } catch (const std::exception& e) {
        fprintf(stderr, "SFV1: %s\n", e.what());
        return 1;
    }
}
