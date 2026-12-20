#include "pipeline.hpp"
#include "gpu_shaders.hpp"

#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl31.h>
#include <GLES2/gl2ext.h>
#include <drm_fourcc.h>
#include <linux/dma-buf.h>
#include <sys/ioctl.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <stdexcept>
#include <string>

namespace sf {
namespace {
void check(const char *operation) {
    GLenum error = glGetError();
    if (error != GL_NO_ERROR)
        throw std::runtime_error(std::string(operation) + ": GL error " + std::to_string(error));
}

void attach(GLuint id, GLenum type, const char *source) {
    GLuint shader = glCreateShader(type);
    glShaderSource(shader, 1, &source, nullptr);
    glCompileShader(shader);
    GLint ok;
    glGetShaderiv(shader, GL_COMPILE_STATUS, &ok);
    char log[1024] = {};
    if (!ok) {
        glGetShaderInfoLog(shader, sizeof log, nullptr, log);
        throw std::runtime_error(std::string("GPU shader: ") + log);
    }
    glAttachShader(id, shader);
    glDeleteShader(shader);
}

void link(GLuint id) {
    GLint ok;
    glLinkProgram(id);
    glGetProgramiv(id, GL_LINK_STATUS, &ok);
    if (!ok) {
        char log[1024] = {};
        glGetProgramInfoLog(id, sizeof log, nullptr, log);
        throw std::runtime_error(std::string("GPU program: ") + log);
    }
}

void sync_write(int fd, uint64_t phase) {
    if (fd < 0) return;
    dma_buf_sync sync{DMA_BUF_SYNC_WRITE | phase};
    while (ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) < 0) {
        if (errno != EINTR && errno != EAGAIN)
            throw std::runtime_error(std::string("NV12 DMA-BUF sync: ") + strerror(errno));
    }
}

class Gpu final : public Converter {
    EGLDisplay display = EGL_NO_DISPLAY;
    EGLContext context = EGL_NO_CONTEXT;
    PFNGLEGLIMAGETARGETTEXTURE2DOESPROC bind_image = nullptr;
    GLuint compare, convert_pixels, source, counters, history, framebuffers[2], output[2];
    bool staging[2] = {};
    std::vector<uint8_t> scratch;
    int width = 0, height = 0, count = 0;

    EGLImage import(int fd, int w, int h, uint32_t format, int pitch, uint32_t offset, uint64_t mod) {
        EGLAttrib attrs[] = {
            EGL_WIDTH, w, EGL_HEIGHT, h, EGL_LINUX_DRM_FOURCC_EXT, format,
            EGL_DMA_BUF_PLANE0_FD_EXT, fd, EGL_DMA_BUF_PLANE0_PITCH_EXT, pitch,
            EGL_DMA_BUF_PLANE0_OFFSET_EXT, offset,
            mod == DRM_FORMAT_MOD_INVALID ? EGL_NONE : EGL_DMA_BUF_PLANE0_MODIFIER_LO_EXT,
            uint32_t(mod), EGL_DMA_BUF_PLANE0_MODIFIER_HI_EXT, uint32_t(mod >> 32), EGL_NONE
        };
        return eglCreateImage(display, EGL_NO_CONTEXT, EGL_LINUX_DMA_BUF_EXT, nullptr, attrs);
    }

    void bind_input(const Image &src) {
        auto image = import(src.fd, src.width, src.height, src.fourcc, src.stride, src.offset, src.modifier);
        if (!image) throw std::runtime_error("RGB DMA-BUF import failed: EGL error " + std::to_string(eglGetError()));
        glActiveTexture(GL_TEXTURE0);
        glBindTexture(GL_TEXTURE_2D, source);
        bind_image(GL_TEXTURE_2D, image);
        eglDestroyImage(display, image);
        check("binding DMA-BUF source");
    }

    int pitch() const { return (width + 3) & ~3; }

