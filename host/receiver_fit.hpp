#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <optional>

namespace sf {

struct AppSize {
    int width = 0, height = 0;
    bool operator==(AppSize other) const { return width == other.width && height == other.height; }
    bool operator!=(AppSize other) const { return !(*this == other); }
    AppSize scaled(int percent) const {
        return {int(int64_t(width) * percent / 100), int(int64_t(height) * percent / 100)};
    }
};

inline AppSize appFitSize(AppSize available) {
    constexpr int minWidth = 320, minHeight = 240;
    constexpr int maxWidth = 5120, maxHeight = 2304, maxPixels = 4096 * 2304;
    const auto [w, h] = available;
    if (w < minWidth || h < minHeight) return {};
   const auto paddedPixels = [](int width, int height) { return ((width + 15) & ~15) * ((height + 15) & ~15); };
   if (w <= maxWidth && h <= maxHeight && paddedPixels(w & ~1, h & ~1) <= maxPixels)
       return {w & ~1, h & ~1};
   double scale = std::min({1.0, double(maxWidth) / w, double(maxHeight) / h,
                            std::sqrt(maxPixels / (double(w) * h))});
   for (;;) {
       const int width = int(w * scale) & ~1, height = int(h * scale) & ~1;
       if (paddedPixels(width, height) <= maxPixels)
           return {std::max(minWidth, width), std::max(minHeight, height)};
       // Match the guest's AVC macroblock budget. Shrink both axes to
       // cross the nearer allocation boundary.
       scale = std::max(double((width - 1) & ~15) / w, double((height - 1) & ~15) / h);
   }
}

// Observe only local usable pixels, never the changing remote video. A
// deferred attempt stays pending; once sent it is not retried on a capped or
// unchanged result. A different layout with the same bounded target is a no-op.
class AutoFit {
    AppSize observed, target, attempted;
    uint64_t stableAt = 0;

public:
    void observe(AppSize available, uint64_t now) {
        if (observed == available) return;
        observed = available;
        target = appFitSize(available);
        stableAt = now + 500;
    }
    void hide() { observed = target = {}; }
    std::optional<AppSize> pending(uint64_t now) const {
        if (target.width && target != attempted && now >= stableAt) return target;
        return std::nullopt;
    }
    void sent(AppSize size) { attempted = size; }
};

} // namespace sf
