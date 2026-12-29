// A private libvirt graphics FD is our only authority over the guest. Never
// search the user's session bus for a similarly named QEMU instance.
#include "encoder.hpp"
#include "input.hpp"
#include "scanout.hpp"
#include <gio/gunixfdlist.h>
#include <drm_fourcc.h>
#include <glib-unix.h>
#include <sys/socket.h>
#include <sys/file.h>
#include <sys/un.h>
#include <csignal>
#include <unistd.h>
#include <atomic>
#include <charconv>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <stdexcept>
#include <thread>

namespace {
constexpr const char *console = "org.qemu.Display1.Console";
constexpr const char *listener = "org.qemu.Display1.Listener";

void check(GError *error) {
    if (!error) return;
    std::runtime_error e(error->message);
    g_error_free(error);
    throw e;
}

GDBusConnection *peer(int fd, bool delayed = false) {
    GError *error = nullptr;
    g_autoptr(GSocket) socket = g_socket_new_from_fd(fd, &error);
    check(error);
    g_autoptr(GSocketConnection) stream = g_socket_connection_factory_create_connection(socket);
    auto flags = G_DBUS_CONNECTION_FLAGS_AUTHENTICATION_CLIENT;
    if (delayed) flags = GDBusConnectionFlags(flags | G_DBUS_CONNECTION_FLAGS_DELAY_MESSAGE_PROCESSING);
    auto *conn = g_dbus_connection_new_sync(G_IO_STREAM(stream), nullptr, flags, nullptr, nullptr, &error);
    check(error);
    g_dbus_connection_set_exit_on_close(conn, false);
    return conn;
}

GVariant *properties(GDBusConnection *conn, const char *path, const char *iface) {
    GError *error = nullptr;
    g_autoptr(GVariant) result = g_dbus_connection_call_sync(conn, nullptr, path,
        "org.freedesktop.DBus.Properties", "GetAll", g_variant_new("(s)", iface),
        G_VARIANT_TYPE("(a{sv})"), G_DBUS_CALL_FLAGS_NONE, 3000, nullptr, &error);
    check(error);
    return g_variant_get_child_value(result, 0);
}

std::string guest_head(GDBusConnection *conn, const std::string& adapter, unsigned wanted) {
    g_autoptr(GVariant) vm = properties(conn, "/org/qemu/Display1/VM", "org.qemu.Display1.VM");
    g_autoptr(GVariant) ids = g_variant_lookup_value(vm, "ConsoleIDs", G_VARIANT_TYPE("au"));
    if (!ids) throw std::runtime_error("QEMU did not report its consoles");
    std::string selected;
    GVariantIter it;
    g_variant_iter_init(&it, ids);
    unsigned id;
    while (g_variant_iter_next(&it, "u", &id)) {
        std::string path = "/org/qemu/Display1/Console_" + std::to_string(id);
        g_autoptr(GVariant) info = properties(conn, path.c_str(), console);
        const char *type, *label;
        unsigned head;
        if (!g_variant_lookup(info, "Type", "&s", &type) || strcmp(type, "Graphic") ||
            !g_variant_lookup(info, "Head", "u", &head) || head != wanted ||
            !g_variant_lookup(info, "Label", "&s", &label)) continue;
        // QEMU appends ".N" when an adapter exposes multiple scanouts.
        if (label != adapter && label != adapter + "." + std::to_string(head)) continue;
        if (!selected.empty()) throw std::runtime_error("Multiple VirtIO displays; cannot choose a VM console safely");
        selected = path;
    }
    if (selected.empty()) throw std::runtime_error("No VirtIO graphical console on the running VM");
    return selected;
}

GDBusConnection *register_listener(GDBusConnection *conn, const char *path) {
    int fds[2];
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, fds))
        throw std::runtime_error("Cannot create a QEMU display channel");
    g_autoptr(GUnixFDList) handles = g_unix_fd_list_new_from_array(&fds[1], 1);
    GError *error = nullptr;
    g_autoptr(GVariant) result = g_dbus_connection_call_with_unix_fd_list_sync(conn, nullptr, path,
        console, "RegisterListener", g_variant_new("(h)", 0), G_VARIANT_TYPE_UNIT,
        G_DBUS_CALL_FLAGS_NONE, 3000, handles, nullptr, nullptr, &error);
    g_clear_object(&handles);
    if (!result) close(fds[0]);
    check(error);
    // Export the listener before processing QEMU's immediate initial Scanout.
    return peer(fds[0], true);
}

