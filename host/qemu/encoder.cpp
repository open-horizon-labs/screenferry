#include "encoder.hpp"
#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstdio>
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

// Leave the original QP 42 protection in place on a constrained link.
constexpr int clarity_kbps = 30000;
constexpr int64_t settle_us = 300000;

void limit_rate(x264_param_t& params, int kbps) {
    params.rc.i_vbv_max_bitrate = kbps;
    params.rc.i_vbv_buffer_size = kbps / 8; // 125 ms, including the first IDR
}
}

bool EncoderOptions::parse(int count, char **args) {
    hevc = count && !std::strcmp(args[0], "--hevc");
    low_bandwidth = count > hevc && !std::strcmp(args[hevc], "--low-bandwidth");
    text_clarity = count == 1 && !std::strcmp(args[0], "--text-clarity");
    return text_clarity || count == hevc + low_bandwidth;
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

void QemuEncoder::send_bytes(const uint8_t *data, size_t size) {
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
    sws_freeContext(tile_sws);
    sws_freeContext(edge_sws);
    sws = tile_sws = edge_sws = nullptr;
    av_frame_free(&source);
    av_frame_free(&converted);
}

static SwsContext *make_scaler(int w, int h, AVPixelFormat format, int encoded_width, int encoded_height,
                               AVPixelFormat destination, unsigned threads) {
    const int flags = destination == AV_PIX_FMT_YUV444P ? SWS_BILINEAR | SWS_FULL_CHR_H_INP : SWS_BILINEAR;
    auto *sws = sws_alloc_context();
    const int *matrix = sws_getCoefficients(SWS_CS_ITU601);
    if (!sws || av_opt_set_int(sws, "srcw", w, 0) < 0
        || av_opt_set_int(sws, "srch", h, 0) < 0
        || av_opt_set_int(sws, "src_format", format, 0) < 0
        || av_opt_set_int(sws, "dstw", encoded_width, 0) < 0
        || av_opt_set_int(sws, "dsth", encoded_height, 0) < 0
        || av_opt_set_int(sws, "dst_format", destination, 0) < 0
        || av_opt_set_int(sws, "sws_flags", flags, 0) < 0
        || av_opt_set_int(sws, "threads", threads, 0) < 0
        || sws_init_context(sws, nullptr, nullptr) < 0
        || sws_setColorspaceDetails(sws, matrix, 1, matrix, 1, 0, 1<<16, 1<<16) < 0) {
        sws_freeContext(sws);
        return nullptr;
    }
    return sws;
}

void QemuEncoder::open(const Image& image, int encoded_width, int encoded_height) {
    close();
    const auto format = source_format(image.fourcc);
    const auto destination = text_clarity ? AV_PIX_FMT_YUV444P : AV_PIX_FMT_NV12;
    // sws_scale_frame uses libswscale's persistent slice pool. It aligns NV12
    // output strips to row pairs, while letting the bilinear chroma filter read
    // across strip boundaries. Independent cropped inputs would create seams.
    const bool parallel = image.width == encoded_width && image.height == encoded_height
                          && image.height >= 256;
    const unsigned threads = parallel ? std::clamp(std::thread::hardware_concurrency(), 1u, 6u) : 1;
    sws = make_scaler(image.width, image.height, format, encoded_width, encoded_height, destination, threads);
    if (!sws) throw std::runtime_error("Cannot convert QEMU scanout to full-range YUV");

    if (threads > 1) {
        source = av_frame_alloc();
        if (!source) throw std::bad_alloc();
        source->width = image.width;
        source->height = image.height;
        source->format = format;
    }
    converted = av_frame_alloc();
    if (!converted) throw std::bad_alloc();
    converted->width = encoded_width;
    converted->height = encoded_height;
    converted->format = destination;
    if (av_frame_get_buffer(converted, 32) < 0) throw std::bad_alloc();

    source_width = image.width;
    source_height = image.height;
    fourcc = image.fourcc;
}

static x264_t *open_software(int width, int height, int fps, bool text_clarity, bool protect_text = true) {
    x264_param_t params;
    // Spend the extra time between pictures on compression, not a higher CRF.
    const char *preset = fps == low_fps ? "veryfast" : "ultrafast";
    if (x264_param_default_preset(&params, preset, "zerolatency") < 0)
        return nullptr;
    params.i_log_level = X264_LOG_ERROR;
    params.i_width = width;
    params.i_height = height;
    params.i_csp = text_clarity ? X264_CSP_I444 : X264_CSP_NV12;
    if (text_clarity) {
        params.i_bitdepth = 8;
        params.b_cabac = 1; // Compress repeated glyphs instead of spending the burst on them.
        params.b_deblocking_filter = 1;
        if (protect_text) {
            // x264 requires nonzero AQ for per-picture macroblock offsets.
            // Keep its own variance adjustment below one quantizer step.
            params.rc.i_aq_mode = X264_AQ_VARIANCE;
            params.rc.f_aq_strength = 0.001f;
            params.rc.i_qp_min = 16;
        }
    }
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
    // On a scene change, VBV can erase entire rows of strokes to fit a
    // nominal frame interval. The first picture must be readable on its own.
    // Prefer a larger, byte-paced picture to emergency quantization.
    if (text_clarity && protect_text) params.rc.i_qp_max = 42;
    // Let x264 choose a level that also supports recovery after a resize.
    limit_rate(params, ceiling_kbps(fps));
    return x264_encoder_open(&params);
}

int probe_text_clarity() {
    auto *codec = open_software(64, 64, 60, true);
    if (!codec) return 1;
    x264_encoder_close(codec);
    std::puts("AVC444");
    return 0;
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
        const int result = sws_scale_frame(sws, converted, source);
        av_buffer_unref(&source->buf[0]);
        if (result < 0) throw std::runtime_error("Incomplete QEMU scanout conversion");
    } else {
        // Small frames and resampling stay single-threaded.
        const uint8_t *src[] = {image.pixels, nullptr, nullptr, nullptr};
        int stride[] = {image.stride, 0, 0, 0};
        if (sws_scale(sws, src, stride, 0, image.height, converted->data, converted->linesize) != converted->height)
            throw std::runtime_error("Incomplete QEMU scanout conversion");
    }
}

