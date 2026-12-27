#include "encoder.hpp"
#include <algorithm>
#include <cerrno>
#include <cstring>
#include <drm_fourcc.h>
#include <stdexcept>
#include <poll.h>
#include <thread>
#include <unistd.h>
extern "C" {
#include <libavutil/frame.h>
#include <libavutil/intreadwrite.h>
#include <libavutil/opt.h>
#include <libavutil/time.h>
#include <libswscale/swscale.h>
}

namespace sf {
namespace {
AVPixelFormat source_format(uint32_t fourcc) {
    switch (fourcc) {
        case DRM_FORMAT_BGR888: return AV_PIX_FMT_RGB24; // P6, RGB bytes in memory
        case DRM_FORMAT_XRGB8888:
        case DRM_FORMAT_ARGB8888: return AV_PIX_FMT_BGRA;
        case DRM_FORMAT_XBGR8888:
        case DRM_FORMAT_ABGR8888: return AV_PIX_FMT_RGBA;
        default: throw std::runtime_error("Unsupported QEMU scanout format");
    }
}

void limit_rate(x264_param_t& params, int kbps) {
    params.rc.i_vbv_max_bitrate = kbps;
    params.rc.i_vbv_buffer_size = kbps / 8; // 125 ms, including the first IDR
}
}

bool EncoderOptions::parse(int count, char **args) {
    hevc = count && !std::strcmp(args[0], "--hevc");
    low_bandwidth = count > hevc && !std::strcmp(args[hevc], "--low-bandwidth");
    return count == hevc + low_bandwidth;
}

bool QemuRate::record(const uint8_t *seven) {
    if (seven[0] != 24) return false;
    const uint32_t bps = AV_RB32(seven + 1);
    // Keep opcode 24 normalized to 40 Mbps for both attachment types.
    // The wire budget can fall below the worker's supported encoder rate.
    const int kbps = int64_t(bps) * ceiling_kbps(fps) / 40000000;
    if (!AV_RB16(seven + 5) && kbps >= 500 && bps <= 40000000)
        requested.store(kbps, std::memory_order_relaxed);
    return true;
}

void QemuFlight::presented(uint32_t sequence, int64_t now) {
    // A rendered frame covers older frames superseded at the receiver.
    // Unsigned distance is valid across counter wrap; ignore stale reports.
    const uint32_t behind = sent - sequence;
    if (behind >= starts.size() || behind >= sent - shown) return;
    shown = sequence;
    // Include both the SSH hop and the viewer, at the encoder's cadence.
    // Growing queues must not inflate their own allowance.
    best = std::min(best, now - starts[(sequence - 1) % starts.size()]);
    window = 1 + (best * fps + 999999) / 1000000;
}

int64_t QemuFlight::delay(int64_t now) const {
    int64_t due = next;
    if (window && sent - shown >= window) {
        // A lost presentation must not strand the last update. Repeated
        // losses should not build an SSH backlog or waive the byte budget.
        const auto misses = std::min(4u, sent - shown - window);
        due = std::max(due, starts[(sent - 1) % starts.size()] + 200000 * (1 + misses));
    }
    return std::max<int64_t>(0, due - now);
}

void Nv12Stream::send_bytes(const uint8_t *data, size_t size) {
    while (size && !stopping) {
        ssize_t n = write(output_fd, data, size);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && errno == EAGAIN) {
            // A slow or abandoned SSH pipe must not prevent detaching this head.
            pollfd fd{output_fd, POLLOUT, 0};
            if (poll(&fd, 1, 50) >= 0 || errno == EINTR) continue;
        }
        if (n <= 0) throw std::runtime_error("Cannot write display stream");
        data += n;
        size -= n;
    }
}

void QemuEncoder::close() {
    sws_freeContext(sws); // Joins the slice workers before releasing their buffers.
    sws = nullptr;
    av_frame_free(&source);
    av_frame_free(&nv12);
}

