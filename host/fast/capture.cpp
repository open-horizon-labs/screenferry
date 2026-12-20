#include "pipeline.hpp"
#include "wlr-screencopy-unstable-v1.h"
#include "ext-image-capture-source-v1.h"
#include "ext-image-copy-capture-v1.h"
#include "linux-dmabuf-v1.h"

#include <drm_fourcc.h>
#include <gbm.h>
#include <xf86drm.h>
#include <fcntl.h>
#include <poll.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <cstdlib>
#include <cmath>
#include <deque>
#include <exception>
#include <iterator>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <utility>

namespace sf {
namespace {

void require(bool ok, const char *message) {
    if (!ok) throw std::runtime_error(message);
}

uint64_t now_us() {
    timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return uint64_t(t.tv_sec) * 1000000 + t.tv_nsec / 1000;
}

template<auto destroy> struct Release {
    template<class T> void operator()(T *p) const { destroy(p); }
};
template<class T, auto destroy> using Handle = std::unique_ptr<T, Release<destroy>>;
template<auto destroy, class T> auto own(T *p) {
    require(p, "Wayland object creation failed");
    return Handle<T, destroy>(p);
}

struct Fd {
    int fd = -1;
    ~Fd() { if (fd >= 0) close(fd); }
};

// This connection is private to the capture thread. Always finish a prepared
// read, including on a signal: tick() handles keyframe and stop requests.
void dispatch(wl_display *display) {
    if (wl_display_prepare_read(display) == 0) {
        pollfd fd{wl_display_get_fd(display), POLLIN, 0};
        if (wl_display_flush(display) < 0) {
            if (errno != EAGAIN) {
                wl_display_cancel_read(display);
                throw std::runtime_error("Wayland flush failed");
            }
            fd.events |= POLLOUT;
        }
        int n = poll(&fd, 1, 40);
        if (n > 0 && (fd.revents & POLLIN)) {
            require(wl_display_read_events(display) >= 0, "Wayland read failed");
        } else {
            bool interrupted = n < 0 && errno == EINTR;
            wl_display_cancel_read(display);
            require(interrupted || (n >= 0 && !(fd.revents & (POLLERR | POLLHUP | POLLNVAL))),
                    "Wayland disconnected");
        }
    }
    require(wl_display_dispatch_pending(display) >= 0, "Wayland dispatch failed");
}

bool sync_display(wl_display *display, Consumer &consumer) {
    static const wl_callback_listener listener{
        [](void *p, wl_callback *, uint32_t) { *static_cast<bool *>(p) = true; }
    };
    bool done = false;
    auto callback = own<wl_callback_destroy>(wl_display_sync(display));
    wl_callback_add_listener(callback.get(), &listener, &done);
    uint64_t deadline = now_us() + 2000000;
    while (!done) {
        dispatch(display);
        if (!consumer.tick()) return false;
        require(now_us() < deadline, "Wayland discovery timeout");
    }
    return true;
}

struct Output {
    Handle<wl_output, wl_output_release> object;
    uint32_t id;
    const char *wanted;
    bool match = false;
    int width = 0, height = 0, transform = 0, scale = 1;

    static inline const wl_output_listener listener{
        [](void *p, auto *, int, int, int, int, int, const char *, const char *, int transform) {
            static_cast<Output *>(p)->transform = transform;
        },
        [](void *p, auto *, uint32_t flags, int w, int h, int) {
            if (!(flags & WL_OUTPUT_MODE_CURRENT)) return;
            auto &o = *static_cast<Output *>(p);
            o.width = w;
            o.height = h;
        },
        [](void *, auto *) {},
        [](void *p, auto *, int scale) { static_cast<Output *>(p)->scale = scale; },
        [](void *p, auto *, const char *name) {
            auto &o = *static_cast<Output *>(p);
            o.match = !strcmp(name, o.wanted);
        },
        [](void *, auto *, const char *) {}
    };

