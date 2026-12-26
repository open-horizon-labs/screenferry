"""Set SCREENFERRY_TEST_HEADLESS=1 for bwrap; add SCREENFERRY_TEST_AQUAMARINE=1 for input."""
from contextlib import nullcontext
import fcntl
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import fleet_seat as seat
import fleet_workspace as workspace


BASE = 'workspace = "test"\naddress = "100.64.0.1"\n'


class ProvisionTests(unittest.TestCase):
    def test_refuses_graphical_launcher_before_spawn(self):
        with patch.dict(os.environ, {'WAYLAND_DISPLAY': 'wayland-0'}), \
                patch.object(subprocess, 'Popen') as spawn, self.assertRaises(workspace.WorkspaceError):
            seat.run(BASE, [])
        spawn.assert_not_called()

    def test_generated_config_round_trips_without_overriding_a_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pin = workspace.HeadlessSession('test', 'seatless', '9', 'build_2_3', 222, 444)
            destination = root / 'published.toml'
            seat._publish(BASE, pin, root, destination)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            settings = tomllib.loads(destination.read_text())
            actual = workspace.HeadlessSession(settings['workspace'], 'seatless', **settings.pop('linux'))
            self.assertEqual(actual, pin)
            self.assertEqual(settings, tomllib.loads(BASE))
            with self.assertRaises(ValueError):
                seat._settings(destination.read_text())

    def test_notify_only_after_verified_pin_and_repin_after_loss(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            runtime = Path(tmp)
            notify.bind(str(runtime / 'notify'))
            notify.setblocking(False)
            path = runtime / 'screenferry-seat/host.toml'
            path.parent.mkdir(mode=0o700)
            path.write_text('stale')
            child = Mock(pid=1234)

            def lost():
                self.assertEqual(notify.recv(128), b'READY=1')
                pin = tomllib.loads(path.read_text())['linux']
                self.assertEqual((pin['pid'], pin['start_ticks']), (child.pid, ticks))
                return -9

            child.wait.side_effect = lost
            with patch.dict(os.environ, NOTIFY_SOCKET=str(runtime / 'notify')), \
                    patch.object(seat, '_login', return_value=(runtime, '9')), \
                    patch.object(seat, '_compositor', return_value=nullcontext((child, 'build_2_3'))), \
                    patch.object(workspace, '_start_ticks', side_effect=[111, 222, 333]), \
                    patch.object(workspace, 'discover', return_value={}), patch.object(seat, '_bootstrap'), \
                    patch.object(seat, '_load_plugin', side_effect=[workspace.WorkspaceError('wrong version'), None]):
                with self.assertRaisesRegex(workspace.WorkspaceError, 'wrong version'):
                    seat.run(BASE + 'aquamarine = true', [])
                self.assertFalse(path.exists())
                with self.assertRaises(BlockingIOError):
                    notify.recv(128)
                for ticks, config in [(222, BASE + 'aquamarine = true'), (333, BASE)]:
                    self.assertEqual(seat.run(config, []), -9)
                    self.assertFalse(path.exists())

    def test_plugin_requires_success_and_exact_identity(self):
        with self.assertRaises(ValueError):
            seat._settings(BASE + 'aquamarine = "yes"')
        for reply, listing in [('load failed', []), ('ok', []), ('ok', [{'name': 'other', 'version': '2'}]),
                               ('ok', [{'name': 'screenferry', 'version': '1'}])]:
            with self.subTest(reply=reply, listing=listing), patch.object(seat, '_PLUGIN', Path(__file__)), \
                    patch.object(subprocess, 'check_output', side_effect=[reply, json.dumps(listing)]), \
                    self.assertRaises(workspace.WorkspaceError):
                seat._load_plugin({})

    def test_only_abandoned_socket_can_be_retired(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wayland-1'
            with open(str(path) + '.lock', 'w') as lock:
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind(str(path))
                    server.listen()
                    with self.assertRaises(workspace.WorkspaceError):
                        seat._remove_stale_socket(path)
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    seat._remove_stale_socket(path)
                self.assertTrue(path.is_socket())
            seat._remove_stale_socket(path)
            self.assertFalse(path.exists())

    @unittest.skipUnless(shutil.which('pipewire') and shutil.which('pw-dump'), 'requires PipeWire')
    def test_graph_uses_published_workspace_and_recovers_abandoned_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            (runtime / 'screenferry-seat').mkdir(mode=0o700)
            (runtime / 'screenferry-seat/host.toml').write_text(BASE)
            endpoint = runtime / seat.remote_name('test')
            portal = runtime / (endpoint.name + '-portal')
            for path in (endpoint, portal):
                with socket.socket(socket.AF_UNIX) as stale:
                    stale.bind(str(path))
                Path(str(path) + '.lock').touch()
            env = dict(PATH=os.defpath, HOME=tmp, XDG_RUNTIME_DIR=tmp, PIPEWIRE_RUNTIME_DIR=tmp)
            cmd = [sys.executable, '-B', ROOT / 'host/systemd/graph.py']
            subprocess.run([*cmd, 'prepare'], env=env, timeout=3, check=True)
            with subprocess.Popen([*cmd, 'start'], env=env) as graph:
                try:
                    subprocess.run([*cmd, 'ready'], env=env, timeout=9, check=True)
                    for path in (endpoint, portal):
                        self.assertTrue(path.is_socket())
                        with self.assertRaises(BlockingIOError):
                            seat._remove_stale_socket(path)
                    self.assertFalse((runtime / 'pipewire-0').exists())
                finally:
                    workspace._stop(graph)

    def test_no_adoption_of_foreign_or_ambiguous_instances(self):
        with tempfile.TemporaryDirectory(dir='.') as tmp, socket.socket(socket.AF_UNIX) as listener, \
                subprocess.Popen(['sleep', '5']) as child:
            root = Path(os.path.relpath(tmp))
            instance = root / 'other'
            instance.mkdir(mode=0o700)
            lock = instance / 'hyprland.lock'
            lock.write_text(f'{os.getpid()}\nwayland-1\n')
            listener.bind(str(instance / '.socket.sock'))
            try:
                with self.assertRaisesRegex(workspace.WorkspaceError, 'new process'):
                    seat._new_instance(child, root, set())
                another = root / 'ours'
                another.mkdir(mode=0o700)
                (another / 'hyprland.lock').write_text(f'{child.pid}\nwayland-2\n')
                with self.assertRaisesRegex(workspace.WorkspaceError, 'Ambiguous'):
                    seat._new_instance(child, root, set())
            finally:
                workspace._stop(child)

    @unittest.skipUnless(os.getenv('SCREENFERRY_TEST_HEADLESS') == '1', 'requires bwrap, renderD128 and foot')
    def test_live_headless(self):
        # No host sockets, bus, home, input, primary DRM device or network.
        plugin = []
        if os.environ.get('SCREENFERRY_TEST_AQUAMARINE') == '1':
            plugin = ['--ro-bind', str(seat._PLUGIN), '/suite/build/screenferry-aquamarine.so',
                      '--ro-bind', str(ROOT / 'build/daylight-touch'), '/suite/build/daylight-touch']
        subprocess.run([
            'bwrap', '--die-with-parent', '--unshare-all', '--ro-bind', '/usr', '/usr',
            '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib', '/lib64', '--symlink', 'usr/bin', '/bin',
            '--ro-bind', '/etc/fonts', '/etc/fonts', '--ro-bind', '/etc/passwd', '/etc/passwd',
            '--ro-bind', '/etc/group', '/etc/group', '--ro-bind', '/sys', '/sys',
            '--dev', '/dev', '--dev-bind', '/dev/dri/renderD128', '/dev/dri/renderD128',
            '--proc', '/proc', '--tmpfs', '/tmp', '--tmpfs', '/run', '--tmpfs', '/home',
            '--ro-bind', str(ROOT / 'host'), '/suite/host',
            '--ro-bind', str(seat._BACKEND), '/suite/build/fleet-headless.so',
            *plugin,
            '--ro-bind', str(Path(__file__).resolve()), '/suite/tests/test_fleet_seat.py',
            '--chdir', '/suite/tests', '--clearenv', '--setenv', 'HOME', '/home/seat',
            '--setenv', 'PATH', '/usr/bin', '/usr/bin/python', '-B', '-c',
            'from test_fleet_seat import _exercise; _exercise()'], check=True, timeout=25)


def _exercise():
    # Launch only the native compositor in the disposable namespace. No login
    # service or listener is present, and no [linux] record is issued here.
    runtime = Path('/run/seat')
    runtime.mkdir(mode=0o700)
    Path.home().mkdir(mode=0o700)
    env = seat._environment(runtime, 'fixture', 'test')
    ipad = 'SCREENFERRY-IPAD-1234567890123456'
    android = 'SCREENFERRY-ANDROID-1234567890123457'

    def query(*args):
        return json.loads(subprocess.check_output(['hyprctl', '-j', *args], env=env, timeout=3))

    def transition(action, output):
        kind = ['headless'] if action == 'create' else []
        result = subprocess.check_output(['hyprctl', 'output', action, *kind, output], env=env, timeout=3)
        assert result.strip() == b'ok', result

    # A SIGKILL leaves the socket and lock behind in this same runtime.
    with seat._compositor(Path('/tmp'), env) as (first, _):
        first.kill()
        first.wait()
    with seat._compositor(Path('/tmp'), env) as (child, signature):
        proc = Path(f'/proc/{child.pid}')
        ticks = workspace._start_ticks(proc, child.pid)
        instance = runtime / 'hypr' / signature
        pid, wayland = (instance / 'hyprland.lock').read_text().splitlines()
        assert pid == str(child.pid)
        env.update(WAYLAND_DISPLAY=wayland, HYPRLAND_INSTANCE_SIGNATURE=signature)
        ipc = instance / '.socket.sock'
        workspace._check_peer(ipc, child.pid, os.getuid(), compositor=True)
        workspace._check_peer(runtime / wayland, child.pid, os.getuid())
        subprocess.run(['hyprctl', 'reload'], env=env, check=True, timeout=3)
        assert not any(query('configerrors'))
        assert not query('monitors', 'all')
        seat._bootstrap(env)
        if seat._PLUGIN.exists():
            seat._load_plugin(env)

        def terminal(title):
            # Read only synthetic input in this isolated seat, never a shell.
            reader = ('import os, sys, tty; tty.setraw(0); f=open(sys.argv[1], "wb", buffering=0)\n'
                      'while data := os.read(0, 128): f.write(data)')
            return subprocess.Popen(['foot', '--title=' + title, sys.executable, '-c', reader,
                                     str(runtime / title)], env=env)

        apps = {ipad: terminal('First')}
        addresses = {}
        try:
            for action, output, expected in [(None, None, {'FALLBACK'}), ('create', ipad, {ipad}),
                    ('create', android, {ipad, android}), ('remove', ipad, {android}),
                    ('remove', android, {'FALLBACK'}), ('create', android, {android}),
                    ('create', ipad, {ipad, android}), ('remove', android, {ipad})]:
                if action:
                    transition(action, output)
                if output == android and android not in apps:
                    focus = f'hl.dispatch(hl.dsp.focus({{monitor="{android}"}}))'
                    subprocess.run(['hyprctl', 'eval', focus], env=env, check=True, timeout=3)
                    apps[android] = terminal('Second')
                deadline = time.monotonic() + 2
                while True:
                    monitors = {m['name']: m for m in query('monitors', 'all')}
                    clients = {w['pid']: w for w in query('clients') if w['mapped'] and not w['hidden']}
                    if monitors.keys() == expected and clients.keys() == {app.pid for app in apps.values()}:
                        # The remaining display must keep its own active workspace.
                        # When both return, each app must be visible on its original output.
                        if all(clients[apps[name].pid]['monitor'] == monitors[name]['id'] and
                               clients[apps[name].pid]['workspace']['id'] == monitors[name]['activeWorkspace']['id']
                               for name in expected & apps.keys()):
                            break
                    if time.monotonic() >= deadline:
                        raise AssertionError((expected, monitors, clients))
                    time.sleep(.03)
                for pid, window in clients.items():
                    assert addresses.setdefault(pid, window['address']) == window['address']
                assert workspace._start_ticks(proc, child.pid) == ticks
                workspace._check_peer(ipc, child.pid, os.getuid(), compositor=True)
                print(sorted(expected), 'compositor', child.pid, 'apps', addresses, flush=True)
                if action == 'create':
                    with patch.dict(os.environ, env, SCREENFERRY_FLEET_PID=str(child.pid), SCREENFERRY_FLEET_RESUME='0'):
                        workspace.present_flat(output, False)

            replacement = 'SCREENFERRY-IPAD-1234567890123458'

            def attach(name, resume):
                transition('create', name)
                with patch.dict(os.environ, env, SCREENFERRY_FLEET_PID=str(child.pid), SCREENFERRY_FLEET_RESUME=str(int(resume))):
                    workspace.present_flat(name, resume)

            def check_visible(first, second):
                deadline = time.monotonic() + 2
                while True:
                    screens = {m['id']: m for m in query('monitors')}
                    visible = {}
                    for client in query('clients'):
                        assert client['address'] == addresses[client['pid']]
                        m = screens[client['monitor']]
                        if client['mapped'] and not client['hidden'] and client['workspace']['id'] == m['activeWorkspace']['id']:
                            visible[client['title']] = m['name']
                    if [visible.get('First'), visible.get('Second')] == [first, second]:
                        return
                    if time.monotonic() >= deadline:
                        raise AssertionError((first, second, visible, query('workspaces')))
                    time.sleep(.03)

            # Android left. Its terminal is still running behind the iPad.
            check_visible(ipad, None)
            attach(replacement, False)
            check_visible(ipad, None)
            # A spare screen may legitimately be empty. Hotplug elsewhere
            # must not expose a parked terminal on that already-live screen.
            transition('remove', ipad)
            check_visible(None, None)
            attach(ipad, False)
            check_visible(ipad, None)
            transition('remove', replacement)
            attach(replacement, True)
            check_visible(ipad, replacement)
            # A returning original device must not steal back the new screen.
            attach(android, True)
            check_visible(ipad, replacement)
            if seat._PLUGIN.exists():
                _check_replacement_input(env, runtime, replacement, android)
            transition('remove', android)
            transition('remove', replacement)
            transition('remove', ipad)
            attach(ipad, False)
            check_visible(ipad, None)
            attach(android, True)
            check_visible(ipad, android)
            print('Restored both original clients on replacement screens', flush=True)

            # With two missing screens, a new device cannot guess between
            # them. Rejoining one original leaves a single eligible group.
            attach(replacement, False)
            focus = f'hl.dispatch(hl.dsp.focus({{monitor="{replacement}"}}))'
            subprocess.run(['hyprctl', 'eval', focus], env=env, check=True, timeout=3)
            apps[replacement] = terminal('Third')
            deadline = time.monotonic() + 2
            while True:
                third = next((c for c in query('clients') if c['pid'] == apps[replacement].pid and c['mapped']), None)
                if third:
                    addresses[third['pid']] = third['address']
                    break
                assert time.monotonic() < deadline
                time.sleep(.03)
            transition('remove', replacement)
            transition('remove', android)
            spare = 'SCREENFERRY-ANDROID-1234567890123459'
            attach(spare, True)
            check_visible(ipad, None)
            assert not next(m for m in query('monitors') if m['name'] == spare)['activeWorkspace']['id'] in {
                c['workspace']['id'] for c in query('clients')}
            transition('remove', spare)
            attach(replacement, False)
            attach(spare, True)
            check_visible(ipad, spare)
            assert not any(query('configerrors'))
        finally:
            for app in apps.values():
                workspace._stop(app)


def _check_replacement_input(env, runtime, destination, empty):
    import ipad_input

    def send(channel, action, usage=0, position=0):
        channel.send(struct.pack('>BHHH', action, position, position, usage))

    def type_key(usage, expected):
        send(active, 17, usage)
        send(active, 18, usage)
        deadline = time.monotonic() + 1
        while (runtime / 'Second').read_bytes() != expected:
            assert time.monotonic() < deadline, (expected, (runtime / 'Second').read_bytes())
            time.sleep(.01)
        assert not (runtime / 'First').read_bytes()

    with ipad_input.open_channel(env, destination, 'a' * 16, 1, ['keyboard', 'mouse']) as active:
        send(active, 19, 3)
        send(active, 1, position=32768)
        send(active, 2, position=32768)
        type_key(4, b'a')
        # The original screen's own virtual keyboard changes the seat keymap
        # without changing focus. The replacement must keep accepting input.
        with ipad_input.open_channel(env, empty, 'b' * 16, 2, ['keyboard']) as other:
            send(other, 19, 1)
            send(other, 17, 7)
            send(other, 18, 7)
            type_key(5, b'ab')
            send(active, 17, 225)
            type_key(6, b'abC')
        type_key(7, b'abCD')
        send(active, 18, 225)
        type_key(8, b'abCDe')
