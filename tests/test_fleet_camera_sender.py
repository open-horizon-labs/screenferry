"""Synthetic GStreamer buffers and software encoding; no PipeWire or camera."""
from contextlib import ExitStack
from ctypes.util import find_library
import io
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    import gi
    for namespace in ('Gst', 'GstApp', 'GstVideo'):
        gi.require_version(namespace, '1.0')
except (ImportError, ValueError):
    gi = None

if gi is not None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
    import fleet_camera_sender as sender
    from gi.repository import Gst, GstVideo


WIDTH = HEIGHT = 16
FPS = 15


@unittest.skipUnless(gi is not None, 'requires GStreamer GI')
class CameraSenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Gst.init(None)

    def require_h264(self):
        if not find_library('avcodec'):
            self.skipTest('requires libavcodec')
        with ExitStack() as stack:
            try:
                sender.Software(stack, 'h264', WIDTH, HEIGHT, FPS, 750_000)
            except OSError as error:
                if str(error) != 'Missing libx264':
                    raise
                self.skipTest(str(error))

    def test_pipewire_cannot_fixate_vga_ahead_of_native_hd(self):
        offered = Gst.Caps.from_string(';'.join(
            f'video/x-raw,format=YUY2,width={w},height={h}'
            for w, h in ((640, 480), (1280, 720), (1920, 1080))))
        for native in ((), (1280, 720), (1920, 1080)):
            with self.subTest(native=native):
                caps = Gst.Caps.from_string(sender._color_caps(1280, 720, native))
                selected = offered.intersect(caps).fixate().get_structure(0)
                self.assertEqual((selected.get_value('width'), selected.get_value('height')),
                                 native or (1280, 720))
        for invalid in ((640, 360), (1280, 960)):
            with self.assertRaises(ValueError):
                sender._color_caps(1280, 720, invalid)

    def test_paused_source_cannot_spend_missed_rate_slots(self):
        if not Gst.ElementFactory.find('videorate'):
            self.skipTest('requires GStreamer videorate')
        pipeline = Gst.parse_launch(
            'appsrc name=source is-live=true format=time '
            'caps=video/x-raw,format=I420,width=16,height=16,framerate=30/1 ! '
            'videorate name=rate drop-only=true skip-to-first=true max-rate=15 ! '
            'appsink name=sink sync=false')
        self.addCleanup(pipeline.set_state, Gst.State.NULL)
        source, sink = pipeline.get_by_name('source'), pipeline.get_by_name('sink')
        sender._limit_capture_rate(pipeline.get_by_name('rate').get_static_pad('src'), FPS)
        pipeline.set_state(Gst.State.PLAYING)

        arrivals = [(start + i * Gst.SECOND // 30, 5 * group + i)
                    for group, start in enumerate((0, Gst.SECOND)) for i in range(5)]
        for stamp, marker in arrivals:
            frame = Gst.Buffer.new_wrapped(bytes([marker]) * (WIDTH * HEIGHT * 3 // 2))
            frame.pts, frame.duration = stamp, Gst.SECOND // 30
            self.assertEqual(source.push_buffer(frame), Gst.FlowReturn.OK)
        source.end_of_stream()

        received = []
        while sample := sink.try_pull_sample(Gst.SECOND):
            frame = sample.get_buffer()
            received.append((frame.pts, frame.extract_dup(0, 1)[0]))
        self.assertEqual(received, [arrivals[i] for i in (0, 2, 4, 5, 7, 9)])

    def test_software_encodes_actual_i420_offsets_and_strides(self):
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            self.skipTest('requires an ffmpeg decoder')
        self.require_h264()
        planes = (
            [bytes([64 if y < HEIGHT // 2 else 176]) * WIDTH for y in range(HEIGHT)],
            [bytes([96]) * (WIDTH // 2)] * (HEIGHT // 2),
            [bytes([160]) * (WIDTH // 2)] * (HEIGHT // 2),
        )

        def decoded(frame):
            with ExitStack() as stack:
                encoder = sender.Software(stack, 'h264', WIDTH, HEIGHT, FPS, 750_000)
                unit = encoder.encode(frame, True)
            return subprocess.run(
                [ffmpeg, '-v', 'error', '-f', 'h264', '-i', 'pipe:0', '-frames:v', '1',
                 '-pix_fmt', 'yuv420p', '-f', 'rawvideo', 'pipe:1'],
                input=unit, capture_output=True, check=True, timeout=4).stdout

        canonical = b''.join(row for plane in planes for row in plane)
        expected = decoded(Gst.Buffer.new_wrapped(canonical))
        self.assertEqual(len(expected), len(canonical))
        for offsets, strides, size in (
                ([0, 320, 256, 0], [16, 8, 8, 0], 384),
                ([32, 448, 576, 0], [24, 16, 16, 0], 704)):
            with self.subTest(offsets=offsets, strides=strides):
                storage = bytearray(b'\xff' * size)
                for offset, stride, plane in zip(offsets, strides, planes):
                    for y, row in enumerate(plane):
                        start = offset + y * stride
                        storage[start:start + len(row)] = row
                frame = Gst.Buffer.new_wrapped(bytes(storage))
                GstVideo.buffer_add_video_meta_full(
                    frame, GstVideo.VideoFrameFlags.NONE, GstVideo.VideoFormat.I420,
                    WIDTH, HEIGHT, 3, offsets, strides)
                self.assertEqual(decoded(frame), expected)

    def test_picture_expiring_during_encode_requires_fresh_restart(self):
        self.require_h264()
        output = io.BytesIO()
        now_ns = 0
        first = 1_000_000
        late = first + 66_667
        resumed = late + sender.MAX_AGE_NS // 1000 + 66_667

        def capture(*args, **kwargs):
            nonlocal now_ns
            for stamp, marker in zip((first, late, resumed), (64, 112, 160)):
                now_ns = stamp * 1000
                raw = bytes([marker]) * (WIDTH * HEIGHT) + b'\x80' * (WIDTH * HEIGHT // 2)
                yield stamp, Gst.Buffer.new_wrapped(raw)

        class TimedEncoder(sender.Software):
            def encode(self, frame, force):
                nonlocal now_ns
                unit = super().encode(frame, force)
                if now_ns == late * 1000:
                    now_ns += sender.MAX_AGE_NS
                return unit

        with (patch.object(sender, '_capture', capture),
              patch.object(sender, 'Hardware', TimedEncoder),
              patch.object(sender, 'time', SimpleNamespace(
                  CLOCK_BOOTTIME=0, clock_gettime_ns=lambda _: now_ns, monotonic=lambda: 0)),
              patch.object(sender, 'select', SimpleNamespace(select=lambda *_: ([], [], []))),
              patch.object(sender, 'sys', SimpleNamespace(stdout=SimpleNamespace(buffer=output)))):
            sender.run('synthetic', 'h264', WIDTH, HEIGHT, FPS)

        output.seek(0)
        for stamp in (first, resumed):
            actual, size = map(int, output.readline().split())
            self.assertEqual(actual, stamp)
            self.assertTrue(sender._restart(output.read(size), 'h264'))
        self.assertEqual(output.read(), b'')


if __name__ == '__main__':
    unittest.main()
