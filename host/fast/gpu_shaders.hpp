#pragma once

namespace sf {
namespace {
// Source and destination address row 0 as the first DMA-BUF scanline. No
// normalized coordinates, framebuffer transform or YUV sampler is involved.
constexpr char compare_blocks[] = R"glsl(#version 310 es
layout(local_size_x=8, local_size_y=8) in;
layout(binding=0) uniform highp sampler2D source;
layout(std430, binding=0) buffer Changes { uint area[2]; };
layout(std430, binding=1) buffer History { uvec4 previous[]; };
layout(location=0) uniform int width;
layout(location=1) uniform bool first;
shared uint changed;

uint pixel(ivec2 p) {
    return packUnorm4x8(vec4(texelFetch(source, p, 0).rgb, 0.0));
}

void main() {
    // One workgroup per 16x16 block, one lane per 2x2 quad. Keep the
    // original RGB, not a checksum or the (possibly sharpened) NV12 result.
    int tile = int(gl_WorkGroupID.z);
    ivec2 size = textureSize(source, 0);
    ivec2 p = ivec2(gl_GlobalInvocationID.xy) * 2;
    if (gl_LocalInvocationIndex == 0u) changed = 0u;
    barrier();
    if (p.x < width && p.y < size.y) {
        p.x += tile * width;
        int index = (p.y / 2) * (size.x / 2) + p.x / 2;
        uvec4 rgb = uvec4(pixel(p), pixel(p + ivec2(1,0)),
                          pixel(p + ivec2(0,1)), pixel(p + ivec2(1,1)));
        if (first || rgb != previous[index]) {
            previous[index] = rgb;
            atomicOr(changed, 1u);
        }
    }
    barrier();
    if (gl_LocalInvocationIndex == 0u && changed != 0u) {
        ivec2 extent = min(ivec2(16), ivec2(width, size.y) - ivec2(gl_WorkGroupID.xy) * 16);
        atomicAdd(area[tile], uint(extent.x * extent.y));
    }
}
)glsl";

constexpr char fullscreen[] = R"glsl(#version 310 es
void main() {
    vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
    gl_Position = vec4(p*2.0-1.0, 0.0, 1.0);
}
)glsl";

// Each ABGR8888 framebuffer texel writes four bytes in R,G,B,A memory
// order. These are four successive Y bytes or two interleaved UV pairs.
constexpr char convert_nv12[] = R"glsl(#version 310 es
precision highp float;
precision highp int;
layout(binding=0) uniform highp sampler2D source;
layout(std430, binding=0) readonly buffer Changes { uint area[2]; };
layout(location=0) uniform int width;
layout(location=1) uniform int tile;
layout(location=2) uniform bool force;
layout(location=3) uniform bool sharpen;
layout(location=0) out vec4 bytes;

vec3 rgb(ivec2 p) {
    return texelFetch(source, clamp(p, ivec2(0), textureSize(source, 0)-1), 0).rgb;
}
mat4x3 row(ivec2 p) {
    return mat4x3(rgb(p), rgb(p+ivec2(1,0)), rgb(p+ivec2(2,0)), rgb(p+ivec2(3,0)));
}

const vec3 Y = vec3(0.299, 0.587, 0.114);
vec2 uv(vec3 c) {
    return vec2(128.0/255.0) + (c.br - dot(Y,c)) / vec2(1.772, 1.402);
}
void main() {
    if (!force && area[tile] == 0u) discard;
    int height = textureSize(source, 0).y;
    ivec2 p = ivec2(gl_FragCoord.xy);
    p.x = p.x * 4 + tile * width;
    if (p.y < height) {
        bytes = Y * row(p);
        if (sharpen) {
            vec4 left = vec4(dot(Y,rgb(p-ivec2(1,0))), bytes.xyz);
            vec4 right = vec4(bytes.yzw, dot(Y,rgb(p+ivec2(4,0))));
            bytes += (4.0*bytes - left - right - Y*row(p-ivec2(0,1)) - Y*row(p+ivec2(0,1))) * 0.125;
        }
    } else {
        p.y = (p.y-height)*2;
        mat4x3 sum = row(p) + row(p+ivec2(0,1));
        bytes = vec4(uv((sum[0]+sum[1])*0.25), uv((sum[2]+sum[3])*0.25));
    }
}
)glsl";
} // namespace
} // namespace sf
