#pragma once

#include <gio/gio.h>
#include <array>
#include <bitset>
#include <cstddef>
#include <cstdint>
#include <string>

namespace sf {

// The VM has one seat. Keep the original console for the matching release:
// QEMU tracks pressed keys per Console, while the guest sees one keyboard.
struct QemuSeat {
    struct Hold {
        unsigned owners = 0;
        std::string console;
    };
    std::array<Hold, 256> keys;
    std::array<Hold, 9> buttons;
};

// Both heads dispatch input on the same GLib thread.
class QemuInput {
    GDBusConnection *peer;
    QemuSeat &seat;
    std::string path;
    std::bitset<256> keys;
    std::bitset<9> buttons;
    unsigned last_width = 0, last_height = 0;
    int last_x = 0, last_y = 0;

    bool absolute();
    void send(const char *interface, const char *method, GVariant *args, const char *target = nullptr);
    void change(bool keyboard, unsigned code, bool down);

public:
    QemuInput(GDBusConnection *peer, QemuSeat &seat, const char *console_path)
        : peer(peer), seat(seat), path(console_path) {}
    QemuInput(const QemuInput &) = delete;
    QemuInput &operator=(const QemuInput &) = delete;
    ~QemuInput() noexcept;
    static constexpr size_t record_size = 7;
    // At least one complete record. Return bytes consumed, leaving the next
    // action (including bridge feedback) for the next main-loop dispatch.
    size_t record(const uint8_t *data, size_t bytes, unsigned width, unsigned height);
    void release();
};

} // namespace sf
