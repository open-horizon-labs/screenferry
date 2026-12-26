import os
from pathlib import Path
import runpy
import socket
import struct
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sender = runpy.run_path(str(ROOT / 'daylight-display'))
import ipad_input

DEVICE = '123456789abcdef0'
OUTPUT = 'SCREENFERRY-IPAD-' + DEVICE
SERIAL = 'ipad:wifi:' + DEVICE
FLEET = dict(SCREENFERRY_FLEET='1', SCREENFERRY_FLEET_DEVICE=DEVICE,
             SCREENFERRY_FLEET_GENERATION='37', SCREENFERRY_FLEET_INPUT='keyboard,trackpad')


def record(action, x=0, y=0, value=0):
    return struct.pack('>BHHh', action, x, y, value)


class InputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        cls.addClassCleanup(tmp.cleanup)
        out = Path(tmp.name)
        cls.relay = out / 'touch'
        proto = ROOT / 'host/wlr-virtual-pointer-unstable-v1.xml'
        for mode, ext in [('client-header', 'h'), ('private-code', 'c')]:
            subprocess.run(['wayland-scanner', mode, proto, out / ('virtual-pointer.' + ext)], check=True)
        subprocess.run(['cc', '-Wall', '-Werror', '-I', out, ROOT / 'host/touch.c', out / 'virtual-pointer.c',
                        '-lwayland-client', '-o', cls.relay], check=True)

    def test_releases_and_cross_output_isolation(self):
        binary = self.relay.parent / 'input-state'
        subprocess.run(['c++', '-std=c++17', '-Wall', '-Werror', '-I', ROOT / 'host',
                        ROOT / 'tests/ipad_input.cpp', '-o', binary], check=True)
        subprocess.run([binary], check=True, timeout=3)

    def test_only_bound_v6_ipad_extensions(self):
        channel = sender['input_channel']
        args = SimpleNamespace(mirror=None, apps=None, only_screen=False, aquamarine=False)
        with patch.dict(os.environ, **FLEET), patch.object(ipad_input, 'open_channel') as bind:
            for link, version, output in [(None, 6, OUTPUT), (SERIAL, 5, OUTPUT), (SERIAL, 9, OUTPUT),
                                          ('ipad:usb', 6, OUTPUT), (SERIAL, 6, OUTPUT + '-WINDOW')]:
                self.assertEqual(channel(link, version, output, args), (None, None))
            for field, value in [('mirror', 'eDP-1'), ('apps', ['x']), ('pick_apps', True),
                                 ('only_screen', True), ('aquamarine', True)]:
                with patch.object(args, field, value, create=True):
                    self.assertEqual(channel(SERIAL, 6, OUTPUT, args), (None, None))
            for field, value in [('FLEET', '0'), ('FLEET_GENERATION', '-2'), ('FLEET_DEVICE', 'a' * 16),
                                 ('FLEET_INPUT', ''), ('FLEET_INPUT', 'keyboard,usb')]:
                with patch.dict(os.environ, {'SCREENFERRY_' + field: value}):
                    self.assertEqual(channel(SERIAL, 6, OUTPUT, args), (None, None))
            bind.assert_not_called()
            bind.side_effect = RuntimeError('Plugin absent')
            self.assertEqual(channel(SERIAL, 6, OUTPUT, args), (None, None))

    def test_pinned_compositor_channel_and_peer_teardown(self):
        # Exercise the real handshake on a private Unix socket, not Hyprland.
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp, socket.socket(socket.AF_UNIX) as server:
            env = dict(XDG_RUNTIME_DIR=tmp, HYPRLAND_INSTANCE_SIGNATURE='test', WAYLAND_DISPLAY='wayland-8')
            instance = Path(tmp) / 'hypr/test'
            instance.mkdir(parents=True)
            lock = instance / 'hyprland.lock'
            lock.write_text(f'{os.getpid()}\nwayland-8\n')
            server.bind(str(instance / '.socket.sock'))
            server.listen(1)
            server.settimeout(2)
            other = 'SCREENFERRY-ANDROID-' + '0' * 16

            def bind():
                return ipad_input.open_channel(env, other, DEVICE, 17, ['mouse'])

            with ThreadPoolExecutor(1) as pool, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sink:
                future = pool.submit(bind)
                control, _ = server.accept()
                with control:
                    control.settimeout(2)
                    request = control.recv(256).decode().split()
                    self.assertEqual(request[:-1], ['/screenferry:input2', other, DEVICE, '17', '2'])
                    sink.connect(f'\0screenferry.input2.{os.getpid()}.{request[-1]}')
                    control.sendall(b'ok 0')
                sink.settimeout(1)
                with future.result() as writer:
                    writer.sendall(record(19, value=2))
                    writer.sendall(record(1, 123, 456))
                    self.assertEqual(sink.recv(64), record(19, value=2))
                    self.assertEqual(sink.recv(64), record(1, 123, 456))
                self.assertEqual(sink.recv(64), b'')
            lock.write_text(f'{os.getpid()+1}\nwayland-8\n')
            with self.assertRaisesRegex(RuntimeError, 'compositor changed'):
                bind()
            with self.assertRaises(ValueError):
                ipad_input.open_channel(env, 'eDP-1', DEVICE, 17, ['mouse'])

    def test_spatial_trackpad_requires_broker_epoch_and_pinned_compositor(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp, socket.socket(socket.AF_UNIX) as server:
            env = dict(XDG_RUNTIME_DIR=tmp, HYPRLAND_INSTANCE_SIGNATURE='test', WAYLAND_DISPLAY='wayland-8',
                       SCREENFERRY_FLEET_PID=str(os.getpid()))
            instance = Path(tmp) / 'hypr/test'
            instance.mkdir(parents=True)
            (instance / 'hyprland.lock').write_text(f'{os.getpid()}\nwayland-8\n')
            server.bind(str(instance / '.socket.sock'))
            server.listen(1)
            server.settimeout(2)
            app = 'SCREENFERRY-APP-' + DEVICE[-8:] + '-3'
            def bind(output=app, epoch=7, role='trackpad'):
                return ipad_input.open_channel(env, output, DEVICE, 37, [role], spatial_epoch=epoch)

            for bad in [(app, None), (app, 0), (app, 65536), (app, 1, 'keyboard'), (app, 1, 'mouse'),
                        (OUTPUT,), ('SCREENFERRY-APP-' + DEVICE[:8] + '-3',), (app + '00000',)]:
                with self.assertRaises(ValueError):
                    bind(*bad)
            with ThreadPoolExecutor(1) as pool, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sink:
                future = pool.submit(bind)
                control, _ = server.accept()
                with control:
                    control.settimeout(2)
                    request = control.recv(256).decode().split()
                    self.assertEqual(request[:5], ['/screenferry:input2', app, DEVICE, '37', '4'])
                    self.assertEqual(request[6:], ['7'])
                    sink.connect(f'\0screenferry.input2.{os.getpid()}.{request[5]}')
                    control.sendall(b'ok 0')
                sink.settimeout(1)
                with future.result() as writer:
                    writer.sendall(record(1, 90, 60))
                    self.assertEqual(sink.recv(7), record(1, 90, 60))
                self.assertEqual(sink.recv(7), b'')
            env['SCREENFERRY_FLEET_PID'] = str(os.getpid() + 1)
            with self.assertRaisesRegex(RuntimeError, 'compositor changed'):
                bind()

    def test_offer_at_packet_boundary_and_scoped_child_fd(self):
        serial = SERIAL
        args = SimpleNamespace(serial=serial, apps=None, mirror=None, only_screen=False,
                               aquamarine=False, adb_port='5037', encoder='software', resolution_percent=100)
        peer, ipad = socket.socketpair()
        src, capture = socket.socketpair()
        channel, sink = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        first = struct.pack('>IQ', 0, 0)
        second = struct.pack('>IQ', 0, 0)
        fd = channel.fileno()
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp, peer, ipad, src, capture, channel, sink, \
                patch.dict(os.environ, XDG_RUNTIME_DIR=tmp, HYPRLAND_INSTANCE_SIGNATURE='test', **FLEET), \
                patch.object(ipad_input, 'open_channel', return_value=channel), \
                patch.dict(sender['session'].__globals__, connect=lambda *_: (peer, 6, (1280, 720)),
                           subscribe=lambda *_: src, find=lambda _: None), \
                patch('subprocess.Popen') as touch, patch('threading.Thread'):
            capture.sendall(struct.pack('>HHff', 1280, 720, 1, 1) + first + second[:5])
            ipad.sendall(b'YR')
            def ready(*_):
                yield [src], [], []
                yield [peer], [], []
                capture.sendall(second[5:])
                yield [src], [], []
                capture.shutdown(socket.SHUT_WR)
                yield [src], [], []
            touch.return_value.poll.return_value = None
            with patch('select.select', side_effect=ready()):
                sender['session'](args)
            self.assertEqual(touch.call_args.kwargs['pass_fds'], (fd,))
            self.assertEqual(ipad.recv(128), b'DCS6' + struct.pack('>HHB',1280,720,100) +
                             first + second + struct.pack('>IQ',0,0x5346490205)
                             + struct.pack('>IQ',0,0x5346460100))
            self.assertEqual(sink.recv(7), b'')

    def test_fleet_dcs9_sender_relays_owner_state_and_app_input_without_vision_side_channels(self):
        guard, child = socket.socketpair()
        peer, headset = socket.socketpair()
        source, capture = socket.socketpair()
        args = SimpleNamespace(serial=SERIAL, apps=None, mirror=None, only_screen=False,
                               aquamarine=False, adb_port='5037', encoder='hardware', resolution_percent=100)
        env = FLEET | dict(SCREENFERRY_FLEET_SPATIAL=str(child.fileno()), SCREENFERRY_FLEET_PID=str(os.getpid()),
                           SCREENFERRY_FLEET_INPUT='trackpad', HYPRLAND_INSTANCE_SIGNATURE='test')
        with tempfile.TemporaryDirectory() as root, guard, child, peer, headset, source, capture, \
                patch.dict(os.environ, **env, XDG_RUNTIME_DIR=root, WAYLAND_DISPLAY='no-live-display'), \
                patch('vision.Vision', side_effect=AssertionError('clipboard/global pointer enabled')), \
                patch('only.follow_apps', side_effect=AssertionError('global monitor profile enabled')):
            (Path(root) / 'build').mkdir()
            (Path(root) / 'build/daylight-touch').symlink_to(self.relay)
            capture.settimeout(2)
            headset.settimeout(2)
            def subscribe(options, output, size, legacy):
                self.assertEqual(output, OUTPUT)
                self.assertTrue(options.spatial and options.aquamarine)
                options.capture = Mock(pid=os.getpid())
                return source

            with patch.dict(sender['session'].__globals__, ROOT=Path(root), connect=lambda *_: (peer, 9, (1280, 720)),
                            aquamarine_version=lambda: 2, subscribe=subscribe, find=lambda _: None), \
                    ThreadPoolExecutor(1) as pool:
                future = pool.submit(sender['session'], args)
                try:
                    capture.sendall(struct.pack('>HHff', 1280, 720, -1, -1))
                    self.assertEqual(sender['exact'](headset, 9), b'DCS9' + struct.pack('>HHB', 1280, 720, 100))
                    headset.sendall(b'Y')
                    self.assertEqual(sender['exact'](capture, 17), b'W' + DEVICE.encode())
                    payload = b'{"epoch":0,"desktop":[0,0,1280,720],"apps":[]}'
                    state = struct.pack('>IQ', len(payload), 5) + payload
                    capture.sendall(state)
                    self.assertEqual(sender['exact'](headset, len(state)), state)
                    request = b'{"op":"palette"}'
                    control = record(14, value=len(request)) + request
                    point = record(15, 5, 19, 7) + record(1, 23, 456)
                    feedback = record(12, 1, 2)
                    records = control + point + feedback
                    headset.sendall(b'R' + records)
                    self.assertEqual(sender['exact'](capture, len(records)), records)
                    headset.sendall(record(5))
                    headset.shutdown(socket.SHUT_WR)
                    future.result(timeout=2)
                finally:
                    capture.close()
                    headset.close()

    def relay_records(self, data, disconnected=False):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with a, b:
            if disconnected:
                b.close()
            result = subprocess.run([self.relay, 'out', '0.5', '1', 'reports', str(a.fileno())],
                                    env={**os.environ, 'WAYLAND_DISPLAY': 'no-live-display'}, pass_fds=(a.fileno(),),
                                    input=data, capture_output=True, timeout=3, check=True)
            a.close()
            if disconnected:
                return result.stdout
            b.settimeout(1)
            return result.stdout, list(iter(lambda: b.recv(64), b''))

    def test_view_only_never_needs_a_wayland_connection(self):
        ack = record(13, 10, 2573, 3000)
        data = record(1) + record(17, value=4) + ack + record(6, 11, 12, 13)
        result = subprocess.run([self.relay, 'out', '1', '1', 'reports-only'],
                                env={}, input=data, capture_output=True, timeout=3, check=True)
        self.assertEqual(result.stdout, b'feedback\n' + ack + b'metrics 11 12 13\n')

    def test_spatial_control_cannot_create_a_wayland_pointer_or_escape_framing(self):
        command = b'{"op":"palette"}'
        palette = record(14, value=len(command)) + command
        point = record(15, 1, 3, 7) + record(1, 40, 50)
        guard, child = socket.socketpair()
        with guard, child:
            fd = child.fileno()
            def emit(data):
                return subprocess.run([self.relay, OUTPUT, '1', '1', 'fleet-spatial', str(fd)],
                                      env={}, pass_fds=(fd,), input=data, capture_output=True,
                                      timeout=2, check=True).stdout
            self.assertEqual(emit(palette + point + record(5)),
                             f'workspace {len(palette)}\n'.encode() + palette + b'workspace 14\n'
                             + point + b'resolution 0\n')
            for bad in (record(1), record(5, value=50), record(7), record(11, value=7), record(15, value=8),
                        record(17, value=4), record(16, value=12), record(14, value=4097)):
                self.assertEqual(emit(bad + palette), b'')
            guard.close()
            self.assertEqual(emit(palette + point), b'')

    def test_scoped_pointer_keyboard_and_metrics(self):
        keys = [record(17, value=225), record(17, value=4), record(18, value=4), record(19)]
        data = [record(1, 0, 100), record(8, 32768, 123), record(9, 65535, 456),
                record(10, 32768, 100, -2), record(3, 32768, 100, 4), record(6, 11, 12, 13)]
        ping = record(12, 1, 2)
        stdout, packets = self.relay_records(b''.join(data + [ping] + keys))
        # Delivery timing reaches the host, never the private input channel.
        self.assertEqual(stdout, b'metrics 11 12 13\nfeedback\n' + ping)
        self.assertEqual(packets, [record(8, 32768, 123), record(9, 65534, 456),
                                   record(10, 32768, 100, -2), record(3, 32768, 100, 4)] + keys)

    def test_truncated_invalid_and_revoked_input_stop_without_fallback(self):
        down = record(17, value=224)
        for bad in [record(17, 1, 0, 5), record(18, value=-1), record(11), record(16), record(20)]:
            self.assertEqual(self.relay_records(down + bad + record(1, 32768)), (b'', [down]))
        self.assertEqual(self.relay_records(down + b'\x12\x00'), (b'', [down]))
        self.assertEqual(self.relay_records(down + record(6), disconnected=True), b'')
