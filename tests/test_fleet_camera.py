"""No device, capture, codec or real media required."""
import mmap
import os
import socket
import stat
import struct
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_camera as cam


SCOPE = ('workspace', 'phone', 1, 'camera')
NEXT = ('workspace', 'phone', 2, 'camera')
START = b'\x00\x00\x01'
DELTA = START + b'\x41\x80'
IDR = START + b'\x65\x80'
CONFIG = b'\0' + START + b'\x67\x42' + START + b'\x68\x80'
KEY = CONFIG + IDR
BLACK = b'\x10' * 8 + b'\x80' * 4
FRAME = bytes(range(12))
RDEV = os.makedev(81, 42)


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.decoder = self.enterContext(patch.object(cam, '_Decoder')).return_value
        self.decoder.decode.return_value = FRAME
        self.os = self.enterContext(patch.object(cam, 'os'))
        for name in ('major', 'O_NONBLOCK', 'O_ACCMODE', 'O_RDONLY'):
            setattr(self.os, name, getattr(os, name))
        self.os.fstat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=RDEV)
        self.os.write.return_value = 12
        self.driver = b'v4l2 loopback'
        self.features = 0x01000002
        self.adjust = {}
        ctl = self.enterContext(patch.object(cam, 'fcntl'))
        ctl.fcntl.return_value = os.O_WRONLY | os.O_NONBLOCK
        ctl.ioctl.side_effect = self.ioctl
        self.allowed = Mock(return_value=True)
        self.acquire = Mock(return_value=99)
        self.route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                     rdev=RDEV, width=4, height=2)

    def ioctl(self, fd, request, buf):
        self.assertEqual(fd, 99)
        if request == 0x80685600:
            struct.pack_into('=16s32s32sIII', buf, 0, self.driver, b'Flux Camera', b'',
                             0, 0x81000002, self.features)
        else:
            self.assertEqual(request, 0xC0D05605)
            self.assertEqual(struct.unpack_from('=II4sIII', buf, 8), (4, 2, b'NV12', 1, 4, 12))
            for offset, value in self.adjust.items():  # driver's negotiated v4l2_pix_format
                struct.pack_into('=I', buf, offset, value)

    def test_camera_not_implied_by_phone_duplex_or_extended_displays(self):
        for device, role in [('phone', 'mic'), ('phone', 'speaker'), ('ipad', 'display'),
                             ('android', 'display'), ('phone', 'usb')]:
            with self.assertRaises(PermissionError):
                self.route.select('workspace', device, 1, role)
        self.allowed.return_value = False
        with self.assertRaises(PermissionError):
            self.route.select(*SCOPE)
        self.acquire.assert_not_called()
        self.allowed.return_value = True
        self.route.select(*SCOPE)
        for scope in [('other', 'phone', 1, 'camera'), ('workspace', 'ipad', 1, 'camera'),
                      ('workspace', 'android', 1, 'camera'), NEXT, ('workspace', 'phone', True, 'camera'),
                      ('workspace', 'phone', 1, 'speaker')]:
            with self.assertRaises(PermissionError):
                self.route.push(*scope, 1, KEY)
        self.decoder.decode.assert_not_called()
        self.assertTrue(self.route.push(*SCOPE, 1, KEY))
        self.route.disconnect(*SCOPE)
        self.acquire.assert_called_once_with()
        self.assertEqual(self.os.write.call_args_list, [call(99, BLACK), call(99, FRAME), call(99, BLACK)])

    def test_revoke_and_resume_require_new_generation_and_self_contained_idr(self):
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 0
            self.assertTrue(self.route.push(*SCOPE, 0, KEY))
            clock.monotonic_ns.return_value = 67_000_000
            self.assertTrue(self.route.push(*SCOPE, 1, DELTA))
        self.assertTrue(self.route.disconnect(*SCOPE))
        self.decoder.close.assert_called_once()
        self.os.close.assert_called_once_with(99)
        with self.assertRaises(PermissionError):
            self.route.push(*SCOPE, 2, KEY)
        with self.assertRaises(PermissionError):
            self.route.select(*SCOPE)
        self.route.select(*NEXT)
        self.assertFalse(self.route.disconnect(*SCOPE))
        self.decoder.reset_mock()
        for ts, data in enumerate((DELTA, IDR, CONFIG + DELTA)):
            self.assertFalse(self.route.push(*NEXT, ts, data))
        self.decoder.decode.assert_not_called()
        self.assertTrue(self.route.push(*NEXT, 3, KEY))
        with self.assertRaises(ValueError):
            self.route.push(*NEXT, 3, DELTA)
        self.assertFalse(self.route.disconnect(*NEXT))

    def test_revocation_during_decode_prevents_publication(self):
        self.route.select(*SCOPE)
        self.allowed.side_effect = [True, False]
        with self.assertRaises(PermissionError):
            self.route.push(*SCOPE, 0, KEY)
        self.assertEqual(self.os.write.call_args_list, [call(99, BLACK)] * 2)
        self.decoder.close.assert_called_once()
        self.os.close.assert_called_once_with(99)

    def test_skip_request_alone_cannot_bypass_configured_host_blur(self):
        with patch('fleet_blurcam.BlurCam') as factory:
            route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                    rdev=RDEV, width=4, height=2, blurcam='/pinned/blurcam-nv12.py')
            factory.return_value.process.return_value = b'b' * 12
            route.select(*SCOPE, skip_blur=True)
            self.assertTrue(route.push(*SCOPE, 1, KEY))
            self.os.write.assert_called_with(99, b'b' * 12)
            route.disconnect(*SCOPE)

    def test_blur_only_publishes_filtered_frames_and_fails_closed(self):
        blurred = b'b' * 12
        with patch('fleet_blurcam.BlurCam') as factory:
            route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                    rdev=RDEV, width=4, height=2, blurcam='/pinned/blurcam-nv12.py')
            blur = factory.return_value
            blur.process.return_value = blurred
            route.select(*SCOPE)
            factory.assert_called_once_with('/pinned/blurcam-nv12.py', 4, 2)
            self.assertTrue(route.push(*SCOPE, 0, KEY))
            blur.process.assert_called_once_with(FRAME)
            blur.process.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                route.push(*SCOPE, 1, DELTA)
            self.assertFalse(route.disconnect(*SCOPE))
            blur.close.assert_called_once()
            self.decoder.close.assert_called_once()
            self.assertEqual(self.os.write.call_args_list,
                             [call(99, BLACK), call(99, blurred), call(99, BLACK)])

            route.select(*NEXT)
            def revoke(frame):
                self.allowed.return_value = False
                return blurred
            blur.process.side_effect = revoke
            with self.assertRaises(PermissionError):
                route.push(*NEXT, 0, KEY)
            self.assertEqual(self.os.write.call_args_list[-2:], [call(99, BLACK)] * 2)
            self.assertEqual(blur.close.call_count, 2)

    def test_late_camera_blanks_once_and_recovers_on_a_fresh_delta(self):
        blurred = b'b' * 12
        now = 1_000_000_000
        with patch('fleet_blurcam.BlurCam') as factory, patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = now
            route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                    rdev=RDEV, width=4, height=2, blurcam='/pinned/blurcam-nv12.py')
            blur = factory.return_value
            blur.process.return_value = blurred
            route.select(*SCOPE)
            self.assertTrue(route.push(*SCOPE, 0, KEY))
            for ts in (1, 2):
                self.assertFalse(route.push(*SCOPE, ts, DELTA, capture_ns=now - cam.MAX_AGE_NS - 1))
            blur.process.assert_called_once_with(FRAME)
            self.assertTrue(route.push(*SCOPE, 3, DELTA))
            self.assertEqual(self.decoder.decode.call_count, 4)

            def slow(frame):
                clock.monotonic_ns.return_value += cam.MAX_AGE_NS + 1
                return blurred
            blur.process.side_effect = slow
            self.assertFalse(route.push(*SCOPE, 4, DELTA))
            self.assertEqual(self.os.write.call_args_list,
                             [call(99, data) for data in (BLACK, blurred, BLACK, blurred, BLACK)])
            self.assertTrue(route.disconnect(*SCOPE))

    def test_two_slot_reader_sees_one_picture_during_decoder_catch_up(self):
        # Each luma row carries a frame tag and a different band level. The
        # reader holds a slot, not a copy, while two more pictures decode.
        pictures = [bytes([tag, 64]) * 2 + bytes([tag, 192]) * 2 + b'\x80' * 4
                    for tag in range(40, 44)]
        self.decoder.decode.side_effect = pictures
        slots = [bytearray(12), bytearray(12)]

        def write(fd, picture):
            slot = slots.pop(0)
            slot[:] = picture
            slots.append(slot)
            return len(picture)

        self.os.write.side_effect = write
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 200_000_000
            self.assertTrue(self.route.push(*SCOPE, 0, KEY, capture_ns=0))
            reading = slots[-1]
            top = reading[:4]
            results = []
            for capture, arrival in ((67, 210), (133, 230)):
                clock.monotonic_ns.return_value = arrival * 1_000_000
                stamp = capture * 1_000_000
                results.append(self.route.push(*SCOPE, stamp, DELTA, capture_ns=stamp))
            self.assertEqual(top + reading[4:], pictures[0])
            self.assertEqual(results, [False, False])
            self.assertEqual(self.route.visible_until_ns, 250_000_000)
            clock.monotonic_ns.return_value = 234_000_000
            self.assertTrue(self.route.push(*SCOPE, 200_000_000, DELTA, capture_ns=200_000_000))
            self.assertEqual(slots[-1], pictures[3])
            self.route.disconnect(*SCOPE)
            self.assertEqual(slots[-1], BLACK)

    def test_burst_does_not_extend_expiry_and_fresh_delta_recovers(self):
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 230_000_000
            self.assertTrue(self.route.push(*SCOPE, 0, KEY, capture_ns=0))
            clock.monotonic_ns.return_value = 240_000_000
            self.assertFalse(self.route.push(*SCOPE, 1, DELTA))
            clock.monotonic_ns.return_value = 250_000_000
            self.route.expire_picture(*SCOPE)
            self.assertIsNone(self.route.visible_until_ns)
            self.os.write.assert_called_with(99, BLACK)
            clock.monotonic_ns.return_value = 297_000_000
            self.assertTrue(self.route.push(*SCOPE, 2, DELTA))
            self.os.write.assert_called_with(99, FRAME)
            self.route.disconnect(*SCOPE)

    def test_loopback_gap_tracks_fps_but_pipewire_keeps_each_picture(self):
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 0
            route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                    rdev=RDEV, width=4, height=2, fps=30)
            route.select(*SCOPE)
            self.assertTrue(route.push(*SCOPE, 0, KEY))
            clock.monotonic_ns.return_value = 15_000_000
            self.assertFalse(route.push(*SCOPE, 1, DELTA))
            clock.monotonic_ns.return_value = 17_000_000
            self.assertTrue(route.push(*SCOPE, 2, DELTA))
            route.disconnect(*SCOPE)

            with patch('fleet_pipewire.VideoSource') as source, patch('fleet_blurcam.BlurCam') as blur:
                route = cam.FleetCamera('workspace', authorize=self.allowed, pipewire=True,
                                        width=4, height=2, fps=30, blurcam='/pinned/blurcam-nv12.py')
                blur.return_value.process.return_value = FRAME
                route.select(*SCOPE)
                self.assertTrue(route.push(*SCOPE, 0, KEY))
                self.assertTrue(route.push(*SCOPE, 1, DELTA))
                self.assertEqual(source.return_value.write.call_args_list,
                                 [call(FRAME, deadline_ns=267_000_000)] * 2)
                route.disconnect(*SCOPE)

    def test_worker_deadline_already_elapsed(self):
        with socket.socket() as sock, self.assertRaises(TimeoutError):
            cam._receive(sock, 1, time.monotonic() - 1)

    def test_deny_physical_wrong_pin_capture_only_and_format_substitution(self):
        for driver, pin, features, adjust in [(b'uvcvideo', RDEV, 0x01000002, {}),
                (b'v4l2loopback', RDEV + 1, 0x01000002, {}),
                (b'v4l2loopback', RDEV, 0x01000001, {}),
                (b'v4l2loopback', RDEV, 0x01000002, {24: 8})]:  # padded stride
            self.driver, self.features, self.adjust = driver, features, adjust
            self.os.fstat.return_value.st_rdev = pin
            with self.assertRaises(OSError):
                self.route.select(*SCOPE)
        self.os.write.assert_not_called()
        self.assertEqual(self.os.close.call_count, 4)
        self.assertEqual(self.decoder.close.call_count, 4)

    def test_page_rounded_sizeimage_accepted_without_relaxing_layout(self):
        for generation, self.adjust in enumerate(({}, {28: mmap.PAGESIZE})):
            scope = ('workspace', 'phone', generation, 'camera')
            self.route.select(*scope)
            self.assertEqual(self.os.write.call_args, call(99, b'\x10' * 8 + b'\x80' * 4))
            self.route.disconnect(*scope)
        self.os.write.reset_mock()
        # width, height, pixel format, stride, short and oversized sizeimage
        for generation, self.adjust in enumerate((
                {8: 8}, {12: 4}, {16: int.from_bytes(b'YUYV', sys.byteorder)}, {24: 8},
                {28: 11}, {28: 13}, {28: 2 * mmap.PAGESIZE}), start=2):
            with self.subTest(adjust=self.adjust), self.assertRaises(OSError):
                self.route.select('workspace', 'phone', generation, 'camera')
        self.os.write.assert_not_called()

    def test_invalid_input_revokes_before_decode(self):
        for i, payload in enumerate((b'', b'avcc', START, CONFIG, KEY + DELTA, KEY + IDR,
                                     START + b'\xe5\x80', (START + b'\x06\x80') * 256 + KEY,
                                     KEY + bytes(cam.MAX_AU))):
            scope = ('workspace', 'phone', i, 'camera')
            self.route.select(*scope)
            with self.assertRaises(ValueError):
                self.route.push(*scope, 0, payload)
            self.assertFalse(self.route.disconnect(*scope))
        self.decoder.decode.assert_not_called()

    def test_timeout_short_write_and_failed_blank_revoke(self):
        self.route.select(*SCOPE)
        self.decoder.decode.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.route.push(*SCOPE, 1, KEY)
        self.decoder.decode.side_effect = None
        self.route.select(*NEXT)
        self.os.write.side_effect = [4, BlockingIOError()]
        with self.assertRaises(BlockingIOError):
            self.route.push(*NEXT, 1, KEY)
        self.assertFalse(self.route.disconnect(*NEXT))
        self.assertEqual(self.os.close.call_count, 2)
        self.assertEqual(self.decoder.close.call_count, 2)


