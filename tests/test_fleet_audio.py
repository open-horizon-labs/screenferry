import asyncio
import os
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_audio import FleetAudio, Frame, Grant, FRAME_BYTES, LEASE_MS, SILENCE


MIC = Grant('session', 'phone', 1, 'mic')
SPEAKER = Grant('session', 'phone', 1, 'speaker')
A = b'a' * FRAME_BYTES
B = b'b' * FRAME_BYTES


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.enterContext(patch.dict(os.environ))
        os.environ.pop('SCREENFERRY_FLEET_MIC_PROCESSING', None)
        clock = patch('fleet_audio._now', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.enterContext(patch('fleet_audio.supports', return_value=False))
        spawn = patch('fleet_audio.subprocess.Popen', side_effect=self.spawn)
        self.popen = spawn.start()
        self.addCleanup(spawn.stop)
        self.bridge = FleetAudio('session')
        self.addCleanup(self.bridge.close)

    def spawn(self, args, *, stdin, stdout, **kwargs):
        # Substitute only the two child processes. Exercise real Linux pipe
        # fragmentation, nonblocking writes, flushes, and descriptor cleanup.
        child = Mock()
        child.poll.return_value = None
        if '--playback' in args:
            self.reader = os.dup(stdin)
            self.addCleanup(os.close, self.reader)
            self.mic = child
        else:
            reader, self.writer = os.pipe()
            self.addCleanup(os.close, self.writer)
            child.stdout = os.fdopen(reader, 'rb', buffering=0)
            self.speaker = child
        return child

    def duplex(self):
        self.bridge.__enter__()
        self.assertTrue(self.bridge.grant(MIC))
        self.assertTrue(self.bridge.grant(SPEAKER))
        os.write(self.writer, SILENCE * 2)
        self.assertIsNone(self.bridge.tick())
        self.assertEqual(self.read_mic(), SILENCE)

    def read_mic(self):
        os.set_blocking(self.reader, False)
        return os.read(self.reader, 65536)

    def test_phone_first_both_tablets_rejoin_and_leave_without_audio_ownership(self):
        self.duplex()
        for tablet in (None, 'ipad', 'android', 'ipad', 'android', None):
            self.now += 20
            if tablet:
                with self.assertRaises(ValueError):
                    Grant('session', tablet, 2, 'display')
                for role in ('mic', 'speaker'):
                    other = Grant('session', tablet, 1, role)
                    self.assertFalse(self.bridge.revoke(other))
                    self.assertFalse(self.bridge.refresh(other))
                    self.assertFalse(self.bridge.submit(Frame(other, self.now, B)))
            self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
            os.write(self.writer, B)
            self.assertEqual(self.bridge.tick(), Frame(SPEAKER, self.now, B))
            self.assertEqual(self.read_mic(), A)
        self.assertTrue(self.bridge.revoke(MIC))
        self.assertTrue(self.bridge.revoke(SPEAKER))
        os.write(self.writer, B)
        self.assertIsNone(self.bridge.tick())
        self.assertEqual(self.read_mic(), SILENCE)
        self.assertEqual(self.popen.call_count, 2)

    def test_no_implicit_grant_or_default_target(self):
        with self.bridge as bridge:
            self.assertFalse(bridge.submit(Frame(MIC, self.now, A)))
            os.write(self.writer, B)
            self.assertIsNone(bridge.tick())
            self.assertEqual(self.read_mic(), SILENCE)
            for call, node, kind in zip(self.popen.call_args_list,
                                        (bridge.mic_node, bridge.speaker_node), ('Source', 'Sink')):
                args = call.args[0]
                self.assertEqual(args[args.index('--target') + 1], '0')
                self.assertEqual(args[args.index('--remote') + 1], node.rpartition('.')[0])
                props = args[args.index('--properties') + 1]
                self.assertIn(f'Audio/{kind}', props)
                self.assertIn(node, props)
                self.assertIn('node.autoconnect = false', props)
                self.assertIn('node.dont-fallback = true', props)
                self.assertIn('monitor = false', props)
            self.assertEqual(bridge.mic_node, FleetAudio('session').mic_node)
            self.assertNotEqual(bridge.speaker_node, FleetAudio('other').speaker_node)
        self.mic.wait.assert_called_once()
        self.speaker.wait.assert_called_once()

    def test_peak_limiting_is_explicit_and_invalid_modes_fail_before_start(self):
        os.environ['SCREENFERRY_FLEET_MIC_PROCESSING'] = 'auto'
        with self.assertRaises(ValueError):
            FleetAudio('session')
        self.popen.assert_not_called()
        del os.environ['SCREENFERRY_FLEET_MIC_PROCESSING']
        self.duplex()
        pulse = struct.pack('<hh', -32768, 32767) + SILENCE[4:]
        self.assertTrue(self.bridge.submit(Frame(MIC, self.now, pulse)))
        self.bridge.tick()
        self.assertEqual(self.read_mic(), pulse)

    def test_peak_limit_keeps_quiet_samples_and_silence_without_delaying_impulses(self):
        os.environ['SCREENFERRY_FLEET_MIC_PROCESSING'] = 'peak-limit'
        self.bridge = FleetAudio('session')
        self.addCleanup(self.bridge.close)
        self.duplex()

        start = struct.pack('<6h', 32767, 30000, 25000, 20000, 12000, 1)
        end = struct.pack('<6h', -1, -12000, -20000, -25000, -30000, -32768)
        pulse = start + SILENCE[len(start):-len(end)] + end
        self.now += 20
        self.assertTrue(self.bridge.submit(Frame(MIC, self.now, pulse)))
        os.write(self.writer, pulse)
        observed = Mock()
        self.assertEqual(self.bridge.tick(observe=observed), Frame(SPEAKER, self.now, pulse))
        routed = self.read_mic()
        observed.assert_called_once_with(self.now, routed, pulse)
        self.assertEqual(routed[8:-8], pulse[8:-8])
        a, b, c, d = struct.unpack('<4h', routed[:8])
        self.assertEqual(a, 23170)
        self.assertTrue(a > b > c > d > 12000)
        self.assertEqual(struct.unpack('<4h', routed[-8:]), (-d, -c, -b, -a))

        self.now += 20
        self.assertTrue(self.bridge.submit(Frame(MIC, self.now, SILENCE)))
        self.bridge.tick()
        self.assertEqual(self.read_mic(), SILENCE)
        self.assertTrue(self.bridge.revoke(MIC))
        self.bridge.tick()
        self.assertEqual(self.read_mic(), SILENCE)

    def test_explicit_mute_purges_unread_microphone_audio(self):
        self.duplex()
        for payload in (A, SILENCE):
            self.now += 20
            self.assertTrue(self.bridge.submit(Frame(MIC, self.now, payload)))
            self.bridge.tick()
        self.assertEqual(self.read_mic(), SILENCE)

    def test_boost_lookahead_cannot_cross_silence_underrun_age_or_owner(self):
        class Delay:
            # Match the leveler's 240-sample lookahead; make its history audible.
            tail = SILENCE[:480]

            def reset(self):
                self.tail = SILENCE[:480]

            close = reset

            def process(self, data):
                out = self.tail + data[:-480]
                self.tail = data[-480:]
                return out

        os.environ['SCREENFERRY_FLEET_MIC_PROCESSING'] = 'voice-boost'
        with patch.dict(sys.modules, {'call_memory.live.fleet_voice': Mock(VoiceBoost=Delay)}):
            self.bridge = FleetAudio('session')
        self.addCleanup(self.bridge.close)
        self.duplex()

        def play(mic, data, expected, age=0):
            self.now += 20
            if data is not None:
                self.assertTrue(self.bridge.submit(Frame(mic, self.now - age, data)))
            os.write(self.writer, B)
            seen = Mock()
            self.assertEqual(self.bridge.tick(observe=seen), Frame(SPEAKER, self.now, B))
            self.assertEqual(self.read_mic(), expected)
            seen.assert_called_once_with(self.now, expected, B)

        first = SILENCE[:480] + A[:-480]
        play(MIC, A, first)
        play(MIC, A, A)
        play(MIC, SILENCE, SILENCE)
        play(MIC, A, first)
        play(MIC, None, SILENCE)
        play(MIC, A, first)
        self.now += 40
        play(MIC, A, A, age=41)
        play(MIC, A, first)  # first packet is fresh, its predecessor is now 61 ms old
        new = Grant('session', 'new-phone', 2, 'mic')
        self.assertTrue(self.bridge.grant(new))
        play(new, A, first)

    def test_replay_invalid_time_format_and_wrong_channel(self):
        self.duplex()
        wrong = Grant('elsewhere', 'phone', 2, 'mic')
        self.assertFalse(self.bridge.grant(wrong))
        with self.assertRaises(ValueError):
            Grant('session', 'phone', True, 'mic')
        for frame in (Frame(wrong, self.now, A), Frame(SPEAKER, self.now, A),
                      Frame(MIC, 939, A), Frame(MIC, 1001, A), Frame(MIC, 999, A[:-2]),
                      Frame(MIC, 999, A + A), Frame(MIC, 999, bytearray(A))):
            self.assertFalse(self.bridge.submit(frame))
        self.assertTrue(self.bridge.submit(Frame(MIC, 960, A)))
        self.assertTrue(self.bridge.submit(Frame(MIC, 980, B)))
        self.assertFalse(self.bridge.submit(Frame(MIC, 980, A)))
        self.assertFalse(self.bridge.submit(Frame(MIC, 960, A)))
        self.bridge.tick()
        self.assertEqual(self.read_mic(), B)
        self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
        self.now += 61
        self.bridge.tick()
        self.assertEqual(self.read_mic(), SILENCE)

    def test_bunched_mic_preserves_two_recent_frames_but_never_a_backlog(self):
        self.duplex()
        for offset, data in ((51, SILENCE), (31, A), (11, B)):
            self.assertTrue(self.bridge.submit(Frame(MIC, self.now - offset, data)))
        for expected in (A, B, SILENCE):
            self.bridge.tick()
            self.assertEqual(self.read_mic(), expected)
            self.now += 20
        for offset, data in ((24, A), (4, B)):
            self.assertTrue(self.bridge.submit(Frame(MIC, self.now - offset, data)))
        self.bridge.tick()
        self.assertEqual(self.read_mic(), A)
        self.assertTrue(self.bridge.revoke(MIC))
        self.assertTrue(self.bridge.grant(Grant('session', 'next', 2, 'mic')))
        self.now += 20
        self.bridge.tick()
        self.assertEqual(self.read_mic(), SILENCE)

    def test_expiry_revocation_and_stale_disconnect(self):
        self.duplex()
        self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
        self.bridge.tick()  # leave bytes unread
        self.now += 20
        self.assertTrue(self.bridge.submit(Frame(MIC, self.now, B)))
        self.assertTrue(self.bridge.revoke(MIC))
        self.assertFalse(self.bridge.grant(MIC))
        os.write(self.writer, A)
        self.assertEqual(self.bridge.tick(), Frame(SPEAKER, self.now, A))
        self.assertEqual(self.read_mic(), SILENCE)
        new = Grant('session', 'phone', 2, 'mic')
        self.assertTrue(self.bridge.grant(new))
        self.assertFalse(self.bridge.revoke(MIC))
        self.now += LEASE_MS - 20
        self.assertTrue(self.bridge.refresh(new))
        self.assertFalse(self.bridge.refresh(SPEAKER))
        self.assertTrue(self.bridge.submit(Frame(new, self.now, B)))
        self.assertIsNone(self.bridge.tick())
        self.assertEqual(self.read_mic(), B)
        self.now += LEASE_MS
        self.assertFalse(self.bridge.submit(Frame(new, self.now, A)))
        self.assertIsNone(self.bridge.tick())
        self.assertEqual(self.read_mic(), SILENCE)

    def test_backpressure_and_fragmented_sink_do_not_leak_across_grants(self):
        self.duplex()
        for i in range(40):
            self.now += 20
            if i % 10 == 0:
                self.assertTrue(self.bridge.refresh(MIC))
                self.assertTrue(self.bridge.refresh(SPEAKER))
            self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
            self.bridge.tick()
        self.now += 20
        self.bridge.tick()
        self.assertEqual(self.read_mic(), SILENCE)
        os.write(self.writer, A[:100])
        self.assertIsNone(self.bridge.tick())
        os.write(self.writer, A[100:])
        new = Grant('session', 'phone', 2, 'speaker')
        self.assertTrue(self.bridge.grant(new))
        # These writes were in flight outside the pipe at the grant boundary.
        for _ in range(2):
            self.now += 20
            os.write(self.writer, A)
            self.assertIsNone(self.bridge.tick())
        os.write(self.writer, B[:100])
        self.assertIsNone(self.bridge.tick())
        os.write(self.writer, B[100:])
        self.assertEqual(self.bridge.tick(), Frame(new, self.now, B))
        os.write(self.writer, A + B)
        self.assertEqual(self.bridge.tick(), Frame(new, self.now, B))
        os.write(self.writer, A)
        self.now += 100
        self.assertIsNone(self.bridge.tick())

    def test_graph_wakeup_preserves_samples_and_can_be_cancelled(self):
        self.duplex()

        async def exercise():
            waiter = asyncio.create_task(self.bridge.wait_for_graph())
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertTrue(self.bridge.awaiting_mic())
            self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
            self.assertFalse(self.bridge.awaiting_mic())
            os.write(self.writer, B)
            await self.bridge.wait_for_graph()
            self.assertEqual(self.bridge.tick(), Frame(SPEAKER, self.now, B))
            self.assertEqual(self.read_mic(), A)
            self.bridge.revoke(MIC)
            self.assertFalse(self.bridge.awaiting_mic())
            pending = asyncio.create_task(self.bridge.wait_for_graph())
            await asyncio.sleep(0)
            self.bridge.close()
            await pending

        asyncio.run(exercise())

    def test_two_hda_edges_consume_one_mic_packet_and_no_half_survives_regrant(self):
        self.duplex()

        async def exercise():
            half = FRAME_BYTES // 2
            for replace in (False, True):
                self.now += 20
                self.assertTrue(self.bridge.submit(Frame(MIC, self.now, B)))
                os.write(self.writer, A[:half])
                first = asyncio.Event()
                read = self.bridge._read_sink

                def capture(now):
                    data = read(now)
                    first.set()
                    return data

                with patch.object(self.bridge, '_read_sink', capture):
                    waiting = asyncio.create_task(self.bridge.wait_for_graph())
                    await asyncio.wait_for(first.wait(), 1)
                    self.assertFalse(waiting.done())
                    with self.assertRaises(BlockingIOError):
                        self.read_mic()
                    if replace:
                        self.bridge.revoke(SPEAKER)
                        self.assertTrue(self.bridge.grant(Grant('session', 'new', 2, 'speaker')))
                    os.write(self.writer, B if replace else B[half:])
                    await waiting
                expected = None if replace else Frame(SPEAKER, self.now, A[:half] + B[half:])
                self.assertEqual(self.bridge.tick(), expected)
                self.assertEqual(self.read_mic(), B if replace else SILENCE[:half] + B)

        asyncio.run(exercise())

    def test_late_edge_keeps_duplex_together_but_stalled_graph_cannot_extend_a_grant(self):
        self.duplex()

        async def exercise():
            loop = asyncio.get_running_loop()

            async def advance(ms):
                # Run all pending timers up to a specific virtual graph time.
                self.now += ms
                barrier = loop.create_future()
                loop.call_at(loop.time(), barrier.set_result, None)
                await barrier

            async def pump():
                await self.bridge.wait_for_graph()
                return self.bridge.tick()

            with patch.object(loop, 'time', lambda: self.now / 1000):
                self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
                edge = asyncio.create_task(pump())
                await advance(0)
                await advance(27)
                os.write(self.writer, B)
                await advance(3)
                self.assertEqual(await edge, Frame(SPEAKER, self.now, B))
                self.assertEqual(self.read_mic(), A)

                # Only 15 ms remain on both leases. No more sink bytes arrive.
                self.now = 1000 + LEASE_MS - 15
                os.write(self.writer, B)
                self.bridge.tick()
                self.read_mic()
                os.write(self.writer, B * 2)
                self.bridge.tick()
                self.read_mic()
                self.assertTrue(self.bridge.submit(Frame(MIC, self.now, A)))
                stalled = asyncio.create_task(pump())
                await advance(0)
                await advance(15)
                self.assertTrue(stalled.done())
                self.assertIsNone(stalled.result())
                self.assertEqual(self.read_mic(), SILENCE)
                self.assertFalse(self.bridge.refresh(SPEAKER))

        asyncio.run(exercise())

    def test_sink_stall_drops_inflight_audio_even_when_host_ticks_continue(self):
        self.duplex()
        for _ in range(4):
            self.now += 20
            self.assertIsNone(self.bridge.tick())
        for data in (A, A, A):
            self.now += 20
            os.write(self.writer, data)
            self.assertIsNone(self.bridge.tick())
        self.now += 20
        os.write(self.writer, B)
        self.assertEqual(self.bridge.tick(), Frame(SPEAKER, self.now, B))

    def test_missing_binary_partial_start_and_runtime_exit_fail_closed(self):
        self.popen.side_effect = FileNotFoundError('pw-cat')
        with self.assertRaises(FileNotFoundError):
            self.bridge.__enter__()
        def fail_second(args, **kwargs):
            if '--record' in args:
                raise OSError('sink unavailable')
            return self.spawn(args, **kwargs)
        self.popen.side_effect = fail_second
        with self.assertRaises(OSError):
            self.bridge.__enter__()
        self.mic.kill.assert_called_once()
        self.mic.wait.assert_called_once()
        self.popen.side_effect = self.spawn
        self.duplex()
        self.speaker.poll.return_value = 1
        with self.assertRaises(BrokenPipeError):
            self.bridge.tick()
        self.mic.kill.assert_called_once()
        with self.assertRaises(RuntimeError):
            self.bridge.refresh(MIC)


if __name__ == '__main__':
    unittest.main()
