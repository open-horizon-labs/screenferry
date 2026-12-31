// SSH broker or DCS6/DCS7 fleet display on stdin, reverse channel on stdout.
#include "receiver_strip.hpp"
#include "receiver_decoder.hpp"
#include "receiver_timing.hpp"
#include <array>
#include "receiver_input.hpp"
#include "receiver_password.hpp"
#include "receiver_texture.hpp"
#ifdef SF_UPSCALE
#include "receiver_upscale.hpp"
#endif
#include "receiver_visibility.hpp"
#include "receiver_viewer.hpp"
#include <atomic>
#include <bitset>
#include <climits>
#include <csignal>
#include <ctime>
#include <cstdio>
#include <cstring>
#include <cstdlib>
#include <sys/socket.h>
#include <syslog.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <memory>
#include <mutex>
#include <poll.h>
#include <spawn.h>
#include <string>
#include <sys/wait.h>
#include <thread>
#include <vector>
extern "C" {
#include <libavutil/intreadwrite.h>
}

namespace {

void reply(const void *data, size_t size) {
    ssize_t n;
    do n = write(STDOUT_FILENO, data, size); while (n < 0 && errno == EINTR);
    if (n != ssize_t(size)) throw std::runtime_error("Fleet display disconnected");
}

struct Feedback {
    int64_t tag = AV_NOPTS_VALUE;
    uint16_t decodeUS = 0;
    uint64_t mode = 0;
    int64_t pts = AV_NOPTS_VALUE, receiveUS = 0, decodedUS = 0;
};

enum class ControlMode { Regular, Show, Baton };
using sf::Control;
constexpr Uint32 clickReceipt = SDL_USEREVENT + unsigned(Control::Returning) + 1;

const char *controlNotice(Control state, bool baton) {
    switch (state) {
        case Control::Watching: return baton ? "Watching · Click or type to take control" : "Watching · F8 to take control";
        case Control::Yours: return baton ? "You have control"
                                          : "You have control · F9 to let the agent continue";
        case Control::Paused: return "Agent paused · F8 to take control · F9 to continue";
        case Control::Busy: return baton ? "Watching · Another viewer has control · Click or type to take control"
                                         : "Another viewer has control · F8 to try again";
        case Control::Taking: return "Requesting control…";
        case Control::Returning: return baton ? "Releasing control…" : "Returning control…";
        case Control::Waiting: return baton ? "Checking control…" : nullptr;
    }
    return nullptr;
}

class Stream {
    const bool dynamic, nativeText;
    const ControlMode controlMode;
    const sf::Timing *timing;
    std::atomic<uint32_t> batonEpoch{0};
    const sf::HevcOffer &offer;
    const std::optional<unsigned> fleet;
    std::atomic<bool> rendered{false}, offered{false};
    Feedback feedback;
    std::atomic<uint64_t> mode{0};
    std::atomic<bool> stopping{false};
    std::mutex mutex;
    AVPacket *packet = av_packet_alloc();
    AVFrame *decoded = av_frame_alloc(), *latest = av_frame_alloc();
    std::exception_ptr failure;
    std::thread worker;

    // A static desktop can legitimately stop sending frames indefinitely.
    // Poll even in the middle of a packet so shutdown never waits for SSH.
    bool read_exact(uint8_t *dst, size_t size, bool allow_eof = false) {
        pollfd fd{STDIN_FILENO, POLLIN, 0};
        while (size) {
            if (stopping) return false;
            int ready = poll(&fd, 1, 100);
            if (!ready || (ready < 0 && errno == EINTR)) continue;
            if (ready < 0) throw std::runtime_error("Cannot poll remote display");
            ssize_t n = read(fd.fd, dst, size);
            if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
            if (n < 0) throw std::runtime_error("Cannot read remote display");
            if (!n && allow_eof) return false;
            if (!n) throw std::runtime_error("Incomplete remote display stream");
            allow_eof = false;
            dst += n;
            size -= n;
        }
        return true;
    }

    static bool fraction(const uint8_t *bytes) {
        uint32_t bits = AV_RB32(bytes);
        float value;
        std::memcpy(&value, &bits, sizeof value);
        return value > 0 && value <= 1;
    }

    static void wake(Control state = Control::Waiting, uint32_t epoch = 0) {
        // Queue each transition in wire order, not just the newest state.
        // Only the 30-bit epoch goes in SDL's signed code field.
        SDL_Event event{};
        event.type = SDL_USEREVENT + unsigned(state);
        event.user.code = int(epoch);
        if (SDL_PushEvent(&event) != 1 && state != Control::Waiting)
            throw std::runtime_error("Cannot update control status. Reopen the window.");
    }

    static bool vmSize(int w, int h) {
        // Allow ultrawide scanouts without increasing the VM frame budget.
        return w >= 2 && w <= 5120 && h >= 2 && h <= 2304 && !((w | h) & 1)
            && w * h <= 4096 * 2304;
    }

