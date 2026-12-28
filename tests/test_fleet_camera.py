"""No device, capture, codec or real media required."""
import io
import mmap
import os
import socket
import stat
import struct
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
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


class DemandTests(unittest.TestCase):
    def setUp(self):
        self.path = '/dev/video42'
        self.files = {'/proc/10/comm': 'qemu-system-x86\n', '/proc/11/comm': 'reader\n'}
        self.enterContext(patch.object(cam.os, 'getpid', return_value=1))
        self.enterContext(patch.object(cam.os, 'listdir', return_value=['1', '10', '11']))
        self.enterContext(patch.object(cam.os, 'readlink', return_value=self.path))
        scan = self.enterContext(patch.object(cam.os, 'scandir'))
        scan.return_value.__enter__.return_value = [SimpleNamespace(name='7', path='/proc/11/fd/7')]

        def read(path, **kwargs):
            if path not in self.files:
                raise PermissionError
            return io.StringIO(self.files[path])

        self.enterContext(patch.object(cam, 'open', read, create=True))

    def test_windows_requires_exact_qemu_mapping_even_with_other_readers(self):
        self.files['/proc/11/fdinfo/7'] = 'flags:\t0100000\n'
        for mapping in ('', 'rw-s 00:01 10 /dev/video420\n', 'rw-s 00:01 10 /dev/video42\n'):
            self.files['/proc/10/maps'] = mapping
            self.assertEqual(cam.loopback_demanded(self.path, windows=True), mapping.endswith('video42\n'))
        del self.files['/proc/10/maps']
        self.assertFalse(cam.loopback_demanded(self.path, windows=True))
        del self.files['/proc/10/comm']
        self.assertFalse(cam.loopback_demanded(self.path, windows=True))

    def test_linux_read_without_mmap_but_not_writer_or_path_only(self):
        self.assertFalse(cam.loopback_demanded(self.path))
        for flags, demanded in ((os.O_WRONLY, False), (os.O_PATH, False),
                                (os.O_RDONLY, True), (os.O_RDWR, True)):
            self.files['/proc/11/fdinfo/7'] = f'flags:\t{flags:o}\n'
            self.assertEqual(cam.loopback_demanded(self.path), demanded)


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
        self.assertEqual(self.os.write.call_args_list, [call(99, BLACK)])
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
            self.assertEqual(self.os.write.call_args_list,
                             [call(99, data) for data in (BLACK, blurred, BLACK, BLACK)])
            self.assertEqual(blur.close.call_count, 2)

    def test_old_deltas_do_not_blank_a_fresh_picture_or_delay_expiry(self):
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
            self.assertEqual(self.os.write.call_args_list, [call(99, BLACK), call(99, blurred)])
            clock.monotonic_ns.return_value += 67_000_000
            self.assertTrue(route.push(*SCOPE, 3, DELTA))
            self.assertEqual(self.decoder.decode.call_count, 4)

            def slow(frame):
                clock.monotonic_ns.return_value += cam.MAX_AGE_NS + 1
                return blurred
            blur.process.side_effect = slow
            self.assertFalse(route.push(*SCOPE, 4, DELTA))
            self.assertEqual(self.os.write.call_args_list,
                             [call(99, data) for data in (BLACK, blurred, blurred, BLACK)])
            self.assertTrue(route.disconnect(*SCOPE))

    def test_two_slot_reader_sees_one_picture_during_decoder_catch_up(self):
        # A reader scans luma then chroma from one mapped slot, not a copy.
        pictures = [bytes([tag, 64]) * 2 + bytes([tag, 192]) * 2 + bytes([tag, 255 - tag]) * 2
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
            clock.monotonic_ns.return_value = 140_000_000
            self.assertTrue(self.route.push(*SCOPE, 0, KEY, capture_ns=0))
            reading = slots[-1]
            top = reading[:4]
            for capture, arrival in ((67, 150), (133, 182), (200, 202)):
                clock.monotonic_ns.return_value = arrival * 1_000_000
                stamp = capture * 1_000_000
                self.assertFalse(self.route.push(*SCOPE, stamp, DELTA, capture_ns=stamp))
            self.assertEqual(slots[-1], pictures[0])
            luma = top + reading[4:8]
            self.assertEqual(self.route.visible_until_ns, 250_000_000)
            self.assertEqual(self.route.next_action_ns, 206_666_667)
            clock.monotonic_ns.return_value = 207_000_000
            self.assertTrue(self.route.expire_picture(*SCOPE))
            self.assertEqual(slots[-1], pictures[3])
            self.assertEqual(luma + reading[8:], pictures[0])
            self.assertEqual(self.decoder.decode.call_count, 4)
            self.assertEqual(self.os.write.call_count, 3)  # initial black, first, newest
            self.route.disconnect(*SCOPE)
            self.assertEqual(slots[-1], BLACK)

    def test_pending_filtered_delta_replaces_expiring_picture_without_black(self):
        first, newest = b'a' * 12, b'z' * 12
        with patch('fleet_blurcam.BlurCam') as factory, patch.object(cam, 'time') as clock:
            route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                    rdev=RDEV, width=4, height=2, blurcam='/pinned/blurcam-nv12.py')
            factory.return_value.process.side_effect = [first, newest]
            route.select(*SCOPE)
            clock.monotonic_ns.return_value = 230_000_000
            self.assertTrue(route.push(*SCOPE, 0, KEY, capture_ns=0))
            clock.monotonic_ns.return_value = 240_000_000
            self.assertFalse(route.push(*SCOPE, 1, DELTA, capture_ns=200_000_000))
            self.assertEqual(route.visible_until_ns, 250_000_000)
            self.assertEqual(route.next_action_ns, 250_000_000)
            self.assertFalse(route.expire_picture(*SCOPE))
            clock.monotonic_ns.return_value = 250_000_000
            self.assertTrue(route.expire_picture(*SCOPE))
            self.assertEqual(route.visible_until_ns, 450_000_000)
            clock.monotonic_ns.return_value = 449_999_999
            self.assertFalse(route.expire_picture(*SCOPE))
            self.assertEqual(self.os.write.call_args_list, [call(99, p) for p in (BLACK, first, newest)])
            clock.monotonic_ns.return_value += 1
            self.assertFalse(route.expire_picture(*SCOPE))
            self.assertIsNone(route.next_action_ns)
            route.disconnect(*SCOPE)
            self.assertEqual(self.os.write.call_args_list,
                             [call(99, p) for p in (BLACK, first, newest, BLACK)])

    def test_delayed_wake_discards_expired_pending_then_fresh_delta_recovers(self):
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 230_000_000
            self.assertTrue(self.route.push(*SCOPE, 0, KEY, capture_ns=0))
            clock.monotonic_ns.return_value = 240_000_000
            self.assertFalse(self.route.push(*SCOPE, 1, DELTA, capture_ns=67_000_000))
            clock.monotonic_ns.return_value = 317_000_000
            self.assertFalse(self.route.expire_picture(*SCOPE))
            self.assertIsNone(self.route.visible_until_ns)
            self.assertEqual(self.os.write.call_args_list, [call(99, p) for p in (BLACK, FRAME, BLACK)])
            self.assertTrue(self.route.push(*SCOPE, 2, DELTA))
            self.os.write.assert_called_with(99, FRAME)
            self.route.disconnect(*SCOPE)

    def test_expiry_during_write_blanks_immediately_without_renewing(self):
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 230_000_000

            def write(fd, frame):
                clock.monotonic_ns.return_value = 250_000_000
                return len(frame)

            self.os.write.side_effect = write
            self.assertFalse(self.route.push(*SCOPE, 0, KEY, capture_ns=0))
            self.assertIsNone(self.route.next_action_ns)
            self.assertEqual(self.os.write.call_args_list, [call(99, p) for p in (BLACK, FRAME, BLACK)])
            self.route.disconnect(*SCOPE)

    def test_old_wake_cannot_publish_across_a_generation_change(self):
        self.route.select(*SCOPE)
        self.decoder.decode.side_effect = [FRAME, b'x' * 12, b'y' * 12, b'z' * 12]
        with patch.object(cam, 'time') as clock:
            for scope in (SCOPE, NEXT):
                clock.monotonic_ns.return_value = scope[2] * 10_000_000
                self.assertTrue(self.route.push(*scope, 0, KEY))
                clock.monotonic_ns.return_value += 1
                self.assertFalse(self.route.push(*scope, 1, DELTA))
                if scope == SCOPE:
                    self.route.disconnect(*SCOPE)
                    self.route.select(*NEXT)
            clock.monotonic_ns.return_value = 90_000_000
            self.assertFalse(self.route.expire_picture(*SCOPE))
            self.os.write.assert_called_with(99, b'y' * 12)
            self.assertTrue(self.route.expire_picture(*NEXT))
            self.os.write.assert_called_with(99, b'z' * 12)
            self.route.disconnect(*NEXT)

    def test_pending_rechecks_consent_before_publication(self):
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 0
            self.assertTrue(self.route.push(*SCOPE, 0, KEY))
            clock.monotonic_ns.return_value = 10_000_000
            self.assertFalse(self.route.push(*SCOPE, 1, DELTA))
            self.allowed.return_value = False
            clock.monotonic_ns.return_value = 67_000_000
            with self.assertRaises(PermissionError):
                self.route.expire_picture(*SCOPE)
            self.assertFalse(self.route.disconnect(*SCOPE))
            self.assertEqual(self.os.write.call_args_list, [call(99, p) for p in (BLACK, FRAME, BLACK)])

    def test_standby_cancels_pending_and_inflight_then_waits_for_restart(self):
        self.route.select(*SCOPE)
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 0
            self.assertTrue(self.route.push(*SCOPE, 0, KEY))
            clock.monotonic_ns.return_value = 10_000_000
            self.assertFalse(self.route.push(*SCOPE, 1, DELTA))

            def pause_during_decode(payload):
                clock.monotonic_ns.return_value = 20_000_000
                # Demand loss must not wait for the decoder lock.
                worker.submit(self.route.blank, *SCOPE).result(timeout=1)
                return b'x' * 12

            self.decoder.decode.side_effect = pause_during_decode
            with ThreadPoolExecutor(max_workers=1) as worker:
                self.assertFalse(self.route.push(*SCOPE, 2, DELTA))
            self.decoder.decode.side_effect = None
            clock.monotonic_ns.return_value = 67_000_000
            self.assertFalse(self.route.expire_picture(*SCOPE))
            self.assertFalse(self.route.push(*SCOPE, 3, KEY, capture_ns=15_000_000))
            self.assertFalse(self.route.push(*SCOPE, 4, DELTA))
            self.assertEqual(self.os.write.call_args_list, [call(99, p) for p in (BLACK, FRAME, BLACK)])
            self.assertTrue(self.route.push(*SCOPE, 5, KEY))
            self.os.write.assert_called_with(99, FRAME)
            self.route.disconnect(*SCOPE)

    def test_loopback_gap_tracks_fps_but_pipewire_keeps_each_picture(self):
        with patch.object(cam, 'time') as clock:
            clock.monotonic_ns.return_value = 0
            route = cam.FleetCamera('workspace', authorize=self.allowed, acquire_fd=self.acquire,
                                    rdev=RDEV, width=4, height=2, fps=30)
            route.select(*SCOPE)

            def write(fd, frame):
                clock.monotonic_ns.return_value += 4_000_000
                return len(frame)

            self.os.write.side_effect = write
            self.assertTrue(route.push(*SCOPE, 0, KEY))
            clock.monotonic_ns.return_value = 15_000_000
            self.assertFalse(route.push(*SCOPE, 1, DELTA))
            clock.monotonic_ns.return_value = 34_000_000
            self.assertFalse(route.expire_picture(*SCOPE))
            clock.monotonic_ns.return_value = 38_000_000
            self.assertTrue(route.expire_picture(*SCOPE))
            route.disconnect(*SCOPE)
            clock.monotonic_ns.return_value = 17_000_000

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
