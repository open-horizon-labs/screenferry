"""Exercise the installed Linux APIs without inheriting a desktop or bus."""

import base64
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest


AGENT = Path(__file__).resolve().parents[1] / 'host/agent_linux.py'
PYTHON = '/usr/bin/python3'
REGISTRY = shutil.which('at-spi2-registryd', path='/usr/lib:/usr/libexec')
GTK_APP = '''
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk

Gtk.Settings.get_default().set_property('gtk-enable-animations', False)

main = Gtk.Window(title='Form')
other = Gtk.Window(title='Other')
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
main.add(box)
entry = Gtk.Entry(text='initial')
entry.get_accessible().set_name('Input')
box.add(entry)
box.add(Gtk.Entry(text='not-for-agents', visibility=False))
box.add(Gtk.Button(label='Disabled', sensitive=False))
box.add(Gtk.Label(label='L' * 600, ellipsize=3))
submit = Gtk.Button(label='Apply')
submit.connect('clicked', lambda _: submit.set_label(entry.get_text()))
box.add(submit)
# Give the disposable form a known hit at (12, 12), independent of theme.
box.reorder_child(submit, 0)
submit.grab_focus()
move = Gtk.Button(label='Move')
def move_entry(_):
    box.remove(entry)
    other.add(entry)
    other.show_all()
move.connect('clicked', move_entry)
box.add(move)
close = Gtk.Button(label='Close')
close.connect('clicked', lambda _: main.destroy())
box.add(close)
# Map Form into its final tile. Otherwise grim can see its initial full-width
# buffer while Sway already reports the narrower two-window layout.
other.show_all()
main.show_all()
Gtk.main()
'''


def eventually(fn):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(.025)
    raise AssertionError('Private desktop did not reach expected state')


@unittest.skipUnless(REGISTRY and os.getuid() and all(shutil.which(command) for command in
                    ('dbus-run-session', 'sway', 'swaymsg', 'grim', 'gdbus')), 'Needs Sway, grim and AT-SPI')