    void check(int w, int h) const {
        require(id && match, "Wayland output removed");
        require(width == w && height == h && !transform,
                "Wayland output mode or transform changed");
    }
};

struct Globals {
    const char *wanted;
    bool dma, separate;
    bool discovering = true, pointer = false;
    uint32_t seat_id = 0;
    std::exception_ptr error;
    std::deque<Output> outputs; // stable listener addresses
    Handle<wl_shm, wl_shm_destroy> shm;
    Handle<zwlr_screencopy_manager_v1, zwlr_screencopy_manager_v1_destroy> copy;
    Handle<zwp_linux_dmabuf_v1, zwp_linux_dmabuf_v1_destroy> dmabuf;
    Handle<wl_seat, wl_seat_destroy> seat;
    Handle<ext_output_image_capture_source_manager_v1, ext_output_image_capture_source_manager_v1_destroy> source;
    Handle<ext_image_copy_capture_manager_v1, ext_image_copy_capture_manager_v1_destroy> images;

    Globals(const char *name, bool gpu, bool cursor) : wanted(name), dma(gpu), separate(cursor) {}

    void add(wl_registry *r, uint32_t id, const char *name, uint32_t version) {
        auto bind = [&](auto &handle, const wl_interface &type, uint32_t v) {
            if (handle || version < v || strcmp(name, type.name)) return false;
            using T = typename std::remove_reference_t<decltype(handle)>::element_type;
            handle.reset(static_cast<T *>(wl_registry_bind(r, id, &type, v)));
            require(bool(handle), "Wayland bind failed");
            return true;
        };
        Handle<wl_output, wl_output_release> output;
        if (bind(output, wl_output_interface, 4)) {
            outputs.push_back({std::move(output), id, wanted});
            wl_output_add_listener(outputs.back().object.get(), &Output::listener, &outputs.back());
        }
        bind(copy, zwlr_screencopy_manager_v1_interface, 3);
        if (dma) bind(dmabuf, zwp_linux_dmabuf_v1_interface, 4);
        if (!dma || separate) bind(shm, wl_shm_interface, 1);
        if (!separate) return;
        bind(source, ext_output_image_capture_source_manager_v1_interface, 1);
        bind(images, ext_image_copy_capture_manager_v1_interface, 1);
        if (bind(seat, wl_seat_interface, 1)) {
            static const wl_seat_listener listener{
                [](void *p, auto *, uint32_t caps) {
                    static_cast<Globals *>(p)->pointer = caps & WL_SEAT_CAPABILITY_POINTER;
                },
                [](void *, auto *, const char *) {}
            };
            seat_id = id;
            wl_seat_add_listener(seat.get(), &listener, this);
        }
    }

    static inline const wl_registry_listener listener{
        [](void *p, wl_registry *r, uint32_t id, const char *name, uint32_t version) {
            auto &g = *static_cast<Globals *>(p);
            if (!g.discovering || g.error) return;
            try { g.add(r, id, name, version); }
            catch (...) { g.error = std::current_exception(); }
        },
        [](void *p, auto *, uint32_t id) {
            auto &g = *static_cast<Globals *>(p);
            for (auto &o : g.outputs) if (o.id == id) o.id = 0;
            if (id == g.seat_id) g.seat_id = 0;
        }
    };
};

constexpr uint32_t formats[] = {DRM_FORMAT_ARGB8888, DRM_FORMAT_XRGB8888,
                                DRM_FORMAT_ABGR8888, DRM_FORMAT_XBGR8888};
uint32_t fourcc(uint32_t shm) {
    if (shm == WL_SHM_FORMAT_ARGB8888) return DRM_FORMAT_ARGB8888;
    if (shm == WL_SHM_FORMAT_XRGB8888) return DRM_FORMAT_XRGB8888;
    return shm;
}

// Bind dma-buf v4 for default feedback with main_device. The compositor can
// name either DRM node; use libdrm to find the associated render node.
struct Device {
    Fd node;
    Handle<gbm_device, gbm_device_destroy> gbm;
    dev_t device = 0;
    struct Pair { uint32_t format, padding; uint64_t modifier; };
    const Pair *table = nullptr;
    uint32_t size = 0;
    enum { Linear = 1, Implicit = 2 };
    unsigned supported[4]{};

    void unmap() {
        if (table) munmap(const_cast<Pair *>(table), size);
        table = nullptr;
    }
    ~Device() { unmap(); }

