#include "../host/qemu/encoder.hpp"
#include <cassert>
#include <cstdlib>
#include <drm_fourcc.h>
#include <sys/mman.h>
#include <unistd.h>
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/intreadwrite.h>
}

namespace {
// Decode what a viewer gets, not the converter's intermediate planes. A
// 4:2:0 round trip anywhere would average the one-pixel red/blue strokes.
void check(bool text, uint32_t format) {
    const int fd = memfd_create("qemu-chroma", MFD_CLOEXEC);
    assert(fd >= 0);
    const std::atomic<bool> stop{false};
    sf::EncoderOptions options;
    options.text_clarity = text;
    sf::QemuEncoder encoder(fd, stop, options);
    sf::QemuRate rate;
    const auto *codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    auto *decoder = avcodec_alloc_context3(codec);
    auto *frame = av_frame_alloc();
    auto *packet = av_packet_alloc();
    assert(codec && decoder && frame && packet && avcodec_open2(decoder, codec, nullptr) == 0);

    for (int i = 0; i < 4; ++i) {
        // Single-thread, sliced, then odd scanout resized to even wire dimensions.
        const int w = i < 2 ? 96 : i == 2 ? 130 : 133;
        const int h = i < 2 ? 64 : i == 2 ? 256 : 259;
        const int stride = w * (format == DRM_FORMAT_BGR888 ? 3 : 4);
        std::vector<uint8_t> pixels(stride * h + 64);
        for (int y = 0; y < h; ++y) {
            auto *p = pixels.data() + y * stride;
            for (int x = 0; x < w; ++x) {
                const bool red = text && ((x ^ y ^ i) & 1);
                const bool rgb = format == DRM_FORMAT_BGR888;
                p[red == rgb ? 0 : 2] = 255;
                if (!rgb) p[3] = (x & 2) ? 255 : 0; // alpha must not affect the image
                p += rgb ? 3 : 4;
            }
        }
        if (i == 1) {
            uint8_t request[7] = {24};
            AV_WB32(request + 1, 10000000);
            assert(rate.record(request));
        }
        assert(lseek(fd, 0, SEEK_SET) == 0);
        const int bytes = encoder.frame({w, h, stride, format, pixels.data()}, rate);
        const int width = w & ~1, height = h & ~1;
        const int offset = i ? 0 : 12;
        uint8_t header[12];
        if (!i) {
            assert(pread(fd, header, 12, 0) == 12);
            assert(AV_RB16(header) == width && AV_RB16(header + 2) == height);
            assert(AV_RB64(header + 4) == 0x3f8000003f800000ULL);
        }
        assert(pread(fd, header, 12, offset) == 12 && AV_RB32(header) == unsigned(bytes));
        assert(av_new_packet(packet, bytes) == 0);
        assert(pread(fd, packet->data, bytes, offset + 12) == bytes);
        const bool restart = i != 1;
        assert(AV_RB32(packet->data) == 1 && (packet->data[4] & 31) == (restart ? 7 : 1));
        if (restart && text) assert(packet->data[5] == 244); // High 4:4:4 Predictive SPS
        assert(avcodec_send_packet(decoder, packet) == 0 && avcodec_receive_frame(decoder, frame) == 0);
        assert(frame->width == width && frame->height == height);
        assert((frame->pict_type == AV_PICTURE_TYPE_I) == restart);
#ifdef AV_FRAME_FLAG_KEY
        assert(bool(frame->flags & AV_FRAME_FLAG_KEY) == restart);
#else
        assert(bool(frame->key_frame) == restart);
#endif
        assert(frame->color_range == AVCOL_RANGE_JPEG && frame->colorspace == AVCOL_SPC_SMPTE170M);
        if (text) assert(frame->format == AV_PIX_FMT_YUV444P || frame->format == AV_PIX_FMT_YUVJ444P);
        else assert(frame->format == AV_PIX_FMT_YUV420P || frame->format == AV_PIX_FMT_YUVJ420P);
        for (int y : {8, 9, height - 2}) {
            for (int x : {8, 9, 10, 11, width - 2}) {
                const bool red = text && ((x ^ y ^ i) & 1);
                auto sample = [&](int plane) {
                    const int scale = plane && !text ? 2 : 1;
                    return frame->data[plane][y / scale * frame->linesize[plane] + x / scale];
                };
                if (text && i == 3) {
                    // Resampling shifts the far edge by one pixel per axis.
                    // Near the origin, adjacent chroma must still alternate.
                    if (x < 12 && y < 12) {
                        assert(red ? sample(1) < 145 : sample(1) > 195);
                        assert(red ? sample(2) > 195 : sample(2) < 165);
                    }
                    continue;
                }
                assert(std::abs(sample(0) - (red ? 76 : 29)) < 12);
                assert(std::abs(sample(1) - (red ? 85 : 255)) < 12);
                assert(std::abs(sample(2) - (red ? 255 : 107)) < 12);
            }
        }
        av_packet_unref(packet);
    }
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&decoder);
    close(fd);
}
}

int main() {
    unsetenv("SCREENFERRY_ENCODER");
    check(true, DRM_FORMAT_XRGB8888); // VM scanout and packed SFBG
    check(true, DRM_FORMAT_BGR888);   // PPM mirror
    check(false, DRM_FORMAT_XRGB8888);
}
