"""Demand-aware desktop sender; loopback TLS and private PipeWire only."""
import asyncio
from contextlib import ExitStack, contextmanager, nullcontext, suppress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_endpoint_trial as trial
import test_fleet_tailnet as tailnet
import fleet_endpoint as endpoint
from fleet_audio import FleetAudio, FRAME_MS, SILENCE
from fleet_client import Tailnet
from fleet_pipewire import link_option


class Negotiation(unittest.TestCase):
    def reply(self, data, target='linux'):
        local, remote = socket.socketpair()
        self.enterContext(local)
        self.enterContext(remote)
        remote.settimeout(1)
        remote.sendall(data)
        remote.shutdown(socket.SHUT_WR)
        client = Tailnet(tailnet.NAME, 'desk', target)
        self.enterContext(patch('fleet_tailnet.connect', return_value=nullcontext(local)))
        result = self.enterContext(client.audio_demand('71'))
        self.assertEqual(remote.recv(128), f'TAILNET DEMAND1 desk {target} 71\n'.encode())
        return result

    def test_authenticated_generation_and_initial_state_preserve_next_update(self):
        for target in ('linux', 'windows'):
            with self.subTest(target=target):
                peer, mask = self.reply(b'03', target)
                self.assertEqual(mask, 0)
                self.assertEqual(peer.recv(1), b'3')

    def test_only_pre_capability_denial_or_eof_retains_traditional_audio(self):
        for response in (b'DENIED\n', b''):
            self.assertIsNone(self.reply(response))
        for response in (b'!', b'4', b'DENIED', b'DENY\n'):
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.reply(response)

    def test_invalid_generation_cannot_open_a_channel(self):
        client = Tailnet(tailnet.NAME, 'desk')
        with patch.object(client, 'channel') as channel:
            for generation in ('0', '01', str(1 << 64), '1,speaker'):
                with self.subTest(generation=generation), self.assertRaises(ValueError):
                    self.enterContext(client.audio_demand(generation))
            channel.assert_not_called()


