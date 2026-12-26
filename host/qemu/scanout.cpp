#include "scanout.hpp"
#include <algorithm>
#include <cerrno>
#include <cstring>
#include <drm_fourcc.h>
#include <linux/dma-buf.h>
#include <poll.h>
#include <stdexcept>
#include <string>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>

namespace sf {
// org.qemu.Display1.Listener from QEMU's qemu_dbus_display1_listener_interface_info.
// No optional subinterfaces. The owner returns an empty as for Interfaces.
const char *Scanout::xml() {
    return R"(<node>
  <interface name="org.qemu.Display1.Listener">
    <method name="Scanout">
      <arg type="u" name="width"/><arg type="u" name="height"/>
      <arg type="u" name="stride"/><arg type="u" name="pixman_format"/><arg type="ay" name="data"/>
    </method>
    <method name="Update">
      <arg type="i" name="x"/><arg type="i" name="y"/>
      <arg type="i" name="width"/><arg type="i" name="height"/>
      <arg type="u" name="stride"/><arg type="u" name="pixman_format"/><arg type="ay" name="data"/>
    </method>
    <method name="ScanoutDMABUF">
      <arg type="h" name="dmabuf"/><arg type="u" name="width"/><arg type="u" name="height"/>
      <arg type="u" name="stride"/><arg type="u" name="fourcc"/>
      <arg type="t" name="modifier"/><arg type="b" name="y0_top"/>
    </method>
    <method name="UpdateDMABUF">
      <arg type="i" name="x"/><arg type="i" name="y"/>
      <arg type="i" name="width"/><arg type="i" name="height"/>
    </method>
    <method name="Disable"/>
    <method name="MouseSet"><arg type="i" name="x"/><arg type="i" name="y"/><arg type="i" name="on"/></method>
    <method name="CursorDefine">
      <arg type="i" name="width"/><arg type="i" name="height"/>
      <arg type="i" name="hot_x"/><arg type="i" name="hot_y"/><arg type="ay" name="data"/>
    </method>
    <property type="as" name="Interfaces" access="read"/>
  </interface>
</node>)";
}

namespace {
using Error = std::runtime_error;
constexpr size_t max_bytes = 128u << 20;

void check_size(unsigned w, unsigned h) {
    if (!w || !h || w > 8192 || h > 8192 || w * h > 16 * 1024 * 1024)
        throw Error("Invalid or oversized QEMU scanout");
}

void check_damage(int x, int y, int w, int h, int width, int height) {
    if (x < 0 || y < 0 || w <= 0 || h <= 0 || x > width - w || y > height - h)
        throw Error("QEMU damage outside scanout");
}

pixman_format_code_t drm_format(unsigned code) {
    switch (code) {
        case DRM_FORMAT_XRGB8888: case DRM_FORMAT_ARGB8888: return PIXMAN_x8r8g8b8;
        case DRM_FORMAT_XBGR8888: case DRM_FORMAT_ABGR8888: return PIXMAN_x8b8g8r8;
        case DRM_FORMAT_RGBX8888: case DRM_FORMAT_RGBA8888: return PIXMAN_r8g8b8x8;
        case DRM_FORMAT_BGRX8888: case DRM_FORMAT_BGRA8888: return PIXMAN_b8g8r8x8;
        case DRM_FORMAT_RGB565: return PIXMAN_r5g6b5;
        case DRM_FORMAT_BGR565: return PIXMAN_b5g6r5;
        default: throw Error("Unsupported QEMU DMA-BUF fourcc " + std::to_string(code));
    }
}

size_t check_layout(unsigned w, unsigned h, unsigned stride, unsigned format) {
    // Only packed RGB sources; in particular a palette index cannot be
    // interpreted without an accompanying colour table.
    const unsigned bpp = PIXMAN_FORMAT_BPP(format);
    if (!PIXMAN_FORMAT_COLOR(format) || (bpp != 16 && bpp != 24 && bpp != 32) ||
        !pixman_format_supported_source(pixman_format_code_t(format)))
        throw Error("Unsupported QEMU pixman format " + std::to_string(format));
    if (stride % 4 || stride < w * (bpp / 8) || uint64_t(stride) * h > max_bytes)
        throw Error("Invalid QEMU scanout stride");
    return (h - 1) * stride + w * (bpp / 8);
}

using Bits = std::unique_ptr<pixman_image_t, decltype(&pixman_image_unref)>;
Bits bits(unsigned format, int w, int h, int stride, const uint8_t *data) {
    // pixman borrows its source without modifying it, but its API also
    // accepts destination images and so has no const overload.
    auto *ptr = reinterpret_cast<uint32_t*>(const_cast<uint8_t*>(data));
    auto *image = pixman_image_create_bits_no_clear(pixman_format_code_t(format), w, h, ptr, stride);
    if (!image) throw Error("Cannot wrap QEMU scanout pixels");
    return Bits(image, pixman_image_unref);
}

void sync_dma(int fd, uint64_t flags) {
    dma_buf_sync sync{DMA_BUF_SYNC_READ | flags};
    while (ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) < 0) {
        if (errno != EINTR && errno != EAGAIN)
            throw Error(std::string("Cannot synchronize QEMU DMA-BUF: ") + strerror(errno));
    }
}
} // namespace