// One private SOCK_SEQPACKET connection per SSH process. Never pipe video
// through the control socket: the encoder writes directly to that SSH stdout.
struct Client {
    int control, input = -1, output = -1;
    unsigned head = 0, physical = 0;
    sf::EncoderOptions options;
    std::string label;

    explicit Client(int fd) : control(fd) {}
    ~Client() {
        if (input >= 0) close(input);
        if (output >= 0) close(output);
        close(control);
    }
    void reply(const char *text) {
        send(control, text, strlen(text), MSG_NOSIGNAL | MSG_DONTWAIT);
    }

    void receive() {
        ucred cred{};
        socklen_t len = sizeof cred;
        if (getsockopt(control, SOL_SOCKET, SO_PEERCRED, &cred, &len) || cred.uid != geteuid())
            throw std::runtime_error("Wrong VM display client identity");

        uint8_t request[256];
        iovec buffer{request, sizeof request};
        alignas(cmsghdr) char ancillary[CMSG_SPACE(sizeof(int) * 2)];
        msghdr msg{};
        msg.msg_iov = &buffer;
        msg.msg_iovlen = 1;
        msg.msg_control = ancillary;
        msg.msg_controllen = sizeof ancillary;
        timeval timeout{1, 0};
        setsockopt(control, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout);
        auto n = recvmsg(control, &msg, MSG_CMSG_CLOEXEC);
        if (n < 0) throw std::runtime_error("Could not receive VM display request");
        auto *c = CMSG_FIRSTHDR(&msg);
        if (c && c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS) {
            if (c->cmsg_len >= CMSG_LEN(sizeof(int))) memcpy(&input, CMSG_DATA(c), sizeof(int));
            if (c->cmsg_len == CMSG_LEN(2 * sizeof(int))) memcpy(&output, CMSG_DATA(c) + sizeof(int), sizeof(int));
        }
        if (n < 3 || (msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) || (request[0] & 0x1e) ||
            ((request[0] & 0x20) && (request[0] & 0xc0)) || request[1] > 1 || input < 0 || output < 0)
            throw std::runtime_error("Invalid VM display request");
        head = request[0] & 1;
        options.hevc = request[0] & 0x80;
        options.low_bandwidth = request[0] & 0x40;
        options.text_clarity = request[0] & 0x20;
        physical = request[1];
        label.assign(reinterpret_cast<char *>(request + 2), n - 2);
        if (!g_unix_set_fd_nonblocking(output, true, nullptr))
            throw std::runtime_error("Could not configure SSH output");
    }
};

// A fresh encoder and input lease per attachment, even on a static desktop.
class Stream {
    std::atomic<bool> done{false};
    sf::QemuInput device;
    sf::QemuRate rate;
    sf::QemuFlight flight{rate.fps};
    std::unique_ptr<Client> client;
    static constexpr size_t record_size = sf::QemuInput::record_size;
    uint8_t records[256 * record_size];
    size_t cursor = 0, used = 0;
    guint reader = 0, monitor = 0;
    std::thread writer;
    std::mutex lock;
    std::condition_variable available;
    std::vector<uint32_t> pending;
    int width = 0, height = 0;
    bool dirty = false;
    std::atomic<uint64_t> geometry{0};
    std::atomic<bool> release_requested{false};

public:
    int snapshot_interval() const {
        return rate.fps == sf::low_fps ? sf::low_interval_us : G_USEC_PER_SEC / 60;
    }

