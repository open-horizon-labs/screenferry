"""Desktop media control over private PipeWire graphs and loopback TLS only."""
import asyncio
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fleet_endpoint as endpoint
import fleet_pipewire

try:
    from gi.repository import GLib
    import fleet_media_control as control
except ImportError:
    GLib = None


# Only the subprocess needs this equivalent of the test server's loopback patch.
LOOPBACK = '''
import ipaddress, runpy, socket, sys
sys.path.insert(0, sys.argv.pop(1))
import fleet_tailnet
fleet_tailnet._INTERFACE = b'lo'
fleet_tailnet._NETWORK = ipaddress.IPv4Network('127.0.0.0/8')
socket.gethostbyname = lambda _: '127.0.0.1'
runpy.run_module('fleet_media_control', run_name='__main__')
'''


# One synthetic leveler is available. A second attempt to open one fails,
# so the last acknowledgement also verifies the previous disable took effect.
ONE_LEVELER = '''
import types
class Leveler:
    available = True

    def __init__(self):
        if not self.available:
            raise OSError('processor unavailable')
        Leveler.available = False
        self.reset()

    def reset(self):
        self.tail = bytes(480)

    def process(self, pcm):
        frame = self.tail + pcm[:-480]
        self.tail = pcm[-480:]
        return frame

    def close(self):
        self.reset()

sys.modules['call_memory.live.fleet_voice'] = types.SimpleNamespace(VoiceBoost=Leveler)
'''

WITH_LEVELER = LOOPBACK.replace('runpy.run_module', ONE_LEVELER + 'runpy.run_module')


@unittest.skipUnless(GLib, 'requires GLib')
class CaptionControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_child_handoff_bound_to_live_selected_audio(self):
        script = '''
import asyncio, runpy, sys
sys.path.insert(0, sys.argv.pop(1))
import fleet_endpoint
async def synthetic(*args, ready, captions, **kwargs):
    ready()
    while True:
        captions.send('mic', fleet_endpoint._now_us(), b'm' * 1920)
        await asyncio.sleep(.02)
fleet_endpoint.join = synthetic
runpy.run_module('fleet_media_control', run_name='__main__')
'''
        command = (sys.executable, '-B', '-c', script, str(Path(control.__file__).parent))
        self.enterContext(patch.object(control, '_COMMAND', command))
        client = control.Tailnet(endpoint.tailnet.NAME, 'desk', 'windows')
        controller = control.MediaController(client)
        self.addCleanup(controller.close)
        events = []

        async def wait_for(count):
            async with asyncio.timeout(3):
                while len(events) < count:
                    GLib.MainContext.default().iteration(False)
                    await asyncio.sleep(.01)

        selected = {'mic': dict(name='synthetic', identity='graph:port')}
        controller.start('synthetic', selected, lambda: events.append('live'), events.append)
        with self.assertRaises(RuntimeError):
            controller.open_captions(('mic',))
        await wait_for(1)
        self.assertEqual(events, ['live'])
        for roles in ((), ('camera',), ('speaker',), ('speaker', 'mic'), ('mic', 'mic')):
            with self.subTest(roles=roles), self.assertRaises(RuntimeError):
                controller.open_captions(roles)
        for _ in range(2):
            with controller.open_captions(('mic',)) as reader:
                self.assertTrue(reader.getblocking())
                self.assertEqual(reader.type, socket.SOCK_SEQPACKET)
                reader.settimeout(2)
                self.assertEqual(await asyncio.to_thread(reader.recv, 2048), b'M' + b'm' * 1920)
        with controller.open_captions(('mic',)) as pending:
            controller.stop()
            with self.assertRaises(RuntimeError):
                controller.open_captions(('mic',))
            await wait_for(2)
            self.assertEqual(events, ['live', None])
            pending.setblocking(False)
            # A packet may have crossed before stop. The reaped child must leave EOF.
            while packet := pending.recv(2048):
                self.assertEqual(packet, b'M' + b'm' * 1920)


@unittest.skipUnless(GLib and all(shutil.which(t) for t in ('pipewire', 'pw-dump', 'pw-cat', 'pw-link',
                                                            'stdbuf', 'openssl')), 'needs GLib and PipeWire')
