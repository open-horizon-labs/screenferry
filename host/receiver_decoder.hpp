#pragma once

#include <array>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include <stdexcept>
#ifdef SF_VAAPI
#include <glob.h>
#endif
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/hwcontext.h>
#ifdef SF_VAAPI
#include <libavutil/hwcontext_vaapi.h>
#endif
#include <libswscale/swscale.h>
}

namespace sf {

class HevcOffer {
#ifdef SF_VAAPI
    static bool supportsMain(AVBufferRef *device) {
        auto *ctx = reinterpret_cast<const AVHWDeviceContext *>(device->data);
        auto display = static_cast<const AVVAAPIDeviceContext *>(ctx->hwctx)->display;
        VAConfigAttrib format{VAConfigAttribRTFormat, 0};
        if (vaGetConfigAttributes(display, VAProfileHEVCMain, VAEntrypointVLD, &format, 1) != VA_STATUS_SUCCESS ||
            format.value == VA_ATTRIB_NOT_SUPPORTED || !(format.value & VA_RT_FORMAT_YUV420)) return false;
        format.value = VA_RT_FORMAT_YUV420;
        VAConfigID config;
        if (vaCreateConfig(display, VAProfileHEVCMain, VAEntrypointVLD, &format, 1, &config) != VA_STATUS_SUCCESS)
            return false;
        vaDestroyConfig(display, config);
        return true;
    }

    static AVBufferRef *findDevice(const AVCodec *codec) {
        for (int i = 0; ; ++i) {
            auto *config = avcodec_get_hw_config(codec, i);
            if (!config) return nullptr;
            if (config->pix_fmt == AV_PIX_FMT_VAAPI &&
                (config->methods & AV_CODEC_HW_CONFIG_METHOD_HW_DEVICE_CTX)) break;
        }
        // A laptop may render and decode on different devices. Probe the exact
        // display FFmpeg will use, not the desktop's default video driver.
        glob_t nodes{};
        AVBufferRef *device = nullptr;
        if (!glob("/dev/dri/renderD*", 0, nullptr, &nodes)) {
            for (size_t i = 0; i < nodes.gl_pathc; ++i) {
                if (av_hwdevice_ctx_create(&device, AV_HWDEVICE_TYPE_VAAPI, nodes.gl_pathv[i], nullptr, 0) < 0)
                    continue;
                if (supportsMain(device)) break;
                av_buffer_unref(&device);
            }
        }
        globfree(&nodes);
        return device;
    }
#endif

public:
    const AVCodec *codec = nullptr;
    AVBufferRef *device = nullptr;

    explicit HevcOffer(bool enabled, bool probe = false) {
        if (!enabled) return;
        const char *mode = std::getenv("SCREENFERRY_HEVC");
        if (!mode && probe) mode = "auto";
        if (!mode) return;
        const bool software = !std::strcmp(mode, "software");
        if (!software && std::strcmp(mode, "auto")) return;
        // Require the native decoder even on hardware: it is the fallback if
        // a particular resolution or a later surface transfer fails.
        auto *native = avcodec_find_decoder_by_name("hevc");
        if (!native) return;
#ifdef SF_VAAPI
        if (!software) device = findDevice(native);
#endif
        if (software || device) codec = native;
    }
    HevcOffer(const HevcOffer &) = delete;
    ~HevcOffer() { av_buffer_unref(&device); }
};

class VideoDecoder {
    AVCodecContext *context = nullptr;
    AVFrame *surface = nullptr;
    const AVCodec *codec = nullptr;
    int maxPixels = 0;
    bool reported = false;

    // VA-API references cannot be moved into a software decoder. Keep just
    // the current compressed GOP (normally <=30 pictures), not a CPU shadow
    // decode. Switch to CPU before a missing IDR could grow it without bound.
    std::array<AVPacket *, 64> history{};
    unsigned count = 0, bytes = 0;

    void forget() {
        while (count) av_packet_unref(history[--count]);
        bytes = 0;
    }

    static AVPixelFormat vaapi(AVCodecContext *, const AVPixelFormat *formats) {
        for (; *formats != AV_PIX_FMT_NONE; ++formats)
            if (*formats == AV_PIX_FMT_VAAPI) return *formats;
        return AV_PIX_FMT_NONE; // Rebuild from the IDR rather than losing references.
    }