class LaneTests(unittest.IsolatedAsyncioTestCase):
    def lane(self, role):
        graph = endpoint._Graph()
        graph.cookie = 13
        graph.objects = {1: ('Node', {'props': {'object.serial': 21, 'node.name': 'headset'}}),
                         2: ('Port', {'props': {'object.serial': 22}})}
        graph.select(1, [2])
        return endpoint._AudioLane(graph, {}, role, ((1, [2]), '13:21:22'), False)

    async def test_supported_session_never_downgrades_or_inherits_an_unselected_role(self):
        for data, error in ((b'', BrokenPipeError), (b'DENIED\n', ValueError), (b'!', ValueError),
                            (b'3', PermissionError), (b'1', PermissionError), (b'2', BrokenPipeError)):
            with self.subTest(data=data):
                lane = self.lane('speaker')
                lane.demand(True)
                reader, writer = socket.socketpair()
                with reader, writer, self.assertRaises(error):
                    writer.sendall(data)
                    writer.shutdown(socket.SHUT_WR)
                    await endpoint._watch_audio_demand(reader, {'speaker': lane})
                self.assertFalse(lane.wanted.is_set())

    async def test_same_name_replacement_rejected_before_capture(self):
        lane = self.lane('mic')
        lane.graph.objects[1][1]['props']['object.serial'] = 99
        with patch.object(endpoint, '_stream') as stream, self.assertRaises(PermissionError):
            await lane._open()
        stream.assert_not_called()

    async def test_idle_revokes_queued_mic_before_send_and_heartbeats_are_not_captions(self):
        lane = self.lane('mic')
        lane.demand(True)
        lane.stream = endpoint._Mic()
        lane.stream.data_received(b'm' * len(SILENCE))
        captions = Mock()
        packets = []

        async def dispatch(callback, *args):
            lane.demand(False)  # The command arrives while the first write is queued.
            return callback(*args)

        def sent(packet):
            packets.append(packet)
            if len(packets) == 2:
                raise BrokenPipeError

        with patch.object(asyncio, 'to_thread', dispatch), self.assertRaises(BrokenPipeError):
            await asyncio.wait_for(lane.send_mic(Mock(sendall=sent), None, captions), 1)
        self.assertEqual([p[endpoint._HEADER.size:] for p in packets], [SILENCE, SILENCE])
        self.assertLess(endpoint._HEADER.unpack_from(packets[0])[0], endpoint._HEADER.unpack_from(packets[1])[0])
        captions.send.assert_not_called()

    async def test_playback_drains_idle_and_rejects_delayed_pre_activation_packets(self):
        lane = self.lane('speaker')
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.set_blocking(read_fd, False)
        captions = Mock()
        boost = endpoint._SpeakerBoost()
        boost.leveler = Mock(process=lambda pcm: pcm)
        quantum = FRAME_MS * 1000
        now = 0

        def packet(*_):
            nonlocal now
            now += quantum
            if now in (2 * quantum, 5 * quantum):
                lane.stream, lane.opened_us = write_fd, now
            elif now == 4 * quantum:
                lane.demand(False)
            elif now == 7 * quantum:
                raise BrokenPipeError
            return now, bytes([now // quantum]) * len(SILENCE)

        with (patch.object(endpoint, '_now_us', lambda: now), patch.object(endpoint, '_speaker_packet', packet),
              self.assertRaises(BrokenPipeError)):
            await endpoint._play(None, lane, 0, captions=captions, boost=boost)
        expected = [bytes([n]) * len(SILENCE) for n in (3, 6)]
        self.assertEqual(os.read(read_fd, 8192), b''.join(expected))
        self.assertEqual([call.args[2] for call in captions.send.call_args_list], expected)
        boost.leveler.reset.assert_called_once()


@unittest.skipUnless(all(shutil.which(t) for t in ('pipewire', 'pw-dump', 'pw-link', 'pw-cat', 'stdbuf', 'openssl')),
                     'requires isolated PipeWire and TLS utilities')
class SenderIntegration(unittest.IsolatedAsyncioTestCase):
    localapi = tailnet.TailnetTests.localapi
    asyncTearDown = tailnet.TailnetTests.asyncTearDown

    async def asyncSetUp(self):
        await tailnet.TailnetTests.asyncSetUp(self)
        self.enterContext(patch('socket.gethostbyname', return_value=tailnet.IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        self.client = Tailnet(tailnet.NAME, 'desk', port=self.port)
        self.host_graph = await self.enterAsyncContext(trial.graph('desk'))
        self.remote = await self.enterAsyncContext(trial.graph('synthetic'))

    async def pw(self, tool, graph, *args):
        return await asyncio.to_thread(subprocess.check_output, [tool, '-r', graph, *args], timeout=2, text=True)

    async def open_app(self, stack, role):
        name = 'call.' + role
        stream = await endpoint._stream(stack, endpoint._environment(self.host_graph), name, role)
        if role == 'mic':
            ports = self.host_graph + '.mic:capture_MONO', name + ':input_MONO'
        else:
            ports = name + ':output_MONO', self.host_graph + '.speaker:playback_MONO'
            os.write(stream, SILENCE)
        async with asyncio.timeout(2):
            while name + ':' not in await self.pw('pw-link', self.host_graph, '-i' if role == 'mic' else '-o'):
                await asyncio.sleep(.01)
        await self.pw('pw-link', self.host_graph, link_option(), *ports)
        return stream

    async def expect_streams(self, session, *roles):
        async with asyncio.timeout(3):
            while True:
                if session.done():
                    session.result()
                    self.fail('Share ended unexpectedly')
                rows = json.loads(await self.pw('pw-dump', self.remote, '-N'))
                streams = [r['info']['props']['node.name'].split('.')[-1] for r in rows
                           if r['type'] == 'PipeWire:Interface:Node'
                           and r['info']['props'].get('media.class') in ('Stream/Input/Audio', 'Stream/Output/Audio')]
                links = [r['info']['state'] for r in rows if r['type'] == 'PipeWire:Interface:Link']
                if sorted(streams) == sorted(roles) and links == ['active'] * len(roles):
                    return
                await asyncio.sleep(.02)

    async def test_idle_independent_consumers_reactivation_and_demand_channel_loss(self):
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        demand = []
        negotiate = self.client.audio_demand
        tapped = {role: threading.Event() for role in ('mic', 'speaker')}
        playback = None

        @contextmanager
        def negotiate_once(generation):
            with negotiate(generation) as result:
                self.assertIsNotNone(result)
                demand.append(result[0])
                yield result

        async def clock():
            while True:
                await bridge.wait_for_graph()
                bridge.tick()
                if playback is not None:
                    with suppress(BlockingIOError):
                        os.write(playback, SILENCE)

        with (FleetAudio('synthetic') as bridge, ExitStack() as mic_app, ExitStack() as speaker_app,
              patch.object(self.client, 'audio_demand', negotiate_once)):
            await trial.ready(bridge)
            pump = asyncio.create_task(clock())
            attempt = endpoint.join(self.client, self.remote, mic=bridge.mic_node, speaker=bridge.speaker_node,
                                    ready=lambda: loop.call_soon_threadsafe(ready.set),
                                    captions=Mock(send=lambda role, *_: tapped[role].set()))
            session = asyncio.create_task(asyncio.to_thread(asyncio.run, attempt))
            try:
                await asyncio.wait_for(ready.wait(), 4)
                await self.expect_streams(session)
                self.assertEqual(set(self.service.roles.snapshot()), {('mic', None), ('speaker', None)})
                self.assertFalse(any(event.is_set() for event in tapped.values()))
                playback = await self.open_app(speaker_app, 'speaker')
                await self.expect_streams(session, 'speaker')
                self.assertTrue(await asyncio.to_thread(tapped['speaker'].wait, 2))
                self.assertFalse(tapped['mic'].is_set())
                await self.open_app(mic_app, 'mic')
                await self.expect_streams(session, 'mic', 'speaker')
                self.assertTrue(await asyncio.to_thread(tapped['mic'].wait, 2))
                playback = None
                speaker_app.close()
                await self.expect_streams(session, 'mic')
                mic_app.close()
                await self.expect_streams(session)
                tapped['mic'].clear()
                await self.open_app(mic_app, 'mic')
                await self.expect_streams(session, 'mic')
                self.assertTrue(await asyncio.to_thread(tapped['mic'].wait, 2))
                peer, = demand
                endpoint._shutdown(peer)
                with self.assertRaises((ConnectionError, EOFError)):
                    await asyncio.wait_for(session, 2)
                self.assertEqual(await self.pw('pw-link', self.remote, '-l'), '')
            finally:
                pump.cancel()
                if not session.done():
                    await self.service.close()
                await asyncio.gather(pump, session, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
