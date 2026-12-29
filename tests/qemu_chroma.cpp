#include "../host/qemu/encoder.hpp"
#include <algorithm>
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
void switch_back() {
    const int fd = memfd_create("qemu-switch", MFD_CLOEXEC);
    assert(fd >= 0);
    const std::atomic<bool> stop{false};
    sf::EncoderOptions options;
    options.text_clarity = true;
    sf::QemuEncoder encoder(fd, stop, options);
    sf::QemuRate rate;
    const auto *codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    auto *decoder = avcodec_alloc_context3(codec);
    auto *frame = av_frame_alloc();
    auto *packet = av_packet_alloc();
    assert(codec && decoder && frame && packet && avcodec_open2(decoder, codec, nullptr) == 0);
    constexpr int w = 1920, h = 1080;
    std::vector<uint32_t> pixels(w * h + 16);
    auto present = [&](bool refine = false) {
        const auto offset = lseek(fd, 0, SEEK_CUR);
        const int size = refine ? encoder.refine(rate)
            : encoder.frame({w, h, w * 4, DRM_FORMAT_XRGB8888,
                             reinterpret_cast<const uint8_t *>(pixels.data())}, rate);
        assert(size > 0 && size <= sf::Offload::max_packet);
        assert(av_new_packet(packet, size) == 0);
        assert(pread(fd, packet->data, size, offset + (offset ? 12 : 24)) == size);
        assert(avcodec_send_packet(decoder, packet) == 0 && avcodec_receive_frame(decoder, frame) == 0);
        assert(frame->width == w && frame->height == h);
        av_packet_unref(packet);
        return size;
    };
    present();
    uint8_t request[7] = {24};
    AV_WB32(request + 1, 4000000);
    assert(rate.record(request));
    // Full-color noise exceeds the protected frame's burst budget. The
    // very next text picture must decode without the discarded reference.
    uint32_t state = 42;
    for (auto& pixel : pixels) {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        pixel = state;
    }
    const int noisy_bytes = present();
    assert(noisy_bytes <= rate.kbps() * 125);
    assert(frame->pict_type == AV_PICTURE_TYPE_I);
    for (uint32_t bps : {4000000u, 500000u, 40000000u}) {
        AV_WB32(request + 1, bps);
        assert(rate.record(request));
        std::fill(pixels.begin(), pixels.end(), 0xf4f4f4);
        for (int y = 6; y < h - 16; y += 20)
            for (int x = 6; x < w - 12; x += 12)
                for (int j = 0; j < 14; ++j)
                    for (int k = 0; k < 8; ++k)
                        if (!k || !j || (j == 6 && (x + y) % 7))
                            pixels[(y+j)*w+x+k] = 0x555555;
        present();
        // Measure each line on its first presentation, not an average
        // across the whole screen or the eventual stationary picture.
        for (int y = 10; y < h - 12; y += 20) {
            auto *row = frame->data[0] + y * frame->linesize[0];
            int readable = 0;
            for (int x = 6; x < w - 12; x += 12)
                readable += row[x+10] - row[x] > 90;
            assert(readable > (w / 12) * 9 / 10);
        }
        std::fill(pixels.begin(), pixels.end(), 0x252525);
        present();
    }

    // A drop in link budget while waiting must cancel the optional frame
    // without advancing the reference chain or writing a partial packet.
    auto glyph = [](int x, int y) {
        return y % 19 < 12 && (x % 11 == 2 || x % 11 == 7 || y % 19 == 1) ? 32 : 238;
    };
    for (int y = 0; y < h; ++y)
        for (int x = 0; x < w; ++x)
            pixels[y*w+x] = glyph(x, y) * 0x010101;
    present();
    assert(encoder.refinement());
    const auto offset = lseek(fd, 0, SEEK_CUR);
    AV_WB32(request + 1, 4000000);
    assert(rate.record(request));
    assert(!encoder.refine(rate) && !encoder.refinement());
    assert(lseek(fd, 0, SEEK_CUR) == offset);
    AV_WB32(request + 1, 40000000);
    assert(rate.record(request));
    for (auto& pixel : pixels) pixel ^= 0xffffff;
    present();
    auto error = [&] {
        int64_t total = 0;
        for (int y = 0; y < h; ++y)
            for (int x = 0; x < w; ++x)
                total += std::abs(255 - glyph(x, y) - frame->data[0][y*frame->linesize[0]+x]);
        return total;
    };
    const auto before = error();
    std::fill(pixels.begin(), pixels.end(), 0); // caller has reused its capture buffer
    const int bytes = present(true);
    const auto after = error();
    std::printf("Desktop redraw: luma MAE %.2f -> %.2f, correction %d bytes\n",
                double(before)/(w*h), double(after)/(w*h), bytes);
    assert(after * 5 < before * 4);
    assert(!encoder.refinement() && !encoder.refine(rate));
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&decoder);
    close(fd);
}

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
    switch_back();
    check(true, DRM_FORMAT_XRGB8888); // VM scanout and packed SFBG
    check(true, DRM_FORMAT_BGR888);   // PPM mirror
    check(false, DRM_FORMAT_XRGB8888);
}