    // Asahi can render into a linear DMA-BUF. Do not bind it as a compute
    // storage image: Mesa may silently retile it into a private allocation.
    void bind_output(int i, const Target &dst) {
        glBindFramebuffer(GL_FRAMEBUFFER, framebuffers[i]);
        glActiveTexture(GL_TEXTURE1);
        glBindTexture(GL_TEXTURE_2D, output[i]);
        if (dst.fd >= 0 && width % 4 == 0) {
            auto image = import(dst.fd, width/4, height*3/2, DRM_FORMAT_ABGR8888, dst.stride, 0, DRM_FORMAT_MOD_LINEAR);
            if (image) {
                bind_image(GL_TEXTURE_2D, image);
                eglDestroyImage(display, image);
                staging[i] = false;
                if (glGetError() == GL_NO_ERROR && glCheckFramebufferStatus(GL_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE)
                    return;
            } else {
                eglGetError();
            }
        }
        if (!dst.pixels) throw std::runtime_error("no compatible NV12 target");
        if (!staging[i]) {
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA8, pitch()/4, height*3/2, 0, GL_RGBA, GL_UNSIGNED_BYTE, nullptr);
            if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE)
                throw std::runtime_error("no NV12 readback framebuffer");
            staging[i] = true;
        }
    }

    void readback(int tile, const Target &dst) {
        glBindFramebuffer(GL_READ_FRAMEBUFFER, framebuffers[tile]);
        const int rows = height*3/2;
        const bool packed = dst.stride % 4 == 0 && width == pitch();
        if (!packed) scratch.resize(size_t(pitch()) * rows);
        glPixelStorei(GL_PACK_ROW_LENGTH, packed ? dst.stride/4 : 0);
        sync_write(dst.fd, DMA_BUF_SYNC_START);
        glReadPixels(0, 0, pitch()/4, rows, GL_RGBA, GL_UNSIGNED_BYTE, packed ? dst.pixels : scratch.data());
        if (!packed) {
            for (int y = 0; y < rows; ++y)
                memcpy(dst.pixels + size_t(y)*dst.stride, scratch.data() + y*pitch(), width);
        }
        sync_write(dst.fd, DMA_BUF_SYNC_END);
        check("NV12 readback");
    }

public:
    // This recorder thread owns a private, surfaceless GL context. Destroying
    // it also releases all its programs and buffers, including on init failure.
    void init() {
        display = eglGetPlatformDisplay(EGL_PLATFORM_SURFACELESS_MESA, EGL_DEFAULT_DISPLAY, nullptr);
        if (!display || !eglInitialize(display, nullptr, nullptr))
            throw std::runtime_error("no surfaceless EGL display");
        const char *ext = eglQueryString(display, EGL_EXTENSIONS);
        if (!ext || !strstr(ext, "EGL_EXT_image_dma_buf_import"))
            throw std::runtime_error("EGL DMA-BUF import unavailable");
        if (!eglBindAPI(EGL_OPENGL_ES_API)) throw std::runtime_error("OpenGL ES unavailable");
        const EGLint attrs[] = {EGL_CONTEXT_MAJOR_VERSION, 3, EGL_CONTEXT_MINOR_VERSION, 1, EGL_NONE};
        context = eglCreateContext(display, EGL_NO_CONFIG_KHR, EGL_NO_CONTEXT, attrs);
        if (!context || !eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, context))
            throw std::runtime_error("cannot create surfaceless GLES 3.1 context");
        bind_image = reinterpret_cast<PFNGLEGLIMAGETARGETTEXTURE2DOESPROC>(
            eglGetProcAddress("glEGLImageTargetTexture2DOES"));
        if (!bind_image) throw std::runtime_error("GL_OES_EGL_image unavailable");
        compare = glCreateProgram();
        attach(compare, GL_COMPUTE_SHADER, compare_blocks);
        link(compare);
        convert_pixels = glCreateProgram();
        attach(convert_pixels, GL_VERTEX_SHADER, fullscreen);
        attach(convert_pixels, GL_FRAGMENT_SHADER, convert_nv12);
        link(convert_pixels);
        glDisable(GL_DITHER);
        glGenFramebuffers(2, framebuffers);
        glGenTextures(2, output);
        for (int i = 0; i < 2; ++i) {
            glBindFramebuffer(GL_FRAMEBUFFER, framebuffers[i]);
            glBindTexture(GL_TEXTURE_2D, output[i]);
            glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, output[i], 0);
        }
        glGenTextures(1, &source);
        glBindTexture(GL_TEXTURE_2D, source);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
        glGenBuffers(1, &counters);
        glGenBuffers(1, &history);
        check("initializing GPU conversion");
    }

    ~Gpu() override {
        if (context) {
            eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
            eglDestroyContext(display, context);
        }
        if (display) eglTerminate(display);
    }

    Changes convert(const Image &src, const std::vector<Target> &targets, unsigned force, bool sharpen) override {
        if (src.fd < 0 || (src.fourcc != DRM_FORMAT_XRGB8888 && src.fourcc != DRM_FORMAT_ARGB8888 &&
                           src.fourcc != DRM_FORMAT_XBGR8888 && src.fourcc != DRM_FORMAT_ABGR8888))
            throw std::runtime_error("GPU capture requires a 32-bit RGB DMA-BUF");
        const bool first = !count;
        if (first) {
            GLint limit, max_bytes;
            glGetIntegerv(GL_MAX_TEXTURE_SIZE, &limit);
            glGetIntegerv(GL_MAX_SHADER_STORAGE_BLOCK_SIZE, &max_bytes);
            if (sharpen || targets.empty() || targets.size() > 2 || src.width <= 0 || src.height <= 0 ||
                src.width % (2*targets.size()) || src.height % 2 || src.width > limit || src.height > limit*2/3 ||
                int64_t(src.width) * src.height * 4 > max_bytes)
                throw std::runtime_error("incompatible GPU capture dimensions");
            count = int(targets.size());
            width = src.width / count;
            height = src.height;
            glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 1, history);
            glBufferData(GL_SHADER_STORAGE_BUFFER, GLsizeiptr(src.width)*height*4, nullptr, GL_DYNAMIC_COPY);
        }
        if (src.width != width*count || src.height != height || int(targets.size()) != count || src.stride < src.width*4)
            throw std::runtime_error("inconsistent GPU capture layout");
        for (auto &t : targets)
            if (t.stride < width) throw std::runtime_error("invalid NV12 stride");
        bind_input(src);
        GLuint area[2] = {};
        glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 0, counters);
        glBufferData(GL_SHADER_STORAGE_BUFFER, sizeof area, area, GL_STREAM_READ);
        if (!sharpen) {
            glUseProgram(compare);
            glUniform1i(0, width);
            glUniform1i(1, first);
            glDispatchCompute((width+15)/16, (height+15)/16, count);
            glMemoryBarrier(GL_SHADER_STORAGE_BARRIER_BIT | GL_BUFFER_UPDATE_BARRIER_BIT);
            check("GPU damage detection");
        }
        // Have the GPU gate each tile on its own damage counter. The only
        // CPU synchronization is after all tiles have finished writing.
        glViewport(0, 0, pitch()/4, height*3/2);
        glUseProgram(convert_pixels);
        glUniform1i(0, width);
        // Independent windows share the damage clock. A cursor on one must
        // not turn off the text filter on all the others until the next idle.
        glUniform1i(3, sharpen || src.epoch != 0);
        for (int i = 0; i < count; ++i) {
            bool forced = force & (1u << i);
            if (sharpen && !forced) continue;
            bind_output(i, targets[i]);
            glUniform1i(1, i);
            glUniform1i(2, forced);
            glDrawArrays(GL_TRIANGLES, 0, 3);
            check("drawing NV12");
        }
        glFinish(); // The compositor and AVE may reuse their buffers immediately.
        check("RGB to NV12 conversion");
        if (!sharpen) {
            auto p = glMapBufferRange(GL_SHADER_STORAGE_BUFFER, 0, sizeof area, GL_MAP_READ_BIT);
            if (!p) throw std::runtime_error("GPU damage readback failed");
            memcpy(area, p, sizeof area);
            if (!glUnmapBuffer(GL_SHADER_STORAGE_BUFFER)) throw std::runtime_error("GPU damage invalidated");
        }
        unsigned mask = 0;
        for (int i = 0; i < count; ++i) {
            if (area[i]) mask |= 1u << i;
            if (staging[i] && ((mask | force) & (1u << i))) readback(i, targets[i]);
        }
        unsigned changed = uint64_t(area[0] + area[1]) * 1000 / (src.width * height);
        return {mask, mask ? std::max(1u, changed) : 0u, staging[0] || staging[1]};
    }
};
} // namespace

std::unique_ptr<Converter> gpu_converter() {
    auto gpu = std::make_unique<Gpu>();
    gpu->init();
    return gpu;
}
} // namespace sf
