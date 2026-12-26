#include "encoder.hpp"
#include <algorithm>
#include <cerrno>
#include <drm_fourcc.h>
#include <stdexcept>
#include <poll.h>
#include <unistd.h>
extern "C" {
#include <libavutil/intreadwrite.h>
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
    if (picture.img.plane[0]) x264_picture_clean(&picture);
    sws_freeContext(sws);
    sws = nullptr;
}

void QemuEncoder::open(const Image& image, int encoded_width, int encoded_height) {
    close();
    // Scanout damage is already known. Convert directly into x264's picture,
    // resampling odd sizes instead of dropping the last row or column.
    sws = sws_getContext(image.width, image.height, source_format(image.fourcc),
                         encoded_width, encoded_height, AV_PIX_FMT_NV12,
                         SWS_BILINEAR, nullptr, nullptr, nullptr);
    const int *matrix = sws_getCoefficients(SWS_CS_ITU601);
    if (!sws || sws_setColorspaceDetails(sws, matrix, 1, matrix, 1, 0, 1<<16, 1<<16) < 0)
        throw std::runtime_error("Cannot convert QEMU scanout to full-range NV12");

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
    if (!codec || x264_picture_alloc(&picture, params.i_csp, (encoded_width + 31) & ~31, encoded_height) < 0)
        throw std::runtime_error("Cannot open QEMU H.264 encoder");
    width = image.width;
    height = image.height;
    fourcc = image.fourcc;
}

void QemuEncoder::frame(const Image& image, const QemuRate& rate) {
    const int w = std::max(2, image.width & ~1), h = std::max(2, image.height & ~1);
    const bool first = !codec;
    if (image.width != width || image.height != height || image.fourcc != fourcc)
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

    const uint8_t *src[] = {image.pixels, nullptr, nullptr, nullptr};
    int stride[] = {image.stride, 0, 0, 0};
    if (sws_scale(sws, src, stride, 0, image.height, picture.img.plane, picture.img.i_stride) != h)
        throw std::runtime_error("Incomplete QEMU scanout conversion");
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
