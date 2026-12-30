"""Local-only Linux Receive tests. No login session, fleet nodes or personal input."""
from concurrent.futures import ThreadPoolExecutor
import io
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import clipferry_windows
import fleet_tailnet
import fleet_tether
import receiver

HOST = 'desk.example.ts.net'
PYTHON = '/usr/bin/python3'


def eventually(predicate, pump=lambda: None):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        pump()
        if value := predicate():
            return value
        time.sleep(.01)
    raise AssertionError('Private receiver did not reach expected state')


def private_desktop(case):
    root = Path(case.enterContext(tempfile.TemporaryDirectory()))
    env = dict(PATH='/usr/bin', HOME=str(root), LANG='C.UTF-8', XDG_RUNTIME_DIR=str(root),
               XDG_SESSION_TYPE='wayland', WLR_BACKENDS='headless', WLR_RENDERER='pixman',
               SDL_VIDEODRIVER='wayland', SDL_RENDER_DRIVER='software', GDK_BACKEND='wayland',
               GIO_USE_VFS='local', GSETTINGS_BACKEND='memory', NO_AT_BRIDGE='1',
               DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/none', DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={root}/none')
    sway = case.enterContext(subprocess.Popen(['sway', '-c', '/dev/null'], env=env, stderr=subprocess.DEVNULL))
    case.addCleanup(sway.terminate)
    env['WAYLAND_DISPLAY'] = eventually(lambda: next((p.name for p in root.glob('wayland-*') if p.is_socket()), None))
    env['SWAYSOCK'] = eventually(lambda: next((str(p) for p in root.glob('sway-ipc*') if p.is_socket()), None))
    return env


def video_frame(env, color, tag=12345, *, size='640x360', full_chroma=False, marker=False):
    source = 'color=' + color + ':s=' + size + (',format=yuv444p' if full_chroma else '')
    if marker:
        source += ',drawbox=y=ih*3/4:h=16:color=lime:t=fill'
    return _h264_frame(env, source, tag)


def _h264_frame(env, source, tag, *options):
    data = subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', source, '-frames:v', '1',
                                    '-c:v', 'libx264', '-tune', 'zerolatency', *options, '-f', 'h264', '-'],
                                   env=env, timeout=3)
    return struct.pack('>IQ', len(data), tag) + data


def baton_state(epoch, state):
    return struct.pack('>IQ', 0, 0x5346430300000000 | (epoch << 2) | state)


