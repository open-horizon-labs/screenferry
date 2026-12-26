"""Exercise two extended outputs in one compositor, without ADB or live displays."""
import contextlib
import os
from pathlib import Path
import re
import runpy
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import broker
import devices

sender = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'daylight-display'))


class AndroidExtensionTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, XDG_CONFIG_HOME=root, XDG_STATE_HOME=root,
                                      XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='one-session'))
        self.adb = stack.enter_context(patch('devices.subprocess.check_output', return_value='physical-1\n'))
        # Same label on purpose: selection must follow the transport's stable ID.
        self.android = devices.tablet(['adb'], 'usb-1', 'Tablet')
        self.ipad = devices.tablet(['adb'], 'ipad:udid-2', 'Tablet')
        self.outputs = {}
        self.reject_mode = False
        stack.enter_context(patch('broker.monitors', side_effect=lambda: list(self.outputs.values())))
        stack.enter_context(patch('broker.subprocess.run', side_effect=self.hyprctl))
        stack.enter_context(patch('broker.time.sleep'))
        self.leases = [stack.enter_context(contextlib.ExitStack()) for _ in range(2)]

    def hyprctl(self, command, **kwargs):
        if command[:4] == ['hyprctl', 'output', 'create', 'headless']:
            name = command[4]
            self.assertNotIn(name, self.outputs)
            self.outputs[name] = dict(name=name, x=3000 * len(self.outputs), y=0, width=800,
                                      height=600, scale=1, transform=0, refreshRate=60)
        elif command[:3] == ['hyprctl', 'output', 'remove']:
            del self.outputs[command[3]]
        else:
            self.assertEqual(command[:2], ['hyprctl', 'eval'])
            if self.reject_mode:
                return
            name, w, h, x, y = re.search(
                r'output="([^"]+)",mode="(\d+)x(\d+)@\d+",position="(-?\d+)x(-?\d+)"',
                command[2]).groups()
            self.outputs[name].update(width=int(w), height=int(h), x=int(x), y=int(y))

    def extend(self, index, device, width, height):
        args = SimpleNamespace(output=device[1], extend=True, legacy=False, width=width,
                               height=height, scale=1, fps=60)
        self.assertEqual(broker.configure(args, self.leases[index]), (width, height, width, height))
        return args

    def exercise_pair(self, released):
        self.assertNotEqual(self.ipad[0], self.android[0])
        self.assertNotEqual(broker.path_for(self.ipad[1]), broker.path_for(self.android[1]))
        ipad = self.extend(0, self.ipad, 2048, 1536)
        original = broker.find(ipad.output).copy()
        android = self.extend(1, self.android, 2560, 1600)
        self.assertEqual(broker.find(ipad.output), original)
        # Broker mode changes, not receiver-initiated window negotiation.
        for target, other, size in [(android, ipad, (1920, 1200)), (ipad, android, (1536, 2048))]:
            untouched = broker.find(other.output).copy()
            target.width, target.height = size
            changed = broker.set_mode(target, broker.find(target.output))
            self.assertEqual((changed['width'], changed['height']), size)
            self.assertEqual(broker.find(other.output), untouched)
        survivor = (android, ipad)[released]
        before = broker.find(survivor.output).copy()
        self.leases[released].close()
        self.assertEqual(self.outputs, {survivor.output: before})
        self.leases[1 - released].close()
        self.assertFalse(self.outputs)

    def test_private_extensions_keep_full_keys_when_prefixes_collide(self):
        self.ipad = ('abcdefff00000000', devices.fleet_output('abcdefff00000000', 'ipad:wifi:abcdefff00000000'))
        self.android = ('abcdefff00000001', devices.fleet_output('abcdefff00000001', 'usb-1'))
        self.assertEqual(self.ipad[1], 'SCREENFERRY-IPAD-' + self.ipad[0])
        self.assertEqual(self.android[1], 'SCREENFERRY-ANDROID-' + self.android[0])
        self.assertNotEqual(devices.fleet_output('abcdefff00000002', 'usb-2'), self.android[1])
        self.exercise_pair(0)

    def test_android_leaves_first(self):
        self.exercise_pair(1)

    def test_ipad_leaves_first(self):
        self.exercise_pair(0)

    def test_android_transport_handoff_cannot_claim_or_remove_live_output(self):
        android = self.extend(0, self.android, 2560, 1600)
        before = broker.find(android.output).copy()
        wireless = devices.tablet(['adb'], 'wireless-1', 'Tablet')
        self.assertEqual(wireless, self.android)
        with self.assertRaisesRegex(RuntimeError, 'already exists'):
            self.extend(1, wireless, 1920, 1200)
        self.leases[1].close()
        self.assertEqual(self.outputs, {android.output: before})

    def test_rejected_android_mode_rolls_back_only_new_output(self):
        ipad = self.extend(0, self.ipad, 2048, 1536)
        before = broker.find(ipad.output).copy()
        self.reject_mode = True
        with self.assertRaisesRegex(RuntimeError, 'rejected'):
            self.extend(1, self.android, 2560, 1600)
        self.leases[1].close()
        self.assertEqual(self.outputs, {ipad.output: before})

    def test_missing_android_identity_never_falls_back_to_label(self):
        self.adb.side_effect = ['unknown\n', 'null\n']
        with self.assertRaisesRegex(RuntimeError, 'stable device identity'):
            devices.tablet(['adb'], 'usb-3', 'Tablet')