class LinuxAgentTests(unittest.TestCase):
    def launch(self, *args, **env):
        process = subprocess.Popen(args, env=self.env | env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        def stop():
            process.stdin.close()
            if args[0] != 'dbus-run-session':
                process.terminate()
            process.wait(timeout=3)
            process.stdout.close()
        self.addCleanup(stop)
        return process

    def setUp(self):
        runtime = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(runtime)
        self.env = dict(PATH=f'{runtime}:/usr/bin', HOME=runtime, XDG_RUNTIME_DIR=runtime,
                        XDG_SESSION_ID='test', XDG_SESSION_TYPE='wayland', LANG='C.UTF-8',
                        WLR_BACKENDS='headless', WLR_RENDERER='pixman', GDK_BACKEND='wayland',
                        GTK_A11Y='atspi', GIO_USE_VFS='local', GSETTINGS_BACKEND='memory',
                        DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={runtime}/none')
        if subprocess.call([PYTHON, '-c', "import gi; gi.require_version('Gtk','3.0'); "
                            "gi.require_version('Atspi','2.0')"], env=self.env):
            self.skipTest('Needs GTK 3 and AT-SPI GI bindings')
        # Only logind is simulated: do not consult or change the developer's login.
        self.lock = root / 'locked'
        login = root / 'loginctl'
        login.write_text('#!/bin/sh\necho User=$(id -u)\necho Active=yes\n'
                         'if test -e "$HOME/locked"; then echo LockedHint=yes; else echo LockedHint=no; fi\n')
        login.chmod(0o700)
        bus = self.launch('dbus-run-session', '--', PYTHON, '-c',
                          "import os, sys; print(os.environ['DBUS_SESSION_BUS_ADDRESS'], flush=True); sys.stdin.read()")
        address = bus.stdout.readline().strip()
        self.assertTrue(address.startswith('unix:'))
        self.env.update(DBUS_SESSION_BUS_ADDRESS=address, AT_SPI_BUS_ADDRESS=address)
        self.launch(REGISTRY)
        subprocess.run(['gdbus', 'wait', '--session', '--timeout', '3', 'org.a11y.atspi.Registry'],
                       env=self.env, check=True)
        self.env.update(self.compositor(root))
        self.launch(PYTHON, '-c', GTK_APP)
        self.agent = self.launch(PYTHON, AGENT)
        windows = eventually(lambda: (w if len(w := self.ask('list_windows')['windows']) == 2 else None))
        self.ids = {w['name']: w['window_id'] for w in windows}
        self.assertEqual(set(self.ids), {'Form', 'Other'})

    def compositor(self, root):
        desktop = self.env
        self.env = {k: v for k, v in desktop.items() if k not in ('SWAYSOCK', 'WAYLAND_DISPLAY')}
        self.launch('sway', '-c', '/dev/null', XDG_RUNTIME_DIR=str(root))
        self.env = desktop
        ipc = eventually(lambda: next((p for p in root.glob('sway-ipc.*.sock') if p.is_socket()), None))
        display = eventually(lambda: next((p for p in root.glob('wayland-*') if p.is_socket()), None))
        return dict(XDG_RUNTIME_DIR=str(root), SWAYSOCK=str(ipc), WAYLAND_DISPLAY=display.name)

    def ask(self, op, **args):
        print(json.dumps({'op': op, **args}), file=self.agent.stdin, flush=True)
        return json.loads(self.agent.stdout.readline())

    def find(self, name, window='Form'):
        rows = self.ask('inspect_window', window_id=self.ids[window], limit=100)['elements']
        return next((row for row in rows if row['name'] == name), None)

    def test_native_actions_revalidate_live_window_and_ancestry(self):
        window = self.ids['Form']
        preview = self.ask('inspect_window', window_id=window, limit=2)
        self.assertTrue(preview['truncated'])
        self.assertEqual([(n['window_id'], n['depth']) for n in preview['elements']], [(window, 0), (window, 1)])
        rows = self.ask('inspect_window', window_id=window, limit=100)['elements']
        self.assertNotIn('not-for-agents', str(rows))
        password = next(r for r in rows if r['role'] == 'password')
        self.assertNotIn('value', password)
        self.assertEqual(password['actions'], [])
        self.assertIn('error', self.ask('set_value', element_id=password['element_id'], value='hidden'))
        self.assertFalse(self.find('Disabled')['enabled'])
        self.assertEqual(self.find('Disabled')['actions'], [])
        self.assertTrue(self.find('L' * 512))
        entry = self.find('Input')
        submit = self.find('Apply')['element_id']
        self.assertEqual(entry['role'], 'textbox')
        self.assertEqual(entry['value'], 'initial')
        self.assertIn('set_value', entry['actions'])
        new = 'Et voilà; $(false)'
        self.assertEqual(self.ask('set_value', element_id=entry['element_id'], value=new), {'ok': True})
        self.assertEqual(self.ask('press', element_id=submit), {'ok': True})
        eventually(lambda: self.find(new))
        self.ask('press', element_id=self.find('Move')['element_id'])
        eventually(lambda: self.find('Input', 'Other'))
        self.assertIn('error', self.ask('set_value', element_id=entry['element_id'], value='wrong window'))
        self.assertEqual(self.find('Input', 'Other')['value'], new)
        self.ask('press', element_id=self.find('Close')['element_id'])
        eventually(lambda: len(self.ask('list_windows')['windows']) == 1)
        self.assertIn('error', self.ask('press', element_id=submit))
        self.assertIn('error', self.ask('screenshot', window_id=window))

    def test_only_selected_compositor_on_shared_accessibility_bus(self):
        # Same user and AT-SPI registry, including identical window titles.
        # Verify both desktops are live before asserting the agent sees only one.
        first = self.agent
        second = self.compositor(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.launch(PYTHON, '-c', GTK_APP.replace('Apply', 'Private'), **second)
        self.agent = self.launch(PYTHON, AGENT, **second)
        windows = eventually(lambda: (w if len(w := self.ask('list_windows')['windows']) == 2 else None))
        first_ids = self.ids
        self.ids = {w['name']: w['window_id'] for w in windows}
        self.assertTrue(self.find('Private'))
        self.assertIsNone(self.find('Apply'))
        self.agent, self.ids = first, first_ids
        self.assertEqual(len(self.ask('list_windows')['windows']), 2)
        self.assertTrue(self.find('Apply'))
        self.assertIsNone(self.find('Private'))

    def test_click_is_bound_to_latest_active_window_pixels(self):
        window = self.ids['Form']

        def shot():
            return self.ask('screenshot', window_id=window)['screenshot_id']

        def click(token, x=12, y=12, target=window):
            return self.ask('click', window_id=target, screenshot_id=token, x=x, y=y)

        old = shot()
        shot()
        self.assertIn('error', click(old))
        self.assertIn('error', click(shot(), target=self.ids['Other']))
        for x, y in ((True, 12), (12, 1.5), (-1, 0), (0, 100000), (100000, 0)):
            self.assertIn('error', click(shot(), x, y))
        self.assertIn('receiver screenshot', click(shot(), 12, 400)['error'])
        locked = shot()
        self.lock.touch()
        self.assertIn('error', click(locked))
        self.lock.unlink()
        self.assertIn('error', click(locked))

        def sway(command):
            subprocess.run(['swaymsg', command], env=self.env, check=True, stdout=subprocess.DEVNULL)

        inactive = shot()
        sway('[title="^Other$"] focus')
        self.assertIn('error', click(inactive))
        self.assertIn('error', click(shot()))
        sway('[title="^Form$"] focus')
        moved = shot()
        sway('move left')
        self.assertIn('error', click(moved))
        self.assertTrue(self.find('Apply'))
        before = self.ask('screenshot', window_id=window)
        changed = before['screenshot_id']
        original = self.agent
        self.agent = self.launch(PYTHON, AGENT)
        other = next(w['window_id'] for w in self.ask('list_windows')['windows'] if w['name'] == 'Form')
        self.assertIn('error', self.ask('click', window_id=other, screenshot_id=changed, x=12, y=12))
        rows = self.ask('inspect_window', window_id=other, limit=100)['elements']
        entry = next(e for e in rows if e['name'] == 'Input')
        self.assertEqual(self.ask('set_value', element_id=entry['element_id'], value='updated'), {'ok': True})
        eventually(lambda: self.ask('screenshot', window_id=other)['png'] != before['png'])
        self.agent = original
        self.assertIn('Window changed', click(changed)['error'])
        token = shot()
        self.assertEqual(click(token), {'ok': True})
        eventually(lambda: self.find('updated'))
        self.assertIn('error', click(token))

        # Keep keyboard focus on Form while a floating window covers Apply.
        sway('[title="^Other$"] floating enable')
        sway('[title="^Other$"] move position 640 0')
        sway('[title="^Form$"] focus')
        eventually(lambda: struct.unpack_from('>I', base64.b64decode(
            self.ask('screenshot', window_id=window)['png']), 16)[0] > 670)
        self.assertIn('occluded', click(shot(), 670, 12)['error'])

    def test_single_window_png_and_session_isolation(self):
        window = self.ids['Form']
        image = base64.b64decode(self.ask('screenshot', window_id=window)['png'], validate=True)
        self.assertEqual(image[:8], b'\x89PNG\r\n\x1a\n')
        # Sway tiles the two windows. The PNG is exactly the client's surface,
        # not its monitor or the container (which includes title and borders).
        tree = json.loads(subprocess.check_output(['swaymsg', '-rt', 'get_tree'], env=self.env))
        def surface(n):
            if n.get('pid') and n['name'] == 'Form':
                return n['window_rect']
            for child in n['nodes']:
                if found := surface(child):
                    return found
        rect = surface(tree)
        self.assertEqual(struct.unpack('>II', image[16:24]), (rect['width'], rect['height']))
        # A second process with the same app_id and title leaves the PID
        # binding unambiguous for AT-SPI, but not the foreign list's join.
        self.launch(PYTHON, '-c', GTK_APP)
        eventually(lambda: len(self.ask('list_windows')['windows']) == 4)
        self.assertIn('error', self.ask('screenshot', window_id=window))
        self.assertTrue(self.find('Apply'))
        self.lock.touch()
        self.assertIn('error', self.ask('list_windows'))
        self.assertIn('error', self.ask('screenshot', window_id=window))
        self.lock.unlink()
        self.agent = self.launch(PYTHON, AGENT)
        self.assertIn('error', self.ask('inspect_window', window_id=window, limit=10))
        self.agent = self.launch(PYTHON, AGENT, HYPRLAND_INSTANCE_SIGNATURE='absent')
        self.assertIn('error', self.ask('list_windows'))
