"""Exercise real GTK controls in a fresh headless compositor, never the login session."""

from contextlib import contextmanager
import os
from pathlib import Path
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest


PYTHON = '/usr/bin/python3'


def eventually(predicate, pump=lambda: None):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        pump()
        if result := predicate():
            return result
        time.sleep(.01)
    raise AssertionError('Private keyboard did not reach expected state')


class KeyboardTests(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and shutil.which('sway') and shutil.which('wtype') and Path(PYTHON).exists(),
                         'Needs headless Sway and wtype')
    def test_foreground_keyboard(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = dict(PATH='/usr/bin', HOME=str(root), LANG='C.UTF-8', XDG_RUNTIME_DIR=str(root),
                   XDG_SESSION_TYPE='wayland', WLR_BACKENDS='headless', WLR_RENDERER='pixman',
                   GDK_BACKEND='wayland', GIO_USE_VFS='local', GSETTINGS_BACKEND='memory', NO_AT_BRIDGE='1',
                   DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/none', DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={root}/none')
        if subprocess.call([PYTHON, '-c', "import gi; gi.require_version('Gtk','3.0')"], env=env):
            self.skipTest('Needs GTK3 GI bindings')
        with subprocess.Popen(['sway', '-c', '/dev/null'], env=env, stderr=subprocess.DEVNULL) as sway:
            try:
                env['WAYLAND_DISPLAY'] = eventually(lambda: next((p.name for p in root.glob('wayland-*')
                                                                  if p.is_socket()), None))
                # A seat with no keyboard doesn't grant a Wayland client keyboard focus.
                with subprocess.Popen(['wtype', '-s', '16000'], env=env) as seat:
                    try:
                        subprocess.run([PYTHON, '-B', '-c', 'from test_fleet_keyboard import exercise; exercise()'],
                                       cwd=Path(__file__).parent, env=env, timeout=15, check=True)
                    finally:
                        seat.terminate()
            finally:
                sway.terminate()


def exercise():
    if os.environ['XDG_RUNTIME_DIR'] != os.environ['HOME'] or os.environ['WLR_BACKENDS'] != 'headless':
        raise RuntimeError('Private headless compositor required')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
    from fleet_client import PreviewDenied
    from fleet_keyboard import Gdk, Gtk, InputWindow

    def pump():
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def wait(condition):
        return eventually(condition, pump)

    def receive(peer):
        wait(lambda: select.select([peer], [], [], 0)[0])
        return peer.recv(7)

    def key(code, down=True):
        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS if down else Gdk.EventType.KEY_RELEASE)
        event.hardware_keycode = code + 8
        event.window = window.get_window()
        window.emit('key-press-event' if down else 'key-release-event', event)

    targets = [SimpleNamespace(device=str(i) * 16, session=str(i) * 32, head=i, name='tablet') for i in (0, 1)]
    attempts = []
    ready = threading.Event()

    @contextmanager
    def keyboard(screen):
        local, peer = socket.socketpair()
        with local:
            attempts.append((screen, peer))
            assert ready.wait(3), 'Connecting blocked the GTK loop'
            if screen not in targets:
                raise ValueError('Screen replaced')
            yield local

    client = SimpleNamespace(host='desk.example.ts.net', workspace='office', target='windows',
                             screens=lambda: targets.copy(), keyboard=keyboard)
    window = InputWindow(client)
    window.show_all()
    wait(lambda: window.has_toplevel_focus() and window.refresh.get_sensitive())
    assert not attempts and not window.action.get_sensitive()

    def denied():
        raise PreviewDenied('private')

    client.screens = denied
    window.refresh.clicked()
    wait(window.refresh.get_sensitive)
    assert 'host declined' in window.status.get_text() and 'private' not in window.status.get_text()
    assert not window.action.get_sensitive() and not window.screens
    client.screens = targets.copy
    window.refresh.clicked()
    wait(window.refresh.get_sensitive)
    window.choice.set_active(1)
    assert 'Head 1' in window.choice.get_active_text()
    window.action.clicked()
    wait(lambda: attempts)
    screen, peer = attempts[-1]
    assert screen is targets[1]
    key(30)  # While connecting: never queued.
    other = Gtk.Window()
    other.show_all()
    wait(other.has_toplevel_focus)
    ready.set()
    with peer:
        assert receive(peer) == b''  # Late completion cannot rearm the window.
    other.destroy()
    wait(window.has_toplevel_focus)
    assert len(attempts) == 1

    heartbeat = struct.pack('!BHHH', 255, 0, 0, 0)
    window.action.clicked()
    wait(lambda: len(attempts) == 2)
    with attempts[-1][1] as peer:
        assert receive(peer) == heartbeat
        peer.sendall(b'\x06')
        assert 'Sending keys' in window.status.get_text()
        key(30, False)  # No matching press on this lease.
        key(500)
        key(30)
        key(30)
        key(30, False)
        key(29)
        for action, usage in [(17, 4), (18, 4), (17, 224)]:
            assert receive(peer) == struct.pack('!BHHH', action, 0, 0, usage)
        other = Gtk.Window()
        other.show_all()
        wait(other.has_toplevel_focus)
        assert receive(peer) == b''  # Losing focus releases even a held modifier.
        other.destroy()
        wait(window.has_toplevel_focus)
        assert len(attempts) == 2 and 'Stopped' in window.status.get_text()

    targets.pop()
    window.action.clicked()
    wait(lambda: window.choice.get_active() == -1)
    attempts[-1][1].close()
    assert not window.action.get_sensitive()
    window.refresh.clicked()
    wait(lambda: window.choice.get_active() == 0)
    assert len(attempts) == 3  # The only remaining display still needs Start.
    window.action.clicked()
    wait(lambda: len(attempts) == 4)
    with attempts[-1][1] as peer:
        assert attempts[-1][0] is targets[0]
        assert receive(peer) == heartbeat
        assert receive(peer) == heartbeat
        assert receive(peer) == heartbeat
        assert receive(peer) == b''  # A silent peer cannot keep the route alive.
        assert not window.action.get_sensitive()
    window.destroy()

    client.screens = lambda role: targets.copy() if role == 'mouse' else []
    client.point_at = keyboard
    window = InputWindow(client, pointing=True)
    window.show_all()
    wait(lambda: window.has_toplevel_focus() and window.action.get_sensitive())
    pad = window.pad
    assert not pad.get_sensitive()
    window.action.clicked()
    wait(lambda: pad.get_sensitive())

    def point(kind, x=0, y=0, **fields):
        event = Gdk.Event.new(kind)
        event.window = pad.get_window()
        event.x, event.y = x, y
        for field, value in fields.items():
            setattr(event, field, value)
        signals = {Gdk.EventType.BUTTON_PRESS: 'button-press', Gdk.EventType.BUTTON_RELEASE: 'button-release',
                   Gdk.EventType.MOTION_NOTIFY: 'motion-notify', Gdk.EventType.SCROLL: 'scroll'}
        pad.emit(signals[kind] + '-event', event)

    with attempts[-1][1] as peer:
        assert receive(peer) == heartbeat
        peer.sendall(b'\x06')
        key(30)  # Pointing must never forward keys.
        point(Gdk.EventType.BUTTON_RELEASE, button=1)
        point(Gdk.EventType.BUTTON_PRESS, button=1)
        point(Gdk.EventType.MOTION_NOTIFY, (pad.get_allocated_width() - 1) / 2, -10)
        point(Gdk.EventType.BUTTON_RELEASE, 4096, 4096, button=1)
        point(Gdk.EventType.BUTTON_PRESS, button=3)
        point(Gdk.EventType.BUTTON_RELEASE, button=3)
        point(Gdk.EventType.SCROLL, direction=Gdk.ScrollDirection.UP)
        for _ in range(2):
            point(Gdk.EventType.SCROLL, direction=Gdk.ScrollDirection.SMOOTH, delta_x=.6, delta_y=0.)
        for record in [(1, 0, 0, 0), (0, 32768, 0, 0), (2, 65535, 65535, 0), (8, 0, 0, 0),
                       (9, 0, 0, 0), (3, 0, 0, -1), (10, 0, 0, 1)]:
            assert receive(peer) == struct.pack('!BHHh', *record), record
        point(Gdk.EventType.BUTTON_PRESS, button=1)
        assert receive(peer) == struct.pack('!BHHh', 1, 0, 0, 0)
        other = Gtk.Window()
        other.show_all()
        wait(other.has_toplevel_focus)
        assert receive(peer) == b''
        other.destroy()
        wait(window.has_toplevel_focus)
        assert not pad.get_sensitive()
    window.action.clicked()
    wait(lambda: pad.get_sensitive())
    with attempts[-1][1] as peer:
        assert receive(peer) == heartbeat
        esc = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        esc.window = window.get_window()
        esc.keyval = Gdk.KEY_Escape
        window.emit('key-press-event', esc)
        assert receive(peer) == b'' and not pad.get_sensitive()
    window.destroy()