class DecoderTests(unittest.TestCase):
    def test_hevc_annex_b_restart_and_slice_boundaries(self):
        def nal(kind, data=b'\x80', temporal=1):
            return b'\0\0\1' + bytes((kind << 1, temporal)) + data
        config = b'\0' + nal(35) + nal(32) + nal(33) + nal(34) + nal(39)
        for kind in (19, 20, 21):
            frame = nal(kind) + nal(kind, b'\x40') + nal(40)
            self.assertTrue(cam._restart(config + frame, 'hevc'))
            self.assertFalse(cam._restart(nal(33) + nal(34) + frame, 'hevc'))
        for kind in (0, 1):
            self.assertFalse(cam._restart(config + nal(kind), 'hevc'))
        for bad in (nal(19, temporal=0), nal(64), nal(19, b''), nal(19) + nal(19), nal(20) + nal(32),
                    nal(2), nal(19, b'\x40'), nal(19) + nal(20, b'\x40')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cam._restart(config + bad, 'hevc')

    def test_hevc_decoder_opens_only_the_negotiated_codec(self):
        av = Mock()
        with patch.dict(sys.modules, {'av': av, 'resource': Mock()}):
            codec, packet = cam._open_decoder('hevc')
        av.CodecContext.create.assert_called_once_with('hevc', 'r')
        codec.open.assert_called_once_with()
        self.assertIs(packet, av.Packet)
        self.assertEqual(codec.thread_count, 1)

    def test_worker_packs_padded_planes_without_padding(self):
        class Plane(bytearray):
            line_size = 6

        av = Mock()
        codec = av.CodecContext.create.return_value
        frame = Mock(width=4, height=2, is_corrupt=False)
        frame.reformat.return_value.planes = (Plane(b'abcd!!efgh!!'), Plane(b'ijkl!!'))
        codec.decode.return_value = [frame]
        parent, child = socket.socketpair()
        with parent, child, patch.dict(sys.modules, {'av': av, 'resource': Mock()}), \
                patch.object(cam.socket, 'socket', return_value=child):
            parent.sendall(struct.pack('!I', len(KEY)) + KEY)
            parent.shutdown(socket.SHUT_WR)
            cam._worker(4, 2)
            self.assertEqual(cam._receive(parent, 13), b'Rabcdefghijkl')
            frame.reformat.assert_called_once_with(width=4, height=2, format='nv12')

        # Host worker rejects upscaled or mismatched-aspect frames from any client.
        for bad_w, bad_h in ((640, 360), (640, 480), (1920, 1440)):
            bad_frame = Mock(width=bad_w, height=bad_h, is_corrupt=False)
            codec = Mock(decode=Mock(return_value=[bad_frame]))
            a, b = socket.socketpair()
            a.sendall(struct.pack('!I', len(KEY)) + KEY)
            a.shutdown(socket.SHUT_WR)
            with patch('fleet_camera._open_decoder', return_value=(codec, lambda d: d)), \
                    patch('fleet_camera.socket.socket', return_value=b):
                with self.assertRaisesRegex(ValueError, 'invalid camera frame'):
                    cam._worker(1280, 720)
            a.close()
        # Larger matching-aspect frame (1920x1080 -> 32x18, 16:9) is accepted cleanly.
        class Plane32(bytearray):
            line_size = 32

        good_frame = Mock(width=1920, height=1080, is_corrupt=False)
        good_frame.reformat.return_value = Mock(planes=[Plane32(32 * 18), Plane32(32 * 9)])
        codec = Mock(decode=Mock(return_value=[good_frame]))
        a, b = socket.socketpair()
        with a, b, patch('fleet_camera._open_decoder', return_value=(codec, lambda d: d)), \
                patch('fleet_camera.socket.socket', return_value=b):
            a.sendall(struct.pack('!I', len(KEY)) + KEY)
            a.shutdown(socket.SHUT_WR)
            cam._worker(32, 18)
            self.assertEqual(cam._receive(a, 1), b'R')
            out = cam._receive(a, 32 * 18 * 3 // 2)
            self.assertEqual(len(out), 32 * 18 * 3 // 2)
            good_frame.reformat.assert_called_once_with(width=32, height=18, format='nv12')

    def test_decoder_start_failure_reaps_worker(self):
        with patch.object(cam.subprocess, 'Popen') as spawn:
            with self.assertRaises(EOFError):
                cam._Decoder(4, 2)
            spawn.return_value.kill.assert_called_once()
            spawn.return_value.wait.assert_called_once_with(timeout=1)

    def test_truncated_and_stalled_worker_never_return_partial_frame(self):
        reader, writer = socket.socketpair()
        with reader, writer:
            with self.assertRaises(TimeoutError):
                cam._receive(reader, 12, time.monotonic() + .01)
            writer.sendall(b'partial')
            writer.shutdown(socket.SHUT_WR)
            with self.assertRaises(EOFError):
                cam._receive(reader, 12, time.monotonic() + 1)


if __name__ == '__main__':
    unittest.main()
