#pragma once

#include <SDL.h>
#include <stdexcept>
extern "C" {
#include <libavutil/frame.h>
#include <libswscale/swscale.h>
}

namespace sf {

inline void check(bool ok) {
    if (!ok) throw std::runtime_error(SDL_GetError());
}

inline bool fullRange(const AVFrame *frame) {
    return frame->color_range == AVCOL_RANGE_JPEG || frame->format == AV_PIX_FMT_YUVJ420P ||
           frame->format == AV_PIX_FMT_YUVJ444P;
}

inline bool rgbColors(SwsContext *sws, const AVFrame *frame) {
    const int *matrix = sws_getCoefficients(frame->colorspace == AVCOL_SPC_BT709 ? SWS_CS_ITU709 : SWS_CS_ITU601);
    return sws && sws_setColorspaceDetails(sws, matrix, fullRange(frame), matrix, 1, 0, 1 << 16, 1 << 16) >= 0;
}

// A new AVC keyframe can change the chroma format without a resize or
// codec switch. Select the texture from the decoded frame, not the offer.
class VideoTexture {
    SDL_Renderer *renderer;
    SDL_Texture *texture = nullptr;
    SwsContext *sws = nullptr;
    AVFrame *converted = nullptr;
    int w = 0, h = 0;
    AVPixelFormat format = AV_PIX_FMT_NONE;
    AVColorSpace space = AVCOL_SPC_UNSPECIFIED;
    bool full = false;

    void create(const AVFrame *frame) {
        reset();
        w = frame->width;
        h = frame->height;
        format = AVPixelFormat(frame->format);
        space = frame->colorspace;
        full = fullRange(frame);
        if (fullChroma()) {
            // Preserve independent chroma samples all the way to the RGB
            // matrix. Even at 1:1 scale swscale can otherwise subsample U/V.
            sws = sws_getContext(w, h, format, w, h, AV_PIX_FMT_BGRA, SWS_BILINEAR | SWS_FULL_CHR_H_INT,
                                 nullptr, nullptr, nullptr);
            if (!rgbColors(sws, frame)) throw std::runtime_error("Cannot convert 4:4:4 video to RGB");
        } else {
            SDL_SetYUVConversionMode(full ? SDL_YUV_CONVERSION_JPEG :
                space == AVCOL_SPC_BT709 ? SDL_YUV_CONVERSION_BT709 : SDL_YUV_CONVERSION_BT601);
            // Normal AVC is directly uploadable. Hardware HEVC can be NV12.
            if (format != AV_PIX_FMT_YUV420P && format != AV_PIX_FMT_YUVJ420P) {
                sws = sws_getContext(w, h, format, w, h, AV_PIX_FMT_YUV420P, SWS_BILINEAR, nullptr, nullptr, nullptr);
                if (!sws) throw std::runtime_error("Cannot convert remote picture");
                converted = av_frame_alloc();
                if (!converted) throw std::bad_alloc();
                converted->width = w;
                converted->height = h;
                converted->format = AV_PIX_FMT_YUV420P;
                if (av_frame_get_buffer(converted, 0) < 0) throw std::runtime_error("Cannot allocate video buffer");
            }
        }
        texture = SDL_CreateTexture(renderer, fullChroma() ? SDL_PIXELFORMAT_BGRA32 : SDL_PIXELFORMAT_IYUV,
                                    SDL_TEXTUREACCESS_STREAMING, w, h);
        check(texture);
    }

public:
    explicit VideoTexture(SDL_Renderer *r) : renderer(r) {}
    VideoTexture(const VideoTexture &) = delete;
    ~VideoTexture() { reset(); }

    SDL_Texture *get() const { return texture; }
    int width() const { return w; }
    int height() const { return h; }
    bool fullChroma() const { return format == AV_PIX_FMT_YUV444P || format == AV_PIX_FMT_YUVJ444P; }

    void reset() {
        SDL_DestroyTexture(texture);
        texture = nullptr;
        format = AV_PIX_FMT_NONE;
        av_frame_free(&converted);
        sws_freeContext(sws);
        sws = nullptr;
    }

    void update(const AVFrame *src) {
        if (w != src->width || h != src->height || format != src->format ||
            space != src->colorspace || full != fullRange(src)) create(src);
        if (fullChroma()) {
            void *pixels;
            int pitch[4]{};
            check(SDL_LockTexture(texture, nullptr, &pixels, pitch) == 0);
            uint8_t *dst[4]{static_cast<uint8_t *>(pixels)};
            int rows = sws_scale(sws, src->data, src->linesize, 0, h, dst, pitch);
            SDL_UnlockTexture(texture);
            if (rows != h) throw std::runtime_error("Cannot convert 4:4:4 picture");
            return;
        }
        if (converted) {
            if (sws_scale(sws, src->data, src->linesize, 0, h, converted->data, converted->linesize) != h)
                throw std::runtime_error("Cannot convert remote picture");
            src = converted;
        }
        check(SDL_UpdateYUVTexture(texture, nullptr, src->data[0], src->linesize[0], src->data[1],
                                   src->linesize[1], src->data[2], src->linesize[2]) == 0);
    }
};

} // namespace sf
