"""CLI, SSH relay and GTK checks in disposable runtimes and a private Wayland seat."""

from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib

HOST = Path(__file__).resolve().parents[1] / 'host'
ENTRY = [sys.executable, '-B', str(HOST / 'clipferry.py')]
ADDRESS = '192.0.2.9'
sys.path.insert(0, str(HOST))
import clipferry_transfer as binary


def chunk(kind, data):
    return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))


PNG = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!IIBBBBB', 1, 1, 8, 6, 0, 0, 0)) +
       chunk(b'tEXt', b'Test\0preserve me') + chunk(b'IDAT', zlib.compress(b'\0\x12\x30\x90\x80')) + chunk(b'IEND', b''))


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.root / 'chosen new file'
        self.env = dict(os.environ, XDG_RUNTIME_DIR=str(self.root),
                        SSH_CONNECTION=f'{ADDRESS} 2233 192.0.2.10 22')
        ssh = self.root / 'ssh'
        ssh.write_text('#!/bin/sh\n'
                       'case " $* " in *" -oBatchMode=yes -oStrictHostKeyChecking=yes "*) ;; *) exit 2;; esac\n'
                       'while [ "$1" != -- ]; do shift; done\n'
                       '[ "$2" = trusted ] && [ "$3" = ".local/bin/clipferry --deliver-item" ] || exit 3\n'
                       f'exec {shlex.join(ENTRY)} --deliver-item\n')
        ssh.chmod(0o700)
        self.env['PATH'] = f'{self.root}:{self.env["PATH"]}'

    def command(self, *args):
        return sp.run([*ENTRY, *args], env=self.env, timeout=5, capture_output=True)

    @contextmanager
    def receiver(self, source=ADDRESS):
        with sp.Popen([*ENTRY, 'receive-file', str(self.target), '--from', source],
                      env=self.env, stdout=sp.PIPE, stderr=sp.PIPE) as process:
            try:
                ready = binary.read_payload(process.stdout.fileno(), len(b'Waiting'), binary.linux.now() + 4)
                self.assertEqual(ready, b'Waiting')
                yield process
            finally:
                if process.poll() is None:
                    process.kill()

    def stopped(self, process):
        process.communicate(timeout=5)
        self.assertNotEqual(process.returncode, 0)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob('.clipferry-*')))

    def test_cli_roundtrip_saves_only_the_chosen_file(self):
        source = self.root / 'source ; $() 名'
        for original in (bytes(range(256)) * 513, b''):
            source.write_bytes(original)
            with self.receiver() as receive:
                sent = self.command('send-file', 'trusted', str(source))
                stdout, stderr = receive.communicate(timeout=5)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertEqual(receive.returncode, 0, stderr)
                self.assertIn(b'File saved to', stdout)
            self.assertEqual(self.target.read_bytes(), original)
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
            self.target.unlink()
        self.assertNotEqual(self.command('send-file', 'trusted', str(source)).returncode, 0)
        self.assertFalse(list(self.root.glob('.clipferry-*')))

    def test_unexpected_ssh_source_cannot_send(self):
        source = self.root / 'item'
        source.write_bytes(b'content')
        with self.receiver(source='192.0.2.99') as receive:
            self.assertNotEqual(self.command('send-file', 'trusted', str(source)).returncode, 0)
            self.stopped(receive)

    def test_ambiguous_paths_links_fifos_and_overwrites_fail_before_listening(self):
        source = self.root / 'old'
        source.write_bytes(b'keep original')
        link = self.root / 'dangling'
        link.symlink_to(self.target)
        folder_link = self.root / 'ancestor-link'
        folder_link.symlink_to(self.root, target_is_directory=True)
        fifo = self.root / 'fifo'
        os.mkfifo(fifo)
        for path in ('relative', f'{self.root}/./filename', f'{self.root}/../filename',
                     f'{self.root}//filename', f'{self.root}/new\nline', f'{self.root}/filename/',
                     source, link, fifo, folder_link / 'child'):
            with self.subTest(path=path):
                rejected = self.command('receive-file', str(path), '--from', ADDRESS)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertEqual(rejected.stdout, b'')
        for path in (link, fifo, self.root, folder_link / 'old'):
            self.assertNotEqual(self.command('send-file', 'trusted', str(path)).returncode, 0)
        self.assertEqual(source.read_bytes(), b'keep original')
        self.assertFalse(self.target.exists())

    def offer(self, length, data, kind=binary.FILE, race=False):
        with sp.Popen([*ENTRY, '--deliver-item'], env=self.env, stdin=sp.PIPE, stdout=sp.PIPE) as link:
            link.stdin.write(binary.HEADER.pack(kind, length))
            link.stdin.flush()
            accepted = binary.read_chunk(link.stdout.fileno(), 1, binary.linux.now() + 4)
            if kind == binary.FILE:
                self.assertEqual(accepted, b'Y')
                if race:
                    self.target.write_bytes(b'existing content')
                output, _ = link.communicate(data, timeout=4)
                self.assertEqual(output, b'')
            else:
                self.assertEqual(accepted, b'')
                link.wait(timeout=4)
            self.assertNotEqual(link.returncode, 0)

    def test_truncation_uncommitted_payload_excess_and_wrong_type_never_publish(self):
        for length, data, kind in ((4, b'x', binary.FILE), (4, b'full', binary.FILE),
                                   (4, b'fullD!', binary.FILE), (len(PNG), PNG, binary.PNG)):
            with self.subTest(length=length, data=data), self.receiver() as receive:
                self.offer(length, data, kind)
                self.stopped(receive)

    def test_destination_created_during_approved_transfer_is_not_replaced(self):
        with self.receiver() as receive:
            self.offer(3, b'newD', race=True)
            receive.communicate(timeout=5)
            self.assertNotEqual(receive.returncode, 0)
        self.assertEqual(self.target.read_bytes(), b'existing content')
        self.assertFalse(list(self.root.glob('.clipferry-*')))

    def test_png_envelope_rejects_short_trailing_and_corrupt_images(self):
        binary.check_png(PNG)
        corrupt = bytearray(PNG)
        corrupt[46] ^= 1
        for data in (PNG[:8], PNG[:-1], PNG + b'extra', corrupt, b'text'):
            with self.assertRaises(ValueError):
                binary.check_png(data)


