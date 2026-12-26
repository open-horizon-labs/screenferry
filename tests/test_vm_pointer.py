from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import select
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import vm_pointer
import vm_pointer_client


RECORD = struct.Struct('>BHHh')


class PointerRoute(unittest.TestCase):
    def test_two_attachments_keep_keyboard_native_and_mouse_on_its_own_seat(self):
        with tempfile.TemporaryDirectory() as root:
            domain = str(uuid.uuid4())
            process = subprocess.Popen([sys.executable, vm_pointer.__file__, domain],
                                       env={**os.environ, 'XDG_RUNTIME_DIR': root},
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                process.stdin.write(vm_pointer.GREETING)
                process.stdin.flush()
                self.assertEqual(process.stderr.readline(), b'VM pointer relay ready\n')
                def receive(expected):
                    start = bytes.fromhex(process.stdout.readline().decode())
                    process.stdin.write(vm_pointer.GREETING)
                    process.stdin.flush()
                    payload = bytearray()
                    while len(payload) < len(expected):
                        payload.extend(bytes.fromhex(process.stdout.readline().decode()))
                    end = bytes.fromhex(process.stdout.readline().decode())
                    process.stdin.write(vm_pointer.GREETING)
                    process.stdin.flush()
                    return start, payload, end

                with ThreadPoolExecutor(1) as guest:
                    for value in (2493, 42030):
                        down = RECORD.pack(1, value, 321, 0)
                        up = RECORD.pack(2, value, 321, 0)
                        key = RECORD.pack(17, 42, 0, 0)
                        release = RECORD.pack(4, 0, 0, 0)
                        expected = down + up + release
                        reports = guest.submit(receive, expected)
                        with vm_pointer.input_route(root, domain, 1, 'ua-screenferry-aux') as (input_route, native):
                            native.settimeout(1)
                            input_route.forward(down + key + up + release)
                            self.assertEqual(native.recv(14, socket.MSG_WAITALL), key + release)
                        self.assertEqual(reports.result(timeout=2),
                                         (RECORD.pack(30, 0, 0, 0), expected, RECORD.pack(31, 0, 0, 0)))
            finally:
                process.terminate()
                process.communicate(timeout=2)

    def test_live_data_keeps_keyboard_and_new_clicks_reach_a_restarted_relay(self):
        with tempfile.TemporaryDirectory() as root, ExitStack() as resources, ThreadPoolExecutor(1) as worker:
            domain = str(uuid.uuid4())
            private = Path(root) / ('sf-pointer-' + domain)
            private.mkdir(mode=0o700)
            path = str(private / 'relay')
            (inputs, native) = resources.enter_context(vm_pointer.input_route(root, domain, 1, 'ua-screenferry-aux'))
            data, source = [resources.enter_context(p) for p in socket.socketpair()]
            done, control = [resources.enter_context(p) for p in socket.socketpair()]
            native.settimeout(3)
            armed, retired = threading.Event(), threading.Event()
            receive_guest, close_guest = inputs.receive_guest, inputs.close_guest

            def observe_greeting():
                receive_guest()
                if inputs.armed:
                    armed.set()

            def observe_close():
                close_guest()
                retired.set()

            resources.enter_context(patch.object(inputs, 'receive_guest', side_effect=observe_greeting))
            resources.enter_context(patch.object(inputs, 'close_guest', side_effect=observe_close))
            attachment = worker.submit(inputs.run, control, source.fileno())

            def start_relay():
                server = resources.enter_context(socket.socket(socket.AF_UNIX))
                server.bind(path)
                server.listen(1)
                server.settimeout(3)
                peer = resources.enter_context(server.accept()[0])
                peer.settimeout(3)
                peer.sendall(vm_pointer.GREETING)
                self.assertTrue(armed.wait(3))
                return server, peer

            try:
                key = RECORD.pack(17, 42, 0, 0)
                lost_click = RECORD.pack(1, 1000, 2000, 0)
                data.sendall(lost_click + key)
                self.assertEqual(native.recv(7, socket.MSG_WAITALL), key)
                server, first = start_relay()
                click = RECORD.pack(1, 12000, 25000, 0)
                data.sendall(click)
                self.assertEqual(first.recv(7, socket.MSG_WAITALL), click)

                server.close()
                Path(path).unlink()
                first.close()
                self.assertTrue(retired.wait(3))
                key_up = RECORD.pack(18, 42, 0, 0)
                data.sendall(lost_click + key_up)
                self.assertEqual(native.recv(7, socket.MSG_WAITALL), key_up)

                armed.clear()
                _, replacement = start_relay()
                self.assertFalse(select.select([replacement], [], [], 0)[0], 'Stale click crossed the outage')
                fresh_click = RECORD.pack(1, 30000, 42000, 0)
                data.sendall(fresh_click)
                self.assertEqual(replacement.recv(7, socket.MSG_WAITALL), fresh_click)
            finally:
                done.sendall(b'DONE')
                self.assertEqual(attachment.result(timeout=4), b'DONE')

    def test_pointer_unavailable_after_runtime_reset_keeps_keyboard_and_never_falls_back(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_STATE_HOME=root):
            domain = str(uuid.uuid4())
            marker = Path(root) / 'screenferry/vm-pointer' / domain
            marker.parent.mkdir(parents=True)
            marker.touch()
            with vm_pointer.input_route(root, domain, 1, 'ua-screenferry-aux') as (inputs, native):
                native.settimeout(1)
                key = RECORD.pack(17, 42, 0, 0)
                inputs.forward(RECORD.pack(1, 3000, 4500, 0) + key)
                self.assertEqual(native.recv(7), key)
                native.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    native.recv(7)
            with vm_pointer.input_route(root, domain, 0, 'ua-screenferry') as path:
                self.assertIsNone(path)


class PointerMotion(unittest.TestCase):
    def test_only_moves_followed_by_another_move_are_dropped(self):
        move = [RECORD.pack(0, x, 0, 0) for x in range(6)]
        down, up, wheel = RECORD.pack(1, 9, 9, 0), RECORD.pack(2, 9, 9, 0), RECORD.pack(3, 9, 9, 1)
        records = [*move[:3], down, move[3], move[4], up, wheel, wheel, down, up, move[5]]
        self.assertEqual(vm_pointer.latest_motion(b''.join(records)),
                         b''.join([move[2], down, move[4], up, wheel, wheel, down, up, move[5]]))

    def test_link_keeps_controls_alone_and_delivers_the_last_move_without_more_input(self):
        begin, end = RECORD.pack(30, 0, 0, 0), RECORD.pack(31, 0, 0, 0)
        down, up = RECORD.pack(1, 9, 9, 0), RECORD.pack(2, 9, 9, 0)
        move = [RECORD.pack(0, x, 0, 0) for x in range(5)]
        with ExitStack() as resources, ThreadPoolExecutor(1) as worker:
            operator, host = [resources.enter_context(p) for p in socket.socketpair()]
            stdin, stdout = os.pipe(), os.pipe()
            received = resources.enter_context(open(stdin[0], 'rb', buffering=0))
            terminal = SimpleNamespace(stdin=resources.enter_context(open(stdin[1], 'wb', buffering=0)),
                                       stdout=resources.enter_context(open(stdout[0], 'rb', buffering=0)))
            resources.enter_context(open(stdout[1], 'wb', buffering=0))
            ended = worker.submit(vm_pointer_client.shuttle, operator, terminal)
            try:
                def expect(*frames):
                    data = b''.join(frame.hex().encode() + b'\r' for frame in frames)
                    actual = b''
                    while len(actual) < len(data) and select.select([received], [], [], 2)[0]:
                        actual += received.read(len(data) - len(actual))
                    self.assertEqual(actual, data)

                frames = [begin, move[0], move[1], down + move[2], move[3], up, end, begin, move[4]]
                sent = b''.join(frame.hex().encode() + b'\n' for frame in frames)
                host.sendall(sent)
                expect(begin, move[1], down, move[3], up, end, begin, move[4])
                host.sendall(sent[:20])
                expect(begin)
                host.sendall(sent[20:30])
                expect(move[0])
            finally:
                host.close()
                self.assertEqual(ended.result(timeout=2), 'VM host relay ended')

    def test_guest_relay_fits_in_a_windows_terminal_command(self):
        # The guest refused 8086 characters and accepted 7894.
        self.assertLess(len(' '.join(vm_pointer_client.relay_command())), 7900)


if __name__ == '__main__':
    unittest.main()
