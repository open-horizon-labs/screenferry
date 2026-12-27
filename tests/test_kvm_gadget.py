"""Disposable configfs model; no UDC, ALSA, V4L2 or NanoKVM is opened."""
import contextlib
import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


module = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'host/kvm-gadget'))
Gadget = module['Gadget']
Camera = module['Camera']
AUDIO, VIDEO = 'uac1.kvmferry', 'uvc.kvmferry'
UDC = '4340000.usb'
STOCK_PCM = '00-00: adc : Onboard : capture 1\n01-00: dac : Onboard : playback 1\n'
USB_PCM = '04-00: UAC1_PCM : UAC1_PCM : playback 1 : capture 1\n'


class GadgetTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.gadget = g = Gadget(self.root, 'riscv64')
        for directory in (g.config, g.functions, g.controller, self.root / 'proc/asound',
                          self.root / 'sys/class/video4linux/video7'):
            directory.mkdir(parents=True)
        binary = self.root / 'usr/local/bin/kvmferry'
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o700)
        udevadm = self.root / 'usr/sbin/udevadm'
        udevadm.parent.mkdir(parents=True)
        udevadm.touch(mode=0o700)
        self.probe = self.root / 'run/udev/data/c81:7'
        self.probe.parent.mkdir(parents=True)
        self.settle = stack.enter_context(patch.object(module['subprocess'], 'run',
                                                       side_effect=self.settle_video))
        self.state = g.controller / 'state'
        self.state.write_text('not attached\n')
        self.pcm = self.root / 'proc/asound/pcm'
        self.pcm.write_text(STOCK_PCM)
        self.function_name = self.root / 'sys/class/video4linux/video7/function_name'
        g.udc.write_text(UDC + '\n')
        self.hids = {}
        for i in range(3):
            name = f'hid.GS{i}'
            directory = g.functions / name
            directory.mkdir()
            (directory / 'report_desc').write_bytes(bytes([i]))
            link = g.config / name
            link.symlink_to(directory)
            self.hids[name] = link.lstat().st_ino
        self.events = []
        self.fail_bind = False
        self.fail_stage = False
        self.cam = g.camera = Mock(spec=Camera)
        self.cam.watcher.return_value = None
        self.cam.ready.return_value = False
        self.cam.start.side_effect = lambda: self.camera(True)
        self.cam.stop.side_effect = lambda: self.camera(False)
        self.write = module['write']
        stack.enter_context(patch.dict(Gadget.change.__globals__, write=self.configfs_write))
        # Model only kernel-created groups and attributes; the helper must manage
        # all function instances, explicit directories and links, even on error.
        mkdir, rmdir = Path.mkdir, Path.rmdir

        def make(path, *args, **kwargs):
            mkdir(path, *args, **kwargs)
            if path == g.video:
                for group in ('control/header', 'control/class/fs', 'control/class/ss',
                              'streaming/header', 'streaming/mjpeg', 'streaming/class/fs',
                              'streaming/class/hs', 'streaming/class/ss'):
                    (path / group).mkdir(parents=True)

        def remove(path):
            if path in (g.video, g.functions / AUDIO):
                self.assertFalse((g.config / path.name).is_symlink())
                self.assertFalse(any(p.is_symlink() for p in path.rglob('*')))
                for item in sorted(path.rglob('*'), reverse=True):
                    if item.is_dir():
                        rmdir(item)
                    else:
                        item.unlink()
            else:
                for attr in path.iterdir():
                    self.assertFalse(attr.is_symlink())
                    attr.unlink()
            rmdir(path)

        stack.enter_context(patch.object(Path, 'mkdir', make))
        stack.enter_context(patch.object(Path, 'rmdir', remove))

    def settle_video(self, *args, **kwargs):
        self.probe.write_text('E:ID_V4L_PRODUCT=4340000.usb\n')
        return Mock(returncode=0)

    def camera(self, active):
        if active and not self.gadget.go:
            self.assertTrue(self.probe.exists(), 'v4l_id still has the first UVC open')
        self.events.append('start' if active else 'stop')
        self.cam.ready.return_value = active

    def configfs_write(self, path, value):
        g = self.gadget
        if path != g.udc:
            if self.fail_stage and path.name == 'wWidth':
                raise OSError('unsupported UVC descriptor')
            self.write(path, value)
            return
        if not value:
            self.assertFalse(self.cam.ready())
            self.events.append('detach')
            self.pcm.write_text(STOCK_PCM)
            self.function_name.unlink(missing_ok=True)
            self.probe.unlink(missing_ok=True)
        else:
            self.assertEqual(value, g.controller.name)
            self.assertEqual(g.udc.read_text(), '\n')
            self.events.append('bind')
            if self.fail_bind:
                self.fail_bind = False
                raise OSError('endpoint allocation failed')
            if VIDEO in g.linked():
                self.function_name.write_text(VIDEO + '\n')
                (self.function_name.parent / 'dev').write_text('81:7')
            if AUDIO in g.linked():
                self.pcm.write_text(STOCK_PCM + USB_PCM)
            if 'uac2.kvmferry' in g.linked():
                self.pcm.write_text(STOCK_PCM + USB_PCM.replace('UAC1_PCM', 'UAC2 PCM'))
        self.write(path, value)

    def assert_stock(self):
        g = self.gadget
        self.assertEqual(g.udc.read_text().strip(), g.controller.name)
        self.assertEqual(g.linked(), set(self.hids))
        self.assertEqual({p.name for p in g.functions.iterdir()}, set(self.hids))
        for i, (name, ino) in enumerate(self.hids.items()):
            self.assertEqual((g.config / name).lstat().st_ino, ino)
            self.assertEqual((g.config / name / 'report_desc').read_bytes(), bytes([i]))
        self.assertFalse(self.cam.ready())

    def go_board(self, module_loaded=True):
        self.gadget = g = Gadget(self.root, 'armv7l')
        g.camera = self.cam
        g.controller.mkdir()
        self.state = g.controller / 'state'
        self.state.write_text('configured')
        g.udc.write_text('8000000.dwc3\n')
        vendor = self.root / 'opt/scripts/usbdev.sh'
        vendor.parent.mkdir(parents=True)
        vendor.touch()
        model = self.root / 'proc/device-tree/model'
        model.parent.mkdir()
        model.write_bytes(b'NanoKVM-Go\0')
        if module_loaded:
            (self.root / 'sys/module/usb_f_uvc').mkdir(parents=True)
        return g

    def test_go_requires_exact_board_and_vendor_layout(self):
        g = self.go_board()
        g.check_board()
        (self.root / 'proc/device-tree/model').write_text('other ARM board')
        with self.assertRaisesRegex(RuntimeError, 'stock NanoKVM'):
            g.check_board()
        self.assert_stock()

    def test_go_duplex_uac2_and_isoc_fit_remaining_dwc3_endpoints(self):
        g = self.go_board()
        self.assertFalse(g.status()['enabled'])
        with self.assertRaisesRegex(RuntimeError, '--rebind'):
            g.change(True)
        self.assertEqual(self.events, [])
        g.change(True, rebind=True)
        self.assertEqual(g.status()['alsa_card'], 4)
        self.settle.assert_not_called()
        self.assertTrue(g.status()['ready'])
        self.assertEqual(g.linked(), set(self.hids) | {'uac2.kvmferry', VIDEO})
        audio = g.config / 'uac2.kvmferry'
        self.assertEqual((audio / 'c_sync').read_text().strip(), 'adaptive')
        for side in ('c', 'p'):
            for attr, expected in [('srate', 48000), ('ssize', 2), ('chmask', 1)]:
                self.assertEqual(int((audio / f'{side}_{attr}').read_text()), expected)
        for attr in ('streaming_bulk', 'streaming_mult', 'streaming_maxburst'):
            self.assertEqual(int((g.video / attr).read_text()), 0)
        self.assertEqual(int((g.video / 'streaming_maxpacket').read_text()), 512)
        g.change(True)
        self.assertEqual(self.events, ['detach', 'bind', 'start'])
        g.change(False, rebind=True)
        self.assert_stock()

    def test_go_missing_uvc_module_leaves_configured_hid_untouched(self):
        g = self.go_board(module_loaded=False)
        self.assertFalse(g.status()['ready'])
        self.assertEqual(g.status()['state'], 'configured')
        with self.assertRaisesRegex(RuntimeError, 'usb_f_uvc'):
            g.change(True, rebind=True)
        self.assertEqual(self.events, [])
        self.assert_stock()

    def test_detached_profile_and_attached_no_ops_preserve_hid(self):
        g = self.gadget
        g.change(True)
        self.assertEqual(g.status(), dict(enabled=True, ready=True, state='not attached',
                                         udc=UDC, alsa_card=4, video='/dev/video7', soft_disconnected=None))
        self.assertEqual(g.linked(), set(self.hids) | {AUDIO, VIDEO})
        for speed in ('fs', 'hs', 'ss'):
            frame = g.video / 'streaming/class' / speed / 'h/m/480p'
            for attr, expected in (('wWidth', 640), ('wHeight', 480),
                                   ('dwFrameInterval', 666666), ('dwDefaultFrameInterval', 666666),
                                   ('dwMaxVideoFrameBufferSize', 524288)):
                self.assertEqual(int((frame / attr).read_text()), expected)
        for speed in ('fs', 'ss'):
            self.assertEqual(int((g.video / 'control/class' / speed / 'h/bcdUVC').read_text()), 0x110)
        self.assertEqual(int((g.video / 'streaming_maxpacket').read_text()), 1024)
        for direction in ('c', 'p'):
            for attr, expected in (('srate', 48000), ('chmask', 1), ('ssize', 2)):
                path = g.config / AUDIO / f'{direction}_{attr}'
                self.assertEqual(int(path.read_text()), expected)
        self.state.write_text('configured')
        g.change(True)
        with self.assertRaisesRegex(RuntimeError, '--rebind'):
            g.change(False)
        self.assertEqual(self.events, ['detach', 'bind', 'start'])
        g.change(False, rebind=True)
        g.change(False)
        self.assertEqual(self.events[-3:], ['stop', 'detach', 'bind'])
        self.assertEqual(self.events.count('detach'), 2)
        self.assert_stock()

    def test_bound_controller_with_inactive_pullup_is_not_ready(self):
        g = self.gadget
        g.change(True)
        debug = self.root / 'sys/kernel/debug/usb' / UDC / 'state'
        debug.parent.mkdir(parents=True)
        debug.write_text('DCFG=0x00840000, DCTL=0x00000002, DSTS=0x00441503\n')
        self.assertTrue(g.status()['enabled'])
        self.assertTrue(g.status()['soft_disconnected'])
        self.assertFalse(g.status()['ready'])
        debug.write_text('DCFG=0x00840000, DCTL=0x00000000, DSTS=0x00441503\n')
        self.assertTrue(g.status()['ready'])

    def test_incomplete_or_busy_audio_never_falls_back_or_unbinds(self):
        g = self.gadget
        g.change(True)
        self.pcm.write_text(STOCK_PCM + '04-00: UAC1_PCM : UAC1_PCM : capture 1\n')
        self.assertFalse(g.status()['ready'])
        self.assertIsNone(g.status()['alsa_card'])
        self.pcm.write_text(STOCK_PCM + USB_PCM)
        status = self.root / 'proc/asound/card4/pcm0p/sub0/status'
        status.parent.mkdir(parents=True)
        status.write_text('state: RUNNING')
        with self.assertRaisesRegex(RuntimeError, 'speaker sessions'):
            g.change(False, rebind=True)
        self.assertTrue(g.status()['ready'])
        self.assertNotIn('stop', self.events)

    def test_all_attached_states_need_opt_in_before_enable(self):
        for state in ('configured', 'suspended', 'addressed', 'powered', 'unknown'):
            self.state.write_text(state)
            with self.assertRaisesRegex(RuntimeError, '--rebind'):
                self.gadget.change(True)
        self.assertEqual(self.events, [])
        self.assert_stock()
        self.gadget.change(True, rebind=True)
        self.assertTrue(self.gadget.status()['ready'])

    def test_other_vendor_functions_cannot_overcommit_fifo_budget(self):
        g = self.gadget
        disk = g.functions / 'mass_storage.disk0'
        disk.mkdir()
        (g.config / disk.name).symlink_to(disk)
        with self.assertRaisesRegex(RuntimeError, 'other USB functions'):
            g.change(True, rebind=True)
        self.assertTrue((g.config / disk.name).samefile(disk))
        self.assertEqual(self.events, [])

    def test_host_appears_while_staging_does_not_force_a_rebind(self):
        g = self.gadget
        stage = g.stage

        def stage_and_attach():
            stage()
            self.state.write_text('configured')

        with patch.object(g, 'stage', stage_and_attach):
            with self.assertRaisesRegex(RuntimeError, '--rebind'):
                g.change(True)
        self.assertEqual(self.events, [])
        self.assert_stock()

    def test_go_rejects_unlinked_vendor_uvc_without_touching_it(self):
        g = self.go_board()
        other = g.functions / 'uvc.usb0'
        other.mkdir()
        with self.assertRaisesRegex(RuntimeError, 'another UVC'):
            g.change(True, rebind=True)
        self.assertTrue(other.is_dir())
        self.assertEqual(self.events, [])

    def test_bad_descriptor_never_interrupts_hid(self):
        self.fail_stage = True
        with self.assertRaisesRegex(OSError, 'unsupported UVC'):
            self.gadget.change(True)
        self.assertEqual(self.events, [])
        self.assert_stock()

    def test_failed_bind_restores_stock_configuration(self):
        self.fail_bind = True
        with self.assertRaisesRegex(OSError, 'endpoint allocation'):
            self.gadget.change(True)
        self.assertEqual(self.events.count('bind'), 2)
        self.assert_stock()

    def test_unfinished_or_unrelated_udev_probe_cannot_race_the_camera_owner(self):
        def wrong_probe(*args, **kwargs):
            self.probe.write_text('E:ID_V4L_PRODUCT=other camera\n')
            return Mock(returncode=0)

        self.settle.side_effect = wrong_probe
        with self.assertRaisesRegex(RuntimeError, 'probing the UVC gadget'):
            self.gadget.change(True)
        self.assertNotIn('start', self.events)
        self.assert_stock()

    def test_udev_timeout_never_opens_a_second_descriptor(self):
        self.settle.side_effect = None
        self.settle.return_value = Mock(returncode=1)
        with self.assertRaisesRegex(RuntimeError, 'udev did not settle'):
            self.gadget.change(True)
        self.assertNotIn('start', self.events)
        self.assert_stock()
    def test_failed_camera_start_closes_owner_before_rollback(self):
        def failed_start():
            self.camera(True)
            raise RuntimeError('camera startup failed')

        self.cam.start.side_effect = failed_start
        with self.assertRaisesRegex(RuntimeError, 'camera startup'):
            self.gadget.change(True)
        self.assertEqual(self.events[-3:], ['stop', 'detach', 'bind'])
        self.assert_stock()

    def test_disable_failure_relinks_media_and_restarts_owner(self):
        g = self.gadget
        g.change(True)
        self.fail_bind = True
        with self.assertRaisesRegex(OSError, 'endpoint allocation'):
            g.change(False)
        self.assertTrue(g.status()['ready'])
        self.assertEqual(self.events[-5:], ['stop', 'detach', 'bind', 'bind', 'start'])


