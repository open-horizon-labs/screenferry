import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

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
        with self.assertRaisesRegex(RuntimeError, 'ended'):
            sender['open_capture'](args, output, (1280, 720), False, [])

    def test_reconfigure_cannot_restart_or_mirror_an_app_session(self):
        chosen = devices.app_output('android')
        for output, source in [(chosen, ''), (chosen, 'eDP-1'), ('eDP-1', chosen)]:
            with self.assertRaisesRegex(RuntimeError, 'Disconnect Send apps'):
                reconfigure.switch(self.key, dict(output=output), source, 60, percent=50)
