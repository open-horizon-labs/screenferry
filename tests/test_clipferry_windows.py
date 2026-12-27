"""Windows clipboard reads and Clipferry's Receive from Windows mode. Only SSH is replaced."""

import os
from pathlib import Path
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HOST = Path(__file__).resolve().parents[1] / 'host'
sys.path.insert(0, str(HOST))
import clipferry_windows as windows

ROUTE = windows.Route('box', 'one', 'guest')
TEXT = 'naïve €\r\nsecond 😀\n'


def guest(returncode=0, stdout=b'', stderr=b''):
    real_run = sp.run
    reply = sp.CompletedProcess([], returncode, stdout, stderr)

    def dispatch(cmd, *args, **kwargs):
        if cmd and cmd[0] == 'ssh':
            return reply
        return real_run(cmd, *args, **kwargs)

    return patch.object(windows.sp, 'run', side_effect=dispatch)


def mapped(alias='guest'):
    return patch.object(windows, '_config', return_value={'box': {'one': alias}} if alias else {})


class ReadTests(unittest.TestCase):
    def test_reads_exact_utf8_over_the_mapped_principal(self):
        data = TEXT.encode()
        with mapped(), guest(stdout=data) as run:
            self.assertEqual(windows.read_clipboard(ROUTE), (b'r', data))
            self.assertEqual(windows.read_text(ROUTE), data)
        command = run.call_args.args[0]
        self.assertEqual(command[-2:], ['guest', 'screenferry-accessibility --clipboard-read'])
        self.assertEqual(run.call_args.kwargs['stdin'], sp.DEVNULL)

    def test_refusals(self):
        for returncode, stderr, status in (
                (1, b'LOCKED\n', b'l'), (1, b'LOCKED\r\n', b'l'), (1, b'BUSY\n', b'b'), (1, b'EMPTY\n', b'e'),
                (1, b'TOO_LARGE\n', b't'), (1, b'Cannot open the desktop broker.\n', b'u'), (255, b'', b'u'),
                (2, b'Usage: screenferry-accessibility\n', b'u'),
                (1, b'** WARNING: connection is not using a post-quantum key exchange algorithm.\r\nLOCKED\n', b'l'),
                (255, b'LOCKED\n', b'u')):
            # Output beside a failure is never treated as clipboard text.
            with self.subTest(stderr=stderr), mapped(), guest(returncode, b'partial', stderr):
                self.assertEqual(windows.read_clipboard(ROUTE), (status, None))
                self.assertIsNone(windows.read_text(ROUTE))

    def test_rejects_untransferable_replies(self):
        limit = windows.PASTE_LIMIT
        for reply, status in ((b'', b'e'), (b'a\0b', b't'), (b'\xff\xfe', b't'), (b'\xed\xa0\x80', b't'),
                              (b'a' * (limit + 1), b't')):
            with self.subTest(reply=reply[:8]), mapped(), guest(stdout=reply):
                self.assertEqual(windows.read_clipboard(ROUTE), (status, None))
        with mapped(), guest(stdout=b'a' * limit):
            self.assertEqual(windows.read_clipboard(ROUTE), (b'r', b'a' * limit))

    def test_revoked_or_remapped_guest_is_never_contacted(self):
        for alias in (None, 'other'):
            with self.subTest(alias=alias), mapped(alias), guest(stdout=b'secret') as run:
                self.assertEqual(windows.read_clipboard(ROUTE), (b'u', None))
                run.assert_not_called()

    def test_transport_failure_is_unavailable(self):
        for error in (OSError(), sp.TimeoutExpired('ssh', 10)):
            with self.subTest(error=error), mapped(), patch.object(windows.sp, 'run', side_effect=error):
                self.assertEqual(windows.read_clipboard(ROUTE), (b'u', None))