    void present(const sf::Image& frame) {
        geometry = (uint64_t(frame.width) << 32) | uint32_t(frame.height);
        if (!frame.pixels) {
            release_requested = true;
            g_main_context_wakeup(nullptr);
        }
        std::lock_guard guard(lock);
        if (frame.pixels) {
            width = frame.width;
            height = frame.height;
        } else if (!width) return;
        // Listener pixels are borrowed only until we acknowledge the update.
        // Retain a single latest snapshot; never queue raw frames behind SSH.
        pending.resize(size_t(width) * height);
        if (frame.pixels) std::memcpy(pending.data(), frame.pixels, pending.size() * 4);
        else std::fill(pending.begin(), pending.end(), 0);
        dirty = true;
        available.notify_one();
    }

private:
    void encode() {
        sf::QemuEncoder encoder(client->output, done, client->options);
        std::vector<uint32_t> pixels;
        for (;;) {
            std::unique_lock guard(lock);
            if (!dirty && !encoder.refinement())
                available.wait(guard, [&] { return dirty || done; });
            if (done) return;
            // Coalesce only raw snapshots. Never drop an encoded reference
            // frame or block the other head, the listener or guest input.
            const auto now = g_get_monotonic_time();
            const auto delay = std::max(flight.delay(now), dirty ? int64_t{0} : encoder.refinement() - now);
            if (delay) {
                available.wait_for(guard, std::chrono::microseconds(delay));
                continue;
            }
            flight.start(now);
            const bool refresh = !dirty;
            dirty = false;
            if (!refresh) pixels.swap(pending);
            sf::Image image{width, height, width * 4, DRM_FORMAT_XRGB8888,
                            reinterpret_cast<const uint8_t *>(pixels.data())};
            guard.unlock();
            const int bytes = refresh ? encoder.refine(rate) : encoder.frame(image, rate);
            guard.lock();
            flight.encoded(bytes, rate.kbps());
        }
    }

    size_t dispatch(const uint8_t *record, size_t bytes) {
        if (rate.record(record)) return record_size;
        if (record[0] == 25) {
            if (!record[5] && !record[6]) {
                uint32_t sequence;
                memcpy(&sequence, record + 1, sizeof sequence);
                std::lock_guard guard(lock);
                flight.presented(GUINT32_FROM_BE(sequence), g_get_monotonic_time());
                available.notify_one();
            }
            return record_size;
        }
        auto size = geometry.load();
        if (!size || release_requested) return record_size;
        if (record[0] == 5 && (client->head || client->physical || client->label != "ua-screenferry"))
            return record_size;
        return device.record(record, bytes, size >> 32, uint32_t(size));
    }

    void read_input(int fd) {
        // Read only what's already queued. Never wait for a second motion
        // or let a continuous producer keep us in this callback.
        if (used - cursor < record_size) {
            used -= cursor;
            if (used && cursor) memmove(records, records + cursor, used);
            cursor = 0;
            auto count = read(fd, records + used, sizeof records - used);
            if (count < 0 && (errno == EINTR || errno == EAGAIN)) return;
            if (count <= 0) {
                done = true;
                return;
            }
            used += count;
            if (used < record_size) return;
        }
        cursor += dispatch(records + cursor, used - cursor);
        // Yield between actions for the other head, disconnects and scanout
        // timers. Buffered records must run even if the fd is now silent.
        g_source_set_ready_time(g_main_current_source(), used - cursor >= record_size ? 0 : -1);
    }

    static gboolean input(int fd, GIOCondition, void *data) {
        auto& stream = *static_cast<Stream *>(data);
        try {
            stream.read_input(fd);
        } catch (const std::exception& e) {
            stream.client->reply(e.what());
            stream.done = true;
        }
        return G_SOURCE_CONTINUE;
    }

public:
    Stream(GDBusConnection *conn, sf::QemuSeat& seat, const std::string& path, std::unique_ptr<Client> request)
        : device(conn, seat, path.c_str()), rate(request->options.low_bandwidth), client(std::move(request)) {
        writer = std::thread([this] {
            try { encode(); }
            catch (const std::exception& e) {
                client->reply(e.what());
                done = true;
                g_main_context_wakeup(nullptr);
            }
        });
        reader = g_unix_fd_add(client->input, GIOCondition(G_IO_IN | G_IO_HUP | G_IO_ERR), input, this);
        monitor = g_unix_fd_add(client->control, GIOCondition(G_IO_IN | G_IO_HUP | G_IO_ERR),
            [](int, GIOCondition, void *data) -> gboolean {
                static_cast<Stream *>(data)->done = true;
                return G_SOURCE_CONTINUE;
            }, this);
        client->reply("OK");
    }

