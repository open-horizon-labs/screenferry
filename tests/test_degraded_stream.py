"""Exercise both directions of a low-bandwidth VM session on local sockets."""
import asyncio
from pathlib import Path
import socket
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_fleet_vm import WIDE, packet, record, report
import fleet_vm


class DegradedStreamTests(unittest.IsolatedAsyncioTestCase):
    async def endpoint(self, sock):
        reader, writer = await asyncio.open_unix_connection(sock=sock)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.transport.abort)
        return reader, writer

    async def test_focus_release_and_rate_recovery_across_a_full_video_socket(self):
        down, up = socket.socketpair()
        down.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        peer, display = await self.endpoint(down)
        display.transport.set_write_buffer_limits(high=1024)
        video, tablet = await self.endpoint(up)
        local, remote = socket.socketpair()
        source, sink = await self.endpoint(local)
        controls, guest = await self.endpoint(remote)

        async def pong():
            token = int.from_bytes(await video.readexactly(4), 'big')
            tablet.write(report(12, token, 0))

        async def picture(sequence, expected):
            pts = sequence * 1000
            while True:
                size, tag = struct.unpack('>IQ', await video.readexactly(12))
                if tag != 4:
                    break
                self.assertEqual(size, 4)
                await pong()
            # No smaller mode record, broken reference chain or skipped delta.
            self.assertEqual((size, tag), (len(expected), pts))
            self.assertEqual(await video.readexactly(size), expected)
            tablet.write(report(13, pts, 1000))
            self.assertEqual(await controls.readexactly(7), report(25, sequence, 0))

        async def rate():
            op, target, _ = struct.unpack('>BIH', await controls.readexactly(7))
            self.assertEqual(op, 24)
            return target

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(fleet_vm._session(peer, display, source, sink, lambda: True,
                                                1, None, True, None, low_bandwidth=True))
            guest.write(struct.pack('>HHff', 640, 360, 1, 1) + packet(WIDE, 1000))
            self.assertEqual(await video.readexactly(9), struct.pack('>4sHHB', b'DCS6', 640, 360, 100))
            tablet.write(b'Y')
            self.assertEqual(await video.readexactly(12 + len(WIDE)), packet(WIDE, 1000))
            tablet.write(b'R' + report(12, 0, 0) + record(19, 0, 0, 1) + record(17, 0, 0, 4))
            self.assertEqual(await video.readexactly(24), packet(b'', 0x5346490201) + packet(b'', 0x5346460100))
            self.assertEqual(await controls.readexactly(7), record(17, 30, 0, 0))
            self.assertEqual(await video.readexactly(12), struct.pack('>IQ', 4, 4))
            await pong()

            # Hold a 24 KiB burst for 200 ms (~1 Mbps). Earlier deltas are in
            # flight when the larger update exhausts the kernel send buffer.
            tablet.transport.pause_reading()
            delta = b'\0\0\1\x41'
            burst = [delta + bytes([i]) for i in range(3)] + [WIDE + bytes(24576)]
            guest.write(b''.join(packet(frame, seq * 1000) for seq, frame in enumerate(burst, 2)))
            while display.transport.get_write_buffer_size() <= 1024:
                await asyncio.sleep(.005)
            tablet.write(record(19, 0, 0, 0))  # focus lost, no explicit key-up
            self.assertEqual(await controls.readexactly(7), record(18, 30, 0, 0))
            await asyncio.sleep(.2)
            tablet.transport.resume_reading()
            for seq, frame in enumerate(burst, 2):
                await picture(seq, frame)
            reduced = await rate()
            # Bridge rate hints are normalized to 40 Mbps even in 4 Mbps mode.
            self.assertTrue(0 < reduced < 40_000_000)

            for seq in range(6, 12):
                frame = WIDE if seq == 6 else delta + bytes([seq])
                guest.write(packet(frame, seq * 1000))
                await picture(seq, frame)
            self.assertGreater(await rate(), reduced)
            tablet.write(record(5, 0, 0, 0))
