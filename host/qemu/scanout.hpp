#ifndef SF_QEMU_SCANOUT_HPP
#define SF_QEMU_SCANOUT_HPP

#include "fast/pipeline.hpp"
#include <functional>
#include <gio/gio.h>
#include <pixman.h>

namespace sf {
class Scanout {
public:
    // Pixels are top-down XRGB8888, borrowed only during present. An empty
    // image means QEMU disabled this console, not that the session ended.
    explicit Scanout(std::function<void(const Image&)> present);
    ~Scanout();
    static const char *xml();
    void method(const char *name, GVariant *parameters, GDBusMethodInvocation *invocation);
    bool damaged() const { return dirty; }
    void flush(bool snapshot = false);

private:
    struct DmaBuffer;
    std::unique_ptr<DmaBuffer> dma;
    std::function<void(const Image&)> present;
    std::unique_ptr<pixman_image_t, decltype(&pixman_image_unref)> pixels{nullptr, pixman_image_unref};
    int width = 0, height = 0;
    struct {
        int x = 0, y = 0, hot_x = 0, hot_y = 0, width = 0, height = 0;
        bool visible = false;
        std::vector<uint32_t> shape, saved;
    } cursor;

    void resize(int w, int h);
    bool dirty = false;
    void read_dma(int x, int y, int w, int h);
};
} // namespace sf

#endif
