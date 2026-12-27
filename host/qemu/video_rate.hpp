#pragma once
#include <cstdint>

namespace sf {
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
