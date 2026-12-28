"""Real workspace leases, AUX framing and audio pipes. No devices or network."""
import asyncio
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import statistics
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
import venv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import aux_channels
import fleet_opus
from fleet_audio import FleetAudio, Frame, Grant, FRAME_BYTES, MAX_AGE_MS, SILENCE
from fleet_media import FleetMedia, _Recording
import fleet_pipewire
from fleet_roles import WorkspaceRoles


PHONE, TABLET, CAM = ('a' * 16, 'b' * 16, 'c' * 16)
TOKEN = 'd' * 64
UP, DOWN = b'u' * FRAME_BYTES, b'd' * FRAME_BYTES
PIN = dict(path='/dev/video42', rdev=os.makedev(81, 42), width=4, height=2)
KEYFRAME = b'\0\0\1\x67\x42\0\0\1\x68\x80\0\0\1\x65\x80'
TEST_BLURCAM = os.environ.get('SCREENFERRY_TEST_BLURCAM')


class Wire:
    def __init__(self):
        self.rx = asyncio.StreamReader()
        self.tx = asyncio.StreamReader()
        self.transport = self

    def get_extra_info(self, name):
        # TLS handshake and pinning are the outer listener's responsibility.
        return self if name == 'ssl_object' else None

    def abort(self):
        self.tx.feed_eof()

    def is_closing(self):
        return self.tx.at_eof()

    def write(self, data):
        self.tx.feed_data(data)

    async def drain(self):
        pass

    def send(self, timestamp, data):
        self.rx.feed_data(struct.pack('!QI', timestamp, len(data)) + data)

    async def hear(self):
        return await asyncio.wait_for(aux_channels.read_frame(self.tx, 'speaker'), 1)


class MediaHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pairs = {d: (d, TOKEN) for d in (PHONE, TABLET, CAM)}
        self.roles = WorkspaceRoles('desk')
        self.tasks = []
        self.allowed = True

    async def asyncTearDown(self):
        await asyncio.wait_for(self.media.close(), 1)
        await asyncio.wait_for(asyncio.gather(*self.tasks), 1)

    async def join(self, device, *roles, denied=False):
        wire = Wire()
        wire.task = asyncio.create_task(self.media.session(wire.rx, wire, device, frozenset(roles),
                                                           lambda: self.allowed))
        self.tasks.append(wire.task)
        reply = await asyncio.wait_for(wire.tx.readline(), 4 if 'camera' in roles else 1)
        if denied:
            self.assertEqual(reply, b'DENIED\n')
            await asyncio.wait_for(wire.task, 1)
        else:
            current = self.roles.snapshot()
            wire.session = current[roles[0], None].session
            self.assertEqual(reply, f'GRANTED {wire.session.generation}\n'.encode())
            for role in roles:
                self.assertIs(current[role, None].session, wire.session)
        return wire

    async def aux(self, wire, role, *, denied=False, verified=False, opus=False):
        lane = Wire()
        device = wire.session.device_id
        if verified:
            binding = aux_channels.Binding('desk', device, wire.session.generation, role)
            serve = self.media.serve_verified(lane.rx, lane, binding)
        else:
            line = f'AUX1 {device} {TOKEN} desk {device} {wire.session.generation} {role}\n'
            serve = self.media.serve(line.encode(), lane.rx, lane)
        lane.task = asyncio.create_task(serve)
        self.tasks.append(lane.task)
        reply = await asyncio.wait_for(lane.tx.readline(), 1)
        expected = b'AUX1 OK opus\n' if opus else b'AUX1 OK\n'
        self.assertEqual(reply, b'' if denied else expected)
        return lane


class ApprovalTests(unittest.TestCase):
    def test_late_approval_preserves_opening_speech_but_not_queued_samples(self):
        adapter, audio = Mock(), Mock()
        recording = _Recording(adapter)
        owners = {'mic': Mock(), 'speaker': Mock()}
        adapter.open.return_value = None
        recording.offer(owners, audio, 1000, UP, DOWN)
        sink = adapter.open.return_value = Mock()
        with patch('fleet_media.time.monotonic_ns', return_value=1_020_000_000):
            recording.offer(owners, audio, 1020, UP, DOWN)
        recording.offer(owners, audio, 1020 + MAX_AGE_MS, UP, DOWN)
        sink.write.assert_not_called()
        first = 1040 + MAX_AGE_MS
        recording.offer(owners, audio, first, b'a' * FRAME_BYTES, b'b' * FRAME_BYTES)
        self.assertEqual([c.args for c in sink.write.call_args_list],
                         [('mic', first * 1_000_000, b'a' * FRAME_BYTES),
                          ('speaker', first * 1_000_000, b'b' * FRAME_BYTES)])

    def test_pending_preview_retires_before_replacement_and_failures_back_off(self):
        adapter, audio = Mock(), Mock()
        recording = _Recording(adapter)
        owners = {'mic': Mock(), 'speaker': Mock()}
        adapter.open.return_value = None
        recording.offer(owners, audio, 0, UP, DOWN)
        recording.retire()
        adapter.retire.assert_called_once_with(owners['mic'].session, owners['speaker'].session)
        owners['mic'] = Mock()
        adapter.open.side_effect = OSError('unavailable')
        recording.offer(owners, audio, 20, UP, DOWN)
        recording.offer(owners, audio, 40, UP, DOWN)
        self.assertEqual(adapter.open.call_count, 2)
        self.assertIs(adapter.open.call_args.args[0], owners['mic'].session)
        adapter.open.side_effect = None
        recording.offer(owners, audio, 1020, UP, DOWN)
        self.assertEqual(adapter.open.call_count, 3)


