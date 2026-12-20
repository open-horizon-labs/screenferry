#include "pipeline.hpp"
#include <algorithm>
#include <drm_fourcc.h>
#include <stdexcept>
#include <xxhash.h>
extern "C" {
#include <libswscale/swscale.h>
}

namespace sf {
namespace {
constexpr int block = 64;

AVPixelFormat source_format(uint32_t format) {
    switch (format) {
        case DRM_FORMAT_XRGB8888:
        case DRM_FORMAT_ARGB8888: return AV_PIX_FMT_BGRA;
        case DRM_FORMAT_XBGR8888:
        case DRM_FORMAT_ABGR8888: return AV_PIX_FMT_RGBA;
        default: throw std::runtime_error("Unsupported SHM pixel format");
    }
}

// Reading the AVE's write-combined mapping back pixel by pixel can cost
// seconds. Filter from cached luma into a write-only destination instead.
void enhance(const uint8_t *src, uint8_t *dst, int stride, int w, int h) {
    std::copy_n(src, w, dst);
    for (int row = 1; row < h - 1; ++row) {
        src += stride;
        dst += stride;
        dst[0] = src[0];
        for (int x = 1; x < w - 1; ++x) {
            int edge = 4 * src[x] - src[x-1] - src[x+1] - src[x-stride] - src[x+stride];
            dst[x] = std::clamp(src[x] + edge / 8, 0, 255);
        }
        dst[w-1] = src[w-1];
    }
    std::copy_n(src + stride, w, dst + stride);
}

class Cpu final : public Converter {
    std::vector<uint64_t> hashes;
    std::vector<uint8_t> luma;
    SwsContext *sws = nullptr;

public:
    ~Cpu() override { sws_freeContext(sws); }
    Changes convert(const Image& src, const std::vector<Target>& targets, unsigned force, bool sharpen) override {
        const int width = src.width / int(targets.size()), height = src.height;
        const int across = (width + block - 1) / block;
        bool first = hashes.empty();
        if (first) {
            hashes.resize(targets.size() * across * ((height + block - 1) / block));
            sws = sws_getContext(width, height, source_format(src.fourcc), width, height, AV_PIX_FMT_NV12,
                                 SWS_FAST_BILINEAR, nullptr, nullptr, nullptr);
            const int *matrix = sws_getCoefficients(SWS_CS_ITU601);
            if (!sws || sws_setColorspaceDetails(sws, matrix, 1, matrix, 1, 0, 1<<16, 1<<16) < 0)
                throw std::runtime_error("Cannot convert RGB to full-range NV12");
        }
        unsigned mask = 0, area = 0;
        size_t index = 0;
        for (unsigned side = 0; side < targets.size(); ++side) {
            const uint8_t *start = src.pixels + 4 * side * width;
            if (!sharpen) {
                // Hyprland can report a full-output repaint for one changed pixel.
                // Keep only block fingerprints, not a second full RGB picture.
                for (int y = 0; y < height; y += block) {
                    const int rows = std::min(height - y, block);
                    for (int x = 0; x < width; x += block) {
                        const int cols = std::min(width - x, block);
                        const auto *p = start + y * src.stride + 4 * x;
                        uint64_t hash = 0;
                        for (int i = 0; i < rows; ++i)
                            hash = hash * 0x9E3779B185EBCA87ULL + XXH3_64bits(p + i * src.stride, 4 * cols);
                        if (first || hashes[index] != hash) {
                            hashes[index] = hash;
                            area += cols * rows;
                            mask |= 1u << side;
                        }
                        ++index;
                    }
                }
            }
            if (!((mask | force) & (1u << side))) continue;
            const auto& dst = targets[side];
            const uint8_t *rgb[] = {start, nullptr, nullptr, nullptr};
            int src_lines[] = {src.stride, 0, 0, 0};
            if (sharpen) luma.resize(size_t(dst.stride) * height);
            uint8_t *nv12[] = {sharpen ? luma.data() : dst.pixels, dst.pixels + height * dst.stride, nullptr, nullptr};
            int dst_lines[] = {dst.stride, dst.stride, 0, 0};
            if (sws_scale(sws, rgb, src_lines, 0, height, nv12, dst_lines) != height)
                throw std::runtime_error("Incomplete NV12 picture");
            if (sharpen) enhance(luma.data(), dst.pixels, dst.stride, width, height);
        }
        return {mask, unsigned(uint64_t(area) * 1000 / (src.width * src.height))};
    }
};
}
std::unique_ptr<Converter> cpu_converter() { return std::make_unique<Cpu>(); }
}
