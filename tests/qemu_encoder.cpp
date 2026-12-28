#include "qemu/encoder.hpp"
#include <cassert>
#include <cstring>
#include <dlfcn.h>
#include <drm_fourcc.h>
#include <fcntl.h>
#include <stdexcept>
#include <unistd.h>
extern "C" {
#include <libswscale/swscale.h>
}

namespace {
std::vector<uint8_t> reference;
int width, height;
unsigned checked = 0;

void compare(sf::QemuEncoder& encoder, uint32_t fourcc, AVPixelFormat format, int w, int h,
             int scaled_width = 0, int scaled_height = 0) {
    width = scaled_width ? scaled_width : w & ~1;
    height = scaled_height ? scaled_height : h & ~1;
    const int bytes = format == AV_PIX_FMT_RGB24 ? 3 : 4;
    auto *sws = sws_getContext(w, h, format, width, height, AV_PIX_FMT_NV12,
                               SWS_BILINEAR, nullptr, nullptr, nullptr);
    const int *matrix = sws_getCoefficients(SWS_CS_ITU601);
    assert(sws && sws_setColorspaceDetails(sws, matrix, 1, matrix, 1, 0, 1<<16, 1<<16) >= 0);
    const int pitch = (width + 31) & ~31;
    reference.resize(pitch * height * 3 / 2);
    uint8_t *dst[4] = {reference.data(), reference.data() + pitch * height};
    int strides[4] = {pitch, pitch};
    sf::QemuRate rate;
    // Change both storage and stride without reopening the converter. Noise on
    // every row exposes UV differences at even a single strip boundary.
    unsigned seed = 42;
    for (int padding : {0, 16}) {
        const int stride = w * bytes + padding;
        std::vector<uint8_t> pixels(stride * h + 64);
        for (auto& pixel : pixels) {
            seed = seed * 1664525u + 1013904223u;
            pixel = seed >> 24;
        }
        const uint8_t *src[4] = {pixels.data()};
        int src_stride[4] = {stride};
        assert(sws_scale(sws, src, src_stride, 0, h, dst, strides) == height);
        const unsigned before = checked;
        encoder.frame({w, h, stride, fourcc, pixels.data()}, rate);
        assert(checked == before + 1);
    }
    sws_freeContext(sws);
}
}

// Inspect both planes before lossy compression, then run the real encoder.
extern "C" int x264_encoder_encode(x264_t *codec, x264_nal_t **nals, int *count,
                                   x264_picture_t *picture, x264_picture_t *output) {
    static auto encode = reinterpret_cast<decltype(&x264_encoder_encode)>(
        dlsym(RTLD_NEXT, "x264_encoder_encode"));
    assert(encode && picture->img.i_csp == X264_CSP_NV12 && picture->img.i_plane == 2);
    const int pitch = (width + 31) & ~31;
    for (int plane = 0; plane < 2; ++plane) {
        for (int y = 0; y < (height >> plane); ++y) {
            const auto *actual = picture->img.plane[plane] + y * picture->img.i_stride[plane];
            const auto *expected = reference.data() + (plane * height + y) * pitch;
            assert(!memcmp(actual, expected, width));
        }
    }
    ++checked;
    return encode(codec, nals, count, picture, output);
}

int main() {
    const int fd = open("/dev/null", O_WRONLY);
    assert(fd >= 0);
    std::atomic<bool> stopping{false};
    for (auto [fourcc, format] : {std::pair{DRM_FORMAT_XRGB8888, AV_PIX_FMT_BGRA},
                                  std::pair{DRM_FORMAT_XBGR8888, AV_PIX_FMT_RGBA},
                                  std::pair{DRM_FORMAT_BGR888, AV_PIX_FMT_RGB24}}) {
        sf::QemuEncoder encoder(fd, stopping);
        compare(encoder, fourcc, format, 1280, 800);
        compare(encoder, fourcc, format, 3024, 1964);
        compare(encoder, fourcc, format, 1281, 801);
        compare(encoder, fourcc, format, 642, 254);
        compare(encoder, fourcc, format, 642, 256);
        try {
            encoder.frame({642, 256, 0, DRM_FORMAT_INVALID, nullptr}, sf::QemuRate{});
            assert(false);
        } catch (const std::runtime_error&) {
            // Reopen the previous mode after a failed resize.
        }
        compare(encoder, fourcc, format, 642, 256);
        // Out-of-range guest surfaces still map the whole image to the viewer.
        compare(encoder, fourcc, format, 6400, 100, 5120, 80);
        compare(encoder, fourcc, format, 80, 2880, 64, 2304);
        compare(encoder, fourcc, format, 1920, 1082);
    }
    close(fd);
}
