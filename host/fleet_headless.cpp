// Aquamarine 0.16 normally gets its allocator from a DRM seat or a parent
// compositor. Its headless backend reports -1 for both FDs. Supply the same
// render-only GBM device for both queries; never open a primary device.
#include <aquamarine/backend/Headless.hpp>
#include <cstdio>
#include <cstdlib>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>

namespace {
int render = -1;

__attribute__((constructor)) void init() {
    // This library is for the compositor alone, not apps launched by it.
    unsetenv("LD_PRELOAD");
    render = open("/dev/dri/renderD128", O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    struct stat st{};
    if (render < 0 || fstat(render, &st) || !S_ISCHR(st.st_mode) ||
        major(st.st_rdev) != 226 || minor(st.st_rdev) != 128) {
        fputs("Screenferry: need access to DRM renderD128\n", stderr);
        _exit(1);
    }
}
}

int Aquamarine::CHeadlessBackend::drmFD() { return render; }
int Aquamarine::CHeadlessBackend::drmRenderNodeFD() { return render; }
