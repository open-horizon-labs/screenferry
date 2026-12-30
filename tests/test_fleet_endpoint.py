"""Two isolated PipeWire graphs and a loopback Tailnet fixture. No hardware."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_endpoint_trial as trial
import test_fleet_tailnet as tailnet
import aux_channels
import fleet_opus
import fleet_camera
import fleet_caption_tap as captions
import fleet_endpoint as endpoint
import fleet_media
import fleet_pipewire
from fleet_audio import FleetAudio
from fleet_client import CameraFormat, Tailnet


class EndpointTests(unittest.TestCase):
    def test_camera_standby_queued_during_other_lane_setup_prevents_capture(self):
        with (patch.object(endpoint, '_poll_demand', side_effect=[False, BrokenPipeError]),
              patch.object(endpoint, '_camera_stream') as capture):
            with self.assertRaises(BrokenPipeError):
                asyncio.run(endpoint._send_camera_on_demand(
                    None, endpoint._Graph(), {}, (1, [2]), 'old', True, CameraFormat(), ()))
            capture.assert_not_called()

    def test_camera_standby_allows_only_the_original_link_until_removal(self):
        graph = endpoint._Graph()
        for key, kind in ((1, 'Node'), (2, 'Port'), (3, 'Node'), (4, 'Port')):
            graph.apply([dict(id=key, type='PipeWire:Interface:' + kind,
                              info={'props': {'object.serial': key + 10}})])
        graph.select(1, [2])
        graph.select(3, [4])
        link = {'output-node-id': 1, 'output-port-id': 2, 'input-node-id': 3,
                'input-port-id': 4, 'state': 'active', 'props': {'object.serial': 15}}
        graph.apply([dict(id=5, type='PipeWire:Interface:Link', info=link)])
        graph.links.add((2, 4))
        self.assertTrue(graph.linked())
        graph.release_stream(3, [4], [(2, 4)])
        self.assertTrue(graph.linked())  # link removal trails demand-off
        for key, change in ((6, {}), (5, {'input-port-id': 7}), (5, {'props': {'object.serial': 25}})):
            with self.subTest(key=key, change=change):
                graph.apply([dict(id=key, type='PipeWire:Interface:Link', info={**link, **change})])
                with self.assertRaises(PermissionError):
                    graph.linked()
                if key != 5:
                    graph.apply([{'id': key}])
        graph.apply([{'id': 5}, {'id': 4}, {'id': 3}])
        self.assertTrue(graph.linked())
        with self.assertRaises(BrokenPipeError):
            graph.apply([{'id': 1}])

    def test_reject_default_aliases_and_reusable_ids(self):
        for alias in ('', 'auto', 'Default', '@DEFAULT_AUDIO_SOURCE@', '23', '0', '*'):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                endpoint._name(alias)
        with self.assertRaises(ValueError):
            asyncio.run(endpoint.join(None, 'pipewire-0'))

    def test_reused_port_id_on_a_surviving_stream_is_still_fatal(self):
        graph = endpoint._Graph()
        node = dict(id=9, type='PipeWire:Interface:Node', info={'props': {'object.serial': 30}})
        port = dict(id=10, type='PipeWire:Interface:Port', info={'props': {'object.serial': 31, 'node.id': 9}})
        graph.apply([node, port])
        graph.select(9, [10])
        replacement = dict(port, info={'props': {'object.serial': 32, 'node.id': 9}})
        with self.assertRaisesRegex(BrokenPipeError, 'disappeared'):
            graph.apply([{'id': 10}, replacement])
        with self.assertRaisesRegex(BrokenPipeError, 'replaced'):
            graph.apply([replacement])

    def test_speaker_malformed_truncated_or_replayed(self):
        for record in (b'', struct.pack('!QI', 1, 1920) + bytes(4), struct.pack('!QI', 1, 65535)):
            with self.assertRaises((ValueError, OSError)):
                endpoint._speaker_packet(io.BytesIO(record))
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        packet = struct.pack('!QI', 1, 1920) + bytes(1920)
        with self.assertRaisesRegex(ValueError, 'Replayed'):
            asyncio.run(endpoint._play(io.BytesIO(packet * 2), writer, endpoint._now_us()))
        self.assertEqual(os.read(reader, 4096), bytes(1920))

    @unittest.skipUnless(fleet_opus.available(), 'requires system libopus')
    def test_invalid_opus_speaker_packet_stops_before_playback(self):
        with ExitStack() as stack:
            reader, writer = os.pipe()
            stack.callback(os.close, reader)
            stack.callback(os.close, writer)
            os.set_blocking(reader, False)
            decoder = stack.enter_context(fleet_opus.OpusDecoder())
            for size, packet in [(0, b''), (4001, b''), (1, b'\xff'), (3, b'\xf0\xff\xfe')]:
                stream = io.BytesIO(struct.pack('!QI', 1, size) + packet)
                with self.subTest(size=size), self.assertRaises(ValueError):
                    asyncio.run(endpoint._play(stream, writer, endpoint._now_us(), decoder))
            with self.assertRaises(BlockingIOError):
                os.read(reader, 1)

    def test_bunched_speaker_paces_after_late_packet_and_rechecks_age_on_wake(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        # The first three frames were already in TLS when the graph started.
        frames = iter([(0, 0), (20, 0), (40, 0), (60, 28), (80, 40), (100, 60), (180, 140)])
        observed = []
        now = 0

        async def receive(*_):
            nonlocal now
            item = next(frames, None)
            if item is None:
                raise BrokenPipeError
            stamp, arrival = item
            now = max(now, arrival)
            return stamp * 1000, bytes([stamp]) * 1920

        async def advance(delay):
            nonlocal now
            now += round(delay * 1000)
            if now == 68:
                now += 61  # scheduler stall while the fourth packet waits

        write = os.write

        def playout(fd, payload):
            observed.append((now, payload[0]))
            write(fd, payload)
            self.assertEqual(os.read(reader, len(payload)), payload)

        with patch.object(endpoint, 'time') as clock, patch.object(fleet_media, 'time', clock), \
                patch.object(endpoint, 'asyncio') as driver, patch.object(endpoint, 'os') as io_driver:
            clock.clock_gettime_ns.side_effect = lambda _: now * 1_000_000
            driver.to_thread = receive
            driver.sleep = advance
            io_driver.write = playout
            with self.assertRaises(BrokenPipeError):
                asyncio.run(endpoint._play(None, writer, 0))
        self.assertEqual(observed, [(0, 0), (0, 20), (0, 40), (28, 60), (48, 80), (140, 180)])

    def test_speaker_does_not_replay_startup_backlog_or_let_stale_pcm_renew(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)

        def packet(ms):
            return struct.pack('!QI', ms * 1000, 1920) + bytes([ms]) * 1920

        with patch.object(endpoint, 'time') as clock, patch.object(fleet_media, 'time', clock):
            clock.clock_gettime_ns.return_value = 140_000_000
            with self.assertRaises(BrokenPipeError):
                asyncio.run(endpoint._play(io.BytesIO(packet(0) + packet(20) + packet(120)), writer, 0))
            self.assertEqual(os.read(reader, 4096), bytes([120]) * 1920)
            # An unbroken stream of outdated packets must still expire.
            arrivals = iter((100, 250, 500, 749, 750))
            def read(_, opus):
                ms = next(arrivals)
                clock.clock_gettime_ns.return_value = ms * 1_000_000
                return ms * 100, bytes(1920)
            clock.clock_gettime_ns.return_value = 0
            with patch.object(endpoint, '_speaker_packet', read), self.assertRaises(TimeoutError):
                asyncio.run(endpoint._play(None, writer, 0))
            with self.assertRaises(BlockingIOError):
                os.read(reader, 4096)

    def test_sleep_during_speaker_read_expires_even_a_well_formed_first_packet(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        os.set_blocking(reader, False)
        with patch.object(endpoint, 'time') as clock:
            clock.monotonic_ns.return_value = clock.clock_gettime_ns.return_value = 0
            def wake(_, opus):
                clock.clock_gettime_ns.return_value = endpoint.LEASE_MS * 1_000_000
                return 1, bytes(endpoint.PCM_BYTES)
            with patch.object(endpoint, '_speaker_packet', wake), self.assertRaisesRegex(TimeoutError, 'Speaker'):
                asyncio.run(endpoint._play(None, writer, 0))
            with self.assertRaises(BlockingIOError):
                os.read(reader, 1)

    def test_full_speaker_queue_does_not_accumulate_late_frames(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        os.set_blocking(writer, False)
        packets = [struct.pack('!QI', i, 1920) + i.to_bytes(2, 'little') + bytes(1918) for i in range(1, 9)]
        with self.assertRaises(BrokenPipeError):
            asyncio.run(endpoint._play(io.BytesIO(b''.join(packets)), writer, endpoint._now_us()))
        self.assertEqual(os.read(reader, 16384), packets[0][12:] + packets[1][12:])


class CaptionTapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 1_000_000
        for module in (captions, endpoint):
            self.enterContext(patch.object(module, '_now_us', lambda: self.now))
        self.control, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        self.addCleanup(self.control.close)
        self.tap = captions.CaptionTap(child.detach(), ('mic', 'speaker'))
        self.addCleanup(self.tap.close)
        self.pcm = b'a' * endpoint.PCM_BYTES

    def open(self, *roles):
        reader = self.enterContext(captions.request(self.control, roles))
        reader.setblocking(False)
        self.tap._receive()
        self.now += 20_000
        return reader

    async def read(self, reader):
        return await asyncio.wait_for(asyncio.get_running_loop().sock_recv(reader, 2048), 1)

    async def test_only_fresh_whole_frames_from_the_current_consent(self):
        self.tap.send('speaker', self.now, self.pcm)
        first = self.open('speaker')
        self.tap.send('mic', self.now, self.pcm)
        self.tap.send('speaker', self.now - 30_000, self.pcm)
        self.tap.send('speaker', self.now - 1, self.pcm)  # Straddles consent.
        self.now += 80_000
        self.tap.send('speaker', self.now - 80_000, self.pcm)
        with self.assertRaises(BlockingIOError):
            first.recv(2048)
        self.tap.send('speaker', self.now, self.pcm)
        self.assertEqual(await self.read(first), b'S' + self.pcm)

        second = self.open('mic')
        self.assertEqual(await self.read(first), b'')
        self.tap.send('speaker', self.now, self.pcm)
        self.tap.send('mic', self.now, self.pcm)
        self.assertEqual(await self.read(second), b'M' + self.pcm)
        second.shutdown(socket.SHUT_WR)
        self.assertEqual(await self.read(second), b'')  # EOF disarms even in silence.

    async def test_suspend_expires_consent_and_control_loss_closes_replacement(self):
        start = self.now
        reader = self.open('speaker', 'mic')
        self.now = start + 1_800_000_000
        self.tap.send('speaker', self.now, self.pcm)
        self.assertEqual(await self.read(reader), b'')
        replacement = self.open('mic')
        self.tap.send('mic', self.now, self.pcm)
        self.assertEqual(await self.read(replacement), b'M' + self.pcm)
        self.control.close()
        self.assertEqual(await self.read(replacement), b'')

    async def test_full_socket_ends_only_the_slow_subscriber_without_replay(self):
        reader = self.open('mic')
        for _ in range(256):
            self.tap.send('mic', self.now, self.pcm)
        count = 0
        while reader.recv(2048):
            count += 1
        self.assertGreater(count, 0)
        self.assertLess(count, 256)
        replacement = self.open('mic')
        fresh = b'b' * endpoint.PCM_BYTES
        self.tap.send('mic', self.now, fresh)
        self.assertEqual(await self.read(replacement), b'M' + fresh)

    async def test_boost_only_changes_decoded_local_playback_not_mic_or_captions(self):
        reader = self.open('mic', 'speaker')
        mic = endpoint._Mic()
        sent = []
        peer = type('Peer', (), {'sendall': staticmethod(sent.append)})()
        mic.data_received(self.pcm)
        task = asyncio.create_task(endpoint._send(peer, mic, 'mic', captions=self.tap))
        try:
            self.assertEqual(await self.read(reader), b'M' + self.pcm)
            self.assertEqual(sent[0][12:], self.pcm)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        source, sink = os.pipe()
        self.addCleanup(os.close, source)
        self.addCleanup(os.close, sink)
        decoder = type('Decoder', (), {'decode': lambda _, data: data * endpoint.PCM_BYTES})()
        stream = io.BytesIO(struct.pack('!QI', 1, 1) + b's')
        boost = endpoint._SpeakerBoost()
        louder = b'h' * endpoint.PCM_BYTES
        with patch.object(boost, 'process', return_value=louder) as process, self.assertRaises(BrokenPipeError):
            await endpoint._play(stream, sink, self.now, decoder, self.tap, boost)
        process.assert_called_once_with(1, b's' * endpoint.PCM_BYTES)
        self.assertEqual(os.read(source, endpoint.PCM_BYTES), louder)
        self.assertEqual(await self.read(reader), b'S' + b's' * endpoint.PCM_BYTES)


class MicrophoneTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = self.enterContext(patch.object(endpoint, 'time'))
        self.clock.monotonic_ns.return_value = 0
        self.clock.clock_gettime_ns.side_effect = lambda _: self.clock.monotonic_ns()
        self.clock.time_ns.side_effect = lambda: self.clock.clock_gettime_ns(time.CLOCK_BOOTTIME) + 1_000_000_000_000
        self.loop = asyncio.get_running_loop()
        self.sent = asyncio.Queue()
        self.resume = threading.Event()
        self.resume.set()

    def sendall(self, packet):
        self.loop.call_soon_threadsafe(self.sent.put_nowait, packet)
        if not self.resume.wait(2):
            raise TimeoutError('Test sender was not released')

    def start(self, source, role='mic'):
        task = asyncio.create_task(endpoint._send(self, source, role))

        async def stop():
            self.resume.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(stop)
        return task

    def feed(self, mic, ms, data):
        self.clock.monotonic_ns.return_value = ms * 1_000_000
        mic.data_received(data)

    async def packet(self, ms, data):
        packet = await asyncio.wait_for(self.sent.get(), 2)
        self.assertEqual(packet, struct.pack('!QI', ms * 1000, len(data)) + data)

    async def assert_quiet(self, mic):
        # Run the sender through its first dispatch. A single worker puts
        # the barrier behind any submitted write, without a timing guess.
        self.loop.set_default_executor(ThreadPoolExecutor(1))
        task = asyncio.create_task(mic.send(self))
        try:
            await asyncio.sleep(0)
            await asyncio.to_thread(self.resume.wait)
            self.assertTrue(self.sent.empty())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    class DelayedVoice:
        def __init__(self):
            self.reset()

        def reset(self):
            self.previous = endpoint.SILENCE

        def process(self, data):
            previous, self.previous = self.previous, data
            return previous

        def close(self):
            self.reset()

    async def test_speaker_boost_drops_lookahead_when_bunched_packets_hide_a_local_skip(self):
        for failure in ('stale', 'full', 'blocked'):
            with self.subTest(failure=failure), ExitStack() as stack:
                reader, writer = os.pipe()
                stack.callback(os.close, reader)
                stack.callback(os.close, writer)
                os.set_blocking(reader, False)
                boost = endpoint._SpeakerBoost()
                boost.leveler = self.DelayedVoice()
                # Only 28 ms between surviving packets: the timestamps alone
                # cannot tell the leveler that the middle packet was lost.
                stamps = iter((20, 34, 48))

                def receive(_, opus):
                    ms = next(stamps, None)
                    if ms is None:
                        raise BrokenPipeError
                    arrival = 99 if failure == 'stale' and ms > 20 else ms
                    self.clock.monotonic_ns.return_value = arrival * 1_000_000
                    if failure == 'full':
                        if ms == 34:
                            os.write(writer, endpoint.SILENCE)
                        elif ms == 48:
                            self.assertEqual(os.read(reader, 4096), endpoint.SILENCE * 2)
                    return ms * 1000, bytes([ms]) * endpoint.PCM_BYTES

                if failure == 'blocked':
                    def write(fd, data):
                        if self.clock.monotonic_ns() == 34_000_000:
                            raise BlockingIOError
                        return os.write(fd, data)
                    stack.enter_context(patch.object(endpoint, 'os')).write = write

                self.clock.monotonic_ns.return_value = 0
                with patch.object(endpoint, '_speaker_packet', receive), self.assertRaises(BrokenPipeError):
                    await endpoint._play(None, writer, 0, boost=boost)
                self.assertEqual(os.read(reader, 4096), endpoint.SILENCE * (1 if failure == 'full' else 2))

    async def test_speaker_boost_clears_lookahead_on_mute_gaps_and_disable(self):
        boost = endpoint._SpeakerBoost()
        a, b, silence = b'a' * 1920, b'b' * 1920, bytes(1920)
        self.assertEqual(boost.process(20_000, a), a)
        with patch.dict(sys.modules, {'call_memory.live.fleet_voice': None}):
            self.assertFalse(boost.enable(True))
        self.assertEqual(boost.process(40_000, b), b)
        with patch.dict(sys.modules, {'call_memory.live.fleet_voice': type('Voice', (), {'VoiceBoost': self.DelayedVoice})}):
            self.assertTrue(boost.enable(True))
            for ms, raw, heard in [(60, a, silence), (80, b, a), (100, silence, silence),
                                   (120, a, silence), (140, b, a), (180, b, silence)]:
                self.assertEqual(boost.process(ms * 1000, raw), heard)
            self.assertTrue(boost.enable(False))
            self.assertEqual(boost.process(200_000, a), a)
            self.assertTrue(boost.enable(True))
            self.assertEqual(boost.process(220_000, b), silence)
            boost.enable(False)

    async def test_pipewire_read_sizes_preserve_200_adjacent_microphone_packets(self):
        markers = [bytes([i]) * endpoint.PCM_BYTES for i in range(1, 201)]
        stream = b''.join(markers)

        async def immediate(write, *args):
            # Give every read an idle socket; only PipeWire batching varies.
            write(*args)

        for sizes in ((512,), (960,), (1024,), (512, 512, 512, 1536)):
            with self.subTest(samples=sizes), patch.object(asyncio, 'to_thread', immediate):
                self.clock.monotonic_ns.return_value = 0
                mic = endpoint._Mic()
                packets = []
                with patch.object(self, 'sendall', packets.append):
                    sender = asyncio.create_task(mic.send(self))
                    try:
                        pos = read = 0
                        while pos < len(stream):
                            end = min(pos + 2 * sizes[read % len(sizes)], len(stream))
                            self.feed(mic, round(end / 96), stream[pos:end])
                            await asyncio.sleep(0)
                            pos, read = end, read + 1
                    finally:
                        sender.cancel()
                        await asyncio.gather(sender, return_exceptions=True)
                self.assertEqual(len(packets), len(markers))
                previous = -1000
                for packet, marker in zip(packets, markers):
                    stamp, size = struct.unpack_from('!QI', packet)
                    self.assertGreaterEqual(stamp - previous, 1000)
                    self.assertEqual(size, len(marker))
                    self.assertEqual(packet[12:], marker)
                    previous = stamp

    async def test_pair_excludes_pre_link_or_expired_first_fragment(self):
        old, fresh = b'x' * 1920, b'f' * 1920
        for pre_link in (True, False):
            with self.subTest(pre_link=pre_link):
                self.clock.monotonic_ns.return_value = 0
                mic = endpoint._Mic()
                self.feed(mic, 5, old[:1])
                if pre_link:
                    prime = asyncio.create_task(mic.prime())
                    await asyncio.sleep(0)
                self.feed(mic, 30, old[1:2])
                ms = 40 if pre_link else 70
                self.feed(mic, ms, old[2:] + fresh)
                if pre_link:
                    await asyncio.wait_for(prime, 1)
                self.start(mic)
                await self.packet(ms, fresh)

    async def test_mute_supersedes_speech_in_same_read(self):
        mic = endpoint._Mic()
        self.feed(mic, 40, b'x' * 1920 + endpoint.SILENCE)
        self.start(mic)
        await self.packet(40, endpoint.SILENCE)

    async def test_blocked_first_of_pair_resumes_only_at_latest_packet(self):
        mic = endpoint._Mic()
        a, b, c, d = (bytes([i]) * 1920 for i in range(1, 5))
        self.resume.clear()
        self.feed(mic, 40, a + b)
        self.start(mic)
        await self.packet(20, a)
        self.feed(mic, 80, c + d)
        self.resume.set()
        await self.packet(80, d)

    async def test_executor_rechecks_pair_identity_and_first_fragment_expiry(self):
        old, fresh, replacement = (bytes([i]) * 1920 for i in range(1, 4))
        for superseded in (True, False):
            with self.subTest(superseded=superseded):
                self.clock.monotonic_ns.return_value = 0
                mic = endpoint._Mic()
                self.feed(mic, 5, old[:1])
                self.feed(mic, 40, old[1:] + fresh)

                async def delayed(write, *args):
                    if superseded and self.clock.monotonic_ns() == 40_000_000:
                        self.feed(mic, 70, replacement)
                    else:
                        self.clock.monotonic_ns.return_value = 70_000_000
                    write(*args)

                with patch.object(asyncio, 'to_thread', delayed):
                    self.start(mic)
                    if superseded:
                        await self.packet(70, replacement)
                    else:
                        await self.packet(40, fresh)

    async def test_send_stall_keeps_only_latest_whole_quantum_and_camera_runs(self):
        mic = endpoint._Mic()
        a, b, c, d, e, f = (bytes([i]) * 1920 for i in range(6))
        self.feed(mic, 20, a)
        self.feed(mic, 40, b)  # Still waiting for the other links.
        self.resume.clear()
        self.start(mic)
        await self.packet(40, b)
        self.feed(mic, 60, c[:1])
        self.feed(mic, 80, c[1:] + d)
        self.feed(mic, 100, e + f[:301])

        camera = asyncio.StreamReader()
        picture = endpoint._AUD + b'\xf0\x00\x00\x01\x65'
        camera.feed_data(f'1000100000 {len(picture)}\n'.encode() + picture)
        self.start(camera, 'camera')
        await self.packet(100, picture)

        self.clock.monotonic_ns.return_value = 110_000_000
        self.resume.set()
        await self.packet(100, e)
        self.feed(mic, 120, f[301:])
        await self.packet(120, f)

    async def test_one_camera_picture_needs_no_successor_and_stalled_frames_require_restart(self):
        camera = asyncio.StreamReader()
        key = endpoint._AUD + b'\x10\0\0\1\x67\x42\0\0\1\x68\x80\0\0\1\x65\x80'
        delta = endpoint._AUD + b'\x30\0\0\1\x41\x80'

        def packet(ms, picture):
            return f'{1_000_000_000 + ms * 1000} {len(picture)}\n'.encode() + picture

        self.clock.monotonic_ns.return_value = 400_000_000
        self.start(camera, 'camera')
        camera.feed_data(packet(40, key) + packet(380, delta) + packet(390, key))
        await self.packet(390, key)
        self.resume.clear()
        camera.feed_data(packet(399, delta))
        await self.packet(399, delta)
        camera.feed_data(packet(400, delta))
        self.clock.monotonic_ns.return_value = 650_000_000
        self.resume.set()
        camera.feed_data(packet(620, delta) + packet(640, key))
        await self.packet(640, key)

    async def test_stale_hevc_requests_idr_and_discards_dependent_frames_without_aud(self):
        camera, control = asyncio.StreamReader(), io.BytesIO()
        key = b''.join(b'\0\0\1' + bytes((kind << 1, 1, 128)) for kind in (32, 33, 34, 20))
        delta = b'\0\0\0\1\x02\x01\x80'
        self.clock.monotonic_ns.return_value = 400_000_000
        for stamp, picture in ((40, key), (350, delta), (380, key), (399, delta)):
            camera.feed_data(f'{stamp * 1000} {len(picture)}\n'.encode() + picture)
        camera.feed_eof()
        with self.assertRaises(asyncio.IncompleteReadError):
            await endpoint._send(self, endpoint._CameraSource(camera, control, 'hevc'), 'camera')
        self.assertEqual(control.getvalue(), b'I')
        await self.packet(380, key)
        await self.packet(399, delta)
        self.assertTrue(self.sent.empty())

    async def test_camera_queued_across_sleep_needs_a_fresh_restart(self):
        camera = asyncio.StreamReader()
        key = endpoint._AUD + b'\x10\0\0\1\x67\x42\0\0\1\x68\x80\0\0\1\x65\x80'
        delta = endpoint._AUD + b'\x30\0\0\1\x41\x80'
        for ms, unit in ((0, key), (59_980, delta), (60_000, key)):
            camera.feed_data(f'{1_000_000_000 + ms * 1000} {len(unit)}\n'.encode() + unit)
        camera.feed_eof()

        async def wake(write, *args):
            self.clock.clock_gettime_ns.side_effect = lambda _: 60_000_000_000
            return write(*args)

        with patch.object(asyncio, 'to_thread', wake), self.assertRaises(asyncio.IncompleteReadError):
            await endpoint._send(self, camera, 'camera')
        await self.packet(60_000, key)
        self.assertTrue(self.sent.empty())

    async def test_sleep_expires_queued_mic_and_drains_pre_sleep_pipe(self):
        mic = endpoint._Mic()
        stale = b'x' * endpoint.PCM_BYTES
        self.feed(mic, 20, stale)
        self.clock.clock_gettime_ns.side_effect = lambda _: self.clock.monotonic_ns() + 60_000_000_000
        await self.assert_quiet(mic)
        self.feed(mic, 21, stale)
        self.feed(mic, 22, stale)
        await self.assert_quiet(mic)
        self.start(mic)
        fresh = b'f' * endpoint.PCM_BYTES
        self.feed(mic, 42, fresh)
        await self.packet(60_042, fresh)

    async def test_camera_rejects_bad_output_before_sending(self):
        for data in (b'empty\n', b'0 2097153\n', b'1000000000 6\nbroken',
                     b'1000200000 6\n' + endpoint._AUD + b'\x10'):
            source = asyncio.StreamReader()
            source.feed_data(data)
            source.feed_eof()
            with self.subTest(data=data), self.assertRaises(ValueError):
                await endpoint._send(self, source, 'camera')
            self.assertTrue(self.sent.empty())

    async def test_active_link_is_not_live_until_a_fresh_whole_microphone_quantum(self):
        mic = endpoint._Mic()
        data = bytes(1920)
        self.feed(mic, 10, data + b'x')
        self.clock.monotonic_ns.return_value = 20_000_000
        graph = endpoint._Graph(asyncio.StreamReader())
        live = asyncio.Event()
        task = asyncio.create_task(endpoint._run(graph, {'mic': (self, None)}, {'mic': mic}, 'desk', 1, live.set, None))
        try:
            async with asyncio.timeout(1):
                while mic.ready.is_set() and not live.is_set():
                    await asyncio.sleep(0)
                self.assertFalse(live.is_set())
                self.feed(mic, 30, data[1:])
                await asyncio.sleep(0)
                self.assertFalse(live.is_set())
                self.feed(mic, 150, data)  # stall: discard this and the blocked write
                self.feed(mic, 160, data)
                await asyncio.sleep(0)
                self.assertFalse(live.is_set())
                self.feed(mic, 180, data)
                await live.wait()
            await self.packet(180, data)  # even silence proves the input clock is running
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_mic_or_link_lost_before_priming_never_reports_live(self):
        for lost in ('mic', 'link'):
            mic = endpoint._Mic()
            reader = asyncio.StreamReader()
            live = asyncio.Event()
            task = asyncio.create_task(endpoint._run(endpoint._Graph(reader), {'mic': (self, None)},
                                                     {'mic': mic}, 'desk', 1, live.set, None))
            await asyncio.sleep(0)
            if lost == 'mic':
                mic.connection_lost(None)
            else:
                reader.feed_eof()
            with self.assertRaises((BrokenPipeError, asyncio.IncompleteReadError)):
                await asyncio.wait_for(task, 1)
            self.assertFalse(live.is_set())
            self.assertTrue(self.sent.empty())

    async def test_scheduler_gap_discards_stale_pipe_and_preserves_alignment(self):
        mic = endpoint._Mic()
        stale = b'x' * 1920
        fresh = bytes(range(240)) * 8
        self.feed(mic, 10, stale + stale[:17])
        # Link creation blocked the loop. A full pipe and a blocked pw-cat
        # write can both predate the stall. The split is inside a sample.
        self.feed(mic, 200, stale[17:] + stale[:101])
        self.feed(mic, 201, stale[101:] + stale + fresh[:33])
        await self.assert_quiet(mic)
        self.start(mic)
        self.feed(mic, 220, fresh[33:])
        await self.packet(220, fresh)

    async def test_expired_capture_not_sent_even_if_no_replacement(self):
        mic = endpoint._Mic()
        self.feed(mic, 20, b'x' * 1920)
        self.clock.monotonic_ns.return_value = 200_000_000
        await self.assert_quiet(mic)

    async def test_partial_read_does_not_restart_expiry_at_completion(self):
        mic = endpoint._Mic()
        self.feed(mic, 10, b'x')
        self.feed(mic, 50, b'x' * 1919)
        self.clock.monotonic_ns.return_value = 80_000_000
        await self.assert_quiet(mic)

    async def test_pipe_disconnect_cancels_blocked_send_without_flushing_partial(self):
        reader, writer = os.pipe()
        transport, mic = await self.loop.connect_read_pipe(endpoint._Mic, os.fdopen(reader, 'rb'))
        self.addCleanup(transport.close)
        self.resume.clear()
        task = self.start(mic)
        with os.fdopen(writer, 'wb', buffering=0) as pipe:
            pipe.write(b'a' * 1920)
            await self.packet(0, b'a' * 1920)
            pipe.write(b'b' * 1920 + b'c')
        with self.assertRaisesRegex(BrokenPipeError, 'Microphone'):
            await asyncio.wait_for(task, 1)
        self.assertTrue(self.sent.empty())


@unittest.skipUnless(all(shutil.which(t) for t in ('pipewire', 'pw-dump', 'pw-cat', 'pw-link', 'stdbuf', 'openssl')),
                     'requires private PipeWire and TLS utilities')
class EndpointIntegration(unittest.IsolatedAsyncioTestCase):
    # Reuse the real service, ephemeral HTTPS certificate and LocalAPI fixture,
    # not a second approximation of the TAILNET command parser.
    localapi = tailnet.TailnetTests.localapi
    asyncTearDown = tailnet.TailnetTests.asyncTearDown

    async def asyncSetUp(self):
        await tailnet.TailnetTests.asyncSetUp(self)
        self.enterContext(patch('socket.gethostbyname', return_value=tailnet.IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        self.client = Tailnet(tailnet.NAME, 'desk', port=self.port)
        # Transport tests loop the virtual devices directly, without meeting
        # applications. Exercise the legacy listener for this synthetic loop.
        self.enterContext(patch.object(self.service.media, 'serve_demand', side_effect=PermissionError))
        self.host = await self.enterAsyncContext(trial.graph('desk'))
        self.remote = await self.enterAsyncContext(trial.graph('synthetic'))

    async def launch(self, *, expected=None, ready=None, **roles):
        attempt = endpoint.join(self.client, self.remote, expected=expected, ready=ready, **roles)
        session = asyncio.create_task(asyncio.to_thread(asyncio.run, attempt))
        async with asyncio.timeout(5):
            while not session.done():
                links = await asyncio.to_thread(subprocess.check_output,
                                                ['pw-link', '-r', self.remote, '-l'], text=True, timeout=1)
                if all(node + ':' in links for node in roles.values()):
                    self.assertEqual(set(self.service.roles.snapshot()), {(role, None) for role in roles})
                    return session
                await asyncio.sleep(.01)
        session.result()
        self.fail('Endpoint exited before binding its roles')

    async def released(self):
        async with asyncio.timeout(2):
            while self.service.roles.snapshot():
                await asyncio.sleep(.01)

    async def test_linux_preview_tracks_split_grants_and_never_reserves_a_role(self):
        async def available(ip):
            reader, _ = await tailnet.TailnetTests.send(self, 'TAILNET MEDIA1 desk linux', ip)
            return await asyncio.wait_for(reader.read(), 1)

        async def join(ip, role):
            reader, control = await tailnet.TailnetTests.send(self, 'TAILNET MEDIA1 desk linux ' + role, ip)
            self.assertRegex(await asyncio.wait_for(reader.readline(), 2), rb'^GRANTED [1-9][0-9]*\n$')
            return control

        self.assertEqual(await asyncio.to_thread(self.client.media_roles), {'mic', 'speaker'})
        self.assertFalse(self.service.media.endpoint_pids())
        phone = await join(tailnet.PHONE, 'mic')
        self.assertEqual(await available(tailnet.PHONE), b'ROLES -\n')
        self.assertEqual(await asyncio.to_thread(self.client.media_roles), {'speaker'})
        stale, _ = await tailnet.TailnetTests.send(self, 'TAILNET MEDIA1 desk linux mic', tailnet.IP)
        self.assertEqual(await asyncio.wait_for(stale.read(), 1), b'DENIED\n')
        tablet = await join(tailnet.TABLET, 'speaker')
        self.assertFalse(await asyncio.to_thread(self.client.media_roles))
        phone.close()
        async with asyncio.timeout(1):
            while await available(tailnet.IP) == b'ROLES -\n':
                await asyncio.sleep(.01)
        self.assertEqual(await asyncio.to_thread(self.client.media_roles), {'mic'})
        self.assertEqual(await available(tailnet.TABLET), b'ROLES -\n')
        tablet.close()
        await self.released()
        self.assertEqual(await asyncio.to_thread(self.client.media_roles), {'mic', 'speaker'})

    @unittest.skipUnless(fleet_opus.available(), 'requires system libopus')
    async def test_opus_duplex_delivers_tones_at_reduced_wire_rate(self):
        received = {'mic': [], 'speaker': []}
        read_frame, speaker_packet = aux_channels.read_frame, endpoint._speaker_packet

        async def mic(reader, role, *, opus=False):
            stamp, packet = await read_frame(reader, role, opus=opus)
            if opus:
                received['mic'].append((stamp, len(packet) + 12))
            return stamp, packet

        def speaker(stream, opus):
            stamp, packet = speaker_packet(stream, opus)
            if opus:
                received['speaker'].append((stamp, len(packet) + 12))
            return stamp, packet

        with (patch.object(aux_channels, 'read_frame', mic), patch.object(endpoint, '_speaker_packet', speaker),
              FleetAudio('synthetic') as bridge):
            await trial.ready(bridge)
            session = await self.launch(mic=bridge.mic_node, speaker=bridge.speaker_node)
            # Run longer than the lease on silent input. Marker delivery must
            # still work on the original, continuously clocked lanes.
            for _ in range(42):
                await bridge.wait_for_graph()
                bridge.tick()
            await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.host, fleet_pipewire.link_option(),
                                    self.host + '.mic:capture_MONO', self.host + '.speaker:playback_MONO'],
                                    timeout=1, check=True)
            count, span, _ = await asyncio.wait_for(trial.markers(bridge, 50), 2)
            self.assertGreaterEqual(count, span * .8)
        with self.assertRaises((ConnectionError, EOFError)):
            await asyncio.wait_for(session, 2)
        await self.released()
        for role, frames in received.items():
            with self.subTest(role=role):
                self.assertGreaterEqual(len(frames), 80)
                seconds = (frames[-1][0] - frames[0][0]) / 1e6
                self.assertLess(sum(size for _, size in frames[1:]) / seconds, 96000 / 10)

    async def test_duplex_round_trip_then_replacement_never_receives_a_link(self):
        activations = []

        def ready():
            rows = json.loads(subprocess.check_output(['pw-dump', '-N', '-r', self.remote], timeout=1))
            activations.append([row['info']['state'] for row in rows if row['type'] == 'PipeWire:Interface:Link'])

        log = io.StringIO()
        with FleetAudio('synthetic') as bridge, redirect_stderr(log):
            await trial.ready(bridge)
            devices = await asyncio.to_thread(endpoint.inventory, self.remote)
            self.assertEqual(devices['camera'], [])
            expected = {}
            for role, name in [('mic', bridge.mic_node), ('speaker', bridge.speaker_node)]:
                item, = devices[role]
                self.assertEqual(item, dict(name=name, label=name, identity=item['identity']))
                expected[role] = item['identity']
            self.assertFalse(self.service.roles.snapshot())
            self.assertEqual(subprocess.check_output(['pw-link', '-r', self.remote, '-l'], timeout=1), b'')
            with patch.object(fleet_opus, 'available', return_value=False):
                session = await self.launch(expected=expected, ready=ready,
                                            mic=bridge.mic_node, speaker=bridge.speaker_node)
            await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.host, fleet_pipewire.link_option(),
                                    self.host + '.mic:capture_MONO', self.host + '.speaker:playback_MONO'],
                                    timeout=1, check=True)
            count, span, _ = await asyncio.wait_for(trial.markers(bridge, 15, exact=True), 2)
            self.assertGreaterEqual(count, span * .8)
            self.assertEqual(activations, [['active', 'active']])
            self.assertNotIn('Joined', log.getvalue())
            self.assertEqual(await asyncio.to_thread(endpoint.inventory, self.remote),
                             dict(mic=[], speaker=[], camera=[]))
        with FleetAudio('synthetic'):
            with self.assertRaises((ConnectionError, EOFError)):
                await asyncio.wait_for(session, 2)
            await self.released()
            self.assertEqual(await asyncio.to_thread(subprocess.check_output,
                             ['pw-link', '-r', self.remote, '-l'], timeout=1), b'')

    async def test_replaced_or_ambiguous_devices_never_request_permission(self):
        with FleetAudio('synthetic') as first:
            await trial.ready(first)
            previous = await asyncio.to_thread(endpoint.inventory, self.remote)
            stale = previous['mic'][0]['identity']
        with FleetAudio('synthetic') as second:
            await trial.ready(second)
            current = await asyncio.to_thread(endpoint.inventory, self.remote)
            mic, speaker = current['mic'][0], current['speaker'][0]
            self.assertEqual(mic['name'], first.mic_node)
            self.assertNotEqual(stale, mic['identity'])
            for expected in ({}, {'mic': stale}, {'mic': speaker['identity']},
                             {'mic': mic['identity'], 'speaker': speaker['identity']}):
                with self.subTest(expected=expected), self.assertRaises((ValueError, PermissionError)):
                    await endpoint.join(self.client, self.remote, mic=mic['name'], expected=expected)
            with FleetAudio('synthetic') as duplicate:
                await trial.ready(duplicate)
                self.assertEqual(await asyncio.to_thread(endpoint.inventory, self.remote),
                                 dict(mic=[], speaker=[], camera=[]))
                with self.assertRaises(ValueError):
                    await endpoint.join(self.client, self.remote, speaker=speaker['name'],
                                        expected={'speaker': speaker['identity']})
        self.assertFalse(any('whois' in path for path in self.requests))

    async def test_restart_invalidates_devices_at_the_same_address(self):
        async with trial.graph('restart') as remote:
            with FleetAudio('restart') as bridge:
                await trial.ready(bridge)
                old, = (await asyncio.to_thread(endpoint.inventory, remote))['speaker']
        async with trial.graph('restart') as remote:
            with FleetAudio('restart') as bridge:
                await trial.ready(bridge)
                new, = (await asyncio.to_thread(endpoint.inventory, remote))['speaker']
                self.assertEqual(new['name'], old['name'])
                self.assertNotEqual(new['identity'], old['identity'])
                with self.assertRaises(PermissionError):
                    await endpoint.join(self.client, remote, speaker=new['name'],
                                        expected={'speaker': old['identity']})
        self.assertFalse(any('whois' in path for path in self.requests))

    async def test_sleep_during_aux_reply_releases_grant_before_connecting_speaker(self):
        ready = threading.Event()
        reply = self.client._reply
        now = endpoint._now_us
        sleep_us = 0

        def delayed(peer, pattern):
            nonlocal sleep_us
            result = reply(peer, pattern)
            if result[0].startswith(b'AUX1 OK'):
                sleep_us = 60_000_000
            return result

        with FleetAudio('synthetic') as bridge:
            await trial.ready(bridge)
            options = await asyncio.to_thread(endpoint.inventory, self.remote)
            with patch.object(self.client, '_reply', delayed), patch.object(endpoint, '_now_us', lambda: now() + sleep_us):
                attempt = endpoint.join(self.client, self.remote, ready=ready.set,
                                        speaker=options['speaker'][0]['name'])
                with self.assertRaisesRegex(TimeoutError, 'interrupted by sleep'):
                    await asyncio.to_thread(asyncio.run, asyncio.wait_for(attempt, 5))
            self.assertFalse(ready.is_set())
            await self.released()
            self.assertEqual(await asyncio.to_thread(endpoint.inventory, self.remote), options)

    @unittest.skipUnless(shutil.which('pw-cli'), 'needs pw-cli to set PortConfig')
    async def test_managed_duplex_waits_for_the_managers_first_ports(self):
        # Model only the manager's registry marker and PortConfig writes on
        # our private graph. Never run hardware discovery in the test.
        initial = endpoint._Graph.initial

        async def managed(graph):
            await initial(graph)
            graph.apply([dict(id=9999, type='PipeWire:Interface:Client',
                              info={'props': {'wireplumber.daemon': True}})])

        async def configure(graph):
            directions = {'mic': 'Input', 'speaker': 'Output'}
            while directions:
                await graph.update()
                for name, key in endpoint._Nodes(graph).named.items():
                    role = name.rpartition('.')[2]
                    info = graph.objects[key][1]
                    if role not in directions or not info['props'].get('media.class', '').startswith('Stream/'):
                        continue
                    # A temporary DSP port would be destroyed by the write
                    # below, even if the resulting channel is also MONO.
                    self.assertEqual(info['params']['PortConfig'][0]['mode'], 'none')
                    config = ('{ direction: ' + directions.pop(role) + ', mode: dsp, monitor: true, '
                              'format: { mediaType: audio, mediaSubtype: raw, format: F32P, '
                              'channels: 1, position: [ MONO ] } }')
                    await asyncio.to_thread(subprocess.run, ['pw-cli', '-r', self.remote, 'set-param',
                                            str(key), 'PortConfig', config], timeout=1, check=True,
                                            stdout=subprocess.DEVNULL)

        async def join():
            task = asyncio.current_task()
            await endpoint.join(self.client, self.remote, ready=task.cancel,
                                mic=bridge.mic_node, speaker=bridge.speaker_node)

        with FleetAudio('synthetic') as bridge, ExitStack() as stack:
            await trial.ready(bridge)
            monitor = endpoint._child(stack, endpoint._environment(self.remote), ['pw-dump', '-m', '-N'])
            graph = endpoint._Graph(await endpoint._reader(stack, monitor.stdout, 16 << 20))
            await graph.initial()
            with patch.object(endpoint._Graph, 'initial', managed):
                session = asyncio.create_task(asyncio.to_thread(asyncio.run, join()))
                async with asyncio.timeout(5):
                    await configure(graph)
                    while not session.done():
                        bridge.tick()
                        await asyncio.sleep(.02)
                with self.assertRaises(asyncio.CancelledError):
                    await session
            await self.released()

    async def test_cancel_at_ready_releases_duplex_and_all_links(self):
        async def join_until_ready(devices):
            task = asyncio.current_task()
            await endpoint.join(self.client, self.remote, ready=task.cancel,
                                expected={role: item['identity'] for role, item in devices.items()},
                                **{role: item['name'] for role, item in devices.items()})

        with FleetAudio('synthetic') as bridge:
            await trial.ready(bridge)
            options = await asyncio.to_thread(endpoint.inventory, self.remote)
            devices = {role: options[role][0] for role in ('mic', 'speaker')}
            session = asyncio.create_task(asyncio.to_thread(asyncio.run, join_until_ready(devices)))
            async with asyncio.timeout(5):
                while not session.done():
                    bridge.tick()  # Feed synthetic silence so the mic can finish negotiation.
                    await asyncio.sleep(.02)
            with self.assertRaises(asyncio.CancelledError):
                await session
            await self.released()
            self.assertEqual(await asyncio.to_thread(endpoint.inventory, self.remote), options)

    async def guest_streams(self, streams, **settings):
        guest = 'cc382cb7-fa36-4824-a2e3-9e806ce00d21'
        windows = self.settings['windows'] | {'audio_uuid': guest}
        config = tailnet.Config(self.settings | {'windows': windows} | settings, self.root)
        service = tailnet.Service(config)
        self.addAsyncCleanup(service.close)
        server = await self.enterAsyncContext(await service.listen(0))
        self.port = server.sockets[0].getsockname()[1]
        client = Tailnet(tailnet.NAME, 'desk', 'windows', port=self.port)
        name = self.host + '.windows.' + guest
        ports = [name + ':output_MONO', self.host + '.speaker:playback_MONO']

        async def wire(option, *pair):
            await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.host, option, *pair],
                                    check=True, timeout=2)

        await endpoint._stream(streams, endpoint._environment(self.host), name, 'mic')
        playback = await endpoint._stream(streams, endpoint._environment(self.host), name, 'speaker')
        mic = [self.host + '.mic:capture_MONO', name + ':input_MONO']
        async with asyncio.timeout(2):
            while True:
                outputs = await asyncio.to_thread(subprocess.check_output, ['pw-link', '-r', self.host, '-o'])
                inputs = await asyncio.to_thread(subprocess.check_output, ['pw-link', '-r', self.host, '-i'])
                if ports[0].encode() in outputs and mic[1].encode() in inputs:
                    return service, client, wire, playback, mic, ports
                await asyncio.sleep(.01)

    async def windows_camera(self, width, height):
        pin, output = tailnet.loopback_camera(self)
        pin = pin | {'width': width, 'height': height}
        self.addAsyncCleanup(self.service.close)
        self.service = tailnet.Service(tailnet.Config(self.settings | {'camera': pin}, self.root))
        server = await self.enterAsyncContext(await self.service.listen(0))
        self.client = Tailnet(tailnet.NAME, 'desk', 'windows', port=server.sockets[0].getsockname()[1])
        return output

    @unittest.skipUnless(shutil.which('gst-launch-1.0') and shutil.which('ffmpeg'), 'requires video tools')
    async def test_windows_fixed_gray_sensor_is_centered_without_scaling(self):
        await self.windows_camera(1280, 720)
        self.service.media._hevc = False
        source = self.enterContext(subprocess.Popen([
            'gst-launch-1.0', '-q', 'videotestsrc', 'is-live=true', 'pattern=white', '!',
            'video/x-raw,format=GRAY8,width=340,height=340,framerate=30/1', '!',
            'pipewiresink', 'mode=provide', 'sync=false', 'async=false', 'use-bufferpool=false',
            'stream-properties=props,media.class=Video/Source,node.name=gray,node.virtual=true,node.autoconnect=false',
        ], env=endpoint._environment(self.remote)))
        self.addCleanup(source.terminate)
        async with asyncio.timeout(2):
            while not (choices := (await asyncio.to_thread(endpoint.inventory, self.remote))['camera']):
                self.assertIsNone(source.poll())
                await asyncio.sleep(.02)
        camera, = choices
        session = await self.launch(camera=camera['name'], expected={'camera': camera['identity']})
        try:
            # Decode the actual first access unit delivered to the Windows loopback fixture.
            decode = fleet_camera._Decoder.return_value.decode
            async with asyncio.timeout(3):
                while not decode.called:
                    if session.done():
                        session.result()
                    await asyncio.sleep(.02)
            frame = await asyncio.to_thread(subprocess.check_output, [
                'ffmpeg', '-v', 'error', '-xerror', '-f', 'h264', '-i', 'pipe:0',
                '-pix_fmt', 'yuv420p', '-f', 'rawvideo', 'pipe:1',
            ], input=decode.call_args_list[0].args[0], timeout=2)
            self.assertEqual(len(frame), 1280 * 720 * 3 // 2)
            for x, y in ((470, 190), (809, 529), (640, 360)):
                self.assertGreater(frame[1280 * y + x], 200)
            for x, y in ((469, 190), (470, 189), (810, 529), (809, 530), (0, 0)):
                self.assertAlmostEqual(frame[1280 * y + x], 16, delta=5)
        finally:
            source.terminate()
            with self.assertRaises((BrokenPipeError, EOFError)):
                await asyncio.wait_for(session, 2)
            await self.released()

    @unittest.skipUnless(shutil.which('gst-launch-1.0') and shutil.which('ffmpeg'), 'requires video tools')
    async def test_windows_endpoint_sends_selected_camera_without_audio(self):
        output = await self.windows_camera(640, 360)
        source = await asyncio.to_thread(fleet_pipewire.VideoSource, 'synthetic', 640, 360)
        self.addCleanup(source.close)
        camera, = (await asyncio.to_thread(endpoint.inventory, self.remote))['camera']
        session = await self.launch(camera=source.name, expected={'camera': camera['identity']})
        try:
            pixels = bytes([90]) * (640 * 360) + bytes([128]) * (640 * 180)
            async with asyncio.timeout(3):
                while not output.return_value.write.called:
                    if session.done():
                        session.result()
                    await asyncio.to_thread(source.write, pixels)
                    await asyncio.sleep(.034)
            output.return_value.write.assert_any_call(bytes(range(12)))
        finally:
            source.close()
            with self.assertRaises((BrokenPipeError, EOFError)):
                await asyncio.wait_for(session, 2)
            await self.released()
    async def test_windows_camera_and_audio_grant_requires_both_guest_links(self):
        pin, output = tailnet.loopback_camera(self)
        with ExitStack() as streams:
            service, client, wire, playback, mic, speaker = await self.guest_streams(streams, camera=pin)
            await wire(fleet_pipewire.link_option(), *speaker)
            os.write(playback, bytes(endpoint.PCM_BYTES))
            command = 'TAILNET MEDIA1 desk windows mic,speaker,camera'
            denied, _ = await tailnet.TailnetTests.send(self, command)
            self.assertEqual(await asyncio.wait_for(denied.read(), 2), b'DENIED\n')
            output.assert_not_called()
            await wire(fleet_pipewire.link_option(), *mic)
            self.assertEqual(await asyncio.to_thread(client.media_roles), {'mic', 'speaker', 'camera'})
            control, _ = await tailnet.TailnetTests.send(self, command)
            reply = await asyncio.wait_for(control.readline(), 2)
            self.assertRegex(reply, rb'^GRANTED [1-9][0-9]*\n$')
            lane, _ = await tailnet.TailnetTests.send(self, f'TAILNET AUX1 desk windows {int(reply.split()[1])} camera')
            self.assertEqual(await asyncio.wait_for(lane.readline(), 1), b'AUX1 OK\n')
            await wire('-d', *mic)
            self.assertEqual(await asyncio.wait_for(control.read(), 2), b'')
            self.assertEqual(await asyncio.wait_for(lane.read(), 2), b'')
            self.assertFalse(service.roles.snapshot())
            output.return_value.close.assert_called_once()

    async def test_guest_audio_requires_live_wiring_and_never_rejoins_a_replaced_link(self):
        async def request(ip, suffix=''):
            reader, _ = await tailnet.TailnetTests.send(self, 'TAILNET MEDIA1 desk windows' + suffix, ip)
            return await asyncio.wait_for(reader.readline(), 2), reader

        with ExitStack() as streams, FleetAudio('synthetic') as device:
            service, client, wire, playback, mic, ports = await self.guest_streams(streams)
            await trial.ready(device)
            self.assertFalse(await asyncio.to_thread(client.media_roles))
            await wire(fleet_pipewire.link_option(), *ports)
            # Clock both ends as in a running guest. A silent pw-cat with
            # nothing on stdin can leave negotiation pending indefinitely.
            os.write(playback, bytes(endpoint.PCM_BYTES))
            async with asyncio.timeout(2):
                while not await asyncio.to_thread(client.media_roles):
                    await asyncio.sleep(.01)
            self.assertEqual(await asyncio.to_thread(client.media_roles), {'speaker'})
            with self.assertRaises(PermissionError):
                await asyncio.to_thread(asyncio.run, endpoint.join(client, self.remote, mic=device.mic_node))
            ready = threading.Event()
            session = asyncio.create_task(asyncio.to_thread(asyncio.run, endpoint.join(
                client, self.remote, speaker=device.speaker_node, ready=ready.set)))
            try:
                async with asyncio.timeout(3):
                    while not ready.is_set():
                        if session.done():
                            session.result()
                            self.fail('Guest selection closed before joining')
                        device.tick()
                        try:
                            os.write(playback, bytes(endpoint.PCM_BYTES))
                        except BlockingIOError:
                            pass
                        await asyncio.sleep(.02)
                # A new guest mic is available to a second device but cannot
                # start a second media session on the active speaker's node.
                speaker = service.roles.selected('speaker', None)
                await wire(fleet_pipewire.link_option(), *mic)
                self.assertEqual((await request(tailnet.PHONE))[0], b'ROLES mic\n')
                self.assertFalse(await asyncio.to_thread(client.media_roles))
                self.assertEqual((await request(tailnet.IP, ' mic'))[0], b'DENIED\n')
                reply, phone = await request(tailnet.PHONE, ' mic')
                self.assertRegex(reply, rb'^GRANTED [1-9][0-9]*\n$')
                self.assertEqual((await request(tailnet.TABLET))[0], b'ROLES -\n')
                await wire('-d', *mic)
                self.assertEqual(await asyncio.wait_for(phone.read(), 2), b'')
                self.assertEqual((await request(tailnet.TABLET))[0], b'ROLES -\n')
                self.assertIs(service.roles.selected('speaker', None), speaker)
                self.assertFalse(session.done())
                await wire('-d', *ports)
                await wire(fleet_pipewire.link_option(), *ports)
                with self.assertRaises((ConnectionError, EOFError)):
                    await asyncio.wait_for(session, 2)
                self.assertFalse(service.roles.snapshot())
                self.assertEqual(await asyncio.to_thread(client.media_roles), {'speaker'})
                # A second route to the same sink cannot inherit this role.
                await wire(fleet_pipewire.link_option(), self.host + '.mic:capture_MONO', ports[1])
                self.assertFalse(await asyncio.to_thread(client.media_roles))
            finally:
                if not session.done():
                    await service.close()
                    await asyncio.gather(session, return_exceptions=True)

    async def test_individual_role_loss_and_control_revocation(self):
        with FleetAudio('synthetic') as bridge:
            await trial.ready(bridge)
            session = await self.launch(speaker=bridge.speaker_node)
            bridge._children[1].kill()
            with self.assertRaises((BrokenPipeError, EOFError)):
                await asyncio.wait_for(session, 2)
            await self.released()
            session = await self.launch(mic=bridge.mic_node)
            del self.nodes[tailnet.IP]
            with self.assertRaises((ConnectionError, EOFError)):
                await asyncio.wait_for(session, 2)
            await self.released()

    async def test_occupied_wrong_or_missing_source_denied_before_grant(self):
        with FleetAudio('synthetic') as bridge:
            await trial.ready(bridge)
            await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.remote, fleet_pipewire.link_option(),
                                    bridge.mic_node + ':capture_MONO', bridge.speaker_node + ':playback_MONO'],
                                    check=True, timeout=1)
            for name in ('missing', bridge.speaker_node, bridge.mic_node):
                with self.subTest(name=name), self.assertRaises((ValueError, PermissionError)):
                    await asyncio.to_thread(asyncio.run, endpoint.join(self.client, self.remote, mic=name))
            self.assertFalse(self.service.roles.snapshot())
            self.assertFalse(any('whois' in path for path in self.requests))

    @unittest.skipUnless(shutil.which('gst-launch-1.0') and shutil.which('ffmpeg'), 'requires video tools')
    async def test_camera_only_annex_b_reaches_decoder(self):
        # Substitute only the host's physical publication step: validate the
        # same Annex B grammar, then decode received pictures with ffmpeg.
        received, released = [], []
        case = self

        class Receiver:
            next_action_ns = None  # Collect compressed packets; no camera surface to expire.

            def __init__(self, workspace, *, authorize, **kwargs):
                self.authorize = authorize

            def prepare(self, *scope):
                case.assertTrue(self.authorize(*scope))

            def select(self, *scope, codec, skip_blur):
                case.assertTrue(self.authorize(*scope))
                case.assertEqual(codec, 'h264')
                case.assertFalse(skip_blur)
                self.scope = scope

            def push(self, *args, capture_ns):
                case.assertEqual(args[:-2], self.scope)
                case.assertTrue(self.authorize(*self.scope))
                packet = args[-1]
                if fleet_camera._restart(packet) or received:
                    received.append(packet)
                return True

            def disconnect(self, *scope):
                case.assertEqual(scope, self.scope)
                released.append(scope[-1])

        self.service.media._camera = dict(width=640, height=360, pipewire=True)
        source = await asyncio.to_thread(fleet_pipewire.VideoSource, 'synthetic', 640, 360)
        self.addCleanup(source.close)
        with patch.object(fleet_media, 'FleetCamera', Receiver):
            camera, = (await asyncio.to_thread(endpoint.inventory, self.remote))['camera']
            self.assertEqual(camera['name'], source.name)
            session = await self.launch(camera=source.name, expected={'camera': camera['identity']})
            pixels = bytes([90]) * (640 * 360) + bytes([128]) * (640 * 180)
            async with asyncio.timeout(3):
                while len(received) < 3:
                    if session.done():
                        session.result()
                    await asyncio.to_thread(source.write, pixels)
                    await asyncio.sleep(.034)
            # End with one distinct picture and no successor. A sender using
            # the next access-unit delimiter would hold this across a pause.
            await asyncio.sleep(.1)
            before = len(received)
            final = bytes([166]) * (640 * 360) + bytes([128]) * (640 * 180)
            await asyncio.to_thread(source.write, final)
            async with asyncio.timeout(.5):
                while len(received) == before:
                    if session.done():
                        session.result()
                    await asyncio.sleep(.01)
            route = self.service.media._owners['camera']
            source.close()
            with self.assertRaises((BrokenPipeError, EOFError)):
                await asyncio.wait_for(session, 2)
            await asyncio.wait_for(route.finished.wait(), 2)
            await self.released()
        self.assertEqual(released, ['camera'])
        decoded = await asyncio.to_thread(subprocess.check_output, ['ffmpeg', '-loglevel', 'error', '-f', 'h264',
                                          '-i', 'pipe:0', '-pix_fmt', 'yuv420p', '-f', 'rawvideo', 'pipe:1'],
                                          input=b''.join(received), timeout=2)
        self.assertEqual(len(decoded), 640 * 360 * 3 // 2 * len(received))
        frame_size = 640 * 360 * 3 // 2
        self.assertAlmostEqual(decoded[-2 * frame_size], 90, delta=2)
        self.assertAlmostEqual(decoded[-frame_size], 166, delta=2)

    async def test_camera_on_demand_stays_in_standby_then_streams_and_releases(self):
        received, stamps, negotiated = [], [], []
        demanded = [False]
        blanked = []

        class Receiver:
            def __init__(self, workspace, *, authorize, width, height, **_):
                self.authorize = authorize
                self.next_action_ns = None

            def check_installation(self, _):
                pass

            def prepare(self, *scope):
                self.scope = scope

            def select(self, *scope, codec, skip_blur):
                negotiated.append((codec, skip_blur))

            def push(self, *args, **_):
                if self.authorize(*self.scope):
                    stamps.append(args[-2])
                    received.append(args[-1])
                return True

            def blank(self, *scope):
                blanked.append(scope)

            def disconnect(self, *scope):
                pass

        self.service.media._camera = dict(
            path='/dev/video42', rdev=20736, width=640, height=360, trust_sender_blur=True,
            demand=True, demand_check=lambda: demanded[0])
        self.service.media._hevc = True
        codec = 'hevc' if endpoint._offer_hevc(endpoint._environment(self.remote)) else 'h264'
        source = await asyncio.to_thread(fleet_pipewire.VideoSource, 'synthetic', 640, 360)
        self.addCleanup(source.close)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        with patch.object(fleet_media, 'FleetCamera', Receiver):
            camera, = (await asyncio.to_thread(endpoint.inventory, self.remote))['camera']
            attempt = endpoint.join(
                self.client, self.remote, camera=source.name,
                expected={'camera': camera['identity']},
                ready=lambda: loop.call_soon_threadsafe(started.set))
            session = asyncio.create_task(asyncio.to_thread(asyncio.run, attempt))
            await asyncio.wait_for(started.wait(), 4)
            # DEMAND 0 owns no local camera stream.
            self.assertEqual(negotiated, [(codec, False)])
            await asyncio.sleep(0.4)
            def capture_streams():
                snap = json.loads(subprocess.check_output(
                    ['pw-dump', '-N'], env=endpoint._environment(self.remote), timeout=2))
                return [row for row in snap if row.get('type') == 'PipeWire:Interface:Node'
                        and (row.get('info', {}).get('props', {}).get('media.class') == 'Stream/Input/Video')]

            self.assertEqual(capture_streams(), [])
            self.assertEqual(received, [])

            pixels = bytes([110]) * (640 * 360) + bytes([128]) * (640 * 180)

            async def stream_until(count):
                demanded[0] = True
                async with asyncio.timeout(5):
                    while len(received) < count:
                        if session.done():
                            session.result()
                        await asyncio.to_thread(source.write, pixels)
                        await asyncio.sleep(.034)

            await stream_until(34)
            self.assertEqual(len(capture_streams()), 1)
            self.assertTrue(all(b > a for a, b in zip(stamps, stamps[1:])))
            rate = (len(stamps) - 1) * 1e9 / (stamps[-1] - stamps[0])
            self.assertTrue(12 <= rate <= 16, rate)
            self.assertEqual([i for i, unit in enumerate(received) if fleet_camera._restart(unit, codec)], [0])
            decoded = await asyncio.to_thread(subprocess.check_output,
                ['ffmpeg', '-v', 'error', '-xerror', '-f', codec, '-i', 'pipe:0', '-pix_fmt', 'yuv420p',
                 '-f', 'rawvideo', 'pipe:1'], input=b''.join(received), timeout=2)
            self.assertEqual(len(decoded), len(received) * 640 * 360 * 3 // 2)
            self.assertAlmostEqual(decoded[0], 110, delta=2)
            snap = json.loads(subprocess.check_output(['pw-dump', '-r', self.remote, '-N'], timeout=2))
            owner = capture_streams()[0]['info']['props']['client.id']
            pid, = [row['info']['props']['application.process.id'] for row in snap if row['id'] == owner]
            self.assertIn(b'fleet_camera_sender.py', Path(f'/proc/{pid}/cmdline').read_bytes())
            self.assertFalse(Path(f'/proc/{pid}/task/{pid}/children').read_text().strip())

            # Flip back to DEMAND 0: capture should tear down and host should blank!
            demanded[0] = False
            async with asyncio.timeout(2):
                while not blanked:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(0.4)
            self.assertEqual(capture_streams(), [])
            before = len(received)
            await stream_until(before + 2)
            self.assertTrue(fleet_camera._restart(received[before], codec))
            self.assertFalse(fleet_camera._restart(received[before + 1], codec))
            # End cleanly by revoking on the server side.
            self.service.media._stop(self.service.media._owners['camera'])
            with self.assertRaises((BrokenPipeError, EOFError)):
                await asyncio.wait_for(session, 3)
            await self.released()


class DesktopInventoryTests(unittest.TestCase):
    def _snapshot(self, *, wireplumber=True):
        rows = [
            dict(id=0, type='PipeWire:Interface:Core', info=dict(cookie=12345)),
            dict(id=40, type='PipeWire:Interface:Metadata',
                 props={'metadata.name': 'default'},
                 metadata=[
                     dict(key='default.audio.sink', value={'name': 'speakers'}),
                     dict(key='default.audio.source', value={'name': 'builtin_mic'}),
                 ]),
            dict(id=181, type='PipeWire:Interface:Device', info=dict(
                props={'device.name': 'alsa_card'},
                params={'EnumRoute': [
                    dict(name='[Out] Headphones', direction='Output', available='no', devices=[1]),
                    dict(name='[In] Headset', direction='Input', available='no', devices=[2]),
                ]},
            )),
            # Shared MacBook Speakers (already linked to another app 500)
            dict(id=197, type='PipeWire:Interface:Node', info=dict(
                state='running',
                props={'node.name': 'speakers', 'node.description': 'MacBook Speakers',
                       'media.class': 'Audio/Sink', 'object.serial': 101},
            )),
            dict(id=198, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 197, 'port.direction': 'in', 'audio.channel': 'FL', 'object.serial': 102})),
            dict(id=199, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 197, 'port.direction': 'in', 'audio.channel': 'FR', 'object.serial': 103})),
            # Unplugged Headphones
            dict(id=126, type='PipeWire:Interface:Node', info=dict(
                state='idle',
                props={'node.name': 'headphones', 'node.description': 'Headphones',
                       'media.class': 'Audio/Sink', 'device.id': 181, 'card.profile.device': 1, 'object.serial': 104},
            )),
            dict(id=127, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 126, 'port.direction': 'in', 'audio.channel': 'FL', 'object.serial': 105})),
            dict(id=128, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 126, 'port.direction': 'in', 'audio.channel': 'FR', 'object.serial': 106})),
            # Shared 3-channel Apple Silicon built-in mic array
            dict(id=210, type='PipeWire:Interface:Node', info=dict(
                state='running',
                props={'node.name': 'builtin_mic', 'node.description': 'Built-in Audio Multichannel',
                       'media.class': 'Audio/Source', 'object.serial': 107},
            )),
            dict(id=211, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 210, 'port.direction': 'out', 'audio.channel': 'AUX2', 'object.serial': 108})),
            dict(id=212, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 210, 'port.direction': 'out', 'audio.channel': 'AUX0', 'object.serial': 109})),
            dict(id=213, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 210, 'port.direction': 'out', 'audio.channel': 'AUX1', 'object.serial': 110})),
            # Unplugged Headset Microphone
            dict(id=207, type='PipeWire:Interface:Node', info=dict(
                state='suspended',
                props={'node.name': 'headset_mic', 'node.description': 'Headset Microphone',
                       'media.class': 'Audio/Source', 'device.id': 181, 'card.profile.device': 2, 'object.serial': 111},
            )),
            dict(id=208, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 207, 'port.direction': 'out', 'audio.channel': 'MONO', 'object.serial': 112})),
            # Another desktop app already linked to MacBook Speakers and Built-in Mic
            dict(id=500, type='PipeWire:Interface:Link', info=dict(
                state='active', **{'output-node-id': 900, 'output-port-id': 901,
                                   'input-node-id': 197, 'input-port-id': 198},
                props={'object.serial': 120})),
            dict(id=501, type='PipeWire:Interface:Link', info=dict(
                state='active', **{'output-node-id': 210, 'output-port-id': 212,
                                   'input-node-id': 902, 'input-port-id': 903},
                props={'object.serial': 121})),
        ]
        if wireplumber:
            rows.append(dict(id=33, type='PipeWire:Interface:Client',
                             info=dict(props={'wireplumber.daemon': True})))
        return rows

    def test_wireplumber_desktop_allows_shared_audio_multichannel_mic_and_orders_defaults(self):
        with patch('subprocess.check_output', return_value=json.dumps(self._snapshot(wireplumber=True)).encode()):
            choices = endpoint.inventory('pipewire-0')
        self.assertEqual([c['name'] for c in choices['speaker']], ['speakers', 'headphones'])
        self.assertEqual([c['label'] for c in choices['speaker']], ['MacBook Speakers', 'Headphones (unplugged)'])
        self.assertEqual([c['name'] for c in choices['mic']], ['builtin_mic', 'headset_mic'])
        self.assertEqual([c['label'] for c in choices['mic']],
                         ['Built-in Audio Multichannel', 'Headset Microphone (unplugged)'])

        # AUX0 (port 212, serial 109) must be picked deterministically on the 3-channel mic array.
        self.assertEqual(choices['mic'][0]['identity'], '12345:107:109')

        # On a private non-WirePlumber graph, occupied nodes remain strictly refused.
        priv = endpoint._Graph()
        priv.apply(self._snapshot(wireplumber=False))
        with self.assertRaises(PermissionError):
            endpoint._Nodes(priv).resolve('speakers', 'speaker')

        # Shared speaker tolerates existing app link 500, but our own pw-cat stream node stays exclusive!
        desk = endpoint._Graph()
        desk.apply(self._snapshot(wireplumber=True))
        desk.select(197, [198, 199], shared=True)
        desk.apply([
            dict(id=600, type='PipeWire:Interface:Node', info=dict(
                state='running', props={'node.name': 'fleet.x.speaker', 'media.class': 'Stream/Output/Audio',
                                        'object.serial': 200})),
            dict(id=601, type='PipeWire:Interface:Port', info=dict(
                props={'node.id': 600, 'port.direction': 'out', 'audio.channel': 'MONO', 'object.serial': 201})),
            dict(id=602, type='PipeWire:Interface:Link', info=dict(
                state='active', **{'output-node-id': 600, 'output-port-id': 601,
                                   'input-node-id': 197, 'input-port-id': 198},
                props={'object.serial': 202})),
            dict(id=603, type='PipeWire:Interface:Link', info=dict(
                state='active', **{'output-node-id': 600, 'output-port-id': 601,
                                   'input-node-id': 197, 'input-port-id': 199},
                props={'object.serial': 203})),
        ])
        desk.select(600, [601])
        desk.links.update({(601, 198), (601, 199)})
        self.assertTrue(desk.linked(starting=True))
        # Adding an unexpected link to OUR stream node 600 must still raise PermissionError!
        desk.apply([dict(id=604, type='PipeWire:Interface:Link', info=dict(
            state='active', **{'output-node-id': 600, 'output-port-id': 601,
                               'input-node-id': 126, 'input-port-id': 127},
            props={'object.serial': 204}))])
        with self.assertRaises(PermissionError):
            desk.linked()

    def _sensors(self):
        rows = [dict(id=0, type='PipeWire:Interface:Core', info=dict(cookie=42))]
        for node, path, fmt in [(10, '/dev/video3', 'GRAY8'), (20, '/dev/video1', 'NV12')]:
            rows.extend([
                dict(id=node, type='PipeWire:Interface:Node', info=dict(
                    props={'node.name': 'usb.brio', 'node.description': 'Logitech BRIO (V4L2)',
                           'media.class': 'Video/Source', 'api.v4l2.path': path, 'object.serial': node + 100},
                    params={'EnumFormat': [dict(format=fmt)]})),
                dict(id=node + 1, type='PipeWire:Interface:Port', info=dict(
                    props={'node.id': node, 'port.direction': 'out', 'object.serial': node + 101})),
            ])
        return rows

    def test_same_name_sensors_are_routed_by_pin_not_order_name_or_availability(self):
        rows = self._sensors()
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            cameras = endpoint.inventory('pipewire-0')['camera']
        self.assertEqual({c['identity'] for c in cameras}, {'42:110:111', '42:120:121'})
        color, = [c for c in cameras if 'Color' in c['label']]
        self.assertIn('/dev/video1', color['label'])
        gray, = [c for c in cameras if 'Grayscale' in c['label']]
        self.assertIn('/dev/video3', gray['label'])

        graph = endpoint._Graph()
        graph.apply(reversed(rows))
        nodes = endpoint._Nodes(graph)
        with self.assertRaises(ValueError):
            nodes.resolve('usb.brio', 'camera')
        for camera, target in ((color, (20, [21])), (gray, (10, [11]))):
            self.assertEqual(nodes.resolve(camera['name'], 'camera', expected=camera['identity']), target)

        rows.append(dict(id=30, type='PipeWire:Interface:Link',
                         info={'output-node-id': 20, 'input-node-id': 40}))
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            self.assertEqual(endpoint.inventory('pipewire-0')['camera'], [gray])
        graph.apply(rows[-1:])
        with self.assertRaises(PermissionError):
            endpoint._Nodes(graph).resolve(color['name'], 'camera', expected=color['identity'])
        with self.assertRaises(ValueError):
            endpoint._Nodes(graph).resolve('usb.brio', 'camera')

    def test_numbered_camera_nodes_with_same_description_keep_sensor_details(self):
        rows = self._sensors()
        rows[1]['info']['props']['node.name'] = 'usb.brio.2'
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            cameras = endpoint.inventory('pipewire-0')['camera']
        color, = [c for c in cameras if 'Color' in c['label']]
        self.assertEqual(color['label'], 'Logitech BRIO (V4L2) — Color · /dev/video1')
        gray, = [c for c in cameras if 'Grayscale' in c['label']]
        self.assertEqual(gray['label'], 'Logitech BRIO (V4L2) — Grayscale · /dev/video3')

        rows.append(dict(id=30, type='PipeWire:Interface:Link',
                         info={'output-node-id': 20, 'input-node-id': 40}))
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            self.assertEqual(endpoint.inventory('pipewire-0')['camera'], [gray])

    def test_camera_stable_id_survives_reconnect_and_distinguishes_sensors(self):
        rows = self._sensors()
        rows.append(dict(id=50, type='PipeWire:Interface:Device',
                         info=dict(props={'device.serial': '046d_Logitech_BRIO_F741520E'})))
        for idx in (1, 3):
            rows[idx]['info']['props']['device.id'] = 50
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            before = endpoint.inventory('pipewire-0')['camera']
        b_color, = [c for c in before if 'Color' in c['label']]
        b_gray, = [c for c in before if 'Grayscale' in c['label']]
        self.assertEqual(b_color['stable_id'], 'v4l2-serial:046d_Logitech_BRIO_F741520E:NV12')
        self.assertEqual(b_gray['stable_id'], 'v4l2-serial:046d_Logitech_BRIO_F741520E:GRAY8')

        # Simulate USB hub reconnect: new daemon cookie, new node/port serials, and renumbered node.name.
        rows[0]['info']['cookie'] = 99
        rows[1]['info']['props'].update({'object.serial': 510, 'node.name': 'usb.brio.3'})
        rows[2]['info']['props']['object.serial'] = 511
        rows[3]['info']['props']['object.serial'] = 520
        rows[4]['info']['props']['object.serial'] = 521
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            after = endpoint.inventory('pipewire-0')['camera']
        a_color, = [c for c in after if 'Color' in c['label']]
        a_gray, = [c for c in after if 'Grayscale' in c['label']]
        self.assertNotEqual(a_color['identity'], b_color['identity'])
        self.assertEqual(a_color['stable_id'], b_color['stable_id'])
        self.assertEqual(a_gray['stable_id'], b_gray['stable_id'])

    def test_unplugged_camera_is_omitted_and_previous_selection_refused_at_start(self):
        rows = self._sensors()
        rows[1]['info']['props'].update({'device.id': 50, 'card.profile.device': 3})
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            choices = endpoint.inventory('private')['camera']
        gray, = [c for c in choices if c['identity'] == '42:110:111']
        rows.append(dict(id=50, type='PipeWire:Interface:Device', info=dict(
            params={'EnumRoute': [dict(direction='Input', available='no', devices=[3])]})))
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            graph, inventory = endpoint._inventory('private')
        self.assertEqual([c['identity'] for c in inventory['camera']], ['42:120:121'])
        with self.assertRaises(PermissionError):
            endpoint._Nodes(graph).resolve(gray['name'], 'camera', expected=gray['identity'])

    def test_camera_requests_matching_raw_mode_instead_of_first_advertised_size(self):
        rows = self._sensors()
        fmt = CameraFormat(width=1280, height=720)

        def options(*formats):
            rows[3]['info']['params']['EnumFormat'] = formats
            graph = endpoint._Graph()
            graph.apply(rows)
            return endpoint._camera_options(graph, 20, fmt, target='windows', pinned=True)

        def raw(w, h):
            return dict(mediaSubtype='raw', format='YUY2', size=dict(width=w, height=h))

        first = raw(640, 480)
        larger = raw(1920, 1080)
        exact = raw(1280, 720)
        compressed = dict(mediaSubtype='mjpg', size=exact['size'])
        self.assertEqual(options(first, larger, exact, compressed), ('--native', 1280, 720))
        self.assertEqual(options(first, compressed, raw(3840, 2160), larger), ('--native', 1920, 1080))
        self.assertEqual(options(first, compressed, exact | {'format': 'GRAY8'}), ())
        self.assertEqual(options(dict(format='NV12')), ())

    def test_padding_requires_pinned_windows_camera_with_one_fixed_gray_mode(self):
        rows = self._sensors()
        mode = dict(format='GRAY8', size=dict(width=340, height=340))
        fmt = CameraFormat(width=1280, height=720)

        def padding(formats, *, target='windows', pinned=True):
            rows[1]['info']['params']['EnumFormat'] = formats
            graph = endpoint._Graph()
            graph.apply(rows)
            return endpoint._camera_options(graph, 10, fmt, target=target, pinned=pinned)

        self.assertEqual(padding([mode]), (340, 340))
        self.assertEqual(padding([dict(format='GRAY8')]), ())  # unknown size: ordinary ingress checks only
        for formats in ([mode | {'format': 'NV12'}], [mode, dict(format='NV12')], [mode, {}],
                        [mode, dict(format='GRAY8')], [mode, mode | {'size': dict(width=320, height=320)}],
                        [mode | {'size': dict(width=340, height=800)}]):
            with self.subTest(formats=formats), self.assertRaisesRegex(ValueError, 'Camera resolution unsupported'):
                padding(formats)
        with self.assertRaises(ValueError):
            padding([mode], target='linux')
        with self.assertRaises(ValueError):
            padding([mode], pinned=False)

    def test_same_name_camera_pin_rejects_missing_sensor_and_reused_ids(self):
        rows = self._sensors()
        with patch('subprocess.check_output', return_value=json.dumps(rows)):
            color, = [c for c in endpoint.inventory('private')['camera'] if '/dev/video1' in c['label']]
        for change in ('missing', 'node', 'port', 'daemon'):
            with self.subTest(change=change):
                replaced = self._sensors()
                if change == 'missing':
                    del replaced[3:]
                elif change == 'daemon':
                    replaced[0]['info']['cookie'] += 1
                else:
                    replaced[3 if change == 'node' else 4]['info']['props']['object.serial'] += 100
                graph = endpoint._Graph()
                graph.apply(replaced)
                with self.assertRaises(PermissionError):
                    endpoint._Nodes(graph).resolve(color['name'], 'camera', expected=color['identity'])

    def test_camera_native_resolution_enforcement_allows_downscale_refuses_upscale_or_stretch(self):
        import fleet_camera_sender as sender
        import fleet_media_control as control

        # Exact match and larger same-aspect downscales are allowed.
        self.assertTrue(endpoint.supports_camera_mode([(1280, 720)], 1280, 720))
        self.assertTrue(endpoint.supports_camera_mode([(1920, 1080)], 1280, 720))
        self.assertTrue(endpoint.supports_camera_mode([(1280, 720)], 640, 360))
        # Upscaling smaller modes or stretching mismatched aspect ratios is refused.
        self.assertFalse(endpoint.supports_camera_mode([(640, 360)], 1280, 720))
        self.assertFalse(endpoint.supports_camera_mode([(640, 480)], 1280, 720))
        self.assertFalse(endpoint.supports_camera_mode([(640, 480)], 640, 360))
        self.assertFalse(endpoint.supports_camera_mode([(1920, 1440)], 1280, 720))

        # Mediaferry control maps unsupported resolution to a clear camera_mode error.
        self.assertEqual(
            control._failure(ValueError('Camera resolution unsupported for host 1280x720')),
            b'camera_mode',
        )

        # Remote-friendly codec-aware bitrate bounds and backpressure adaptation.
        hevc_720 = sender.bitrate(1280, 720, 15, 'hevc')
        h264_720 = sender.bitrate(1280, 720, 15, 'h264')
        self.assertEqual(hevc_720, 1_500_000)
        self.assertEqual(h264_720, 1_500_000)
        step1 = sender.adapt_bitrate(hevc_720, hevc_720, congested=True)
        step2 = sender.adapt_bitrate(step1, hevc_720, congested=True)
        step3 = sender.adapt_bitrate(step2, hevc_720, congested=True)
        self.assertLess(step1, hevc_720)
        self.assertGreaterEqual(step3, 450_000)
        self.assertGreater(sender.adapt_bitrate(step3, hevc_720, congested=False), step3)


if __name__ == '__main__':
    unittest.main()
