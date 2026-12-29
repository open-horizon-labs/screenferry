#pragma once

#include "receiver_texture.hpp"
#include <epoxy/gl.h>
#include <cstring>
#include <memory>
#include <syslog.h>

namespace sf {

// Run only on enlarged video. SDL converts its native YUV or BGRA texture
// into a reusable RGB target at 1:1, preserving its range, matrix and channel
// order without depending on how a particular backend binds the video planes.
class VideoUpscaler {
    std::unique_ptr<SDL_Texture, decltype(&SDL_DestroyTexture)> source{nullptr, SDL_DestroyTexture};
    int width = 0, height = 0;
    GLuint program = 0, vao = 0;
    bool disabled = false, active = false;

    static constexpr const char *vertex = R"glsl(
        out vec2 uv;
        void main() {
            // One oversized triangle. SDL target row zero is at texture v=0.
            vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
            gl_Position = vec4(2.0 * p - 1.0, 0.0, 1.0);
            uv = vec2(p.x, 1.0 - p.y);
        }
    )glsl";

    static constexpr const char *fragment = R"glsl(
        uniform sampler2D image;
        in vec2 uv;
        out vec4 color;

        vec3 tap(vec2 p, vec2 size) {
            return texture(image, clamp(p, vec2(0.5), size - 0.5) / size).rgb;
        }

