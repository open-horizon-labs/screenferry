"""One pinned PipeWire capture/encode child. stdout: boottime-us size LF + Annex B or JPEG.

Only raw frames may be coalesced. The endpoint requests a new IDR on stdin if
it has to discard an already encoded access unit. Never switch codecs on a lane.
"""
from contextlib import ExitStack
import ctypes as C
import os
import select
import sys
import time

import gi
gi.require_version('Gst', '1.0')
gi.require_version('GstApp', '1.0')
gi.require_version('GstVideo', '1.0')
from gi.repository import GLib, Gst, GstApp, GstVideo

from fleet_camera import MAX_AGE_NS, _restart


# Public FFmpeg structure prefixes. The FFmpeg libraries allocate and free the
# full objects. Use AVOptions, not the private layout of AVCodecContext.
_P, _I, _Q = C.c_void_p, C.c_int, C.c_int64


class _Packet(C.Structure):
    _fields_ = [('buf', _P), ('pts', _Q), ('dts', _Q), ('data', _P), ('size', _I)]


class _Parameters(C.Structure):
    _fields_ = [('type', _I), ('id', _I)]


class _Filter(C.Structure):
    _fields_ = [('av_class', _P), ('filter', _P), ('private', _P), ('input', C.POINTER(_Parameters))]


def _check(result):
    if result < 0:
        raise OSError(f'Camera codec error {result}')
    return result


class _FFmpeg:
    """Small libavcodec binding shared by software encoding and SPS cropping."""
    def __init__(self, stack):
        from ctypes.util import find_library
        lib = self.lib = C.CDLL(find_library('avcodec') or 'libavcodec.so')
        major = lib.avcodec_version() >> 16
        if not 59 <= major <= 63:
            raise OSError('Unsupported libavcodec ABI')
        for name in ('av_packet_alloc', 'av_bsf_get_by_name', 'avcodec_find_encoder_by_name',
                     'avcodec_alloc_context3', 'av_frame_alloc'):
            getattr(lib, name).restype = _P
        lib.avcodec_descriptor_get_by_name.restype = C.POINTER(_I)
        lib.av_log_set_level(16)  # AV_LOG_ERROR
        self.packet = C.cast(lib.av_packet_alloc(), C.POINTER(_Packet))
        if not self.packet:
            raise MemoryError
        stack.callback(lib.av_packet_free, C.byref(self.packet))

    def result(self):
        packet = self.packet.contents
        data = C.string_at(packet.data, packet.size)
        self.lib.av_packet_unref(self.packet)
        return data


class _Crop(_FFmpeg):
    """Crop macroblock padding with FFmpeg's H.264/HEVC metadata filter."""
    def __init__(self, stack, codec, right, bottom):
        super().__init__(stack)
        lib = self.lib
        desc = lib.avcodec_descriptor_get_by_name(codec.encode())
        bsf = _P(lib.av_bsf_get_by_name((codec + '_metadata').encode()))
        if not desc or not bsf:
            raise OSError('Missing camera conformance crop filter')
        self.ctx = C.POINTER(_Filter)()
        _check(lib.av_bsf_alloc(bsf, C.byref(self.ctx)))
        stack.callback(lib.av_bsf_free, C.byref(self.ctx))
        params = self.ctx.contents.input.contents
        params.type, params.id = 0, desc[0]  # AVMEDIA_TYPE_VIDEO
        for name, pixels in ((b'crop_right', right), (b'crop_bottom', bottom)):
            _check(lib.av_opt_set(self.ctx, name, str(pixels).encode(), 1))
        _check(lib.av_bsf_init(self.ctx))

    def apply(self, unit):
        _check(self.lib.av_new_packet(self.packet, len(unit)))
        C.memmove(self.packet.contents.data, unit, len(unit))
        _check(self.lib.av_bsf_send_packet(self.ctx, self.packet))
        _check(self.lib.av_bsf_receive_packet(self.ctx, self.packet))
        return self.result()


