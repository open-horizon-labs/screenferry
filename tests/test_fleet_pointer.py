import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_pointer as pointer
from fleet_roles import Session


DISPLAY = 'abcdef0123456789'
PROFILE = dict(host='desk', key='1' * 16, token='2' * 64, pin='3' * 64,
               address='100.64.1.1', workspace='work', roles=['mouse'], target='linux')
SESSION = Session('work', PROFILE['key'], 'auth', 7)
OUTPUT = f'SCREENFERRY-IPAD-{DISPLAY}'
DOWN = struct.pack('!BHHh', 1, 16384, 32768, 0)
PRESS = struct.pack('!BHHH', 17, 0, 0, 4)
RELEASE = struct.pack('!BHHH', 18, 0, 0, 4)


class SourceTests(unittest.TestCase):
    def test_profile_cannot_redirect_or_expand_scope(self):
        with tempfile.TemporaryDirectory(dir='.') as root:
            path = Path(root) / 'sender'
            path.touch(mode=0o600)
            path.write_text(json.dumps(PROFILE))
            self.assertEqual(pointer._profile(path, 'mouse', DISPLAY), PROFILE)
            with self.assertRaises(PermissionError):
                pointer._profile(path, 'trackpad', DISPLAY)
            path.write_text(json.dumps(PROFILE | dict(roles=['mouse', 'keyboard'])))
            with self.assertRaises(PermissionError):
                pointer._profile(path, 'keyboard', DISPLAY)
            with self.assertRaises(ValueError):
                pointer._profile(path, 'mouse', DISPLAY + '\n')
            path.chmod(0o640)
            with self.assertRaises(PermissionError):
                pointer._profile(path, 'mouse', DISPLAY)
            path.chmod(0o600)
            for change in (dict(address='127.0.0.1'), dict(address='8.8.8.8'), dict(address='desk'),
                           dict(workspace='work\nother'), dict(target='auto'), dict(key='F' * 16),
                           dict(pin=''), dict(token='x' * 64), dict(roles='mouse')):
                path.write_text(json.dumps(PROFILE | change))
                with self.subTest(change=change), self.assertRaises((PermissionError, ValueError)):
                    pointer._profile(path, 'mouse', DISPLAY)

    def test_no_keyboard_combo_touchscreen_or_wrong_role(self):
        left = 1 << 0x110
        finger = 1 << 0x145
        for keys, direct, role in ((left | (1 << 30), False, 'mouse'), (finger, True, 'trackpad'),
                                   (left | finger, False, 'mouse'), (left, False, 'trackpad'),
                                   (0, False, 'mouse'), (left, False, 'keyboard'),
                                   (finger | (1 << 0x140), False, 'trackpad')):
            with self.subTest(keys=keys, role=role), self.assertRaises(PermissionError):
                pointer._check_device(keys, direct, 3, role)
        with self.assertRaises(PermissionError):
            pointer._check_device(left, False, 0, 'mouse')

    def test_replug_during_open_cannot_substitute_another_pointer(self):
        with tempfile.TemporaryFile() as original, tempfile.TemporaryFile() as replacement:
            fd = os.dup(replacement.fileno())
            with patch.object(Path, 'resolve', return_value='/dev/input/event7'), \
                    patch.object(os, 'stat', return_value=os.fstat(original.fileno())), \
                    patch.object(os, 'open', return_value=fd), self.assertRaisesRegex(OSError, 'changed'):
                with pointer._capture('chosen', 'mouse'):
                    self.fail('replacement was captured')
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_held_button_before_or_during_grab_refuses_capture(self):
        import fcntl
        left = (1 << 0x110).to_bytes(96, sys.byteorder)
        for states in ([left], [bytes(96), 0, left]):
            with self.subTest(states=len(states)), tempfile.TemporaryFile() as node:
                with patch.object(Path, 'resolve', return_value='/dev/input/event7'), \
                        patch.object(os, 'stat', return_value=os.fstat(node.fileno())), \
                        patch.object(os, 'open', return_value=os.dup(node.fileno())), \
                        patch.object(os, 'read', side_effect=BlockingIOError), \
                        patch.object(fcntl, 'ioctl', side_effect=[
                            left, bytes(4), (3).to_bytes(4, sys.byteorder), *states]), \
                        self.assertRaisesRegex(PermissionError, 'Release'):
                    with pointer._capture('chosen', 'mouse'):
                        self.fail('held button was captured')

    def test_motion_clamps_and_partial_scroll_is_per_axis(self):
        source = pointer._Pointer()
        self.assertEqual(source.move(-5000, 4000), struct.pack('!BHHh', 0, 0, 65535, 0))
        self.assertIsNone(source.wheel(0, -0.5))
        self.assertIsNone(source.wheel(1, 0.5))
        self.assertEqual(source.wheel(0, -0.6), struct.pack('!BHHh', 3, 0, 65535, -1))
        self.assertEqual(source.wheel(1, 30), struct.pack('!BHHh', 10, 0, 65535, 16))


class ChannelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reader = asyncio.StreamReader()
        self.writer = Mock(drain=AsyncMock())
        self.allowed = True

    async def serve(self, role='mouse', **kwargs):
        await pointer.serve_pointer(self.reader, self.writer, SESSION, role, OUTPUT,
                                    lambda: self.allowed, target='windows' if 'vm' in kwargs else 'linux', **kwargs)

    async def keyboard(self, *, session=SESSION, output=OUTPUT, target='windows', **options):
        await pointer.serve_keyboard(self.reader, self.writer, session, output, lambda: self.allowed,
                                     target=target, **options)

    async def test_keyboard_linux_disarms_on_partial_release(self):
        channel, compositor = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        compositor.settimeout(0.5)
        pin = Mock(workspace_id='work')
        self.reader.feed_data(PRESS + RELEASE[:6])
        self.reader.feed_eof()
        with channel, compositor, patch.object(pointer, '_linux_channel', return_value=channel) as open_channel:
            await self.keyboard(target='linux', pin=pin)
            open_channel.assert_called_once_with(pin, OUTPUT, SESSION, 'keyboard')
            self.writer.write.assert_called_once_with(b'OK linux\n')
            self.assertEqual(compositor.recv(8), struct.pack('!BHHH', 19, 0, 0, 1))
            self.assertEqual(compositor.recv(8), PRESS)
            self.assertEqual(compositor.recv(8), struct.pack('!BHHH', 19, 0, 0, 0))
            self.assertEqual(compositor.recv(8), b'')
        self.writer.close.assert_called_once()

    async def test_keyboard_vm_heartbeat_and_release_on_timeout(self):
        seen = []
        shift = struct.pack('!BHHH', 17, 0, 0, 225)
        self.reader.feed_data(pointer._HEARTBEAT + shift + PRESS + RELEASE)
        with patch.object(pointer, '_TIMEOUT', 0.05):
            await asyncio.wait_for(self.keyboard(vm=AsyncMock(side_effect=seen.append)), 1)
        self.assertEqual(seen, [shift, PRESS, RELEASE, None])
        self.assertEqual([args[0] for args, _ in self.writer.write.call_args_list],
                         [b'OK windows\n', b'\x06'])
        self.writer.close.assert_called_once()

    async def test_keyboard_vm_fences_forgery_and_buffered_input(self):
        for fields in ((0, 1, 2, 0), (1, 0, 0, 0), (3, 0, 0, 1), (4, 0, 0, 0),
                       (19, 0, 0, 1), (19, 0, 0, 0), (255, 0, 0, 1),
                       (17, 1, 0, 4), (18, 0, 1, 4), (17, 0, 0, 0), (17, 0, 0, 102),
                       (18, 0, 0, 232), (17, 0, 0, 260), (18, 0, 0, 65535)):
            with self.subTest(fields=fields):
                self.reader = asyncio.StreamReader()
                self.reader.feed_data(PRESS + struct.pack('!BHHH', *fields) + RELEASE)
                self.reader.feed_eof()
                seen = []
                await self.keyboard(vm=AsyncMock(side_effect=seen.append))
                self.assertEqual(seen, [PRESS, None])

    async def test_keyboard_revoke_fences_buffered_keys(self):
        seen = []

        async def revoke(record):
            seen.append(record)
            self.allowed = False

        self.reader.feed_data(PRESS + RELEASE)
        self.reader.feed_eof()
        await self.keyboard(vm=revoke)
        self.assertEqual(seen, [PRESS, None])

    async def test_keyboard_rejects_invalid_source_and_target_before_ack(self):
        vm = AsyncMock()
        self.reader.feed_eof()
        for change in (dict(device_id='bad'), dict(workspace_id=''), dict(session_id=''),
                       dict(generation=0), dict(generation=True), dict(generation=2**64),
                       dict(channel='mouse')):
            with self.subTest(change=change):
                await self.keyboard(session=replace(SESSION, **change), vm=vm)
        await self.keyboard(output=OUTPUT + '\n', vm=vm)
        await self.keyboard(target='macos', vm=vm)
        await self.keyboard(target='linux', vm=vm)
        with patch.object(pointer, '_linux_channel') as open_channel:
            pin = Mock(workspace_id='work')
            await self.keyboard(pin=pin)
            await self.keyboard(target='linux', pin=pin, vm=vm)
            await self.keyboard(target='linux', pin=Mock(workspace_id='other'))
            open_channel.assert_not_called()
        self.allowed = False
        await self.keyboard(vm=vm)
        self.allowed = True
        self.writer.get_extra_info.return_value = None
        await self.keyboard(vm=vm)
        self.writer.write.assert_not_called()
        vm.assert_not_awaited()

    async def test_raw_disconnect_fences_queued_click_and_disarms_linux_drag(self):
        # Replay a press, then unplug without a libinput removal event.
        raw, unplug = os.pipe()
        self.addCleanup(os.close, raw)
        sender, receiver = socket.socketpair()
        source, trigger = socket.socketpair()
        with receiver, source, trigger, os.fdopen(unplug, 'wb') as device:
            trigger.sendall(b'12')

            def replay():
                self.assertEqual(source.recv(1), b'1')
                yield time.monotonic_ns() // 1000, DOWN
                device.close()  # More input is ready, but the selected node is gone.

            with self.assertRaisesRegex(OSError, 'disconnected'), sender:
                pointer._send(sender, source.fileno(), replay, raw)
            self.assertEqual(source.recv(1), b'2')
            self.reader.feed_data(receiver.recv(1024, socket.MSG_WAITALL))
            self.reader.feed_eof()
        channel, compositor = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with compositor, patch.object(pointer, '_linux_channel', return_value=channel):
            await self.serve(pin=Mock(workspace_id='work'))
            self.assertEqual(compositor.recv(8), struct.pack('!BHHh', 19, 0, 0, 2))
            self.assertEqual(compositor.recv(8), DOWN)
            self.assertEqual(compositor.recv(8), struct.pack('!BHHh', 19, 0, 0, 0))
            self.assertEqual(compositor.recv(8), b'')
    async def test_backlog_or_suspend_ends_drag_instead_of_replaying_input(self):
        # Fresh press, then an overdue release or a click just after sleep.
        # An older (but still fresh) libinput timestamp is legal.
        move = struct.pack('!BHHh', 0, 128, 256, 0)
        wheel = struct.pack('!BHHh', 3, 128, 256, -1)
        release = struct.pack('!BHHh', 2, 128, 256, 0)
        for lag, event in ((250_001, release), (900_000, DOWN), (-1, move)):
            with self.subTest(lag=lag):
                sender, receiver = socket.socketpair()
                source, trigger = socket.socketpair()
                raw, device = socket.socketpair()
                clock = Mock(wraps=time)
                clock.monotonic_ns.return_value = 5_000_000_000
                clock.clock_gettime_ns.return_value = 12_000_000_000

                def replay():
                    yield 5_000_000, move
                    yield 4_750_000, wheel
                    yield 5_000_000, DOWN
                    if event == DOWN:
                        # Only BOOTTIME advances across suspend.
                        clock.clock_gettime_ns.return_value += lag * 1000
                        yield 5_000_000, event
                    else:
                        yield 5_000_000 - lag, event
                    self.fail('continued past stale device input')

                with receiver, source, trigger, raw, device, patch.object(pointer, 'time', clock):
                    trigger.sendall(b'1')
                    with self.assertRaisesRegex(TimeoutError, 'delayed'), sender:
                        pointer._send(sender, source.fileno(), replay, raw.fileno())
                    wire = receiver.recv(1024, socket.MSG_WAITALL)
                self.reader = asyncio.StreamReader()
                self.reader.feed_data(wire)
                self.reader.feed_eof()
                seen = []
                await self.serve(vm=AsyncMock(side_effect=seen.append))
                self.assertEqual(seen, [move, wheel, DOWN, None])

    async def test_linux_scoped_arm_and_disarm_on_injected_keyboard(self):
        channel, compositor = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(channel.close)
        self.addCleanup(compositor.close)
        compositor.settimeout(0.5)
        backend = Mock()
        backend.open_channel.return_value = channel
        pin = Mock(workspace_id='work')
        self.reader.feed_data(DOWN + struct.pack('!BHHh', 17, 0, 0, 4) + DOWN)
        self.reader.feed_eof()
        with patch.dict(sys.modules, ipad_input=backend), patch.object(
                pointer.fleet_workspace, 'discover', return_value={'session': 'private'}):
            await self.serve('trackpad', pin=pin)
        backend.open_channel.assert_called_once_with({'session': 'private'}, OUTPUT,
                                                     SESSION.device_id, 7, ('trackpad',))
        self.writer.write.assert_called_once_with(b'OK linux\n')
        self.assertEqual(compositor.recv(8), struct.pack('!BHHh', 19, 0, 0, 4))
        self.assertEqual(compositor.recv(8), DOWN)
        self.assertEqual(compositor.recv(8), struct.pack('!BHHh', 19, 0, 0, 0))
        self.assertEqual(compositor.recv(8), b'')

    async def test_unavailable_plugin_and_invalid_output_refuse_before_ack(self):
        for error in (RuntimeError('compositor changed'), ValueError('invalid lease')):
            with self.subTest(error=error), patch.object(pointer, '_linux_channel', side_effect=error):
                await self.serve(pin=Mock(workspace_id='work'))
                self.writer.write.assert_not_called()
                self.writer.close.assert_called_once()
                self.writer.reset_mock()

    async def test_cancel_during_compositor_open_closes_without_arming(self):
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        channel, compositor = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(channel.close)
        self.addCleanup(compositor.close)
        compositor.settimeout(0.5)

        def open_channel(*args):
            loop.call_soon_threadsafe(started.set)
            channel.recv(1)
            return channel

        with patch.object(pointer, '_linux_channel', open_channel):
            task = asyncio.create_task(self.serve(pin=Mock(workspace_id='work')))
            await started.wait()
            task.cancel()
            compositor.send(b'Y')
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.writer.write.assert_not_called()
        self.assertEqual(compositor.recv(8), b'')

    async def test_mac_pointer_still_works_but_cannot_turn_into_a_keyboard(self):
        seen = []
        self.reader.feed_data(DOWN + struct.pack('!BHHH', 17, 0, 0, 4))
        await pointer.serve_pointer(self.reader, self.writer, SESSION, 'mouse', OUTPUT, lambda: True,
                                    target='macos', vm=AsyncMock(side_effect=seen.append))
        self.writer.write.assert_called_once_with(b'OK macos\n')
        self.assertEqual(seen, [DOWN, None])

    async def test_vm_never_accepts_arm_keyboard_or_oversized_scroll(self):
        for action, value in ((19, 1), (17, 9), (18, 9), (0, 1), (3, 17), (10, -17)):
            with self.subTest(action=action):
                self.reader = asyncio.StreamReader()
                self.reader.feed_data(DOWN + struct.pack('!BHHh', action, 0, 0, value) + DOWN)
                self.reader.feed_eof()
                seen = []
                await self.serve(vm=AsyncMock(side_effect=seen.append))
                self.assertEqual(seen, [DOWN, None])

    async def test_partial_record_and_revoke_release_held_button(self):
        seen = []

        async def dispatch(record):
            seen.append(record)
            self.allowed = False

        self.reader.feed_data(DOWN + DOWN[:3])
        await asyncio.wait_for(self.serve(vm=dispatch), timeout=1)
        self.assertEqual(seen, [DOWN, None])
        self.writer.close.assert_called_once()

    async def test_no_arm_without_tls_grant_and_unique_target(self):
        vm = AsyncMock()
        await self.serve('keyboard', vm=vm)
        await self.serve(pin=Mock(), vm=vm)
        await self.serve(pin=Mock(workspace_id='other'))
        self.allowed = False
        await self.serve(vm=vm)
        self.allowed = True
        self.writer.get_extra_info.return_value = None
        await self.serve(vm=vm)
        self.writer.write.assert_not_called()
        vm.assert_not_awaited()

    async def test_tls_pin_before_token_target_before_capture_and_release_on_eof(self):
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        key, cert = Path(tmp.name) / 'key', Path(tmp.name) / 'cert'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                        '-nodes', '-keyout', key, '-out', cert, '-subj', '/CN=isolated'],
                       check=True, stderr=subprocess.PIPE)
        ssl_server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_server.load_cert_chain(cert, key)
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
        requests = asyncio.Queue()
        events = asyncio.Queue()

        async def handle(reader, writer):
            line = await reader.readline()
            requests.put_nowait(line)
            if line:
                await pointer.serve_pointer(reader, writer, SESSION, 'mouse', OUTPUT, lambda: True,
                                            vm=events.put, target='windows')
            else:
                writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0, ssl=ssl_server)
        address = server.sockets[0].getsockname()
        connect = socket.create_connection

        def send(profile):
            with patch.object(socket, 'create_connection', side_effect=lambda _, timeout: connect(address, timeout)):
                with pointer._connect(profile, 'mouse', DISPLAY) as peer:
                    peer.sendall(pointer._HEARTBEAT + DOWN)
                    self.assertEqual(peer.recv(1), b'\x06')

        async with server, asyncio.timeout(3):
            with self.assertRaisesRegex(PermissionError, 'certificate'):
                await asyncio.to_thread(send, PROFILE)
            self.assertEqual(await requests.get(), b'')
            with self.assertRaisesRegex(PermissionError, 'target'):
                await asyncio.to_thread(send, PROFILE | dict(pin=pin))
            self.assertIsNone(await events.get())
            await asyncio.to_thread(send, PROFILE | dict(pin=pin, target='windows'))
            for _ in range(2):
                self.assertEqual(await requests.get(),
                                 f"POINTER1 {PROFILE['key']} {PROFILE['token']} work mouse {DISPLAY}\n".encode())
            self.assertEqual(await events.get(), DOWN)
            self.assertIsNone(await events.get())