void WindowDamage::add(int x, int y, int w, int h) {
    if (full) return;
    const int first = x / tile_width, last = (x + w - 1) / tile_width;
    const uint64_t mask = (UINT64_MAX << first) & (UINT64_MAX >> (63 - last));
    for (int row = y / tile_height; row <= (y + h - 1) / tile_height; ++row)
        rows[row] |= mask;
}

bool QemuEncoder::convert_tiles(const Image& image, const WindowDamage& damage) {
    // Only unscaled I444 with full horizontal chroma input is pixel-local.
    // Update the same planes used by both x264 and the idle correction.
    constexpr int tw = WindowDamage::tile_width, th = WindowDamage::tile_height;
    if (!text_clarity || image.fourcc != DRM_FORMAT_XRGB8888 || image.height < th ||
        image.width != converted->width || image.height != converted->height) return false;
    int tiles = 0;
    for (auto row : damage.rows) tiles += __builtin_popcountll(row);
    // Large changes are better suited to the full-frame parallel scaler.
    if (!tiles || tiles * tw * th > image.width * image.height / 4) return false;

    const int strides[] = {image.stride, 0, 0, 0};
    for (int top = 0; top < image.height; top += th) {
        // Slide the bottom tile up; right-edge widths instead get their own
        // context to keep every destination pointer aligned for SIMD stores.
        const int y = std::min(top, image.height - th);
        for (auto bits = damage.rows[top / th]; bits; bits &= bits - 1) {
            const int x = __builtin_ctzll(bits) * tw;
            const int w = std::min(tw, image.width - x);
            auto& scaler = w == tw ? tile_sws : edge_sws;
            if (!scaler) {
                scaler = make_scaler(w, th, AV_PIX_FMT_BGRA, w, th, AV_PIX_FMT_YUV444P, 1);
                if (!scaler) return false;
            }
            const uint8_t *src[] = {image.pixels + y * image.stride + x * 4, nullptr, nullptr, nullptr};
            uint8_t *dst[4]{};
            for (int i = 0; i < 3; ++i)
                dst[i] = converted->data[i] + y * converted->linesize[i] + x;
            if (sws_scale(scaler, src, strides, 0, th, dst, converted->linesize) != th) return false;
        }
    }
    return true;
}

int QemuEncoder::frame(const Image& image, const QemuRate& rate, const WindowDamage *damage) {
    if (!converted || image.width != source_width || image.height != source_height || image.fourcc != fourcc) {
        // The display protocol requires even dimensions, including for I444.
        int w = std::max(2, image.width & ~1);
        int h = std::max(2, image.height & ~1);
        // QEMU can expose a larger surface than the wire supports. Fit the
        // whole desktop, keeping pointer coordinates relative to the original.
        if (w > desktop_max_width || h > desktop_max_height) {
            const double scale = std::min(double(desktop_max_width) / w, double(desktop_max_height) / h);
            w = std::max(2, int(w * scale) & ~1);
            h = std::max(2, int(h * scale) & ~1);
        }
        // x264 pads to whole macroblocks before cropping. Only resample
        // for that padding when the coded picture would exceed the budget.
        if (((w + 15) & ~15) * ((h + 15) & ~15) > desktop_max_pixels) {
            const double scale = std::min(1., std::sqrt(double(desktop_max_pixels) / (w * h)));
            w = int(w * scale) & ~15;
            h = int(h * scale) & ~15;
        }
        open(image, w, h);
        damage = nullptr;
    }
    if (!damage || damage->full || !convert_tiles(image, *damage)) convert(image);
    return encode(converted->width, converted->height, converted->data, converted->linesize, rate);
}

