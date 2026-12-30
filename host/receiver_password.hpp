#pragma once

#include "receiver_input.hpp"
#include <fcntl.h>
#include <limits.h>
#include <spawn.h>
#include <sys/prctl.h>

namespace sf {

// A provider is a sibling executable, never a command from the remote window.
// Leave the secret in the socket until the requesting viewer can type it.
class PasswordRequest {
    const char *provider, *profile;
    int fd = -1;
    enum class Phase { Idle, Authorizing, Ready, Error } phase = Phase::Idle;
    std::chrono::nanoseconds deadline{};
    std::string prompt;

    bool launch() {
        char path[PATH_MAX];
        auto n = readlink("/proc/self/exe", path, sizeof path);
        if (n <= 0 || size_t(n) == sizeof path) return false;
        std::string program(path, n);
        program.resize(program.rfind('/') + 1);
        program += "screenferry-password-";
        program += provider;
        int pair[2];
        if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, pair)) return false;
        posix_spawn_file_actions_t actions;
        bool ok = false;
        if (!posix_spawn_file_actions_init(&actions)) {
            const char *args[]{program.c_str(), profile, nullptr};
            ok = !posix_spawn_file_actions_adddup2(&actions, pair[1], 3) &&
                 !posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDWR, 0) &&
                 !posix_spawn_file_actions_adddup2(&actions, 0, 1) &&
                 !posix_spawn_file_actions_adddup2(&actions, 0, 2) &&
                 !posix_spawn_file_actions_addclosefrom_np(&actions, 4) &&
                 !posix_spawn(nullptr, program.c_str(), &actions, nullptr, const_cast<char **>(args), environ);
            posix_spawn_file_actions_destroy(&actions);
        }
        close(pair[1]);
        if (ok) fd = pair[0];
        else close(pair[0]);
        return ok;
    }

    bool type(Input &input) {
        Clipboard::Text text(static_cast<char *>(malloc(257)), [](void *p) {
            explicit_bzero(p, 257);
            free(p);
        });
        if (!text) return false;
        char status;
        iovec parts[]{{&status, 1}, {text.get(), 256}};
        msghdr msg{};
        msg.msg_iov = parts;
        msg.msg_iovlen = 2;
        auto n = recvmsg(fd, &msg, MSG_DONTWAIT);
        if (n < 2 || msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC) || status != 'P' ||
            memchr(text.get(), 0, n - 1)) return false;
        text.get()[n - 1] = 0;
        return input.typePassword(std::move(text));
    }

public:
    PasswordRequest(const char *provider, const char *profile) : provider(provider), profile(profile) {}
    PasswordRequest(const PasswordRequest&) = delete;
    ~PasswordRequest() { cancel(); }
    static bool valid(std::string_view provider, std::string_view profile) {
        constexpr std::string_view slug = "abcdefghijklmnopqrstuvwxyz0123456789-";
        constexpr std::string_view alnum = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
        return !provider.empty() && provider.size() <= 32 && provider.front() != '-' &&
               provider.find_first_not_of(slug) == provider.npos && !profile.empty() && profile.size() <= 24 &&
               alnum.find(profile.front()) != alnum.npos &&
               std::all_of(profile.begin(), profile.end(), [&](char c) {
                   return alnum.find(c) != alnum.npos || c == ' ' || c == '.' || c == '_' || c == '-';
               });
    }
    bool pending() const { return fd >= 0; }
    bool readyToType() const { return phase == Phase::Ready; }
    bool failed() const { return phase == Phase::Error; }
    const char *message() const { return pending() || failed() ? prompt.c_str() : nullptr; }
    void cancel() {
        if (pending()) close(std::exchange(fd, -1));
        phase = Phase::Idle;
    }
    void fail(const char *reason) {
        cancel();
        phase = Phase::Error;
        prompt = reason;
    }
    void start() {
        if (prctl(PR_SET_DUMPABLE, 0) || !launch()) return fail("Password provider unavailable. Check the helper installation.");
        phase = Phase::Authorizing;
        deadline = Clipboard::bootTime() + std::chrono::seconds(60);
        prompt = std::string("Waiting for ") + provider + " approval to type " + profile + "…";
    }
    void poll(Input &input, bool focused, bool &typing) {
        const auto now = Clipboard::bootTime();
        if (now >= deadline) return fail("Password request expired. Request it again.");
        if (phase == Phase::Authorizing) {
            char status;
            const auto n = recv(fd, &status, 1, MSG_DONTWAIT | MSG_PEEK | MSG_TRUNC);
            if (n < 0 && (errno == EAGAIN || errno == EINTR)) return;
            if (n == 1 && status == 'C') return fail("Check the password provider’s local profile settings.");
            if (n == 1 && status == 'A') return fail("Provider access failed. Check the account name and approval.");
            if (n == 1 && status == 'L') return fail("Password lookup failed. Check the vault, item ID and password field.");
            if (n == 1 && status == 'U') return fail("Password must be 1–256 printable US ASCII characters.");
            if (n < 2 || n > 257 || status != 'P') return fail("Password provider returned no usable result.");
            // Give the provider dialog time to release focus (and the user time
            // to refocus the viewer), without leaving a password armed forever.
            phase = Phase::Ready;
            deadline = std::min(deadline, now + std::chrono::seconds(10));
        }
        if (!focused) {
            prompt = "Waiting for focus to return…";
            return;
        }
        const auto mods = SDL_GetModState();
        if (mods & (KMOD_SHIFT | KMOD_GUI | KMOD_CAPS | KMOD_MODE))
            return fail("Password canceled: check keys and Caps Lock.");
        if (!input.canTypeText() || (mods & (KMOD_CTRL | KMOD_ALT)) ||
            SDL_GetKeyboardState(nullptr)[SDL_SCANCODE_P] || SDL_GetMouseState(nullptr, nullptr)) {
            prompt = "Waiting for keyboard control and key release…";
            return;
        }
        typing = type(input);
        if (!typing) return fail("Password rejected. Check the target field and try again.");
        cancel();
    }
};

} // namespace sf
