#pragma once
#include "pipeline.hpp"
#include "../aquamarine/protocol.hpp"

#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <poll.h>
#include <stdexcept>
#include <sys/socket.h>
#include <unistd.h>

namespace sf::aq {
// Only the broker and its dedicated reader inherit this endpoint. No Wayland
// connection, cursor capture session or screencopy request is needed here.
inline void receive(int socket, int width, int height, Consumer& consumer) {
    struct Descriptor {
        int fd = -1;
        ~Descriptor() { if (fd >= 0) close(fd); }
    } last;
    using namespace std::chrono;
    auto deadline = steady_clock::now() + seconds(3);
    bool changed = false;
    do {
        pollfd ready{socket, POLLIN, 0};
        int result = poll(&ready, 1, 50);
        if (result < 0 && errno == EINTR) continue;
        if (result < 0 || (ready.revents & (POLLHUP | POLLERR | POLLNVAL)))
            throw std::runtime_error("Aquamarine display disconnected");
        if (!result) {
            if (last.fd < 0 && steady_clock::now() > deadline)
                throw std::runtime_error("Aquamarine did not present a frame");
            continue;
        }
        Frame frame{};
        iovec payload{&frame, sizeof(frame)};
        alignas(cmsghdr) char rights[CMSG_SPACE(sizeof(int))]{};
        msghdr msg{};
        msg.msg_iov = &payload;
        msg.msg_iovlen = 1;
        msg.msg_control = rights;
        msg.msg_controllen = sizeof(rights);
        auto n = recvmsg(socket, &msg, MSG_CMSG_CLOEXEC);
        auto c = CMSG_FIRSTHDR(&msg);
        if (n != sizeof(frame) || msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC) || !c ||
            c->cmsg_type != SCM_RIGHTS || c->cmsg_level != SOL_SOCKET || c->cmsg_len != CMSG_LEN(sizeof(int)) ||
            int(frame.width) != width || int(frame.height) != height || frame.stride < frame.width * 4)
            throw std::runtime_error("Invalid Aquamarine display frame");
        if (last.fd >= 0) {
            close(last.fd);
            last.fd = -1;
            if (send(socket, &release, 1, MSG_NOSIGNAL) != 1)
                throw std::runtime_error("Aquamarine display release failed");
        }
        memcpy(&last.fd, CMSG_DATA(c), sizeof(int));
        if ((frame.mode_changed & 1) && !changed) std::fputs("SF-MODE\n", stderr);
        changed = frame.mode_changed & 1;
        uint64_t now = duration_cast<microseconds>(steady_clock::now().time_since_epoch()).count();
        consumer.frame({width, height, int(frame.stride), frame.format, nullptr, last.fd, frame.offset,
                        frame.modifier, now, uint32_t(now - frame.committed_us), uint16_t(frame.mode_changed >> 16)});
    } while (consumer.tick());
}
} // namespace sf::aq