class Software(_FFmpeg):
    def __init__(self, stack, codec, width, height, fps, rate):
        super().__init__(stack)
        lib = self.lib
        self.name = 'libx264' if codec == 'h264' else 'libx265'
        encoder = _P(lib.avcodec_find_encoder_by_name(self.name.encode()))
        if not encoder:
            raise OSError('Missing ' + self.name)
        self.ctx = _P(lib.avcodec_alloc_context3(encoder))
        if not self.ctx:
            raise MemoryError
        stack.callback(lib.avcodec_free_context, C.byref(self.ctx))
        options = dict(video_size=f'{width}x{height}', pixel_format='yuv420p', time_base=f'1/{fps}',
                       preset='veryfast', tune='zerolatency', threads=2, g=999999, bf=0, crf=25,
                       maxrate=rate, bufsize=rate // 2)
        params = 'repeat-headers=1:scenecut=0:aud=1'
        if codec == 'hevc':
            params += ':pools=none:frame-threads=1:log-level=error'
        options[self.name[3:] + '-params'] = params
        options['forced-idr'] = 1
        for name, value in options.items():
            _check(lib.av_opt_set(self.ctx, name.encode(), str(value).encode(), 1))
        _check(lib.avcodec_open2(self.ctx, encoder, None))

        class Frame(C.Structure):
            _fields_ = [('data', _P * 8), ('stride', _I * 8), ('extended_data', _P),
                        ('width', _I), ('height', _I), ('nb_samples', _I), ('format', _I)]
            if lib.avutil_version() >> 16 < 60:
                _fields_.append(('key_frame', _I))  # removed in FFmpeg 8
            _fields_ += [('pict_type', _I), ('aspect', _I * 2), ('pts', _Q)]

        self.frame = C.cast(lib.av_frame_alloc(), C.POINTER(Frame))
        if not self.frame:
            raise MemoryError
        stack.callback(lib.av_frame_free, C.byref(self.frame))
        frame = self.frame.contents
        frame.width, frame.height, frame.format = width, height, 0  # AV_PIX_FMT_YUV420P
        frame.pts = 0
        self.layout = GstVideo.VideoInfo.new()
        self.layout.set_format(GstVideo.VideoFormat.I420, width, height)
        chroma = ((width + 1) // 2, (height + 1) // 2)
        self.plane_sizes = ((width, height), chroma, chroma)

    def encode(self, buffer, force):
        frame = self.frame.contents
        layout = GstVideo.buffer_get_video_meta(buffer)
        if layout is None:
            layout = self.layout
        elif (layout.format != GstVideo.VideoFormat.I420 or layout.n_planes != 3
              or (layout.width, layout.height) != (frame.width, frame.height)):
            raise ValueError('Unexpected I420 camera layout')

        # Caps describe the pixels, not the allocation. A pass-through
        # converter may leave the input's padded or nonstandard plane layout.
        raw = buffer.extract_dup(0, buffer.get_size())
        base = C.cast(raw, _P).value
        offsets, strides = layout.offset, layout.stride
        for i, (width, height) in enumerate(self.plane_sizes):
            offset, stride = offsets[i], strides[i]
            last = offset + (height - 1) * stride
            if abs(stride) < width or min(offset, last) < 0 or max(offset, last) + width > len(raw):
                raise ValueError('Invalid I420 camera plane')
            frame.data[i], frame.stride[i] = base + offset, stride
        # Keep the Python bytes alive through send_frame. This AVFrame is
        # not refcounted, so libav takes its own copy if it needs to keep it.
        frame.pict_type = 1 if force else 0
        _check(self.lib.avcodec_send_frame(self.ctx, self.frame))
        frame.pts += 1
        _check(self.lib.avcodec_receive_packet(self.ctx, self.packet))
        return self.result()


class Hardware:
    def __init__(self, stack, codec, width, height, fps, rate):
        fmt = 'h265' if codec == 'hevc' else 'h264'
        self.name = f'v4l2{fmt}enc'
        # AVE exposes NV12 planes rounded to 16 lines. At 640x360 Gst's
        # multi-plane copy can segfault. Pad before negotiation, never stretch.
        right, bottom = -width % 16, -height % 16
        self.crop = None
        padding = ''
        if right or bottom:
            self.crop = _Crop(stack, codec, right, bottom)
            padding = f'videobox right=-{right} bottom=-{bottom} ! '
        peak = min(4_000_000, int(rate * 1.5))
        controls = (f'controls,video_b_frames=0,video_gop_size={fps * 4},video_bitrate_mode=0,'
                    f'video_bitrate={rate},video_peak_bitrate={peak}')
        pipeline = Gst.parse_launch(
            f'appsrc name=input format=time is-live=true caps=video/x-raw,format=I420,'
            f'width={width},height={height},framerate={fps}/1 ! {padding}'
            f'videoconvert ! video/x-raw,format=NV12 ! {self.name} extra-controls="{controls}" ! '
            f'{fmt}parse config-interval=-1 ! video/x-{fmt},stream-format=byte-stream,alignment=au ! '
            'appsink name=out sync=false enable-last-sample=false')
        stack.callback(pipeline.set_state, Gst.State.NULL)
        self.src = pipeline.get_by_name('input')
        self.sink = pipeline.get_by_name('out')
        self.duration = Gst.SECOND // fps
        self.pts = 0
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise OSError('Cannot start ' + self.name)

    def encode(self, buffer, force):
        if force and self.pts:
            event = GstVideo.video_event_new_downstream_force_key_unit(
                Gst.CLOCK_TIME_NONE, Gst.CLOCK_TIME_NONE, Gst.CLOCK_TIME_NONE, True, 0)
            if not self.src.get_static_pad('src').push_event(event):
                raise OSError('Camera encoder refused a keyframe')
        frame = buffer.copy()
        frame.pts, frame.duration = self.pts, self.duration
        if self.src.push_buffer(frame) != Gst.FlowReturn.OK:
            raise OSError('Camera encoder input failed')
        sample = self.sink.try_pull_sample(MAX_AGE_NS)
        if not sample or sample.get_buffer().pts != self.pts:
            raise OSError('Camera encoder delayed or reordered a picture')
        self.pts += self.duration
        encoded = sample.get_buffer()
        unit = encoded.extract_dup(0, encoded.get_size())
        return self.crop.apply(unit) if self.crop else unit


def bitrate(width, height, fps, codec='h264'):
    """Bounded bitrate target per resolution/fps/codec, friendly to off-LAN uplinks."""
    base = 375_000
    floor = 700_000 if codec == 'hevc' else 750_000
    ceiling = 2_500_000 if codec == 'hevc' else 3_000_000
    return max(floor, min(ceiling, base * width * height * fps // (640 * 360 * 15)))


def adapt_bitrate(current, base, *, congested):
    """Step down quickly on remote upload congestion and recover gently when clear."""
    low = max(300_000, base * 45 // 100)
    if congested:
        return max(low, current * 70 // 100)
    return min(base, current + max(50_000, base // 10))


def _limit_capture_rate(pad, fps):
    period = Gst.SECOND // fps
    earliest = None

    def limit(_pad, info):
        nonlocal earliest
        stamp = info.get_buffer().pts
        if earliest is not None and stamp < earliest:
            return Gst.PadProbeReturn.DROP
        if earliest is None or stamp >= earliest + period:
            # Start fresh. An input gap doesn't earn a burst of future frames.
            earliest = stamp + period * 3 // 4
        else:
            # Allow early arrivals without accumulating drift or back-to-back
            # frames. Keep videorate's native rate negotiation separate.
            earliest = max(earliest + period, stamp + period // 2)
        return Gst.PadProbeReturn.OK

    pad.add_probe(Gst.PadProbeType.BUFFER, limit)


def _color_caps(width, height, native):
    # Pin the sensor before videoconvertscale. Otherwise PipeWire may choose
    # its first advertised mode (e.g. VGA) even for a native 720p camera.
    if native:
        w, h = native
        if w < width or h < height or w * height != width * h:
            raise ValueError('Invalid native camera dimensions')
        return f'video/x-raw,width={w},height={h}'
    # Some sources don't publish EnumFormat. Still exclude undersized modes;
    # the probe below verifies the actual negotiated aspect before encoding.
    return f'video/x-raw,width=[{width},2147483647],height=[{height},2147483647]'


def _capture(stack, name, width, height, fps, *, jpeg=False, gray_size=(), native=()):
    props = (f'props,node.name={name},node.autoconnect=false,node.dont-fallback=true,'
             'node.dont-reconnect=true,node.dont-move=true')
    # A USB webcam advertises a fixed frame size. Letterbox other aspect
    # ratios locally; never stretch the source or transcode on the appliance.
    encoder = 'jpegenc quality=80 ! ' if jpeg else ''
    transform = 'videoconvertscale'
    if gray_size:
        # Exact caps before conversion pin the sensor mode even on renegotiation.
        # No scaler: videobox can only add black borders at these dimensions.
        w, h = gray_size
        if jpeg or not (0 < w <= width and 0 < h <= height):
            raise ValueError('Invalid grayscale camera dimensions')
        source_caps = f'video/x-raw,format=GRAY8,width={w},height={h},pixel-aspect-ratio=1/1'
        transform = 'videoconvert ! video/x-raw,format=I420 ! videobox autocrop=true fill=black'
    elif jpeg:
        source_caps = 'video/x-raw,pixel-aspect-ratio=1/1'
    else:
        source_caps = _color_caps(width, height, native)
    pipeline = Gst.parse_launch(
        f'pipewiresrc name=camera autoconnect=false on-disconnect=error stream-properties="{props}" ! '
        f'{source_caps} ! videorate name=rate drop-only=true skip-to-first=true max-rate={fps} ! {transform} ! '
        f'video/x-raw,format=I420,width={width},height={height},pixel-aspect-ratio=1/1 ! '
        f'{encoder}appsink name=raw sync=false max-buffers=1 drop=true enable-last-sample=false')
    stack.callback(pipeline.set_state, Gst.State.NULL)
    start = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    bad_mode = ['ok'] if jpeg or gray_size else []

    def ingress(pad, info):
        # Verify the camera's actual negotiated native mode once: never upscale
        # a smaller source or stretch a mismatched aspect ratio to fit the host.
        if not bad_mode:
            caps = pad.get_current_caps()
            if caps and caps.get_size():
                struct = caps.get_structure(0)
                ok_w, src_w = struct.get_int('width')
                ok_h, src_h = struct.get_int('height')
                if ok_w and ok_h:
                    if src_w < width or src_h < height or src_w * height != src_h * width:
                        bad_mode.append(f'{src_w}x{src_h}')
                        return Gst.PadProbeReturn.DROP
                    bad_mode.append('ok')
        elif bad_mode[0] != 'ok':
            return Gst.PadProbeReturn.DROP
        # A source may stamp a nominal 30 Hz even across pauses. Use real
        # ingress time so videorate doesn't drop the first picture after one.
        buffer = info.get_buffer()
        if buffer.get_flags() & (Gst.BufferFlags.CORRUPTED | Gst.BufferFlags.GAP):
            return Gst.PadProbeReturn.DROP
        buffer.pts = buffer.dts = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - start
        return Gst.PadProbeReturn.OK

    pipeline.get_by_name('camera').get_static_pad('src').add_probe(Gst.PadProbeType.BUFFER, ingress)
    _limit_capture_rate(pipeline.get_by_name('rate').get_static_pad('src'), fps)
    sink = pipeline.get_by_name('raw')
    if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
        raise OSError('Cannot start PipeWire camera')
    bus = pipeline.get_bus()
    while not bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS):
        if bad_mode and bad_mode[0] != 'ok':
            raise ValueError(f'Camera resolution unsupported for host ({bad_mode[0]} vs {width}x{height})')
        sample = sink.try_pull_sample(Gst.SECOND // 10)
        if sample:
            if bad_mode and bad_mode[0] != 'ok':
                raise ValueError(f'Camera resolution unsupported for host ({bad_mode[0]} vs {width}x{height})')
            # drop-only preserves ingress PTS. A slow encoder can coalesce
            # raw pictures here without breaking the encoded reference chain.
            buffer = sample.get_buffer()
            yield (start + buffer.pts) // 1000, buffer
    raise BrokenPipeError('PipeWire camera disconnected')


def _fresh(stamp):
    return 0 <= time.clock_gettime_ns(time.CLOCK_BOOTTIME) - stamp * 1000 < MAX_AGE_NS


def run(name, codec, width, height, fps, *gray_size, native=()):
    Gst.init(None)
    if codec == 'mjpeg':
        with ExitStack() as stack:
            for stamp, buffer in _capture(stack, name, width, height, fps, jpeg=True, gray_size=gray_size):
                if not _fresh(stamp):
                    continue
                size = buffer.get_size()
                if size > 512 * 1024:
                    raise ValueError('USB camera frame exceeds negotiated size')
                sys.stdout.buffer.write(f'{stamp} {size}\n'.encode('ascii'))
                sys.stdout.buffer.write(buffer.extract_dup(0, size))
                sys.stdout.buffer.flush()
        return
    base_rate = bitrate(width, height, fps, codec)
    current_rate = base_rate
    clean_since = time.monotonic()
    use_software = False
    with ExitStack() as stack:
        resources = stack.enter_context(ExitStack())
        encoder = None
        force = True
        previous = -1
        for stamp, buffer in _capture(stack, name, width, height, fps, gray_size=gray_size, native=native):
            if stamp <= previous or not _fresh(stamp):
                continue
            now = time.monotonic()
            if select.select([0], [], [], 0)[0]:
                if not os.read(0, 4096):
                    return
                force = True
                clean_since = now
                lower = adapt_bitrate(current_rate, base_rate, congested=True)
                if lower < current_rate:
                    current_rate = lower
                    resources.close()
                    encoder = None
            elif current_rate < base_rate and now - clean_since >= 10.0:
                current_rate = adapt_bitrate(current_rate, base_rate, congested=False)
                clean_since = now
                resources.close()
                encoder = None
                force = True
            options = codec, width, height, fps, current_rate
            try:
                if encoder is None:
                    encoder = Software(resources, *options) if use_software else Hardware(resources, *options)
                unit = encoder.encode(buffer, force)
                if force and not _restart(unit, codec):
                    raise ValueError('Missing camera restart')
            except (OSError, ValueError, GLib.Error) as error:
                if isinstance(encoder, Software):
                    raise
                use_software = True
                resources.close()
                encoder = Software(resources, *options)
                print(f'Camera: {error}; using {encoder.name}', file=sys.stderr)
                force = True
                if not _fresh(stamp):
                    continue
                unit = encoder.encode(buffer, True)
                if not _restart(unit, codec):
                    raise ValueError('Missing software camera restart')
            if not _fresh(stamp):
                # The encoder may reference the discarded picture. Do not
                # publish any dependent picture before a fresh restart.
                force = True
                continue
            previous, force = stamp, False
            sys.stdout.buffer.write(f'{stamp} {len(unit)}\n'.encode('ascii'))
            sys.stdout.buffer.write(unit)
            sys.stdout.buffer.flush()


if __name__ == '__main__':
    if sys.argv[6:7] == ['--native']:
        run(sys.argv[1], sys.argv[2], *map(int, sys.argv[3:6]), native=tuple(map(int, sys.argv[7:])))
    else:
        run(sys.argv[1], sys.argv[2], *map(int, sys.argv[3:]))