class FleetTransportTests(unittest.TestCase):
    def setUp(self):
        self.key = devices.digest('physical-1')
        self.ipad = 'ipad:wifi:' + self.key
        self.android = 'tablet._adb-tls-connect._tcp'
        self.rows = f'List of devices attached\nother device transport_id:1\n{self.android} device transport_id:37\n'
        root = self.enterContext(tempfile.TemporaryDirectory(dir='.'))
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, SCREENFERRY_FLEET='1',
                                    SCREENFERRY_FLEET_DEVICE=self.key, SCREENFERRY_FLEET_GENERATION='7',
                                    SCREENFERRY_FLEET_INPUT='', ADB='adb'))
        self.check = self.enterContext(patch('subprocess.check_output'))
        self.run = self.enterContext(patch('subprocess.run'))
        self.connect = Mock()
        self.subscribe = Mock(side_effect=RuntimeError('stop before capture'))
        no_discovery = Mock(side_effect=AssertionError('local route or profile consulted'))
        self.enterContext(patch.dict(sender['session'].__globals__, display_devices=no_discovery,
                                     links=no_discovery, tablet_desktop=no_discovery,
                                     connect=self.connect, subscribe=self.subscribe))

    def send(self, serial, **options):
        defaults = dict(serial=serial, apps=None, mirror=None, only_screen=False, aquamarine=False,
                        adb_port='5037', encoder='software', resolution_percent=100)
        sender['session'](SimpleNamespace(**(defaults | options)))

    def test_uninstalled_or_old_apk_never_installed_or_started(self):
        for package in ['', '  versionCode=3 minSdk=30\n']:
            self.check.side_effect = [self.rows, 'physical-1\n', package]
            with self.assertRaisesRegex(RuntimeError, 'Install Screenferry'):
                self.send(self.android)
        self.run.assert_not_called()
        self.connect.assert_not_called()

    def test_serial_must_match_one_authorized_live_transport_and_physical_key(self):
        for rows in [self.rows.replace('device transport_id:37', 'unauthorized transport_id:37'),
                     self.rows.replace('transport_id:37', 'model:Tablet'),
                     self.rows + f'{self.android} device transport_id:45\n',
                     self.rows.replace(self.android, 'other-tablet'), self.rows]:
            self.check.side_effect = [rows, 'replacement']
            with self.assertRaisesRegex(RuntimeError, 'transport'):
                self.send(self.android)
        self.run.assert_not_called()
        self.connect.assert_not_called()

    def test_spatial_grant_requires_dcs9_and_compatible_hardware_without_flat_fallback(self):
        guard, child = socket.socketpair()
        self.enterContext(guard)
        self.enterContext(child)
        self.enterContext(patch.dict(os.environ, SCREENFERRY_FLEET_SPATIAL=str(child.fileno()),
                                     SCREENFERRY_FLEET_PID=str(os.getpid())))
        with patch.dict(sender['session'].__globals__, aquamarine_version=lambda: 1):
            with self.assertRaisesRegex(RuntimeError, 'plugin'):
                self.send(self.ipad, encoder='hardware')
        with patch.dict(sender['session'].__globals__, aquamarine_version=lambda: 2):
            with self.assertRaisesRegex(RuntimeError, 'hardware'):
                self.send(self.ipad)
            for version in (6, 7, 8, 9):
                self.connect.return_value = self.enterContext(socket.socket()), version, (1280, 720)
                with self.assertRaisesRegex(RuntimeError, 'DCS9' if version < 9 else 'stop before capture'):
                    self.send(self.ipad, encoder='hardware')
            self.subscribe.assert_called_once()
            args, name, size, legacy = self.subscribe.call_args.args
            self.assertTrue(args.aquamarine and args.spatial and args.interactive)
            self.assertFalse(legacy or args.tablet_window)
            self.assertEqual(name, 'SCREENFERRY-IPAD-' + self.key)
            self.assertFalse(args.fleet_spatial.trackpad)
            guard.close()
            with self.assertRaisesRegex(RuntimeError, 'lease ended'):
                self.send(self.ipad, encoder='hardware')

    def test_android_launch_and_teardown_stay_on_the_pinned_connection(self):
        self.check.side_effect = [self.rows, 'physical-1', '  versionCode=4 minSdk=30\n', b'4321\n']
        with socket.socket() as peer:
            self.connect.return_value = (peer, 5, (1280, 720))
            with self.assertRaisesRegex(RuntimeError, 'stop before capture'):
                self.send(self.android)
        self.assertEqual(self.subscribe.call_args.args[1], 'SCREENFERRY-ANDROID-' + self.key)
        self.assertEqual(self.connect.call_args.args[:2], (4321, None))
        target = ['adb', '-P', '5037', '-t', '37']
        for call in self.check.call_args_list[1:] + self.run.call_args_list:
            self.assertEqual(call.args[0][:5], target)
        self.assertEqual([c.args[0][5:] for c in self.run.call_args_list],
                         [['shell', 'am', 'start', '-n', sender['ACTIVITY']], ['forward', '--remove', 'tcp:4321']])

    def test_ipad_keeps_selected_output_and_never_switches_to_usb(self):
        with socket.socket() as peer:
            self.connect.return_value = (peer, 6, (1280, 720))
            with self.assertRaisesRegex(RuntimeError, 'stop before capture'):
                self.send(self.ipad)
        self.assertEqual(self.subscribe.call_args.args[1], 'SCREENFERRY-IPAD-' + self.key)
        self.connect.side_effect = sender['Lost']('dropped')
        with self.assertRaisesRegex(RuntimeError, 'link closed'):
            self.send(self.ipad)
        self.check.assert_not_called()
        self.run.assert_not_called()

    def test_no_fallback_to_default_device_or_other_modes(self):
        for serial in [None, '', 'ipad:usb', self.ipad + ':other', 'ipad:wifi:' + 'f' * 16]:
            with self.assertRaises(RuntimeError):
                self.send(serial)
        for options in [dict(mirror='eDP-1'), dict(only_screen=True), dict(aquamarine=True),
                        dict(apps=['app:test']), dict(pick_apps=True)]:
            with self.assertRaises(RuntimeError):
                self.send(self.ipad, **options)
        self.check.assert_not_called()
        self.run.assert_not_called()
        self.connect.assert_not_called()