class PngTests(unittest.TestCase):
    def relay(self, script, option):
        def command(alias, *args):
            self.assertEqual(alias, 'guest')
            self.assertEqual(args, ('screenferry-accessibility', option))
            return [sys.executable, '-B', '-c', script]

        return patch.object(windows, 'ssh', side_effect=command)

    def test_png_write_waits_for_consent_and_preserves_bytes(self):
        from test_clipferry_transfer import PNG

        for status in (b'r', b'd'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                received = Path(directory) / 'received'
                script = (
                    'import sys; stream=sys.stdin.buffer; out=sys.stdout.buffer; '
                    f'assert stream.read(4) == {struct.pack("<I", len(PNG))!r}; '
                    f'out.write({status!r}); out.flush(); '
                    f'from pathlib import Path; Path({str(received)!r}).write_bytes(stream.read()); '
                    f'out.write({status!r})')

                with mapped(), self.relay(script, '--clipboard-png'), patch.object(windows.binary, 'read_png', return_value=PNG):
                    if status == b'r':
                        self.assertIn('Copied one PNG', windows.send_png(ROUTE))
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'declined'):
                            windows.send_png(ROUTE)
                # A declined sender may be killed before its read sees EOF, but cannot receive bytes.
                if status == b'r' or received.exists():
                    self.assertEqual(received.read_bytes(), PNG if status == b'r' else b'')

    def test_png_read_requires_full_success_before_touching_local_clipboard(self):
        from test_clipferry_transfer import PNG

        header = b'r' + struct.pack('<I', len(PNG))
        for reply, code in ((header + PNG, 0), (header + PNG[:-1], 0), (header + PNG + b'!', 0),
                            (header + PNG, 1), (b'l', 1)):
            with self.subTest(code=code, size=len(reply)), mapped(), \
                 self.relay(f'import sys; sys.stdout.buffer.write({reply!r}); sys.exit({code})',
                            '--clipboard-png-read'), patch.object(windows.binary, 'write_png') as local:
                if reply == header + PNG and code == 0:
                    windows.receive_png(ROUTE)
                    local.assert_called_once_with(PNG)
                else:
                    with self.assertRaises(RuntimeError):
                        windows.receive_png(ROUTE)
                    local.assert_not_called()

    def test_png_does_not_follow_a_revoked_or_remapped_guest(self):
        for action in (windows.send_png, windows.receive_png):
            with self.subTest(action=action), mapped('other'), patch.object(windows, 'ssh') as ssh, \
                 patch.object(windows.binary, 'read_png') as local:
                with self.assertRaisesRegex(RuntimeError, 'not mapped'):
                    action(ROUTE)
                ssh.assert_not_called()
                local.assert_not_called()


class WindowTests(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and all(shutil.which(x) for x in ('sway', 'swaymsg', 'wtype', 'wl-copy', 'wl-paste')),
                         'Needs a private headless Wayland session')
    def test_receive_from_windows(self):
        if sp.call(['/usr/bin/python3', '-c', "import gi; gi.require_version('Gtk','3.0')"]):
            self.skipTest('Needs GTK 3')
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path_dirs = [str(Path(shutil.which(x)).parent) for x in ('sway', 'swaymsg', 'wtype', 'wl-copy', 'wl-paste')]
        env = dict(HOME=str(root), XDG_RUNTIME_DIR=str(root), LANG='C.UTF-8',
                   PATH=':'.join(dict.fromkeys(['/usr/bin', *path_dirs])),
                   WLR_BACKENDS='headless', WLR_RENDERER='pixman', GDK_BACKEND='wayland',
                   GSETTINGS_BACKEND='memory', NO_AT_BRIDGE='1', XDG_SESSION_TYPE='wayland',
                   DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/none',
                   DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={root}/none')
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
                        # Copied text must survive after Clipferry exits on Wayland.
                        after = sp.run(['wl-paste', '--no-newline'], env=env, stdout=sp.PIPE, check=True, timeout=4)
                        self.assertEqual(after.stdout.decode('utf-8'), TEXT)
                    finally:
                        keyboard.terminate()
            finally:
                sway.terminate()


def exercise():
    if os.environ['HOME'] != os.environ['XDG_RUNTIME_DIR'] or os.environ['WLR_BACKENDS'] != 'headless':
        raise RuntimeError('Private Wayland session required')
    from clipferry import ClipWindow, GLib
    window = ClipWindow()
    window.set_title('Test receiver')

    def until(condition):
        end = time.monotonic() + 4
        while not condition():
            if time.monotonic() > end:
                raise AssertionError(window.status.get_text())
            GLib.MainContext.default().iteration(False)
            time.sleep(.002)

    def local():
        # This process may own the selection, so keep serving it while wl-paste reads.
        with sp.Popen(['wl-paste', '--no-newline'], stdout=sp.PIPE) as paste:
            until(lambda: paste.poll() is not None)
            return paste.stdout.read().decode()

    def receive(returncode=0, stdout=b'', stderr=b''):
        with guest(returncode, stdout, stderr) as run:
            window.action.clicked()
            until(lambda: not window.busy)
        ssh_calls = [c for c in run.call_args_list if c.args and c.args[0][0] == 'ssh']
        assert len(ssh_calls) == 1, ssh_calls

    with mapped():
        sp.run(['wl-copy'], input=b'local selection', check=True)
        with guest() as run:
            window.show()
            window.mode.set_active_id('from-windows')
            until(lambda: len(window.destination.get_model()) == 2)
            assert window.action.get_label() == '_Receive clipboard text once'
            assert not window.action.get_sensitive()
            window.destination.set_active(1)
            until(window.is_active)
        # Choosing a guest reads nothing.
        run.assert_not_called()
        for reply, message in ((b'LOCKED\n', windows.DESKTOP_HINT), (b'BUSY\n', 'busy'),
                               (b'EMPTY\n', 'no text'), (b'TOO_LARGE\n', '1 MiB'), (b'', 'not ready')):
            receive(1, stderr=reply)
            assert message in window.status.get_text(), window.status.get_text()
            assert local() == 'local selection'
        receive(stdout=TEXT.encode())
        assert window.status.get_text() == 'Copied from Windows. Press Ctrl+V here to paste.'
        until(lambda: local() == TEXT)
    window.destroy()


if __name__ == '__main__':
    if sys.argv[1:] == ['--exercise']:
        exercise()
    else:
        unittest.main()