    bool start(AVBufferRef *device) {
        avcodec_free_context(&context);
        av_frame_free(&surface);
        context = avcodec_alloc_context3(codec);
        if (!context) throw std::bad_alloc();
        context->max_pixels = maxPixels;
        context->thread_type = FF_THREAD_SLICE; // No frame-thread delay on idle desktops.
        context->thread_count = device ? 1 : 4;
        context->err_recognition = AV_EF_EXPLODE;
        if (device) {
            surface = av_frame_alloc();
            context->get_format = vaapi;
            context->hw_device_ctx = av_buffer_ref(device);
            if (!surface || !context->hw_device_ctx) return false;
        }
        return avcodec_open2(context, codec, nullptr) >= 0;
    }

    bool hardware(AVPacket *packet, AVFrame *frame) {
        // Screenferry sends complete low-delay AUs. A VPS leads every IDR,
        // including mode changes. No future packet is guaranteed on idle.
        auto *p = packet->data;
        if (packet->size >= 6 && !p[0] && !p[1]) {
            int prefix = p[2] == 1 ? 3 : 4;
            if (p[prefix - 1] == 1 && p[prefix] == 0x40) forget();
        }
        if (count == history.size() || bytes + packet->size > 32 * 1024 * 1024 ||
            avcodec_send_packet(context, packet) < 0 || avcodec_receive_frame(context, surface) < 0 ||
            surface->format != AV_PIX_FMT_VAAPI || surface->decode_error_flags ||
            (surface->flags & AV_FRAME_FLAG_CORRUPT) || av_hwframe_transfer_data(frame, surface, 0) < 0 ||
            !sws_isSupportedInput(AVPixelFormat(frame->format)) || av_frame_copy_props(frame, surface) < 0)
            return false;
        av_frame_unref(surface);
        if (!history[count]) history[count] = av_packet_alloc();
        if (!history[count]) throw std::bad_alloc();
        bytes += packet->size;
        av_packet_move_ref(history[count++], packet);
        return true;
    }

    void report() {
        if (!reported && codec->id == AV_CODEC_ID_HEVC) {
            std::fprintf(stderr, "HEVC decoder: %s\n", surface ? "VA-API" : "software");
            reported = true;
        }
    }

public:
    VideoDecoder() = default;
    VideoDecoder(const VideoDecoder &) = delete;
    ~VideoDecoder() {
        for (auto &packet : history) av_packet_free(&packet);
        av_frame_free(&surface);
        avcodec_free_context(&context);
    }

    void open(int limit, const HevcOffer *hevc) {
        forget();
        maxPixels = limit;
        codec = hevc ? hevc->codec : avcodec_find_decoder(AV_CODEC_ID_H264);
        if (!codec) throw std::runtime_error("H.264 decoder unavailable");
        if (hevc && hevc->device && start(hevc->device)) return;
        if (!start(nullptr)) throw std::runtime_error(hevc ? "Cannot open HEVC decoder" : "Cannot open H.264 decoder");
    }

    template<class Publish>
    void decode(AVPacket *packet, AVFrame *frame, Publish publish) {
        if (surface) {
            if (!packet) return; // Each hardware packet already yielded its picture.
            if (hardware(packet, frame)) {
                report();
                publish();
                return;
            }
            av_frame_unref(frame);
            if (!start(nullptr)) throw std::runtime_error("Cannot open software HEVC decoder");
            reported = false;
            // These frames have already been delivered. Rebuild references
            // silently, then decode the failed packet with its original ACK tag.
            for (unsigned i = 0; i < count; ++i) {
                if (avcodec_send_packet(context, history[i]) < 0 || avcodec_receive_frame(context, frame) < 0 ||
                    frame->decode_error_flags) throw std::runtime_error("Cannot restore HEVC references");
                av_frame_unref(frame);
            }
            forget();
        }
        if (avcodec_send_packet(context, packet) < 0)
            throw std::runtime_error(codec->id == AV_CODEC_ID_HEVC ? "Invalid HEVC packet" : "Invalid H.264 packet");
        int result;
        while ((result = avcodec_receive_frame(context, frame)) == 0) {
            report();
            publish();
        }
        if (result != AVERROR(EAGAIN) && result != AVERROR_EOF)
            throw std::runtime_error("Cannot decode remote picture");
    }
};

} // namespace sf
