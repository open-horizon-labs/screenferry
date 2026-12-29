#pragma once
#include <cstdint>

namespace sf {
// Every desktop and app picture: a wider axis, never more pixels.
constexpr int desktop_max_width = 5120, desktop_max_height = 2304;
constexpr int desktop_max_pixels = 4096 * 2304;
// SFV1 hardware workers stay narrower; wider pictures use x264.
constexpr int sfv1_max_width = 4096;

constexpr bool supported_size(int w, int h, int max_width = desktop_max_width) {
    return w >= 2 && h >= 2 && w <= max_width && h <= desktop_max_height &&
           !((w | h) & 1) && w * h <= desktop_max_pixels;
}
// SFV1 couples the lower ceiling to the slower clock: a 60 Hz worker
// would spend only a quarter of each 15 Hz picture's bit budget.
constexpr int low_fps = 15;
constexpr int low_interval_us = (1000000 + low_fps - 1) / low_fps;
constexpr int ceiling_kbps(int fps) { return fps == low_fps ? 4000 : 40000; }

constexpr bool supported_rate(int fps, uint32_t kbps) {
    const uint32_t maximum = ceiling_kbps(fps);
    return (fps == low_fps || fps == 30 || fps == 60) && kbps >= maximum / 4 && kbps <= maximum;
}
}
