#include "engine.hpp"

#include <cerrno>
#include <chrono>
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl31.h>
#include <GLES2/gl2ext.h>
#include <fcntl.h>
#include <gbm.h>
#include <stdexcept>
#include <string>
#include <system_error>
#include <unistd.h>
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/hwcontext.h>
#include <libavutil/opt.h>
}

namespace sf {
namespace {
void check(int rc, const char *what) {
    if (rc >= 0) return;
    char message[AV_ERROR_MAX_STRING_SIZE];
    av_strerror(rc, message, sizeof(message));
    throw std::runtime_error(std::string("VAAPI ") + what + ": " + message);
}

class Vaapi final : public Encoder {
    AVBufferRef *device = nullptr, *pool = nullptr;
    AVCodecContext *codec = nullptr;
    AVFrame *upload = nullptr, *surface = nullptr;
    AVPacket *packet = nullptr;
    AVBufferRef *pixels[2]{};
    int width, height, stride, fps;
    int64_t sequence = 0;
    bool require_idr = false;

public:
    ~Vaapi() override {
        av_packet_free(&packet);
        av_frame_free(&surface);
        av_frame_free(&upload);
        avcodec_free_context(&codec);
        av_buffer_unref(&pool);
        av_buffer_unref(&device);
        for (auto& buffer : pixels) av_buffer_unref(&buffer);
    }

    void configure(const char *path, int w, int h, int rate, int bps) {
        width = w;
        height = h;
        stride = (width + 63) & ~63;
        fps = rate;
        check(av_hwdevice_ctx_create(&device, AV_HWDEVICE_TYPE_VAAPI, path, nullptr, 0), "device");
        pool = av_hwframe_ctx_alloc(device);
        if (!pool) throw std::bad_alloc();
        auto *frames = reinterpret_cast<AVHWFramesContext*>(pool->data);
        frames->format = AV_PIX_FMT_VAAPI;
        frames->sw_format = AV_PIX_FMT_NV12;
        frames->width = width;
        frames->height = height;
        check(av_hwframe_ctx_init(pool), "surface pool");
        for (auto& buffer : pixels) {
            buffer = av_buffer_alloc(size_t(stride) * height * 3 / 2);
            if (!buffer) throw std::bad_alloc();
        }
        packet = av_packet_alloc();
        surface = av_frame_alloc();
        upload = av_frame_alloc();
        if (!surface || !packet || !upload) throw std::bad_alloc();
        upload->width = width;
        upload->height = height;
        upload->format = AV_PIX_FMT_NV12;
        upload->linesize[0] = upload->linesize[1] = stride;
        bitrate(bps);
    }

    void bitrate(int bps) override {
        // h264_vaapi sets its rate control at open, not per frame. The
        // recorder drains both tiles and forces an aligned IDR on change.
        avcodec_free_context(&codec);
        auto *encoder = avcodec_find_encoder_by_name("h264_vaapi");
        if (!encoder) throw std::runtime_error("h264_vaapi is unavailable");
        codec = avcodec_alloc_context3(encoder);
        if (!codec) throw std::bad_alloc();
        codec->width = width;
        codec->height = height;
        codec->pix_fmt = AV_PIX_FMT_VAAPI;
        codec->hw_frames_ctx = av_buffer_ref(pool);
        if (!codec->hw_frames_ctx) throw std::bad_alloc();
        codec->time_base = {1, fps};
        codec->framerate = {fps, 1};
        codec->bit_rate = bps;
        codec->max_b_frames = 0;
        codec->gop_size = 30;
        codec->color_range = AVCOL_RANGE_JPEG;
        codec->color_primaries = AVCOL_PRI_BT709;
        codec->color_trc = AVCOL_TRC_IEC61966_2_1;
        codec->colorspace = AVCOL_SPC_SMPTE170M;
        check(av_opt_set_int(codec->priv_data, "async_depth", 1, 0), "async depth");
        check(av_opt_set_int(codec->priv_data, "idr_interval", 0, 0), "IDR interval");
        check(avcodec_open2(codec, encoder, nullptr), "open H.264");
    }

    Target target(unsigned slot) const override {
        return {pixels[slot]->data, stride};
    }

    void submit(unsigned slot, uint64_t, bool idr) override {
        upload->data[0] = pixels[slot]->data;
        upload->data[1] = upload->data[0] + size_t(stride) * height;
        check(av_hwframe_get_buffer(pool, surface, 0), "allocate upload surface");
        check(av_hwframe_transfer_data(surface, upload, 0), "upload NV12");
        surface->pts = ++sequence;
        surface->pict_type = idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
        require_idr = idr;
        check(avcodec_send_frame(codec, surface), "submit picture");
        av_frame_unref(surface);
    }

