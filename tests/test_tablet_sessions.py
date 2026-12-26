import io
import os
from pathlib import Path
import runpy
import socket
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import broker
import devices
import discovery
import reconfigure

sender = runpy.run_path(str(ROOT / 'daylight-display'))


class TabletSessionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        self.enterContext(patch.object(discovery, 'KNOWN', Path(root) / 'wifi'))
        self.key = '0123456789abcdef'
        self.unit = 'daylight-tablet-' + self.key + '.service'
        self.selection = ['window:1001', 'window:1003', 'app:org.example.App.desktop']

    def test_app_selection_never_inherits_display_blanking_or_private_capture(self):
        discovery.trusted_display(self.key, True)
        discovery.save_setting('only', self.key, '1')
        for serial in ['android', 'ipad:usb', 'ipad:wifi:' + self.key]:
            cmd = discovery.start_command(self.unit, serial, apps=self.selection)
            self.assertEqual([cmd[i+1] for i, v in enumerate(cmd) if v == '--send-app'], self.selection)
            self.assertFalse({'--mirror', '--only-screen', '--aquamarine'}.intersection(cmd))
            extend = discovery.start_command(self.unit, serial)
            self.assertIn('--only-screen', extend)
            self.assertEqual('--aquamarine' in extend, serial.startswith('ipad:'))
            mirror = discovery.start_command(self.unit, serial, mirror='eDP-1')
            self.assertEqual(mirror[mirror.index('--mirror') + 1], 'eDP-1')
            self.assertFalse({'--send-app', '--only-screen', '--aquamarine'}.intersection(mirror))

    def test_empty_or_mixed_selection_cannot_default_to_desktop(self):
        for kwargs in [dict(apps=[]), dict(apps=self.selection, mirror='eDP-1'),
                       dict(apps=self.selection, backend='aquamarine')]:
            with self.assertRaises(ValueError):
                discovery.start_command(self.unit, 'ipad:usb', **kwargs)

    def picker(self, **options):
        defaults = dict(serial='ipad:wifi:' + self.key, apps=None, pick_apps=True,
                        mirror=None, only_screen=False, aquamarine=False, adb_port='5037',
                        encoder='software', resolution_percent=100)
        return SimpleNamespace(**(defaults | options))

    def test_picker_rejects_mixed_modes_and_empty_host_selections_before_capture(self):
        for options in [dict(apps=self.selection), dict(mirror='eDP-1'), dict(only_screen=True),
                        dict(aquamarine=True), dict(pick_apps=False, apps=[]), dict(pick_apps=False, apps=[''])]:
            with self.subTest(options=options), self.assertRaises(RuntimeError):
                sender['session'](self.picker(**options))

    def test_android_v6_without_catalog_support_never_starts_parked(self):
        with patch.dict(sender['session'].__globals__, display_devices=lambda _: {'android': ('DC_1', 'USB')},
                        tablet=lambda *_: (self.key, 'DAYLIGHT-DC1')), \
                patch('subprocess.check_output', return_value='versionCode=4 minSdk=30\n'), \
                patch('subprocess.run') as run, self.assertRaisesRegex(RuntimeError, 'Update Screenferry'):
            sender['session'](self.picker(serial='android'))
        run.assert_not_called()

    def test_android_picker_reflows_on_same_stream_and_keeps_its_adb_identity(self):
        args = self.picker(serial='android')
        peer, tablet = socket.socketpair()
        src, capture = socket.socketpair()
        empty = struct.pack('>IQ', 0, 7)
        resize = struct.pack('>IHHHH', 0, 785, 1184, 784, 1184)
        published = []

        def subscribe(options, output, dims, legacy):
            self.assertTrue(devices.is_app_output(output))
            self.assertTrue(options.tablet_window)
            options.app_unit = 'running'
            return src

        def ready():
            yield [src], [], []
            capture.sendall(resize)
            capture.shutdown(socket.SHUT_WR)
            yield [peer], [], []

        with peer, tablet, src, capture, \
                patch.dict(sender['session'].__globals__, display_devices=lambda _: {'android': ('DC_1', 'USB')},
                           tablet=lambda *_: (self.key, 'DAYLIGHT-DC1'), subscribe=subscribe,
                           connect=lambda *_: (peer, 6, (1280, 720)), find=lambda _: None,
                           stop_app_capture=lambda _: published.append(discovery.display_status(self.key))), \
                patch('select.select', side_effect=ready()), \
                patch('subprocess.check_output', side_effect=['versionCode=5 minSdk=30\n', b'4321']), \
                patch('subprocess.Popen') as touch, patch('subprocess.run'):
            capture.sendall(struct.pack('>HHff', 1280, 720, 1, 1) + empty)
            tablet.sendall(b'YR')
            touch.return_value.stdout = io.BytesIO()
            sender['session'](args)
            self.assertEqual(capture.recv(32), b'A')
            offer = struct.pack('>IQ', 0, 0x5346460100)
            self.assertEqual(tablet.recv(64), b'DCS6' + struct.pack('>HHB', 1280, 720, 100)
                             + empty + offer + resize)
            self.assertEqual(touch.call_args.args[0][-1], 'apps')
            status = published[-1]
            self.assertEqual((status['serial'], status['mode']), ('android', 'apps'))
            self.assertEqual((status['native_width'], status['width'], status['height']), (785, 784, 1184))

    def test_picker_requires_v6_on_the_wire(self):
        subscribe = Mock(side_effect=AssertionError('captured an incompatible display'))
        for serial, version in [('ipad:usb', 5), ('ipad:usb', 7), ('ipad:usb', 9)]:
            with self.subTest(serial=serial, version=version), socket.socket() as peer, \
                    patch.dict(sender['session'].__globals__, display_devices=lambda _: {serial: ('test', 'USB')},
                               connect=lambda *_: (peer, version, (1280, 720)), subscribe=subscribe):
                with self.assertRaisesRegex(RuntimeError, 'DCS6 tablet'):
                    sender['session'](self.picker(serial=serial))

    def test_broker_rejects_picker_outside_dedicated_tablet_extension(self):
        output = devices.app_output('ipad:usb')
        for name, flags in [(output, ['--extend']), (output, ['--tablet-window']),
                            (devices.app_output('android'), ['--extend', '--tablet-window', '--legacy']),
                            ('SCREENFERRY-IPAD-12345678', ['--extend', '--tablet-window']),
                            (output, ['--extend', '--tablet-window', '--send-app', 'window:1']),
                            (output, ['--extend', '--tablet-window', '--interactive'])]:
            argv = ['broker.py', name, '1280', '720', '1.6', '12', 'software', '--pick-apps', *flags]
            with self.subTest(argv=argv), patch.object(sys, 'argv', argv), patch('sys.stderr', io.StringIO()), \
                    patch.object(broker, 'configure', side_effect=AssertionError('opened display')):
                with self.assertRaises(SystemExit) as error:
                    broker.main()
                self.assertEqual(error.exception.code, 2)

    def test_parked_sender_accepts_empty_greeting_and_disconnect_without_video(self):
        args = self.picker()
        peer, ipad = socket.socketpair()
        src, capture = socket.socketpair()
        empty = struct.pack('>IQ', 0, 7)

        def subscribe(options, output, dims, legacy):
            self.assertTrue(devices.is_app_output(output))
            self.assertTrue(options.tablet_window)
            options.app_unit = 'running'
            return src

        with peer, ipad, src, capture, \
                patch.dict(sender['session'].__globals__, display_devices=lambda _: {args.serial: ('test', 'Wi-Fi')},
                           connect=lambda *_: (peer, 6, (1280, 720)), subscribe=subscribe, find=lambda _: None), \
                patch('select.select', side_effect=[([src], [], []), ([peer], [], []), ([src], [], [])]), \
                patch('subprocess.Popen') as touch, patch('subprocess.run') as stop:
            capture.sendall(struct.pack('>HHff', 1280, 720, 1, 1) + empty)
            ipad.sendall(b'YR')
            touch.return_value.stdout = io.BytesIO(b'resolution 0\n')
            touch.return_value.poll.return_value = 0
            sender['session'](args)
            self.assertEqual(capture.recv(32), b'A')
            self.assertEqual(ipad.recv(64), b'DCS6' + struct.pack('>HHB', 1280, 720, 100) + empty)
            self.assertEqual(touch.call_args.args[0][-1], 'apps')
            self.assertEqual(stop.call_args.args[0], ['systemctl', '--user', 'stop', 'running'])
            self.assertFalse((broker.runtime() / (self.key + '.json')).exists())

    def test_fresh_selection_cannot_join_the_previous_display(self):
        for serial in ['android', 'ipad:usb']:
            first = devices.app_output(serial)
            self.assertTrue(devices.is_app_output(first))
            self.assertNotEqual(broker.path_for(first), broker.path_for(devices.app_output(serial)))
            self.assertFalse(devices.is_app_output(devices.output_name('APPS', self.key)))
            self.assertFalse(devices.is_app_output('SCREENFERRY-APP-12345678-1'))
            with self.assertRaisesRegex(RuntimeError, 'mirror'):
                sender['session'](SimpleNamespace(mirror=first, apps=None))

    def test_handoff_reuses_socket_but_cannot_relaunch_missing_apps(self):
        output = devices.app_output('ipad:usb')
        args = SimpleNamespace(apps=self.selection, app_unit='running')
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(broker.path_for(output)))
            listener.listen()
            with sender['open_capture'](args, output, (1280, 720), False, []) as subscriber:
                peer, _ = listener.accept()
                with peer:
                    peer.sendall(b'captured')
                    self.assertEqual(subscriber.recv(8), b'captured')
        for selection in [args, self.picker(app_unit='running')]:
            with self.assertRaisesRegex(RuntimeError, 'ended'):
                sender['open_capture'](selection, output, (1280, 720), False, [])

    def test_reconfigure_cannot_restart_or_mirror_an_app_session(self):
        chosen = devices.app_output('android')
        for output, source in [(chosen, ''), (chosen, 'eDP-1'), ('eDP-1', chosen)]:
            with self.assertRaisesRegex(RuntimeError, 'Disconnect Send apps'):
                reconfigure.switch(self.key, dict(output=output), source, 60, percent=50)