void QemuEncoder::open(const Image& image, int encoded_width, int encoded_height) {
    close();
    const auto format = source_format(image.fourcc);
    // sws_scale_frame uses libswscale's persistent slice pool. It aligns NV12
    // output strips to row pairs, while letting the bilinear chroma filter read
    // across strip boundaries. Independent cropped inputs would create seams.
    const bool parallel = image.width == encoded_width && image.height == encoded_height
                          && image.height >= 256;
    const unsigned threads = parallel ? std::clamp(std::thread::hardware_concurrency(), 1u, 6u) : 1;
    sws = sws_alloc_context();
    const int *matrix = sws_getCoefficients(SWS_CS_ITU601);
    if (!sws || av_opt_set_int(sws, "srcw", image.width, 0) < 0
        || av_opt_set_int(sws, "srch", image.height, 0) < 0
        || av_opt_set_int(sws, "src_format", format, 0) < 0
        || av_opt_set_int(sws, "dstw", encoded_width, 0) < 0
        || av_opt_set_int(sws, "dsth", encoded_height, 0) < 0
        || av_opt_set_int(sws, "dst_format", AV_PIX_FMT_NV12, 0) < 0
        || av_opt_set_int(sws, "sws_flags", SWS_BILINEAR, 0) < 0
        || av_opt_set_int(sws, "threads", threads, 0) < 0
        || sws_init_context(sws, nullptr, nullptr) < 0
        || sws_setColorspaceDetails(sws, matrix, 1, matrix, 1, 0, 1<<16, 1<<16) < 0)
        throw std::runtime_error("Cannot convert QEMU scanout to full-range NV12");

    if (threads > 1) {
        source = av_frame_alloc();
        if (!source) throw std::bad_alloc();
        source->width = image.width;
        source->height = image.height;
        source->format = format;
    }
    nv12 = av_frame_alloc();
    if (!nv12) throw std::bad_alloc();
    nv12->width = encoded_width;
    nv12->height = encoded_height;
    nv12->format = AV_PIX_FMT_NV12;
    if (av_frame_get_buffer(nv12, 32) < 0) throw std::bad_alloc();

    width = image.width;
    height = image.height;
    fourcc = image.fourcc;
}

void Nv12Stream::open_software(int fps) {
    x264_param_t params;
    // Spend the extra time between pictures on compression, not a higher CRF.
    const char *preset = fps == low_fps ? "veryfast" : "ultrafast";
    if (x264_param_default_preset(&params, preset, "zerolatency") < 0)
        throw std::runtime_error("Cannot configure low-latency x264");
    params.i_log_level = X264_LOG_ERROR;
    params.i_width = width;
    params.i_height = height;
    params.i_csp = X264_CSP_NV12;
    params.vui.b_fullrange = 1;
    params.vui.i_colmatrix = AVCOL_SPC_SMPTE170M;
    params.i_fps_num = fps;
    params.i_fps_den = 1;
    params.i_keyint_max = 30;
    // Keep ultrafast's fixed IDR cadence on abrupt window changes too.
    if (fps == low_fps) params.i_scenecut_threshold = 0;
    params.b_repeat_headers = 1;
    params.b_annexb = 1;
    params.rc.i_rc_method = X264_RC_CRF;
    params.rc.f_rf_constant = 18;
    // Let x264 choose a level that also supports recovery after a resize.
    applied_kbps = ceiling_kbps(fps);
    limit_rate(params, applied_kbps);
    codec = x264_encoder_open(&params);
    if (!codec)
        throw std::runtime_error("Cannot open H.264 encoder");
}

void QemuEncoder::convert(const Image& image) {
    if (source) {
        // The caller keeps the snapshot alive until this synchronous call
        // returns. Give FFmpeg a read-only reference so it needn't copy it.
        source->data[0] = const_cast<uint8_t *>(image.pixels);
        source->linesize[0] = image.stride;
        source->buf[0] = av_buffer_create(source->data[0], size_t(image.stride) * image.height,
                                         [](void *, uint8_t *) {}, nullptr, AV_BUFFER_FLAG_READONLY);
        if (!source->buf[0]) throw std::bad_alloc();
        const int result = sws_scale_frame(sws, nv12, source);
        av_buffer_unref(&source->buf[0]);
        if (result < 0) throw std::runtime_error("Incomplete QEMU scanout conversion");
    } else {
        // Small frames and odd dimensions (resampling) stay single-threaded.
        const uint8_t *src[] = {image.pixels, nullptr, nullptr, nullptr};
        int stride[] = {image.stride, 0, 0, 0};
        if (sws_scale(sws, src, stride, 0, image.height, nv12->data, nv12->linesize) != nv12->height)
            throw std::runtime_error("Incomplete QEMU scanout conversion");
    }
}