@unittest.skipUnless(sys.platform == 'linux', 'Linux procfs')
class CameraTests(unittest.TestCase):
    def test_probe_distinguishes_listener_from_stale_path_without_connecting(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'camera.sock'
            with patch.dict(Camera.ready.__globals__, SOCKET=path):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    listener.bind(str(path))
                    self.assertFalse(Camera.ready())
                    listener.listen(1)
                    self.assertTrue(Camera.ready())
                    listener.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        listener.accept()
                self.assertFalse(Camera.ready())

    def test_supervisor_recovers_a_failed_launch_and_stops_the_whole_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.sock'
            # First launch exits, second binds a local socket, never a video device.
            app = '''import pathlib, signal, socket, sys
path = pathlib.Path(sys.argv[1])
if not path.exists():
    path.touch()
    sys.exit(1)
path.unlink()
server = socket.socket(socket.AF_UNIX)
server.bind(str(path))
server.listen()
signal.pause()
'''
            argv = module['WATCH_ARGS'][:4] + [sys.executable, '-c', app, str(path)]
            with patch.dict(Camera.start.__globals__, WATCH_ARGS=argv, SOCKET=path,
                            PID_FILE=Path(tmp) / 'watch.pid'):
                camera = Camera()
                try:
                    camera.start()
                    watcher = camera.watcher()
                    self.assertIsNotNone(watcher)
                    Camera().start()
                    self.assertEqual(camera.watcher(), watcher)
                    self.assertTrue(camera.ready())
                finally:
                    camera.stop()
                self.assertFalse(camera.ready())
                self.assertIsNone(camera.watcher())

    def test_reused_pid_never_signals_an_unrelated_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / 'watch.pid'
            pid_file.write_text(str(os.getpid()))
            with patch.dict(Camera.watcher.__globals__, PID_FILE=pid_file, SOCKET=Path(tmp) / 'sock'), \
                    patch.object(os, 'killpg') as kill:
                Camera().stop()
                kill.assert_not_called()
