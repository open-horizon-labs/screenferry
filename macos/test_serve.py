"""Exercise the SSH adapter's byte streams, never LaunchServices or user input."""
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import unittest


class RelayTest(unittest.TestCase):
    def connect(self, mode):
        app, relay = socket.socketpair()
        self.addCleanup(app.close)
        app.settimeout(3)
        with relay:
            proc = subprocess.Popen(
                [sys.executable, '-c',
                 'import runpy,socket,sys; runpy.run_path(sys.argv[1])["relay"]('
                 'socket.socket(fileno=int(sys.argv[2])),sys.argv[3])',
                 str(Path(__file__).with_name('serve')), str(relay.fileno()), mode],
                pass_fds=(relay.fileno(),), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(proc.__exit__, None, None, None)
        self.addCleanup(proc.kill)
        app.sendall(b'+')
        return app, proc

    def test_last_reply_after_input_eof(self):
        app, proc = self.connect('--accessibility')
        request = b'{"op":"list_windows"}\n'
        proc.stdin.write(request)
        proc.stdin.close()
        self.assertEqual(app.recv(len(request), socket.MSG_WAITALL), request)
        self.assertEqual(app.recv(1), b'')
        app.sendall(b'{"windows":[]}\n')
        app.shutdown(socket.SHUT_WR)
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(proc.stdout.read(), b'{"windows":[]}\n')

    def test_window_picker_does_not_lose_reply_on_stdin_eof(self):
        app, proc = self.connect('--list-windows')
        proc.stdin.close()
        app.sendall(b'[]\n')
        app.shutdown(socket.SHUT_WR)
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(proc.stdout.read(), b'[]\n')

    def test_window_request_requires_canonical_id_and_explicit_mask(self):
        valid = runpy.run_path(str(Path(__file__).with_name('serve')))['valid_request']
        key = 'a1' * 16
        self.assertTrue(valid(['--list-windows']))
        for mask in ('0', '1', '2', '3'):
            self.assertTrue(valid(['--window', key, mask]))
        for mask in ('', '00', '+1', '4', '3\n', '０'):
            self.assertFalse(valid(['--window', key, mask]))
        for token in (key.upper(), key[:-1], key + 'a', key + '\n'):
            self.assertFalse(valid(['--window', token, '0']))
        for args in ([], ['--window'], ['--window', key], ['--list-windows', key],
                     ['--window', key, '0', '3']):
            self.assertFalse(valid(args))

    def test_window_stream_closes_on_input_eof(self):
        app, proc = self.connect('--window')
        proc.stdin.write(b'\x04' + b'\0' * 6)
        proc.stdin.close()
        self.assertEqual(app.recv(7, socket.MSG_WAITALL), b'\x04' + b'\0' * 6)
        self.assertEqual(app.recv(1), b'')
        self.assertEqual(proc.wait(timeout=3), 0)

    def test_viewer_eof_does_not_wait_for_video(self):
        app, proc = self.connect('Mac-00000000-0000-0000-0000-000000000000')
        proc.stdin.close()
        self.assertEqual(app.recv(1), b'')
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(proc.stdout.read(), b'')