    size_t receive(unsigned, uint64_t, bool& keyframe, iovec *parts) override {
        // EAGAIN here would require feeding another picture. An idle atlas
        // may never produce one, so reject that driver in the startup probe.
        check(avcodec_receive_packet(codec, packet), "receive low-delay picture");
        if (packet->pts != sequence || packet->size <= 0)
            throw std::runtime_error("VAAPI missing or reordered picture");
        keyframe = packet->flags & AV_PKT_FLAG_KEY;
        if (require_idr && !keyframe) throw std::runtime_error("VAAPI ignored keyframe request");
        parts[0] = {packet->data, size_t(packet->size)};
        return packet->size;
    }

    void release() override { av_packet_unref(packet); }
};
} // namespace

std::unique_ptr<Encoder> vaapi_encoder(const char *path, int width, int height, int fps, int bitrate) {
    auto engine = std::make_unique<Vaapi>();
    engine->configure(path, width, height, fps, bitrate);
    return engine;
}

// Use the converter's current GLES context to paint like the compositor.
// A render-only guest need not permit CPU mapping of a GPU allocation.
static void paint(const Image& src, bool invert) {
    auto bind = reinterpret_cast<PFNGLEGLIMAGETARGETRENDERBUFFERSTORAGEOESPROC>(
        eglGetProcAddress("glEGLImageTargetRenderbufferStorageOES"));
    EGLDisplay display = eglGetCurrentDisplay();
    const EGLAttrib attrs[]{
        EGL_WIDTH, src.width, EGL_HEIGHT, src.height, EGL_LINUX_DRM_FOURCC_EXT, src.fourcc,
        EGL_DMA_BUF_PLANE0_FD_EXT, src.fd, EGL_DMA_BUF_PLANE0_PITCH_EXT, src.stride,
        EGL_DMA_BUF_PLANE0_OFFSET_EXT, src.offset, EGL_NONE};
    auto image = eglCreateImage(display, EGL_NO_CONTEXT, EGL_LINUX_DMA_BUF_EXT, nullptr, attrs);
    if (!bind || !image) throw std::runtime_error("cannot import test atlas for rendering");
    GLuint rb, fb;
    glGenRenderbuffers(1, &rb);
    glBindRenderbuffer(GL_RENDERBUFFER, rb);
    bind(GL_RENDERBUFFER, image);
    eglDestroyImage(display, image);
    glGenFramebuffers(1, &fb);
    glBindFramebuffer(GL_DRAW_FRAMEBUFFER, fb);
    glFramebufferRenderbuffer(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, rb);
    if (glCheckFramebufferStatus(GL_DRAW_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE)
        throw std::runtime_error("cannot render to test atlas");
    glEnable(GL_SCISSOR_TEST);
    for (int side = 0; side < 2; ++side) {
        const float level = bool(side) != invert ? 0.875f : 0.125f;
        glScissor(side * src.width / 2, 0, src.width / 2, src.height);
        glClearColor(level, level, level, 1);
        glClear(GL_COLOR_BUFFER_BIT);
    }
    glDisable(GL_SCISSOR_TEST);
    glFinish();
    glDeleteFramebuffers(1, &fb);
    glDeleteRenderbuffers(1, &rb);
    if (glGetError() != GL_NO_ERROR) throw std::runtime_error("cannot paint test atlas");
}

unsigned probe_atlas(const char *path, int width, int height, Consumer& consumer) {
    struct Fd {
        int fd = -1;
        ~Fd() { if (fd != -1) close(fd); }
    } render{open(path, O_RDWR | O_CLOEXEC | O_NOFOLLOW)};
    if (render.fd < 0) throw std::system_error(errno, std::generic_category(), path);
    std::unique_ptr<gbm_device, decltype(&gbm_device_destroy)> gbm(gbm_create_device(render.fd), gbm_device_destroy);
    if (!gbm) throw std::runtime_error("GBM render device unavailable");
    Fd buffers[2];
    Image images[2]{};
    for (int i = 0; i < 2; ++i) {
        std::unique_ptr<gbm_bo, decltype(&gbm_bo_destroy)> bo(gbm_bo_create(gbm.get(), width, height,
            GBM_FORMAT_XRGB8888, GBM_BO_USE_RENDERING | GBM_BO_USE_LINEAR), gbm_bo_destroy);
        if (!bo) throw std::runtime_error("cannot allocate test atlas");
        buffers[i].fd = gbm_bo_get_fd(bo.get());
        if (buffers[i].fd < 0) throw std::runtime_error("cannot export test atlas");
        images[i] = {width, height, int(gbm_bo_get_stride(bo.get())), gbm_bo_get_format(bo.get()),
                     nullptr, buffers[i].fd, gbm_bo_get_offset(bo.get(), 0), gbm_bo_get_modifier(bo.get())};
        paint(images[i], i != 0);
    }
    using namespace std::chrono;
    steady_clock::time_point warm;
    for (int i = 0; i < 12; ++i) {
        if (i == 2) warm = steady_clock::now();
        auto& image = images[i % 2];
        image.epoch = i < 6 ? 1 : 2;
        consumer.frame(image);
    }
    // At most one submission can still be pending. Count only the nine
    // complete pictures after warming up the driver and shader compiler.
    return 9000000 / (1 + duration_cast<microseconds>(steady_clock::now() - warm).count());
}
} // namespace sf
