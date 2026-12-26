from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_workspace as fleet


PIN = fleet.HeadlessSession('work', 'seatless', '42', 'build_1_2', os.getpid(), 123)
UID = os.getuid()
IPAD = '1234567800000001'
ANDROID = '1234567800000002'
SERIAL = {IPAD: 'ipad:wifi:' + IPAD, ANDROID: 'tablet-adb'}
LOGIN = (f'Id=42\nUser={UID}\nSeat=\nVTNr=0\nTTY=\nLockedHint=no\n'
         'Active=yes\nScope=session-42.scope\n')


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.relpath(tmp.name))
        self.proc = self.root / 'proc'
        (self.proc / 'fd').mkdir(parents=True)
        (self.proc / 'exe').symlink_to('Hyprland')
        (self.proc / 'stat').write_text(f'{PIN.pid} (x) y) S ' + '0 ' * 18 + '123 0')
        (self.proc / 'cgroup').write_text('0::/user.slice/session-42.scope/apps\n')
        instance = self.root / 'hypr' / PIN.signature
        instance.mkdir(parents=True)
        self.record = instance / 'hyprland.lock'
        self.record.write_text(f'{PIN.pid}\nwayland-9\n')
        self.monitors = [{'name': 'FALLBACK'}, {'name': 'HEADLESS-1', 'mirrorOf': 'none'}]

        self.ownership = b'unknown'
        class Query(socketserver.BaseRequestHandler):
            def handle(query):
                request = query.request.recv(64)
                if request == b'j/monitors all':
                    query.request.sendall(json.dumps(self.monitors).encode())
                elif request == b'/screenferry:fleet1 all':
                    query.request.sendall(self.ownership)

        ipc = socketserver.UnixStreamServer(str(instance / '.socket.sock'), Query)
        self.addCleanup(ipc.server_close)
        thread = Thread(target=ipc.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(ipc.shutdown)
        wayland = socket.socket(socket.AF_UNIX)
        self.addCleanup(wayland.close)
        wayland.bind(str(self.root / 'wayland-9'))
        wayland.listen(20)
        self.login = self.enterContext(patch.object(subprocess, 'check_output', return_value=LOGIN))

    def resolve(self, pin=PIN):
        return fleet._resolve(pin, self.root, self.proc, UID)

    def test_exact_peers_and_no_unlock(self):
        env = self.resolve()
        self.assertEqual(env['WAYLAND_DISPLAY'], 'wayland-9')
        self.assertEqual(env['HYPRLAND_INSTANCE_SIGNATURE'], PIN.signature)
        self.assertEqual(env['XDG_RUNTIME_DIR'], str(self.root))
        self.assertEqual(self.login.call_args.args[0][:3], ['loginctl', 'show-session', '42'])
        self.assertEqual(self.login.call_count, 1)
        with self.assertRaises(fleet.WorkspaceError):
            fleet._check_peer(self.root / 'wayland-9', PIN.pid + 1, UID)
        with self.assertRaises(fleet.WorkspaceError):
            fleet._check_peer(self.root / 'wayland-9', PIN.pid, UID + 1)

    def test_reject_physical_locked_missing_duplicate_or_foreign_login(self):
        for old, new in [('Seat=', 'Seat=seat0'), ('VTNr=0', 'VTNr=2'), ('TTY=', 'TTY=tty1'),
                         ('LockedHint=no', 'LockedHint=yes'), ('LockedHint=no\n', ''),
                         ('Active=yes', 'Active=no'), ('Id=42', 'Id=1\nId=42'),
                         ('Id=42', 'Id=43'), ('Scope=session-42', 'Scope=session-43')]:
            with self.subTest(new=new), self.assertRaises(fleet.WorkspaceError):
                self.login.return_value = LOGIN.replace(old, new)
                self.resolve()

    def test_compositor_output_and_runtime_isolation(self):
        self.monitors.extend([{'name': 'SCREENFERRY-IPAD-' + IPAD},
                              {'name': 'SCREENFERRY-ANDROID-' + ANDROID}])
        self.resolve()
        for row in [{'name': 'DP-2', 'disabled': True}, {'name': 'WL-1'}, {},
                    {'name': 'HEADLESS-9', 'hardwareDetails': {'backend': 'drm'}},
                    {'name': 'HEADLESS-4', 'hardwareDetails': {'backend': 'wayland'}},
                    {'name': 'HEADLESS-3', 'locked': True},
                    {'name': 'HEADLESS-4', 'mirrorOf': 'HEADLESS-1'}]:
            with self.subTest(row=row), self.assertRaises(fleet.WorkspaceError):
                self.monitors[-1] = row
                self.resolve()
        self.monitors = []
        self.resolve()
        self.root.chmod(0o755)
        with self.assertRaisesRegex(fleet.WorkspaceError, 'private'):
            self.resolve()

    def test_first_spatial_attach_needs_fleet_commands_but_flat_does_not(self):
        self.assertEqual(self.resolve()['WAYLAND_DISPLAY'], 'wayland-9')
        with self.assertRaisesRegex(fleet.WorkspaceError, 'fleet plugin'):
            fleet._resolve(PIN, self.root, self.proc, UID, spatial=True)
        self.ownership = b'ok'
        self.assertEqual(fleet._resolve(PIN, self.root, self.proc, UID, spatial=True), self.resolve())
        self.monitors.append({'name': 'DP-3'})
        with self.assertRaises(fleet.WorkspaceError):
            fleet._resolve(PIN, self.root, self.proc, UID, spatial=True)

    def test_app_names_require_current_plugin_ownership_and_the_exact_parent_suffix(self):
        self.monitors.extend([{'name': 'SCREENFERRY-IPAD-' + IPAD},
                              {'name': 'SCREENFERRY-APP-00000001-17'}])
        with self.assertRaisesRegex(fleet.WorkspaceError, 'Unowned'):
            self.resolve()
        self.ownership = b'ok'
        self.resolve()
        for suffix in ('00000002-17', '00000001-0', '00000001-01', '00000001-65536', IPAD + '-17'):
            self.monitors[-1] = {'name': 'SCREENFERRY-APP-' + suffix}
            with self.subTest(suffix=suffix), self.assertRaises(fleet.WorkspaceError):
                self.resolve()
        for extra in [dict(locked=True), dict(private=True), dict(mirrorOf='HEADLESS-1'), dict(disabled=True)]:
            self.monitors[-1] = dict(name='SCREENFERRY-APP-00000001-17', **extra)
            with self.subTest(extra=extra), self.assertRaises(fleet.WorkspaceError):
                self.resolve()

    def test_reject_mismatched_dead_or_replaced_process(self):
        for pid, status in [(PIN.pid + 1, 'S'), (PIN.pid, 'Z')]:
            (self.proc / 'stat').write_text(f'{pid} (x) {status} ' + '0 ' * 18 + '123 0')
            with self.assertRaisesRegex(fleet.WorkspaceError, 'changed'):
                self.resolve()
        (self.proc / 'stat').write_text(f'{PIN.pid} (x) S ' + '0 ' * 18 + '123 0')
        (self.proc / 'exe').unlink()
        (self.proc / 'exe').symlink_to('other')
        with self.assertRaisesRegex(fleet.WorkspaceError, 'changed'):
            self.resolve()

    def test_reject_ambiguous_socket_reused_pid_and_wrong_scope(self):
        with self.assertRaises(fleet.WorkspaceError):
            self.resolve(replace(PIN, start_ticks=124))
        (self.proc / 'cgroup').write_text('0::/session-420.scope\n')
        with self.assertRaisesRegex(fleet.WorkspaceError, 'scope'):
            self.resolve()
        (self.proc / 'cgroup').write_text('0::/user.slice/session-42.scope\n')
        for record in [f'{PIN.pid}\nwayland-9\nwayland-2', f'{PIN.pid}\n../wayland-9', '1\nwayland-9']:
            self.record.write_text(record)
            with self.assertRaisesRegex(fleet.WorkspaceError, 'socket identity'):
                self.resolve()

    def test_physical_device_fds_disqualify_even_seatless_session(self):
        for major, minor in [(13, 65), (226, 0), (226, 128)]:
            info = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(major, minor))
            fd = SimpleNamespace(stat=lambda: info)
            with patch.object(Path, 'iterdir', return_value=iter([fd])):
                if minor == 128:
                    self.assertEqual(self.resolve()['WAYLAND_DISPLAY'], 'wayland-9')
                else:
                    with self.assertRaisesRegex(fleet.WorkspaceError, 'physical'):
                        self.resolve()

    def test_explicit_target_and_unavailable_logind(self):
        for field, value in [('workspace_id', ''), ('seat_id', 'seat0'), ('session_id', ''),
                             ('session_id', 'auto'), ('session_id', 'self'),
                             ('signature', '../x'), ('pid', 0), ('start_ticks', None)]:
            with self.assertRaises(fleet.WorkspaceError):
                replace(PIN, **{field: value})
        self.login.side_effect = subprocess.TimeoutExpired('loginctl', 3)
        with self.assertRaises(fleet.WorkspaceError):
            fleet.discover(PIN)
        with patch.object(sys, 'platform', 'win32'), self.assertRaises(fleet.WorkspaceError):
            fleet.discover(PIN)


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.workspace = fleet.Workspace(PIN)
        root = os.path.relpath(self.enterContext(tempfile.TemporaryDirectory(dir='.')))
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root))
        self.route = Path(root) / 'daylight-display' / f'wifi-{IPAD}.sock'
        self.route.parent.mkdir(mode=0o700)
        bridge = self.enterContext(socket.socket(socket.AF_UNIX))
        bridge.bind(str(self.route))
        bridge.listen()
        self.lookup = self.enterContext(patch.object(fleet, 'discover', return_value={
            'WAYLAND_DISPLAY': 'wayland-9', 'HYPRLAND_INSTANCE_SIGNATURE': PIN.signature,
            'XDG_RUNTIME_DIR': root, 'XDG_SESSION_ID': '42'}))
        self.children = {}
        spawn = subprocess.Popen

        def isolated(argv, *, env):
            self.assertEqual(argv[:2], [sys.executable, str(fleet._SENDER)])
            # No sender, media or device access. Observe actual child argv and environment.
            code = ('import json,os,sys; print(json.dumps([sys.argv[1:], '
                    '{k:os.getenv(k) for k in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", '
                    '"DISPLAY", "WAYLAND_SOCKET", "XDG_SEAT", "SCREENFERRY_FLEET", '
                    '"SCREENFERRY_FLEET_DEVICE", "SCREENFERRY_FLEET_GENERATION", '
                    '"SCREENFERRY_FLEET_INPUT","SCREENFERRY_FLEET_RESUME")}]),flush=True); sys.stdin.read()')
            child = spawn([sys.executable, '-c', code, *argv[2:]], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            self.addCleanup(child.stdout.close)
            self.addCleanup(child.stdin.close)
            self.addCleanup(child.wait, timeout=3)
            self.addCleanup(child.kill)
            self.children[child.pid] = child
            return child

        self.spawn = self.enterContext(patch.object(subprocess, 'Popen', side_effect=isolated))

    def attach(self, device, generation=1):
        return self.workspace.attach('work', device, generation, 'display', serial=SERIAL[device],
                                     input_roles=('keyboard', 'trackpad') if device == IPAD else ())

    def test_parallel_extensions_empty_workspace_and_reattach(self):
        devices = [IPAD, ANDROID]
        with patch.dict(os.environ, WAYLAND_DISPLAY='wayland-0', WAYLAND_SOCKET='8',
                        DISPLAY=':0', XDG_SEAT='seat0', SCREENFERRY_FLEET_INPUT='mouse',
                        SCREENFERRY_FLEET_RESUME='1'), ThreadPoolExecutor(2) as pool:
            pids = list(pool.map(self.attach, devices))
        self.assertNotEqual(*pids)
        for device, pid in zip(devices, pids):
            args, env = json.loads(self.children[pid].stdout.readline())
            self.assertEqual(args, ['--serial=' + SERIAL[device]])
            self.assertEqual(env, {'WAYLAND_DISPLAY': 'wayland-9', 'HYPRLAND_INSTANCE_SIGNATURE': PIN.signature,
                                   'WAYLAND_SOCKET': None, 'DISPLAY': None, 'XDG_SEAT': None,
                                   'SCREENFERRY_FLEET': '1', 'SCREENFERRY_FLEET_DEVICE': device,
                                   'SCREENFERRY_FLEET_GENERATION': '1',
                                   'SCREENFERRY_FLEET_RESUME': None,
                                   'SCREENFERRY_FLEET_INPUT': 'keyboard,trackpad' if device == IPAD else ''})
        self.assertTrue(self.workspace.detach('work', IPAD, 1, 'display'))
        self.assertIsNone(self.workspace.poll('work', ANDROID, 1, 'display'))
        self.assertTrue(self.workspace.detach('work', ANDROID, 1, 'display'))
        for device in devices:
            self.attach(device, 2)
            self.assertFalse(self.workspace.detach('work', device, 1, 'display'))
            self.assertIsNone(self.workspace.poll('work', device, 2, 'display'))

    def test_resume_only_for_flat_display_and_not_from_environment(self):
        with self.assertRaises(fleet.WorkspaceError):
            self.workspace.attach('work', ANDROID, 1, 'display', serial=SERIAL[ANDROID], resume=True)
        with self.assertRaises(fleet.WorkspaceError):
            self.workspace.attach('work', IPAD, 1, 'display', serial=SERIAL[IPAD], spatial_fd=3, resume=True)
        self.spawn.assert_not_called()
        for generation, resume in enumerate((True, False), 1):
            pid = self.workspace.attach('work', IPAD, generation, 'display', serial=SERIAL[IPAD], resume=resume)
            _, env = json.loads(self.children[pid].stdout.readline())
            self.assertEqual(env['SCREENFERRY_FLEET_RESUME'], '1' if resume else '0')
            self.workspace.detach('work', IPAD, generation, 'display')

    def test_invalidated_desktop_stops_sender_during_poll(self):
        child = self.children[self.attach(IPAD)]
        self.lookup.side_effect = fleet.WorkspaceError('compositor changed')
        with self.assertRaisesRegex(fleet.WorkspaceError, 'changed'):
            self.workspace.poll('work', IPAD, 1, 'display')
        self.assertIsNotNone(child.poll())
        self.assertTrue(self.workspace.detach('work', IPAD, 1, 'display'))

    def test_route_requires_private_socket_in_selected_runtime(self):
        with patch.dict(os.environ, XDG_RUNTIME_DIR='other'), self.assertRaises(fleet.WorkspaceError):
            self.attach(IPAD)
        self.route.parent.chmod(0o755)
        with self.assertRaises(fleet.WorkspaceError):
            self.attach(IPAD)
        self.route.parent.chmod(0o700)
        self.route.unlink()
        with self.assertRaises(fleet.WorkspaceError):
            self.attach(IPAD)
        self.route.touch()
        with self.assertRaises(fleet.WorkspaceError):
            self.attach(IPAD)
        self.spawn.assert_not_called()

    def test_no_implicit_roles_or_fallback(self):
        for role in ('mic', 'speaker', 'usb', 'camera', ''):
            with self.assertRaises(fleet.WorkspaceError):
                self.workspace.attach('work', IPAD, 1, role, serial=SERIAL[IPAD])
        for args in [('wrong', IPAD, 1, 'usb1'), ('work', '', 1, 'usb1'),
                     ('work', IPAD, True, 'usb1'), ('work', IPAD, 1, ''),
                     ('work', IPAD, 1, 'ipad:usb'), ('work', ANDROID, 1, SERIAL[IPAD]),
                     ('work', IPAD, 0, SERIAL[IPAD]), ('work', 'device', 1, 'usb1')]:
            with self.assertRaises(fleet.WorkspaceError):
                self.workspace.attach(*args[:3], 'display', serial=args[3])
        for device, roles in ((IPAD, ['mic']), (ANDROID, ['keyboard'])):
            with self.assertRaises(fleet.WorkspaceError):
                self.workspace.attach('work', device, 1, 'display', serial=SERIAL[device], input_roles=roles)
        self.lookup.assert_not_called()
        self.lookup.side_effect = fleet.WorkspaceError('locked')
        with self.assertRaises(fleet.WorkspaceError):
            self.attach(IPAD)
        self.spawn.assert_not_called()

    def test_duplicate_transport_stale_generation_and_child_exit(self):
        child = self.children[self.attach(ANDROID)]
        with self.assertRaises(fleet.WorkspaceError):
            self.workspace.attach('work', IPAD, 1, 'display', serial=SERIAL[ANDROID])
        with self.assertRaises(fleet.WorkspaceError):
            self.attach(ANDROID, 2)
        child.kill()
        child.wait(timeout=3)
        self.assertLess(self.workspace.poll('work', ANDROID, 1, 'display'), 0)
        with self.assertRaises(fleet.WorkspaceError):
            self.attach(ANDROID)
        self.attach(ANDROID, 2)
        with self.assertRaises(fleet.WorkspaceError):
            self.workspace.poll('work', ANDROID, 1, 'display')