class CameraPreviewTests(unittest.TestCase):
    def test_only_the_isolated_workers_h264_decoder_enables_camera(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        venv.create(root, symlinks=True, with_pip=False)
        package = next(root.glob('lib/python*/site-packages')) / 'av.py'
        camera = dict(pipewire=True, width=640, height=360, blurcam='/offline/blurcam-nv12.py')
        self.enterContext(patch('fleet_camera.sys', executable=str(root / 'bin/python')))
        self.enterContext(patch.dict(sys.modules, av=Mock()))  # listener-only installation
        self.enterContext(patch('fleet_blurcam.BlurCam.check_installation'))
        self.enterContext(patch('fleet_pipewire.listening', return_value=True))
        self.enterContext(patch('fleet_media.shutil.which', return_value='/usr/bin/tool'))
        self.enterContext(patch.dict(os.environ, SCREENFERRY_FLEET_MIC_PROCESSING='off'))
        installed = 'from unittest.mock import Mock\nCodecContext = Mock()\nPacket = Mock()\n'
        for name, source in (
                ('missing', None),
                ('broken shared library', 'raise ImportError("libavcodec unavailable")'),
                ('no H264 decoder', installed + 'CodecContext.create.return_value.open.side_effect = ValueError'),
                ('ready', installed)):
            with self.subTest(name=name):
                if source is not None:
                    package.write_text(source)
                roles = WorkspaceRoles('desk')
                media = FleetMedia(roles, None, camera=camera)
                with patch('subprocess.Popen', side_effect=AssertionError('preview launched a worker')):
                    expected = ['mic', 'speaker', 'camera'] if name == 'ready' else ['mic', 'speaker']
                    self.assertEqual(media.linux_roles('desk', PHONE), expected)
                    self.assertEqual(roles.snapshot(), {})


class MediaTests(MediaHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.adapter = Mock()
        self.adapter.open.return_value = None
        with patch('fleet_camera.FleetCamera.decoder_available', return_value=True):
            self.media = FleetMedia(self.roles, self.pairs.get, camera=PIN, recording=self.adapter)
        self.enterContext(patch('fleet_audio.supports', return_value=False))
        self.spawned = self.enterContext(patch('fleet_audio.subprocess.Popen', side_effect=self.spawn))
        self.graph_running = True

    def spawn(self, args, *, stdin, stdout, **kwargs):
        child = Mock()
        child.poll.return_value = None
        if '--playback' in args:
            self.mic = os.dup(stdin)
            self.addCleanup(os.close, self.mic)
            os.set_blocking(self.mic, False)
            self.mic_child = child
        else:
            reader, self.speaker = os.pipe()
            if self.graph_running:
                os.write(self.speaker, SILENCE)  # first unlinked dummy-driver quantum
            self.addCleanup(os.close, self.speaker)
            child.stdout = os.fdopen(reader, 'rb', buffering=0)
        return child

    async def prime(self, speaker):
        os.write(self.speaker, SILENCE * 2)
        self.assertEqual((await speaker.hear())[1], SILENCE)

    async def test_jitter_on_tick_boundary_does_not_drop_every_other_mic_frame(self):
        now = 0
        heard = []
        release = 1
        mic = Grant('desk', PHONE, 1, 'mic')

        def arrive(at):
            nonlocal now, release
            now = at
            # A 20 ms producer whose edge alternates 1 ms late and 1 ms early.
            while (stamp := 20 * release + (1 if release % 2 else -1)) <= now:
                audio.submit(Frame(mic, stamp, bytes([release]) * FRAME_BYTES))
                release += 1

        async def advance(seconds):
            arrive(now + seconds * 1000)

        edges = iter(range(0, 241, 20))

        async def graph_edge():
            edge = next(edges, None)
            if edge != 0:
                heard.append(os.read(self.mic, FRAME_BYTES)[0])
            if edge is None:
                raise StopAsyncIteration
            if edge:
                os.write(self.speaker, SILENCE)
            arrive(edge)

        with patch('fleet_media.time') as clock, patch('fleet_media.asyncio') as driver, \
                patch('fleet_audio._now', side_effect=lambda: int(now)), FleetAudio('desk') as audio:
            clock.monotonic.side_effect = lambda: now / 1000
            clock.monotonic_ns.side_effect = lambda: int(now * 1_000_000)
            driver.sleep = advance
            self.media._audio = audio
            audio.grant(mic)
            audio.submit(Frame(mic, 0, UP))
            with patch.object(audio, 'wait_for_graph', graph_edge), self.assertRaises(StopAsyncIteration):
                await self.media._pump()
        self.assertEqual(heard[1:], list(range(1, 13)))

    async def test_mic_revoked_during_clock_edge_wait_cannot_reach_the_call(self):
        route = self.media._select(PHONE, frozenset({'mic'}), lambda: self.allowed)
        with patch('fleet_media.asyncio') as driver, FleetAudio('desk') as audio:
            self.media._audio = audio
            mic = self.media._audio_grant(route, 'mic')

            async def advance(seconds):
                self.assertTrue(audio.submit(Frame(mic, time.monotonic_ns() // 1_000_000, UP)))
                self.allowed = False

            driver.sleep = advance
            try:
                with patch.object(audio, 'wait_for_graph', side_effect=[None, StopAsyncIteration]), \
                        self.assertRaises(StopAsyncIteration):
                    await self.media._pump()
                self.assertEqual(os.read(self.mic, FRAME_BYTES), SILENCE)
                self.assertFalse(self.roles.snapshot())
            finally:
                self.media._routes.clear()

    async def test_unavailable_voice_boost_denies_mic_but_keeps_independent_speaker(self):
        with patch.dict(os.environ, SCREENFERRY_FLEET_MIC_PROCESSING='voice-boost'), \
                patch.dict(sys.modules, {'call_memory.live.fleet_voice': None}), \
                self.assertLogs(level='WARNING'):
            await self.join(PHONE, 'mic', denied=True)
        self.assertFalse(self.media.available(PHONE, 'mic'))
        tablet = await self.join(TABLET, 'speaker')
        speaker = await self.aux(tablet, 'speaker')
        # AUX1 OK precedes the grant, which purges any pre-selection bytes.
        self.assertEqual((await speaker.hear())[1], SILENCE)
        await self.prime(speaker)
        os.write(self.speaker, UP)
        self.assertEqual((await speaker.hear())[1], UP)
        await self.join(PHONE, 'mic', denied=True)
        os.write(self.speaker, DOWN)
        self.assertEqual((await speaker.hear())[1], DOWN)
        self.assertNotIn(('mic', None), self.roles.snapshot())

    async def test_enrolled_opus_offer_without_library_stays_byte_exact(self):
        phone = await self.join(PHONE, 'mic', 'speaker')
        with patch.object(fleet_opus, 'available', return_value=False):
            mic = await self.aux(phone, 'mic opus')
            speaker = await self.aux(phone, 'speaker opus')
        await self.prime(speaker)
        for n in range(1, 5):
            mic.send(n * 20000, UP)
            os.write(self.speaker, DOWN)
            _, payload = await speaker.hear()
            if payload != SILENCE:
                break
        self.assertEqual(payload, DOWN)
        self.assertEqual(os.read(self.mic, 8192)[-FRAME_BYTES:], UP)

    @unittest.skipUnless(fleet_opus.available(), 'requires system libopus')
    async def test_bad_enrolled_opus_packets_revoke_before_consumption(self):
        for size, data in [(0, b''), (4001, b''), (1, b'\xff'), (3, b'\xf0\xff\xfe')]:
            with self.subTest(size=size):
                phone = await self.join(PHONE, 'mic')
                lane = await self.aux(phone, 'mic opus', opus=True)
                # Invalid lengths must fail on the header alone.
                lane.rx.feed_data(struct.pack('!QI', 1, size) + data)
                await asyncio.wait_for(asyncio.gather(lane.task, phone.task), .5)
                self.assertEqual(await lane.tx.read(), b'')
                self.assertFalse(self.roles.snapshot())

    async def test_duplex_before_displays_same_device_churn_and_rejoin(self):
        phone = await self.join(PHONE, 'mic', 'speaker')
        mic = await self.aux(phone, 'mic')
        speaker = await self.aux(phone, 'speaker')
        await self.aux(phone, 'camera', denied=True)
        await self.join(TABLET, 'speaker', denied=True)
        await self.prime(speaker)
        timestamp, pcm = await speaker.hear()
        self.assertEqual(pcm, SILENCE)
        for i, device in enumerate((TABLET, PHONE, TABLET)):
            display = self.roles.connect(device, str(i), allowed_roles={'display'}, channel='display')
            self.roles.select(display, 'display', output='ext-' + device)
            mic.send(500000 + i * 20000, UP)
            os.write(self.speaker, DOWN)
            stamp, pcm = await speaker.hear()
            self.assertGreater(stamp, timestamp)
            timestamp = stamp
            self.assertEqual(pcm, DOWN)
            self.assertEqual(os.read(self.mic, 8192)[-FRAME_BYTES:], UP)
            self.assertTrue(self.roles.disconnect(display))
        self.assertEqual(self.spawned.call_count, 2)
        mic.rx.feed_eof()
        await asyncio.wait_for(asyncio.gather(mic.task, speaker.task, phone.task), 1)
        self.assertEqual(self.roles.snapshot(), {})
        new = await self.join(PHONE, 'mic')
        await self.aux(phone, 'mic', denied=True)
        await self.aux(new, 'mic')
        self.assertGreater(new.session.generation, phone.session.generation)
        new.rx.feed_eof()
        await asyncio.wait_for(new.task, 1)
        self.assertEqual(self.roles.snapshot(), {})

    async def test_split_devices_revoke_closes_consent_but_not_other_lane(self):
        sink = self.adapter.open.return_value = Mock()
        phone = await self.join(PHONE, 'mic')
        mic = await self.aux(phone, 'mic')
        mic.send(1, UP)
        tablet = await self.join(TABLET, 'speaker')
        speaker = await self.aux(tablet, 'speaker')
        # Keep the pre-consent pipe and mic samples out of the sink.
        os.write(self.speaker, b'x' * FRAME_BYTES * 2)
        await speaker.hear()
        args = self.adapter.open.call_args.args
        self.assertEqual(args[:2], (phone.session, tablet.session))
        self.assertEqual(args[2].removesuffix('.mic'), args[3].removesuffix('.speaker'))
        sink.write.assert_not_called()
        for i in range(1, 12):
            mic.send(1 + i * 20000, UP)
            os.write(self.speaker, DOWN)
            await speaker.hear()
            if sink.write.called:
                break
        writes = [c.args for c in sink.write.call_args_list]
        self.assertEqual([(role, pcm) for role, _, pcm in writes], [('mic', UP), ('speaker', DOWN)])
        self.assertEqual(writes[0][1], writes[1][1])
        self.roles.revoke(phone.session, 'mic')
        # Revocation runs on the next graph edge. Supply it as a real sink
        # would: waiting for the stalled-graph watchdog here nearly exhausts
        # the independent speaker's 60 ms freshness budget before the test
        # supplies its next quantum.
        os.write(self.speaker, SILENCE)
        await asyncio.wait_for(asyncio.gather(mic.task, phone.task), 1)
        sink.close.assert_called_once()
        self.adapter.retire.assert_not_called()
        # The independent speaker continues sending silence during revocation.
        os.write(self.speaker, DOWN)
        async with asyncio.timeout(1):
            while (speaker_pcm := (await speaker.hear())[1]) == SILENCE:
                pass
        self.assertEqual(speaker_pcm, DOWN)
        self.assertEqual(os.read(self.mic, 8192), SILENCE)
        self.assertEqual(sink.write.call_count, 2)
        self.assertEqual(set(self.roles.snapshot()), {('speaker', None)})

    async def test_recording_withdrawal_stops_both_taps_not_the_call(self):
        sink = self.adapter.open.return_value = Mock()
        sink.write.return_value = False
        phone = await self.join(PHONE, 'speaker', 'mic')
        speaker = await self.aux(phone, 'speaker')
        mic = await self.aux(phone, 'mic')
        await self.prime(speaker)
        for i in range(10):
            mic.send(20000 * i, UP)
            os.write(self.speaker, DOWN)
            self.assertEqual((await speaker.hear())[1], DOWN)
        sink.close.assert_called_once()
        sink.write.assert_called_once()
        self.assertEqual(sink.write.call_args.args[0], 'mic')
        self.assertEqual(set(self.roles.snapshot()), {('mic', None), ('speaker', None)})

    async def test_control_loss_token_rotation_policy_withdrawal_and_child_failure(self):
        for failure in ('control', 'rotation', 'policy', 'child'):
            with self.subTest(failure=failure):
                self.allowed = True
                self.pairs[PHONE] = PHONE, TOKEN
                phone = await self.join(PHONE, 'speaker')
                speaker = await self.aux(phone, 'speaker')
                await speaker.hear()
                if failure == 'control':
                    phone.rx.feed_eof()
                elif failure == 'rotation':
                    self.pairs[PHONE] = PHONE, 'e' * 64
                elif failure == 'policy':
                    self.allowed = False
                else:
                    self.mic_child.poll.return_value = 1
                await asyncio.wait_for(asyncio.gather(phone.task, speaker.task), 1)
                self.assertEqual(self.roles.snapshot(), {})
        self.adapter.open.assert_not_called()

    async def test_startup_and_stalled_mic_do_not_hold_speaker_open(self):
        with patch('fleet_media.STARTUP', 0.1):
            phone = await self.join(PHONE, 'mic', 'speaker')
            speaker = await self.aux(phone, 'speaker')
            await asyncio.wait_for(asyncio.gather(speaker.task, phone.task), 1)
        os.write(self.speaker, SILENCE)
        with patch('fleet_media.LEASE_MS', 100):
            phone = await self.join(PHONE, 'mic', 'speaker')
            speaker = await self.aux(phone, 'speaker')
            mic = await self.aux(phone, 'mic')
            mic.send(90000, UP)
            # The sink stays healthy; only incoming mic traffic stops.
            for _ in range(3):
                os.write(self.speaker, SILENCE)
                await speaker.hear()
            await asyncio.wait_for(asyncio.gather(mic.task, speaker.task, phone.task), 1)
            self.assertEqual(self.roles.snapshot(), {})
            self.adapter.retire.assert_called_once_with(phone.session, phone.session)

    async def test_silent_graph_is_not_ready_even_if_children_are_running(self):
        self.graph_running = False
        with patch('fleet_media.STARTUP', 0.1):
            await self.join(PHONE, 'speaker', denied=True)
        self.assertFalse(self.roles.snapshot())

    async def test_denied_startup_rolls_back_exact_lease_set(self):
        await self.join(PHONE, 'display', denied=True)
        await self.join(PHONE, denied=True)
        self.allowed = False
        await self.join(PHONE, 'speaker', denied=True)
        self.allowed = True
        self.spawned.side_effect = FileNotFoundError('pw-cat')
        await self.join(PHONE, 'speaker', 'mic', denied=True)
        self.assertEqual(self.roles.snapshot(), {})
        with patch('fleet_camera._Decoder', side_effect=TimeoutError):
            await self.join(CAM, 'camera', denied=True)
        self.assertEqual(self.roles.snapshot(), {})

    async def test_private_camera_requires_processing_and_excludes_device_pins(self):
        dims = dict(width=640, height=360, pipewire=True)
        for invalid in (dims, dict(dims, blurcam=False),
                        dict(dims, path='/dev/video42', blurcam='/pinned/blurcam-nv12.py'),
                        dict(PIN, pipewire='true', blurcam='/pinned/blurcam-nv12.py')):
            self.media._camera = invalid
            await self.join(CAM, 'camera', denied=True)
            self.assertEqual(self.roles.snapshot(), {})
        self.spawned.assert_not_called()

    async def test_camera_options_fail_closed_and_select_one_blur_pass(self):
        for trust, options, hevc, accepted, skip in (
                (True, 'hevc blurred', True, ' hevc blurred', True),
                (True, 'blurred hevc', False, ' blurred', True),
                (True, 'hevc', True, ' hevc', False),
                (False, 'hevc blurred', False, '', False),
                ('true', 'blurred', False, '', False),
                (True, '', True, '', False)):
            with (self.subTest(trust=trust, options=options, hevc=hevc),
                  patch('fleet_camera._Decoder') as decoder, patch('fleet_camera._Loopback') as output,
                  patch('fleet_media.os.open', return_value=99), patch('fleet_blurcam.BlurCam') as blur):
                self.media._camera = dict(PIN, width=1280, height=720, fps=30, trust_sender_blur=trust,
                                          blurcam='/pinned/blurcam-nv12.py')
                self.media._hevc = hevc
                camera = await self.join(CAM, 'camera')
                for invalid in ('opus', 'hevc hevc', 'blurred blurred', 'raw', 'hevc opus'):
                    await self.aux(camera, 'camera ' + invalid, denied=True)
                lane = Wire()
                line = f'AUX1 {CAM} {TOKEN} desk {CAM} {camera.session.generation} camera'
                line += (' ' + options if options else '') + '\n'
                task = asyncio.create_task(self.media.serve(line.encode(), lane.rx, lane))
                self.tasks.append(task)
                suffix = f'{accepted} cam=1280x720@30' if options else ''
                self.assertEqual(await asyncio.wait_for(lane.tx.readline(), 1), f'AUX1 OK{suffix}\n'.encode())
                self.assertEqual(blur.called, not skip)
                if 'hevc' in accepted:
                    decoder.assert_called_with(1280, 720, 'hevc')
                raw = b'decoded'
                decoder.return_value.decode.return_value = raw
                blur.return_value.process.return_value = b'filtered'
                packet = (b''.join(b'\0\0\1' + bytes((k << 1, 1, 128)) for k in (32, 33, 34, 19))
                          if 'hevc' in accepted else KEYFRAME)
                lane.send(1, packet)
                async with asyncio.timeout(1):
                    while not output.return_value.write.called:
                        await asyncio.sleep(.005)
                output.return_value.write.assert_called_once_with(raw if skip else b'filtered')
                lane.rx.feed_eof()
                await asyncio.wait_for(asyncio.gather(camera.task, task), 1)

    async def test_camera_lane_eof_during_processing_cannot_publish_inflight_frame(self):
        processing = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def slow_filter(frame):
            loop.call_soon_threadsafe(processing.set)
            if not release.wait(timeout=1):
                raise TimeoutError
            return frame[::-1]

        self.media._camera = dict(PIN, blurcam='/pinned/blurcam-nv12.py')
        with patch('fleet_camera._Decoder') as decoder, patch('fleet_camera._Loopback') as output, \
                patch('fleet_media.os') as devices, patch('fleet_blurcam.BlurCam') as blur:
            devices.open.return_value = 99
            decoder.return_value.decode.return_value = bytes(range(12))
            blur.return_value.process.side_effect = slow_filter
            camera = await self.join(CAM, 'camera')
            await self.aux(camera, 'camera opus', denied=True)
            lane = await self.aux(camera, 'camera', verified=True)
            lane.send(1, KEYFRAME)
            try:
                await asyncio.wait_for(processing.wait(), 1)
                # A second buffered picture keeps at_eof false after TLS close.
                lane.send(2, KEYFRAME)
                lane.rx.feed_eof()
                lane.abort()
                self.assertFalse(lane.rx.at_eof())
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(camera.task, lane.task), 1)
            output.return_value.write.assert_not_called()
            output.return_value.close.assert_called_once()
            self.assertFalse(self.roles.snapshot())

    async def test_camera_blanks_during_stalled_processing_then_resumes_on_the_same_lane(self):
        loop = asyncio.get_running_loop()
        writes = asyncio.Queue()
        release = threading.Event()
        processing = asyncio.Event()
        filtered = b'b' * 12
        black = b'\x10' * 8 + b'\x80' * 4

        def filter_frame(frame):
            if frame == b'2' * 12:
                loop.call_soon_threadsafe(processing.set)
                if not release.wait(timeout=1):
                    raise TimeoutError
            return filtered

        self.media._camera = dict(PIN, blurcam='/pinned/blurcam-nv12.py')
        with patch('fleet_camera._Decoder') as decoder, patch('fleet_camera._Loopback') as output, \
                patch('fleet_media.os.open', return_value=99), patch('fleet_blurcam.BlurCam') as blur:
            decoder.return_value.decode.side_effect = [str(i).encode() * 12 for i in (1, 2, 3)]
            output.return_value.black = black
            output.return_value.write.side_effect = lambda data: loop.call_soon_threadsafe(writes.put_nowait, data)
            blur.return_value.process.side_effect = filter_frame
            camera = await self.join(CAM, 'camera')
            lane = await self.aux(camera, 'camera', verified=True)
            lane.send(time.monotonic_ns() // 1000, KEYFRAME)
            self.assertEqual(await asyncio.wait_for(writes.get(), 1), filtered)
            try:
                captured = time.monotonic_ns() // 1000
                lane.send(captured, KEYFRAME)
                await asyncio.wait_for(processing.wait(), 1)
                self.assertEqual(await asyncio.wait_for(writes.get(), .75), black)
                # Ensure the blocked frame is late before letting the filter finish.
                await asyncio.sleep(max(0, (captured + 250001 - time.monotonic_ns() // 1000) / 1e6))
            finally:
                release.set()
            lane.send(time.monotonic_ns() // 1000, KEYFRAME)
            self.assertEqual(await asyncio.wait_for(writes.get(), 1), filtered)
            self.assertEqual(await asyncio.wait_for(writes.get(), .75), black)
            self.assertFalse(camera.task.done())
            lane.rx.feed_eof()
            await asyncio.wait_for(asyncio.gather(camera.task, lane.task), 1)
            self.assertFalse(self.roles.snapshot())

    async def test_camera_lane_publishes_authorized_frame_and_blanks_on_revoke(self):
        decoded = bytes(range(12))
        with patch('fleet_camera._Decoder') as decoder, patch('fleet_camera._Loopback') as loopback, \
                patch('fleet_media.os.open', return_value=99) as acquire:
            decoder.return_value.decode.return_value = decoded
            published = asyncio.Event()
            loop = asyncio.get_running_loop()
            loopback.return_value.write.side_effect = lambda _: loop.call_soon_threadsafe(published.set)
            cam = await self.join(CAM, 'camera')
            lane = await self.aux(cam, 'camera')
            lane.send(1234, KEYFRAME)
            await asyncio.wait_for(published.wait(), 1)
            self.roles.revoke(cam.session)
            await asyncio.wait_for(asyncio.gather(cam.task, lane.task), 1)
            acquire.assert_called_once_with(PIN['path'], os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            loopback.assert_called_once_with(99, PIN['rdev'], 4, 2)
            loopback.return_value.write.assert_called_once_with(decoded)
            loopback.return_value.close.assert_called_once()
            decoder.return_value.close.assert_called_once()
            self.spawned.assert_not_called()
            self.adapter.open.assert_not_called()


@unittest.skipUnless(all(shutil.which(cmd) for cmd in ('pipewire', 'pw-cat', 'pw-link', 'stdbuf')),
                     'requires PipeWire utilities')
class PrivateGraphHarness(MediaHarness):
    windows_hda = False

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pairs.clear()
        with patch('fleet_camera.FleetCamera.decoder_available', return_value=True):
            self.media = FleetMedia(self.roles, self.pairs.get, camera=PIN)
        runtime = self.enterContext(TemporaryDirectory())
        if TEST_BLURCAM:
            cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
            model = Path(runtime) / '.cache/blurcam/onnx/model.onnx'
            model.parent.mkdir(parents=True)
            model.symlink_to(cache / 'blurcam/onnx/model.onnx')
        self.enterContext(patch.dict(os.environ, HOME=runtime, PATH=os.defpath,
                                     XDG_RUNTIME_DIR=runtime, PIPEWIRE_RUNTIME_DIR=runtime,
                                     clear=True))
        self.remote = fleet_pipewire.remote_name('desk')
        graph = [sys.executable, fleet_pipewire.__file__, 'desk']
        if self.windows_hda:
            graph.append('--windows-hda')
        self.server = self.enterContext(subprocess.Popen(graph))
        self.addCleanup(self.server.terminate)
        async with asyncio.timeout(2):
            while not (Path(runtime) / self.remote).is_socket():
                self.assertIsNone(self.server.poll())
                await asyncio.sleep(.01)


class WindowsGraphTests(PrivateGraphHarness):
    windows_hda = True

    async def test_hda_halves_each_audio_block_without_doubling_network_rate(self):
        with FleetAudio('desk') as bridge:
            # Inspect actual sink writes, not just the advertised graph settings.
            sizes = []
            read = bridge._read_sink

            def observe(now):
                data = read(now)
                sizes.append(len(data))
                return data

            with patch.object(bridge, '_read_sink', observe):
                async with asyncio.timeout(2):
                    while not bridge.last_sink_ms:
                        await bridge.wait_for_graph()
                        bridge.tick()
            self.assertIn(FRAME_BYTES // 2, sizes)
            link = ['pw-link', '-r', self.remote, fleet_pipewire.link_option(),
                    bridge.mic_node + ':capture_MONO', bridge.speaker_node + ':playback_MONO']
            await asyncio.to_thread(subprocess.run, link, check=True, timeout=2)
            mic, speaker = (Grant('desk', PHONE, 1, role) for role in ('mic', 'speaker'))
            self.assertTrue(bridge.grant(mic))
            self.assertTrue(bridge.grant(speaker))
            samples = []
            async with asyncio.timeout(1):
                for i in range(22):
                    await bridge.wait_for_graph()
                    now = time.monotonic_ns() // 1_000_000
                    self.assertTrue(bridge.submit(Frame(mic, now, bytes([i + 1]) * FRAME_BYTES)))
                    frame = bridge.tick()
                    if frame is not None:
                        samples.extend(frame.payload[::FRAME_BYTES // 2])
            # The sink may start half a packet out of phase. Either way every
            # marker must span two adjacent hardware cycles, without silence.
            self.assertIn(bytes(n for n in range(7, 16) for _ in range(2)), bytes(samples))


class PrivateGraphTests(PrivateGraphHarness):
    async def link_video(self, width, height):
        camera, reader = self.remote + '.camera', self.remote + '.consumer'
        child = await asyncio.create_subprocess_exec(
            'gst-launch-1.0', '-q', 'pipewiresrc', 'autoconnect=false', 'target-object=' + camera,
            f'stream-properties=props,node.name={reader},node.autoconnect=false', '!',
            f'video/x-raw,format=YUY2,width={width},height={height}', '!', 'fdsink', 'fd=1', 'sync=false',
            stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
            env=dict(os.environ, PIPEWIRE_REMOTE=self.remote))

        async def cleanup():
            if child.returncode is None:
                child.kill()
            await asyncio.wait_for(child.communicate(), 1)
        self.addAsyncCleanup(cleanup)
        async with asyncio.timeout(2):
            while reader + ':input_1' not in await self.ports('-i'):
                self.assertIsNone(child.returncode)
                await asyncio.sleep(.02)
        await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.remote, camera + ':capture_1',
                                                 reader + ':input_1'], check=True, timeout=1)
        return child.stdout

    async def ports(self, mode):
        return await asyncio.to_thread(subprocess.check_output, ['pw-link', '-r', self.remote, mode],
                                       text=True, timeout=1)

    async def video_source(self, width, height):
        if not all(shutil.which(cmd) for cmd in ('gst-launch-1.0', 'gst-inspect-1.0', 'pw-dump')):
            self.skipTest('requires GStreamer and pw-dump')
        for plugin in ('pipewiresink', 'rawvideoparse', 'videoconvert'):
            check = await asyncio.to_thread(subprocess.run, ['gst-inspect-1.0', '--exists', plugin], timeout=2)
            if check.returncode:
                self.skipTest('requires GStreamer ' + plugin)
        source = await asyncio.to_thread(fleet_pipewire.VideoSource, 'desk', width, height)
        self.addCleanup(source.close)
        return source

    async def test_graph_loss_ends_camera_even_if_gstreamer_keeps_running(self):
        source = await self.video_source(320, 240)
        self.server.terminate()
        await asyncio.to_thread(self.server.wait, timeout=1)
        with self.assertRaises(BrokenPipeError):
            source.write(source.black)

    async def test_pinned_camera_removes_source_and_fences_stale_producer(self):
        width, height = 320, 240
        source = await self.video_source(width, height)
        graph = json.loads(await asyncio.to_thread(subprocess.check_output,
                                                   ['pw-dump', '-r', self.remote], timeout=1))
        # A generic or unlabeled Video/Source is invisible to portal clients.
        camera, = [item['info']['props'] for item in graph if item['type'].endswith(':Node')
                   and item['info']['props'].get('media.class') == 'Video/Source'
                   and item['info']['props'].get('media.role') == 'Camera']
        self.assertEqual(camera['node.name'], source.name)
        self.assertTrue(camera['node.description'])
        with self.assertRaises(BlockingIOError):
            fleet_pipewire.VideoSource('desk', width, height)
        frame = b'\x6c' * (width * height) + b'\x80' * (width * height // 2)
        packed = b'\x6c\x80' * (width * height)
        source.write(b'\x32' * len(frame))  # no consumer yet
        consumer = await self.link_video(width, height)
        for _ in range(5):
            source.write(frame)
            try:
                actual = await asyncio.wait_for(consumer.readexactly(len(packed)), .1)
                break
            except TimeoutError:
                continue
        else:
            self.fail('no frame received from the pinned source')
        self.assertEqual(actual, packed)
        source.close()
        self.assertNotIn(source.name, await self.ports('-o'))
        new = await asyncio.to_thread(fleet_pipewire.VideoSource, 'desk', width, height)
        self.addCleanup(new.close)
        with self.assertRaises(BrokenPipeError):
            source.write(frame)
        self.assertNotIn(new.name, await self.ports('-l'))
        new.write(frame)
        new.close()

    @unittest.skipUnless(TEST_BLURCAM, 'set SCREENFERRY_TEST_BLURCAM to the installed offline adapter')
    async def test_processed_h264_reaches_the_private_consumer_and_stops_on_loss(self):
        import av
        width, height = 640, 360
        self.media._camera = dict(width=width, height=height, pipewire=True, blurcam=TEST_BLURCAM)
        encoder = av.CodecContext.create('libx264', 'w')
        encoder.width, encoder.height = width * 2, height * 2
        encoder.pix_fmt = 'yuv420p'
        encoder.time_base = Fraction(1, 30)
        encoder.thread_count = 1
        encoder.options = {'preset': 'ultrafast', 'tune': 'zerolatency'}
        camera = await self.join(CAM, 'camera')
        lane = await self.aux(camera, 'camera', verified=True)
        consumer = await self.link_video(width, height)
        # High-contrast synthetic stripes: the decoded-but-unfiltered luma
        # deviation is ~109. Neither privacy black nor passthrough can pass.
        picture = av.VideoFrame(encoder.width, encoder.height, encoder.pix_fmt)
        for index, plane in enumerate(picture.planes):
            pattern = b'\x80' if index else b'\x10' * 16 + b'\xeb' * 16
            plane.update(pattern * (plane.buffer_size // len(pattern)))
        for i in range(5):
            picture.pts = i
            packet, = encoder.encode(picture)
            lane.send(time.monotonic_ns() // 1000, bytes(packet))
            try:
                frame = await asyncio.wait_for(consumer.readexactly(width * height * 2), .15)
                break
            except TimeoutError:
                continue
        else:
            self.fail('no filtered frame reached the consumer')
        luma = frame[::62]  # every 31st luma sample in packed YUY2
        self.assertTrue(110 < statistics.mean(luma) < 145)
        self.assertLess(statistics.pstdev(luma), 25)

        # A quiet but connected camera must black out the actual consumer.
        # Another picture can already be in flight during negotiation.
        black = b'\x10\x80' * (width * height)
        async with asyncio.timeout(.8):
            while await consumer.readexactly(len(black)) != black:
                pass
        self.assertFalse(camera.task.done())
        # A delayed picture must not revive the source. The next fresh
        # picture should resume on this very link, without a second grant.
        delayed = time.monotonic_ns() // 1000
        await asyncio.sleep(.3)
        for offset, level in enumerate((75, 165), start=1):
            pattern = bytes([level - 50]) * 16 + bytes([level + 50]) * 16
            y = picture.planes[0]
            y.update(pattern * (y.buffer_size // len(pattern)))
            picture.pts = i + offset
            packet, = encoder.encode(picture)
            lane.send(delayed if offset == 1 else time.monotonic_ns() // 1000, bytes(packet))
        resumed = await asyncio.wait_for(consumer.readexactly(len(black)), .7)
        self.assertTrue(150 < statistics.mean(resumed[::62]) < 180)
        lane.rx.feed_eof()
        await asyncio.wait_for(asyncio.gather(lane.task, camera.task), 1)
        self.assertNotIn(self.remote + '.camera', await self.ports('-o'))
        self.assertFalse(self.roles.snapshot())

    async def test_phone_loop_through_private_graph_during_display_and_camera_loss(self):
        phone = await self.join(PHONE, 'mic', 'speaker')
        mic = await self.aux(phone, 'mic', verified=True)
        speaker = await self.aux(phone, 'speaker', verified=True)
        # The sole link is synthetic phone input -> phone output. No manager,
        # hardware, system graph, default endpoint or recording adapter.
        link = ['pw-link', '-r', self.remote, fleet_pipewire.link_option(), self.remote + '.mic:capture_MONO',
                self.remote + '.speaker:playback_MONO']
        await asyncio.to_thread(subprocess.run, link, check=True, timeout=2)

        async def roundtrip(marker):
            async with asyncio.timeout(1):
                while True:
                    mic.send(time.monotonic_ns() // 1000, marker)
                    if (await speaker.hear())[1] == marker:
                        return

        def attach(device):
            session = self.roles.connect(device, 'screen', allowed_roles={'display'}, channel='display')
            self.roles.select(session, 'display', output='ext-' + device)
            return session

        ipad, android = attach('ipad'), attach('android')
        await roundtrip(UP)
        for display, marker in ((ipad, DOWN), (android, UP)):
            self.assertTrue(self.roles.disconnect(display))
            await roundtrip(marker)
        ipad, android = attach('ipad'), attach('android')
        await roundtrip(DOWN)

        with patch('fleet_camera._Decoder') as decoder, patch('fleet_camera._Loopback') as output, \
                patch('fleet_media.os') as devices:
            devices.open.return_value = 99
            decoder.return_value.decode.return_value = bytes(12)
            published = asyncio.Event()
            loop = asyncio.get_running_loop()
            output.return_value.write.side_effect = lambda _: loop.call_soon_threadsafe(published.set)
            camera = await self.join(CAM, 'camera')
            lane = await self.aux(camera, 'camera', verified=True)
            lane.send(1234, KEYFRAME)
            await asyncio.wait_for(published.wait(), 1)
            await roundtrip(UP)
            lane.rx.feed_eof()
            await asyncio.wait_for(camera.task, 1)
            output.return_value.close.assert_called_once()
        await roundtrip(DOWN)
        phone.rx.feed_eof()
        await asyncio.wait_for(asyncio.gather(phone.task, mic.task, speaker.task), 1)
        self.assertEqual(set(self.roles.snapshot()), {('display', 'ext-ipad'), ('display', 'ext-android')})

        # A new generation must not hear the old one, and no relink is needed.
        new = await self.join(PHONE, 'mic', 'speaker')
        await self.aux(phone, 'speaker', denied=True, verified=True)
        mic = await self.aux(new, 'mic', verified=True)
        speaker = await self.aux(new, 'speaker', verified=True)
        for _ in range(4):
            self.assertEqual((await speaker.hear())[1], SILENCE)
        await roundtrip(UP)


if __name__ == '__main__':
    unittest.main()
