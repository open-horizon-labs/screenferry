"""Audio application demand, with synthetic graphs and isolated loopback TLS only."""
import asyncio
from contextlib import ExitStack
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_endpoint_trial as trial
import test_fleet_tailnet as tailnet
import fleet_audio_demand as demand
import fleet_endpoint as endpoint
import fleet_pipewire
from fleet_audio import SILENCE


REMOTE = fleet_pipewire.remote_name('desk')


def row(key, kind, props, **info):
    return dict(id=key, type='PipeWire:Interface:' + kind,
                info=dict(props={'object.serial': 100 + key, **props}, **info))


def node(key, name, media, state='running', **props):
    return row(key, 'Node', {'node.name': name, 'media.class': media, **props}, state=state)


def port(key, owner, name, direction):
    return row(key, 'Port', {'node.id': owner, 'port.name': name, 'port.direction': direction})


def link(key, source, sink, state='active'):
    return row(key, 'Link', {}, state=state, **{'output-node-id': source, 'output-port-id': source + 10,
                                             'input-node-id': sink, 'input-port-id': sink + 10})


class ApplicationDemand(unittest.TestCase):
    def setUp(self):
        self.graph = endpoint._Graph()
        self.graph.apply([
            row(21, 'Client', {'application.process.id': 501}),
            row(22, 'Client', {'application.process.id': 502}),
            node(1, REMOTE + '.mic', 'Audio/Source', **{'node.virtual': True, 'client.id': 21}),
            node(2, REMOTE + '.speaker', 'Audio/Sink', **{'node.virtual': True, 'client.id': 22}),
            port(11, 1, 'capture_MONO', 'out'), port(12, 2, 'playback_MONO', 'in'),
            node(3, 'meeting', 'Stream/Input/Audio'), port(13, 3, 'input_MONO', 'in'),
            node(4, 'music', 'Stream/Output/Audio'), port(14, 4, 'output_MONO', 'out'),
        ])
        self.pins = {'mic': demand._pin(self.graph, REMOTE, 'mic', 501),
                     'speaker': demand._pin(self.graph, REMOTE, 'speaker', 502)}

    def test_only_selected_direct_active_application_links_count(self):
        def update(*rows):
            self.graph.apply(rows)
            return demand._mask(self.graph, self.pins)

        self.assertEqual(update(link(31, 1, 2), link(32, 3, 1), link(33, 2, 4)), 0)
        self.assertEqual(update(link(34, 1, 3, 'paused'), link(35, 4, 2)), 2)
        self.assertEqual(update(link(34, 1, 3)), 3)
        self.assertEqual(demand._mask(self.graph, {'mic': self.pins['mic']}), 1)
        self.assertEqual(update(node(4, 'music', 'Stream/Output/Audio', 'idle')), 1)
        self.assertEqual(update(port(13, 99, 'input_MONO', 'in')), 0)
        self.assertEqual(update(port(13, 3, 'input_MONO', 'in')), 1)
        self.assertEqual(update({'id': 34}), 0)

    def test_probe_monitor_loopback_and_guest_codec_are_not_application_demand(self):
        self.graph.apply([link(31, 1, 3), link(32, 4, 2),
                          node(4, REMOTE + '.windows.guest', 'Stream/Output/Audio'),
                          row(23, 'Client', {'application.process.binary': 'qemu-system-x86_64'})])
        for name, props in [('probe', {}), ('input.loopback-1', {}), ('meter', {'resample.peaks': True}),
                            ('app', {'stream.capture.sink': True}), ('app', {'media.role': 'Monitor'}),
                            ('app', {'client.id': 23})]:
            with self.subTest(name=name, props=props):
                self.graph.apply([node(3, name, 'Stream/Input/Audio', **props)])
                self.assertEqual(demand._mask(self.graph, self.pins), 0)

    def test_wrong_owner_and_reused_ids_fail_closed(self):
        with self.assertRaises(BrokenPipeError):
            demand._pin(self.graph, REMOTE, 'mic', 502)
        with self.assertRaises(BrokenPipeError):
            self.graph.apply([row(21, 'Client', {'application.process.id': 501, 'object.serial': 999})])
        with self.assertRaises(BrokenPipeError):
            self.graph.apply([{'id': 11}, port(11, 1, 'capture_MONO', 'out')])


@unittest.skipUnless(all(shutil.which(t) for t in ('pipewire', 'pw-dump', 'pw-cat', 'pw-link', 'stdbuf', 'openssl')),
                     'requires private PipeWire and TLS utilities')