    bool finished() {
        if (release_requested.exchange(false)) {
            try { device.release(); }
            catch (const std::exception& e) { fail(e.what()); }
        }
        return done;
    }
    void fail(const char *reason) {
        client->reply(reason);
        done = true;
    }

    ~Stream() {
        g_source_remove(reader);
        g_source_remove(monitor);
        {
            std::lock_guard guard(lock);
            done = true;
        }
        available.notify_one();
        try { device.release(); }
        catch (const std::exception& e) { client->reply(e.what()); }
        writer.join();
        client->reply("DONE");
    }
};

// Keep each registered listener for the broker's lifetime. QEMU implicitly
// releases every key pressed on that console when a listener goes away, even
// if the other SSH client is still holding one of those keys.
class Head {
    GDBusConnection *display = nullptr;
    guint object = 0;
    // QEMU synchronously queries listener properties while registering. It
    // must get a reply even during a second attach or synchronous input RPC.
    std::unique_ptr<GMainContext, decltype(&g_main_context_unref)>
        context{g_main_context_new(), g_main_context_unref};
    std::thread dispatcher;
    std::atomic<bool> stopping{false};
    std::mutex lock;
    sf::Scanout scanout{[this](const sf::Image& image) { if (stream) stream->present(image); }};
    gint64 next_frame = 0;
    guint refresh = 0;

    void flush() {
        refresh = 0;
        next_frame = g_get_monotonic_time() + stream->snapshot_interval();
        try {
            scanout.flush();
        } catch (const std::exception& e) {
            stream->fail(e.what());
        }
    }

    void schedule() {
        // QEMU can send one Update per glyph. Apply each patch immediately
        // but composite the cursor and snapshot at most once per frame.
        if (!stream || !scanout.damaged() || refresh) return;
        auto delay = next_frame - g_get_monotonic_time();
        if (delay <= 0) return flush();
        refresh = g_timeout_add((delay + 999) / 1000, [](void *data) -> gboolean {
            auto& head = *static_cast<Head *>(data);
            std::lock_guard guard(head.lock);
            head.flush();
            return G_SOURCE_REMOVE;
        }, this);
    }

    static void call(GDBusConnection *, const char *, const char *, const char *, const char *name,
                     GVariant *args, GDBusMethodInvocation *invocation, void *data) {
        auto& session = *static_cast<Head *>(data);
        std::lock_guard guard(session.lock);
        try {
            session.scanout.method(name, args, invocation);
            session.schedule();
            g_dbus_method_invocation_return_value(invocation, nullptr);
        } catch (const std::exception& error) {
            g_dbus_method_invocation_return_error_literal(invocation, G_IO_ERROR, G_IO_ERROR_FAILED, error.what());
            if (session.stream) session.stream->fail(error.what());
        }
    }

    static GVariant *property(GDBusConnection *, const char *, const char *, const char *,
                              const char *name, GError **, void *) {
        return !strcmp(name, "Interfaces") ? g_variant_new_strv(nullptr, 0) : nullptr;
    }

public:
    const std::string path;
    std::unique_ptr<Stream> stream;

    Head(GDBusConnection *conn, const std::string& path) : path(path) {
        g_autoptr(GDBusConnection) channel = register_listener(conn, path.c_str());
        GError *error = nullptr;
        g_autoptr(GDBusNodeInfo) node = g_dbus_node_info_new_for_xml(sf::Scanout::xml(), &error);
        check(error);
        static const GDBusInterfaceVTable methods{call, property, nullptr, {}};
        g_main_context_push_thread_default(context.get());
        object = g_dbus_connection_register_object(channel, "/org/qemu/Display1/Listener",
            g_dbus_node_info_lookup_interface(node, listener), &methods, this, nullptr, &error);
        g_main_context_pop_thread_default(context.get());
        check(error);
        dispatcher = std::thread([this] {
            while (!stopping) g_main_context_iteration(context.get(), true);
        });
        display = g_steal_pointer(&channel);
        g_dbus_connection_start_message_processing(display);
    }