    static inline const zwp_linux_dmabuf_feedback_v1_listener listener{
        [](void *, auto *) {},
        [](void *p, auto *, int fd, uint32_t size) {
            auto &d = *static_cast<Device *>(p);
            d.unmap();
            void *map = mmap(nullptr, size, PROT_READ, MAP_PRIVATE, fd, 0);
            close(fd);
            if (map != MAP_FAILED) {
                d.table = static_cast<const Pair *>(map);
                d.size = size;
            }
        },
        [](void *p, auto *, wl_array *a) {
            auto &d = *static_cast<Device *>(p);
            if (a->size == sizeof(dev_t)) memcpy(&d.device, a->data, sizeof(dev_t));
            std::fill_n(d.supported, 4, 0);
        },
        [](void *, auto *) {},
        [](void *, auto *, wl_array *) {},
        [](void *p, auto *, wl_array *a) {
            auto &d = *static_cast<Device *>(p);
            auto *indices = static_cast<uint16_t *>(a->data);
            for (size_t i = 0; d.table && i < a->size / sizeof(uint16_t); ++i) {
                if (indices[i] >= d.size / sizeof(Pair)) continue;
                auto &pair = d.table[indices[i]];
                for (int j = 0; j < 4; ++j) if (formats[j] == pair.format) {
                    if (pair.modifier == DRM_FORMAT_MOD_LINEAR) d.supported[j] |= Linear;
                    if (pair.modifier == DRM_FORMAT_MOD_INVALID) d.supported[j] |= Implicit;
                }
            }
        },
        [](void *, auto *, uint32_t) {}
    };

    void open_render_node() {
        unmap();
        drmDevicePtr drm = nullptr;
        require(device && drmGetDeviceFromDevId(device, 0, &drm) == 0, "Cannot resolve compositor DRM device");
        if (drm->available_nodes & (1 << DRM_NODE_RENDER))
            node.fd = open(drm->nodes[DRM_NODE_RENDER], O_RDWR | O_CLOEXEC);
        drmFreeDevice(&drm);
        require(node.fd >= 0, "Cannot open compositor render node");
        gbm.reset(gbm_create_device(node.fd));
        require(bool(gbm), "GBM device unavailable");
    }
};

struct Buffer {
    Image image{};
    Fd exported;
    Handle<gbm_bo, gbm_bo_destroy> bo;
    Handle<wl_buffer, wl_buffer_destroy> buffer;

    void clear_shm() {
        buffer.reset();
        if (image.pixels) munmap(const_cast<uint8_t *>(image.pixels), size_t(image.stride) * image.height);
        image.pixels = nullptr;
    }
    ~Buffer() { clear_shm(); }

    void shared(wl_shm *shm, uint32_t format, int w, int h, uint32_t stride) {
        clear_shm();
        require(stride >= uint64_t(w) * 4 && uint64_t(stride) * h <= INT32_MAX, "Invalid SHM layout");
        int size = int(stride) * h;
        Fd file{memfd_create("screenferry", MFD_CLOEXEC)};
        require(file.fd >= 0 && !ftruncate(file.fd, size), "SHM allocation failed");
        void *map = mmap(nullptr, size, PROT_READ, MAP_SHARED, file.fd, 0);
        require(map != MAP_FAILED, "SHM mapping failed");
        image = {w, h, int(stride), fourcc(format), static_cast<const uint8_t *>(map)};
        auto pool = own<wl_shm_pool_destroy>(wl_shm_create_pool(shm, file.fd, size));
        buffer = own<wl_buffer_destroy>(wl_shm_pool_create_buffer(pool.get(), 0, w, h, stride, format));
    }

