#include "encoder.hpp"
#include <algorithm>
#include <cerrno>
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
    params.rc.i_vbv_buffer_size = kbps * 2 / 5; // Keep the original 400 ms burst budget.
}
}

bool QemuRate::record(const uint8_t *seven) {
    if (seven[0] != 24) return false;
    const uint32_t bps = AV_RB32(seven + 1);
    if (!AV_RB16(seven + 5) && bps >= 10000000 && bps <= ceiling_kbps * 1000)
        requested.store(bps / 1000, std::memory_order_relaxed);
    return true;
}

void QemuFlight::presented(uint32_t sequence, int64_t now) {
    // A rendered frame covers older frames superseded at the receiver.
    // Unsigned distance is valid across counter wrap; ignore stale reports.
    const uint32_t behind = sent - sequence;
    if (behind >= starts.size() || behind >= sent - shown) return;
    shown = sequence;
    // Include both the SSH hop and the viewer, at the source's 60 Hz.
    // Growing queues must not inflate their own allowance.
    best = std::min(best, now - starts[(sequence - 1) % starts.size()]);
    window = 1 + (best * 60 + 999999) / 1000000;
}

int64_t QemuFlight::delay(int64_t now) const {
    if (!window || sent - shown < window) return 0;
    // Permit a fresh picture after a dropped presentation, even on a
    // desktop with only one more update pending.
    return std::max<int64_t>(0, 200000 - (now - starts[(sent - 1) % starts.size()]));
}

void QemuEncoder::send_bytes(const uint8_t *data, size_t size) {
    while (size && !stopping) {
        ssize_t n = write(output_fd, data, size);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && errno == EAGAIN) {
            // A slow or abandoned SSH pipe must not prevent detaching this head.
            pollfd fd{output_fd, POLLOUT, 0};
            if (poll(&fd, 1, 50) >= 0 || errno == EINTR) continue;
        }
        if (n <= 0) throw std::runtime_error("Cannot write QEMU display stream");
        data += n;
        size -= n;
    }
}

void QemuEncoder::close() {
    if (codec) x264_encoder_close(codec);
    codec = nullptr;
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

    // x264 borrows the scaler's output directly, including its aligned strides.
    x264_picture_init(&picture);
    picture.img.i_csp = X264_CSP_NV12;
    picture.img.i_plane = 2;
    for (int i = 0; i < 2; ++i) {
        picture.img.plane[i] = nv12->data[i];
        picture.img.i_stride[i] = nv12->linesize[i];
    }

    x264_param_t params;
    if (x264_param_default_preset(&params, "ultrafast", "zerolatency") < 0)
        throw std::runtime_error("Cannot configure low-latency x264");
    params.i_log_level = X264_LOG_ERROR;
    params.i_width = encoded_width;
    params.i_height = encoded_height;
    params.i_csp = X264_CSP_NV12;
    params.vui.b_fullrange = 1;
    params.vui.i_colmatrix = AVCOL_SPC_SMPTE170M;
    params.i_fps_num = 60;
    params.i_fps_den = 1;
    params.i_keyint_max = 30;
    params.b_repeat_headers = 1;
    params.b_annexb = 1;
    params.rc.i_rc_method = X264_RC_CRF;
    params.rc.f_rf_constant = 18;
    // Let x264 choose a level that also supports recovery after a resize.
    applied_kbps = QemuRate::ceiling_kbps;
    limit_rate(params, applied_kbps);
    codec = x264_encoder_open(&params);
    if (!codec)
        throw std::runtime_error("Cannot open QEMU H.264 encoder");
    width = image.width;
    height = image.height;
    fourcc = image.fourcc;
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

void QemuEncoder::frame(const Image& image, const QemuRate& rate) {
    const int w = std::max(2, image.width & ~1), h = std::max(2, image.height & ~1);
    const bool first = !width;
    if (!codec || image.width != width || image.height != height || image.fourcc != fourcc)
        open(image, w, h);

    const int kbps = rate.kbps();
    if (kbps != applied_kbps) {
        x264_param_t params;
        x264_encoder_parameters(codec, &params);
        limit_rate(params, kbps);
        if (x264_encoder_reconfig(codec, &params) < 0)
            throw std::runtime_error("Cannot change QEMU H.264 rate limit");
        applied_kbps = kbps;
    }

    convert(image);
    x264_picture_t output;
    x264_nal_t *nals;
    int count;
    int size = x264_encoder_encode(codec, &nals, &count, &picture, &output);
    if (size <= 0 || size > 8 * 1024 * 1024)
        throw std::runtime_error("Invalid QEMU H.264 packet size");
    ++picture.i_pts;

    // Only the first mode has a wire header. Later mode switches start at
    // the new encoder's SPS/PPS and IDR, in the same packet stream.
    uint8_t header[12];
    if (first) {
        AV_WB16(header, w);
        AV_WB16(header + 2, h);
        AV_WB32(header + 4, 0x3f800000); // fx = fy = 1.0f
        AV_WB32(header + 8, 0x3f800000);
        send_bytes(header, sizeof header);
    }
    AV_WB32(header, size);
    AV_WB64(header + 4, av_gettime_relative() & ((1LL << 48) - 1));
    send_bytes(header, sizeof header);
    // x264 guarantees the NAL payloads of an access unit are contiguous.
    send_bytes(nals[0].p_payload, size);
}
}
