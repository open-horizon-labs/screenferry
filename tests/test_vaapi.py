import io
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import broker
from delivery import Fanout, Viewer

NODE = '/dev/dri/renderD128'
IDR = b'\0\0\0\1\x67abc\0\0\1\x68dd\0\0\1\x65ef'
DELTA = b'\0\0\1\x41xx'


class SpatialEncoderTests(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(width=5120, height=1440, fps=60, mbps=12, resolution_percent=100, fleet=None)
        self.enterContext(patch.object(broker, '_render_nodes', return_value=[NODE]))

    def probe(self, fps, *, single=False, broken=None):
        output = bytearray()
        for i in range(13):
            left = IDR if i in (0, 6, 12) else DELTA
            right = b'' if single else left
            epoch = 1 if i < 6 else 2
            if i == 6:
                if broken == 'idr':
                    right = DELTA
                if broken == 'right':
                    right = b''
                if broken == 'epoch':
                    epoch = 1
            output.extend(struct.pack('>III', len(left), len(right), epoch) + left + right)
        return subprocess.CompletedProcess([], 0, output, f'VAAPI probe fps={fps}\n'.encode())

    def test_dual_atlas_requires_aligned_encoders_and_adapts_to_pair_throughput(self):
        for measured, rate in [(90, 60), (53, 45), (45, 30)]:
            with patch('subprocess.run', side_effect=[self.probe(measured)]):
                self.assertEqual(broker._spatial_vaapi(self.args), ((5120, 1440), rate, [NODE, NODE]))
        for result in [self.probe(28), self.probe(90, broken='idr'), self.probe(90, broken='epoch'),
                       self.probe(90, broken='right'), subprocess.TimeoutExpired([], 1)]:
            with patch('subprocess.run', side_effect=[result, self.probe(41, single=True)]):
                self.assertEqual(broker._spatial_vaapi(self.args), ((4096, 1152), 30, [NODE]))

    def test_scaled_atlas_uses_one_aligned_encoder_and_does_not_try_screencopy(self):
        self.args.resolution_percent = 75
        with patch('subprocess.run', side_effect=[self.probe(100, single=True)]):
            self.assertEqual(broker._spatial_vaapi(self.args), ((3840, 1080), 60, [NODE]))
        with patch('subprocess.run', side_effect=[self.probe(9, single=True)]), \
                self.assertRaisesRegex(RuntimeError, 'No native VAAPI'):
            broker._spatial_vaapi(self.args)

    def test_failed_probe_never_acquires_an_output_or_adopts_an_existing_one(self):
        argv = ['broker.py', 'SCREENFERRY-IPAD-12345678', '2240', '1260', '1.6', '12', 'hardware',
                '--extend', '--interactive', '--aquamarine', '--spatial']
        with patch.object(sys, 'argv', argv), patch.object(broker, 'encoders', return_value=[]), \
                patch('subprocess.run', side_effect=[subprocess.CompletedProcess([], 1, b'', b'GPU error')]), \
                patch.object(broker, 'configure', side_effect=AssertionError('display requested')), \
                self.assertRaisesRegex(RuntimeError, 'No native VAAPI'):
            broker.main()

    def test_probed_pair_keeps_the_plugin_fd_both_halves_and_the_layout_epoch(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        argv = ['broker.py', 'SCREENFERRY-IPAD-12345678', '5120', '1440', '1.6', '12', 'hardware',
                '--extend', '--interactive', '--aquamarine', '--spatial']
        display = self.enterContext(socket.socket())
        hub = Fanout(b'')
        hub.last_active = -float('inf')
        pictures = []
        hub.publish = lambda frame, sync: pictures.append((frame, sync))

        def configure(args, clean, size):
            self.assertEqual(size, broker.TILED_SIZE)
            args.display = display
            return (*size, *size)

        def launch(cmd, **kwargs):
            self.assertEqual(kwargs['pass_fds'], (display.fileno(),))
            self.assertEqual(cmd[1], str(display.fileno()))
            self.assertEqual(cmd[-3:], ['61', NODE, NODE])
            reader, writer = os.pipe()
            os.write(writer, struct.pack('>III', len(IDR), len(IDR), 4321) + IDR * 2)
            return SimpleNamespace(stdout=os.fdopen(reader, 'rb'), stdin=io.BytesIO(), stderr=io.BytesIO(),
                                   terminate=lambda: os.close(writer), wait=lambda timeout: 0)

        with (patch.object(sys, 'argv', argv), patch.object(broker, 'encoders', return_value=[]),
              patch.object(broker, 'configure', configure), patch.object(broker, 'Fanout', return_value=hub),
              patch.object(broker, 'find', return_value=None), patch('spatial_workspace.SessionHomes'),
              patch('spatial.WorkspaceService'), patch('subprocess.run', side_effect=[self.probe(90)]),
              patch('subprocess.Popen', launch)):
            broker.main()
        (packet, sync), = pictures
        size, stamp, left = struct.unpack_from('>IQI', packet)
        self.assertTrue(sync)
        self.assertEqual((size, stamp >> 48), (len(packet) - 12, 4321))
        self.assertEqual(packet[16:16 + left], packet[16 + left:])
        self.assertTrue(packet[16:16 + left].endswith(IDR))

    def test_revoked_fleet_lease_does_not_start_a_second_hardware_probe(self):
        self.args.fleet = SimpleNamespace(current=iter([True, False]).__next__)
        with patch('subprocess.run', side_effect=[self.probe(17)]), \
                self.assertRaisesRegex(RuntimeError, 'lease ended'):
            broker._spatial_vaapi(self.args)


class EncoderTests(unittest.TestCase):
    def test_only_accessible_drm_render_devices_are_probed(self):
        paths = [Path('/dev/dri/renderD' + str(i)) for i in range(128, 134)]
        devices = [(stat.S_IFCHR, 226, 128), (stat.S_IFREG, 226, 129), (stat.S_IFLNK, 226, 130),
                   (stat.S_IFCHR, 1, 131), (stat.S_IFCHR, 226, 0), (stat.S_IFCHR, 226, 133)]
        stats = [SimpleNamespace(st_mode=mode, st_rdev=os.makedev(major, minor))
                 for mode, major, minor in devices]
        with patch.object(Path, 'glob', return_value=paths), patch.object(Path, 'lstat', side_effect=stats), \
                patch.object(os, 'access', side_effect=lambda path, flags: path != paths[-1]):
            self.assertEqual(list(broker._render_nodes()), [NODE])

    def test_selects_first_joinable_hardware_stream_at_actual_dimensions(self):
        nodes = [NODE, '/dev/dri/renderD129', '/dev/dri/renderD130']
        def probe(cmd, **kwargs):
            device = cmd[cmd.index('-vaapi_device') + 1]
            self.assertIn('color=s=2240x1260:r=60', cmd)
            self.assertEqual(cmd[cmd.index('-bf') + 1], '0')
            self.assertIn('format=nv12,hwupload', cmd)
            self.assertIn('12000000', cmd)
            if device == nodes[0]:
                raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
            return subprocess.CompletedProcess(cmd, 0, DELTA if device == nodes[1] else IDR)

        with patch.object(broker, '_render_nodes', return_value=nodes), patch('subprocess.run', probe):
            self.assertEqual(broker._hardware_encoder(2240, 1260, 60, 12), ('h264_vaapi', nodes[2]))

    def test_v4l2_can_succeed_after_vaapi_rejection_but_failures_do_not_claim_hardware(self):
        def probe(cmd, **kwargs):
            if 'h264_v4l2m2m' in cmd:
                return subprocess.CompletedProcess(cmd, 0, IDR)
            return subprocess.CompletedProcess(cmd, 1, IDR)

        with patch.object(broker, '_render_nodes', return_value=[NODE]):
            with patch('subprocess.run', probe):
                self.assertEqual(broker._hardware_encoder(1280, 720, 30, 8), ('h264_v4l2m2m', None))
            for result in (FileNotFoundError(), subprocess.CompletedProcess([], 0, b''),
                           subprocess.CompletedProcess([], 0, b'\0\0\1\x65missing-params')):
                with patch('subprocess.run', side_effect=[result, result]):
                    self.assertFalse(broker.hardware_usable())

    def test_mirror_scales_before_upload_and_does_not_use_software_format_as_sink(self):
        args = SimpleNamespace(output='test', fps=30, mbps=12, extend=False)
        cmd = broker._recorder_command(args, (1920, 1080), (1024, 768), False, 0, 'h264_vaapi', NODE)
        filters = cmd[cmd.index('-F') + 1]
        self.assertLess(filters.index('select='), filters.index('scale=1024:768'))
        self.assertLess(filters.index('pad=1024:768'), filters.index('format=nv12,hwupload'))
        self.assertEqual(cmd[cmd.index('-x') + 1], 'vaapi')
        self.assertEqual(cmd[cmd.index('-b') + 1], '0')
        self.assertIn('async_depth=1', cmd)

    def test_no_probe_for_forced_software_and_no_retry_loop_after_recorder_failure(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        fleet = 'SCREENFERRY-ANDROID-0123456789abcdef'
        for output, requested, percent, probe, expected in [
            (fleet, 'software', 100, [], ['libx264']),
            (fleet, 'hardware', 100, [None], ['libx264']),
            (fleet, 'hardware', 75, [('h264_vaapi', NODE)], ['h264_vaapi', 'libx264']),
            (fleet, 'hardware', 100, [('h264_vaapi', NODE)], ['native', 'h264_vaapi', 'libx264']),
            ('SCREENFERRY-IPAD-12345678', 'hardware', 100, [('h264_vaapi', NODE)], ['h264_vaapi', 'libx264']),
        ]:
            with self.subTest(output=output, requested=requested, percent=percent):
                argv = ['broker.py', output, '1280', '720', '1.6', '10', requested,
                        '--extend', '--resolution-percent', str(percent)]
                codecs = []

                def failed(cmd, **kwargs):
                    if '-c' not in cmd:
                        codecs.append('native')
                        raise OSError('incompatible binary')
                    codecs.append(cmd[cmd.index('-c') + 1])
                    self.assertLessEqual(len(codecs), len(expected))
                    return SimpleNamespace(stdout=io.BytesIO(), terminate=lambda: None, wait=lambda timeout: 1)

                with (patch.object(sys, 'argv', argv), patch.object(broker, 'encoders', return_value=[]),
                      patch.object(broker, '_hardware_encoder', side_effect=probe),
                      patch.object(os, 'access', return_value=True),
                      patch.object(broker, 'configure', return_value=(1280, 720, 1280, 720)),
                      patch.object(broker, 'find', return_value=None), patch('subprocess.Popen', failed),
                      self.assertRaisesRegex(RuntimeError, 'AVI stream')):
                    broker.main()
                self.assertEqual(codecs, expected)

    def test_fleet_native_rate_control_and_stalled_resize_keep_flat_viewer_on_vaapi(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        output = 'SCREENFERRY-IPAD-0123456789abcdef'
        argv = ['broker.py', output, '1280', '720', '1.6', '10', 'hardware', '--extend', '--tablet-window']
        hub = Fanout(b'', 60, 10_000_000, Path(root))
        viewer = Viewer()
        hub.viewers[viewer] = False
        hub.measure(viewer, b'0123456789abcdef')
        launches = 0
        now = 0

        def launch(cmd, **kwargs):
            nonlocal launches
            launches += 1
            reader, writer = os.pipe()
            if launches <= 2:
                self.assertEqual(cmd[1:], [output, *(['1280', '720'] if launches == 1 else ['728', '1280']),
                                           '60', '10000000', '32', NODE])
                self.assertEqual(kwargs['stdin'], subprocess.PIPE)
                frame = IDR if launches == 1 else DELTA
                os.write(writer, struct.pack('>II', len(frame), 0) + frame)
            else:
                self.assertEqual(launches, 3)
                self.assertEqual(cmd[cmd.index('-c') + 1], 'h264_vaapi')
                self.assertEqual(cmd[cmd.index('-d') + 1], NODE)
                os.write(writer, b'movi00dc' + struct.pack('<I', len(IDR)) + IDR + b'\0' * (len(IDR) % 2))
            return SimpleNamespace(stdout=os.fdopen(reader, 'rb'), stdin=io.BytesIO() if launches <= 2 else None,
                                   stderr=io.BytesIO(), terminate=lambda: os.close(writer), wait=lambda timeout: 0)

        def service(listener):
            nonlocal now
            if launches == 2:
                self.assertEqual(now, 0, 'dependent picture cancelled keyframe deadline')
                with hub.lock:
                    self.assertTrue(hub.lock.wait_for(lambda: viewer.flow.drops, timeout=1))
                now = 4
            else:
                with hub.lock:
                    self.assertTrue(hub.lock.wait_for(lambda: not viewer.empty(), timeout=1))
                    packet = viewer.get_nowait()
                    self.assertEqual(struct.unpack_from('>I', packet)[0], len(packet) - 12)
                    self.assertTrue(packet[12:].startswith(b'\0\0\0\1\x67'))
                    if launches == 1:
                        viewer.flow.drops = 1
                        viewer.flow.sample(viewer.flow.start + 2, 0)
                        hub.set_rate()
                        self.assertEqual(hub.recorder.stdin.getvalue(), b'B 8000000\n')
                        viewer.window = (728, 1280)
                    else:
                        self.assertEqual(viewer.workspace_state, struct.pack('>IHHHH', 0, 728, 1280, 728, 1280))
                        self.assertFalse(broker.path_for(output).with_suffix('.software').exists())
                        hub.viewers.clear()
                        hub.last_active = -float('inf')
            raise socket.timeout

        clock = SimpleNamespace(monotonic=lambda: now, monotonic_ns=lambda: now * 1_000_000_000)
        with (patch.object(sys, 'argv', argv), patch.object(broker, 'Fanout', return_value=hub),
              patch.object(broker, 'time', clock), patch.object(os, 'access', return_value=True),
              patch.object(broker, 'configure', return_value=(1280, 720, 1280, 720)),
              patch.object(broker, 'find', return_value=None), patch.object(broker, 'set_mode'),
              patch.object(broker, 'encoders', return_value=[]),
              patch.object(broker, '_hardware_encoder', side_effect=[('h264_vaapi', NODE)]),
              patch.object(socket.socket, 'accept', service), patch('subprocess.Popen', launch)):
            broker.main()
        self.assertEqual(launches, 3)

    def test_silent_hardware_after_resize_recovers_same_viewer_with_software_idr(self):
        # Run the broker with its real AVI reader, viewer queue and resize loop.
        # The second recorder opens but emits only a dependent picture.
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        output = 'SCREENFERRY-IPAD-12345678'
        argv = ['broker.py', output, '1280', '720', '1.6', '10', 'hardware', '--extend', '--tablet-window']
        hub = Fanout(b'')
        viewer = Viewer()
        hub.viewers[viewer] = False
        codecs, requests = [], []
        now = 0

        def launch(cmd, **kwargs):
            codec = cmd[cmd.index('-c') + 1]
            codecs.append(codec)
            if len(codecs) <= 2:
                self.assertEqual(cmd[cmd.index('-d') + 1], NODE)
            else:
                self.assertNotIn('-d', cmd)
                self.assertNotIn('hwupload', cmd[cmd.index('-F') + 1])
                self.assertIn('tune=zerolatency', cmd)
            reader, writer = os.pipe()
            data = DELTA if len(codecs) == 2 else IDR
            os.write(writer, b'movi00dc' + struct.pack('<I', len(data)) + data + b'\0' * (len(data) % 2))
            return SimpleNamespace(stdout=os.fdopen(reader, 'rb'), stdin=None, terminate=lambda: os.close(writer),
                                   wait=lambda timeout: 0, send_signal=lambda sig: requests.append((codec, sig)))

        def service(listener):
            nonlocal now
            if len(codecs) == 2:
                self.assertEqual(now, 0, 'hardware startup timeout was ignored')
                now = 4
            else:
                with hub.lock:
                    self.assertTrue(hub.lock.wait_for(lambda: not viewer.empty(), timeout=1))
                    self.assertTrue(viewer.get_nowait().endswith(IDR))
                    hub.request_keyframe()
                    if len(codecs) == 1:
                        viewer.window = (720, 1280)
                    else:
                        self.assertEqual(viewer.workspace_state, struct.pack('>IHHHH', 0, 720, 1280, 720, 1280))
                        self.assertTrue(broker.path_for(output).with_suffix('.software').exists())
                        hub.viewers.clear()
                        hub.last_active = -float('inf')
            raise socket.timeout

        clock = SimpleNamespace(monotonic=lambda: now, monotonic_ns=lambda: now * 1_000_000_000)
        with patch.object(sys, 'argv', argv), patch.object(broker, 'Fanout', return_value=hub), \
                patch.object(broker, 'time', clock), \
                patch.object(broker, 'configure', return_value=(1280, 720, 1280, 720)), \
                patch.object(broker, 'find', return_value=None), patch.object(broker, 'set_mode'), \
                patch.object(broker, 'encoders', return_value=[]), \
                patch.object(broker, '_hardware_encoder', side_effect=[('h264_vaapi', NODE)]), \
                patch.object(socket.socket, 'accept', service), patch('subprocess.Popen', launch):
            broker.main()
        self.assertEqual(codecs, ['h264_vaapi', 'h264_vaapi', 'libx264'])
        self.assertEqual(requests, [('h264_vaapi', signal.SIGUSR1), ('libx264', signal.SIGUSR1)])
        self.assertFalse(broker.path_for(output).with_suffix('.software').exists())