class DemandProtocol(unittest.IsolatedAsyncioTestCase):
    localapi = tailnet.TailnetTests.localapi
    send = tailnet.TailnetTests.send
    denied = tailnet.TailnetTests.denied
    asyncTearDown = tailnet.TailnetTests.asyncTearDown

    async def asyncSetUp(self):
        await tailnet.TailnetTests.asyncSetUp(self)
        await self.enterAsyncContext(trial.graph('desk'))

    async def grant(self):
        reader, control = await self.send('TAILNET MEDIA1 desk linux mic')
        reply = await asyncio.wait_for(reader.readline(), 2)
        self.assertRegex(reply, rb'^GRANTED [1-9][0-9]*\n$')
        return reader, control, int(reply.split()[1])

    async def test_preview_and_unbound_requests_never_start_audio(self):
        reader, _ = await self.send('TAILNET MEDIA1 desk linux')
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'ROLES mic,speaker\n')
        for suffix in ('', ' 0', ' 1', ' 01', ' 1 mic'):
            await self.denied('TAILNET DEMAND1 desk linux' + suffix)
        self.assertFalse(self.service.media.endpoint_pids())
        self.assertFalse(self.service.roles.snapshot())

    async def test_live_private_graph_changes_and_generation_bound_disconnect(self):
        async with asyncio.timeout(5):
            _, control, generation = await self.grant()
            request = f'TAILNET DEMAND1 desk linux {generation}'
            await self.denied(request, tailnet.PHONE)
            await self.denied(f'TAILNET DEMAND1 desk linux {generation + 1}')
            await self.denied(f'TAILNET DEMAND1 desk windows {generation}')
            demand_rx, _ = await self.send(request)
            self.assertEqual(await demand_rx.readexactly(1), b'0')
            await self.denied(request)
            with ExitStack() as streams:
                await endpoint._stream(streams, endpoint._environment(REMOTE), 'meeting', 'mic')
                while b'meeting:input_MONO' not in await asyncio.to_thread(
                        subprocess.check_output, ['pw-link', '-r', REMOTE, '-i'], timeout=1):
                    await asyncio.sleep(.01)
                for option, expected in [(fleet_pipewire.link_option(), b'1'), ('-d', b'0')]:
                    await asyncio.to_thread(subprocess.run, ['pw-link', '-r', REMOTE, option,
                                            REMOTE + '.mic:capture_MONO', 'meeting:input_MONO'],
                                            check=True, timeout=1)
                    self.assertEqual(await demand_rx.readexactly(1), expected)
            control.close()
            self.assertEqual(await demand_rx.read(), b'')
            await self.denied(request)

    async def test_missing_monitor_cannot_downgrade_an_admitted_share(self):
        reader, _, generation = await self.grant()
        with patch.object(demand, '_child', side_effect=FileNotFoundError):
            rx, _ = await self.send(f'TAILNET DEMAND1 desk linux {generation}')
            self.assertEqual(await asyncio.wait_for(rx.read(), 1), b'!')
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')

    async def test_idle_mic_discards_decoder_tail_and_demand_eof_stops_the_grant(self):
        async with asyncio.timeout(3):
            reader, _, generation = await self.grant()
            rx, demand_tx = await self.send(f'TAILNET DEMAND1 desk linux {generation}')
            self.assertEqual(await rx.readexactly(1), b'0')
            lane, tx = await self.send(f'TAILNET AUX1 desk linux {generation} mic')
            self.assertEqual(await lane.readline(), b'AUX1 OK\n')
            audio = self.service.media._audio
            submitted = asyncio.Queue()
            submit = audio.submit

            def capture(frame):
                if not submit(frame):
                    return False
                submitted.put_nowait(frame.payload)
                return True

            with patch.object(audio, 'submit', capture):
                tx.write(struct.pack('!QI', time.monotonic_ns() // 1000, len(SILENCE)) + b'x' * len(SILENCE))
                self.assertEqual(await submitted.get(), SILENCE)
            demand_tx.close()
            self.assertEqual(await reader.read(), b'')
            self.assertFalse(self.service.roles.snapshot())

    async def test_unexpected_client_input_revokes_media_and_stops_demand(self):
        reader, _, generation = await self.grant()
        rx, tx = await self.send(f'TAILNET DEMAND1 desk linux {generation}')
        self.assertEqual(await asyncio.wait_for(rx.readexactly(1), 1), b'0')
        tx.write(b'1')
        self.assertEqual(await asyncio.wait_for(rx.read(), 1), b'')
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