class WindowTests(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and all(shutil.which(x) for x in ('sway', 'wl-copy', 'wl-paste')),
                         'Needs a private headless Sway and wl-clipboard')
    def test_private_wayland_clipboard_and_file_actions(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = [str(Path(shutil.which(x)).parent) for x in ('sway', 'wl-copy', 'wl-paste')]
        env = dict(HOME=str(root), XDG_RUNTIME_DIR=str(root), LANG='C.UTF-8',
                   PATH=':'.join(dict.fromkeys(['/usr/bin', *tools])),
                   WLR_BACKENDS='headless', WLR_RENDERER='pixman', GDK_BACKEND='wayland',
                   GSETTINGS_BACKEND='memory', NO_AT_BRIDGE='1', XDG_SESSION_TYPE='wayland',
                   DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/none', SSH_CONNECTION=f'{ADDRESS} 1 192.0.2.10 22')
        with sp.Popen(['sway', '-c', '/dev/null'], env=env, stderr=sp.DEVNULL) as sway:
            try:
                deadline = time.monotonic() + 5
                while not (display := next((p.name for p in root.glob('wayland-*') if p.is_socket()), None)):
                    if sway.poll() is not None or time.monotonic() >= deadline:
                        self.fail('Private compositor unavailable')
                    time.sleep(.01)
                env['WAYLAND_DISPLAY'] = display
                sp.run(['/usr/bin/python3', '-B', __file__, '--exercise'], env=env, check=True, timeout=15)
                self.assertEqual(sp.check_output(['wl-paste', '--no-newline', '--type', 'image/png'], env=env, timeout=4), PNG)
            finally:
                sway.terminate()


def exercise():
    if os.environ['HOME'] != os.environ['XDG_RUNTIME_DIR'] or os.environ['WLR_BACKENDS'] != 'headless':
        raise RuntimeError('Private Wayland session required')
    from clipferry import ClipWindow, Gtk, GLib

    root = Path(os.environ['XDG_RUNTIME_DIR'])
    sender, receiver = ClipWindow(), ClipWindow()
    sender.show()
    receiver.show()
    sender.host.set_text('trusted')
    source, target = root / 'source', root / 'destination'
    source.write_bytes(b'one file\0with exact bytes')

    def until(condition):
        deadline = time.monotonic() + 4
        while not condition():
            if time.monotonic() >= deadline:
                raise AssertionError((sender.status.get_text(), receiver.status.get_text()))
            GLib.MainContext.default().iteration(False)
            time.sleep(.002)

    def choose(window, path, save=False):
        failure = []
        end = time.monotonic() + 3

        def select():
            for dialog in Gtk.Window.list_toplevels():
                if isinstance(dialog, Gtk.FileChooserDialog) and dialog.get_visible():
                    if dialog.get_filename() == str(path):
                        dialog.response(Gtk.ResponseType.ACCEPT)
                        return False
                    if time.monotonic() >= end:
                        failure.append('File chooser did not select the requested path')
                        dialog.response(Gtk.ResponseType.CANCEL)
                        return False
                    if save:
                        dialog.set_current_folder(str(path.parent))
                        dialog.set_current_name(path.name)
                    else:
                        dialog.set_filename(str(path))
                    break
            return True

        timer = GLib.timeout_add(20, select)
        window.file.clicked()
        if GLib.MainContext.default().find_source_by_id(timer):
            GLib.source_remove(timer)
        assert not failure and window.file_path == str(path), (failure, window.file_path)

    def pair(send_mode, receive_mode, accepted, title, destination=None):
        sender.mode.set_active_id('linux')
        receiver.mode.set_active_id('receive')
        sender.mode.set_active_id(send_mode)
        receiver.mode.set_active_id(receive_mode)
        if destination is not None:
            assert not sender.action.get_sensitive() and not receiver.action.get_sensitive()
            choose(sender, source)
            choose(receiver, destination, save=True)
        else:
            sp.run(['wl-copy', '--type', 'image/png'], input=PNG, check=True)
        assert sender.action.get_sensitive() and receiver.action.get_sensitive()
        receiver.action.clicked()
        until(lambda: 'Waiting for one offer' in receiver.status.get_text())
        sender.action.clicked()

        def answer():
            for dialog in Gtk.Window.list_toplevels():
                if isinstance(dialog, Gtk.MessageDialog) and dialog.get_visible():
                    assert dialog.props.text == title and ADDRESS in dialog.props.secondary_text
                    if destination is not None:
                        assert str(destination) in dialog.props.secondary_text
                    else:
                        # Changing the local clipboard cannot swap the already offered PNG.
                        sp.run(['wl-copy', '--type', 'text/plain'], input=b'new clipboard', check=True)
                    dialog.response(Gtk.ResponseType.ACCEPT if accepted else Gtk.ResponseType.CANCEL)
                    return False
            return True

        timer = GLib.timeout_add(20, answer)
        until(lambda: not (sender.busy or receiver.busy))
        if GLib.MainContext.default().find_source_by_id(timer):
            GLib.source_remove(timer)
        if accepted:
            assert 'Copied one PNG' in receiver.status.get_text() or 'File saved to' in receiver.status.get_text(), receiver.status.get_text()
        else:
            assert 'declined' in receiver.status.get_text(), receiver.status.get_text()
            if destination is None:
                assert sp.check_output(['wl-paste', '--no-newline'], timeout=4) == b'new clipboard'

    with patch.object(binary, 'ssh', return_value=[*ENTRY, '--deliver-item']):
        pair('send-file', 'receive-file', False, 'Save one file?', target)
        assert not target.exists()
        pair('send-file', 'receive-file', True, 'Save one file?', target)
        assert target.read_bytes() == source.read_bytes()
        pair('send-image', 'receive-image', False, 'Replace this clipboard?')
        pair('send-image', 'receive-image', True, 'Replace this clipboard?')
    sender.destroy()
    receiver.destroy()


if __name__ == '__main__':
    exercise() if sys.argv[1:] == ['--exercise'] else unittest.main()
