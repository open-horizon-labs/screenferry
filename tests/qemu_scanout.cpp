#include "../host/qemu/scanout.hpp"
#include <cassert>
#include <climits>
#include <cstring>
#include <drm_fourcc.h>
#include <pixman.h>
#include <stdexcept>

namespace {
GVariant *bytes(const void *data, size_t size) {
    return g_variant_new_fixed_array(G_VARIANT_TYPE_BYTE, data, size, 1);
}
}

int main() {
    g_autoptr(GDBusNodeInfo) node = g_dbus_node_info_new_for_xml(sf::Scanout::xml(), nullptr);
    assert(node);
    auto *listener = g_dbus_node_info_lookup_interface(node, "org.qemu.Display1.Listener");
    assert(listener);
    std::vector<uint32_t> frame;
    int width = 0, height = 0, calls = 0;
    sf::Scanout scanout([&](const sf::Image& image) {
        ++calls;
        frame.clear();
        width = image.width;
        height = image.height;
        if (!image.pixels) {
            assert(!width && !height);
            return;
        }
        assert(image.fourcc == DRM_FORMAT_XRGB8888 && image.stride == width * 4);
        auto *p = reinterpret_cast<const uint32_t*>(image.pixels);
        for (int i = 0; i < width * height; ++i) frame.push_back(p[i] & 0xffffff);
    });
    auto send = [&](const char *name, GVariant *args, bool flush = true) {
        g_autoptr(GVariant) params = g_variant_ref_sink(args);
        auto *method = g_dbus_interface_info_lookup_method(listener, name);
        assert(method);
        size_t i = 0;
        for (; method->in_args && method->in_args[i]; ++i) {
            g_autoptr(GVariant) arg = g_variant_get_child_value(params, i);
            assert(g_variant_is_of_type(arg, G_VARIANT_TYPE(method->in_args[i]->signature)));
        }
        assert(i == g_variant_n_children(params));
        scanout.method(name, params, nullptr);
        if (flush) scanout.flush();
    };
    auto reject = [&](const char *name, GVariant *args, const char *reason = nullptr) {
        const int before = calls;
        try {
            send(name, args);
            assert(false);
        } catch (const std::runtime_error& error) {
            assert(calls == before);
            assert(!reason || strstr(error.what(), reason));
        }
    };
    const uint32_t padded[] = {1, 2, 3, 0xdeadbeef, 4, 5, 6, 0xdeadbeef};
    auto full = [&](unsigned w, unsigned h, unsigned stride, unsigned format) {
        return g_variant_new("(uuuu@ay)", w, h, stride, format, bytes(padded, sizeof padded));
    };
    send("Scanout", full(3, 2, 16, PIXMAN_x8r8g8b8));
    assert((frame == std::vector<uint32_t>{1, 2, 3, 4, 5, 6}));
    const int initial = calls;
    for (int x : {0, 2}) {
        send("Update", g_variant_new("(iiiiuu@ay)", x, 0, 1, 1, 4u,
             PIXMAN_x8r8g8b8, bytes(&padded[2 - x], 4)), false);
    }
    assert(calls == initial);
    scanout.flush();
    scanout.flush();
    assert(calls == initial + 1 && frame[0] == 3 && frame[2] == 1);
    send("Scanout", full(3, 2, 16, PIXMAN_x8r8g8b8));
    const uint16_t rgb565[] = {0xf800, 0xffff, 0x07e0, 0xffff};
    send("Update", g_variant_new("(iiiiuu@ay)", 1, 0, 1, 2, 4u, PIXMAN_r5g6b5, bytes(rgb565, sizeof rgb565)));
    assert((frame == std::vector<uint32_t>{1, 0xff0000, 3, 4, 0x00ff00, 6}));

    // Hotspot at the second pixel. Drag the cursor over changing damage,
    // then off-screen, then hide: the backing pixels must remain intact.
    const uint32_t cursor[] = {0xff123456, 0x800000ff};
    send("CursorDefine", g_variant_new("(iiii@ay)", 2, 1, 1, 0, bytes(cursor, sizeof cursor)));
    auto move = [&](int x, int y, int on) { send("MouseSet", g_variant_new("(iii)", x, y, on)); };
    move(0, 0, 1);
    assert(frame[0] == 0x80);
    move(2, 1, 1);
    assert(frame[0] == 1 && frame[4] == 0x123456 && frame[5] == 0x83);
    const uint32_t blue = 0xffff0000;
    send("Update", g_variant_new("(iiiiuu@ay)", 1, 1, 1, 1, 4u, PIXMAN_a8b8g8r8, bytes(&blue, 4)));
    assert(frame[4] == 0x123456 && frame[5] == 0x83);
    move(INT_MIN, INT_MAX, 1);
    assert(frame[4] == 0xff && frame[5] == 6);
    move(1, 1, 1);
    move(1, 1, 0);
    assert((frame == std::vector<uint32_t>{1, 0xff0000, 3, 4, 0xff, 6}));

    reject("Scanout", full(UINT_MAX, 2, 16, PIXMAN_x8r8g8b8));
    reject("Scanout", full(3, 2, 8, PIXMAN_x8r8g8b8));
    reject("Scanout", full(3, 3, 16, PIXMAN_x8r8g8b8));
    reject("Scanout", full(3, 2, 16, PIXMAN_c8));
    reject("Update", g_variant_new("(iiiiuu@ay)", INT_MAX, 0, 1, 1, 4u, PIXMAN_x8r8g8b8, bytes(&blue, 4)));
    reject("CursorDefine", g_variant_new("(iiii@ay)", 2, 1, 2, 0, bytes(cursor, sizeof cursor)));
    auto dma = [](unsigned code, guint64 modifier) {
        return g_variant_new("(huuuutb)", 0, 3u, 2u, 16u, code, modifier, TRUE);
    };
    reject("ScanoutDMABUF", dma(DRM_FORMAT_XRGB8888, DRM_FORMAT_MOD_INVALID), "modifier");
    reject("ScanoutDMABUF", dma(DRM_FORMAT_NV12, DRM_FORMAT_MOD_LINEAR), "fourcc");
    reject("ScanoutDMABUF", dma(DRM_FORMAT_XRGB8888, DRM_FORMAT_MOD_LINEAR), "handle");
    reject("UpdateDMABUF", g_variant_new("(iiii)", 0, 0, 1, 1));
    move(1, 1, 1);
    send("Disable", g_variant_new("()"));
    assert(frame.empty() && !width && !height);
    move(0, 0, 1);
    assert(frame.empty());
    send("Scanout", full(2, 1, 8, PIXMAN_x8r8g8b8));
    assert(width == 2 && height == 1 && (frame == std::vector<uint32_t>{1, 2}));
}
