import contextlib
import json
import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import broker
import discovery
import doctor

sender = runpy.run_path(str(ROOT / 'daylight-display'))


class AquamarineTests(unittest.TestCase):
    name = 'SCREENFERRY-IPAD-12345678'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=temp.name, HYPRLAND_INSTANCE_SIGNATURE='test'))
        self.enterContext(patch.object(discovery, 'KNOWN', Path(temp.name) / 'wifi'))

    def test_trust_follows_the_device_not_the_transport_or_a_mirror(self):
        unit = 'daylight-tablet-123456789abcdef0'
        key = unit.split('-')[-1]
        start = discovery.start_command
        self.assertNotIn('--aquamarine', start(unit, 'ipad:usb'))
        discovery.trusted_display(key, True)
        self.assertIn('--aquamarine', start(unit, 'ipad:usb'))
        self.assertIn('--aquamarine', start(unit, 'ipad:wifi:' + key))
        self.assertNotIn('--aquamarine', start(unit, 'ipad:usb', mirror=self.name))
        self.assertNotIn('--aquamarine', start(unit, 'ipad:usb', backend='screencopy'))
        self.assertNotIn('--aquamarine', start(unit + '1', 'ipad:other'))
        discovery.trusted_display(key, False)
        self.assertNotIn('--aquamarine', start(unit, 'ipad:usb'))
        self.assertIn('--aquamarine', start(unit, 'ipad:usb', backend='aquamarine'))

    def test_screencopy_cannot_subscribe_to_private_display(self):
        with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as viewer:
            server.bind(str(broker.path_for(self.name, aquamarine=True)))
            server.listen()
            with self.assertRaises(FileNotFoundError):
                viewer.connect(str(broker.path_for(self.name)))

    def test_existing_output_is_not_adopted_or_removed(self):
        args = SimpleNamespace(output=self.name, extend=True, aquamarine=True)
        with patch.object(broker, 'find', return_value={'name': self.name}), \
                patch.object(broker, 'display_link') as link, patch('subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, 'already exists'), contextlib.ExitStack() as stack:
                broker.configure(args, stack, (1280, 720))
            link.assert_not_called()
            run.assert_not_called()
        args.output = 'eDP-1'
        with self.assertRaisesRegex(RuntimeError, 'new Screenferry'), broker.display_link(args, (1280, 720)):
            self.fail('Physical output accepted')

    def test_no_implicit_change_of_backend(self):
        args = SimpleNamespace(encoder='hardware', mirror='', interactive=True, aquamarine=True)
        for field, value in [('mirror', self.name), ('encoder', 'software'), ('interactive', False)]:
            with patch.object(args, field, value), self.assertRaisesRegex(RuntimeError, 'new v8 Apple display'):
                sender['subscribe'](args, self.name, (1280, 720), False)
        with patch.dict(sender['subscribe'].__globals__, encoders=lambda: [], hardware_usable=lambda: False), \
                self.assertRaisesRegex(RuntimeError, 'Select screencopy'):
            sender['subscribe'](args, self.name, (1280, 720), False)
        self.assertEqual(args.encoder, 'hardware')

    def test_private_output_does_not_imply_ordinary_capture_is_allowed(self):
        replies = {'clients': json.dumps([dict(mapped=True, monitor=2, address='0x1', **{'class': '1Password'})]),
                   'monitors': json.dumps([dict(id=2, name=self.name)]), 'getprop': 'true'}
        with patch.object(doctor, 'out', lambda _, command, *args: replies[command]), socket.socket(socket.AF_UNIX) as server:
            self.assertIn('hides 1Password', next(doctor.check_capture_privacy())[1])
            server.bind(str(broker.path_for(self.name, aquamarine=True)))
            note = next(doctor.check_capture_privacy())[1]
            self.assertIn('visible on the Aquamarine display', note)
            self.assertIn('hides it from ordinary screen capture', note)
