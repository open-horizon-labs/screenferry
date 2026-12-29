import asyncio
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import fleet_vm as vm
import receiver
import test_hevc


KEY = '1234567890abcdef'
SERIAL = 'ipad:wifi:' + KEY
HELLO = struct.pack('>BHH', 6, 2048, 1536)
HEADER = struct.pack('>HHff', 320, 240, 1, 1)
record = struct.Struct('>BHHH').pack
report = struct.Struct('>BIH').pack

# SPS/PPS from synthetic black x264 ultrafast/zerolatency frames; only the
# leading IDR marker is needed here. These tests exercise framing, not decode.
SMALL = bytes.fromhex('00000001 6742c00dda0507ec0440000003004000000ca3c50aa8 00000001 68ce0fc8 00000165')
WIDE = bytes.fromhex('00000001 6742c01eda0280bfe5c044000003000400000300ca3c58ba80 00000001 68ce0fc8 00000165')


def packet(frame, pts=1234):
    return struct.pack('>IQ', len(frame), pts) + frame


def x264_picture(width, height):
    return subprocess.check_output([
        'ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', f'color=black:s={width}x{height}',
        '-frames:v', '1', '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
        '-threads', '2', '-f', 'h264', '-'])


class DisplayModeTests(unittest.TestCase):
    def test_videotoolbox_reference_priority(self):
        # SPS/PPS from a 640x480 Mac guest frame, followed by an IDR marker.
        parameters = bytes.fromhex('00000001 2742001eab40501ec8 00000001 28ce3c80 00000001')
        self.assertEqual(vm._mode(parameters + b'\x25'), (640, 480))
        for invalid in (b'\x05', b'\xa5', b'\x21'):
            with self.subTest(nal=invalid), self.assertRaises(ValueError):
                vm._mode(parameters + invalid)

    def test_only_negotiated_progressive_444_uses_single_pixel_crop_units(self):
        for fmt in ('yuv444p', 'yuv422p'):
            frame = subprocess.check_output([
                'ffmpeg', '-loglevel', 'error', '-f', 'lavfi',
                '-i', f'color=blue:size=322x246,format={fmt}',
                '-frames:v', '1', '-c:v', 'libx264', '-f', 'h264', '-'])
            with self.assertRaises(ValueError):
                vm._mode(frame)
            if fmt == 'yuv444p':
                self.assertEqual(vm._mode(frame, allow_444=True), (322, 246))
            else:
                with self.assertRaises(ValueError):
                    vm._mode(frame, allow_444=True)

    def test_high_and_main_profile_sps(self):
        # High profile (0x64) 1920x1200 and Main profile (0x4d) 1280x800 SPS/PPS + IDR.
        for profile, size in (('high', (1920, 1200)), ('main', (1280, 800))):
            raw = subprocess.check_output([
                'ffmpeg', '-loglevel', 'error', '-f', 'lavfi',
                '-i', f'color=c=black:s={size[0]}x{size[1]}:r=30',
                '-frames:v', '1', '-c:v', 'libx264', '-profile:v', profile,
                '-pix_fmt', 'yuv420p', '-f', 'h264', '-',
            ])
            # Strip trailing AUD/SEI before SPS if present.
            sps = raw.index(b'\x00\x00\x00\x01\x67')
            with self.subTest(profile=profile):
                self.assertEqual(vm._mode(raw[sps:]), size)


