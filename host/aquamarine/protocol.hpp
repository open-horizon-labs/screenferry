#pragma once
#include <cstdint>

namespace sf::aq {
// AF_UNIX SOCK_SEQPACKET, native byte order. Each packet carries one owned
// DMA-BUF fd. Release the previous picture only after accepting its successor:
// the encoder can still need it for idle refreshes or a late join.
struct Frame {
    // mode_changed: bit 0 = desktop mode mismatch, bits 16..31 = layout
    // epoch. Epoch zero is the original desktop-only display.
    uint32_t width, height, format, stride, offset, mode_changed;
    uint64_t modifier, committed_us;
};
constexpr char release = 'R';
}