    void decode() {
        uint8_t header[12];
        if (!read_exact(header, fleet ? 9 : sizeof header, true))
            throw std::runtime_error("No remote display stream");
        const auto dims = header + (fleet ? 4 : 0);
        int w = AV_RB16(dims), h = AV_RB16(dims + 2);
        // SSH VM sources reserve exactly (-1.0, +1.0) for HEVC. No other
        // negative crop fraction is valid, even when the codec was offered.
        bool hevc = offer.codec && (fleet ? !std::memcmp(header, "DCS7", 4)
                                          : AV_RB64(header + 4) == 0xbf8000003f800000ULL);
        if (nativeText) {
            if (!(header[4] & header[8] & 0x80))
                throw std::runtime_error("Remote Linux desktop does not support native text; update the host");
            header[4] &= 0x7f;
            header[8] &= 0x7f;
        }
        bool valid = fleet ? ((hevc || !std::memcmp(header, "DCS6", 4)) && w >= 2 && h >= 2 &&
                              (header[8] == 100 || header[8] == 75 || header[8] == 50))
                           : (hevc || (fraction(header + 4) && fraction(header + 8)));
        if (fleet && dynamic) valid = valid && vmSize(w, h) && header[8] == 100;
        if (!valid || !w || !h || w > 8192 || h > 8192 || w * h > 16 * 1024 * 1024) {
            if (fleet) reply("N", 1);
            throw std::runtime_error("Invalid remote display header");
        }
        const int maxPixels = dynamic ? 16 * 1024 * 1024 : ((w + 63) & ~63) * ((h + 63) & ~63);
        sf::VideoDecoder decoder;
        decoder.open(maxPixels, hevc ? &offer : nullptr);

        if (fleet) reply("Y", 1);
        bool received = false, reports = false;
        // Match by decoded PTS even when the decoder buffers or reorders.
        // A missing match omits the sample rather than guessing its arrival.
        struct Arrival { int64_t pts, time; };
        std::array<Arrival, 64> arrivals;
        size_t count = 0;
        while (!stopping) {
            // Each >IQ record contains one Annex B access unit. Present as
            // soon as decoded, without scheduling by the broker's timestamp.
            bool eof = !read_exact(header, sizeof header, true);
            if (stopping) return;
            if (!eof) {
                uint32_t size = AV_RB32(header);
                uint64_t pts = AV_RB64(header + 4);
                if (!size && pts == 0x5346430100ULL) {
                    if (!hevc || !received) throw std::runtime_error("Unexpected display codec change");
                    decoder.open(maxPixels, nullptr);
                    hevc = false;
                    std::fputs("HEVC downgraded to H.264\n", stderr);
                    continue;
                }
                if (fleet) {
                    if (!size) {
                        if (pts == 0) continue; // Idle heartbeat.
                        if (pts == 1) throw std::runtime_error("Fleet display ended");
                        if (!rendered) throw std::runtime_error("Premature fleet capability");
                        if (controlMode == ControlMode::Show && (pts & ~uint64_t(3)) == 0x5346435400ULL) {
                            wake(Control(unsigned(Control::Watching) + (pts & 3)));
                            continue;
                        }
                        if (controlMode == ControlMode::Baton && (pts >> 32) == 0x53464303) {
                            uint32_t epoch = uint32_t(pts) >> 2;
                            unsigned state = pts & 3;
                            if (epoch <= batonEpoch || state == 2)
                                throw std::runtime_error("Invalid window control update. Reopen the window.");
                            batonEpoch = epoch;
                            wake(Control(unsigned(Control::Watching) + state), epoch);
                            continue;
                        }
                        if (controlMode == ControlMode::Baton && offered && (*fleet & sf::input::mouse) &&
                            (pts >> 16) == 0x534643040000ULL && uint16_t(pts) != 1) {
                            SDL_Event event{};
                            event.type = clickReceipt;
                            event.user.code = uint16_t(pts);
                            if (SDL_PushEvent(&event) != 1)
                                throw std::runtime_error("Cannot report click status. Reopen the window.");
                            continue;
                        }
                        // fleet_vm announces each new guest mode twice (native
                        // and encoded dimensions) before the corresponding IDR.
                        if (dynamic && pts >> 48 && (pts >> 32) == uint32_t(pts)) {
                            w = AV_RB16(header + 8);
                            h = AV_RB16(header + 10);
                            if (!vmSize(w, h)) throw std::runtime_error("Invalid fleet VM display size");
                            // Invalidate the previous mode before the next IDR,
                            // even if the dimensions quickly change back.
                            ++mode;
                            continue;
                        }
                        if ((pts & ~uint64_t(7)) == 0x5346490200ULL) {
                            // This lease must authorize exactly the requested input.
                            // Never downgrade to view-only or extend an older grant.
                            if (!*fleet || (pts & 7) != *fleet || offered ||
                                (controlMode == ControlMode::Baton && !batonEpoch))
                                throw std::runtime_error("Fleet input permissions changed. Reconnect to choose input.");
                            offered = true;
                            wake();
                            continue;
                        }
                        if (pts == 0x5346460100ULL && !reports) {
                            if (*fleet && !offered)
                                throw std::runtime_error("Fleet input unavailable. Deselect input for view only.");
                            sf::Input::send(12);
                            reports = true;
                            continue;
                        }
                        throw std::runtime_error("Unsupported fleet display mode");
                    }
                    if (reports && pts == 4 && size == 4) {
                        uint8_t token[4];
                        if (!read_exact(token, sizeof token)) return;
                        sf::Input::send(12, AV_RB16(token), AV_RB16(token + 2));
                        continue;
                    }
                    if (pts <= 10 || pts >> 48) throw std::runtime_error("Unsupported fleet packet");
                }
                if (!size || size > 8 * 1024 * 1024 || av_new_packet(packet, size) < 0)
                    throw std::runtime_error("Invalid remote frame size");
                if (!read_exact(packet->data, size)) return;
            }
            // Carry the actual frame tag through decode/reordering. Only a
            // presented picture gets an ACK, not a superseded queued frame.
            const bool tracing = timing && timing->enabled();
            if (tracing && !eof) {
                packet->pts = AV_RB64(header + 4);
                arrivals[count++ % arrivals.size()] = {packet->pts, sf::Timing::now()};
            } else if (reports && !eof) {
                packet->pts = AV_RB32(header + 8);
            }
            auto started = reports ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
            decoder.decode(eof ? nullptr : packet, decoded, [&] {
                const auto decodedUS = tracing ? sf::Timing::now() : 0;
                if (decoded->width > 8192 || decoded->height > 8192 || decoded->decode_error_flags ||
                    ((!dynamic || fleet || !received) && (decoded->width != w || decoded->height != h)))
                    throw std::runtime_error("Invalid remote picture");
                received = true;
                // Decode every reference, but keep at most one pending picture
                // and one wake event while the renderer catches up.
                std::lock_guard lock(mutex);
                bool empty = !latest->data[0];
                av_frame_unref(latest);
                av_frame_move_ref(latest, decoded);
                if (reports) {
                    auto elapsed = std::chrono::steady_clock::now() - started;
                    auto us = std::chrono::duration_cast<std::chrono::microseconds>(elapsed).count();
                    feedback.tag = latest->pts == AV_NOPTS_VALUE ? AV_NOPTS_VALUE : int64_t(uint32_t(latest->pts));
                    feedback.decodeUS = uint16_t(std::min<int64_t>(us, 65535));
                }
                feedback.mode = mode;
                feedback.pts = AV_NOPTS_VALUE;
                if (tracing) {
                    for (size_t i = 0; i < std::min(count, arrivals.size()); ++i) {
                        const auto &arrival = arrivals[(count - 1 - i) % arrivals.size()];
                        if (arrival.pts != latest->pts) continue;
                        feedback.pts = arrival.pts;
                        feedback.receiveUS = arrival.time;
                        feedback.decodedUS = decodedUS;
                        break;
                    }
                }
                if (empty) wake();
            });
            av_packet_unref(packet);
            if (eof) throw std::runtime_error(received ? "Remote display disconnected" : "No remote frames");
        }
    }

public:
    Stream(bool dynamic, const sf::HevcOffer &offer, std::optional<unsigned> roles, ControlMode controlMode,
           bool nativeText, const sf::Timing *timing = nullptr)
        : dynamic(dynamic), nativeText(nativeText), controlMode(controlMode), timing(timing), offer(offer), fleet(roles) {}

    void presented() {
        rendered = true;
        reply("R", 1);
    }

    bool authorized() const { return !fleet || !*fleet || offered; }
    bool currentEpoch(uint32_t epoch) const { return epoch == batonEpoch; }
    bool current(uint64_t presentedMode) const { return mode == presentedMode; }

    void start() {
        if (!packet || !decoded || !latest) throw std::bad_alloc();
        worker = std::thread([this] {
            try {
                decode();
            } catch (const std::exception&) {
                batonEpoch = 0;
                std::lock_guard lock(mutex);
                ++mode;
                failure = std::current_exception();
                wake();
            }
        });
    }

    bool take(AVFrame *frame, Feedback& report, bool suspended) {
        std::lock_guard lock(mutex);
        // Retain a single newest frame for a hidden fleet lease. Revocation
        // and decode failures must still reach the UI while it isn't drawing.
        if (suspended && failure) std::rethrow_exception(failure);
        if (!suspended && latest->data[0]) {
            report = feedback;
            av_frame_unref(frame);
            av_frame_move_ref(frame, latest);
            return true;
        }
        if (failure) std::rethrow_exception(failure);
        return false;
    }

    ~Stream() {
        stopping = true;
        if (worker.joinable()) worker.join();
        av_frame_free(&latest);
        av_frame_free(&decoded);
        av_packet_free(&packet);
    }
};

using sf::check;

// A single 16x16 x264 High 4:4:4 Predictive IDR, full-range SMPTE 170M,
// constant Y/Cb/Cr = 120/80/176. Exercise the real decoder and RGB upload
// without a display connection, hardware probe or local encoder dependency.
bool probeTextClarity() {
    uint8_t sample[60 + AV_INPUT_BUFFER_PADDING_SIZE]{
        0x00,0x00,0x00,0x01,0x67,0xf4,0x00,0x0a,0x91,0x96,0x9e,0xc0,0x5b,0x81,0x01,0x03,
        0x20,0x00,0x00,0x03,0x00,0x20,0x00,0x00,0x03,0x00,0x51,0xe2,0x44,0xd4,0x00,0x00,
        0x00,0x01,0x68,0xce,0x0f,0x19,0x20,0x00,0x00,0x01,0x65,0x88,0x84,0x3a,0x24,0x50,
        0x00,0x10,0x07,0x8a,0x00,0x02,0x0a,0xb1,0x40,0x00,0x41,0x53
    };
    if (avcodec_find_decoder(AV_CODEC_ID_H264) != avcodec_find_decoder_by_name("h264")) return false;
    AVPacket packet{};
    packet.data = sample;
    packet.size = sizeof sample - AV_INPUT_BUFFER_PADDING_SIZE;
    AVFrame *frame = av_frame_alloc();
    if (!frame) return false;
    bool ok = false;
    try {
        sf::VideoDecoder decoder;
        decoder.open(64 * 64, nullptr);
        decoder.decode(&packet, frame, [&] {
            std::unique_ptr<SDL_Surface, decltype(&SDL_FreeSurface)> surface(
                SDL_CreateRGBSurfaceWithFormat(0, 16, 16, 32, SDL_PIXELFORMAT_BGRA32), SDL_FreeSurface);
            check(bool(surface));
            std::unique_ptr<SDL_Renderer, decltype(&SDL_DestroyRenderer)> renderer(
                SDL_CreateSoftwareRenderer(surface.get()), SDL_DestroyRenderer);
            check(bool(renderer));
            sf::VideoTexture video(renderer.get());
            video.update(frame);
            check(SDL_RenderCopy(renderer.get(), video.get(), nullptr, nullptr) == 0);
            SDL_RenderPresent(renderer.get());
            auto pixel = static_cast<const uint8_t *>(surface->pixels);
            ok = video.fullChroma() && !frame->decode_error_flags && std::abs(pixel[0] - 35) <= 4 &&
                 std::abs(pixel[1] - 102) <= 4 && std::abs(pixel[2] - 187) <= 4;
        });
    } catch (const std::exception &) {
        ok = false;
    }
    av_frame_free(&frame);
    return ok;
}

class Picture {
    SDL_Renderer *renderer;
    SDL_Window *window;
    const bool hasStrip, app;
    sf::VideoTexture texture;
#ifdef SF_UPSCALE
    sf::VideoUpscaler upscaler;
#endif
    AVFrame *frame = av_frame_alloc();
    uint64_t mode = 0;

public:
    sf::ViewerStrip strip;