        void main() {
            vec2 size = vec2(textureSize(image, 0));
            vec2 pos = uv * size - 0.5;
            vec2 f = fract(pos), t = 1.0 - f;
            vec2 p = floor(pos) + 0.5;

            // Separable Catmull-Rom. Combine the two positive inner weights
            // into one linear sample on each side of the 4x4 footprint.
            vec2 w0 = -0.5 * f * t * t;
            vec2 w3 = -0.5 * t * f * f;
            vec2 w12 = 1.0 - w0 - w3;
            vec2 ratio = f * (0.5 + f * (2.0 - 1.5 * f)) / w12;
            vec2 m = p + ratio;
            vec2 lo = p - 1.0, hi = p + 2.0;

            // Keep the four central texels separate for the anti-ringing
            // bounds. A flat side of a glyph must stay flat even when the
            // outer lobes reach across a high-contrast edge.
            vec3 a = tap(p, size), b = tap(p + vec2(1, 0), size);
            vec3 c = tap(p + vec2(0, 1), size), d = tap(p + 1.0, size);
            vec3 center = mix(mix(a, b, ratio.x), mix(c, d, ratio.x), ratio.y);
            vec3 top = w0.x * tap(lo, size) + w12.x * tap(vec2(m.x, lo.y), size)
                     + w3.x * tap(vec2(hi.x, lo.y), size);
            vec3 mid = w0.x * tap(vec2(lo.x, m.y), size) + w12.x * center
                     + w3.x * tap(vec2(hi.x, m.y), size);
            vec3 bot = w0.x * tap(vec2(lo.x, hi.y), size) + w12.x * tap(vec2(m.x, hi.y), size)
                     + w3.x * tap(hi, size);
            vec3 rgb = w0.y * top + w12.y * mid + w3.y * bot;
            color = vec4(clamp(rgb, min(min(a, b), min(c, d)), max(max(a, b), max(c, d))), 1.0);
        }
    )glsl";

    bool init(SDL_Renderer *renderer) {
        SDL_RendererInfo info{};
        if (SDL_GetRendererInfo(renderer, &info) < 0 ||
            (std::strcmp(info.name, "opengl") && std::strcmp(info.name, "opengles2")) ||
            !SDL_RenderTargetSupported(renderer) || !SDL_GL_GetCurrentContext() || epoxy_gl_version() < 30)
            return false;
        const char *version = epoxy_is_desktop_gl() ? "#version 130\n" : "#version 300 es\nprecision highp float;\n";
        program = glCreateProgram();
        auto attach = [&](GLenum type, const char *body) {
            const char *parts[] = {version, body};
            GLuint shader = glCreateShader(type);
            glShaderSource(shader, 2, parts, nullptr);
            glCompileShader(shader);
            glAttachShader(program, shader);
            glDeleteShader(shader);
        };
        attach(GL_VERTEX_SHADER, vertex);
        attach(GL_FRAGMENT_SHADER, fragment);
        glLinkProgram(program);
        GLint linked = 0;
        glGetProgramiv(program, GL_LINK_STATUS, &linked);
        if (!linked) {
            syslog(LOG_WARNING, "Screenferry app GPU upscale shader unavailable; using SDL scaling");
            return false;
        }
        glGenVertexArrays(1, &vao);
        return vao != 0;
    }

    bool render(SDL_Renderer *renderer, const VideoTexture &video, const SDL_Rect &dst, int drawableHeight) {
        if (!program && !init(renderer)) return false;
        if (!source || width != video.width() || height != video.height()) {
            width = video.width();
            height = video.height();
            source.reset(SDL_CreateTexture(renderer, SDL_PIXELFORMAT_RGBA32, SDL_TEXTUREACCESS_TARGET, width, height));
            if (!source || SDL_SetTextureScaleMode(source.get(), SDL_ScaleModeLinear) < 0) return false;
        }
        if (SDL_SetRenderTarget(renderer, source.get()) < 0) return false;
        int copied = SDL_RenderCopy(renderer, video.get(), nullptr, nullptr);
        check(SDL_SetRenderTarget(renderer, nullptr) == 0);
        if (copied < 0 || SDL_RenderFlush(renderer) < 0) return false;

        // SDL caches GL state across calls. Restore the actual state (even
        // the viewport can still be the target's) before it draws the strip.
        GLint viewport[4], oldProgram, oldVao, unit, binding;
        glGetIntegerv(GL_VIEWPORT, viewport);
        glGetIntegerv(GL_CURRENT_PROGRAM, &oldProgram);
        glGetIntegerv(GL_VERTEX_ARRAY_BINDING, &oldVao);
        glGetIntegerv(GL_ACTIVE_TEXTURE, &unit);
        glActiveTexture(GL_TEXTURE0);
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &binding);
        GLboolean blend = glIsEnabled(GL_BLEND), scissor = glIsEnabled(GL_SCISSOR_TEST);
        float u, v;
        bool bound = SDL_GL_BindTexture(source.get(), &u, &v) == 0;
        bool ok = bound && u == 1 && v == 1;
        if (ok) {
            glDisable(GL_BLEND);
            glDisable(GL_SCISSOR_TEST);
            glViewport(dst.x, drawableHeight - dst.y - dst.h, dst.w, dst.h);
            glUseProgram(program);
            glBindVertexArray(vao);
            glDrawArrays(GL_TRIANGLES, 0, 3);
            ok = glGetError() == GL_NO_ERROR;
            glBindVertexArray(oldVao);
            glUseProgram(oldProgram);
            glViewport(viewport[0], viewport[1], viewport[2], viewport[3]);
            if (blend) glEnable(GL_BLEND);
            if (scissor) glEnable(GL_SCISSOR_TEST);
        }
        if (bound) SDL_GL_UnbindTexture(source.get());
        glBindTexture(GL_TEXTURE_2D, binding);
        glActiveTexture(unit);
        return ok;
    }

public:
    ~VideoUpscaler() {
        if (vao) glDeleteVertexArrays(1, &vao);
        if (program) glDeleteProgram(program);
    }

    void reset() { source.reset(); }

    bool draw(SDL_Renderer *renderer, const VideoTexture &video, const SDL_Rect &dst, int drawableHeight) {
        if (disabled || dst.w <= video.width() || dst.h <= video.height()) return false;
        if (!render(renderer, video, dst, drawableHeight)) {
            disabled = true;
            reset();
            return false;
        }
        if (!active) {
            syslog(LOG_INFO, "Screenferry app GPU upscale: clamped Catmull-Rom (%s)",
                   epoxy_is_desktop_gl() ? "OpenGL" : "OpenGL ES");
            active = true;
        }
        return true;
    }
};

} // namespace sf
