"""Exercise real pipes and a private Wayland clipboard, never the user's session."""

import os
from pathlib import Path
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HOST = Path(__file__).resolve().parents[1] / 'host'
sys.path.insert(0, str(HOST))
import clipferry_linux as linux


class Clipferry(unittest.TestCase):
    def test_incomplete_payload_and_expired_grant(self):
        closed, other = socket.socketpair()
        other.close()
        with closed:
            with self.assertRaises(RuntimeError):
                linux.read_exact(closed.fileno(), 3, linux.now() + 1)
        with self.assertRaises(TimeoutError):
            linux.read_exact(-1, 1, linux.now() - 1)
        for data in (b'', b'\xff', b'bad\x00text', b'x' * (linux.LIMIT + 1)):
            with self.assertRaises(ValueError):
                linux.send('unused', data)

    def test_restart_after_crash_does_not_steal_a_live_receiver(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root))
        sp.run([sys.executable, '-B', '-c',
                'import clipferry_linux as c, os; inbox = c.Inbox(); os._exit(0)'], cwd=HOST, check=True)
        with linux.Inbox() as inbox, socket.socket(socket.AF_UNIX) as client:
            with self.assertRaises(RuntimeError):
                linux.Inbox()
            client.connect(linux.path())
            client.sendall(b'offer')
            with inbox.socket.accept()[0] as link:
                self.assertEqual(link.recv(5), b'offer')
        self.assertFalse(Path(linux.path()).exists())

    def test_sleep_during_wait_does_not_release_payload(self):
        reader, writer = socket.socketpair()
        with reader, writer, patch.object(linux, 'now', side_effect=[1, 70]):
            writer.sendall(b'Y')
            with self.assertRaises(TimeoutError):
                linux.read_exact(reader.fileno(), 1, 61)

    @unittest.skipUnless(os.getuid() and all(shutil.which(x) for x in ('sway', 'swaymsg', 'wtype', 'wl-copy', 'wl-paste')),
                         'Needs private Sway and wl-clipboard')
    def test_consent_and_single_delivery(self):
        if sp.call(['/usr/bin/python3', '-c', "import gi; gi.require_version('Gtk','3.0')"]):
            self.skipTest('Needs GTK 3')
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = [str(Path(shutil.which(x)).parent) for x in ('sway', 'swaymsg', 'wtype', 'wl-copy', 'wl-paste')]
        env = dict(HOME=str(root), XDG_RUNTIME_DIR=str(root), LANG='C.UTF-8',
                   PATH=':'.join(dict.fromkeys(['/usr/bin', *tools])),
                   WLR_BACKENDS='headless', WLR_RENDERER='pixman', GDK_BACKEND='wayland',
                   GSETTINGS_BACKEND='memory', NO_AT_BRIDGE='1', XDG_SESSION_TYPE='wayland',
                   DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/none',
                   DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={root}/none', SSH_CONNECTION='192.0.2.9 2233 192.0.2.10 22')
        with sp.Popen(['sway', '-c', '/dev/null'], env=env, stderr=sp.DEVNULL) as sway:
            try:
                end = time.monotonic() + 5
                while not (display := next((p.name for p in root.glob('wayland-*') if p.is_socket()), None)):
                    if sway.poll() is not None or time.monotonic() > end:
                        self.fail('Private compositor unavailable')
                    time.sleep(.01)
                env['WAYLAND_DISPLAY'] = display
                env['SWAYSOCK'] = str(next(root.glob('sway-ipc.*.sock')))
                # Without a keyboard seat, Wayland never delivers a clipboard selection to GTK.
                with sp.Popen(['wtype', '-s', '20000'], env=env) as keyboard:
                    try:
                        sp.run(['/usr/bin/python3', '-B', __file__, '--exercise'], env=env, check=True, timeout=18)
                    finally:
                        keyboard.terminate()
            finally:
                sway.terminate()


def exercise():
    if os.environ['HOME'] != os.environ['XDG_RUNTIME_DIR'] or os.environ['WLR_BACKENDS'] != 'headless':
        raise RuntimeError('Private Wayland session required')
    from clipferry import ClipWindow, Gtk, GLib, Gdk
    assert 'receiver' not in sys.modules
    sender, receiver = ClipWindow(), ClipWindow()
    sender.set_title('Test sender')
    sender.show()
    receiver.show()
    sender.mode.set_active_id('linux')
    sender.host.set_text('other')
    receiver.mode.set_active_id('receive')
    text = 'private test\nnaïve\n'
    # Only the SSH executable is replaced. The actual --deliver command runs over pipes.
    def helper(host, *command):
        assert host == 'other' and command == ('.local/bin/clipferry', '--deliver')
        return [sys.executable, '-B', str(HOST / 'clipferry.py'), '--deliver']

    def until(condition):
        end = time.monotonic() + 4
        while not condition():
            if time.monotonic() > end:
                raise AssertionError((sender.status.get_text(), receiver.status.get_text()))
            GLib.MainContext.default().iteration(False)
            time.sleep(.002)

    def set_clip(value):
        sp.run(['wl-copy'], input=value.encode(), check=True)

    def send():
        # Wayland only exposes the selection to the window with keyboard focus.
        sp.run(['swaymsg', '[title="^Test sender$"] focus'], check=True, stdout=sp.DEVNULL)
        until(lambda: sender.is_active() and Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_is_text_available())
        sender.action.clicked()

    def answer(response):
        for dialog in Gtk.Window.list_toplevels():
            if isinstance(dialog, Gtk.MessageDialog) and dialog.get_visible():
                assert '192.0.2.9' in dialog.props.secondary_text
                # A new copy and focus switch cannot redirect the pending item.
                set_clip('new local selection')
                dialog.response(response)
                return False
        return True

    def mapped():
        tree = sp.check_output(['swaymsg', '-t', 'get_tree', '-r'])
        return b'Test sender' in tree and b'Clipferry' in tree

    until(mapped)
    with patch.object(linux, 'ssh', helper):
        for response in (Gtk.ResponseType.CANCEL, Gtk.ResponseType.ACCEPT):
            set_clip(text)
            receiver.action.clicked()
            with unittest.TestCase().assertRaises(RuntimeError):
                linux.Inbox()
            send()
            GLib.timeout_add(25, answer, response)
            until(lambda: not receiver.busy and not sender.busy)
            result = sp.check_output(['wl-paste', '--no-newline']).decode()
            if response == Gtk.ResponseType.ACCEPT:
                assert result == text and 'Copied' in sender.status.get_text(), sender.status.get_text()
            else:
                assert result == 'new local selection' and 'Copied' not in sender.status.get_text()
            assert not Path(linux.path()).exists()
        send()
        until(lambda: not sender.busy)
        assert 'Copied' not in sender.status.get_text()
    sender.destroy()
    receiver.destroy()


if __name__ == '__main__':
    if sys.argv[1:] == ['--exercise']:
        exercise()
    else:
        unittest.main()