    Picture(SDL_Renderer *r, SDL_Window *win, bool baton, bool desktop, int actions, unsigned roles, bool media)
        : renderer(r), window(win), hasStrip(baton || desktop), app(baton), texture(r),
          strip(actions, roles & sf::input::keyboard, roles & sf::input::mouse, desktop, media) {}
    ~Picture() { av_frame_free(&frame); }

    bool fullChroma() const { return texture.fullChroma(); }
    SDL_Point videoSize() const { return {texture.width(), texture.height()}; }

    // Video projection and pointer unprojection must use the identical
    // drawable rectangle, including any fractional display scaling.
    sf::PointerView bounds(int *strip = nullptr) const {
        int ww, wh, dw, dh;
        SDL_GetWindowSize(window, &ww, &wh);
        check(SDL_GetRendererOutputSize(renderer, &dw, &dh) == 0);
        int reserved = hasStrip && this->strip.reserved() && wh > 0
            ? std::min(dh, int(std::lround(double(dh) * this->strip.height(ww) / wh))) : 0;
        if (strip) *strip = reserved;
        SDL_Rect image{};
        if (texture.get()) {
            image = sf::fit(dw, dh - reserved, texture.width(), texture.height());
            if (!this->strip.dockedBelow()) image.y += reserved;
        }
        return {image, ww, wh, dw, dh};
    }

    const AVFrame *current(const Stream &stream) const {
        return stream.current(mode) && frame->data[0] ? frame : nullptr;
    }

    bool update(Stream& stream, Feedback& report, bool suspended, sf::Viewer &viewer) {
        if (!frame) throw std::runtime_error("Cannot allocate video frame");
        if (!stream.take(frame, report, suspended)) return false;
        if (mode != report.mode) viewer.invalidate();
        if (app && (frame->width != texture.width() || frame->height != texture.height()))
            syslog(LOG_INFO, "Screenferry app decoded %dx%d", frame->width, frame->height);
        mode = report.mode;
        texture.update(frame);
        if (!viewer.enabled()) av_frame_unref(frame);
        return true;
    }

    void detach() {
        // Wayland can expose the last committed buffer as soon as the user
        // returns, before a replacement link has authenticated its selection.
        texture.reset();
#ifdef SF_UPSCALE
        upscaler.reset();
#endif
        draw();
    }

    void draw() {
        auto view = bounds();
        check(SDL_RenderClear(renderer) == 0);
        if (texture.get()) {
            bool scaled = false;
#ifdef SF_UPSCALE
            scaled = hasStrip && upscaler.draw(renderer, texture, view.image, view.drawableHeight);
#endif
            if (!scaled) check(SDL_RenderCopy(renderer, texture.get(), nullptr, &view.image) == 0);
        }
        if (hasStrip)
            strip.draw(renderer, view.drawableWidth, view.drawableHeight, view.windowWidth, view.windowHeight);
        SDL_RenderPresent(renderer);
    }
};

// The launcher keeps the SSH authentication, not a live display. A resumed
// attachment starts at a fresh header and IDR, never midway through a GOP.
int inheritedSocket(const char *name, bool requiredIfSet = true) {
    const char *value = std::getenv(name);
    if (!value) return -1;  // Standalone pipes have no way to reattach.
    char *end = nullptr;
    long fd = std::strtol(value, &end, 10);
    if (*end || fd < 3 || fd > INT_MAX || fcntl(int(fd), F_GETFD) < 0) {
        if (!requiredIfSet) return -1;
        throw std::runtime_error("Invalid viewer socket");
    }
    return int(fd);
}

void request(int fd, char operation) {
    if (send(fd, &operation, 1, MSG_NOSIGNAL | MSG_DONTWAIT) != 1)
        throw std::runtime_error("Viewer control disconnected");
}

void nonblockingInput() {
    if (fcntl(STDOUT_FILENO, F_SETFL, fcntl(STDOUT_FILENO, F_GETFL) | O_NONBLOCK) < 0)
        throw std::runtime_error("Cannot open remote input channel");
}

bool reattach(int fd) {
    char kind = 0;
    iovec data{&kind, 1};
    alignas(cmsghdr) char rights[CMSG_SPACE(sizeof(int))]{};
    msghdr message{};
    message.msg_iov = &data;
    message.msg_iovlen = 1;
    message.msg_control = rights;
    message.msg_controllen = sizeof rights;
    ssize_t n = recvmsg(fd, &message, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
    if (n < 0 && (errno == EAGAIN || errno == EINTR)) return false;
    auto *header = CMSG_FIRSTHDR(&message);
    if (n != 1 || kind != 'V' || message.msg_flags & (MSG_CTRUNC | MSG_TRUNC) ||
        !header || header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS ||
        header->cmsg_len != CMSG_LEN(sizeof(int)))
        throw std::runtime_error("Cannot resume the remote display");
    int video;
    std::memcpy(&video, CMSG_DATA(header), sizeof video);
    bool ok = dup2(video, STDIN_FILENO) >= 0 && dup2(video, STDOUT_FILENO) >= 0;
    close(video);
    if (!ok) throw std::runtime_error("Cannot reopen the video channel");
    nonblockingInput();
    return true;
}

struct PasteStatus {
    const char *code;
    const char *message;
};

PasteStatus pasteStatus(sf::PasteState state, sf::PasteMode mode) {
    switch (state) {
        case sf::PasteState::Checking: return {"checking", "Checking Windows paste…"};
        case sf::PasteState::Ready:
            if (mode == sf::PasteMode::CtrlV)
                return {"ready", "Windows paste ready. Press Ctrl+V to paste from this computer."};
            if (mode == sf::PasteMode::CtrlAltV)
                return {"ready", "Windows paste ready. Press Ctrl+Alt+V to load clipboard."};
            return {"ready", "Windows paste ready. Press Ctrl+Shift+V to paste."};
        case sf::PasteState::Locked: return {"locked", "Dismiss the screen saver or unlock Windows, then retry paste to recheck."};
        case sf::PasteState::Busy: return {"busy", "Windows clipboard busy. Retry paste to recheck."};
        case sf::PasteState::Unavailable: return {"unavailable", "Paste unavailable. Check guest SSH and broker, then retry paste to recheck."};
        case sf::PasteState::Failed: return {"unavailable", "Could not copy to Windows. Retry paste to recheck."};
        case sf::PasteState::Disconnected: return {"disconnected", "Paste channel closed. Reconnect to Windows."};
        case sf::PasteState::Inactive: return {"paused", nullptr};
    }
    return {"unavailable", nullptr};
}

const char *pasteNotice(sf::PasteResult result, sf::PasteMode mode) {
    if (mode == sf::PasteMode::Kvm) {
        if (result == sf::PasteResult::TooLarge) return "KVM typing is limited to 256 characters.";
        if (result == sf::PasteResult::Unsupported) return "Use printable US ASCII without tabs or line breaks.";
        if (result == sf::PasteResult::Failed) return "KVM typing timed out. Check the field before retrying.";
    }
    switch (result) {
        case sf::PasteResult::Copied:
            if (mode == sf::PasteMode::CtrlAltV) return "Copied to Windows. Press Ctrl+V or Ctrl+Shift+V.";
            if (mode == sf::PasteMode::CtrlV || mode == sf::PasteMode::Terminal)
                return "Copied to Windows. Choose a field and press Ctrl+Shift+V.";
            return "Copied to Windows. Choose a field and press Ctrl+V.";
        case sf::PasteResult::NoText: return "Copy some text on this laptop first.";
        case sf::PasteResult::TooLarge: return "Copy less text. The paste limit is 1 MiB.";
        default: return nullptr;
    }
}

// Keep the title as a fallback for desktops without a notification daemon.
// Do not let notify-send inherit the video, input or clipboard sockets.
void notify(const char *message) {
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions)) return;
    if (!posix_spawn_file_actions_addclosefrom_np(&actions, 0)) {
        const char *args[]{"notify-send", "-a", "Screenferry", "Screenferry", message, nullptr};
        posix_spawnp(nullptr, args[0], &actions, nullptr, const_cast<char **>(args), environ);
    }
    posix_spawn_file_actions_destroy(&actions);
}

// Without data-control wl-copy may create a temporary window to acquire
// keyboard focus. Never use that fallback over the user's next application.
bool hasDataControl() {
#ifdef SF_WAYLAND
    wl_display *display = wl_display_connect(nullptr);
    if (!display) return false;
    auto *registry = wl_display_get_registry(display);
    static const wl_registry_listener listener{
        [](void *data, wl_registry *, uint32_t, const char *name, uint32_t) {
            if (!std::strcmp(name, "zwlr_data_control_manager_v1")) *static_cast<bool *>(data) = true;
        },
        [](void *, wl_registry *, uint32_t) {}
    };
    bool supported = false;
    wl_registry_add_listener(registry, &listener, &supported);
    wl_display_roundtrip(display);
    wl_registry_destroy(registry);
    wl_display_disconnect(display);
    return supported;
#else
    return false;
#endif
}

