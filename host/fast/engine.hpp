#pragma once
#include "pipeline.hpp"
#include <sys/uio.h>

namespace sf {
// The converter writes the other slot while the drain thread owns a packet.
// One access unit per submission, borrowed until release().
class Encoder {
public:
    virtual ~Encoder() = default;
    virtual Target target(unsigned slot) const = 0;
    virtual void bitrate(int bps) = 0;
    virtual void submit(unsigned slot, uint64_t pts, bool idr) = 0;
    virtual size_t receive(unsigned slot, uint64_t pts, bool& keyframe, iovec *parts) = 0;
    virtual void release() = 0;
};

std::unique_ptr<Encoder> vaapi_encoder(const char *path, int width, int height, int fps, int bitrate);
// Exercise the actual DMA-BUF importer, atlas converter and encoder(s) before
// asking the compositor to create a private display. No screen is captured.
unsigned probe_atlas(const char *path, int width, int height, Consumer& consumer);
} // namespace sf