    void attach(GDBusConnection *conn, sf::QemuSeat& seat, std::unique_ptr<Client> client) {
        std::lock_guard guard(lock);
        stream = std::make_unique<Stream>(conn, seat, path, std::move(client));
        scanout.flush(true);
    }

    bool closed() const { return g_dbus_connection_is_closed(display); }

    void detach() {
        std::unique_ptr<Stream> old;
        std::lock_guard guard(lock);
        if (refresh) g_source_remove(refresh);
        refresh = 0;
        next_frame = 0;
        old = std::move(stream);
    }

    ~Head() {
        detach();
        stopping = true;
        g_main_context_wakeup(context.get());
        dispatcher.join();
        g_dbus_connection_unregister_object(display, object);
        g_object_unref(display);
    }
};

class Broker {
    GDBusConnection *conn;
    sf::QemuSeat seat;
    std::unique_ptr<Head> heads[2];

    static gboolean accept_client(int fd, GIOCondition, void *data) {
        auto& self = *static_cast<Broker *>(data);
        int socket = accept4(fd, nullptr, nullptr, SOCK_CLOEXEC);
        if (socket < 0) return G_SOURCE_CONTINUE;
        auto client = std::make_unique<Client>(socket);
        try {
            client->receive();
            auto& head = self.heads[client->head];
            if (head && head->stream) throw std::runtime_error("This VM head is already connected");
            auto path = guest_head(self.conn, client->label, client->physical);
            auto& other = self.heads[1 - client->head];
            if ((other && other->path == path) || (head && head->path != path))
                throw std::runtime_error("The VM display layout changed");
            if (!head) head = std::make_unique<Head>(self.conn, path);
            head->attach(self.conn, self.seat, std::move(client));
        } catch (const std::exception& e) {
            if (client) client->reply(e.what());
        }
        return G_SOURCE_CONTINUE;
    }

public:
    explicit Broker(GDBusConnection *control) : conn(control) {}

    void run(int listener_fd) {
        sockaddr_un address{};
        socklen_t length = sizeof address;
        if (getsockname(listener_fd, reinterpret_cast<sockaddr *>(&address), &length))
            throw std::runtime_error("Could not identify display socket");
        std::string directory(address.sun_path);
        directory.resize(directory.rfind('/'));
        int lock = open(directory.c_str(), O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (lock < 0) throw std::runtime_error("Could not open display directory");
        auto source = g_unix_fd_add(listener_fd, G_IO_IN, accept_client, this);
        // Also expire a broker whose first caller died before sending its FDs.
        auto timer = g_timeout_add_seconds(1, [](void *) -> gboolean { return G_SOURCE_CONTINUE; }, nullptr);
        while (!g_dbus_connection_is_closed(conn)) {
            g_main_context_iteration(nullptr, true);
            bool busy = false;
            for (auto& head : heads) {
                if (!head) continue;
                if (head->closed()) {
                    if (head->stream) head->stream->fail("QEMU disconnected the display");
                    head.reset();
                } else if (head->stream) {
                    if (head->stream->finished()) head->detach();
                    else busy = true;
                }
            }
            if (!busy && !flock(lock, LOCK_EX | LOCK_NB)) {
                unlink(address.sun_path);
                break;
            }
        }
        for (auto& head : heads)
            if (head && head->stream) head->stream->fail("QEMU disconnected the display");
        g_source_remove(source);
        g_source_remove(timer);
        close(listener_fd);
        close(lock);
    }
};
} // namespace

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--probe-text-clarity")) return sf::probe_text_clarity();
    int fd = -1, listener_fd = -1;
    if (argc != 3 || std::from_chars(argv[1], argv[1] + strlen(argv[1]), fd).ec != std::errc{} || fd < 3 ||
        std::from_chars(argv[2], argv[2] + strlen(argv[2]), listener_fd).ec != std::errc{} || listener_fd < 3)
        return 2;
    signal(SIGPIPE, SIG_IGN);
    try {
        g_autoptr(GDBusConnection) conn = peer(fd);
        Broker(conn).run(listener_fd);
        return 0;
    } catch (const std::exception& error) {
        fprintf(stderr, "Screenferry: %s\n", error.what());
        return 1;
    }
}
