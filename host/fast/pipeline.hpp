#pragma once
#include <cstdint>
#include <memory>
#include <vector>

namespace sf {
// Capture and conversion run on the same thread. Source pixels and DMA-BUF
// descriptor stay borrowed until the next frame, including idle ticks.
struct Image {
    int width, height, stride;
    uint32_t fourcc;                 // DRM_FORMAT_*; top to bottom
    const uint8_t *pixels;           // SHM, null for DMA-BUF
    int fd = -1;
    uint32_t offset = 0;
    uint64_t modifier = 0;
    uint64_t ready_us = 0;           // CLOCK_MONOTONIC when frame arrived
    uint32_t capture_us = 0;         // compositor timestamp -> ready; exclude idle wait
    uint16_t epoch = 0;              // spatial atlas layout that owns these pixels
};
struct Target {
    uint8_t *pixels;                 // writable contiguous NV12
    int stride;
    int fd = -1;                     // optional exported V4L2 DMA-BUF, borrowed
};
struct Changes {
    unsigned mask;                   // bit 0 left (or whole), bit 1 right
    unsigned permille;               // changed block area / total, 0..1000
    bool readback = false;           // GPU converted, AVE needs a CPU transfer
};
class Converter {
public:
    virtual ~Converter() = default;
    // Track changes from the previous source. Write complete NV12 pictures for
    // mask | force, one target per engine. force on join/IDR. sharpen is a
    // stationary refresh of the previous image, not a new capture.
    virtual Changes convert(const Image&, const std::vector<Target>&, unsigned force, bool sharpen) = 0;
};
// Throws std::runtime_error on unavailable GPU or incompatible buffers.
std::unique_ptr<Converter> gpu_converter();
std::unique_ptr<Converter> cpu_converter();
class Consumer {
public:
    virtual ~Consumer() = default;
    virtual void frame(const Image&) = 0;
    // Called even without damage, at least once per 50 ms while idle. Return
    // false to exit. Last capture remains readable until the next frame.
    virtual bool tick() = 0;
    // Cursor payload as specified by the wire format. May be invoked on capture thread only.
    virtual void cursor(const uint8_t*, unsigned) = 0;
};
// A failure must throw, never silently leave an uncaptured cursor or black frame.
void capture(const char* output, int width, int height, bool dma, bool separate_cursor, Consumer&);
}