void writeClipboard(const char *text) {
    const bool wayland = !std::strcmp(SDL_GetCurrentVideoDriver(), "wayland");
    if (wayland) {
        static const bool supported = hasDataControl();
        if (supported) {
            // Always use wlr-data-control (wl-copy) on Wayland when available:
            // SDL_SetClipboardText relies on a fresh focus serial (often stale
            // after the 120 ms + SSH pull) and drops the selection when the
            // viewer closes. A private memory file keeps text off argv and
            // avoids blocking the SDL event loop on a full stdin pipe.
            int fd = memfd_create("clipboard", MFD_CLOEXEC);
            if (fd >= 0) {
                size_t bytes = std::strlen(text);
                posix_spawn_file_actions_t actions;
                bool spawned = false;
                if (pwrite(fd, text, bytes, 0) == ssize_t(bytes) && !posix_spawn_file_actions_init(&actions)) {
                    if (!posix_spawn_file_actions_adddup2(&actions, fd, STDIN_FILENO) &&
                        !posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0) &&
                        !posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO) &&
                        !posix_spawn_file_actions_addclosefrom_np(&actions, 3)) {
                        const char *args[]{"wl-copy", "--type", "text/plain;charset=utf-8", nullptr};
                        spawned = posix_spawnp(nullptr, args[0], &actions, nullptr, const_cast<char **>(args), environ) == 0;
                    }
                    posix_spawn_file_actions_destroy(&actions);
                }
                close(fd);
                if (spawned) return;
            }
        }
        if (!SDL_GetKeyboardFocus()) return;
    }
    SDL_SetClipboardText(text);
}

