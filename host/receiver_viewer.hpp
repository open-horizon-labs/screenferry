#pragma once

#include "receiver_input.hpp"
#include <atomic>
#include <sys/socket.h>
#include <thread>
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/intreadwrite.h>
#include <libswscale/swscale.h>
}

namespace sf {

// Never read back the SDL window. The decoder's reference-counted picture
// excludes letterboxing, local UI and any other surface on the desktop.
class Viewer {
    int fd;
    bool armed = false;
    uint8_t command[5];
    size_t received = 0;
    std::thread encoder;
    std::atomic<bool> encoding{false};

    static bool encode(const AVFrame *source, AVPacket *png) {
        const AVCodec *codec = avcodec_find_encoder(AV_CODEC_ID_PNG);
        if (!codec || !png) return false;
        auto *context = avcodec_alloc_context3(codec);
        auto *rgb = av_frame_alloc();
        SwsContext *sws = nullptr;
        bool ok = false;
        if (context && rgb) {
            context->width = rgb->width = source->width;
            context->height = rgb->height = source->height;
            rgb->format = context->pix_fmt = AV_PIX_FMT_RGB24;
            context->time_base = {1, 1};
            context->thread_count = 1; // One still image, no delayed frame-thread output.
            context->compression_level = 2;
            sws = sws_getContext(source->width, source->height, AVPixelFormat(source->format),
                                 rgb->width, rgb->height, context->pix_fmt, SWS_BILINEAR, nullptr, nullptr, nullptr);
            const int *matrix = sws_getCoefficients(source->colorspace == AVCOL_SPC_BT709 ? SWS_CS_ITU709 : SWS_CS_ITU601);
            bool full = source->color_range == AVCOL_RANGE_JPEG || source->format == AV_PIX_FMT_YUVJ420P;
            ok = sws && sws_setColorspaceDetails(sws, matrix, full, matrix, 1, 0, 1 << 16, 1 << 16) >= 0 &&
                 av_frame_get_buffer(rgb, 0) >= 0 &&
                 sws_scale(sws, source->data, source->linesize, 0, source->height, rgb->data, rgb->linesize) == rgb->height &&
                 avcodec_open2(context, codec, nullptr) >= 0 && avcodec_send_frame(context, rgb) >= 0 &&
                 avcodec_receive_packet(context, png) >= 0 && png->size > 0 && png->size <= 32 * 1024 * 1024;
        }
        sws_freeContext(sws);
        av_frame_free(&rgb);
        avcodec_free_context(&context);
        return ok;
    }

    void screenshot(AVFrame *frame, bool clickable) {
        AVPacket *png = av_packet_alloc();
        uint8_t header[9]{};
        if (encode(frame, png)) {
            header[0] = clickable ? 2 : 1;
            AV_WB16(header + 1, frame->width);
            AV_WB16(header + 3, frame->height);
            AV_WB32(header + 5, png->size);
        }
        av_frame_free(&frame);
        bool sent = send(fd, header, sizeof header, MSG_NOSIGNAL) == sizeof header;
        if (sent && header[0]) sent = send(fd, png->data, png->size, MSG_NOSIGNAL) == png->size;
        if (!sent) shutdown(fd, SHUT_RDWR);
        av_packet_free(&png);
        encoding = false;
    }

public:
    explicit Viewer(int socket) : fd(socket) {}
    ~Viewer() {
        if (fd >= 0) shutdown(fd, SHUT_RDWR);
        if (encoder.joinable()) encoder.join();
        if (fd >= 0) close(fd);
    }

    bool enabled() const { return fd >= 0; }
    void invalidate() { armed = false; }
    void ready() {
        if (enabled() && send(fd, "R", 1, MSG_DONTWAIT | MSG_NOSIGNAL) != 1) shutdown(fd, SHUT_RDWR);
    }

    // Only the SDL thread touches input and decides which frame is current.
    // One request at a time; a slow PNG encode or reader never stalls video.
    void poll(Input &input, const AVFrame *frame) {
        if (!frame) invalidate();
        if (!enabled() || encoding) return;
        ssize_t n = recv(fd, command + received, sizeof command - received, MSG_DONTWAIT);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return;
        if (n <= 0) {
            close(fd);
            fd = -1;
            return;
        }
        received += n;
        if (received < sizeof command) return;
        received = 0;
        const bool valid = std::exchange(armed, false);
        if (command[0] == 0) {
            if (encoder.joinable()) encoder.join();
            if (auto *copy = frame ? av_frame_clone(frame) : nullptr) {
                encoding = true;
                armed = input.canClick();
                try {
                    encoder = std::thread(&Viewer::screenshot, this, copy, armed);
                    return;
                } catch (const std::system_error&) {
                    av_frame_free(&copy);
                    encoding = armed = false;
                }
            }
            uint8_t empty[9]{};
            if (send(fd, empty, sizeof empty, MSG_DONTWAIT | MSG_NOSIGNAL) != sizeof empty) shutdown(fd, SHUT_RDWR);
        } else {
            uint8_t ok = command[0] == 1 && frame && valid &&
                input.click(AV_RB16(command + 1), AV_RB16(command + 3), frame->width, frame->height);
            if (send(fd, &ok, 1, MSG_DONTWAIT | MSG_NOSIGNAL) != 1) shutdown(fd, SHUT_RDWR);
        }
    }
};

} // namespace sf