    void gpu(zwp_linux_dmabuf_v1 *dmabuf, Device &d, uint32_t format, unsigned modes, int w, int h) {
        require(modes, "No compatible linear DMA-BUF format");
        uint64_t linear = DRM_FORMAT_MOD_LINEAR;
        if (modes & Device::Linear)
            bo.reset(gbm_bo_create_with_modifiers2(d.gbm.get(), w, h, format, &linear, 1, GBM_BO_USE_RENDERING));
        if (!bo) bo.reset(gbm_bo_create(d.gbm.get(), w, h, format, GBM_BO_USE_RENDERING | GBM_BO_USE_LINEAR));
        require(bo && gbm_bo_get_plane_count(bo.get()) == 1, "Single-plane GBM allocation failed");
        uint64_t mod = gbm_bo_get_modifier(bo.get());
        require(mod == linear || mod == DRM_FORMAT_MOD_INVALID, "Nonlinear GBM capture buffer");
        if (!(modes & Device::Linear)) mod = DRM_FORMAT_MOD_INVALID;
        require(mod == linear || (modes & Device::Implicit), "DMA-BUF modifier unsupported");
        exported.fd = gbm_bo_get_fd(bo.get());
        auto stride = gbm_bo_get_stride(bo.get());
        require(exported.fd >= 0 && stride >= uint64_t(w) * 4 && stride <= INT32_MAX, "Invalid GBM export");
        image = {w, h, int(stride), format, nullptr, exported.fd, gbm_bo_get_offset(bo.get(), 0), mod};
        auto params = own<zwp_linux_buffer_params_v1_destroy>(zwp_linux_dmabuf_v1_create_params(dmabuf));
        zwp_linux_buffer_params_v1_add(params.get(), image.fd, 0, image.offset, stride, mod >> 32, uint32_t(mod));
        buffer = own<wl_buffer_destroy>(zwp_linux_buffer_params_v1_create_immed(params.get(), w, h, format, 0));
    }
};

struct Screen {
    Buffer dest;
    Handle<zwlr_screencopy_frame_v1, zwlr_screencopy_frame_v1_destroy> frame;
    struct Layout { uint32_t format, width, height, stride; } shm{}, dma{};
    bool offered = false, copying = false, ready = false;
    const char *error = nullptr;
    uint64_t requested = 0;

    static inline const zwlr_screencopy_frame_v1_listener listener{
        [](void *p, auto *, uint32_t format, uint32_t w, uint32_t h, uint32_t stride) {
            static_cast<Screen *>(p)->shm = {format, w, h, stride};
        },
        [](void *p, auto *, uint32_t flags) {
            if (flags & ZWLR_SCREENCOPY_FRAME_V1_FLAGS_Y_INVERT)
                static_cast<Screen *>(p)->error = "Inverted screencopy unsupported";
        },
        [](void *p, auto *, uint32_t hi, uint32_t lo, uint32_t ns) {
            auto &s = *static_cast<Screen *>(p);
            auto &image = s.dest.image;
            image.ready_us = now_us();
            uint64_t presented = ((uint64_t(hi) << 32) | lo) * 1000000 + ns / 1000;
            // The protocol allows a different clock origin. Don't count time
            // spent waiting for damage as compositor copy time.
            image.capture_us = presented >= s.requested && presented <= image.ready_us
                ? uint32_t(image.ready_us - presented) : 0;
            s.ready = true;
        },
        [](void *p, auto *) { static_cast<Screen *>(p)->error = "Wayland screencopy failed"; },
        // Damage gates delivery; the converter measures actual changed blocks.
        [](void *, auto *, uint32_t, uint32_t, uint32_t, uint32_t) {},
        [](void *p, auto *, uint32_t format, uint32_t w, uint32_t h) {
            static_cast<Screen *>(p)->dma = {format, w, h, 0};
        },
        [](void *p, auto *) { static_cast<Screen *>(p)->offered = true; }
    };

    void request(Globals &g, Output &o) {
        shm = dma = {};
        ready = copying = offered = false;
        requested = now_us();
        frame = own<zwlr_screencopy_frame_v1_destroy>(
            zwlr_screencopy_manager_v1_capture_output(g.copy.get(), !g.separate, o.object.get()));
        zwlr_screencopy_frame_v1_add_listener(frame.get(), &listener, this);
    }