void view(const char *title, bool windowMode, bool vm, int control, std::optional<int> paste,
          std::optional<unsigned> fleet, unsigned sshRoles, sf::PasteMode pasteMode, int viewerFd,
          bool lowBandwidth, bool textClarity, ControlMode controlMode, bool nativeText, int actions, bool desktop,
          const char *provider, const char *profile) {
    const bool dynamic = windowMode || vm;
    const bool shared = controlMode != ControlMode::Regular;
    const bool baton = controlMode == ControlMode::Baton;
    const bool hasStrip = baton || desktop;
    const unsigned roles = fleet.value_or(sshRoles);
    const sf::HevcOffer hevc(!textClarity && (fleet || vm));
    SDL_SetHint(SDL_HINT_RENDER_SCALE_QUALITY, "linear");
    std::unique_ptr<SDL_Window, decltype(&SDL_DestroyWindow)> window(
        SDL_CreateWindow(title, SDL_WINDOWPOS_CENTERED, SDL_WINDOWPOS_CENTERED, 1280,
                         720 + (hasStrip ? sf::ControlBar::height : 0),
                         SDL_WINDOW_RESIZABLE | SDL_WINDOW_ALLOW_HIGHDPI), SDL_DestroyWindow);
    check(bool(window));
    std::unique_ptr<SDL_Renderer, decltype(&SDL_DestroyRenderer)> renderer(
        SDL_CreateRenderer(window.get(), -1, 0), SDL_DestroyRenderer);
    check(bool(renderer));
    if (hasStrip) SDL_SetWindowMinimumSize(window.get(), sf::ControlBar::appMinWidth,
                                           240 + sf::ControlBar::height);
    Picture picture(renderer.get(), window.get(), baton, desktop, actions, roles, fleet.has_value());
    auto &strip = picture.strip;
    sf::Viewer viewer(viewerFd);
    picture.draw();
    if (provider || (paste && *paste >= 0)) std::signal(SIGCHLD, SIG_IGN);
    sf::PasswordRequest password(provider, profile);
    if (provider) strip.enablePassword();
    std::unique_ptr<sf::Visibility> visibility;
    if (control >= 0 || fleet) visibility = std::make_unique<sf::Visibility>(window.get());
    if (fleet) {
        int top;
        auto view = picture.bounds(&top);
        int w = std::clamp(view.drawableWidth, 320, 8192);
        int h = std::clamp(view.drawableHeight - top, 240, 8192);
        uint8_t version = hevc.codec ? 7 : 6;
        if (lowBandwidth) version |= 0x80;
        if (textClarity) version |= 0x40;
        uint8_t hello[]{version, uint8_t(w >> 8), uint8_t(w), uint8_t(h >> 8), uint8_t(h)};
        reply(hello, sizeof hello);
    }
    sf::Timing timing;
    if (baton) timing.open("viewer");
    auto *trace = timing.enabled() ? &timing : nullptr;
    auto stream = std::make_unique<Stream>(dynamic, hevc, fleet, controlMode, nativeText, trace);
    stream->start();
    sf::Input input(paste.value_or(-1), [] { return sf::Clipboard::Text(SDL_GetClipboardText(), SDL_free); },
                    fleet, sshRoles, pasteMode, writeClipboard, sf::Clipboard::bootTime, nativeText, trace);
    bool ready = false, announced = false, reconnecting = false;
    bool minimized = false, fleetHidden = false;
    Control owner = Control::Waiting;
    uint32_t epoch = 0;
    bool inputPaused = false;
    auto desktopState = [&] {
        return !roles ? Control::Watching : inputPaused ? Control::Paused : Control::Yours;
    };
    auto canControl = [&] {
        if (inputPaused) return false;
        // A newer wire state can already be queued behind a local event.
        return !shared || (owner == Control::Yours && (!baton || (announced && stream->currentEpoch(epoch))));
    };
    auto focus = [&](bool active) { input.focus(active && canControl()); };
    const char *status = nullptr;
    auto setStatus = [&](const char *message) {
        status = message;
        std::string caption(title);
        if (shared) {
            if (auto notice = controlNotice(baton && !announced ? Control::Waiting : owner, baton))
                caption.append(" — ").append(notice);
        }
        if (baton && canControl() && input.clicks.warning())
            caption.append(" — ").append(input.clicks.warning());
        if (baton && canControl() && *fleet != 3)
            caption.append(*fleet == sf::input::keyboard ? " — Keyboard only" : " — Mouse only");
        if (inputPaused) caption.append(" — Input paused");
        else if (message && !baton) caption.append(" — ").append(message);
        if (picture.fullChroma()) caption.append(" — Text clarity (4:4:4)");
        if (message && baton && canControl()) caption.append(" — ").append(message);
        SDL_SetWindowTitle(window.get(), caption.c_str());
    };
    auto shown = sf::PasteState::Inactive, notified = shown;
    Uint64 firstPaint = 0, sample = 0;
    unsigned frames = 0;
    std::clock_t cpu = 0;
    Uint64 noticeUntil = 0;
    auto showPaste = [&](sf::PasteResult result = sf::PasteResult::Idle) {
        auto state = input.pasteState();
        if (state != shown) std::fprintf(stderr, "PASTE %s\n", pasteStatus(state, pasteMode).code);
        if (const char *message = pasteNotice(result, pasteMode)) {
            setStatus(message);
            if (SDL_GetTicks64() >= noticeUntil) notify(message);
            noticeUntil = SDL_GetTicks64() + 6000;
        } else if (state != shown ||
                   (noticeUntil && (result == sf::PasteResult::Sent || SDL_GetTicks64() >= noticeUntil))) {
            const char *message = pasteStatus(state, pasteMode).message;
            setStatus(message);
            noticeUntil = 0;
            // Keep repeated failures and routine resumes in the title only.
            if (message && state != sf::PasteState::Checking && state != notified) {
                notify(message);
                notified = state;
            }
        }
        shown = state;
    };
    auto attachPaste = [&](bool attached) {
        if (!paste || *paste < 0 || (attached && !canControl())) return;
        input.videoAttached(attached);
        showPaste();
    };
    bool redraw = false;
    auto sendControl = [&](uint16_t action) {
        sf::Input::send(26, epoch >> 16, uint16_t(epoch), action);
    };
    sf::AutoFit autoFit;
    std::optional<uint64_t> fitFrame;
    sf::AppSize fitTarget;
    SDL_Point beforeFit{};
    Uint64 fitDeadline = 0;
    char fitNotice[96];
    auto usableAppSize = [&] {
        int reserved;
        const auto view = picture.bounds(&reserved);
        return sf::AppSize{view.drawableWidth, view.drawableHeight - reserved}.scaled(strip.fitPercent());
    };
    auto usableDesktopSize = [&] {
        const auto scaled = usableAppSize();
        return SDL_Point{scaled.width & ~1, scaled.height & ~1};
    };
    auto requestFit = [&](sf::AppSize target, bool automatic, bool localFocus) {
        const bool oversize = !automatic && strip.oversize();
        if (!input.fitWindow(target, oversize, localFocus)) return false;
        fitTarget = target;
        beforeFit = picture.videoSize();
        syslog(LOG_INFO, "Screenferry app Fit %dx%d oversize=%d auto=%d",
               target.width, target.height, oversize, automatic);
        strip.message("Fitting window…");
        fitDeadline = SDL_GetTicks64() + 5500;
        if (strip.autoFit()) autoFit.sent(target);
        fitFrame.reset();
        return true;
    };
    auto pollAutoFit = [&] {
        if (!strip.autoFit() || password.pending()) return false;
        if (fleetHidden || (SDL_GetWindowFlags(window.get()) & (SDL_WINDOW_HIDDEN | SDL_WINDOW_MINIMIZED))) {
            autoFit.hide();
            fitFrame.reset();
            return false;
        }
        const Uint64 now = SDL_GetTicks64();
        // Size events are in logical units and can miss a drawable-only
        // DPI change. Sample usable pixels after draining the event queue.
        autoFit.observe(usableAppSize(), now);
        const auto target = autoFit.pending(now);
        const bool localFocus = SDL_GetKeyboardFocus() == window.get();
        if (!target || !ready || !canControl() || strip.interacting() || !input.canFitWindow(localFocus)) {
            fitFrame.reset();
            return false;
        }
        int keyCount;
        const Uint8 *keys = SDL_GetKeyboardState(&keyCount);
        const bool heldKeys = localFocus && std::any_of(keys, keys + keyCount, [](Uint8 key) { return key; });
        const bool heldButtons = (localFocus || SDL_GetMouseFocus() == window.get()) &&
            SDL_GetMouseState(nullptr, nullptr);
        if (heldKeys || heldButtons) {
            fitFrame.reset();
            return false;
        }
        if (!localFocus && visibility) {
            if (!fitFrame) fitFrame = visibility->frameSerial();
            if (!visibility->visibleAfter(*fitFrame)) return false;
        }
        return requestFit(*target, true, localFocus);
    };
    // A quick tap can finish before the grant comes back. Only hold input
    // for this focused window and the very next reply to this Take.
    std::vector<SDL_Event> pendingInput;
    std::optional<sf::AppSize> pendingFit;
    std::bitset<8> heldModifiers;
    Uint64 claimDeadline = 0;
    auto cancelClaimInput = [&] {
        pendingInput.clear();
        pendingFit.reset();
        heldModifiers.reset();
        claimDeadline = 0;
    };
    auto queueInput = [&](const SDL_Event& e) {
        if (e.type == SDL_MOUSEMOTION && !pendingInput.empty() && pendingInput.back().type == SDL_MOUSEMOTION)
            pendingInput.back() = e;
        else if (pendingInput.size() < 64)
            pendingInput.push_back(e);
        else cancelClaimInput();
    };
    auto ownership = [&](Control state) {
        if (password.pending()) password.fail("Password canceled: control changed.");
        fitFrame.reset();
        const bool requested = owner == Control::Taking;
        // Older APPS3 servers may grant control without a local request.
        if (!baton && state == Control::Yours && owner != Control::Taking)
            throw std::runtime_error("Unexpected control grant. Reopen the window.");
        if (baton && owner == Control::Yours) {
            input.clicks.reset();
            strip.clickWarning(nullptr);
            fitDeadline = 0;
            input.focus(false); // Clear held keys/buttons even across two grants.
            attachPaste(false);
        }
        owner = state;
        if (baton) {
            strip.control(announced ? owner : Control::Waiting);
            redraw = true;
        }
        if (baton && owner == Control::Yours) {
            sendControl(2); // Acknowledge this grant before selecting any roles.
            if (announced && !fleetHidden && !minimized) attachPaste(true);
        }
        const bool focused = ready && announced && !fleetHidden && !minimized && SDL_GetKeyboardFocus() == window.get();
        focus(focused);
        if (requested && focused && canControl() && SDL_GetTicks64() < claimDeadline) {
            if (pendingFit && !requestFit(*pendingFit, false, true))
                strip.message("Release keys and buttons first");
            for (const auto& event : pendingInput)
                input.handle(event, sf::Input::pointerEvent(event.type) ? picture.bounds() : sf::PointerView{});
        }
        cancelClaimInput();
        setStatus(status);
    };
    auto changeControl = [&](bool take) {
        if (!announced || fleetHidden || minimized || SDL_GetKeyboardFocus() != window.get() ||
            owner == Control::Taking || owner == Control::Returning ||
            (baton && !stream->currentEpoch(epoch))) return;
        if (take ? owner == Control::Yours : owner != Control::Yours && owner != Control::Paused) return;
        ownership(take ? Control::Taking : Control::Returning);
        if (baton && take) claimDeadline = SDL_GetTicks64() + 1000;
        sendControl(take);
    };
    auto toggleFullscreen = [&] {
        cancelClaimInput();
        bool fullscreen = SDL_GetWindowFlags(window.get()) & SDL_WINDOW_FULLSCREEN;
        check(SDL_SetWindowFullscreen(window.get(), fullscreen ? 0 : SDL_WINDOW_FULLSCREEN_DESKTOP) == 0);
        if (desktop) strip.fullscreen(!fullscreen);
        redraw = true;
    };
    auto desktopFitEligible = [&] {
        return ready && announced && !fleetHidden && !minimized && canControl() &&
               SDL_GetKeyboardFocus() == window.get() && input.canFitDesktop();
    };
    bool typingClipboard = false;
    bool passwordChord = false;
    bool passwordRefocusClick = false;
    auto requestPassword = [&](bool chord) {
        redraw = true;
        if (!ready || !announced || fleetHidden || minimized || !canControl() ||
            SDL_GetKeyboardFocus() != window.get()) strip.message("Take control first");
        else if (input.clicks.pending() || input.clicks.warning()) strip.message("Check click first");
        else if (input.pasting() || strip.interacting() || SDL_GetMouseState(nullptr, nullptr) ||
                 (SDL_GetModState() & (KMOD_CTRL | KMOD_GUI | KMOD_MODE | KMOD_CAPS)) ||
                 (!chord && (!input.canTypeText() || (SDL_GetModState() & (KMOD_SHIFT | KMOD_ALT)))))
            strip.message("Check keys & Caps Lock");
        else password.start();
    };
    auto passwordEvent = [&](const SDL_Event &e) {
        if (e.type == SDL_WINDOWEVENT && e.window.event == SDL_WINDOWEVENT_FOCUS_LOST)
            passwordChord = false;
        if (e.type == SDL_KEYDOWN || e.type == SDL_KEYUP) {
            auto key = e.key.keysym.scancode;
            auto mod = e.key.keysym.mod;
            if (key == SDL_SCANCODE_P && passwordChord) {
                if (e.type == SDL_KEYUP) passwordChord = false;
                return true;
            }
            if (key == SDL_SCANCODE_P && e.type == SDL_KEYDOWN &&
                (mod & KMOD_ALT) && (mod & KMOD_SHIFT) && !(mod & (KMOD_CTRL | KMOD_GUI | KMOD_MODE))) {
                if (e.key.repeat) return true;
                passwordChord = true;
                if (!password.pending()) requestPassword(true);
                return true;
            }
            if (password.failed() && e.type == SDL_KEYDOWN && key == SDL_SCANCODE_ESCAPE) {
                password.cancel();
                return true;
            }
            if (password.pending()) {
                // Release any modifiers already sent before the shortcut.
                if (e.type == SDL_KEYUP) return false;
                if (key == SDL_SCANCODE_LSHIFT || key == SDL_SCANCODE_RSHIFT ||
                    key == SDL_SCANCODE_LALT || key == SDL_SCANCODE_RALT) return true;
                password.cancel();
                return true;
            }
        }
        return false;
    };
    auto chromeEvent = [&](const SDL_Event &e) {
        if (desktop && strip.enableDesktopFit(desktopFitEligible())) redraw = true;
        if (!sf::Input::pointerEvent(e.type)) return false;
        const bool focused = ready && announced && !fleetHidden && !minimized && SDL_GetKeyboardFocus() == window.get();
        sf::BarAction action = sf::BarAction::Idle;
        if (!strip.pointer(window.get(), e, action, redraw)) {
            if (!password.pending()) return false;
            if (passwordRefocusClick && (e.type == SDL_MOUSEBUTTONDOWN || e.type == SDL_MOUSEBUTTONUP)) {
                if (e.type == SDL_MOUSEBUTTONUP) passwordRefocusClick = false;
                return true;
            }
            if (e.type != SDL_MOUSEMOTION) password.cancel();
            return true;
        }
        if (!focused) return true;
        if (action == sf::BarAction::CancelPassword) password.cancel();
        else if (password.pending()) return true;
        else if (action == sf::BarAction::Password) requestPassword(false);
        else if (action == sf::BarAction::TypeClipboard && canControl()) {
            if (input.clicks.pending()) strip.message("Check click first");
            else if (SDL_GetModState() & (KMOD_CTRL | KMOD_ALT | KMOD_SHIFT | KMOD_GUI | KMOD_CAPS) ||
                     SDL_GetMouseState(nullptr, nullptr) || !input.typeClipboard())
                strip.message("Check keys & Caps Lock");
            else {
                typingClipboard = true;
                strip.typingClipboard(true);
            }
        } else if (desktop && action == sf::BarAction::FitScale) {
            const auto size = usableDesktopSize();
            if (size.x < 640 || size.y < 480)
                strip.message("Increase scale or viewer size");
            else
                strip.message("Click Fit Desktop to apply");
        } else if (desktop && action == sf::BarAction::FitDesktop) {
            if (!desktopFitEligible() || strip.interacting() || SDL_GetMouseState(nullptr, nullptr)) return true;
            const SDL_Point size = usableDesktopSize();
            // Advertise one temporary VirtIO mode over the existing console.
            // Only the mapped Windows broker can validate and apply it. Older
            // bridges ignore this tagged probe, retaining preset-mode Fit.
            if (strip.requestDesktopFit(size) && std::getenv("SCREENFERRY_VM_FIT_HINT") &&
                size.x >= 640 && size.y >= 480 && size.x <= 5120 && size.y <= 2304 &&
                ((size.x + 15) & ~15) * ((size.y + 15) & ~15) <= 4096 * 2304)
                sf::Input::send(5, size.x | 0xe000, size.y | 0xe000, 3);
        } else if (desktop && action == sf::BarAction::Fullscreen) toggleFullscreen();
        else if (desktop && roles && action == sf::BarAction::Pause) {
            // Local suspension keeps the desktop lease, not an APPS3 baton
            // handoff. Focus changes must never re-arm a paused viewer.
            inputPaused = !inputPaused;
            viewer.invalidate();
            focus(!inputPaused);
            attachPaste(!inputPaused);
            strip.control(desktopState());
            setStatus(status);
        } else if (baton && action == sf::BarAction::Baton) changeControl(owner != Control::Yours);
        else if (baton && action == sf::BarAction::AutoFit) {
            strip.toggleAutoFit();
            autoFit = {};
            fitFrame.reset();
        } else if (baton && action == sf::BarAction::FitScale) {
            if (!sf::appFitSize(usableAppSize()).width)
                strip.message("Increase scale or viewer size");
            else if (!strip.autoFit())
                strip.message("Click Fit to apply");
        } else if (baton && action == sf::BarAction::Fit) {
            const auto target = sf::appFitSize(usableAppSize());
            if (!target.width) strip.message("Increase scale or viewer size");
            else if (owner == Control::Watching || owner == Control::Busy) {
                changeControl(true);
                if (owner == Control::Taking) pendingFit = target;
            } else if (canControl() && !requestFit(target, false, true))
                strip.message("Release keys and buttons first");
        } else if (action == sf::BarAction::Media || (action == sf::BarAction::Clipboard && canControl())) {
            input.interruptPaste();
            strip.request(action);
        }
        return true;
    };
    auto contentEvent = [&](const SDL_Event &e) {
        if (canControl()) {
            if (baton) {
                if (fleetHidden || minimized) return false;
                // Restore and focus events can arrive in either order. The
                // focused viewer must select its roles before the first press.
                if (e.type == SDL_MOUSEBUTTONDOWN || e.type == SDL_KEYDOWN) input.focus(true);
            }
            return input.handle(e, sf::Input::pointerEvent(e.type) ? picture.bounds() : sf::PointerView{});
        }
        if (e.type == SDL_KEYDOWN && e.key.keysym.sym == SDLK_F11) return !e.key.repeat;
        if (!baton || fleetHidden || minimized) return false;
        if (owner == Control::Watching || owner == Control::Busy) {
            // A modifier on its own is not a Take. Remember physical sides
            // for a first chord or modified click, even on a very quick tap.
            if (e.type == SDL_KEYDOWN || e.type == SDL_KEYUP) {
                const unsigned index = e.key.keysym.scancode - SDL_SCANCODE_LCTRL;
                if (index < heldModifiers.size()) heldModifiers[index] = e.type == SDL_KEYDOWN;
            }
            if (!input.claimsWindow(e, e.type == SDL_MOUSEBUTTONDOWN ? picture.bounds() : sf::PointerView{}))
                return false;
            const auto held = heldModifiers;
            changeControl(true);
            if (owner != Control::Taking) return false;
            auto modifier = [&](int index, Uint32 type) {
                SDL_Event event{};
                event.type = type;
                event.key.keysym.scancode = SDL_Scancode(SDL_SCANCODE_LCTRL + index);
                queueInput(event);
            };
            for (unsigned i = 0; i < held.size(); ++i)
                if (held[i]) modifier(i, SDL_KEYDOWN);

            // Wayland can supply a modifier mask without a physical down
            // (and therefore no future up). Scope it to this one press.
            constexpr SDL_Keymod groups[] = {KMOD_CTRL, KMOD_SHIFT, KMOD_ALT, KMOD_GUI};
            std::bitset<4> transient;
            if (e.type == SDL_KEYDOWN) {
                for (unsigned i = 0; i < transient.size(); ++i) {
                    if (!held[i] && !held[i + 4] && (e.key.keysym.mod & groups[i])) {
                        modifier(i, SDL_KEYDOWN);
                        transient.set(i);
                    }
                }
            }
            queueInput(e);
            for (unsigned i = 0; i < transient.size(); ++i)
                if (transient[i]) modifier(i, SDL_KEYUP);
            return false;
        }
        if (owner == Control::Taking && SDL_GetTicks64() < claimDeadline &&
            (e.type == SDL_KEYDOWN || e.type == SDL_KEYUP || e.type == SDL_MOUSEBUTTONDOWN ||
             e.type == SDL_MOUSEBUTTONUP || (e.type == SDL_MOUSEMOTION && e.motion.state))) {
            queueInput(e);
        }
        return false;
    };
    Uint64 resumeStarted = 0;
    for (;;) {
        SDL_Event e;
        redraw = false;
        if (SDL_WaitEventTimeout(&e, canControl() && input.pasting() ? (input.typingClipboard() ? 8 : 16) : 100)) {
            do {
                if (e.type == SDL_QUIT) return;
                if (e.type == SDL_KEYDOWN || e.type == SDL_TEXTINPUT ||
                    e.type == SDL_MOUSEBUTTONDOWN || e.type == SDL_MOUSEWHEEL)
                    viewer.invalidate(); // Local takeover supersedes an earlier screenshot.
                if (e.type == clickReceipt) {
                    input.clicks.receive(e.user.code);
                    continue;
                }
                // A new gesture supersedes a Fit waiting for control. Do not
                // resize underneath a click aimed at the old picture.
                if (pendingFit && (e.type == SDL_MOUSEBUTTONDOWN || e.type == SDL_MOUSEWHEEL ||
                                   e.type == SDL_KEYDOWN))
                    pendingFit.reset();
                if (provider && passwordEvent(e)) continue;
                if (typingClipboard && (e.type == SDL_MOUSEBUTTONDOWN || e.type == SDL_MOUSEWHEEL))
                    input.interruptPaste();
                if (shared && e.type >= SDL_USEREVENT + unsigned(Control::Watching) &&
                    e.type <= SDL_USEREVENT + unsigned(Control::Busy)) {
                    if (baton && uint32_t(e.user.code) != epoch + 1) cancelClaimInput();
                    epoch = e.user.code;
                    ownership(Control(e.type - SDL_USEREVENT));
                } else if (shared && !baton && (e.type == SDL_KEYDOWN || e.type == SDL_KEYUP) &&
                           (e.key.keysym.sym == SDLK_F8 || e.key.keysym.sym == SDLK_F9)) {
                    if (e.type == SDL_KEYDOWN && !e.key.repeat)
                        changeControl(e.key.keysym.sym == SDLK_F8);
                } else if (hasStrip && chromeEvent(e)) {
                    continue;
                } else if (e.type == SDL_WINDOWEVENT) {
                    if (visibility) visibility->event(e.window);
                    switch (e.window.event) {
                        case SDL_WINDOWEVENT_CLOSE: return;
#if SDL_VERSION_ATLEAST(2,0,18)
                        case SDL_WINDOWEVENT_DISPLAY_CHANGED:
#endif
                        case SDL_WINDOWEVENT_SIZE_CHANGED:
                            cancelClaimInput();
                            strip.cancel();
                            viewer.invalidate();
                            input.interruptPaste();
                            redraw = true;
                            break;
                        case SDL_WINDOWEVENT_EXPOSED: redraw = true; break;
                        case SDL_WINDOWEVENT_HIDDEN:
                        case SDL_WINDOWEVENT_MINIMIZED:
                            cancelClaimInput();
                            viewer.invalidate();
                            input.interruptPaste();
                            if (baton) strip.cancel();
                            minimized = true;
                            autoFit.hide();
                            fitFrame.reset();
                            if (fleet) input.focus(false);
                            break;
                        case SDL_WINDOWEVENT_SHOWN:
                        case SDL_WINDOWEVENT_RESTORED:
                            minimized = false;
                            break;
                        case SDL_WINDOWEVENT_FOCUS_GAINED:
                            focus(ready && announced && !fleetHidden && !minimized);
                            break;
                        case SDL_WINDOWEVENT_FOCUS_LOST:
                            if (password.pending()) passwordRefocusClick = true;
                            cancelClaimInput();
                            viewer.invalidate();
                            input.focus(false);
                            strip.cancel();
                            redraw = hasStrip || redraw;
                            break;
                        case SDL_WINDOWEVENT_LEAVE:
                            strip.leave();
                            redraw = hasStrip || redraw;
                            break;
                    }
                } else if (e.type == SDL_RENDER_DEVICE_RESET || e.type == SDL_RENDER_TARGETS_RESET) {
                    viewer.invalidate();
                    strip.reset();
                    redraw = true;
                } else if (ready && SDL_GetKeyboardFocus() == window.get() && contentEvent(e)) {
                    toggleFullscreen();
                }
#if SDL_VERSION_ATLEAST(2,0,22)
                if (e.type == SDL_TEXTEDITING_EXT) SDL_free(e.editExt.text);
#endif
            } while (SDL_PollEvent(&e));
        }
        if (hasStrip && strip.tick()) redraw = true;
        if (baton && strip.clickWarning(input.clicks.warning())) {
            setStatus(status);
            redraw = true;
        }
        const bool hidden = visibility && visibility->hidden();
        // A fleet lease is not a resumable SSH channel. Keep receiving
        // references, pings and revocations, but don't present or ACK frames
        // while offscreen. A new REQUEST could claim a different display.
        const bool wasHidden = fleetHidden;
        fleetHidden = fleet && (minimized || hidden);
        if (fleetHidden && !wasHidden) {
            cancelClaimInput();
            input.focus(false);
            if (baton) strip.cancel();
            attachPaste(false);
        }
        const bool restored = wasHidden && !fleetHidden;
        if (announced && !ready && (stream || reconnecting) && SDL_GetTicks64() - resumeStarted >= 20000)
            throw std::runtime_error("Remote display did not resume. Reconnect to try again.");
        if (ready && hidden && !fleet) {
            input.focus(false);
            attachPaste(false);
            ready = false;
            request(control, 'P');
            shutdown(STDIN_FILENO, SHUT_RDWR);
            picture.detach();
            setStatus(status);
            stream.reset();
        }
        if (provider) {
            if (password.pending()) {
                if (!ready || !announced || !canControl() || input.clicks.pending() || input.clicks.warning())
                    password.fail("Password canceled: check control and the selected field.");
                else {
                    // Authorization can temporarily cover or retile the viewer.
                    // Only begin typing when it is visible and focused again.
                    const bool wasReady = password.readyToType();
                    const bool active = !fleetHidden && !minimized && SDL_GetKeyboardFocus() == window.get();
                    password.poll(input, active, typingClipboard);
                    if (!wasReady && password.readyToType() && !active) SDL_RaiseWindow(window.get());
                }
                if (typingClipboard) strip.typingClipboard(true);
            } else {
                passwordRefocusClick = false;
            }
            if (strip.passwordMessage(password.message(), password.failed())) redraw = true;
        }
        if (typingClipboard) {
            // Never resume a password across a focus change, hidden window or
            // new grant, even if SDL has not processed its revoke event yet.
            const bool active = ready && announced && !fleetHidden && !minimized && canControl() &&
                                SDL_GetKeyboardFocus() == window.get();
            const auto result = input.typingClipboard() ? input.pollPaste(active) : sf::PasteResult::Idle;
            if (!input.typingClipboard()) {
                typingClipboard = false;
                strip.typingClipboard(false);
                if (active) {
                    switch (result) {
                        case sf::PasteResult::Sent: strip.message("Keystrokes sent"); break;
                        case sf::PasteResult::NoText: strip.message("Copy text first"); break;
                        case sf::PasteResult::TooLarge: strip.message("256 characters max"); break;
                        case sf::PasteResult::Unsupported: strip.message("Printable US ASCII only"); break;
                        default: strip.message("Typing stopped"); break;
                    }
                }
                redraw = true;
            }
        } else if (canControl() && (pasteMode == sf::PasteMode::Kvm || (paste && *paste >= 0))) {
            // Report retries even when the probe gets a reply in the same poll.
            if (input.pasteState() != shown) showPaste();
            showPaste(input.pollPaste(ready && announced && !fleetHidden && !minimized &&
                                      SDL_GetKeyboardFocus() == window.get()));
        }
        if (!stream) {
            if (!reconnecting) {
                if (hidden) continue;
                request(control, 'R');
                setStatus("Resuming…");
                resumeStarted = SDL_GetTicks64();
                reconnecting = true;
            }
            if (!reattach(control)) continue;
            reconnecting = false;
            stream = std::make_unique<Stream>(dynamic, hevc, fleet, controlMode, nativeText);
            stream->start();
        }
        if (desktop && strip.enableDesktopFit(desktopFitEligible())) redraw = true;
        Feedback report;
        const bool was444 = picture.fullChroma();
        const bool updated = picture.update(*stream, report, fleetHidden && ready, viewer);
        if (fitDeadline && ready && !fleetHidden) {
            auto size = picture.videoSize();
            bool matched = size.x == fitTarget.width && size.y == fitTarget.height;
            bool changed = size.x != beforeFit.x || size.y != beforeFit.y;
            // Restoring a maximized app can produce an intermediate frame.
            // A VDI session can already be at the largest reachable size.
            // The guest rounds the constrained edge down to an even pixel.
            bool scaled = size.x < fitTarget.width && size.y < fitTarget.height &&
                (size.y == (fitTarget.height * size.x / fitTarget.width & ~1) ||
                 size.x == (fitTarget.width * size.y / fitTarget.height & ~1));
            if (((matched || scaled) && changed) || SDL_GetTicks64() >= fitDeadline) {
                std::snprintf(fitNotice, sizeof fitNotice, "%s · %d×%d",
                              scaled ? "Scaled to fit" : matched ? "Fits viewer" : changed ? "App size" : "Size unchanged",
                              size.x, size.y);
                strip.message(fitNotice);
                fitDeadline = 0;
                redraw = true;
            }
        }
        if (pollAutoFit()) redraw = true;
        if (updated) {
            picture.draw();
            if (report.pts != AV_NOPTS_VALUE)
                timing.record('P', {report.pts, report.receiveUS, report.decodedUS, sf::Timing::now()});
            if (was444 != picture.fullChroma()) setStatus(status);
            if (!ready) {
                ready = true;
                if (announced) setStatus(nullptr);
                if (pasteMode != sf::PasteMode::Standard && pasteMode != sf::PasteMode::Kvm && paste.value_or(-1) < 0)
                    setStatus(pasteMode == sf::PasteMode::CtrlV
                                  ? "Ctrl+V unavailable. Check the Clipferry mapping and reconnect."
                                  : "Linux paste unavailable. Check the Clipferry mapping and reconnect.");
                else if (paste && *paste < 0)
                    setStatus(std::getenv("SCREENFERRY_PASTE_FD") ? "Invalid paste channel. Reconnect to Windows."
                                                                 : "Linux paste off. Use Clipferry to send text once.");
                if (fleet) {
                    stream->presented();
                    firstPaint = sample = SDL_GetTicks64();
                    cpu = std::clock();
                }
                if (announced) { // First picture after SSH resume.
                    attachPaste(true);
                    focus(SDL_GetKeyboardFocus() == window.get());
                }
            }
            if (report.tag != AV_NOPTS_VALUE)
                sf::Input::send(13, report.tag >> 16, report.tag, report.decodeUS);
            ++frames;
        } else if ((redraw || restored) && ready && !fleetHidden) {
            picture.draw();
        }
        if (restored && ready && announced) {
            attachPaste(true);
            focus(SDL_GetKeyboardFocus() == window.get());
        }
        if (ready && !announced && stream->authorized() && (!shared || owner != Control::Waiting)) {
            announced = true;
            if (hasStrip) {
                strip.control(desktop ? desktopState() : owner);
                setStatus(status);
                if (!fleetHidden) picture.draw();
            }
            focus(!fleetHidden && SDL_GetKeyboardFocus() == window.get());
            // Legacy gateways ignore statistics. Keep ordinary down records
            // unchanged until the broker explicitly returns SFCK support.
            if (baton && (roles & sf::input::mouse)) sf::Input::send(6, 0x5346, 0x434b, 3);
            std::fputs("READY\n", stderr);
            viewer.ready();
            if (!fleetHidden) attachPaste(true);
        }
        if (viewer.enabled() && announced) {
            const bool active = ready && !inputPaused && !fleetHidden && !minimized && SDL_GetKeyboardFocus() == window.get();
            viewer.poll(input, active ? picture.current(*stream) : nullptr);
        }
        if (ready && fleet) {
            Uint64 now = SDL_GetTicks64();
            if (!announced && now - firstPaint >= 5000)
                throw std::runtime_error("Fleet input unavailable. Deselect input for view only.");
            if (now - sample >= 1000) {
                auto current = std::clock();
                auto ms = (current - cpu) * 1000 / CLOCKS_PER_SEC;
                sf::Input::send(6, std::min(frames, 65535u), std::min<Uint64>(now - sample, 65535),
                                std::clamp<std::clock_t>(ms, 0, 65535));
                frames = 0;
                sample = now;
                cpu = current;
            }
        }
    }
}

} // namespace