class FleetTests(unittest.TestCase):
    def test_app_gl_upscale_preserves_stem_contrast_and_alignment(self):
        env, *_ = self.visibility_desktop()
        if subprocess.call(['pkg-config', '--exists', 'epoxy']):
            self.skipTest('GPU upscaling requires libepoxy at build time')
        # Mesa's software GL runs the real SDL OpenGL renderer without a GPU.
        # Probe in a child so SDL cannot attach to the test runner's display.
        env.update(SDL_RENDER_DRIVER='opengl', LIBGL_ALWAYS_SOFTWARE='1')
        probe = subprocess.run([PYTHON, '-c', '''
import ctypes as c
sdl = c.CDLL('libSDL2-2.0.so.0')
window, renderer = c.c_void_p(), c.c_void_p()
if sdl.SDL_Init(0x20) or sdl.SDL_CreateWindowAndRenderer(16, 16, 8, c.byref(window), c.byref(renderer)):
    raise SystemExit(77)
info = c.create_string_buffer(256)  # SDL_RendererInfo starts with const char *name
if sdl.SDL_GetRendererInfo(renderer, info) or c.c_char_p.from_buffer(info).value != b'opengl':
    raise SystemExit(77)
sdl.SDL_GL_GetCurrentContext.restype = c.c_void_p
if not sdl.SDL_GL_GetCurrentContext() or c.CDLL('libepoxy.so.0').epoxy_gl_version() < 30:
    raise SystemExit(77)
sdl.SDL_Quit()
'''], env=env, timeout=4)
        if probe.returncode == 77:
            self.skipTest('No SDL OpenGL 3.0+ renderer on private Wayland display')
        probe.check_returncode()

        subprocess.run(['swaymsg', 'output * mode --custom 1280x764; default_border none'],
                       env=env, check=True, stdout=subprocess.DEVNULL, timeout=3)
        peer, *_ = self.controlled_window('--baton', 3, text=True, join=env)

        def scan(region):
            ppm = subprocess.check_output(['grim', '-g', region, '-t', 'ppm', '-'], env=env, timeout=3)
            return ppm.split(b'\n255\n', 1)[1][1::3]  # Green on a grayscale picture.

        # Leave 64px gutters beside a 1152x720 picture under the 44px strip.
        # The two 3px strokes have integer boundaries at every target scale.
        for fmt in ('yuv444p', 'yuv420p'):
            for percent, gray in ((75, 255), (50, 220), (100, 180)):
                with self.subTest(format=fmt, percent=percent):
                    w, h = 1152 * percent // 100, 720 * percent // 100
                    source = (f'color=0x{gray:02x}{gray:02x}{gray:02x}:s={w}x{h},format={fmt},'
                              'drawbox=x=iw/4:w=3:c=black:t=fill,drawbox=y=ih/4:h=3:c=black:t=fill')
                    peer.sendall(struct.pack('>IHHHH', 0, w, h, w, h) +
                                 _h264_frame(env, source, 12346 + percent, '-qp', '0'))
                    # A different background identifies each new presentation.
                    row = eventually(lambda: (r := scan('0,128 1280x1')) and abs(r[128] - gray) < 5 and r)
                    col = scan('128,0 1x764')
                    self.assertLess(max(row[63], row[1216], col[43]), gray / 2)
                    for sample in (row[64], row[1215], col[44], col[-1]):
                        self.assertAlmostEqual(sample, gray, delta=4)

                    for line, start in ((row, 64 + 1152 // 4), (col, 44 + 720 // 4)):
                        end = start + 300 // percent
                        # Adjacent pixel centers straddle the edge by ±scale/2
                        # source pixels. Bilinear retains exactly scale contrast.
                        contrast = min(line[start - 1] - line[start], line[end] - line[end - 1]) / gray
                        if percent == 100:
                            self.assertAlmostEqual(contrast, 1, delta=.025)
                        else:
                            self.assertGreater(contrast, percent / 100 + .035)
                            self.assertLess(contrast, .98, 'Nearest-neighbor replication loses antialiasing')

    def test_text_clarity_negotiates_or_retains_normal_fleet_codec(self):
        text = fleet_tailnet.TEXT_DISPLAY_ALPN
        for protocol, supported, low, selected, hevc in [
                (text, True, False, '--text-clarity', None),
                (text, False, False, None, 'auto'),
                (fleet_tailnet.LOW_DISPLAY_ALPN, True, False, None, 'auto'),
                (fleet_tailnet.DISPLAY_ALPN, True, False, None, 'auto'),
                (None, True, False, None, None),
                (text, True, True, '--low-bandwidth', 'auto')]:
            data = Mock(spec=ssl.SSLSocket)
            data.selected_alpn_protocol.return_value = protocol
            with self.subTest(protocol=protocol, supported=supported, low=low), \
                    patch.dict(os.environ, SCREENFERRY_HEVC='auto'), \
                    patch.object(receiver, '_viewer_supports', return_value=supported) as probe, \
                    patch.object(subprocess, 'Popen', side_effect=OSError('stop before launch')) as launch:
                with self.assertRaisesRegex(OSError, 'stop before launch'):
                    receiver._fleet_view(None, data, ['viewer', '--window'], threading.Event(), None,
                                         windows=True, low_bandwidth=low, text_clarity=not low)
                self.assertEqual(launch.call_args.args[0], ['viewer', '--window'] + ([selected] if selected else []))
                self.assertEqual(launch.call_args.kwargs['env'].get('SCREENFERRY_HEVC'), hevc)
                self.assertEqual(probe.called, protocol == text and not low)

    def test_low_bandwidth_never_opens_a_normal_stream_to_a_legacy_host(self):
        data, peer = socket.socketpair()
        with data, peer, self.assertRaisesRegex(RuntimeError, 'Low bandwidth'):
            receiver._fleet_view(None, data, [], threading.Event(), None, windows=True, low_bandwidth=True)

    @unittest.skipUnless(receiver.VIEWER.is_file(), 'Needs host/build-receiver')
    def test_low_bandwidth_preserves_codec_choice_and_clipboard_options(self):
        for mode, version in [('off', 0x86), ('software', 0x87)]:
            with self.subTest(mode=mode):
                env = dict(os.environ, SDL_VIDEODRIVER='dummy', SCREENFERRY_HEVC=mode)
                peer, child = socket.socketpair()
                command = [receiver.VIEWER, 'Test', '--fleet', '1', '--window',
                           '--clipferry-paste=terminal', '--low-bandwidth']
                with peer, child, subprocess.Popen(command, stdin=child, stdout=child, env=env,
                                                    stderr=subprocess.PIPE) as view:
                    child.close()
                    peer.settimeout(4)
                    self.assertEqual(peer.recv(5)[0], version)
                    peer.close()
                    view.wait(timeout=4)

    @unittest.skipUnless(receiver.VIEWER.is_file() and shutil.which('ffmpeg'), 'Needs host/build-receiver and ffmpeg')
    def test_negotiated_hevc_presents_then_recovers_on_avc_keyframe(self):
        from test_hevc import SMALL
        env = dict(os.environ, SDL_VIDEODRIVER='dummy', SCREENFERRY_HEVC='software')
        frame = video_frame(env, 'blue', 2020)
        peer, child = socket.socketpair()
        with peer, child, subprocess.Popen([receiver.VIEWER, 'Test', '--fleet', '0', '--dynamic'],
                                           env=env, stdin=child, stdout=child, stderr=subprocess.PIPE) as view:
            child.close()
            peer.settimeout(4)
            try:
                with peer.makefile('rb') as stream:
                    self.assertEqual(stream.read(5)[0], 7)
                    peer.sendall(struct.pack('>4sHHB', b'DCS7', 320, 240, 100))
                    self.assertEqual(stream.read(1), b'Y')
                    peer.sendall(struct.pack('>IQ', len(SMALL), 1234) + SMALL)
                    self.assertEqual(stream.read(1), b'R')
                    peer.sendall(struct.pack('>IQ', 0, 0x5346460100))
                    self.assertEqual(stream.read(7)[0], 12)
                    switch = struct.pack('>IQ', 0, 0x5346430100)
                    peer.sendall(switch + struct.pack('>IHHHH', 0, 640, 360, 640, 360) + frame)
                    self.assertEqual(stream.read(7)[:5], struct.pack('>BI', 13, 2020))
                    peer.sendall(switch)
                    self.assertNotEqual(view.wait(timeout=3), 0)
                    self.assertIn(b'Unexpected display codec change', view.stderr.read())
            finally:
                if view.poll() is None:
                    view.kill()

    @unittest.skipUnless(receiver.VIEWER.is_file() and shutil.which('ffmpeg'), 'Needs host/build-receiver and ffmpeg')
    def test_ultrawide_desktop_presents_after_each_resize_and_rejects_excess_pixels(self):
        env = dict(os.environ, SDL_VIDEODRIVER='dummy', SCREENFERRY_HEVC='off')
        wide = video_frame(env, 'blue', 2002, size='5120x1080')
        normal = video_frame(env, 'red', 2001)
        peer, child = socket.socketpair()
        with peer, child, subprocess.Popen([receiver.VIEWER, 'VM', '--fleet', '0', '--dynamic'],
                                           env=env, stdin=child, stdout=child, stderr=subprocess.PIPE) as view:
            child.close()
            self.addCleanup(view.kill)
            peer.settimeout(4)
            with peer.makefile('rb') as stream:
                self.assertEqual(stream.read(5)[0], 6)
                peer.sendall(struct.pack('>4sHHB', b'DCS6', 5120, 1080, 100))
                self.assertEqual(stream.read(1), b'Y')
                peer.sendall(wide)
                self.assertEqual(stream.read(1), b'R')
                peer.sendall(struct.pack('>IQ', 0, 0x5346460100))
                self.assertEqual(stream.read(7)[0], 12)
                for w, h, frame, tag in [(640, 360, normal, 2001), (5120, 1080, wide, 2002)]:
                    peer.sendall(struct.pack('>IHHHH', 0, w, h, w, h) + frame)
                    while (report := stream.read(7))[:1] == b'\\x06':
                        pass  # periodic statistics are independent of presentation
                    self.assertEqual(report[:5], struct.pack('>BI', 13, tag))
                peer.sendall(struct.pack('>IHHHH', 0, 5120, 2160, 5120, 2160))
                self.assertNotEqual(view.wait(timeout=3), 0)
                self.assertIn(b'Invalid fleet VM display size', view.stderr.read())

    def test_direct_window_query_rejects_extra_output_failed_guest_and_overflow(self):
        entry = dict(id='a' * 32, app='Notes', title='Work')
        reply = json.dumps([entry], separators=(',', ':')) + '\n'
        for raw, code in [(reply, 0), (reply, 1), (reply + reply, 0), ('x' * 65537, 0)]:
            with self.subTest(length=len(raw), code=code), patch.object(receiver, 'ssh', return_value=[
                    sys.executable, '-c', f'import sys;sys.stdout.write({raw!r});sys.exit({code})']):
                if raw == reply and not code:
                    self.assertEqual(receiver.app_windows('mac', None, 'macos'), [entry])
                else:
                    with self.assertRaises((ValueError, RuntimeError)):
                        receiver.app_windows('mac', None, 'macos')

    def test_direct_start_menu_uses_catalog_id_and_returns_only_window_choices(self):
        item = dict(id='d' * 32, name='Photo editor')
        window = dict(id='e' * 32, app='Editor', title='New photo')
        def guest(alias, token=None):
            reply = json.dumps([item if token is None else window], separators=(',', ':'))
            return [sys.executable, '-c', f'print({reply!r})']
        with patch('fleet_apps.launch_command', side_effect=guest) as command:
            self.assertEqual(receiver.installed_apps('guest', None, 'windows'), [item])
            self.assertEqual(receiver.launch_app('guest', None, 'windows', item['id']), [window])
            command.assert_called_with('guest', item['id'])
            for brand, key in [('macos', item['id']), ('windows', 'Editor.exe'), ('windows', None)]:
                with self.assertRaises(ValueError):
                    receiver.launch_app('guest', None, brand, key)
            self.assertEqual(command.call_count, 2)
        with patch('fleet_apps.launch_command', return_value=guest('guest')):
            with self.assertRaises(ValueError):
                receiver.launch_app('guest', None, 'windows', item['id'])

    def test_launch_is_explicit_and_never_grants_stream_or_control(self):
        base = ['--fleet', HOST, 'desk', '--target', 'windows']
        with patch('fleet_client.Tailnet') as client, patch.object(receiver, 'connect_app') as view, \
                patch('sys.stdout') as output, patch('sys.stderr'):
            for options in (['--launch-app', 'app.exe'], ['--list-apps', '--keyboard'],
                            ['--launch-app', 'a' * 32, '--mouse'], ['--list-apps', '--low-bandwidth'],
                            ['--list-apps', '--window', 'e' * 32], ['--list-apps', '--target', 'macos']):
                with self.assertRaises(SystemExit):
                    receiver.main(base + options)
            client.assert_not_called()
            client.return_value.launch_app.return_value = []
            receiver.main(base + ['--launch-app', 'a' * 32])
            client.return_value.launch_app.assert_called_once_with('a' * 32)
            output.write.assert_any_call('[]')
            view.assert_not_called()

    def test_fleet_windows_need_the_complete_reply_before_the_deadline(self):
        for target in ('windows', 'macos'):
            for reply, error in [(b'[]\n', None), (b'[]\n[]\n', ValueError), (b'', RuntimeError),
                                 (b'DENIED\n', PermissionError), (b'[]\n' + b'x' * 65534, ValueError)]:
                client, server = socket.socketpair()
                with self.subTest(target=target, reply=reply[:8]), client, server, \
                        patch.object(fleet_tailnet, 'connect', return_value=client):
                    server.sendall(reply)
                    server.shutdown(socket.SHUT_WR)
                    if error:
                        with self.assertRaises(error):
                            receiver.app_windows(HOST, 'desk', target)
                    else:
                        self.assertEqual(receiver.app_windows(HOST, 'desk', target), [])
                    self.assertEqual(server.recv(128), f'TAILNET APPS1 desk {target}\n'.encode())
        client, server = socket.socketpair()
        with client, server, patch.object(fleet_tailnet, 'connect', return_value=client), \
                patch.object(time, 'clock_gettime', side_effect=[1, 1, 2, 17]):
            server.sendall(b'[]\n')
            server.shutdown(socket.SHUT_WR)
            with self.assertRaises(TimeoutError):
                receiver.app_windows(HOST, 'desk', 'windows')

    def test_invalid_app_selection_never_falls_back_to_desktop(self):
        with patch.object(fleet_tailnet, 'connect') as tls, patch.object(receiver, '_ssh_view') as ssh, \
                patch('sys.stderr'):
            for args in (['--target', 'linux', '--list-windows'], ['--target', 'macos', '--window', 'wrong'],
                         ['--target', 'windows', '--window', 'a' * 32, '--head', '0'],
                         ['--target', 'macos', '--list-windows', '--fleet'],
                         ['--target', 'windows', 'unintended-workspace', '--list-windows'],
                         ['--target', 'windows', '--show', 'a' * 32],
                         ['--fleet', 'desk', '--target', 'macos', '--show', 'a' * 32, '--mouse'],
                         ['--fleet', 'desk', '--target', 'windows', '--show', 'a' * 32, '--keyboard'],
                         ['--fleet', 'desk', '--target', 'windows', '--show', 'a' * 32, '--clipferry-ctrl-v']):
                with self.assertRaises(SystemExit):
                    receiver.main(['host', *args])
            tls.assert_not_called()
            ssh.assert_not_called()

    def test_return_after_disconnect_does_not_open_a_viewer_or_change_target(self):
        with patch('fleet_client.Tailnet') as client, patch.object(receiver, 'connect_app') as view, \
                patch('sys.stdout'), patch('sys.stderr'):
            args = ['--fleet', HOST, 'desk', '--target', 'macos', '--continue-show']
            for tail in (['bad-id'], ['a' * 32, '--keyboard']):
                with self.assertRaises(SystemExit):
                    receiver.main(args + tail)
            client.assert_not_called()
            receiver.main(args + ['a' * 32])
            client.assert_called_once_with(HOST, 'desk', 'macos')
            client.return_value.continue_show.assert_called_once_with('a' * 32)
            view.assert_not_called()

    def test_watch_never_retries_as_an_input_lease(self):
        with patch('fleet_client.Tailnet.channel', side_effect=OSError('unsupported')) as channel, \
                patch.object(receiver, '_ssh_view') as ssh, patch.object(receiver.os, 'access', return_value=True):
            with self.assertRaisesRegex(SystemExit, 'unsupported'):
                receiver.main(['--fleet', HOST, 'desk', '--target', 'windows', '--show', 'a' * 32])
            channel.assert_called_once_with('APPS2', 'a' * 32)
            ssh.assert_not_called()

    def test_fleet_vdi_ready_line_is_independent_of_control_hints(self):
        def connected(host, workspace, target, token, keyboard, mouse, cancel, ready, **options):
            ready()

        with patch.object(receiver, 'connect_app', connected), \
                patch('sys.stdout', new_callable=io.StringIO) as status, \
                patch('sys.stderr', new_callable=io.StringIO) as hints:
            receiver.main([HOST, 'desk', '--fleet', '--target', 'windows', '--window', 'b' * 32,
                           '--keyboard', '--mouse', '--text-clarity'])
        self.assertEqual(status.getvalue(),
                         f'Connected to Windows application window on {HOST}. F11 toggles full screen.\n')
        self.assertIn('Click or type', hints.getvalue())
        self.assertNotIn('F8', hints.getvalue())
        self.assertNotIn('F9', hints.getvalue())

    def test_only_windows_fleet_input_uses_the_device_grant(self):
        token = 'b' * 32
        for target, mask, version, mode in [('windows', 0, 'APPS1', '--window'), ('macos', 3, 'APPS1', '--window'),
                                            ('windows', 1, 'APPS3', '--baton'), ('windows', 2, 'APPS3', '--baton'),
                                            ('windows', 3, 'APPS3', '--baton')]:
            with self.subTest(target=target, mask=mask), patch('fleet_client.Tailnet.channel') as channel, \
                    patch.object(receiver, '_fleet_view') as view, patch.object(receiver.os, 'access', return_value=True):
                receiver.connect_app(HOST, 'desk', target, token, bool(mask & 1), bool(mask & 2), threading.Event(), None)
                channel.assert_called_once_with(version, token, str(mask))
                self.assertEqual(view.call_args.args[2][-3:], ['--fleet', str(mask), mode])
        with patch('fleet_client.Tailnet.channel', side_effect=OSError('unsupported')) as channel, \
                patch.object(receiver, '_ssh_view') as ssh, patch.object(receiver.os, 'access', return_value=True):
            with self.assertRaisesRegex(SystemExit, 'unsupported'):
                receiver.main(['--fleet', HOST, 'desk', '--target', 'windows', '--window', token, '--mouse'])
            channel.assert_called_once_with('APPS3', token, '2')
            ssh.assert_not_called()

    def test_offers_cannot_supply_a_port_ip_ssh_target_or_implicit_windows(self):
        offers = [{'ttl': 5, 'server': dict(address=address, workspace='desk', targets=targets)} for address, targets in [
            ('100.64.0.1:47834', ['linux']), ('other.example.ts.net:47834', ['windows']),
            (HOST + ':443', ['linux']), ('user@host:47834', ['linux']),
            ('desk.example.ts.net.evil:47834', ['linux']), (HOST + ':47834', ['linux', 'windows'])]]
        with patch.object(fleet_tether, '_snapshot', return_value={'offers': offers}), \
                patch.object(time, 'clock_gettime', return_value=10), patch.object(fleet_tailnet, 'connect') as connect:
            self.assertEqual(fleet_tether.fleet_offers(), [(HOST, 'desk', 15)])
            self.assertEqual(fleet_tether.fleet_offers('windows'), [(HOST, 'desk', 15), ('other.example.ts.net', 'desk', 15)])
            connect.assert_not_called()

    def test_offer_deadlines_count_slow_discovery_and_only_matching_publishers(self):
        server = dict(address=HOST + ':47834', workspace='desk', targets=['linux'])
        offers = [{'server': server, 'ttl': ttl} for ttl in (8, 4, True, '10', 31, 20.5)]
        offers.extend([{'server': server}, {'server': dict(server, targets=['windows']), 'ttl': 25},
                       {'server': dict(server, workspace='other'), 'ttl': 3}])
        with patch.object(fleet_tether, '_snapshot', return_value={'offers': offers}), \
                patch.object(time, 'clock_gettime', side_effect=[10, 13, 20, 28]):
            self.assertEqual(fleet_tether.fleet_offers(), [(HOST, 'desk', 18)])
            offers.reverse()
            self.assertEqual(fleet_tether.fleet_offers(), [])

    def test_cli_explicit_roles_never_change_ssh_or_vm(self):
        with patch.object(receiver, 'connect_fleet') as connect, patch.object(receiver, 'connect') as ssh, \
                patch('sys.stdout'):
            for switches, expected in [([], (False, False)), (['--keyboard'], (True, False)),
                                       (['--mouse'], (False, True)), (['--mouse', '--keyboard'], (True, True))]:
                receiver.main(['--fleet', HOST, 'desk', *switches])
                self.assertEqual(connect.call_args.args[:4], (HOST, 'desk', *expected))
                self.assertEqual(connect.call_args.kwargs['target'], 'linux')
                self.assertFalse(connect.call_args.kwargs['resume'])
            receiver.main(['--fleet', '--resume', HOST, 'desk'])
            self.assertEqual(connect.call_args.args[:4], (HOST, 'desk', False, False))
            self.assertTrue(connect.call_args.kwargs['resume'])
            receiver.main(['--fleet', '--target', 'windows', HOST, 'desk', '--mouse'])
            self.assertEqual(connect.call_args.args[:4], (HOST, 'desk', False, True))
            self.assertEqual(connect.call_args.kwargs['target'], 'windows')
            for switches in [['--fleet', '--desktop'], ['--fleet', '--copy-clipboard'],
                             ['--target', 'windows'], ['--fleet', '--target', 'macos'],
                             ['--resume'], ['--desktop', '--resume'], ['--fleet', '--target', 'windows', '--resume'],
                             ['--fleet', '--head', '0'], ['--keyboard'], ['--mouse', '--desktop']]:
                with self.assertRaises(SystemExit) as exc, patch('sys.stderr'):
                    receiver.main([HOST, 'desk', *switches])
                self.assertEqual(exc.exception.code, 2)
            ssh.assert_not_called()

    def test_resume_is_linux_only_and_a_refusal_never_retries(self):
        with patch.object(fleet_tailnet, 'connect') as connect, patch.object(receiver.os, 'access', return_value=True):
            with self.assertRaises(ValueError):
                receiver.connect_fleet(HOST, 'desk', False, False, threading.Event(), None,
                                       target='windows', resume=True)
            connect.assert_not_called()
            for keyboard, mouse, suffix in [(False, False, b''), (True, False, b',keyboard'),
                                             (False, True, b',mouse'), (True, True, b',keyboard,mouse')]:
                client, server = socket.socketpair()
                with client, server:
                    connect.reset_mock()
                    connect.return_value = client
                    server.sendall(b'DENIED\n')
                    with self.assertRaises(PermissionError):
                        receiver.connect_fleet(HOST, 'desk', keyboard, mouse, threading.Event(), None, resume=True)
                    connect.assert_called_once()
                    self.assertEqual(server.recv(128), b'TAILNET CONTROL desk linux display,resume' + suffix + b'\n')

    def test_windows_data_break_reattaches_once_on_the_same_control_grant(self):
        with tempfile.TemporaryDirectory(), patch.object(receiver.os, 'access', return_value=True):
            import contextlib
            with contextlib.ExitStack() as sockets:
                pairs = [tuple(sockets.enter_context(end) for end in socket.socketpair()) for _ in range(4)]
                control, host = pairs[0]
                host.sendall(b'PROBE ' + b'a' * 32 + b'\nREADY\nSTART ' + b'b' * 32 + b'\n'
                             + receiver._DISPLAY_UNAVAILABLE + b'START ' + b'c' * 32 + b'\n')
                pairs[1][1].sendall(b'PROOF ' + b'a' * 32 + b'\n')
                pairs[2][1].sendall(b'OK\n')
                pairs[3][1].sendall(b'OK\n')
                visible = []

                def viewer(control, data, command, cancel, ready, *args, **kwargs):
                    visible.append(data)
                    self.assertEqual(kwargs['actions'], (HOST, 'desk', True, True))
                    # The real rendering loop switches CONTROL to nonblocking.
                    self.assertIsNone(control.gettimeout())
                    control.setblocking(False)
                    ready()
                    if len(visible) == 1:
                        raise receiver.FleetDisplayLost('first attachment ended')
                    # A normal owner close does not cause a third attachment.

                with patch.object(fleet_tailnet, 'connect', side_effect=[p[0] for p in pairs]), \
                        patch.object(receiver, '_fleet_view', side_effect=viewer):
                    receiver.connect_fleet(HOST, 'desk', True, True, threading.Event(), lambda: None,
                                           target='windows', reconnect=True)
                self.assertEqual(visible, [pairs[2][0], pairs[3][0]])
                self.assertEqual(host.recv(512),
                                 b'TAILNET CONTROL desk windows display,keyboard,mouse\nPROOF '
                                 + b'a' * 32 + b'\nREQUEST\nREQUEST\n')
                self.assertEqual(pairs[2][1].recv(128), b'TAILNET DATA desk windows ' + b'b' * 32 + b'\n')
                self.assertEqual(pairs[3][1].recv(128), b'TAILNET DATA desk windows ' + b'c' * 32 + b'\n')

    def test_clipboard_cannot_enable_keyboard_or_open_a_linux_route(self):
        with patch.object(clipferry_windows, 'clipboard_guest') as guest:
            for target, keyboard in [('linux', False), ('linux', True), ('windows', False)]:
                with self.assertRaisesRegex(ValueError, 'requires the keyboard'):
                    receiver.connect_fleet(HOST, 'desk', keyboard, True, threading.Event(), None,
                                           target=target, clipboard=True)
            for mouse in (False, True):
                with self.assertRaisesRegex(ValueError, 'requires the keyboard'):
                    receiver.connect('fleet', 'vm', True, threading.Event(), None,
                                     keyboard=False, mouse=mouse, clipboard=True)
            for target, keyboard in [('macos', False), ('macos', True), ('windows', False)]:
                with self.assertRaisesRegex(ValueError, 'requires the keyboard'):
                    receiver.connect_app(HOST, 'desk', target, 'a' * 32, keyboard, True,
                                         threading.Event(), None, clipboard=True)
            guest.assert_not_called()

    def test_killed_window_viewer_requires_a_fresh_window_choice(self):
        class Data(socket.socket):
            def pending(self):
                return 0

        viewer = [sys.executable, '-c', "import os,signal; os.write(2,b'Renderer warning\\n'); "
                  "os.kill(os.getpid(),signal.SIGKILL)", '--window']
        left, right = socket.socketpair()
        with right, Data(fileno=left.detach()) as data, self.assertRaises(RuntimeError) as result:
            receiver._fleet_view(None, data, viewer, threading.Event(), self.fail)
        self.assertIn('Find the window again', str(result.exception).splitlines()[0])
        self.assertIn('Renderer warning', str(result.exception))

    def test_detached_app_failure_identifies_viewer_without_recording_its_output(self):
        class Data(socket.socket):
            def pending(self):
                return 0

        viewer = [sys.executable, '-c', "import sys; sys.stderr.write('private title'); sys.exit(7)", '--baton']
        left, right = socket.socketpair()
        with right, Data(fileno=left.detach()) as data, patch('receiver.syslog.syslog') as log:
            with self.assertRaisesRegex(RuntimeError, 'private title'):
                receiver._fleet_view(None, data, viewer, threading.Event(), self.fail)
        message = log.call_args.args[1]
        self.assertIn('stage=viewer output', message)
        self.assertIn('exit=7', message)
        self.assertNotIn('private title', message)

    def test_buffered_video_after_sleep_cannot_revive_input(self):
        class Data(socket.socket):
            def pending(self):
                return 0

        # A disposable viewer responds only if it receives the buffered packet.
        viewer = [sys.executable, '-c', "import os; os.write(2, b'READY\\n'); "
                  "os.read(0, 1) and os.write(1, b'input')"]
        clock = time.clock_gettime_ns
        for seconds in (0, 10, 600):
            left, right = socket.socketpair()
            elapsed = 0

            def ready():
                nonlocal elapsed
                elapsed = seconds * 1_000_000_000
                right.sendall(b'x')

            with self.subTest(seconds=seconds), right, Data(fileno=left.detach()) as data, \
                    patch.object(time, 'clock_gettime_ns', lambda key: clock(key) + elapsed):
                cancel = threading.Event()
                if seconds:
                    with self.assertRaisesRegex(RuntimeError, 'Lost contact.*Reconnect'):
                        receiver._fleet_view(None, data, viewer, cancel, ready)
                    right.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        right.recv(5)
                else:
                    receiver._fleet_view(None, data, viewer, cancel, ready)
                    right.settimeout(1)
                    self.assertEqual(right.recv(5), b'input')

    def test_paste_events_do_not_replay_a_previous_attachment(self):
        events = []
        receiver._paste_events(b'PASTE ready\nPASTE che', b'cking\nPASTE loc', events.append)
        receiver._paste_events(b'PASTE checking\nPASTE loc', b'ked\n', events.append)
        self.assertEqual(events, ['checking', 'locked'])

    @unittest.skipUnless(receiver.VIEWER.is_file(), 'Needs host/build-receiver')
    def test_unsupported_displays_declined_before_video_or_input(self):
        for magic, width, height, percent in [(b'DCS9', 320, 240, 100), (b'DCS7', 320, 240, 100),
                                             (b'DCS6', 65535, 65535, 100),
                                             (b'DCS6', 320, 240, 0)]:
            with self.subTest(magic=magic, width=width, percent=percent):
                result = subprocess.run([receiver.VIEWER, 'Test', '--fleet', '3'],
                                        input=struct.pack('>4sHHB', magic, width, height, percent),
                                        capture_output=True, env={'SDL_VIDEODRIVER': 'dummy'}, timeout=3)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout[0], 6)
                self.assertEqual(result.stdout[5:], b'N')
                self.assertNotIn(b'READY', result.stderr)

    @unittest.skipUnless(os.getuid() and receiver.VIEWER.is_file() and all(shutil.which(c) for c in
                         ('sway', 'swaymsg', 'openssl', 'ffmpeg', 'wtype')), 'Needs host/build-receiver, Sway, OpenSSL, ffmpeg and wtype')
    def test_native_receive(self):
        env = private_desktop(self)
        if subprocess.call([PYTHON, '-c', "import gi; gi.require_version('Gtk','3.0')"], env=env):
            self.skipTest('Needs GTK3 GI bindings')
        # Keep a virtual keyboard attached between keystrokes. Without one
        # Sway removes keyboard focus when the short-lived wtype exits.
        keyboard = self.enterContext(subprocess.Popen(['wtype', '-s', '60000'], env=env))
        self.addCleanup(keyboard.terminate)
        subprocess.run([PYTHON, '-c', 'from test_receiver_fleet import exercise; exercise()'], env=env,
                       cwd=Path(__file__).parent, timeout=30, check=True)

    def visibility_desktop(self, join=None):
        if not (os.getuid() and receiver.VIEWER.is_file() and all(shutil.which(c) for c in
                ('sway', 'swaymsg', 'grim', 'ffmpeg', 'pkg-config')) and
                not subprocess.call(['pkg-config', '--exists', 'wayland-client'])):
            self.skipTest('Needs built viewer, private Wayland and video tools')
        env = join if join is not None else private_desktop(self)

        def center():
            ppm = subprocess.check_output(['grim', '-t', 'ppm', '-'], env=env, timeout=3)
            header, pixels = ppm.split(b'\n255\n', 1)
            w, h = map(int, header.split()[-2:])
            # A second tiled viewer appears to the right of the split.
            offset = (w * (h // 2) + (w // 2 if join is None else 3 * w // 4)) * 3
            return pixels[offset:offset + 3]

        def frame(color, tag=12345):
            return video_frame(env, color, tag)

        def workspace(number):
            subprocess.run(['swaymsg', 'workspace', str(number)], env=env, check=True, stdout=subprocess.DEVNULL)

        return env, center, frame, workspace

    def controlled_window(self, mode, mask, *, text=False, pointer=False, logical=False, join=None,
                          password=None, **channels):
        env, center, _, switch = self.visibility_desktop(join)
        if logical:
            # Exercise a renderer whose pixels differ from its input units,
            # including on SDL2-compat which otherwise emulates 1:1 units.
            env['SDL_VIDEO_WAYLAND_SCALE_TO_DISPLAY'] = '0'
        if pointer and join is None:
            # A headless seat needs an actual pointer capability before SDL
            # can receive the compositor's cursor commands.
            root = Path(env['XDG_RUNTIME_DIR'])
            fixtures = Path(__file__).parent
            for kind, output in [('client-header', 'fleet_input_seat.h'), ('private-code', 'seat.c')]:
                subprocess.run(['wayland-scanner', kind, fixtures / 'fleet_input_seat.xml', root / output],
                               check=True, timeout=3)
            flags = subprocess.check_output(['pkg-config', '--cflags', '--libs', 'wayland-client', 'xkbcommon'],
                                            text=True).split()
            subprocess.run(['cc', '-I', root, fixtures / 'fleet_input_seat.c', root / 'seat.c',
                            *flags, '-o', root / 'seat'], check=True, timeout=10)
            seat = self.enterContext(subprocess.Popen([root / 'seat'], env=env, stdin=subprocess.PIPE,
                                                      stdout=subprocess.PIPE))
            self.addCleanup(seat.terminate)
            os.set_blocking(seat.stdout.fileno(), False)
            self.assertEqual(eventually(seat.stdout.readline), b'PRIVATE SEAT READY\n')
        elif join is None:
            keyboard = self.enterContext(subprocess.Popen(['wtype', '-s', '30000'], env=env))
            self.addCleanup(keyboard.terminate)
        peer, video = (self.enterContext(sock) for sock in socket.socketpair())
        command = [receiver.VIEWER, 'Demo', '--fleet', str(mask), mode]
        if password:
            command.extend(['--password-profile', *password])
        if text:
            command.append('--text-clarity')
        if mode == '--dynamic' and 'SCREENFERRY_ACTIONS_FD' in channels:
            env['SCREENFERRY_VM_FIT_HINT'] = '1'
        env.update({name: str(channel.fileno()) for name, channel in channels.items()})
        view = self.enterContext(subprocess.Popen(command, env=env, stdin=video, stdout=video, stderr=subprocess.PIPE,
                                 pass_fds=tuple(channel.fileno() for channel in channels.values())))
        self.addCleanup(view.terminate)
        video.close()
        peer.settimeout(4)
        stream = self.enterContext(peer.makefile('rb'))

        def key(name, hold=False):
            if hold:
                held = self.enterContext(subprocess.Popen(['wtype', '-P', name, '-s', '30000'], env=env))
                self.addCleanup(held.terminate)
                return held
            subprocess.run(['wtype', '-k', name], env=env, timeout=3, check=True)

        def record(*, include_reports=False):
            deadline = time.monotonic() + 4
            try:
                while (remaining := deadline - time.monotonic()) > 0:
                    peer.settimeout(remaining)
                    action, coords, value = struct.unpack('>BIH', stream.read(7))
                    if action != 6 or include_reports:
                        return action, coords, value
            except TimeoutError:
                pass
            finally:
                peer.settimeout(4)
            self.fail('Timed out waiting for viewer input or control, ignoring periodic speed reports')

        def focused():
            nodes = [json.loads(subprocess.check_output(['swaymsg', '-t', 'get_tree', '-r'], env=env, timeout=3))]
            while nodes:
                node = nodes.pop()
                if node.get('pid') == view.pid and node['focused'] and node['visible']:
                    return node
                nodes.extend(node['nodes'])
                nodes.extend(node['floating_nodes'])

        def title(text):
            return eventually(lambda: (node := focused()) and text in node['name'] and node)

        def workspace(number):
            switch(number)
            if number == 1:
                eventually(focused)
                if mode == '--baton':
                    # Focus in the IPC tree can precede SDL processing the
                    # restore. Wait for a new presentation, not the old buffer.
                    peer.sendall(video_frame(env, 'lime', 12346, full_chroma=text))
                    eventually(lambda: center()[1] > 225)
            else:
                eventually(lambda: not focused() and center()[0] < 225)

        def cursor(x=-98, y=22, *, hover=False, drag_to=None):
            node = eventually(focused)
            rect, client = node['rect'], node['window_rect']

            def command(action):
                subprocess.run(['swaymsg', f'seat seat0 cursor {action}'], env=env, check=True,
                               timeout=3, stdout=subprocess.DEVNULL)

            def move(x, y):
                # Negative offsets track controls anchored to the right/bottom edge.
                x += rect['x'] + client['x'] + (client['width'] if x < 0 else 0)
                y += rect['y'] + client['y'] + (client['height'] if y < 0 else 0)
                command(f'set {x} {y}')

            move(x, y)
            if not hover:
                command('press button1')
                if drag_to:
                    move(x, client['height'] // 2)
                    move(*drag_to)
                command('release button1')

        self.assertEqual(stream.read(5)[0], 0x46 if text else 6)
        peer.sendall(struct.pack('>4sHHB', b'DCS6', 640, 360, 100))
        self.assertEqual(stream.read(1), b'Y')
        peer.sendall(video_frame(env, 'red', full_chroma=text, marker=pointer))
        self.assertEqual(stream.read(1), b'R')
        eventually(lambda: center()[0] > 225)
        return peer, view, workspace, key, record, title, env, cursor

    def password_view(self, *, pointer=False):
        # A separate, synthetic provider next to the disposable viewer. No
        # desktop SDK, personal account, real window, clipboard or login.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        viewer = root / 'screenferry-view'
        shutil.copy2(receiver.VIEWER, viewer)
        provider = root / 'screenferry-password-test'
        provider.write_text('''#!/usr/bin/python3 -I
import os, select, socket, sys, time
from pathlib import Path
assert sys.argv[1:] == ["Test login"]
s = socket.socket(fileno=3)
assert s.type == socket.SOCK_SEQPACKET
assert all(os.readlink("/proc/self/fd/" + str(i)) == "/dev/null" for i in range(3))
root = Path(__file__).parent
(root / "requested").touch()
deadline = time.monotonic() + 5
while (root / "await-approval").exists() and time.monotonic() < deadline:
    if select.select([s], [], [], .01)[0]:
        (root / "canceled").touch()
        sys.exit()
s.sendall(b"L" if (root / "missing").exists() else b"Pa!B")
(root / "answered").touch()
''')
        provider.chmod(0o700)
        with patch.object(receiver, 'VIEWER', viewer):
            peer, _, workspace, key, record, title, env, click = self.controlled_window(
                '--baton', 1, text=True, pointer=pointer, password=('test', 'Test login'))
        peer.sendall(baton_state(1, 1) + struct.pack('>IQ', 0, 0x5346490201))
        self.assertEqual(record(), (26, 1, 2))
        self.assertEqual(record(), (19, 0, 1))
        node = title('You have control')
        return root, node, peer, workspace, key, record, env, click

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc') and receiver.VIEWER.is_file(),
                         'Needs private pointer seat and built viewer')
    def test_password_buttons_after_provider_takes_focus(self):
        root, node, peer, workspace, _, record, env, click = self.password_view(pointer=True)
        width = node['window_rect']['width']
        button = -1061 if width >= 1284 else -783
        gate = root / 'await-approval'
        gate.touch()
        click(button, hover=True)
        click(button)
        eventually((root / 'requested').exists)
        self.assertEqual(record(include_reports=True)[0], 6)
        click(-56)  # Cancel while approval is pending.
        eventually((root / 'canceled').exists)
        (root / 'requested').unlink()
        click(button)
        eventually((root / 'requested').exists)
        workspace(2)  # The desktop approval prompt covers the viewer.
        self.assertEqual(record(), (19, 0, 0))
        gate.unlink()
        eventually((root / 'answered').exists)
        workspace(1)
        self.assertEqual(record(), (19, 0, 1))
        self.assert_password_typed_once(record)

    def assert_password_typed_once(self, record):
        for action, usage in [(17, 4), (18, 4), (17, 225), (17, 30), (18, 30), (17, 5), (18, 5), (18, 225)]:
            self.assertEqual(record(), (action, 0, usage))
        self.assertEqual(record(include_reports=True)[0], 6, 'No duplicate, guest click, Enter, or paste')

    @unittest.skipUnless(shutil.which('wtype') and receiver.VIEWER.is_file(), 'Needs wtype and built viewer')
    def test_password_shortcut_types_once_and_requires_control(self):
        root, _, peer, _, key, record, env, _ = self.password_view()
        gate = root / 'await-approval'
        gate.touch()

        def shortcut():
            # Hold the modifiers across viewer polls, as a physical keyboard does.
            subprocess.run(['wtype', '-P', 'Control_L', '-P', 'Alt_L', '-s', '130',
                            '-k', 'p', '-s', '130', '-p', 'Alt_L', '-p', 'Control_L'],
                           env=env, check=True, timeout=3)

        def request():
            marker = root / 'requested'
            marker.unlink(missing_ok=True)
            shortcut()
            eventually(marker.exists)
            # Nothing but the shortcut modifiers may reach the guest before approval.
            while True:
                event = record(include_reports=True)
                if event[0] == 6:
                    break
                self.assertIn(event, [(a, 0, k) for a in (17, 18) for k in (224, 226)])

        request()
        key('Escape')
        eventually((root / 'canceled').exists)
        (root / 'canceled').unlink()
        key('z')
        self.assertEqual(record(), (17, 0, 29))
        self.assertEqual(record(), (18, 0, 29))
        request()
        peer.sendall(baton_state(2, 0))
        self.assertEqual(record(), (19, 0, 0))
        peer.sendall(baton_state(3, 1))
        self.assertEqual(record(), (26, 3, 2))
        self.assertEqual(record(), (19, 0, 1))
        eventually((root / 'canceled').exists)
        request()
        gate.unlink()
        self.assert_password_typed_once(record)

    @unittest.skipUnless(shutil.which('wtype'), 'Needs wtype')
    def test_baton_legacy_grant_revocation_and_first_key_retake(self):
        clip, child = (self.enterContext(sock) for sock in socket.socketpair())
        automation, viewer = (self.enterContext(sock) for sock in socket.socketpair())
        peer, _, workspace, key, record, title, _, _ = self.controlled_window(
            '--baton', 1, text=True, SCREENFERRY_PASTE_FD=child, SCREENFERRY_VIEWER_FD=viewer)
        epoch = 0x23456789  # Packed state exceeds signed SDL_UserEvent.code.
        peer.sendall(baton_state(epoch, 1))
        self.assertEqual(record(), (26, epoch, 2))
        title('Checking control')
        with self.assertRaises(BlockingIOError):
            clip.recv(1, socket.MSG_DONTWAIT)
        peer.sendall(struct.pack('>IQ', 0, 0x5346490201))
        self.assertEqual(record(), (19, 0, 1))
        clip.settimeout(3)
        self.assertEqual(clip.recv(4, socket.MSG_WAITALL), bytes(4))
        clip.setblocking(True)
        clip.sendall(b'r')
        title('Windows paste ready')
        title('You have control')
        title('Text clarity')
        held = key('a', hold=True)
        self.assertEqual(record(), (17, 0, 4))
        peer.sendall(baton_state(epoch + 1, 3))
        self.assertEqual(record(), (19, 0, 0))
        title('Another viewer')
        title('Text clarity')
        held.terminate()
        held.wait(timeout=3)
        workspace(2)
        workspace(1)
        title('Click or type')
        self.assertEqual(record(include_reports=True)[0], 6, 'Focus alone must not claim control')
        key('b')
        self.assertEqual(record(), (26, epoch + 1, 1))
        title('Requesting control')
        key('c')
        peer.sendall(baton_state(epoch + 2, 3))
        title('Another viewer')
        key('d')
        self.assertEqual(record(), (26, epoch + 2, 1))
        # The ACK must precede both halves of the tap. Don't wait for the
        # one-second statistics tick: that would expire the pending input.
        with self.assertRaises(BlockingIOError):
            clip.recv(1, socket.MSG_DONTWAIT)
        # Window viewers never open the desktop automation lane.
        with self.assertRaises(BlockingIOError):
            automation.recv(1, socket.MSG_DONTWAIT)
        peer.sendall(baton_state(epoch + 3, 1))
        self.assertEqual(record(), (26, epoch + 3, 2))
        self.assertEqual(record(), (19, 0, 1))
        # Only the new tap survives, not b or c from the denied request.
        self.assertEqual(record(), (17, 0, 7))
        self.assertEqual(record(), (18, 0, 7))
        clip.settimeout(3)
        self.assertEqual(clip.recv(4, socket.MSG_WAITALL), bytes(4))
        clip.sendall(b'r')
        for name, usage in [('F8', 65), ('F9', 66)]:
            key(name)
            self.assertEqual(record(), (17, 0, usage))
            self.assertEqual(record(), (18, 0, usage))

        peer.sendall(baton_state(epoch + 4, 0))
        self.assertEqual(record(), (19, 0, 0))
        title('Watching')
        title('Click or type')
        key('a')
        self.assertEqual(record(), (26, epoch + 4, 1))
        peer.sendall(baton_state(epoch + 5, 1))
        self.assertEqual(record(), (26, epoch + 5, 2))
        self.assertEqual(record(), (19, 0, 1))
        self.assertEqual(record(), (17, 0, 4))
        self.assertEqual(record(), (18, 0, 4))
        self.assertEqual(record(include_reports=True)[0], 6, 'The first key must arrive only once')

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_toolbar_takes_and_releases_without_sending_guest_clicks(self):
        peer, _, _, _, record, title, env, click = self.controlled_window('--baton', 3, pointer=True)
        peer.sendall(baton_state(1, 0))
        node = title('Checking control')
        rect, client = node['rect'], node['window_rect']
        # Check the rendered status independently of the window manager's
        # caption. Exclude the buttons so a hover change cannot satisfy this.
        region = f"{rect['x'] + client['x']},{rect['y'] + client['y']} {client['width'] - 792}x44"
        content = client['width'] // 2, (client['height'] + 44) // 2

        def status():
            return subprocess.check_output(['grim', '-g', region, '-t', 'ppm', '-'], env=env, timeout=3)

        click()
        self.assertEqual(record(include_reports=True)[0], 6, 'No action before the input offer')
        waiting = status()
        peer.sendall(struct.pack('>IQ', 0, 0x5346490203))
        title('Click or type')
        eventually(lambda: status() != waiting)
        watching = status()
        click(90, 22)  # The status area is not content; the grip would move the strip.
        self.assertEqual(record(include_reports=True)[0], 6, 'Chrome must not claim control')
        title('Click or type')
        click()
        self.assertEqual(record(), (26, 1, 1))
        title('Requesting control')
        click()  # No duplicate while the first request is pending.
        peer.sendall(baton_state(2, 3))
        title('Another viewer has control')
        title('Click or type')
        self.assertEqual(record(include_reports=True)[0], 6, 'Pending toolbar clicks must not retry')
        busy = status()
        self.assertTrue(busy not in (waiting, watching), 'Busy status must be visible on the toolbar')
        click(*content)
        self.assertEqual(record(), (26, 2, 1))
        title('Requesting control')
        peer.sendall(baton_state(3, 0))
        title('Click or type')
        eventually(lambda: status() == watching)
        click()
        self.assertEqual(record(), (26, 3, 1))
        peer.sendall(baton_state(4, 1))
        self.assertEqual(record(), (26, 4, 2))
        self.assertEqual(record(), (19, 0, 3))
        title('You have control')
        eventually(lambda: status() not in (waiting, watching, busy))

        click()
        self.assertEqual(record(), (19, 0, 0))  # Neither the denied click nor the bar reaches Windows.
        self.assertEqual(record(), (26, 4, 0))
        title('Releasing control')
        peer.sendall(baton_state(5, 0))
        title('Click or type')
        click(*content, hover=True)
        self.assertEqual(record(include_reports=True)[0], 6, 'Release and hover must not reclaim')
        title('Click or type')
        click(*content)
        self.assertEqual(record(), (26, 5, 1))
        title('Requesting control')
        peer.sendall(baton_state(6, 1))
        self.assertEqual(record(), (26, 6, 2))
        self.assertEqual(record(), (19, 0, 3))
        action, coords, value = record()
        self.assertEqual((action, value), (1, 0))
        for axis in (coords >> 16, coords & 0xffff):
            self.assertAlmostEqual(axis, 32768, delta=256)
        self.assertEqual(record(), (2, coords, 0))
        click()
        self.assertEqual(record(), (19, 0, 0))  # No duplicate click.
        self.assertEqual(record(), (26, 6, 0))

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_click_receipts_follow_latest_press_not_video_or_old_grants(self):
        peer, _, _, _, record, title, env, click = self.controlled_window('--baton', 3, pointer=True)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490203))
        self.assertEqual(record(include_reports=True), (6, 0x5346434b, 3))

        def reply(payload):
            peer.sendall(struct.pack('>IQ', 0, 0x5346430400000000 | payload))

        def grant(epoch):
            peer.sendall(baton_state(epoch, 1))
            self.assertEqual(record(), (26, epoch, 2))
            self.assertEqual(record(), (19, 0, 3))
            return title('You have control')

        def press():
            click(client['width'] // 2, (client['height'] + 44) // 2)
            event = record()
            while event[0] == 0:
                event = record()
            self.assertEqual(event[0], 1)
            self.assertGreater(event[2], 0)
            self.assertEqual(record(), (2, event[1], 0))
            return event[2] << 1

        reply(0)
        node = grant(2)
        client = node['window_rect']
        tag = press()
        reply(tag | 1)
        title('Click blocked')
        # The warning must paint without receiving any new video frame.
        rect = node['rect']
        sample = f"{rect['x']+client['x']+49},{rect['y']+client['y']+22} 1x1"

        def indicator():
            return subprocess.check_output(['grim', '-g', sample, '-t', 'ppm', '-'], env=env, timeout=3)[-3:]

        eventually(lambda: indicator()[0] > 220 and indicator()[2] < 150)
        new = press()
        reply(new)
        eventually(lambda: indicator()[0] < 140 and indicator()[1] > 190)
        unanswered = press()
        title('Click unconfirmed')
        peer.sendall(baton_state(3, 3))
        self.assertEqual(record(), (19, 0, 0))
        self.assertNotIn('Click unconfirmed', title('Another viewer has control')['name'])
        grant(4)
        current = press()
        self.assertNotEqual(current, unanswered)
        reply(current | 1)
        title('Click blocked')
        reply(unanswered)
        self.assertEqual(record(include_reports=True)[0], 6)
        self.assertIn('Click blocked', title('You have control')['name'])

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc') and shutil.which('wl-copy'),
                         'Needs Wayland seat and clipboard tools')
    def test_type_clipboard_requires_keyboard_control_and_uses_only_keys(self):
        peer, _, _, _, record, title, env, click = self.controlled_window('--baton', 1, pointer=True)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490201))
        title('Click or type')
        # Only the disposable compositor's clipboard, never the login session.
        subprocess.run(['wl-copy', '--type', 'text/plain'], input=b'a!B', env=env, check=True, timeout=4)
        click(-620)
        self.assertEqual(record(include_reports=True)[0], 6, 'Typing must not take the baton')
        click()
        self.assertEqual(record(), (26, 1, 1))
        peer.sendall(baton_state(2, 1))
        self.assertEqual(record(), (26, 2, 2))
        self.assertEqual(record(), (19, 0, 1))
        title('You have control')
        click(-620)
        for action, usage in [(17, 4), (18, 4), (17, 225), (17, 30), (18, 30), (17, 5), (18, 5), (18, 225)]:
            self.assertEqual(record(), (action, 0, usage))
        self.assertEqual(record(include_reports=True)[0], 6, 'Never send Enter or a paste chord')
        subprocess.run(['wl-copy', '--type', 'text/plain'], input=b'no\nsubmit',
                       env=env, check=True, timeout=4)
        click(-620)
        click()
        self.assertEqual(record(), (19, 0, 0), 'Reject the whole multiline item')
        self.assertEqual(record(), (26, 2, 0))

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_first_click_after_focus_return_and_toolbar_retake(self):
        peer, _, workspace, _, record, title, _, click = self.controlled_window('--baton', 3, pointer=True)
        peer.sendall(baton_state(1, 1) + struct.pack('>IQ', 0, 0x5346490203))
        self.assertEqual(record(), (26, 1, 2))
        self.assertEqual(record(), (19, 0, 3))
        client = title('You have control')['window_rect']
        content = client['width'] // 2, (client['height'] + 44) // 2

        def expect_guest_click():
            event = record()
            while event[0] == 0:
                event = record()
            action, coords, value = event
            self.assertEqual((action, value), (1, 0))
            for axis in (coords >> 16, coords & 0xffff):
                self.assertAlmostEqual(axis, 32768, delta=256)
            self.assertEqual(record(), (2, coords, 0))

        click(*content)
        expect_guest_click()
        workspace(2)
        self.assertEqual(record(), (19, 0, 0))
        workspace(1)
        self.assertEqual(record(), (19, 0, 3))
        click(*content)
        expect_guest_click()
        peer.sendall(baton_state(2, 3))
        self.assertEqual(record(), (19, 0, 0))
        title('Another viewer has control')
        click()
        self.assertEqual(record(), (26, 2, 1))
        title('Requesting control')
        peer.sendall(baton_state(3, 3))  # A different owner won the race.
        title('Another viewer has control')
        click(*content)
        self.assertEqual(record(), (26, 3, 1))
        peer.sendall(baton_state(4, 1))
        self.assertEqual(record(), (26, 4, 2))
        self.assertEqual(record(), (19, 0, 3))
        title('You have control')
        expect_guest_click()
        click()
        self.assertEqual(record(), (19, 0, 0))
        self.assertEqual(record(), (26, 4, 0))

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_focus_loss_discards_pending_click(self):
        peer, _, workspace, _, record, title, _, click = self.controlled_window('--baton', 3, pointer=True)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490203))
        client = title('Click or type')['window_rect']
        click(client['width'] // 2, (client['height'] + 44) // 2)
        self.assertEqual(record(), (26, 1, 1))
        workspace(2)
        workspace(1)
        peer.sendall(baton_state(2, 1))
        self.assertEqual(record(), (26, 2, 2))
        self.assertEqual(record(), (19, 0, 3))
        title('You have control')
        click()
        self.assertEqual(record(), (19, 0, 0), 'A click pending across focus loss must not replay')
        self.assertEqual(record(), (26, 2, 0))

    @unittest.skipUnless(os.getuid() and receiver.VIEWER.is_file() and all(shutil.which(c) for c in
                         ('sway', 'swaymsg', 'grim', 'ffmpeg', 'wtype')), 'Needs private Sway viewer')
    def test_baton_timing_tracks_actual_display_tags_without_key_values(self):
        env = private_desktop(self)
        folder = Path(env['XDG_RUNTIME_DIR'], 'screenferry-timing')
        folder.mkdir(mode=0o700)
        (folder / 'arm').touch()
        keyboard = self.enterContext(subprocess.Popen(['wtype', '-s', '30000'], env=env))
        self.addCleanup(keyboard.terminate)
        peer, view, _, key, record, title, _, _ = self.controlled_window('--baton', 1, join=env)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490201))
        title('Click or type')
        key('z')
        self.assertEqual(record(), (26, 1, 1))
        peer.sendall(baton_state(2, 1))
        self.assertEqual(record(), (26, 2, 2))
        self.assertEqual(record(), (19, 0, 1))
        self.assertEqual(record(), (17, 0, 29))
        self.assertEqual(record(), (18, 0, 29))
        tag = (1 << 47) + 77
        peer.sendall(video_frame(env, 'lime', tag))
        trace = folder / f'viewer-{view.pid}.log'
        eventually(lambda: f'P {tag} ' in trace.read_text())
        rows = [line.split() for line in trace.read_text().splitlines()]
        self.assertEqual([row[0] for row in rows], ['P', 'K', 'P'])
        self.assertEqual(len(rows[1]), 2)
        sent = int(rows[1][1])
        self.assertLessEqual(int(rows[0][-1]), sent)
        timeline = [sent, *map(int, rows[2][2:])]
        self.assertEqual(len(timeline), 4)
        self.assertEqual(timeline, sorted(timeline))

    @unittest.skipUnless(shutil.which('wtype'), 'Needs wtype')
    def test_baton_first_chord_does_not_leave_shift_held(self):
        peer, _, _, _, record, title, env, _ = self.controlled_window('--baton', 1)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490201))
        for epoch, down, up in [(1, ['-P', 'Shift_L'], ['-p', 'Shift_L']),
                                (3, ['-M', 'shift'], ['-m', 'shift'])]:
            title('Click or type')
            subprocess.run(['wtype', *down, '-k', 'a', *up, '-k', 'b'], env=env, check=True, timeout=3)
            self.assertEqual(record(), (26, epoch, 1))
            peer.sendall(baton_state(epoch + 1, 1))
            self.assertEqual(record(), (26, epoch + 1, 2))
            self.assertEqual(record(), (19, 0, 1))
            if epoch == 1:
                expected = [(17, 225), (17, 4), (18, 4), (18, 225)]
            else:
                expected = [(17, 225), (17, 4), (18, 225), (18, 4)]
            for action, usage in [*expected, (17, 5), (18, 5)]:
                self.assertEqual(record(), (action, 0, usage))
            peer.sendall(baton_state(epoch + 2, 0))
            self.assertEqual(record(), (19, 0, 0))

    @unittest.skipUnless(shutil.which('wtype'), 'Needs wtype')
    def test_baton_does_not_replay_on_late_or_unrelated_grant(self):
        peer, _, _, key, record, title, _, _ = self.controlled_window('--baton', 1)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490201))
        title('Click or type')
        key('a')
        self.assertEqual(record(), (26, 1, 1))
        # Skip the reply to this Take, as when another holder preempts it.
        peer.sendall(baton_state(3, 1))
        self.assertEqual(record(), (26, 3, 2))
        self.assertEqual(record(), (19, 0, 1))
        peer.sendall(baton_state(4, 0))
        self.assertEqual(record(), (19, 0, 0))
        title('Click or type')
        key('b')
        self.assertEqual(record(), (26, 4, 1))
        for _ in range(2):
            self.assertEqual(record(include_reports=True)[0], 6)
        peer.sendall(baton_state(5, 1))
        self.assertEqual(record(), (26, 5, 2))
        self.assertEqual(record(), (19, 0, 1))
        key('c')
        self.assertEqual(record(), (17, 0, 6))
        self.assertEqual(record(), (18, 0, 6))

    def desktop_toolbar(self, mask):
        actions, child = (self.enterContext(sock) for sock in socket.socketpair())
        peer, _, _, key, record, title, env, cursor = self.controlled_window(
            '--dynamic', mask, pointer=True, SCREENFERRY_ACTIONS_FD=child)
        child.close()
        # A desktop selects its own roles without a window grant or an acknowledgement.
        peer.sendall(struct.pack('>IQ', 0, 0x5346490200 | mask))
        self.assertEqual(record(), (19, 0, mask))
        return actions, key, record, title, cursor, peer, env

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    @unittest.skipUnless(shutil.which('wtype'), 'Needs wtype')
    def test_desktop_toolbar_projects_video_and_pauses_only_guest_input(self):
        actions, key, record, title, cursor, _, _ = self.desktop_toolbar(3)
        actions.settimeout(3)
        client = title('Demo')['window_rect']
        mid, height = client['width'] // 2, client['height']

        def click_center(y):
            cursor(mid, y)
            while True:
                action, coords, value = record()
                for axis in (coords >> 16, coords & 0xffff):
                    self.assertAlmostEqual(axis, 32768, delta=256)
                if action != 0:
                    break
            self.assertEqual((action, value), (1, 0))
            self.assertEqual(record(), (2, coords, 0))

        click_center((height + 44) // 2)
        cursor(-222)  # The overlay no longer reserves image space.
        click_center(height // 2)
        cursor(-222)
        cursor(20, 22, drag_to=(20, -22))
        click_center((height - 44) // 2)
        cursor(-98, -22)
        self.assertEqual(record(), (19, 0, 0))

        key('a')
        cursor(mid, height // 2)
        cursor(-470, -22)  # Clipboard is disabled, Mediaferry is still local.
        cursor(-324, -22)
        self.assertEqual(actions.recv(1), b'M')
        actions.sendall(b'm')
        cursor(-98, -22)
        self.assertEqual(record(), (19, 0, 3))  # No paused input or baton request.
        for name, usage in [('F8', 65), ('F9', 66)]:
            key(name)
            self.assertEqual(record(), (17, 0, usage))
            self.assertEqual(record(), (18, 0, usage))
        cursor(-470, -22)
        self.assertEqual(actions.recv(1), b'C')
        actions.sendall(b'+')
        cursor(-98, -22)
        self.assertEqual(record(), (19, 0, 0))  # No local gesture reached Windows.

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_fit_desktop_is_one_click_and_uses_the_unobstructed_drawable(self):
        actions, _, record, title, click, peer, env = self.desktop_toolbar(2)
        actions.settimeout(3)

        def request(width, height):
            click(-864)
            self.assertEqual(actions.recv(5, socket.MSG_WAITALL), struct.pack('>cHH', b'D', width, height))
            self.assertEqual(record(), (5, (0xe000 | width) << 16 | 0xe000 | height, 3))

        client = title('Demo')['window_rect']
        request(client['width'] & ~1, (client['height'] - 44) & ~1)
        # No second operation while a fragmented actual-mode reply is pending.
        actions.sendall(b'D\x07')
        click(-864)
        actions.sendall(b'\x80\x04\x38')
        click(-748)
        eventually(lambda: title('Demo')['fullscreen_mode'])
        peer.sendall(video_frame(env, 'lime', 12346))
        eventually(lambda: subprocess.check_output(
            ['grim', '-g', '640,360 1x1', '-t', 'ppm', '-'], env=env, timeout=3)[-2] > 225)
        request(1280, 720 - 44)
        actions.sendall(b'u')
        click(-222)
        request(1280, 720)
        actions.sendall(b'-')
        click(-945)  # Cycle desktop Fit scale to 75%.
        request((1280 * 75 // 100) & ~1, (720 * 75 // 100) & ~1)
        actions.sendall(b'-')
        click(-945)  # 50%
        click(-945)  # Back to 100%
        request(1280, 720)
        actions.sendall(b'-')
        click(-98)
        self.assertEqual(record(), (19, 0, 0))  # No Windows input or app Fit record.
        click(-864)
        click(-324)
        self.assertEqual(actions.recv(1), b'M', 'Paused controls must not resize the desktop')

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_desktop_toolbar_mouse_only_resumes_without_keyboard_or_clipboard(self):
        actions, _, record, title, cursor, peer, env = self.desktop_toolbar(2)
        cursor(-470)
        cursor()
        self.assertEqual(record(), (19, 0, 0))
        with self.assertRaises(BlockingIOError):
            actions.recv(1, socket.MSG_DONTWAIT)
        cursor()
        self.assertEqual(record(), (19, 0, 2))
        cursor()
        self.assertEqual(record(), (19, 0, 0))
        cursor(-748)  # Fullscreen, not the app viewer's remote Fit.
        eventually(lambda: title('Input paused')['fullscreen_mode'])
        # Sway updates its tree before SDL has processed the new geometry.
        # Wait for a fresh presentation; pausing input must leave video live.
        peer.sendall(video_frame(env, 'lime', 12346))
        def green():
            ppm = subprocess.check_output(['grim', '-g', '640,360 1x1', '-t', 'ppm', '-'], env=env, timeout=3)
            return ppm[-2] > 225
        eventually(green)
        cursor()
        self.assertEqual(record(), (19, 0, 2))

    def controlled_toolbar(self, mask):
        actions, child = (self.enterContext(sock) for sock in socket.socketpair())
        peer, _, _, _, record, title, env, cursor = self.controlled_window(
            '--baton', mask, pointer=True, SCREENFERRY_ACTIONS_FD=child)
        child.close()
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490200 | mask))
        title('Click or type')
        cursor(-470)  # Send clipboard while watching.
        self.assertEqual(record(include_reports=True)[0], 6, 'Disabled clipboard must not claim control')
        title('Click or type')
        cursor()  # Take is a barrier for the preceding click.
        self.assertEqual(record(), (26, 1, 1))
        with self.assertRaises(BlockingIOError):
            actions.recv(1, socket.MSG_DONTWAIT)
        peer.sendall(baton_state(2, 1))
        self.assertEqual(record(), (26, 2, 2))
        self.assertEqual(record(), (19, 0, mask))
        return actions, record, title('You have control'), env, cursor

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_toolbar_mouse_only_cannot_send_clipboard(self):
        actions, record, _, _, cursor = self.controlled_toolbar(2)
        cursor(-470)
        cursor()
        self.assertEqual(record(), (19, 0, 0))
        self.assertEqual(record(), (26, 2, 0))
        with self.assertRaises(BlockingIOError):
            actions.recv(1, socket.MSG_DONTWAIT)

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_toolbar_dock_hide_reveal_and_local_actions(self):
        actions, record, node, env, cursor = self.controlled_toolbar(3)
        actions.settimeout(3)
        rect, client = node['rect'], node['window_rect']
        mid, height = client['width'] // 2, client['height']
        region = f"{rect['x'] + client['x'] + mid},{rect['y'] + client['y']} 1x{height}"

        def column():
            ppm = subprocess.check_output(['grim', '-g', region, '-t', 'ppm', '-'], env=env, timeout=3)
            return list(struct.iter_unpack('BBB', ppm.split(b'\n255\n', 1)[1]))

        initial = column()
        red = initial[height // 2]
        self.assertNotEqual(initial[22], red)
        self.assertEqual(initial[-22], red)
        cursor(-470)
        self.assertEqual(actions.recv(1), b'C')
        actions.sendall(b'+')

        cursor(20, 22, drag_to=(20, -22))
        pinned = eventually(lambda: (c := column())[22] == red and c[-22] != red and c)
        cursor(-222, -22)  # Unpin, then move away.
        cursor(mid, height // 2, hover=True)
        hidden = eventually(lambda: (c := column())[-22] == red and c[-7] != red and c)
        # The lime stripe in the guest must move when space is reclaimed,
        # but stay in exactly the same place while the overlay is visible.
        self.assertNotEqual(hidden[44:-44], pinned[44:-44])
        cursor(mid, -7, hover=True)
        revealed = eventually(lambda: (c := column())[-22] != red and c)
        self.assertEqual(revealed[44:-44], hidden[44:-44])
        cursor(-324, -22)
        self.assertEqual(actions.recv(1), b'M')
        actions.sendall(b'm')
        cursor(-222, -22)  # Pin again.
        eventually(lambda: column()[44:-44] == pinned[44:-44])

        cursor(-98, -22)  # Only the move away from the strip may reach Windows.
        event = record()
        if event[0] == 0:
            for axis in (event[1] >> 16, event[1] & 0xffff):
                self.assertAlmostEqual(axis, 32768, delta=256)
            event = record()
        self.assertEqual(event, (19, 0, 0))
        self.assertEqual(record(), (26, 2, 0))

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_toolbar_fit_uses_physical_drawable_only_on_click(self):
        for scale in (1, 2):
            with self.subTest(scale=scale):
                peer, _, _, _, record, title, env, cursor = self.controlled_window(
                    '--baton', 3, pointer=True, logical=True)

                def sway(command):
                    subprocess.run(['swaymsg', command], env=env, check=True, timeout=3, stdout=subprocess.DEVNULL)

                def resize(w, h, caption, color, channel):
                    sway(f'output * mode --custom {w * scale}x{h * scale} scale {scale}')
                    eventually(lambda: (client := title(caption)['window_rect'])
                               and (client['width'], client['height']) == (w, h))
                    # Sway can publish new geometry before SDL has switched
                    # scale. Click only after a new picture has been presented.
                    peer.sendall(video_frame(env, color, 12346 + channel))
                    def presented():
                        ppm = subprocess.check_output(['grim', '-s', '1', '-g', f'{w//2},{h//2} 1x1',
                                                       '-t', 'ppm', '-'], env=env, timeout=3)
                        return ppm[-3 + channel] > 225
                    eventually(presented)

                def fit(w, h, *, pinned, oversize=False, percent=100):
                    cursor(-481)
                    width = 0x8000 | ((w * scale * percent // 100) & ~1)
                    height = ((h - (44 if pinned else 0)) * scale * percent // 100) & ~1
                    if oversize:
                        height |= 0x8000
                    self.assertEqual(record(), (5, (width << 16) | height, 2))

                def guest_click(x, y):
                    cursor(x, y)
                    event = record()
                    while event[0] == 0:
                        event = record()
                    self.assertEqual((event[0], event[2]), (1, 0))
                    self.assertEqual(record(), (2, event[1], 0))

                peer.sendall(baton_state(1, 3) + struct.pack('>IQ', 0, 0x5346490203))
                caption = 'Another viewer has control'
                title(caption)
                sway('border none')
                eventually(lambda: (n := title(caption))['rect']['y'] == 0 and n['border'] == 'none')
                resize(901, 563, caption, 'lime', 1)
                cursor(-524)  # Scale alone must not take control.
                self.assertEqual(record(include_reports=True)[0], 6)
                cursor(-481)  # Explicit Fit requests control, not a guest click.
                self.assertEqual(record(), (26, 1, 1))
                peer.sendall(baton_state(2, 1))
                self.assertEqual(record(), (26, 2, 2))
                self.assertEqual(record(), (19, 0, 3))
                title('You have control')
                width = 0x8000 | ((901 * scale * 75 // 100) & ~1)
                height = (519 * scale * 75 // 100) & ~1
                self.assertEqual(record(), (5, (width << 16) | height, 2))
                guest_click(450, 303)  # No duplicate Fit or leaked toolbar input.
                cursor(-524)
                fit(901, 563, pinned=True, percent=50)
                cursor(-524)  # Return to native pixels.
                fit(901, 563, pinned=True)  # Wait for SDL to handle the click before resizing.

                resize(947, 607, 'You have control', 'blue', 2)
                # An ordinary guest click is a barrier: the resize emits no Fit.
                guest_click(947 // 2, (607 + 44) // 2)

                cursor(-188)  # Unpin without moving the strip from the top.
                cursor(-685)  # Toggle Oversize; checking it alone emits no Fit.
                guest_click(947 // 2, 607 // 2)
                cursor(947 // 2, 7, hover=True)  # Reveal if the overlay collapsed.
                fit(947, 607, pinned=False, oversize=True)
                cursor(-685)  # Uncheck; the next explicit Fit is safe again.
                fit(947, 607, pinned=False)
                cursor(-82)
                self.assertEqual(record(), (19, 0, 0))  # No extra Fit or leaked button event.
                self.assertEqual(record(), (26, 2, 0))

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_auto_fit_both_tiles_without_transferring_focus_or_ownership(self):
        left, _, _, _, read_left, title, env, click = self.controlled_window('--baton', 3, pointer=True)

        def sway(command):
            subprocess.run(['swaymsg', command], env=env, check=True, timeout=3, stdout=subprocess.DEVNULL)

        def grant(peer, record):
            peer.sendall(baton_state(1, 1) + struct.pack('>IQ', 0, 0x5346490203))
            self.assertEqual(record(), (26, 1, 2))
            self.assertEqual(record(), (19, 0, 3))

        def fit(record, width, height, *, background=False):
            if background:
                self.assertEqual(record(), (19, 0, 2))  # Only the selected mouse role.
            self.assertEqual(record(), (5, ((0x8000 | width) << 16) | height, 2))
            if background:
                self.assertEqual(record(), (19, 0, 0))  # No keyboard or pointer lease left behind.

        sway('focus_follows_mouse no; default_border none; border none; split h; seat seat0 cursor set 20 22')
        eventually(lambda: title('')['window_rect']['width'] == 1280)
        grant(left, read_left)
        title('You have control')
        click(-869)
        fit(read_left, 1280, 720 - 44)
        click(-800)  # No viewer resize: the new percentage alone must trigger Auto Fit.
        fit(read_left, 960, 506)

        right, _, _, _, read_right, focused, _, toggle = self.controlled_window(
            '--baton', 3, pointer=True, join=env)
        grant(right, read_right)
        self.assertEqual(read_left(), (19, 0, 0))
        fit(read_left, 480, 474, background=True)
        self.assertEqual(focused('You have control')['window_rect']['width'], 640)
        toggle(150, 66)
        fit(read_right, 640, 720 - 88)

        # One drag, several layouts. Only the final drawable of each tile
        # may resize Windows. The narrow tile now needs three toolbar rows.
        sway('resize set width 680 px; resize set width 708 px; resize set width 760 px')
        eventually(lambda: focused('You have control')['window_rect']['width'] == 760)
        fit(read_left, 390, 440, background=True)
        fit(read_right, 760, 720 - 88)
        self.assertEqual(focused('You have control')['window_rect']['width'], 760)

        # Revocation during the settle period cancels both pending requests.
        sway('resize set width 720 px')
        left.sendall(baton_state(2, 3))
        right.sendall(baton_state(2, 3))
        self.assertEqual(read_right(), (19, 0, 0))
        focused('Another viewer has control')
        for record in (read_left, read_right):
            for _ in range(2):
                self.assertEqual(record(include_reports=True)[0], 6, 'Resize must not claim or rearm control')

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_auto_fit_fullscreen_pin_and_opt_out(self):
        peer, _, _, _, record, title, env, click = self.controlled_window('--baton', 3, pointer=True)
        peer.sendall(baton_state(1, 1) + struct.pack('>IQ', 0, 0x5346490203))
        self.assertEqual(record(), (26, 1, 2))
        self.assertEqual(record(), (19, 0, 3))
        client = title('You have control')['window_rect']
        click(-869)
        self.assertEqual(record(), (5, ((0x8000 | client['width']) << 16) | (client['height'] - 44), 2))
        click(-222)
        self.assertEqual(record(), (5, ((0x8000 | client['width']) << 16) | client['height'], 2))
        subprocess.run(['swaymsg', 'fullscreen enable'], env=env, check=True, timeout=3, stdout=subprocess.DEVNULL)
        self.assertEqual(record(), (5, (0x8500 << 16) | 720, 2))
        click(640, 7, hover=True)
        click(-869)
        subprocess.run(['swaymsg', 'fullscreen disable'], env=env, check=True, timeout=3, stdout=subprocess.DEVNULL)
        eventually(lambda: not title('You have control')['fullscreen_mode'])
        for _ in range(2):
            self.assertEqual(record(include_reports=True)[0], 6, 'Disabling Auto Fit must cancel pending sizing')

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_fit_cancels_on_focus_loss_before_grant(self):
        peer, _, workspace, _, record, title, _, click = self.controlled_window('--baton', 2, pointer=True)
        peer.sendall(baton_state(1, 0) + struct.pack('>IQ', 0, 0x5346490202))
        title('Click or type')
        click(-728)
        self.assertEqual(record(), (26, 1, 1))
        workspace(2)
        workspace(1)
        peer.sendall(baton_state(2, 1))
        self.assertEqual(record(), (26, 2, 2))
        self.assertEqual(record(), (19, 0, 2))
        title('You have control')
        click(-98)
        self.assertEqual(record(), (19, 0, 0), 'Fit must not survive focus loss')
        self.assertEqual(record(), (26, 2, 0))

    @unittest.skipUnless(shutil.which('wayland-scanner') and shutil.which('cc'), 'Needs Wayland seat tools')
    def test_baton_toolbar_fit_requires_mouse_role(self):
        peer, _, _, _, record, title, _, cursor = self.controlled_window('--baton', 1, pointer=True)
        peer.sendall(baton_state(1, 1) + struct.pack('>IQ', 0, 0x5346490201))
        self.assertEqual(record(), (26, 1, 2))
        self.assertEqual(record(), (19, 0, 1))
        wide = title('You have control')['window_rect']['width'] >= 1180
        cursor(-800 if wide else -524)
        cursor(-728 if wide else -481)
        cursor(-98 if wide else -82)
        self.assertEqual(record(), (19, 0, 0))
        self.assertEqual(record(), (26, 1, 0))

    @unittest.skipUnless(shutil.which('wtype'), 'Needs wtype')
    def test_baton_preserves_order_and_only_arms_selected_roles(self):
        peer, view, _, key, record, title, _, _ = self.controlled_window('--baton', 2)
        peer.sendall(baton_state(1, 0))
        title('Checking control')
        os.set_blocking(view.stderr.fileno(), False)
        self.assertNotIn(b'READY', view.stderr.read() or b'')
        peer.sendall(struct.pack('>IQ', 0, 0x5346490202))
        title('Click or type')
        key('a')
        key('F8')
        self.assertEqual(record(include_reports=True)[0], 6, 'Mouse-only windows must ignore typing')
        peer.sendall(baton_state(2, 0) + baton_state(3, 3))
        title('Another viewer')
        # Older APPS3 servers can grant control without a local request.
        peer.sendall(baton_state(4, 1))
        self.assertEqual(record(), (26, 4, 2))
        self.assertEqual(record(), (19, 0, 2))
        # A release and reacquisition can arrive as a single new grant.
        peer.sendall(baton_state(0x3fffffff, 1))
        self.assertEqual(record(), (19, 0, 0))
        self.assertEqual(record(), (26, 0x3fffffff, 2))
        self.assertEqual(record(), (19, 0, 2))
        key('a')
        key('F9')
        self.assertEqual(record(include_reports=True)[0], 6, 'Mouse-only windows must ignore F9 too')
        title('You have control')

    @unittest.skipUnless(receiver.VIEWER.is_file() and shutil.which('ffmpeg'), 'Needs host/build-receiver and ffmpeg')
    def test_baton_rejects_unordered_states_and_wrong_offers(self):
        env = dict(os.environ, SDL_VIDEODRIVER='dummy', SCREENFERRY_HEVC='off')
        frame = video_frame(env, 'red')
        offer = struct.pack('>IQ', 0, 0x5346490201)
        busy = baton_state(2, 3)
        for messages in (offer, busy + struct.pack('>IQ', 0, 0x5346490203), baton_state(0, 1),
                         baton_state(1, 2), busy + offer + baton_state(2, 1), busy + offer + baton_state(1, 1)):
            peer, child = socket.socketpair()
            with self.subTest(wire=messages.hex()), peer, child, subprocess.Popen(
                    [receiver.VIEWER, 'App', '--fleet', '1', '--baton'], env=env, stdin=child,
                    stdout=child, stderr=subprocess.PIPE) as view:
                child.close()
                peer.settimeout(4)
                try:
                    with peer.makefile('rb') as stream:
                        self.assertEqual(stream.read(5)[0], 6)
                        peer.sendall(struct.pack('>4sHHB', b'DCS6', 640, 360, 100))
                        self.assertEqual(stream.read(1), b'Y')
                        peer.sendall(frame)
                        self.assertEqual(stream.read(1), b'R')
                        peer.sendall(messages)
                        self.assertNotEqual(view.wait(timeout=3), 0)
                        self.assertEqual(stream.read(), b'')
                        self.assertRegex(view.stderr.read(), b'Invalid window control update|Fleet input permissions changed')
                finally:
                    if view.poll() is None:
                        view.kill()

    @unittest.skipUnless(shutil.which('wtype'), 'Needs wtype')
    def test_watch_waits_for_explicit_grant_and_disarms_before_continue(self):
        peer, view, workspace, key, record, title, _, _ = self.controlled_window('--show', 3)

        def control(state):
            peer.sendall(struct.pack('>IQ', 0, 0x5346435400 + state))

        control(0)
        peer.sendall(struct.pack('>IQ', 0, 0x5346490203))
        title('Watching')
        key('a')
        key('F8')
        self.assertEqual(record(), (26, 0, 1))  # No select or key while watching.
        key('b')
        control(3)
        title('Another viewer')
        key('F8')
        self.assertEqual(record(), (26, 0, 1))  # No speculative input pending a grant.
        control(1)
        self.assertEqual(record(), (19, 0, 3))
        key('a')
        self.assertEqual(record(), (17, 0, 4))
        self.assertEqual(record(), (18, 0, 4))
        workspace(2)
        self.assertEqual(record(), (19, 0, 0))
        workspace(1)
        self.assertEqual(record(), (19, 0, 3))
        key('F9')
        self.assertEqual(record(), (19, 0, 0))
        self.assertEqual(record(), (26, 0, 0))
        control(0)
        title('Watching')
        key('a')
        control(2)
        title('Agent paused')
        key('F9')
        self.assertEqual(record(), (26, 0, 0))
        control(1)  # Cannot grant control spontaneously after a disconnect.
        self.assertNotEqual(view.wait(timeout=3), 0)
        self.assertIn(b'Unexpected control grant', view.stderr.read())

    def test_hidden_app_does_not_expose_previous_frame_while_resuming(self):
        env, center, frame, workspace = self.visibility_desktop()
        header = struct.pack('>HHff', 640, 360, 1., 1.)

        def pair(kind=socket.SOCK_STREAM):
            return tuple(self.enterContext(sock) for sock in socket.socketpair(socket.AF_UNIX, kind))

        control, child = pair(socket.SOCK_SEQPACKET)
        control.settimeout(5)
        remote, view = pair()
        env['SCREENFERRY_CONTROL_FD'] = str(child.fileno())
        viewer = self.enterContext(subprocess.Popen([receiver.VIEWER, 'App', '--window', '0'], env=env,
                                   pass_fds=[child.fileno()], stdin=view, stdout=view, stderr=subprocess.DEVNULL))
        self.addCleanup(viewer.terminate)
        child.close()
        view.close()
        remote.sendall(header + frame('red'))
        eventually(lambda: center()[0] > 225)
        workspace(2)
        self.assertEqual(control.recv(1), b'P')
        workspace(1)
        self.assertEqual(control.recv(1), b'R')
        self.assertEqual(center(), bytes(3))
        resumed, view = pair()
        socket.send_fds(control, [b'V'], [view.fileno()])
        view.close()
        self.assertEqual(center(), bytes(3))
        resumed.sendall(header + frame('lime'))
        eventually(lambda: center()[1] > 225)

    def test_hidden_fleet_keeps_lease_and_only_reports_latest_visible_picture(self):
        env, center, frame, workspace = self.visibility_desktop()
        peer, video = (self.enterContext(sock) for sock in socket.socketpair())
        viewer = self.enterContext(subprocess.Popen([receiver.VIEWER, 'VM', '--fleet', '0', '--dynamic'],
                                   env=env, stdin=video, stdout=video, stderr=subprocess.DEVNULL))
        self.addCleanup(viewer.terminate)
        video.close()
        peer.settimeout(4)
        stream = self.enterContext(peer.makefile('rb'))

        def record():
            return struct.unpack('>BIH', stream.read(7))

        self.assertEqual(stream.read(5)[0], 6)
        peer.sendall(struct.pack('>4sHHB', b'DCS6', 640, 360, 100))
        self.assertEqual(stream.read(1), b'Y')
        peer.sendall(frame('red'))
        self.assertEqual(stream.read(1), b'R')
        peer.sendall(struct.pack('>IQ', 0, 0x5346460100))
        self.assertEqual(record(), (12, 0, 0))
        eventually(lambda: center()[0] > 225)
        workspace(2)
        # Three one-second reports span the compositor visibility grace.
        for _ in range(3):
            self.assertEqual(record()[0], 6)
        peer.sendall(frame('blue', 20001) + frame('lime', 20002) + struct.pack('>IQI', 4, 4, 77))
        for _ in range(4):
            op, tag, value = record()
            if op == 12:
                self.assertEqual((tag, value), (77, 0))
                break
            self.assertEqual(op, 6)
        else:
            self.fail('Hidden lease stopped answering pings')
        self.assertEqual(record()[0], 6, 'Hidden frame incorrectly acknowledged')
        workspace(1)
        eventually(lambda: center()[1] > 225)
        self.assertEqual(record()[:2], (13, 20002))
        workspace(2)
        for _ in range(3):
            self.assertEqual(record()[0], 6)
        peer.sendall(frame('blue', 20003) + struct.pack('>IQ', 0, 1))
        self.assertNotEqual(viewer.wait(timeout=3), 0, 'A hidden lease must honor revocation')


def exercise_viewer(viewer, stream, allowed, target, resize):
    viewer.sendall(b'OK\n')
    with viewer.makefile('rb') as lane:
        def block():
            size, = struct.unpack('>I', lane.read(4))
            assert 0 < size <= 32 * 1024 * 1024
            return lane.read(size)

        def call(op, **args):
            payload = json.dumps(dict(op=op, **args)).encode()
            viewer.sendall(struct.pack('>I', len(payload)) + payload)
            return json.loads(block())

        def snapshot():
            reply = call('screenshot')
            assert reply.get('clickable') is bool(allowed), reply
            w, h = (640, 360) if target == 'windows' else (320, 240)
            assert (reply['width'], reply['height']) == (w, h)
            png = block()
            assert png[:8] == b'\x89PNG\r\n\x1a\n' and struct.unpack('>II', png[16:24]) == (w, h)
            return dict(screenshot_id=reply['screenshot_id'], x=w - 1, y=h - 1), png

        def next_input():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                action, x, y, value = struct.unpack('>BHHH', stream.read(7))
                if action not in (0, 6, 13):
                    return action, x, y, value
            raise AssertionError('Missing viewer input')

        old, png = snapshot()
        if not allowed:
            assert 'error' in call('click', **old)
            return
        if target == 'linux':
            rgb = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', '-', '-pix_fmt', 'rgb24',
                                           '-f', 'rawvideo', '-'], input=png, timeout=3)
            assert rgb[2] > 240 and rgb[-1] > 240 and max(rgb[:2]) < 10
            for x in (True, 320, -1, 1.0):
                assert 'error' in call('click', **dict(old, x=x))
                assert 'error' in call('click', **old)
                old, _ = snapshot()
        current, _ = snapshot()
        assert 'error' in call('click', **old)
        assert call('click', **current) == {'ok': True}
        assert 'error' in call('click', **current)
        assert next_input() == (1, 65535, 65535, 0)
        assert next_input() == (2, 65535, 65535, 0)
        stale, _ = snapshot()
        if target == 'windows':
            # Returning to the same dimensions must not re-arm an old shot.
            resize()
            for _ in range(3):
                action, count, _, _ = struct.unpack('>BHHH', stream.read(7))
                if action == 6 and count:
                    break
            else:
                raise AssertionError('Missing resized picture')
        else:
            for workspace, mask in ((2, 0), (1, allowed)):
                subprocess.run(['swaymsg', 'workspace', str(workspace)], check=True, stdout=subprocess.DEVNULL)
                assert next_input() == (19, 0, 0, mask)
        assert 'error' in call('click', **stale)


def exercise_low_bandwidth(panel, pump):
    assert not panel.low_bandwidth.get_visible() and not panel.text_clarity.get_visible()
    panel.kind.set_active_id('windows')
    assert panel.low_bandwidth.get_visible() and not panel.low_bandwidth.get_active()
    assert panel.text_clarity.get_visible() and not panel.text_clarity.get_active()
    panel.text_clarity.clicked()
    panel.low_bandwidth.clicked()
    assert not panel.text_clarity.get_active()
    panel.host.set_text('fleet')
    panel.domain.set_text('vm')
    with patch.object(receiver, 'connect') as connect:
        panel.action.clicked()
        eventually(lambda: panel.cancel is None, pump)
        assert connect.call_args.kwargs['low_bandwidth']
        panel.low_bandwidth.clicked()
        panel.text_clarity.clicked()
        assert not panel.low_bandwidth.get_active()
        panel.action.clicked()
        eventually(lambda: panel.cancel is None, pump)
        assert not connect.call_args.kwargs['low_bandwidth'] and connect.call_args.kwargs['text_clarity']
        assert not panel.text_clarity.get_active()

    panel.kind.set_active_id('fleet-windows')
    panel.fleet_host.set_text(HOST)
    panel.workspace.set_text('desk')
    panel.low_bandwidth.set_active(True)
    panel.use.set_active_id('mouse')
    assert not panel.low_bandwidth.get_visible()
    panel.use.set_active_id('display')
    assert panel.low_bandwidth.get_visible() and not panel.low_bandwidth.get_active()
    panel.low_bandwidth.set_active(True)
    with patch.object(receiver, 'connect_fleet') as connect:
        panel.action.clicked()
        eventually(lambda: panel.cancel is None, pump)
        assert connect.call_args.kwargs['low_bandwidth'] and connect.call_args.kwargs['reconnect']
        panel.text_clarity.clicked()
        panel.action.clicked()
        eventually(lambda: panel.cancel is None, pump)
        assert connect.call_args.kwargs['text_clarity'] and not panel.text_clarity.get_active()

    panel.kind.set_active_id('windows-app')
    panel.fleet_host.set_text(HOST)
    panel.workspace.set_text('desk')
    assert panel.low_bandwidth.get_visible() and not panel.low_bandwidth.get_active()
    panel.low_bandwidth.set_active(True)
    with patch.object(receiver, 'app_windows', return_value=[dict(id='1' * 32, app='Editor', title='')]), \
            patch.object(receiver, 'connect_app') as connect:
        panel.action.clicked()
        eventually(lambda: panel.app_row.get_visible(), pump)
        for expected in (True, False):
            panel.app_list.set_active(1)
            panel.action.clicked()
            eventually(lambda: not panel.app_views, pump)
            assert connect.call_args.kwargs['low_bandwidth'] is expected
        panel.app_list.set_active(1)
        assert panel.inputs.get_visible() and panel.clip_box.get_visible()
        panel.clipboard.set_active(False)
        panel.keyboard.set_active(False)
        panel.mouse.set_active(False)
        assert panel.text_clarity.get_visible()
        panel.text_clarity.clicked()
        panel.action.clicked()
        eventually(lambda: not panel.app_views, pump)
        assert not connect.call_args.kwargs.get('show') and not connect.call_args.kwargs['clipboard']
        assert connect.call_args.kwargs['text_clarity'] and not panel.text_clarity.get_active()
        assert connect.call_args.args[4:6] == (False, False)

    panel.text_clarity.clicked()
    panel.direct.set_active(True)
    assert not panel.low_bandwidth.get_visible() and not panel.low_bandwidth.get_active()
    assert not panel.text_clarity.get_visible() and not panel.text_clarity.get_active()
    panel.direct.set_active(False)
    for kind in ('macos-app', 'macos', 'fleet', 'linux'):
        panel.kind.set_active_id(kind)
        assert not panel.low_bandwidth.get_visible() and not panel.text_clarity.get_visible()


def exercise():
    # Run in a child so GTK cannot reuse an existing GDK connection.
    if os.environ['XDG_RUNTIME_DIR'] != os.environ['HOME'] or os.environ['WLR_BACKENDS'] != 'headless':
        raise RuntimeError('Private headless compositor required')
    import gi
    gi.require_version('Gtk', '3.0')
    from gi.repository import GLib, Gtk
    from receive_panel import ReceivePanel

    def pump():
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def picture(size):
        return subprocess.check_output(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=blue:s=' + size,
                                        '-frames:v', '1', '-c:v', 'libx264', '-tune', 'zerolatency', '-f', 'h264', '-'])

    frame, wide = picture('320x240'), picture('640x360')
    cert, key = Path.home() / 'test.crt', Path.home() / 'test.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                    '-nodes', '-subj', '/CN=' + HOST, '-addext', 'subjectAltName=DNS:' + HOST, '-days', '1',
                    '-keyout', key, '-out', cert], check=True, stderr=subprocess.DEVNULL)
    os.environ['SSL_CERT_FILE'] = str(cert)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    status_metric = threading.Event()

    def serve(allowed, target, resume, check_viewer=False):
        def accept():
            peer, _ = listener.accept()
            peer.settimeout(5)
            return ctx.wrap_socket(peer, server_side=True)

        def expect(peer, payload):
            with peer.makefile('rb') as stream:
                actual = stream.read(len(payload))
                assert actual == payload, (actual, payload)

        def packet(tag, data=b''):
            return struct.pack('>IQ', len(data), tag) + data

        with accept() as control:
            display = b'display,resume' if resume else b'display'
            inputs = b',keyboard,mouse' if allowed else b''
            expect(control, b'TAILNET CONTROL desk ' + target.encode() + b' ' + display + inputs + b'\n')
            control.sendall(b'PROBE ' + b'a' * 32 + b'\n')
            with accept() as probe:
                expect(probe, b'TAILNET DATA desk ' + target.encode() + b' ' + b'a' * 32 + b'\n')
                proof = b'PROOF ' + b'b' * 32 + b'\n'
                probe.sendall(proof)
                expect(control, proof)
                control.sendall(b'READY\n')
            expect(control, b'REQUEST\n')
            control.sendall(b'START ' + b'c' * 32 + b'\n')
            with accept() as data:
                expect(data, b'TAILNET DATA desk ' + target.encode() + b' ' + b'c' * 32 + b'\n')
                data.sendall(b'OK\n')
                with data.makefile('rb') as stream:
                    version, w, h = struct.unpack('>BHH', stream.read(5))
                    assert version == 6 and w >= 320 and h >= 240
                    data.sendall(struct.pack('>4sHHB', b'DCS6', 320, 240, 100))
                    assert stream.read(1) == b'Y'
                    data.sendall(packet(0) + packet(12345, frame))
                    assert stream.read(1) == b'R'
                    offer = packet(0x5346490200 | allowed) if allowed else b''
                    if allowed == 1:
                        # The receiver closes on this offer. Sending another TLS
                        # record past it can turn the expected EOF into a reset.
                        data.sendall(offer)
                        assert not stream.read(1), 'Input sent after a mismatched offer'
                        return
                    if target == 'windows':
                        # VM sends only stats, never opts in to delivery reports.
                        resize = struct.pack('>IHHHH', 0, 640, 360, 640, 360)
                        data.sendall(offer + resize + packet(12346, wide))
                    else:
                        data.sendall(offer + packet(0x5346460100))
                        data.sendall(packet(4, b'abcd') + packet(0x123456789a, frame))
                    observed = set()
                    expected = {6, 17, 18, 19} if allowed else {6}
                    if target == 'linux':
                        expected.update([12, 13])
                    while not expected <= observed:
                        msg = stream.read(7)
                        assert len(msg) == 7, observed
                        action, tag, value = struct.unpack('>BIH', msg)
                        if target == 'windows':
                            assert action not in (12, 13), 'Unsolicited feedback on VM console'
                            if action == 6 and 6 not in observed:
                                # The first report covers both pictures. Later
                                # intervals on this static desktop have zero.
                                assert tag >> 16 >= 2, 'Missing resized VM picture'
                        if not allowed:
                            assert action in expected, 'Unrequested input on a view-only display'
                        if action == 12 and tag == 0:
                            continue
                        if action == 12:
                            assert tag == 0x61626364 and value == 0
                        if action == 13:
                            assert tag == 0x3456789a
                        if action in (17, 18):
                            assert 19 in observed and tag == 0 and 4 <= value <= 231
                        if action == 19 and not value:
                            continue
                        if action == 19:
                            assert tag == 0 and value == 3
                        observed.add(action)
                    with accept() as viewer:
                        expect(viewer, b'TAILNET VIEWER1 desk ' + target.encode() + b' ' + b'c' * 32 + b'\n')
                        if check_viewer:
                            exercise_viewer(viewer, stream, allowed, target,
                                            lambda: data.sendall(resize + packet(12347, wide)))
                        else:
                            # A host denying the optional lane must not break video or trigger a retry.
                            viewer.sendall(b'DENIED\n')
                            assert not viewer.recv(1)
                    # Losing CONTROL must retire DATA even if video is still live.
                    if not allowed:
                        control.close()
                        assert not stream.read(1)
                        return
                    status_metric.set()
                    while stream.read(7):
                        pass
                    assert not control.recv(1)

    window = Gtk.Window(title='Screenferry', default_width=480, resizable=False)
    panel = ReceivePanel()
    window.add(panel)
    exercise_low_bandwidth(panel, pump)
    # Discovery starts with empty fields, not the preceding manual address.
    panel.destroy()
    panel = ReceivePanel()
    window.add(panel)
    window.show_all()
    panel.kind.set_active_id('windows')
    panel.host.set_text('fleet')
    panel.domain.set_text('vm')
    assert panel.inputs.get_visible() and panel.input_direction.get_text() == 'Send to Windows'
    assert panel.keyboard.get_active() and panel.mouse.get_active()
    assert panel.clipboard.get_active() and panel.clip_paste.get_active_id() == 'standard'
    assert panel.clip_check.is_sensitive()
    panel.keyboard.set_active(False)
    assert not panel.clipboard.get_active() and not panel.clip_check.is_sensitive()
    panel.domain.set_text('another')
    assert panel.mouse.get_active() and not panel.keyboard.get_active()

    # USB readiness sets defaults; discovery refreshes respect explicit opt-outs.
    # Discovery must not borrow the Windows clipboard or open a viewer.
    attached, detached = 'kvm-abcd.example.ts.net', 'kvm-1234.example.ts.net'
    with patch('kvm_tether.offers', return_value=[(attached, True), (detached, False)]) as kvms, \
            patch.object(receiver, 'connect_kvm') as connect:
        panel.kind.set_active_id('kvm')
        eventually(lambda: panel.kvm_search.get_sensitive(), pump)
        assert panel.physical.get_mapped() and not panel.ssh.get_visible()
        assert not panel.fleet_settings.get_visible() and not panel.clip_box.get_visible()
        assert not panel.keyboard.get_active() and not panel.mouse.get_active()
        assert not panel.action.get_sensitive()
        assert len(panel.kvm_list.get_children()) == 2
        panel.kvm_list.select_row(panel.kvm_list.get_row_at_index(0))
        assert panel.keyboard.is_sensitive() and panel.mouse.is_sensitive()
        assert panel.keyboard.get_active() and panel.mouse.get_active()
        panel.action.clicked()
        eventually(lambda: connect.called and panel.cancel is None and panel.kvm_search.get_sensitive(), pump)
        assert connect.call_args.args[:3] == (attached, True, True)
        connect.reset_mock()
        panel.kvm_list.select_row(panel.kvm_list.get_row_at_index(1))
        assert not panel.keyboard.get_active() and not panel.mouse.get_active()
        assert not panel.keyboard.is_sensitive() and not panel.mouse.is_sensitive()
        assert panel.action.get_sensitive()
        connect.assert_not_called()
        panel.action.clicked()
        eventually(lambda: connect.called and panel.cancel is None and panel.kvm_search.get_sensitive(), pump)
        assert connect.call_args.args[:3] == (detached, False, False)
        panel.kvm_list.select_row(panel.kvm_list.get_row_at_index(0))
        panel.keyboard.set_active(False)
        kvms.return_value = [(attached, True)]
        panel.kvm_search.clicked()
        eventually(lambda: panel.kvm_search.get_sensitive(), pump)
        assert not panel.keyboard.get_active() and panel.mouse.get_active()
        panel.action.clicked()
        eventually(lambda: connect.call_count == 2 and panel.cancel is None and panel.kvm_search.get_sensitive(), pump)
        assert connect.call_args.args[:3] == (attached, False, True)
        assert not panel.keyboard.get_active() and panel.mouse.get_active()
        panel.mouse.set_active(False)
        panel.action.clicked()
        eventually(lambda: connect.call_count == 3 and panel.cancel is None and panel.kvm_search.get_sensitive(), pump)
        assert connect.call_args.args[:3] == (attached, False, False)
        panel.keyboard.set_active(True)
        kvms.return_value = [(attached, False)]
        panel.kvm_search.clicked()
        eventually(lambda: panel.kvm_search.get_sensitive(), pump)
        assert not panel.keyboard.get_active() and not panel.keyboard.is_sensitive()
        kvms.return_value = [(attached, True)]
        panel.kvm_search.clicked()
        eventually(lambda: panel.kvm_search.get_sensitive(), pump)
        assert panel.keyboard.get_active() and panel.mouse.get_active()
        # A click after suspend must not reuse the old offer or input state.
        panel._kvm_deadline = 0
        kvms.return_value = []
        panel.action.clicked()
        eventually(lambda: panel.kvm_search.get_sensitive(), pump)
        assert not panel.action.get_sensitive() and connect.call_count == 3
        assert 'No physical computers' in panel.status.get_text()
        kvms.return_value = None
        panel.kvm_search.clicked()
        eventually(lambda: panel.kvm_search.get_sensitive(), pump)
        assert 'Tailscale unavailable' in panel.status.get_text()
        with patch.object(GLib, 'idle_add') as deferred:
            panel.kvm_search.clicked()
            done, _ = eventually(lambda: deferred.call_args).args
            panel.kind.set_active_id('windows')
            done([(attached, True)])
        assert not panel.physical.get_visible() and panel.keyboard.is_sensitive()
        assert panel.keyboard.get_active() and panel.mouse.get_active()
    with patch('fleet_endpoint.blurcam_registration', return_value=(False, 'Available')) as probe, \
            patch.object(fleet_tether, 'fleet_offers', return_value=[]) as find:
        window.hide()
        panel.kind.set_active_id('fleet-windows')
        find.assert_not_called()
        window.show()
        eventually(lambda: panel.search.get_sensitive(), pump)
        find.assert_called_once_with('windows')
        assert panel.keyboard.get_active() and panel.mouse.get_active()
        assert panel.clipboard.get_active() and panel.clip_paste.get_active_id() == 'standard'
        panel.keyboard.set_active(False)
        assert not panel.clipboard.get_active() and panel.clip_paste.get_active_id() == 'standard'
        assert panel.devices.get_mapped() and panel.blurcam.get_mapped() and panel.blur_settings.get_mapped()
        eventually(lambda: panel.blur_state.get_text() == 'Available', pump)
        probe.assert_called_once_with(register=False)
        panel.kind.set_active_id('fleet')
        eventually(lambda: panel.blur_state.get_text() == 'Available' and panel.search.get_sensitive(), pump)
        assert panel.keyboard.get_active() and panel.mouse.get_active() and not panel.clip_box.get_visible()
        find.reset_mock()
        panel.kind.set_active_id('fleet-windows')
        panel.discover()
        eventually(lambda: panel.search.get_sensitive(), pump)
        find.assert_called_once_with('windows')
        panel.kind.set_active_id('fleet')
        eventually(lambda: panel.search.get_sensitive() and panel.blur_request is None, pump)
        assert panel.blurcam.get_mapped()
        probe.assert_called_with(register=False)
    assert panel.fleet_settings.get_visible() and not panel.ssh.get_visible()
    assert panel.resume.get_visible() and not panel.resume.get_active() and not panel.resume.get_sensitive()
    assert not panel.action.get_sensitive()

    with patch.object(fleet_tether, '_request', side_effect=[None, {'peer': 'here', 'offers': []}]):
        panel.search.clicked()
        eventually(lambda: panel.search.get_sensitive(), pump)
        assert 'Tether unavailable' in panel.status.get_text()
        panel.search.clicked()
        eventually(lambda: panel.search.get_sensitive(), pump)
        assert 'found' in panel.status.get_text() and 'unavailable' not in panel.status.get_text()
        assert not panel.action.get_sensitive()

    # Hold the completion on this private GTK thread, including across a
    # Linux → Windows → Linux round trip. Old requests cannot repopulate it.
    server = dict(address=HOST + ':47834', targets=['linux'])
    offers = [{'server': dict(server, workspace=name), 'ttl': ttl} for name, ttl in [('a', 1), ('b', 4)]]
    with patch.object(time, 'clock_gettime', return_value=10) as clock, \
            patch.object(fleet_tether, '_snapshot', return_value={'offers': offers}), \
            patch.object(receiver, 'connect_fleet') as connect:
        # Hold only Tether replies, not the provider lookup on Linux re-entry.
        with patch.object(panel, 'check_blurcam'), patch.object(GLib, 'idle_add') as deferred:
            panel.search.clicked()
            finish, rows = eventually(lambda: deferred.call_args).args
            panel.kind.set_active_id('fleet-windows')
            eventually(lambda: deferred.call_count == 2)
            panel.kind.set_active_id('fleet')
            eventually(lambda: deferred.call_count == 3)
            finish(rows)
            assert not panel.search.get_sensitive() and len(panel.offers.get_model()) == 1
            clock.return_value = 11
            finish, rows = deferred.call_args.args
            finish(rows)
        assert [row[0] for row in panel.offers.get_model()][1:] == [f'b on {HOST}']
        clock.return_value = 14
        panel.offers.set_active(1)
        assert not panel.fleet_host.get_text() and not panel.action.get_sensitive()

        panel.search.clicked()
        eventually(lambda: panel.search.get_sensitive(), pump)
        panel.offers.set_active(1)
        panel.keyboard.set_active(True)
        panel.resume.set_active(True)
        panel.use.set_active_id('keyboard')
        assert not panel.resume.get_visible() and not panel.resume.get_active()
        assert not panel.inputs.get_visible() and not panel.keyboard.get_active()
        clock.return_value = 15
        panel.media.clicked()  # A click after wake can precede GLib's expiry timer.
        assert panel.media_window is None and not panel.media.get_sensitive()
        panel.action.clicked()
        assert panel.input_window is None
        panel.use.set_active_id('display')
        assert panel.inputs.get_visible() and panel.keyboard.get_active() and panel.mouse.get_active()
        assert not panel.cancel and not panel.action.get_sensitive()
        assert panel.offers.get_model()[1][0] == f'b on {HOST}'
        panel.offers.set_active(1)
        assert panel.media.get_visible() and panel.media.get_sensitive()
        panel.resume.set_active(True)
        panel.kind.set_active_id('fleet-windows')
        assert not panel.resume.get_visible() and not panel.resume.get_active()
        assert panel.media.get_visible() and not panel.media.get_sensitive()
        assert not panel.action.get_sensitive() and not panel.workspace.get_text()
        panel.kind.set_active_id('fleet')
        panel.search.clicked()
        eventually(lambda: panel.search.get_sensitive(), pump)
        panel.offers.set_active(1)
        panel.workspace.set_text('manual')
        assert panel._suggestion is None
        panel.mouse.set_active(True)
        clock.return_value = 19
        eventually(lambda: len(panel.offers.get_model()) == 1, pump)
        assert panel.fleet_host.get_text() == HOST and panel.workspace.get_text() == 'manual'
        assert panel.action.get_sensitive() and panel.mouse.get_active()
        connect.assert_not_called()
        panel.workspace.set_text('')
        panel.fleet_host.set_text('')

    connect = fleet_tailnet.connect
    with socket.create_server(('127.0.0.1', 0)) as listener, ThreadPoolExecutor(3) as executor, \
            patch.multiple(fleet_tailnet, _INTERFACE=b'lo', _NETWORK=ipaddress.IPv4Network('127.0.0.0/8'),
                           connect=lambda host, port: connect(host, listener.getsockname()[1])), \
            patch('socket.gethostbyname', return_value='127.0.0.1'), \
            patch.object(fleet_tether, '_snapshot', return_value={'offers': [{'ttl': 30, 'server': {
                'workspace': 'desk', 'targets': ['linux', 'windows'], 'address': HOST + ':47834'}}]}):
        listener.settimeout(5)
        panel.search.clicked()
        eventually(lambda: panel.search.get_sensitive(), pump)
        assert panel.action.get_sensitive() and panel._suggestion == (HOST, 'desk') and not panel.cancel
        assert panel.fleet_host.get_text() == HOST and panel.workspace.get_text() == 'desk'
        panel.keyboard.set_active(True)
        panel.resume.set_active(True)
        panel.workspace.set_text('other')
        assert panel.keyboard.get_active() and not panel.resume.get_active()
        panel.workspace.set_text('desk')

        def screens(suffix):
            with listener.accept()[0] as conn, ctx.wrap_socket(conn, server_side=True) as peer:
                with peer.makefile('rb') as stream:
                    assert stream.readline(96) == b'TAILNET SCREENS1 desk linux' + suffix + b'\n'
                peer.sendall(b'SCREEN ' + b'a' * 16 + b' ' + b'b' * 32 + b' -\nEND\n')

        with patch.object(fleet_tailnet, 'display_names', return_value={'a' * 16: 'tablet'}):
            for role, suffix in (('keyboard', b''), ('mouse', b' mouse')):
                panel.use.set_active_id(role)
                server = executor.submit(screens, suffix)
                panel.action.clicked()
                picker = panel.input_window
                eventually(lambda: picker.action.get_sensitive(), pump)
                server.result(timeout=5)
                assert 'tablet' in picker.choice.get_active_text()
                assert not panel.cancel and picker.sock is None and window.get_visible()
                picker.destroy()
                assert panel.input_window is None
        panel.use.set_active_id('display')
        panel.keyboard.set_active(True)
        panel.mouse.set_active(True)
        for mask, target, resume in ((1, 'linux', False), (3, 'linux', True), (3, 'windows', False),
                                     (0, 'windows', False), (0, 'linux', True), (0, 'linux', False)):
            if panel.fleet_target != target or not panel.action.get_sensitive():
                panel.kind.set_active_id('fleet-windows' if target == 'windows' else 'fleet')
                assert panel.keyboard.get_active() and panel.mouse.get_active()
                eventually(lambda: panel.search.get_sensitive(), pump)
                assert panel.offers.get_model()[1][0] == f'desk on {HOST}' and not panel.cancel
                panel.offers.set_active(1)
            assert not panel.resume.get_active() and panel.resume.get_visible() == (target == 'linux')
            if resume:
                assert panel.resume.get_sensitive()
                panel.resume.set_active(True)
            panel.mouse.set_active(bool(mask))
            panel.keyboard.set_active(bool(mask))
            if not mask:
                panel.media.clicked()
                media = panel.media_window
                assert media.phase == 'idle' and not media.get_modal()
                assert media.client.target == target
            if target == 'windows':
                assert panel.clip_box.get_visible() and panel.clipboard.get_active() == bool(mask)
                assert panel.clip_paste.get_active_id() == 'standard'
                assert panel.clipboard.is_sensitive() == bool(mask)
                if mask:
                    panel.keyboard.set_active(False)
                    assert not panel.clipboard.get_active() and not panel.clip_check.is_sensitive()
                    assert panel.clip_paste.get_active_id() == 'standard' and not panel.clip_paste.is_sensitive()
                    panel.keyboard.set_active(True)
                    panel.clipboard.set_active(True)
                    panel.clip_paste.set_active_id('terminal')
                    assert 'keeps Shift' in panel.clip_status.get_text()
                    panel.clip_paste.set_active_id('ctrl-v')
            else:
                assert not panel.clip_box.get_visible()
            status_metric.clear()
            server = executor.submit(serve, mask, target, resume, check_viewer=bool(mask or resume))
            panel.action.clicked()
            try:
                if mask != 1:
                    eventually(lambda: not window.get_visible(), pump)
                    assert ('keyboard + mouse' if mask else 'view only') in panel.status.get_text()
                    assert ('Windows VM' if target == 'windows' else 'Linux workspace') in panel.status.get_text()
                    subprocess.run(['wtype', '-k', 'a', '-k', 'b', '-k', 'c'], check=True)
                    if mask:
                        eventually(lambda: status_metric.is_set() or server.done(), pump)
                        if target == 'windows':
                            assert 'No guest mapped' in panel.clip_status.get_text()
                        if target == 'linux':
                            window.present()
                            panel.media.clicked()
                            assert panel.media_window.get_visible()
                            panel.media_window.destroy()
                            assert not panel.cancel.is_set() and not server.done()
                        if target == 'windows':
                            with patch.object(time, 'clock_gettime', return_value=time.clock_gettime(time.CLOCK_BOOTTIME) + 31):
                                eventually(lambda: len(panel.offers.get_model()) == 1, pump)
                            assert not panel.cancel.is_set() and 'Connected' in panel.status.get_text()
                            assert panel.action.get_sensitive() and not server.done()
                        panel.action.clicked()
                eventually(lambda: panel.cancel is None, pump)
                assert panel.clipboard.get_active() == (target == 'windows' and bool(mask))
                assert window.get_visible() and 'Disconnected' in panel.status.get_text()
                if mask == 1:
                    assert 'permissions changed' in panel.status.get_text(), panel.status.get_text()
                if not mask:
                    assert media.get_visible() and panel.media_window is media
                    media.destroy()
            finally:
                server.result(timeout=6)

        # An explicit clipboard route is independent of video readiness. A
        # late check must not turn on clipboard sharing for another workspace.
        panel.kind.set_active_id('fleet-windows')
        panel.fleet_host.set_text(HOST)
        panel.workspace.set_text('desk')
        config = Path.home() / '.config/screenferry'
        config.mkdir(parents=True, exist_ok=True)
        (config / 'clipboard.toml').write_text(f'["{HOST}"]\ndesk = "windows-guest"\n')
        with patch.object(clipferry_windows, 'clipboard_status', return_value=b'r') as probe:
            panel.keyboard.set_active(True)
            panel.clipboard.set_active(True)
            panel.clip_check.clicked()
            panel.workspace.set_text('other')
            eventually(lambda: probe.called, pump)
            pump()
            assert 'Ready' not in panel.clip_status.get_text()
            panel.workspace.set_text('desk')
            assert panel.clipboard.get_active() and panel.clip_paste.get_active_id() == 'standard'
            panel.clip_check.clicked()
            eventually(lambda: 'Ready. Ctrl+Shift+V' in panel.clip_status.get_text(), pump)
            probe.return_value = b'l'
            status_metric.clear()
            server = executor.submit(serve, 3, 'windows', False)
            panel.action.clicked()
            try:
                eventually(lambda: panel.viewing and 'screen saver or unlock' in panel.clip_status.get_text(), pump)
                assert probe.call_count == 3
                # Keep the private virtual keyboard present through the focus
                # transition as the launcher yields to the authorized viewer.
                subprocess.run(['wtype', '-s', '100', '-k', 'a', '-k', 'b', '-k', 'c'], check=True)
                eventually(lambda: status_metric.is_set() or server.done(), pump)
                assert status_metric.is_set(), 'Keyboard stopped when clipboard was locked'
                panel.action.clicked()
                eventually(lambda: panel.cancel is None, pump)
                assert panel.clipboard.get_active() and panel.clip_paste.get_active_id() == 'standard'
            finally:
                server.result(timeout=6)

        def app_stream(target, token, mask, painted):
            with listener.accept()[0] as conn, ctx.wrap_socket(conn, server_side=True) as data:
                data.settimeout(5)
                with data.makefile('rb') as stream:
                    baton = target == 'windows' and mask
                    version = 'APPS3' if baton else 'APPS1'
                    assert stream.readline(128) == f'TAILNET {version} desk {target} {token} {mask}\n'.encode()
                    assert stream.read(5)[0] == 6
                    data.sendall(struct.pack('>4sHHB', b'DCS6', 320, 240, 100))
                    assert stream.read(1) == b'Y'
                    data.sendall(struct.pack('>IQIQ', 0, 0, len(frame), 12345) + frame)
                    assert stream.read(1) == b'R'
                    if mask:
                        state = baton_state(1, 1) if baton else b''
                        data.sendall(state + struct.pack('>IQ', 0, 0x5346490200 | mask))
                        if baton:
                            assert stream.read(7) == struct.pack('>BHHH', 26, 0, 1, 2)
                    painted.set()
                    while msg := stream.read(7):
                        assert msg[0] in ((6, 19, 17, 18) if mask else (6,))

        def list_apps(target, token):
            with listener.accept()[0] as conn, ctx.wrap_socket(conn, server_side=True) as data:
                with data.makefile('rb') as stream:
                    assert stream.readline(128) == f'TAILNET APPS1 desk {target}\n'.encode()
                if token is None:
                    data.sendall(b'DENIED\n')
                    return
                item = dict(id=token, app='Editor', title='A title with spaces')
                data.sendall((json.dumps([item], separators=(',', ':')) + '\n').encode())

        sessions = []
        for target, token, mask in [('windows', '1' * 32, 1), ('macos', '2' * 32, 0)]:
            panel.kind.set_active_id(target + '-app')
            panel.fleet_host.set_text(HOST)
            panel.workspace.set_text('desk')
            assert not panel.inputs.get_visible() and not panel.use_row.get_visible()
            server = executor.submit(list_apps, target, token)
            panel.action.clicked()
            eventually(lambda: panel.app_row.get_visible(), pump)
            server.result(timeout=5)
            assert panel.app_list.get_active_id() is None
            panel.app_list.set_active(1)
            assert panel.app_list.get_active_id() == token
            assert panel.keyboard.get_active() and panel.mouse.get_active()
            panel.keyboard.set_active(bool(mask & 1))
            panel.mouse.set_active(bool(mask & 2))
            painted = threading.Event()
            server = executor.submit(app_stream, target, token, mask, painted)
            panel.action.clicked()
            eventually(lambda: painted.is_set() or server.done(), pump)
            assert painted.is_set() and not server.done(), panel.status.get_text()
            assert not panel.keyboard.get_active() and not panel.mouse.get_active() and window.get_visible()
            sessions.append((list(panel.app_views.values())[-1], server))
        panel.direct.set_active(True)
        assert not panel.app_row.get_visible() and not panel.fleet_settings.get_visible()
        assert len(panel.app_views) == 2 and panel.hide_controls.get_visible()
        panel.hide_controls.clicked()
        assert not window.get_visible() and all(not job.done() for _, job in sessions)
        window.present()
        for row, server in sessions:
            row.get_children()[-1].clicked()
            eventually(lambda: row not in panel.app_views.values(), pump)
            server.result(timeout=5)
            if row == sessions[0][0]:
                assert not sessions[1][1].done()
        assert not panel.app_views

        # Starting the full desktop first must not lock us out of app windows.
        panel.kind.set_active_id('fleet-windows')
        panel.search.clicked()
        eventually(lambda: panel.search.get_sensitive(), pump)
        panel.offers.set_active(1)
        panel.keyboard.set_active(True)
        panel.mouse.set_active(True)
        status_metric.clear()
        desktop = executor.submit(serve, 3, 'windows', False)
        panel.action.clicked()
        eventually(lambda: panel.viewing, pump)
        subprocess.run(['wtype', '-s', '100', '-k', 'a', '-k', 'b', '-k', 'c'], check=True)
        eventually(lambda: status_metric.is_set(), pump)
        window.present()
        assert panel.add_app.get_visible() and not panel.settings.get_sensitive()
        assert panel.media.is_sensitive() and panel.device_buttons['speaker'].is_sensitive()
        assert panel.blurcam.get_visible() and panel.blur_state.get_visible()
        assert panel.device_buttons['camera'].get_label() == 'Camera to Windows…'
        panel.add_app.clicked()
        picker = panel.app_picker.get_child()
        with patch.object(time, 'clock_gettime', return_value=time.clock_gettime(time.CLOCK_BOOTTIME) + 31):
            picker.action.clicked()
            assert not picker.action.get_sensitive() and not picker.has_destination()
        panel.app_picker.destroy()
        panel.add_app.clicked()
        picker = panel.app_picker.get_child()
        denied = executor.submit(list_apps, 'windows', None)
        picker.action.clicked()
        eventually(lambda: 'may offer only a desktop' in picker.status.get_text(), pump)
        denied.result(timeout=5)
        assert not picker.app_row.get_visible() and not panel.app_views
        with patch.object(receiver, 'app_windows', return_value=[]) as lookup, \
                patch.object(clipferry_windows, 'clipboard_status') as probe:
            picker.direct.set_active(True)
            assert not picker.ssh.get_visible() and picker.guest_row.get_visible()
            assert not picker.guest.get_text() and not picker.action.is_sensitive()
            assert 'known Windows guest' in picker.status.get_text()
            picker.guest_aliases.set_active(0)
            assert picker.guest.get_text() == 'windows-guest' and picker.action.is_sensitive()
            assert not picker.inputs.get_visible() and not picker.clip_box.get_visible()
            lookup.assert_not_called()
            picker.action.clicked()
            eventually(lambda: 'No shareable windows' in picker.status.get_text(), pump)
            lookup.assert_called_once_with('windows-guest', None, 'windows')
            probe.assert_not_called()
            picker.kind.set_active_id('macos-app')
            assert picker.ssh.get_visible() and not picker.guest_row.get_visible()
            assert not picker.host.get_text() and not picker.action.is_sensitive()
            picker.host.set_text('mac-guest')
            with patch.object(clipferry_windows, 'routes', side_effect=ValueError):
                picker.kind.set_active_id('windows-app')
            assert not picker.guest.get_text() and not picker.action.is_sensitive()
            picker.guest.set_text('another-guest')
            assert picker.action.is_sensitive()
        panel.app_picker.destroy()
        assert panel.viewing and not desktop.done()
        sessions = []
        for token in ('3' * 32, '4' * 32):
            panel.add_app.clicked()
            picker = panel.app_picker.get_child()
            assert picker.kind.get_active_id() == 'windows-app'
            assert picker._suggestion == (HOST, 'desk') and picker.destinations == panel.destinations
            assert not picker.clip_box.get_visible()
            listing = executor.submit(list_apps, 'windows', token)
            picker.action.clicked()
            eventually(lambda: picker.app_row.get_visible(), pump)
            listing.result(timeout=5)
            picker.app_list.set_active(1)
            assert picker.keyboard.get_active() and picker.mouse.get_active()
            assert picker.clip_box.get_visible() and picker.clipboard.get_active() and picker.clip_paste.get_active_id() == 'standard'
            painted = threading.Event()
            app = executor.submit(app_stream, 'windows', token, 3, painted)
            with patch.object(clipferry_windows, 'clipboard_status', return_value=b'r') as app_probe:
                picker.action.clicked()
                eventually(lambda: app_probe.call_count >= 1 or app.done(), pump)
                assert app_probe.call_count >= 1
            eventually(lambda: painted.is_set() or app.done(), pump)
            assert painted.is_set() and not app.done() and not panel.app_picker
            assert panel.viewing and panel.keyboard.get_active() and panel.mouse.get_active()
            sessions.append((list(panel.app_views.values())[-1], app))
        first, second = sessions
        eventually(lambda: all(row.get_children()[0].get_text().startswith('Keyboard + mouse ·')
                               for row, _ in sessions), pump)
        panel.hide_controls.clicked()
        assert not window.get_visible() and not desktop.done() and not second[1].done()
        window.present()
        first[0].get_children()[-1].clicked()
        eventually(lambda: first[1].done() and len(panel.app_views) == 1, pump)
        first[1].result()
        assert not second[1].done() and not desktop.done()
        panel.action.clicked()
        eventually(lambda: panel.cancel is None, pump)
        desktop.result(timeout=5)
        assert not panel.add_app.get_visible() and not second[1].done()
        panel.hide_controls.clicked()
        assert not window.get_visible()
        second[0].get_children()[-1].clicked()
        eventually(lambda: not panel.app_views, pump)
        second[1].result(timeout=5)
        assert window.get_visible() and not panel.hide_controls.get_visible()

        # A selected live Tether suggestion renews before its TTL runs out
        # without dropping input choices, and rechecks after a long session
        # disconnects while keeping the disconnect message visible.
        panel.kind.set_active_id('fleet-windows')
        clock_now = [100.0]
        renew_offers = [[{'ttl': 30, 'server': {
            'workspace': 'desk', 'targets': ['windows'], 'address': HOST + ':47834'}}]]
        with patch.object(time, 'clock_gettime', side_effect=lambda *_: clock_now[0]), \
                patch.object(fleet_tether, '_snapshot', side_effect=lambda *a, **k: {'offers': [dict(o) for o in renew_offers[0]]}):
            panel.search.clicked()
            eventually(lambda: panel.search.get_sensitive(), pump)
            panel.offers.set_active(1)
            panel.keyboard.set_active(True)
            panel.mouse.set_active(True)
            assert panel._suggestion == (HOST, 'desk')
            clock_now[0] = 124.0
            eventually(lambda: any(end > 130.0 for _, _, end in panel.destinations), pump)
            assert panel._suggestion == (HOST, 'desk')
            assert panel.fleet_host.get_text() == HOST and panel.workspace.get_text() == 'desk'
            assert panel.keyboard.get_active() and panel.mouse.get_active() and panel.action.get_sensitive()
            # If the host stops advertising, renewal stops and the suggestion clears on expiry.
            renew_offers[0] = []
            clock_now[0] = 148.0
            eventually(lambda: panel._renewed == 154.0 and panel._renew_request is None, pump)
            clock_now[0] = 155.0
            eventually(lambda: not panel.action.get_sensitive(), pump)
            assert not panel.fleet_host.get_text() and not panel.workspace.get_text()
            # After a failed/long connection, post-disconnect recheck restores a still-live
            # suggestion without hiding the disconnect error or changing input.
            renew_offers[0] = [{'ttl': 30, 'server': {
                'workspace': 'desk', 'targets': ['windows'], 'address': HOST + ':47834'}}]
            panel.search.clicked()
            eventually(lambda: panel.search.get_sensitive(), pump)
            panel.offers.set_active(1)
            panel.keyboard.set_active(True)
            with patch.object(receiver, 'connect_fleet', side_effect=lambda *a, **k: (
                    clock_now.__setitem__(0, 200.0), (_ for _ in ()).throw(RuntimeError('Host dropped.')))) as cf:
                panel.action.clicked()
                eventually(lambda: panel.cancel is None, pump)
            assert cf.call_args.kwargs['reconnect'] is True
            eventually(lambda: panel.action.get_sensitive(), pump)
            assert panel._suggestion == (HOST, 'desk')
            assert panel.fleet_host.get_text() == HOST and panel.workspace.get_text() == 'desk'
            assert 'Host dropped.' in panel.status.get_text()
            assert panel.keyboard.get_active() and panel.mouse.get_active()
            assert cf.call_args.kwargs['clipboard'] and cf.call_args.kwargs['paste_mode'] == 'standard'
        window.destroy()