    void copy(Globals &g, Device &d, Output &o, bool first) {
        auto layout = g.dma ? dma : shm;
        require(layout.width && layout.height, g.dma ? "DMA-BUF capture unavailable" : "SHM capture unavailable");
        require(layout.width == uint32_t(o.width) && layout.height == uint32_t(o.height), "Capture size changed");
        uint32_t code = g.dma ? layout.format : fourcc(layout.format);
        if (!dest.buffer) {
            auto match = std::find(std::begin(formats), std::end(formats), code);
            require(match != std::end(formats), "Unsupported screencopy pixel format");
            if (g.dma) dest.gpu(g.dmabuf.get(), d, code, d.supported[match - formats], o.width, o.height);
            else dest.shared(g.shm.get(), layout.format, o.width, o.height, layout.stride);
        }
        require(code == dest.image.fourcc && (g.dma || layout.stride == uint32_t(dest.image.stride)),
                "Screencopy format changed");
        if (first) zwlr_screencopy_frame_v1_copy(frame.get(), dest.buffer.get());
        else zwlr_screencopy_frame_v1_copy_with_damage(frame.get(), dest.buffer.get());
        copying = true;
    }
};

struct Cursor {
    Handle<wl_pointer, wl_pointer_destroy> pointer;
    Handle<ext_image_copy_capture_cursor_session_v1, ext_image_copy_capture_cursor_session_v1_destroy> cursor;
    Handle<ext_image_copy_capture_session_v1, ext_image_copy_capture_session_v1_destroy> session;
    Buffer dest;
    Handle<ext_image_copy_capture_frame_v1, ext_image_copy_capture_frame_v1_destroy> frame;
    struct Constraints { uint32_t w = 0, h = 0, format = UINT32_MAX; } pending, current;
    bool configured = false, changed = false, ready = false;
    bool positioned = false, moved = false, visible = false, shaped = false;
    int x = 0, y = 0, hot_x = 0, hot_y = 0, next_x = 0, next_y = 0;
    uint64_t deadline = 0;
    int extent_x = 0, extent_y = 0;
    const char *error = nullptr;
    std::vector<uint8_t> shape;

    static inline const ext_image_copy_capture_cursor_session_v1_listener motion{
        [](void *, auto *) {},
        [](void *p, auto *) { static_cast<Cursor *>(p)->positioned = false; },
        [](void *p, auto *, int x, int y) {
            auto &c = *static_cast<Cursor *>(p);
            c.x = x;
            c.y = y;
            c.positioned = c.moved = true;
        },
        [](void *p, auto *, int x, int y) {
            auto &c = *static_cast<Cursor *>(p);
            c.next_x = x;
            c.next_y = y;
        }
    };
    static inline const ext_image_copy_capture_session_v1_listener constraints{
        [](void *p, auto *, uint32_t w, uint32_t h) {
            auto &c = static_cast<Cursor *>(p)->pending;
            c.w = w;
            c.h = h;
        },
        [](void *p, auto *, uint32_t f) {
            auto &c = static_cast<Cursor *>(p)->pending;
            if (f == WL_SHM_FORMAT_ARGB8888 || (f == WL_SHM_FORMAT_ABGR8888 && c.format != WL_SHM_FORMAT_ARGB8888))
                c.format = f;
        },
        [](void *, auto *, wl_array *) {},
        [](void *, auto *, uint32_t, wl_array *) {},
        [](void *p, auto *) {
            auto &c = *static_cast<Cursor *>(p);
            c.current = c.pending;
            c.pending = {0, 0, UINT32_MAX};
            c.configured = c.changed = true;
        },
        [](void *p, auto *) { static_cast<Cursor *>(p)->error = "cursor session stopped"; }
    };
    static inline const ext_image_copy_capture_frame_v1_listener pixels{
        [](void *p, auto *, uint32_t transform) {
            if (transform) static_cast<Cursor *>(p)->error = "Unsupported cursor transform";
        },
        [](void *, auto *, int, int, int, int) {},
        [](void *, auto *, uint32_t, uint32_t, uint32_t) {},
        [](void *p, auto *) {
            auto &c = *static_cast<Cursor *>(p);
            c.hot_x = c.next_x;
            c.hot_y = c.next_y;
            c.ready = true;
        },
        [](void *p, auto *, uint32_t reason) {
            auto &c = *static_cast<Cursor *>(p);
            if (reason == EXT_IMAGE_COPY_CAPTURE_FRAME_V1_FAILURE_REASON_BUFFER_CONSTRAINTS) {
                // The new constraints may precede or follow the failed event.
                // Never resubmit the rejected layout in a tight loop.
                if (!c.changed) {
                    c.configured = false;
                    c.current = {0, 0, UINT32_MAX};
                    c.changed = true;
                }
            } else c.error = "cursor frame capture failed";
        }
    };