int QemuEncoder::frame(const Image& image, const QemuRate& rate) {
    const int w = std::max(2, image.width & ~1), h = std::max(2, image.height & ~1);
    if (!nv12 || image.width != width || image.height != height || image.fourcc != fourcc)
        open(image, w, h);
    convert(image);
    return stream.frame(w, h, nv12->data[0], nv12->linesize[0], nv12->data[1], nv12->linesize[1], rate);
}

int Nv12Stream::frame(int w, int h, uint8_t *y, int y_stride, uint8_t *uv, int uv_stride, const QemuRate& rate) {
    if (stopping) return 0;
    const bool first = !width;
    if (width != w || height != h) {
        if (codec) x264_encoder_close(codec);
        codec = nullptr;
        width = w;
        height = h;
        x264_picture_init(&picture);
        picture.img.i_csp = X264_CSP_NV12;
        picture.img.i_plane = 2;
    }
    picture.img.plane[0] = y;
    picture.img.plane[1] = uv;
    picture.img.i_stride[0] = y_stride;
    picture.img.i_stride[1] = uv_stride;

    const bool was_hevc = offload.hevc();
    // Stay within SFV1's existing profiles, including on older hardware
    // workers. Below their floor, spend fewer pictures rather than shrinking
    // the desktop or forcing a codec fallback. x264 keeps its original clock.
    const int budget = rate.kbps();
    const int worker_fps = budget <= ceiling_kbps(low_fps) ? low_fps : rate.fps;
    const int worker_rate = std::max(budget, ceiling_kbps(worker_fps) / 4);
    int size = offload.encode(w, h, worker_rate, worker_fps, picture.img);
    const uint8_t *payload = offload.data();
    if (!size) {
        if (stopping) return 0;
        // Lazy open means a failed hardware request always re-encodes this
        // very frame as the first IDR of a fresh software stream.
        if (!codec) open_software(rate.fps);
        const int kbps = std::max(budget, 1000 * rate.fps / low_fps);
        if (kbps != applied_kbps) {
            x264_param_t params;
            x264_encoder_parameters(codec, &params);
            limit_rate(params, kbps);
            if (x264_encoder_reconfig(codec, &params) < 0)
                throw std::runtime_error("Cannot change H.264 rate limit");
            applied_kbps = kbps;
        }
        x264_picture_t output;
        x264_nal_t *nals;
        int count;
        size = x264_encoder_encode(codec, &nals, &count, &picture, &output);
        if (size <= 0 || size > Offload::max_packet)
            throw std::runtime_error("Invalid H.264 packet size");
        ++picture.i_pts;
        // x264 guarantees the NAL payloads of an access unit are contiguous.
        payload = nals[0].p_payload;
    }

    // Advertise only the codec that produced the first validated picture.
    // Mode changes stay in-band; only a live codec downgrade needs a marker.
    uint8_t header[12];
    if (first) {
        AV_WB16(header, w);
        AV_WB16(header + 2, h);
        AV_WB32(header + 4, offload.hevc() ? 0xbf800000u : 0x3f800000u); // fx = -1 for HEVC
        AV_WB32(header + 8, 0x3f800000);
        send_bytes(header, sizeof header);
    } else if (was_hevc && !offload.hevc()) {
        AV_WB32(header, 0);
        AV_WB64(header + 4, 0x5346430100ULL); // SFC1: H.264, followed by the x264 IDR
        send_bytes(header, sizeof header);
    }
    AV_WB32(header, size);
    AV_WB64(header + 4, av_gettime_relative() & ((1LL << 48) - 1));
    send_bytes(header, sizeof header);
    send_bytes(payload, size);
    return size;
}
}
