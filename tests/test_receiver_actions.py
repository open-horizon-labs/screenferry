"""Viewer action sockets, without a real desktop, clipboard, SSH or fleet host."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import clipferry_windows as windows
import receiver

HOST = 'desk.example.ts.net'
WORKSPACE = 'work'
ROUTE = windows.Route(HOST, WORKSPACE, 'work-guest')
FD = 'SCREENFERRY_ACTIONS_FD'


@contextmanager
def selection(data, status=0):
    # Exercise the real bounded selector read. Only wl-paste itself is replaced.
    read, write = os.pipe()
    with os.fdopen(read, 'rb', buffering=0) as output:
        with os.fdopen(write, 'wb') as writer:
            writer.write(data)
        yield Mock(stdout=output, stderr=None, **{'poll.return_value': status, 'wait.return_value': status})


class ReceiverActions(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, WAYLAND_DISPLAY='test-only', SCREENFERRY_ACTIONS_FD='123456'))
        self.config = self.enterContext(patch.object(windows, '_config', return_value={HOST: {WORKSPACE: ROUTE.alias}}))
        self.launch = self.enterContext(patch.object(subprocess, 'Popen', side_effect=[]))
        self.run = self.enterContext(patch.object(subprocess, 'run', side_effect=[]))
        self.png = self.enterContext(patch.object(windows, 'send_png'))

    def bridge(self, keyboard=True):
        with receiver._viewer_channel(None, actions=(HOST, WORKSPACE, keyboard)) as options:
            fd = int(options['env'][FD])
            self.assertEqual(options['pass_fds'], (fd,))
            channel = self.enterContext(socket.socket(fileno=os.dup(fd)))
            channel.settimeout(2)
            return channel

    def request(self, channel, command, reply):
        channel.sendall(command)
        self.assertEqual(channel.recv(1), reply)

    def test_only_windows_fleet_baton_inherits_a_local_socket(self):
        with patch('fleet_client.Tailnet.channel'), patch.object(receiver.os, 'access', return_value=True):
            self.launch.side_effect = OSError('stop at viewer launch')
            for target, keyboard, mouse, show, enabled in (
                    ('windows', True, False, False, True), ('windows', False, True, False, True),
                    ('windows', False, False, False, False), ('windows', False, False, True, False),
                    ('macos', True, True, False, False)):
                with self.subTest(target=target, keyboard=keyboard, mouse=mouse, show=show):
                    with self.assertRaisesRegex(OSError, 'stop at viewer launch'):
                        receiver.connect_app(HOST, WORKSPACE, target, 'a' * 32, keyboard, mouse,
                                             threading.Event(), None, show=show)
                    options = self.launch.call_args.kwargs
                    if enabled:
                        self.assertEqual(options['pass_fds'], (int(options['env'][FD]),))
                        self.assertNotEqual(options['env'][FD], '123456')
                    else:
                        self.assertNotIn(FD, options['env'])
                        self.assertEqual(options['pass_fds'], ())
        with receiver._viewer_channel(None) as options:
            self.assertNotIn(FD, options['env'])
        self.run.assert_not_called()

    def test_no_keyboard_no_copy_but_media_picker_is_local_and_detached(self):
        channel = self.bridge(keyboard=False)
        self.request(channel, b'C', b'-')
        self.request(channel, b'?', b'-')
        self.config.assert_not_called()
        self.launch.assert_not_called()
        self.run.assert_not_called()
        reaped = threading.Event()

        def wait(timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired('picker', timeout)
            reaped.set()
            return 0

        self.launch.side_effect = [Mock(wait=wait), Mock(**{'wait.return_value': 0}),
                                   Mock(**{'wait.return_value': 1}), OSError('missing interpreter')]
        self.request(channel, b'M', b'm')
        self.assertTrue(reaped.wait(2))
        command, = self.launch.call_args.args
        self.assertEqual(command, ['/usr/bin/python3', str(receiver.ROOT / 'host/mediaferry.py'),
                                   '--target', 'windows', HOST, WORKSPACE])
        options = self.launch.call_args.kwargs
        self.assertTrue(options['start_new_session'])
        self.assertFalse(options.get('shell'))
        self.assertNotIn(FD, options['env'])
        for stream in ('stdin', 'stdout', 'stderr'):
            self.assertEqual(options[stream], subprocess.DEVNULL)
        self.request(channel, b'M', b'm')  # The existing instance accepted SHOW.
        self.request(channel, b'M', b'-')
        self.request(channel, b'M', b'-')

    def test_no_mapping_or_changed_alias_never_reads_the_clipboard(self):
        channel = self.bridge()
        self.config.return_value = {HOST: {WORKSPACE: 'replacement'}}
        self.request(channel, b'C', b'u')
        self.config.return_value = {HOST: {'other': ROUTE.alias}, 'other': {WORKSPACE: ROUTE.alias}}
        self.request(self.bridge(), b'C', b'u')
        self.launch.assert_not_called()
        self.run.assert_not_called()
        self.png.assert_not_called()

    def test_one_shot_text_without_sync_goes_only_to_mapped_guest_stdin(self):
        text = 'first line\n$HOME; second line é\n'.encode()
        channel = self.bridge()
        self.launch.assert_not_called()
        self.run.assert_not_called()
        self.launch.side_effect = [selection(b'text/html\ntext/plain;charset=utf-8\n'), selection(text)]
        self.run.side_effect = [subprocess.CompletedProcess([], 0, b'READY\n'),
                                subprocess.CompletedProcess([], 0, b'OK\n')]
        self.request(channel, b'C', b'+')
        self.assertEqual([call.args[0] for call in self.launch.call_args_list], [
            ['wl-paste', '--list-types'], ['wl-paste', '--no-newline', '--type', 'text/plain;charset=utf-8']])
        check, copy = self.run.call_args_list
        self.assertEqual(check.args[0][-2:], [ROUTE.alias, 'screenferry-accessibility --clipboard-check'])
        self.assertEqual(copy.args[0][-2:], [ROUTE.alias, 'screenferry-accessibility --clipboard'])
        self.assertEqual(copy.kwargs['input'], text)
        self.assertFalse(copy.kwargs.get('shell'))
        self.png.assert_not_called()

    def test_png_is_one_offer_and_never_falls_back_to_text(self):
        channel = self.bridge()
        self.launch.side_effect = [selection(b'text/plain\nimage/png\n') for _ in range(2)]
        self.png.side_effect = ['sent', RuntimeError('declined')]
        self.request(channel, b'C', b'p')
        self.png.assert_called_once_with(ROUTE)
        self.request(channel, b'C', b'-')
        self.assertEqual(self.launch.call_count, 2)
        self.run.assert_not_called()

    def test_empty_files_unsupported_and_oversized_items_never_transfer(self):
        channel = self.bridge()
        self.launch.side_effect = [selection(b'', 1), selection(b'text/uri-list\ntext/plain\n'),
                                   selection(b'image/jpeg\n'), selection(b'UTF8_STRING\n'), selection(b'123456')]
        for _ in range(3):
            self.request(channel, b'C', b'n')
        with patch.object(windows, 'PASTE_LIMIT', 5):
            self.request(channel, b'C', b'-')
        self.run.assert_not_called()
        self.png.assert_not_called()