    void start(Globals &g, Output &o) {
        // Hyprland reports cursor positions relative to the source's logical
        // box. wl_output.scale rounds fractional scales to integers.
        const char *scale = std::getenv("SCREENFERRY_CURSOR_SCALE");
        double factor = scale ? std::stod(scale) : 1;
        require(factor > 0 && std::isfinite(factor), "Invalid cursor scale");
        extent_x = int(std::lround(o.width / factor));
        extent_y = int(std::lround(o.height / factor));
        require(g.images && g.source && g.seat_id && g.pointer && g.shm, "Separate cursor unavailable");
        pointer = own<wl_pointer_destroy>(wl_seat_get_pointer(g.seat.get()));
        auto src = own<ext_image_capture_source_v1_destroy>(
            ext_output_image_capture_source_manager_v1_create_source(g.source.get(), o.object.get()));
        cursor = own<ext_image_copy_capture_cursor_session_v1_destroy>(
            ext_image_copy_capture_manager_v1_create_pointer_cursor_session(g.images.get(), src.get(), pointer.get()));
        ext_image_copy_capture_cursor_session_v1_add_listener(cursor.get(), &motion, this);
        session = own<ext_image_copy_capture_session_v1_destroy>(
            ext_image_copy_capture_cursor_session_v1_get_capture_session(cursor.get()));
        ext_image_copy_capture_session_v1_add_listener(session.get(), &constraints, this);
        deadline = now_us() + 1500000;
    }

    static void put(uint8_t *p, unsigned n) {
        p[0] = uint8_t(n >> 8);
        p[1] = uint8_t(n);
    }

    void send_shape(Consumer &out) {
        auto &im = dest.image;
        require(hot_x >= 0 && hot_x < im.width && hot_y >= 0 && hot_y < im.height, "Unsupported cursor hotspot");
        shape.resize(9 + im.stride * im.height);
        shape[0] = 2;
        put(shape.data() + 1, im.width);
        put(shape.data() + 3, im.height);
        put(shape.data() + 5, hot_x);
        put(shape.data() + 7, hot_y);
        memcpy(shape.data() + 9, im.pixels, shape.size() - 9);
        if (im.fourcc == DRM_FORMAT_ABGR8888)
            for (size_t i = 9; i < shape.size(); i += 4) std::swap(shape[i], shape[i + 2]);
        out.cursor(shape.data(), unsigned(shape.size()));
        shaped = true;
    }