struct Scanout::DmaBuffer {
    int fd = -1;
    size_t length = 0;
    void *mapping = MAP_FAILED;
    Bits source{nullptr, pixman_image_unref};

    ~DmaBuffer() {
        source.reset();
        if (mapping != MAP_FAILED) munmap(mapping, length);
        if (fd >= 0) close(fd);
    }
};

Scanout::Scanout(std::function<void(const Image&)> callback) : present(std::move(callback)) {}
Scanout::~Scanout() = default;

void Scanout::resize(int w, int h) {
    if (w != width || h != height) {
        pixels = bits(PIXMAN_x8r8g8b8, w, h, w * 4, nullptr);
        width = w;
        height = h;
    }
}

void Scanout::read_dma(int x, int y, int w, int h) {
    // Wait for the producer's implicit write fence. The DMA-BUF ioctl
    // brackets CPU cache access but does not wait for GPU work by itself.
    pollfd fence{dma->fd, POLLIN, 0};
    int rc;
    do { rc = poll(&fence, 1, 1000); } while (rc < 0 && errno == EINTR);
    if (rc <= 0 || !(fence.revents & POLLIN)) throw Error("QEMU DMA-BUF not ready for reading");
    sync_dma(dma->fd, DMA_BUF_SYNC_START);
    pixman_image_composite32(PIXMAN_OP_SRC, dma->source.get(), nullptr, pixels.get(), x, y, 0, 0, x, y, w, h);
    sync_dma(dma->fd, DMA_BUF_SYNC_END);
    dirty = true;
}

void Scanout::flush(bool snapshot) {
    if (!dirty && !snapshot) return;
    dirty = false;
    if (!pixels) return;
    auto *screen = pixman_image_get_data(pixels.get());
    Image image{width, height, width * 4, DRM_FORMAT_XRGB8888, reinterpret_cast<uint8_t*>(screen)};
    image.ready_us = g_get_monotonic_time();
    if (!cursor.visible || cursor.shape.empty()) return present(image);

    // Clip even partially off-screen hotspots. Keep only the small covered
    // rectangle, never a second full screen, and restore it after the borrow.
    const int64_t left = int64_t(cursor.x) - cursor.hot_x, top = int64_t(cursor.y) - cursor.hot_y;
    if (left >= width || top >= height || left <= -cursor.width || top <= -cursor.height)
        return present(image);
    const int x = std::max(0, int(left)), y = std::max(0, int(top));
    const int w = std::min(width, int(left) + cursor.width) - x;
    const int h = std::min(height, int(top) + cursor.height) - y;
    cursor.saved.resize(w * h);
    auto *base = screen + y * width + x;
    const auto *shape = cursor.shape.data() + (y - top) * cursor.width + (x - left);
    for (int row = 0; row < h; ++row) {
        auto *out = base + row * width;
        std::copy_n(out, w, cursor.saved.data() + row * w);
        for (int col = 0; col < w; ++col) {
            const auto argb = shape[row * cursor.width + col];
            const unsigned a = argb >> 24;
            if (!a) continue;
            auto blend = [&](int shift) {
                return ((((argb >> shift) & 255) * a + ((out[col] >> shift) & 255) * (255 - a) + 127) / 255) << shift;
            };
            out[col] = blend(16) | blend(8) | blend(0);
        }
    }
    present(image);
    for (int row = 0; row < h; ++row)
        std::copy_n(cursor.saved.data() + row * w, w, base + row * width);
}