int QemuEncoder::refine(const QemuRate& rate) {
    if (!refine_at) return 0;
    refine_at = 0;
    // Reuse the last conversion, never a borrowed capture or a new snapshot.
    return encode(width, height, converted->data, converted->linesize, rate, true);
}

int QemuEncoder::frame_nv12(int w, int h, uint8_t *pixels, const QemuRate& rate) {
    if (text_clarity) throw std::runtime_error("Text clarity needs RGB capture");
    uint8_t *planes[] = {pixels, pixels + w * h};
    const int strides[] = {w, w};
    return encode(w, h, planes, strides, rate);
}

int QemuEncoder::encode(int w, int h, uint8_t *const planes[], const int strides[], const QemuRate& rate,
                        bool refining) {
    if (stopping) return 0;
    const bool first = !width;
    if (width != w || height != h) {
        refine_at = 0;
        if (codec) x264_encoder_close(codec);
        codec = nullptr;
        width = w;
        height = h;
        x264_picture_init(&picture);
        picture.img.i_csp = text_clarity ? X264_CSP_I444 : X264_CSP_NV12;
        picture.img.i_plane = text_clarity ? 3 : 2;
    }
    for (int i = 0; i < picture.img.i_plane; ++i) {
        picture.img.plane[i] = planes[i];
        picture.img.i_stride[i] = strides[i];
    }

    const bool was_hevc = offload.hevc();
    // Stay within SFV1's existing profiles, including on older hardware
    // workers. Below their floor, spend fewer pictures rather than shrinking
    // the desktop or forcing a codec fallback. x264 keeps its original clock.
    const int budget = rate.kbps();
    const bool sharpen = text_clarity && budget >= clarity_kbps;
    if (refining && !sharpen) return 0;
    if (sharpen) {
        // VBV may raise the base QP to 42 even on a forced-QP picture.
        // Apply the offset after that decision: at most 36 in motion, 26
        // once still. Backoff can remove the offset without restarting x264.
        auto& offsets = refining ? still_offsets : motion_offsets;
        offsets.resize(((w + 15) / 16) * ((h + 15) / 16), refining ? -16.f : -6.f);
        picture.prop.quant_offsets = offsets.data();
    } else {
        picture.prop.quant_offsets = nullptr;
    }
    int size = 0;
    if (!text_clarity) {
        const int worker_fps = budget <= ceiling_kbps(low_fps) ? low_fps : rate.fps;
        const int worker_rate = std::max(budget, ceiling_kbps(worker_fps) / 4);
        size = offload.encode(w, h, worker_rate, worker_fps, picture.img);
    }
    const uint8_t *payload = offload.data();
    bool retry = false;
    while (size == 0) {
        if (stopping) return 0;
        // Lazy open means a failed hardware request always re-encodes this
        // very frame as the first IDR of a fresh software stream.
        if (!codec) {
            codec = open_software(w, h, rate.fps, text_clarity, !retry);
            if (!codec) throw std::runtime_error("Cannot open H.264 encoder");
            applied_kbps = ceiling_kbps(rate.fps);
        }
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
        // A quantizer ceiling makes VBV a soft limit. Allow one second
        // of link credit, with half a second at the codec floor for text
        // even during backoff. Flight and the relay still pace every byte.
        // Replace pathological pictures with a VBV-only IDR. Restart again
        // afterwards so no delta references the discarded picture.
        const int burst_bytes = std::max(budget, kbps / 2) * 1000 / 8;
        // Don't replace a good picture with a worse fallback or queue more
        // than 250 ms of optional traffic. Restart before the next real delta.
        if (refining && size > std::min(Offload::max_packet, budget * 250 / 8)) {
            x264_encoder_close(codec);
            codec = nullptr;
            return 0;
        }
        if (text_clarity && !retry && size > std::min(Offload::max_packet, burst_bytes)) {
            x264_encoder_close(codec);
            codec = nullptr;
            retry = true;
            picture.prop.quant_offsets = nullptr;
            size = 0;
            continue;
        }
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
    encoded_at = av_gettime_relative();
    AV_WB64(header + 4, encoded_at & ((1LL << 48) - 1));
    send_bytes(header, sizeof header);
    send_bytes(payload, size);
    // Small changes (including the last cursor update) postpone an owed
    // repair but do not start a stream of idle repeats by themselves.
    if (sharpen && !retry && !refining && (refine_at || int64_t(size) * 8 * rate.fps > budget * 1000))
        refine_at = av_gettime_relative() + settle_us;
    else
        refine_at = 0;
    if (retry) {
        x264_encoder_close(codec);
        codec = nullptr;
    }
    return size;
}
}