int main(int argc, char **argv) {
    if (argc == 2 && !std::strcmp(argv[1], "--probe-text-clarity")) {
        av_log_set_level(AV_LOG_QUIET);
        return probeTextClarity() ? 0 : 1;
    }
    if (argc == 2 && !std::strcmp(argv[1], "--probe-hevc")) {
        av_log_set_level(AV_LOG_QUIET);
        return sf::HevcOffer(true, true).codec ? 0 : 1;
    }
    std::optional<unsigned> fleet;
    unsigned sshRoles = 3;
    sf::PasteMode pasteMode = sf::PasteMode::Standard;
    bool hasPasteFlag = false;
    const bool nativeText = argc == 3 && !std::strcmp(argv[2], "--native-text");
    if (nativeText) --argc;
    const bool lowBandwidth = argc >= 6 && !std::strcmp(argv[argc - 1], "--low-bandwidth");
    const bool textClarity = argc >= 4 && !std::strcmp(argv[argc - 1], "--text-clarity");
    if (lowBandwidth || textClarity) --argc;
    const char *provider = nullptr, *profile = nullptr;
    if (argc >= 5 && !std::strcmp(argv[argc - 3], "--password-profile")) {
        provider = argv[argc - 2];
        profile = argv[argc - 1];
        if (!sf::PasswordRequest::valid(provider, profile)) return 2;
        argc -= 3;
    }
    if (argc >= 4) {
        const char *flag = argv[argc - 1];
        if (!std::strcmp(flag, "--clipferry-ctrl-v") || !std::strcmp(flag, "--clipferry-paste=ctrl-v")) {
            pasteMode = sf::PasteMode::CtrlV;
            hasPasteFlag = true;
            --argc;
        } else if (!std::strcmp(flag, "--clipferry-paste=terminal")) {
            pasteMode = sf::PasteMode::Terminal;
            hasPasteFlag = true;
            --argc;
        } else if (!std::strcmp(flag, "--clipferry-paste=ctrl-alt-v")) {
            pasteMode = sf::PasteMode::CtrlAltV;
            hasPasteFlag = true;
            --argc;
        } else if (!std::strcmp(flag, "--clipferry-paste=standard")) {
            pasteMode = sf::PasteMode::Standard;
            hasPasteFlag = true;
            --argc;
        }
    }
    const bool window = argc == 4 && !std::strcmp(argv[2], "--window");
    const bool sshVM = (argc == 3 || argc == 4) && !std::strcmp(argv[2], "--dynamic");
    const bool kvm = argc == 4 && !std::strcmp(argv[2], "--kvm");
    const bool fleetVM = argc == 5 && !std::strcmp(argv[4], "--dynamic");
    const bool watching = argc == 5 && !std::strcmp(argv[4], "--show");
    if (watching && (std::strcmp(argv[2], "--fleet") || std::strcmp(argv[3], "3") || hasPasteFlag)) return 2;
    const bool baton = argc == 5 && !std::strcmp(argv[4], "--baton");
    if (baton && (std::strcmp(argv[2], "--fleet") || !std::strcmp(argv[3], "0"))) return 2;
    const bool fleetWindow = watching || baton || (argc == 5 && !std::strcmp(argv[4], "--window"));
    const bool vm = sshVM || fleetVM || kvm;
    const bool fleetMode = (argc == 4 || fleetWindow || fleetVM) && !std::strcmp(argv[2], "--fleet");
    const bool fleetVideo = fleetMode && (fleetVM || fleetWindow);
    if ((lowBandwidth && !fleetVideo) || (textClarity && !fleetVideo && !sshVM)) return 2;
    if ((window || kvm || (sshVM && argc == 4) || fleetMode) &&
        std::strlen(argv[3]) == 1 && argv[3][0] >= '0' && argv[3][0] <= '3') {
        if (fleetMode) fleet = argv[3][0] - '0';
        else sshRoles = argv[3][0] - '0';
    } else if (argc != 2 && !(argc == 3 && sshVM)) {
        std::fputs("Usage: screenferry-view --probe-hevc | --probe-text-clarity | TITLE [--native-text | --kvm MASK | --window MASK | --dynamic [MASK] [--text-clarity] | --fleet MASK [--dynamic | --window | --show | --baton [--password-profile PROVIDER PROFILE]] [--low-bandwidth | --text-clarity]]\n", stderr);
        return 2;
    }
    if (provider && (!baton || !(*fleet & sf::input::keyboard))) return 2;
    std::signal(SIGPIPE, SIG_IGN);
    av_log_set_level(AV_LOG_QUIET);
    try {
        nonblockingInput();
        // Check the capability before SDL can reuse a stale descriptor for
        // its own display connection. Never write clipboard data to control.
        const int control = fleet ? -1 : inheritedSocket("SCREENFERRY_CONTROL_FD");
        // VM displays and Windows application windows with keyboard input may
        // inherit an explicit Clipferry channel; macOS windows never pass one.
        const bool canPaste = !watching && !kvm && (vm || window || fleetWindow);
        if (kvm && (sshRoles & sf::input::keyboard)) pasteMode = sf::PasteMode::Kvm;
        std::optional<int> paste;
        if (canPaste && (fleet.value_or(sshRoles) & sf::input::keyboard) &&
            ((vm && !fleet) || std::getenv("SCREENFERRY_PASTE_FD"))) {
            int fd = inheritedSocket("SCREENFERRY_PASTE_FD", false);
            int type;
            sockaddr_storage peer{};
            socklen_t size = sizeof type, length = sizeof peer;
            if (fd < 0 || fd == (fleet ? inheritedSocket("SCREENFERRY_CONTROL_FD", false) : control) ||
                getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &size) || type != SOCK_STREAM ||
                getpeername(fd, reinterpret_cast<sockaddr *>(&peer), &length) || peer.ss_family != AF_UNIX)
                fd = -1;
            paste = fd;
        }
        if (hasPasteFlag && (!canPaste || !(fleet.value_or(sshRoles) & sf::input::keyboard)))
            throw std::runtime_error("Clipboard paste shortcut requires keyboard permission on a Windows display or window");
        const bool desktop = fleetVM || sshVM;
        int actions = (baton || desktop) ? inheritedSocket("SCREENFERRY_ACTIONS_FD", false) : -1;
        if (actions >= 0) {
            sockaddr_storage peer{};
            socklen_t length = sizeof peer;
            if (actions == paste.value_or(-1) || actions == inheritedSocket("SCREENFERRY_CONTROL_FD", false) ||
                actions == inheritedSocket("SCREENFERRY_VIEWER_FD", false) ||
                getpeername(actions, reinterpret_cast<sockaddr *>(&peer), &length) || peer.ss_family != AF_UNIX)
                actions = -1;
        }
        int viewerFd = fleet && !fleetWindow ? inheritedSocket("SCREENFERRY_VIEWER_FD", false) : -1;
        if (viewerFd >= 0) {
            sockaddr_storage peer{};
            socklen_t length = sizeof peer;
            if (viewerFd == paste.value_or(-1) ||
                getpeername(viewerFd, reinterpret_cast<sockaddr *>(&peer), &length) || peer.ss_family != AF_UNIX)
                viewerFd = -1;
        }
        // SDL auto-inhibits org.freedesktop.ScreenSaver and Wayland idle
        // during video init, which cancels Omarchy's idle cycle (and with it
        // the lock that blanks the panel). Override any environment default
        // before SDL_Init so no transient inhibitor is ever registered.
        SDL_SetHintWithPriority(SDL_HINT_VIDEO_ALLOW_SCREENSAVER, "1", SDL_HINT_OVERRIDE);
        if (baton || desktop) SDL_SetHint(SDL_HINT_MOUSE_FOCUS_CLICKTHROUGH, "1");
        if (nativeText) {
            SDL_SetHint(SDL_HINT_IME_SHOW_UI, "1");
#if SDL_VERSION_ATLEAST(2,0,22)
            SDL_SetHint(SDL_HINT_IME_SUPPORT_EXTENDED_TEXT, "1");
#endif
        }
        check(SDL_Init(SDL_INIT_VIDEO) == 0);
        SDL_StopTextInput(); // Local IME is selected only for opted-in desktop input.
        SDL_EnableScreenSaver();
        view(argv[1], window || fleetWindow, vm, control, paste, fleet, sshRoles, pasteMode, viewerFd,
             lowBandwidth, textClarity, watching ? ControlMode::Show : baton ? ControlMode::Baton : ControlMode::Regular,
             nativeText, actions, desktop, provider, profile);
    } catch (const std::exception& error) {
        std::fprintf(stderr, "%s\n", error.what());
        SDL_Quit();
        return 1;
    }
    SDL_Quit();
    return 0;
}