    void update(Globals &g, Output &o, Consumer &out) {
        require(g.seat_id && g.pointer, "cursor pointer removed");
        if (error) throw std::runtime_error(error);
        if (changed) {
            // Constraints can change while the compositor is waiting for
            // damage on the previous shape. Cancel that request first.
            frame.reset();
            ready = changed = shaped = false;
            auto [w, h, format] = current;
            require(w <= 256 && h <= 256, "Oversized cursor");
            if (w && h) {
                require(format != UINT32_MAX, "No alpha SHM cursor format");
                if (dest.image.width != int(w) || dest.image.height != int(h) || dest.image.fourcc != fourcc(format)) {
                    try { dest.shared(g.shm.get(), format, w, h, w * 4); }
                    catch (const std::runtime_error &e) {
                        throw std::runtime_error(std::string("cursor buffer: ") + e.what());
                    }
                }
            }
        }
        if (ready) {
            frame.reset();
            ready = false;
            send_shape(out);
        }
        if (!frame && current.w && current.h) {
            frame.reset(ext_image_copy_capture_session_v1_create_frame(session.get()));
            require(bool(frame), "Cannot create cursor frame");
            ext_image_copy_capture_frame_v1_add_listener(frame.get(), &pixels, this);
            ext_image_copy_capture_frame_v1_attach_buffer(frame.get(), dest.buffer.get());
            ext_image_copy_capture_frame_v1_damage_buffer(frame.get(), 0, 0, current.w, current.h);
            ext_image_copy_capture_frame_v1_capture(frame.get());
        }
        if (!configured || (positioned && current.w && current.h && !shaped)) {
            if (!deadline) deadline = now_us() + 1500000;
            require(now_us() < deadline, "cursor handshake timeout");
        } else deadline = 0;

        // Keep a visible cursor moving while a resized shape is in flight.
        bool show = (shaped || (visible && current.w && current.h)) &&
                    positioned && x >= 0 && y >= 0 && x < extent_x && y < extent_y;
        if (show && (!visible || moved)) {
            uint8_t message[5] = {1};
            put(message + 1, uint64_t(x) * 65535 / std::max(1, extent_x - 1));
            put(message + 3, uint64_t(y) * 65535 / std::max(1, extent_y - 1));
            out.cursor(message, sizeof(message));
        } else if (!show && visible) {
            uint8_t hide = 0;
            out.cursor(&hide, 1);
        }
        visible = show;
        moved = false;
    }
};

} // namespace

void capture(const char *output, int width, int height, bool dma, bool separate_cursor, Consumer &consumer) {
    auto display = own<wl_display_disconnect>(wl_display_connect(nullptr));
    Globals g(output, dma, separate_cursor);
    auto registry = own<wl_registry_destroy>(wl_display_get_registry(display.get()));
    wl_registry_add_listener(registry.get(), &Globals::listener, &g);
    if (!sync_display(display.get(), consumer)) return;
    g.discovering = false;
    if (g.error) std::rethrow_exception(g.error);
    require(bool(g.copy), "Wayland screencopy v3 unavailable");
    require(dma || g.shm, "Wayland SHM unavailable");
    Device device;
    Handle<zwp_linux_dmabuf_feedback_v1, zwp_linux_dmabuf_feedback_v1_destroy> feedback;
    if (dma) {
        require(bool(g.dmabuf), "Wayland DMA-BUF feedback unavailable");
        feedback = own<zwp_linux_dmabuf_feedback_v1_destroy>(zwp_linux_dmabuf_v1_get_default_feedback(g.dmabuf.get()));
        zwp_linux_dmabuf_feedback_v1_add_listener(feedback.get(), &Device::listener, &device);
    }
    if (!sync_display(display.get(), consumer)) return;
    auto found = std::find_if(g.outputs.begin(), g.outputs.end(), [](auto &o) { return o.id && o.match; });
    require(found != g.outputs.end(), "Wayland output not found");
    Output &o = *found;
    o.check(width, height);
    if (dma) {
        feedback.reset();
        device.open_render_node();
    }

    Cursor cursor;
    if (separate_cursor) {
        try {
            cursor.start(g, o);
            while (!cursor.configured) {
                dispatch(display.get());
                o.check(width, height);
                cursor.update(g, o, consumer);
                if (!consumer.tick()) return;
            }
        } catch (const std::runtime_error &e) {
            throw std::runtime_error(std::string("cursor handshake: ") + e.what());
        }
    }

    // Negotiate the next layout while waiting for damage, but never submit
    // two copies at once. The last delivered image stays valid across tick().
    Screen screens[2];
    unsigned active = 0;
    bool first = true;
    screens[0].request(g, o);
    do {
        dispatch(display.get());
        o.check(width, height);
        if (separate_cursor) cursor.update(g, o, consumer);
        for (auto &s : screens) if (s.error) throw std::runtime_error(s.error);
        const Image *available = nullptr;
        if (screens[active].ready) {
            auto &done = screens[active];
            done.frame.reset();
            available = &done.dest.image;
            active ^= 1;
            first = false;
        }
        auto &s = screens[active];
        require((s.offered && !first) || now_us() - s.requested < 2000000, "Wayland screencopy timeout");
        if (s.offered && !s.copying) {
            s.copy(g, device, o, first);
            screens[active ^ 1].request(g, o);
            require(wl_display_flush(display.get()) >= 0 || errno == EAGAIN, "Wayland copy flush failed");
        }
        if (available) consumer.frame(*available);
    } while (consumer.tick());
}
} // namespace sf