class MediaControlTests(unittest.IsolatedAsyncioTestCase):
    localapi = endpoint.EndpointIntegration.localapi
    asyncTearDown = endpoint.EndpointIntegration.asyncTearDown
    released = endpoint.EndpointIntegration.released

    async def asyncSetUp(self):
        await endpoint.EndpointIntegration.asyncSetUp(self)
        command = (sys.executable, '-B', '-c', LOOPBACK, str(Path(control.__file__).parent))
        self.enterContext(patch.object(control, '_COMMAND', command))
        self.controller = control.MediaController(self.client)
        self.addCleanup(self.controller.close)

    async def until(self, predicate, bridge=None):
        context = GLib.MainContext.default()
        async with asyncio.timeout(5):
            while not predicate():
                context.iteration(False)
                if bridge:
                    bridge.tick()  # Synthetic input clock; real hardware supplies its own.
                await asyncio.sleep(.02)

    async def select(self, *roles):
        result = []
        self.controller.scan(self.remote, result.append)
        await self.until(lambda: result)
        self.assertFalse(self.service.roles.snapshot())
        return {role: result[0][role][0] for role in roles}

    async def test_child_requests_only_the_selected_windows_role(self):
        requests = []

        async def deny(reader, writer):
            requests.append(await reader.readline())
            writer.close()
            await writer.wait_closed()

        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self.settings['cert_file'], self.settings['key_file'])
        listener = await self.enterAsyncContext(await asyncio.start_server(deny, '127.0.0.1', 0, ssl=tls))
        client = control.Tailnet(self.client.host, 'guest', 'windows', listener.sockets[0].getsockname()[1])
        controller = control.MediaController(client)
        self.addCleanup(controller.close)
        events = []
        with endpoint.FleetAudio('synthetic') as bridge:
            await endpoint.trial.ready(bridge)
            selected = await self.select('speaker')
            controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            await self.until(lambda: events)
        self.assertEqual(len(events), 1)
        self.assertIn('denied', events[0])
        self.assertEqual(requests, [b'TAILNET MEDIA1 guest windows speaker\n'])

    async def test_unreachable_workspace_reports_host_not_device_error(self):
        with socket.socket() as unavailable, endpoint.FleetAudio('synthetic') as bridge:
            unavailable.bind(('127.0.0.1', 0))  # Reserve a port without listening.
            await endpoint.trial.ready(bridge)
            selected = await self.select('speaker')
            self.client.port = unavailable.getsockname()[1]
            events = []
            self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            await self.until(lambda: events)
            self.assertIn('Tailscale', events[0])

    async def test_child_sends_only_safe_bounded_failure_reasons(self):
        for failure, hint in (
                ("TimeoutError(detail)", 'timed out'),
                ("subprocess.CalledProcessError(1, ['pw-link', detail])", 'PipeWire'),
                ("FileNotFoundError(2, detail, 'gst-launch-1.0')", 'GStreamer'),
                ("TimeoutError('PipeWire camera stream did not start')", 'GStreamer'),
                ("asyncio.IncompleteReadError(b'', 10)", 'GStreamer'),
                ("asyncio.LimitOverrunError(detail, 100)", 'Invalid'),
                ("ValueError(detail)", 'Invalid'),
                ("EOFError(detail)", 'closed')):
            script = f'''
import asyncio, runpy, subprocess, sys
sys.path.insert(0, sys.argv.pop(1))
import fleet_endpoint
async def fail(*args, **kwargs):
    detail = 'private-value\\n' * 1000
    raise {failure}
fleet_endpoint.join = fail
runpy.run_module('fleet_media_control', run_name='__main__')
'''
            command = (sys.executable, '-B', '-c', script, str(Path(control.__file__).parent))
            with self.subTest(failure=failure), patch.object(control, '_COMMAND', command):
                events = []
                selected = {'speaker': dict(name='synthetic', identity='graph:port')}
                self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
                await self.until(lambda: events)
                reason, = events
                self.assertIn(hint, reason)
                self.assertNotIn('private-value', reason)
                self.assertNotIn('\n', reason)
                self.assertLess(len(reason.encode()), 512)

    async def test_live_boost_confirmation_and_failure_keep_speaker_share(self):
        await self.check_live_boost('speaker')

    async def test_live_boost_failure_keeps_duplex_audio(self):
        await self.check_live_boost('mic', 'speaker')

    async def check_live_boost(self, *selected_roles):
        command = (sys.executable, '-B', '-c', WITH_LEVELER, str(Path(control.__file__).parent))
        events, replies = [], []

        def acknowledged(ok):
            self.assertTrue(GLib.MainContext.default().is_owner())
            replies.append(ok)

        with patch.object(control, '_COMMAND', command), endpoint.FleetAudio('synthetic') as bridge:
            await endpoint.trial.ready(bridge)
            selected = await self.select(*selected_roles)
            self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            self.controller.set_voice_boost(True, acknowledged)
            await self.until(lambda: events and replies, bridge)
            self.assertEqual(events, ['live'])
            self.assertEqual(replies, [False])
            roles = self.service.roles.snapshot()
            self.assertEqual(set(roles), {(role, None) for role in selected_roles})
            for enabled, expected in ((True, True), (False, True), (True, False)):
                replies.clear()
                self.controller.set_voice_boost(enabled, acknowledged)
                await self.until(lambda: replies, bridge)
                self.assertEqual(replies, [expected])
                self.assertEqual(self.service.roles.snapshot(), roles)
                self.assertEqual(events, ['live'])
            if 'mic' in selected:
                await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.host, fleet_pipewire.link_option(),
                                        self.host + '.mic:capture_MONO', self.host + '.speaker:playback_MONO'],
                                        timeout=1, check=True)
                count, span, _ = await asyncio.wait_for(endpoint.trial.markers(bridge, 25), 2)
                self.assertGreaterEqual(count, span * .8)
            self.controller.stop()
            await self.until(lambda: len(events) == 2)
            self.assertEqual(events, ['live', None])
            await self.released()

    async def test_mic_only_explicitly_refuses_live_boost(self):
        command = (sys.executable, '-B', '-c', WITH_LEVELER, str(Path(control.__file__).parent))
        events, replies = [], []
        # Refusal must arrive without waiting for an unanswered subprocess command.
        with patch.object(control, '_COMMAND', command), patch.object(control, '_VOICE_TIMEOUT_MS', 10_000), \
                endpoint.FleetAudio('synthetic') as bridge:
            await endpoint.trial.ready(bridge)
            selected = await self.select('mic')
            self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            await self.until(lambda: events, bridge)
            roles = self.service.roles.snapshot()
            self.assertEqual(set(roles), {('mic', None)})
            self.controller.set_voice_boost(True, replies.append)
            await self.until(lambda: replies, bridge)
            self.assertEqual(replies, [False])
            self.assertEqual(events, ['live'])
            self.assertEqual(self.service.roles.snapshot(), roles)
            self.controller.stop()
            await self.until(lambda: len(events) == 2)
            self.assertEqual(events, ['live', None])
            await self.released()

    async def test_unresponsive_voice_control_times_out_without_stopping_share(self):
        script = '''
import asyncio, runpy, sys
sys.path.insert(0, sys.argv.pop(1))
import fleet_endpoint
async def unresponsive(*args, ready, **kwargs):
    ready()
    await asyncio.Future()
fleet_endpoint.join = unresponsive
runpy.run_module('fleet_media_control', run_name='__main__')
'''
        command = (sys.executable, '-B', '-c', script, str(Path(control.__file__).parent))
        events, replies = [], []
        with patch.object(control, '_COMMAND', command), patch.object(control, '_VOICE_TIMEOUT_MS', 50):
            selected = {'speaker': dict(name='synthetic', identity='graph:port')}
            self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            await self.until(lambda: events)
            self.controller.set_voice_boost(True, replies.append)
            await self.until(lambda: replies)
            self.assertEqual(replies, [False])
            self.assertEqual(events, ['live'])
            self.controller.stop()
            await self.until(lambda: len(events) == 2)
            self.assertEqual(events, ['live', None])

    async def test_stop_then_rejoin_and_lose_node(self):
        events = []
        with endpoint.FleetAudio('synthetic') as bridge:
            await endpoint.trial.ready(bridge)
            selected = await self.select('mic', 'speaker')
            self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            await self.until(lambda: events, bridge)
            self.assertEqual(events, ['live'])
            await asyncio.to_thread(subprocess.run, ['pw-link', '-r', self.host, fleet_pipewire.link_option(),
                                    self.host + '.mic:capture_MONO', self.host + '.speaker:playback_MONO'],
                                    timeout=1, check=True)
            count, span, _ = await asyncio.wait_for(endpoint.trial.markers(bridge, 50), 2)
            self.assertGreaterEqual(count, span * .8)
            self.controller.stop()
            await self.until(lambda: len(events) == 2)
            self.assertEqual(events, ['live', None])
            await self.released()
            selected = await self.select('speaker')
            self.controller.start(self.remote, selected, lambda: events.append('speaker'), events.append)
            await self.until(lambda: len(events) == 3, bridge)
            self.assertEqual(set(self.service.roles.snapshot()), {('speaker', None)})
        await self.until(lambda: len(events) == 4)
        await self.released()
        self.assertEqual(events[2], 'speaker')
        self.assertIn('PipeWire', events[3])

    async def test_close_during_start_cannot_publish_or_notify_destroyed_window(self):
        events = []
        with endpoint.FleetAudio('synthetic') as bridge:
            await endpoint.trial.ready(bridge)
            selected = await self.select('mic')
            self.requests.clear()  # The availability query already verified membership.
            self.controller.start(self.remote, selected, lambda: events.append('live'), events.append)
            self.controller.close()
            await self.until(lambda: self.controller._active is None)
            self.assertEqual(events, [])
            self.assertFalse(any('whois' in path for path in self.requests))
            self.assertFalse(self.service.roles.snapshot())