void Scanout::method(const char *name, GVariant *params, GDBusMethodInvocation *invocation) {
    int x = 0, y = 0, w, h;
    guint stride, format;
    g_autoptr(GVariant) data = nullptr;
    gsize count;
    if (!strcmp(name, "Scanout") || !strcmp(name, "Update")) {
        const bool full = !strcmp(name, "Scanout");
        if (full) {
            guint cols, rows;
            g_variant_get(params, "(uuuu@ay)", &cols, &rows, &stride, &format, &data);
            check_size(cols, rows);
            w = cols;
            h = rows;
        } else {
            if (!pixels) return;
            if (dma) throw Error("QEMU sent pixel damage for a DMA-BUF scanout");
            g_variant_get(params, "(iiiiuu@ay)", &x, &y, &w, &h, &stride, &format, &data);
            check_damage(x, y, w, h, width, height);
        }
        const auto *src = static_cast<const uint8_t*>(g_variant_get_fixed_array(data, &count, 1));
        if (count < check_layout(w, h, stride, format) || count > max_bytes)
            throw Error("Invalid QEMU pixel data size");
        if (full) {
            dma.reset();
            resize(w, h);
        }
        if (format == PIXMAN_x8r8g8b8 || format == PIXMAN_a8r8g8b8) {
            auto *dst = pixman_image_get_data(pixels.get()) + y * width + x;
            if (width == w && stride == unsigned(w * 4)) {
                memcpy(dst, src, stride * h);
            } else {
                for (int row = 0; row < h; ++row)
                    memcpy(dst + row * width, src + row * stride, w * 4);
            }
        } else {
            auto source = bits(format, w, h, stride, src);
            pixman_image_composite32(PIXMAN_OP_SRC, source.get(), nullptr, pixels.get(), 0, 0, 0, 0, x, y, w, h);
        }
        dirty = true;
    } else if (!strcmp(name, "ScanoutDMABUF")) {
        gint handle;
        guint cols, rows, fourcc;
        guint64 modifier;
        gboolean top;
        g_variant_get(params, "(huuuutb)", &handle, &cols, &rows, &stride, &fourcc, &modifier, &top);
        check_size(cols, rows);
        if (modifier != DRM_FORMAT_MOD_LINEAR)
            throw Error("Unsupported QEMU DMA-BUF modifier " + std::to_string(modifier) + " (linear required)");
        format = drm_format(fourcc);
        auto next = std::make_unique<DmaBuffer>();
        next->length = check_layout(cols, rows, stride, format);
        auto *fds = invocation ? g_dbus_message_get_unix_fd_list(g_dbus_method_invocation_get_message(invocation)) : nullptr;
        if (!fds || handle < 0 || handle >= g_unix_fd_list_get_length(fds))
            throw Error("Missing QEMU DMA-BUF handle");
        next->fd = g_unix_fd_list_get(fds, handle, nullptr);
        struct stat info{};
        if (next->fd < 0 || fstat(next->fd, &info) != 0 || info.st_size < off_t(next->length))
            throw Error("Invalid or short QEMU DMA-BUF");
        next->mapping = mmap(nullptr, next->length, PROT_READ, MAP_SHARED, next->fd, 0);
        if (next->mapping == MAP_FAILED) throw Error(std::string("Cannot map QEMU DMA-BUF: ") + strerror(errno));
        auto *first = static_cast<uint8_t*>(next->mapping);
        if (!top) first += (rows - 1) * stride;
        next->source = bits(format, cols, rows, top ? int(stride) : -int(stride), first);
        dma = std::move(next);
        resize(cols, rows);
        read_dma(0, 0, width, height);
    } else if (!strcmp(name, "UpdateDMABUF")) {
        if (!pixels) return;
        if (!dma) throw Error("No QEMU DMA-BUF for update");
        g_variant_get(params, "(iiii)", &x, &y, &w, &h);
        check_damage(x, y, w, h, width, height);
        read_dma(x, y, w, h);
    } else if (!strcmp(name, "Disable")) {
        dma.reset();
        pixels.reset();
        width = height = 0;
        cursor = {};
        dirty = false;
        present({});
    } else if (!strcmp(name, "MouseSet")) {
        int on;
        g_variant_get(params, "(iii)", &x, &y, &on);
        const bool changed = cursor.visible != bool(on) || (on && (cursor.x != x || cursor.y != y));
        cursor.x = x;
        cursor.y = y;
        cursor.visible = on;
        if (changed && !cursor.shape.empty()) dirty = true;
    } else if (!strcmp(name, "CursorDefine")) {
        g_variant_get(params, "(iiii@ay)", &w, &h, &x, &y, &data);
        const void *src = g_variant_get_fixed_array(data, &count, 1);
        if (w < 0 || h < 0 || w > 512 || h > 512 || count != size_t(w * h * 4) ||
            (count && (x < 0 || y < 0 || x >= w || y >= h)))
            throw Error("Invalid QEMU cursor shape");
        cursor.shape.resize(w * h);
        if (count) memcpy(cursor.shape.data(), src, count);
        cursor.width = w;
        cursor.height = h;
        cursor.hot_x = x;
        cursor.hot_y = y;
        if (cursor.visible) dirty = true;
    } else {
        throw Error(std::string("Unknown QEMU listener method: ") + name);
    }
}
} // namespace sf
