#pragma once
#include <charconv>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <fcntl.h>
#include <initializer_list>
#include <limits.h>
#include <sys/stat.h>
#include <unistd.h>

namespace sf {
// Diagnostics are armed locally, never over a display connection. One writer
// per process; the decode thread can read the immutable deadline after open.
class Timing {
    int dir = -1, fd = -1;
    int64_t deadline = 0, check = 0;
    unsigned remaining = 32768;

public:
    Timing() = default;
    Timing(const Timing&) = delete;
    Timing& operator=(const Timing&) = delete;
    ~Timing() {
        if (fd >= 0) close(fd);
        if (dir >= 0) close(dir);
    }

    static int64_t now() {
        using namespace std::chrono;
        return duration_cast<microseconds>(steady_clock::now().time_since_epoch()).count();
    }

    void open(const char *role) {
        const char *runtime = std::getenv("XDG_RUNTIME_DIR");
        if (!runtime || runtime[0] != '/') return;
        char path[PATH_MAX];
        const int n = std::snprintf(path, sizeof path, "%s/screenferry-timing", runtime);
        if (n < 0 || n >= int(sizeof path)) return;
        dir = ::open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
        struct stat info{};
        if (dir < 0 || fstat(dir, &info) || info.st_uid != geteuid() || (info.st_mode & 0077) ||
            fstatat(dir, "arm", &info, AT_SYMLINK_NOFOLLOW) || !S_ISREG(info.st_mode) || info.st_uid != geteuid()) return;
        const auto age = std::time(nullptr) - info.st_mtime;
        if (age < 0 || age >= 300) return;
        std::snprintf(path, sizeof path, "%s-%d.log", role, int(getpid()));
        fd = openat(dir, path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (fd >= 0) deadline = now() + (300 - age) * 1000000LL;
    }

    bool enabled() const { return deadline && now() < deadline; }

    void record(char event, std::initializer_list<int64_t> fields) {
        if (!remaining || !enabled()) return;
        const auto t = now();
        if (t >= check) {
            check = t + 1000000;
            if (faccessat(dir, "arm", F_OK, 0)) {
                remaining = 0;
                return;
            }
        }
        char line[192];
        char *p = line;
        *p++ = event;
        for (auto field : fields) {
            if (p + 1 >= line + sizeof line) return;
            *p++ = ' ';
            auto result = std::to_chars(p, line + sizeof line - 1, field);
            if (result.ec != std::errc{}) return;
            p = result.ptr;
        }
        *p++ = '\n';
        --remaining;
        if (write(fd, line, p - line) != p - line) remaining = 0;
    }
};
} // namespace sf
