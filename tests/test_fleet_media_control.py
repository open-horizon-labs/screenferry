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