class VMInputTests(unittest.TestCase):
    def setUp(self):
        self.data = io.BytesIO()
        self.seat = vm._Input(self.data, 7)

    def test_logical_pointer_and_keyboard_must_each_be_granted_and_selected(self):
        press = record(17, 0, 0, 4)
        click = record(1, 65535, 111, 0)
        for event in (click, press, record(19, 0, 0, 1), click, record(17, 30, 0, 0),
                      record(17, 0, 0, 102), record(17, 0, 0, 231), record(19, 0, 0, 4),
                      press, click, record(19, 0, 0, 0), click):
            self.seat.ipad(event)
        self.assertEqual(self.data.getvalue(), record(17, 126, 0, 0) + record(18, 126, 0, 0)
                         + click + record(2, 65535, 111, 0))
        for allowed, chosen in ((0, 1), (1, 2), (2, 4), (4, 2), (7, 6), (7, 8)):
            with self.subTest(allowed=allowed, chosen=chosen), self.assertRaises(PermissionError):
                vm._Input(self.data, allowed).ipad(record(19, 0, 0, chosen))

    def test_focus_and_detach_release_only_each_sources_keys(self):
        first, second = ('keyboard', 1), ('keyboard', 2)
        shift = record(17, 0, 0, 225)
        a, b = record(17, 0, 0, 4), record(17, 0, 0, 5)
        self.seat.ipad(record(19, 0, 0, 1))
        self.seat.ipad(shift)
        self.seat.ipad(a)
        self.seat.external(first, shift)
        self.seat.external(first, b)
        self.seat.external(second, shift)
        self.seat.external(second, shift)
        self.seat.external(second, record(18, 0, 0, 5))
        self.seat.ipad(record(19, 0, 0, 0))
        down = record(17, 42, 0, 0) + record(17, 30, 0, 0) + record(17, 48, 0, 0)
        self.assertEqual(self.data.getvalue(), down + record(18, 30, 0, 0))
        self.seat.external(first, None)
        self.seat.external(first, None)
        self.seat.external(2, None)
        released = record(18, 30, 0, 0) + record(18, 48, 0, 0)
        self.assertEqual(self.data.getvalue(), down + released)
        self.seat.external(second, record(18, 0, 0, 225))
        self.seat.external(second, None)
        self.assertEqual(self.data.getvalue(), down + released + record(18, 42, 0, 0))

    def test_backslash_aliases_held_by_position_until_last_guest_owner(self):
        source = ('keyboard', 3)
        self.seat.ipad(record(19, 0, 0, 1))
        self.seat.ipad(record(17, 0, 0, 49))
        self.seat.external(source, record(17, 0, 0, 50))
        self.seat.external(source, record(17, 0, 0, 49))
        self.seat.external(source, record(18, 0, 0, 50))
        self.seat.ipad(record(18, 0, 0, 49))
        self.assertEqual(self.data.getvalue(), record(17, 43, 0, 0))
        self.seat.external(source, None)
        self.assertEqual(self.data.getvalue(), record(17, 43, 0, 0) + record(18, 43, 0, 0))

    def test_external_roles_reject_foreign_actions_and_untrusted_keys(self):
        for source in (None, True, 7, ('mouse', 7), ('keyboard',), ('keyboard', True),
                       ('keyboard', 0), ('keyboard', -1), ('keyboard', 1, 2)):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.seat.external(source, record(17, 0, 0, 4))
        for invalid in (b'', record(1, 0, 0, 0), record(4, 0, 0, 0), record(5, 0, 0, 0),
                        record(17, 30, 0, 0), record(18, 0, 1, 4), record(17, 0, 0, 102),
                        record(17, 0, 0, 104), record(17, 0, 0, 232), record(19, 0, 0, 1),
                        report(24, 1_000_000, 0), record(255, 0, 0, 0)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.seat.external(('keyboard', 7), invalid)
        self.assertEqual(self.data.getvalue(), b'')

    def test_shared_buttons_survive_disconnect_until_last_owner_leaves(self):
        left, right = record(1, 50, 70, 0), record(8, 50, 70, 0)
        self.seat.ipad(record(19, 0, 0, 2))
        self.seat.ipad(left)
        self.seat.pointer(left, 2)
        self.seat.pointer(right, 2)
        self.seat.pointer(right, 3)
        self.seat.pointer(None, 2)
        self.seat.pointer(record(9, 0, 0, 0), 42)
        self.assertEqual(self.data.getvalue(), left + right)
        self.seat.ipad(record(4, 0, 0, 0))
        self.seat.pointer(record(0, 10, 20, 0), 3)
        self.seat.pointer(None, 3)
        self.assertEqual(self.data.getvalue(), left + right + record(2, 50, 70, 0)
                         + record(0, 10, 20, 0) + record(9, 10, 20, 0))
        for action in (5, 17, 18, 19, 20):
            with self.assertRaises(ValueError):
                self.seat.pointer(record(action, 30, 0, 0), 3)


class CodecProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_exact_successful_capabilities_count(self):
        for output, code, valid in [(b'BGRA\r\n', 0, True), (b'BGRA\n', 1, False),
                                    (b'BGRA', 0, False), (b'BGRA\nextra', 0, False),
                                    (b'welcome\nBGRA\n', 0, False)]:
            with self.subTest(output=output, code=code):
                cmd = [sys.executable, '-c', f'import os;os.write(1,{output!r});exit({code})']
                self.assertEqual(await vm._supports(cmd, b'BGRA'), valid)
        self.assertFalse(await vm._supports(['/no/such/screenferry'], b'BGRA'))

    async def test_probe_must_finish_before_attach(self):
        timeout = asyncio.timeout
        with patch.object(vm.asyncio, 'timeout', side_effect=lambda _: timeout(0.1)):
            cmd = [sys.executable, '-c', 'import time;print("BGRA",flush=True);time.sleep(10)']
            self.assertFalse(await vm._supports(cmd, b'BGRA'))


class VMStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.valid = True
        self.output = HEADER + packet(SMALL)
        self.echo_step = 0
        self.extra = asyncio.Queue()
        self.connected = asyncio.get_running_loop().create_future()
        self.process = None
        runtime = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.enterContext(patch.object(vm.broker, 'runtime', return_value=runtime))
        path = runtime / f'wifi-{KEY}.sock'
        server = await asyncio.start_unix_server(lambda r, w: self.connected.set_result((r, w)), path)
        await self.enterAsyncContext(server)
        spawn = asyncio.create_subprocess_exec

        async def substitute(*command, **kwargs):
            # Only a local synthetic child, never SSH or a real guest. Echo the
            # input as a synthetic P picture to observe exact downstream bytes.
            self.command = command
            prefix = packet(b'\0\0\1\x41' + bytes(7))[:-7]
            code = f'''import sys
out = sys.stdout.buffer
out.write({self.output!r})
out.flush()
pts = 1234
while True:
    data = sys.stdin.buffer.read(7)
    if not data:
        break
    out.write({prefix[:4]!r} + pts.to_bytes(8, 'big') + {prefix[12:]!r} + data)
    pts += {self.echo_step}
    out.flush()
'''
            self.process = await spawn(sys.executable, '-I', '-c', code, **kwargs)
            return self.process

        self.enterContext(patch.object(asyncio, 'create_subprocess_exec', substitute))

    async def start(self, roles=(), *, head=0, target='windows', presented=None, offer=6, selected=b'DCS6',
                    remote=None, size=(320, 240)):
        if remote is None:
            remote = receiver.vm_command('guest-user@fleet', 'win-1', head)
        self.task = asyncio.create_task(vm.serve_vm(SERIAL, remote, lambda: self.valid,
                                                   target=target, input_roles=roles, extra_input=self.extra.get,
                                                   presented=presented))
        self.addAsyncCleanup(self.cleanup)
        self.reader, self.writer = await asyncio.wait_for(self.connected, 2)
        self.writer.write(bytes([offer]) + HELLO[1:])
        if selected is None:
            await asyncio.wait_for(self.task, 2)
            self.fail('Rejected greeting should terminate the session')
        await self.expect(selected + struct.pack('>HHB', *size, 100))
        self.writer.write(b'Y')

    async def cleanup(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        if hasattr(self, 'writer'):
            self.writer.close()
            await self.writer.wait_closed()
        if self.process and self.process.returncode is None:
            self.process.kill()
            await self.process.wait()
            self.fail('VM child survived teardown')

    async def expect(self, data):
        self.assertEqual(await asyncio.wait_for(self.reader.readexactly(len(data)), 2), data)

    async def echo(self, data, pts=1234):
        await self.expect(packet(b'\0\0\1\x41' + data, pts))

    async def test_qemu_ignores_explicit_window_fit_even_with_mouse_selected(self):
        probe = self.enterContext(patch.object(vm, '_supports', return_value=True))
        await self.start(('mouse',))
        await self.expect(packet(SMALL))
        move = record(0, 42, 84, 0)
        self.writer.write(b'R' + record(19, 0, 0, 2) + record(5, 0x8000 | 1920, 1080, 2)
                          + record(5, 0x8000 | 1920, 0x8000 | 1080, 2) + move)
        await self.expect(packet(b'', 0x5346490202) + packet(b'', 0x5346460100))
        await self.echo(move)
        probe.assert_not_awaited()

    async def test_fit_desktop_hint_requires_selected_mouse_and_valid_size(self):
        await self.start(('mouse',))
        await self.expect(packet(SMALL))
        hint = record(5, 0xe000 | 3816, 0xe000 | 1510, 3)
        self.writer.write(b'R' + hint + record(19, 0, 0, 2) + record(5, 0x4143, 0x5456, 3)
                          + record(5, 0x4641, 0x5354, 3)
                          + record(5, 0xe000 | 5120, 0xe000 | 2304, 3)
                          + record(5, 0xe000 | 5120, 0xe000 | 1842, 3)
                          + record(5, 0xe000 | 3815, 0xe000 | 1510, 3) + hint)
        await self.expect(packet(b'', 0x5346490202) + packet(b'', 0x5346460100))
        await self.echo(hint)

    async def test_desktop_hints_never_cross_held_input_or_a_focus_loss(self):
        await self.start(('keyboard', 'mouse'))
        await self.expect(packet(SMALL))
        hint = record(5, 0xe000 | 3816, 0xe000 | 1554, 3)
        down, up = record(1, 10, 20, 0), record(2, 10, 20, 0)
        self.writer.write(b'R' + record(19, 0, 0, 3) + down + hint + up + record(17, 0, 0, 4)
                          + hint + record(19, 0, 0, 0) + hint + record(19, 0, 0, 2) + hint)
        await self.expect(packet(b'', 0x5346490203) + packet(b'', 0x5346460100))
        for event in (down, up, record(17, 30, 0, 0), record(18, 30, 0, 0), hint):
            await self.echo(event)

    async def test_desktop_hint_never_reaches_second_head(self):
        await self.start(('mouse',), head=1)
        await self.expect(packet(SMALL))
        move = record(0, 42, 84, 0)
        self.writer.write(b'R' + record(19, 0, 0, 2) + record(5, 0xe000 | 3816, 0xe000 | 1510, 3) + move)
        await self.expect(packet(b'', 0x5346490202) + packet(b'', 0x5346460100))
        await self.echo(move)

    async def test_guest_resize_and_scoped_input_over_the_same_ssh_link(self):
        self.output += packet(WIDE) + packet(WIDE)
        await self.start(('trackpad', 'keyboard'), head=1)
        self.assertEqual(self.command[-2:], ('guest-user@fleet', '.local/bin/screenferry-serve-vm win-1 1'))
        await self.expect(packet(SMALL))
        self.writer.write(b'R' + record(5, 0, 0, 3) + record(5, 1440, 1080, 2) + record(6, 60, 1000, 15))
        await self.expect(packet(b'', 0x5346490205))
        await self.expect(packet(b'', 0x5346460100))
        await self.expect(struct.pack('>IHHHH', 0, 640, 360, 640, 360) + packet(WIDE) * 2)
        # Ignored key events (before opt-in and autorepeat) must not end the display.
        key = record(17, 0, 0, 4)
        self.writer.write(key + record(19, 0, 0, 5) + key * 2 + record(10, 50, 900, 65535))
        await self.echo(record(17, 30, 0, 0))
        await self.echo(record(10, 50, 900, 65535))
        self.extra.put_nowait((8, record(8, 400, 300, 0)))
        await self.echo(record(8, 400, 300, 0))
        self.writer.write(record(19, 0, 0, 0))
        await self.echo(record(18, 30, 0, 0))
        self.extra.put_nowait((8, None))
        self.extra.put_nowait((9, record(0, 100, 200, 0)))
        await self.echo(record(9, 400, 300, 0))
        await self.echo(record(0, 100, 200, 0))
        self.writer.write(record(5, 0, 0, 0))
        await asyncio.wait_for(self.task, 2)
        self.assertIsNotNone(self.process.returncode)

    async def test_presented_display_accepts_independent_keyboard_without_tablet_opt_in(self):
        presentations = []
        await self.start(presented=lambda: presentations.append(True))
        await self.expect(packet(SMALL))
        self.assertEqual(presentations, [])
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        self.assertEqual(presentations, [True])
        key = record(17, 0, 0, 103)
        self.writer.write(key)  # No keyboard grant on the display.
        for source in (('keyboard', 8), ('keyboard', 9)):
            self.extra.put_nowait((source, key))
        await self.echo(record(17, 117, 0, 0))
        self.extra.put_nowait((('keyboard', 8), None))
        click = record(1, 30, 40, 0)
        self.extra.put_nowait((9, click))
        self.extra.put_nowait((('keyboard', 9), None))
        self.extra.put_nowait((9, None))
        await self.echo(click)
        await self.echo(record(18, 117, 0, 0))
        await self.echo(record(2, 30, 40, 0))
        self.writer.write(record(5, 0, 0, 0))
        await asyncio.wait_for(self.task, 2)
        self.assertEqual(presentations, [True])

    async def test_revoked_display_cannot_become_an_input_destination(self):
        presentations = []
        await self.start(presented=lambda: presentations.append(True))
        await self.expect(packet(SMALL))
        self.valid = False
        self.writer.write(b'R')
        with self.assertRaises(PermissionError):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(presentations, [])

    async def test_feedback_never_reaches_guest_and_echo_keeps_static_display_alive(self):
        await self.start(('keyboard',))
        await self.expect(packet(SMALL))
        self.writer.write(b'R' + report(12, 0, 0))
        await self.expect(packet(b'', 0x5346490201) + packet(b'', 0x5346460100))
        for _ in range(2):
            await self.expect(struct.pack('>IQ', 4, 4))
            token, = struct.unpack('>I', await self.reader.readexactly(4))
            self.writer.write(report(12, token, 0) + report(13, 1234, 300))
        self.writer.write(record(19, 0, 0, 1) + record(17, 0, 0, 4))
        await self.echo(record(17, 30, 0, 0))
        self.writer.write(report(24, 10_000_000, 0))
        with self.assertRaisesRegex(ValueError, 'Unsupported iPad input'):
            await asyncio.wait_for(self.task, 2)

    async def test_low_link_partial_idr_never_blocks_input_or_allows_a_probe_inside_it(self):
        # Pause an actual chunked write while the opposite direction remains
        # writable. A single send(frame), or taking the video lock for input,
        # cannot pass the two barriers in this order.
        source, peer = asyncio.StreamReader(), asyncio.StreamReader()
        blocked, resume, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        input_records = asyncio.Queue()
        payload = packet(SMALL + bytes(12000), 5678)
        prefix = b'DCS6' + struct.pack('>HHB', 320, 240, 100) + packet(SMALL)
        prefix += packet(b'', 0x5346490201) + packet(b'', 0x5346460100)

        class Display(io.BytesIO):
            def write(self, data):
                n = super().write(data)
                if self.tell() >= len(prefix) + len(payload) + 16:
                    delivered.set()
                return n

            @property
            def transport(self):
                return self

            def get_write_buffer_size(self):
                return int(len(prefix) + 12 < self.tell() < len(prefix) + len(payload))

            async def drain(self):
                if self.get_write_buffer_size():
                    blocked.set()
                    await resume.wait()

        class Bridge:
            def write(self, data):
                input_records.put_nowait(data)

            async def drain(self):
                pass

        display = Display()
        source.feed_data(HEADER + packet(SMALL) + payload)
        peer.feed_data(b'YR')
        job = asyncio.create_task(vm._session(peer, display, source, Bridge(), lambda: True,
                                              1, None, True, None, low_bandwidth=True))
        try:
            await asyncio.wait_for(blocked.wait(), 1)
            peer.feed_data(report(12, 0, 0) + record(19, 0, 0, 1) + record(17, 0, 0, 4))
            self.assertEqual(await asyncio.wait_for(input_records.get(), 1), record(17, 30, 0, 0))
            resume.set()
            # Have the viewer retire only after the complete record and probe.
            await asyncio.wait_for(delivered.wait(), 1)
            self.assertEqual(display.getvalue()[:-4], prefix + payload + struct.pack('>IQ', 4, 4))
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def test_long_paced_idr_counts_neither_as_a_stall_nor_as_proof_of_liveness(self):
        # Compress the lease, not the protocol. At 4 Mbps this record takes
        # 0.7 s, spanning both the 0.15 s lease and the 0.5 s probe interval.
        self.enterContext(patch.object(vm, '_STALL', .15))
        picture = packet(SMALL + bytes(350000), 5678)
        stats = record(6, 60, 1000, 15)
        for fault in (None, 'missing pong', 'blocked drain'):
            with self.subTest(fault=fault):
                source, peer = asyncio.StreamReader(), asyncio.StreamReader()
                source.feed_data(HEADER + packet(SMALL))
                peer.feed_data(b'YR' + report(12, 0, 0))

                class Display(io.BytesIO):
                    start = None

                    @property
                    def transport(self):
                        return self

                    def get_write_buffer_size(self):
                        return fault == 'blocked drain' and self.start and self.tell() > self.start

                    async def drain(self):
                        if self.get_write_buffer_size():
                            # Keep upstream healthy while downstream stalls.
                            await asyncio.sleep(.075)
                            peer.feed_data(stats)
                            await asyncio.Event().wait()

                    def write(self, data):
                        n = super().write(data)
                        if n == 16 and data[:12] == struct.pack('>IQ', 4, 4):
                            if fault != 'missing pong':
                                peer.feed_data(report(12, int.from_bytes(data[12:], 'big'), 0))
                            if self.start is None:
                                self.start = self.tell()
                                source.feed_data(picture)
                            else:
                                peer.feed_data(record(5, 0, 0, 0))
                        elif self.start:
                            peer.feed_data(stats)
                        return n

                display = Display()
                job = vm._session(peer, display, source, display, lambda: True, 0, None,
                                  True, None, low_bandwidth=True)
                if fault:
                    message = 'answering display probes' if fault == 'missing pong' else 'stopped accepting data'
                    with self.assertRaisesRegex(TimeoutError, message):
                        await asyncio.wait_for(job, 2)
                else:
                    await asyncio.wait_for(job, 2)
                    self.assertEqual(display.getvalue()[display.start:-16], picture)

    async def test_vm_pacing_credits_only_presented_frames_not_pings_input_or_replays(self):
        self.echo_step = 1
        await self.start(('keyboard',))
        await self.expect(packet(SMALL))
        self.writer.write(b'R' + report(12, 0, 0))
        await self.expect(packet(b'', 0x5346490201) + packet(b'', 0x5346460100))
        await self.expect(struct.pack('>IQ', 4, 4))
        token, = struct.unpack('>I', await self.reader.readexactly(4))
        self.writer.write(report(12, token, 0) + record(19, 0, 0, 1) + record(17, 0, 0, 4))
        await self.echo(record(17, 30, 0, 0))
        self.writer.write(record(18, 0, 0, 4) + record(17, 0, 0, 5))
        await self.echo(record(18, 30, 0, 0), 1235)
        await self.echo(record(17, 48, 0, 0), 1236)
        # The second ACK covers the first, not the still-pending third frame.
        self.writer.write(report(13, 999, 100) + report(13, 1235, 100))
        await self.echo(report(25, 3, 0), 1237)
        self.writer.write(report(13, 1235, 100) + report(13, 1234, 100) + report(13, 1236, 100))
        await self.echo(report(25, 4, 0), 1238)
        self.writer.write(report(25, 999, 0))
        with self.assertRaisesRegex(ValueError, 'Unsupported iPad input'):
            await asyncio.wait_for(self.task, 2)

    async def test_mac_display_never_negotiates_qemu_rate_control(self):
        self.output += packet(WIDE)
        await self.start(target='macos')
        await self.expect(packet(SMALL))
        self.writer.write(b'R')
        await self.expect(struct.pack('>IHHHH', 0, 640, 360, 640, 360) + packet(WIDE))
        self.writer.write(record(5, 0, 0, 0))
        await asyncio.wait_for(self.task, 2)

    async def test_partial_header_is_not_an_idle_desktop(self):
        self.enterContext(patch.object(vm, '_FRAME_TIMEOUT', .15))
        self.output += packet(WIDE)[:7]
        await self.start(('keyboard',))
        await self.expect(packet(SMALL))
        self.writer.write(b'R' + record(6, 60, 1000, 15))
        await self.expect(packet(b'', 0x5346490201) + packet(b'', 0x5346460100))
        with self.assertRaisesRegex(TimeoutError, 'partway through a video frame'):
            await asyncio.wait_for(self.task, 2)
        self.assertIsNotNone(self.process.returncode)
        self.assertEqual(await self.reader.read(), b'')

    async def test_fragmented_header_can_complete_with_its_frame(self):
        source = asyncio.StreamReader()
        sink = io.BytesIO()
        data = packet(SMALL)
        source.feed_data(data[:1])
        asyncio.get_running_loop().call_soon(source.feed_data, data[1:])
        await asyncio.wait_for(vm._frame(source, sink, lambda: True, (320, 240), hevc=False, first=True), 1)
        self.assertEqual(sink.getvalue(), data)

    async def test_silent_receiver_is_distinct_from_an_unchanged_picture(self):
        self.enterContext(patch.object(vm, '_STALL', .2))
        await self.start()
        await self.expect(packet(SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        with self.assertRaisesRegex(TimeoutError, 'control and feedback'):
            await asyncio.wait_for(self.task, 2)
        self.assertIsNotNone(self.process.returncode)
        self.assertEqual(await self.reader.read(), b'')

    async def test_unanswered_video_probe_reaps_child_despite_upstream_stats(self):
        self.enterContext(patch.object(vm, '_STALL', .35))
        await self.start()
        await self.expect(packet(SMALL))
        self.writer.write(b'R' + report(12, 0, 0))
        await self.expect(packet(b'', 0x5346460100) + struct.pack('>IQ', 4, 4))
        token, = struct.unpack('>I', await self.reader.readexactly(4))
        # Keep control live past the probe deadline without trying to write
        # to the retired socket after the watchdog has closed it.
        for _ in range(4):
            await asyncio.sleep(.05)
            self.writer.write(record(6, 60, 1000, 15) + report(12, token ^ 1, 0))
        with self.assertRaisesRegex(TimeoutError, 'display probes'):
            await asyncio.wait_for(self.task, 2)
        self.assertIsNotNone(self.process.returncode)

    async def test_revoked_during_static_picture_closes_both_links(self):
        await self.start(('mouse',))
        await self.expect(packet(SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346490202))
        await self.expect(packet(b'', 0x5346460100))
        self.valid = False
        with self.assertRaises(PermissionError):
            await asyncio.wait_for(self.task, 2)
        self.assertIsNotNone(self.process.returncode)
        self.assertEqual(await self.reader.read(), b'')

    async def test_cancel_while_waiting_for_presentation_reaps_ssh(self):
        await self.start()
        await self.expect(packet(SMALL))
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.task
        self.assertIsNotNone(self.process.returncode)

    async def test_malformed_stream_never_reaches_the_tablet_decoder(self):
        self.output = HEADER + packet(WIDE)
        await self.start()
        with self.assertRaisesRegex(ValueError, 'first keyframe'):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(await self.reader.read(), b'')

    async def test_ultrawide_initial_avc_after_hevc_offer(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='guest-user@fleet'))
        size = (5120, 1440)
        first = packet(await asyncio.to_thread(x264_picture, *size))
        self.output = struct.pack('>HHff', *size, 1, 1) + first
        await self.start(offer=7, size=size)
        await self.expect(first)

    async def test_ultrawide_hevc_header_and_cropped_resize(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='guest-user@fleet'))
        size = (5120, 1440)
        first = packet(test_hevc.picture(*size))
        resized = packet(test_hevc.picture(5120, 1088, crop=(0, 0, 0, 4)), 1235)
        self.output = struct.pack('>HHff', *size, -1, 1) + first + resized
        await self.start(offer=7, selected=b'DCS7', size=size)
        await self.expect(first)
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        await self.expect(struct.pack('>IHHHH', 0, 5120, 1080, 5120, 1080) + resized)

    async def test_over_budget_header_is_not_advertised(self):
        self.output = struct.pack('>HHff', 5120, 1844, 1, 1)
        with self.assertRaisesRegex(ValueError, 'Unsupported VM display size'):
            await self.start(selected=None)
        self.assertEqual(await self.reader.read(), b'')

    async def test_hevc_to_ultrawide_avc_and_back_to_small_on_one_link(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='guest-user@fleet'))
        switch = packet(b'', 0x5346430100)
        wide = await asyncio.to_thread(x264_picture, 5120, 1080)
        with self.assertRaisesRegex(ValueError, 'Unsupported VM display size'):
            vm._mode(wide)  # unrelated app windows and Mac displays
        self.output = (struct.pack('>HHff', 320, 240, -1, 1) + packet(test_hevc.SMALL)
                       + switch + packet(wide, 1235) + packet(SMALL, 1236))
        await self.start(offer=7, selected=b'DCS7')
        await self.expect(packet(test_hevc.SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        await self.expect(switch + struct.pack('>IHHHH', 0, 5120, 1080, 5120, 1080) + packet(wide, 1235))
        await self.expect(struct.pack('>IHHHH', 0, 320, 240, 320, 240) + packet(SMALL, 1236))

    async def test_invalid_ultrawide_fallback_never_forwards_the_switch(self):
        # 1842 visible rows fit, but 1856 coded rows exceed the decode budget.
        cropped = await asyncio.to_thread(x264_picture, 5120, 1842)
        for record in (packet(cropped), struct.pack('>IQ', 8 * 1024 * 1024 + 1, 1234)):
            source = asyncio.StreamReader()
            source.feed_data(packet(b'', 0x5346430100) + record)
            source.feed_eof()
            sink = io.BytesIO()
            with self.subTest(length=len(record)), self.assertRaises(ValueError):
                await vm._frame(source, sink, lambda: True, (320, 240), True, wide=True)
            self.assertEqual(sink.getvalue(), b'')

    async def test_oversized_guest_change_is_not_forwarded(self):
        oversized = await asyncio.to_thread(x264_picture, 5122, 1080)
        self.output += packet(oversized)
        await self.start()
        await self.expect(packet(SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        with self.assertRaisesRegex(ValueError, 'Unsupported VM display size'):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(await self.reader.read(), b'')

    async def test_text_clarity_probes_the_selected_hypervisor_before_attach(self):
        with patch.object(vm, '_supports', return_value=True) as probe:
            await self.start(offer=0x46, head=1)
            args, expected = probe.await_args.args
            self.assertEqual(args[-2:], ['guest-user@fleet', '.local/bin/screenferry-serve-vm --codecs --text-clarity'])
            self.assertEqual(expected, b'AVC AVC444')
            self.assertEqual(self.command[-1], '.local/bin/screenferry-serve-vm win-1 1 --text-clarity')
            # A retained older bridge can still return AVC 4:2:0.
            await self.expect(packet(SMALL))

    async def test_text_clarity_on_an_old_vm_never_sends_a_new_attach_flag(self):
        with patch.object(vm, '_supports', return_value=False):
            await self.start(offer=0x46)
            self.assertEqual(self.command[-1], '.local/bin/screenferry-serve-vm win-1 0')
            await self.expect(packet(SMALL))

    async def test_text_clarity_cannot_cancel_a_bandwidth_limit(self):
        with self.assertRaisesRegex(ValueError, 'Invalid display greeting'):
            await self.start(offer=0xc6, selected=None)
        self.assertIsNone(self.process)

    async def test_hevc_offer_to_older_vm_stays_avc(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='other'))
        await self.start(offer=7)
        self.assertEqual(self.command[-1], '.local/bin/screenferry-serve-vm win-1 0')
        await self.expect(packet(SMALL))

    async def test_low_requires_updated_hypervisor_even_if_hevc_is_optional(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='other'))
        with self.assertRaisesRegex(ValueError, 'Low bandwidth'):
            await self.start(offer=0x87, selected=None)
        self.assertIsNone(self.process)

    async def test_low_hevc_offer_keeps_limit_and_feedback_on_avc_fallback(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='guest-user@fleet'))
        await self.start(offer=0x87, head=1)
        self.assertEqual(self.command[-1], '.local/bin/screenferry-serve-vm win-1 1 --hevc --low-bandwidth')
        await self.expect(packet(SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))

    async def test_low_keeps_software_avc_limit_without_worker(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='', SCREENFERRY_HEVC_VM='guest-user@fleet'))
        await self.start(offer=0x87)
        self.assertEqual(self.command[-1], '.local/bin/screenferry-serve-vm win-1 0 --low-bandwidth')
        await self.expect(packet(SMALL))

    async def test_low_local_mirror_uses_separate_arguments_without_mutating_shared_command(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private'))
        remote = ['serve-vm', 'guest', 'mirror-0']
        await self.start(offer=0x86, remote=remote)
        self.assertEqual(self.command, ('serve-vm', 'guest', 'mirror-0', '--low-bandwidth'))
        self.assertEqual(remote, ['serve-vm', 'guest', 'mirror-0'])
        await self.expect(packet(SMALL))

    async def test_hevc_resize_worker_loss_then_avc_and_no_repeat_switch(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_HEVC_VM='guest-user@fleet'))
        switch = packet(b'', 0x5346430100)
        self.output = (struct.pack('>HHff', 320, 240, -1, 1) + packet(test_hevc.SMALL)
                       + packet(test_hevc.CROPPED) + packet(test_hevc.DELTA)
                       + switch + packet(SMALL) + switch + packet(SMALL))
        await self.start(head=1, offer=7, selected=b'DCS7')
        self.assertEqual(self.command[-1], '.local/bin/screenferry-serve-vm win-1 1 --hevc')
        await self.expect(packet(test_hevc.SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        await self.expect(struct.pack('>IHHHH', 0, 126, 70, 126, 70))
        await self.expect(packet(test_hevc.CROPPED) + packet(test_hevc.DELTA))
        await self.expect(switch + struct.pack('>IHHHH', 0, 320, 240, 320, 240) + packet(SMALL))
        with self.assertRaisesRegex(ValueError, 'Invalid VM video record'):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(await self.reader.read(), b'')

    async def test_worker_loss_cannot_inject_an_avc_delta(self):
        source = asyncio.StreamReader()
        source.feed_data(packet(b'', 0x5346430100) + packet(b'\0\0\1\x41\x80'))
        with self.assertRaisesRegex(ValueError, 'keyframe'):
            await vm._frame(source, None, lambda: True, (320, 240), True)

    async def test_click_receipts_cannot_be_injected_by_vm_or_replace_first_frame(self):
        for first in (False, True):
            source = asyncio.StreamReader()
            source.feed_data(packet(b'', 0x5346430400000000))
            clicks = vm._Clicks() if first else None
            with self.assertRaisesRegex(ValueError, 'Invalid VM video record'):
                await vm._frame(source, None, lambda: True, (320, 240), False, first=first, clicks=clicks)

    async def test_click_reply_rejects_unsolicited_ready_reserved_bits_and_zero_tag(self):
        clicks = vm._Clicks()
        for pts in (0x5346430400000000, 0x5346430400010002, 0x5346430400000001):
            source = asyncio.StreamReader()
            source.feed_data(packet(b'', pts))
            with self.assertRaises(ValueError):
                await vm._frame(source, None, lambda: True, (320, 240), False, clicks=clicks)
            clicks.probed = True

    async def test_reserved_app_packet_cannot_be_injected_as_video(self):
        self.output += packet(b'{}', 6)
        await self.start()
        await self.expect(packet(SMALL))
        self.writer.write(b'R')
        await self.expect(packet(b'', 0x5346460100))
        with self.assertRaisesRegex(ValueError, 'Invalid VM video record'):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(await self.reader.read(), b'')

    async def test_reject_spoofed_or_revoked_routes_before_opening_either_link(self):
        remote = receiver.vm_command('fleet', 'vm')
        for serial in ('ipad:usb', SERIAL + ':other'):
            with self.assertRaises(ValueError):
                await vm.serve_vm(serial, remote, lambda: True, target='windows')
        with self.assertRaises(PermissionError):
            await vm.serve_vm(SERIAL, remote, lambda: False, target='windows')
        self.assertFalse(self.connected.done())
        self.assertIsNone(self.process)
