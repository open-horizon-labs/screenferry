#include "../host/receiver_decoder.hpp"
#include "../host/receiver_texture.hpp"
#include <cassert>

// x264, full-range SMPTE 170M, 16x16. Y=120 everywhere, Cb/Cr=80/176
// except column 1 (176/80) on the 4:4:4 IDR. Chroma alone draws the line.
static const uint8_t line[] = {
    0x00,0x00,0x00,0x01,0x67,0xf4,0x00,0x0a,0x91,0x96,0x47,0xb0,0x16,0xe0,0x40,0x40,
    0xc8,0x00,0x00,0x03,0x00,0x08,0x00,0x00,0x03,0x00,0x14,0x78,0x91,0x32,0x40,0x00,
    0x00,0x00,0x01,0x68,0xeb,0xc0,0xec,0x44,0x84,0x40,0x00,0x00,0x01,0x65,0x88,0x84,
    0x3a,0xd9,0xfc,0x0f,0x18,0xb9,0x4c,0x73,0x7f,0xf7,0xc9,0x1d,0x4a,0xfc,0x82,0x85,
    0x1f,0xfb,0x78,0x76,0xf0,0x0c,0x7e,0xff,0x55,0xc1,0x16,0xd5,0x3a,0x9d,0xd1,0xd0,
    0xed,0x06,0xf5,0x6a,0xde,0x00,0x1e,0x78,0xc6,0x75,0xac,0x65,0xd0,0x2d,0xcb,0x81,
    0xc2,0xf7,0x7e,0xbf,0xdd,0x9e,0xa3,0x67,0x46,0xa7,0x53,0xab,0x48,0xca,0x34,0x5e,
    0xad,0x42,0x8c,0x84,0x23,0x81
};
static const uint8_t legacy[] = {
    0x00,0x00,0x00,0x01,0x67,0x42,0xc0,0x0a,0xda,0x7b,0x01,0x6e,0x04,0x04,0x0c,0x80,
    0x00,0x00,0x03,0x00,0x80,0x00,0x00,0x03,0x01,0x47,0x89,0x13,0x50,0x00,0x00,0x00,
    0x01,0x68,0xce,0x0f,0xc8,0x00,0x00,0x01,0x65,0x88,0x84,0x3a,0x11,0x8a,0x00,0x02,
    0x00,0xf1,0xc0,0x00,0x41,0x56,0x38,0x00,0x08,0x2a,0x60
};

int main() {
    auto surface = SDL_CreateRGBSurfaceWithFormat(0, 16, 16, 32, SDL_PIXELFORMAT_RGBA32);
    assert(surface);
    auto renderer = SDL_CreateSoftwareRenderer(surface);
    assert(renderer);
    sf::VideoDecoder decoder;
    decoder.open(64 * 64, nullptr);
    auto frame = av_frame_alloc();
    assert(frame);
    {
        sf::VideoTexture video(renderer);
        auto present = [&](bool hasLine) {
            video.update(frame);
            assert(video.fullChroma() == hasLine);
            assert(SDL_RenderCopy(renderer, video.get(), nullptr, nullptr) == 0);
            SDL_RenderPresent(renderer);
            for (int y = 0; y < 16; ++y) {
                auto row = static_cast<const uint8_t *>(surface->pixels) + y * surface->pitch;
                for (int x = 0; x < 16; ++x) {
                    auto p = row + x * 4;
                    bool blue = hasLine && x == 1;
                    assert(std::abs(p[0] - (blue ? 53 : 187)) <= 4);
                    assert(std::abs(p[1] - (blue ? 138 : 102)) <= 4);
                    assert(std::abs(p[2] - (blue ? 205 : 35)) <= 4);
                }
            }
        };
        auto decode = [&](const auto &idr, bool hasLine) {
            AVPacket packet{};
            assert(av_new_packet(&packet, sizeof idr) == 0);
            std::memcpy(packet.data, idr, sizeof idr);
            int pictures = 0;
            decoder.decode(&packet, frame, [&] {
                assert(!frame->decode_error_flags && frame->color_range == AVCOL_RANGE_JPEG);
                present(hasLine);
                ++pictures;
            });
            assert(pictures == 1);
            av_packet_unref(&packet);
        };
        decode(legacy, false);
        decode(line, true);
        decode(legacy, false);
        decode(line, true);
        video.reset(); // Detach and resume with unchanged dimensions.
        assert(!video.fullChroma());
        decode(line, true);
        // A transferred VA-API picture still uses the ordinary IYUV upload.
        av_frame_unref(frame);
        frame->width = frame->height = 16;
        frame->format = AV_PIX_FMT_NV12;
        frame->color_range = AVCOL_RANGE_JPEG;
        assert(av_frame_get_buffer(frame, 0) == 0);
        for (int y = 0; y < 16; ++y) std::memset(frame->data[0] + y * frame->linesize[0], 120, 16);
        for (int y = 0; y < 8; ++y)
            for (int x = 0; x < 16; ++x) frame->data[1][y * frame->linesize[1] + x] = x % 2 ? 176 : 80;
        present(false);
    }
    av_frame_free(&frame);
    SDL_DestroyRenderer(renderer);
    SDL_FreeSurface(surface);
}
