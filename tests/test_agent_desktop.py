"""uv run --with mcp==1.30.0 --with 'pillow>=11.3' python -m unittest discover -s tests -p test_agent_desktop.py"""
import asyncio
import base64
from contextlib import asynccontextmanager
import importlib.util
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_agent_linux as linux
import test_fleet_service as fleet
import fleet_workspace


# The paired client accepts only private fleet IPs on a fixed port. Redirect
# its dial, not the TLS handshake, profile reader or MCP entry point.
_LOOPBACK = '''
import os, runpy, socket, sys
port = int(sys.argv.pop(1))
connect = socket.create_connection
socket.create_connection = lambda address, timeout: connect(('127.0.0.1', port), timeout)
sys.argv.pop(0)
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name='__main__')
'''

# Use one still per request in place of the Hyprland video encoder. The
# workspace must pass the viewer's input selection to this separate sender.
_VIEWER_SENDER = '''
import os, socket, subprocess
with socket.socket(socket.AF_UNIX) as peer:
    device = os.environ['SCREENFERRY_FLEET_DEVICE']
    peer.connect(os.environ['XDG_RUNTIME_DIR'] + '/daylight-display/wifi-' + device + '.sock')
    peer.sendall(os.environ['SCREENFERRY_FLEET_INPUT'].encode() + b'\\n')
    while peer.recv(1):
        png = subprocess.check_output(['grim', '-o', 'HEADLESS-1', '-'])
        peer.sendall(len(png).to_bytes(4, 'big') + png)
'''


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'Run with the agent MCP script dependencies')
@unittest.skipIf(getattr(linux.LinuxAgentTests, '__unittest_skip__', False), 'Needs private Sway and AT-SPI')
class AgentDesktop(unittest.IsolatedAsyncioTestCase):
    setUp = linux.LinuxAgentTests.setUp
    launch = linux.LinuxAgentTests.launch
    compositor = linux.LinuxAgentTests.compositor
    ask = linux.LinuxAgentTests.ask
    enroll = fleet.FleetTests.enroll
    send = fleet.FleetTests.send
    ready = fleet.FleetTests.ready

    async def asyncSetUp(self):
        self.root = Path(self.env['XDG_RUNTIME_DIR'])
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        # Only the Hyprland/logind lookup is replaced. ACCESS1 must launch the
        # installed system Python provider against this test's own bus and seat.
        self.enterContext(patch.object(fleet_workspace, 'discover', return_value=self.env))
        sender = self.root / 'sender.py'
        sender.write_text(_VIEWER_SENDER)
        self.enterContext(patch.object(fleet_workspace, '_SENDER', sender))
        self.config = fleet.Config(dict(address='100.80.0.7', workspace='desk', accessibility={'linux': True},
                                        linux=dict(session_id='test', signature='fixture', pid=123, start_ticks=456)),
                                   self.root)
        self.profile = self.enroll('agent', 'linux', ['accessibility', 'screenshot'])
        self.viewer = self.enroll('viewer', 'linux', ['display', 'keyboard'])
        await fleet.FleetTests.start_service(self)

    @asynccontextmanager
    async def desktop(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        port = self.server.sockets[0].getsockname()[1]
        params = StdioServerParameters(command=sys.executable, args=[
            '-I', '-c', _LOOPBACK, str(port), str(linux.AGENT.with_name('agent_mcp.py')),
            '--profile', str(self.root / 'agent.json')])
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()

            async def call(tool, **args):
                result = await client.call_tool(tool, args)
                self.assertFalse(result.isError, result.content)
                self.assertTrue(all(item.type == 'text' for item in result.content))
                return result.structuredContent

            yield client, call

    async def attach_viewer(self):
        denied, _ = await self.send(self.viewer, 'ACCESS1', 'desk linux')
        self.assertEqual(await denied.readline(), b'DENIED\n')
        control, writer = await self.ready(self.viewer)
        writer.write(b'REQUEST\n')
        command, ticket = (await control.readline()).decode().split()
        self.assertEqual(command, 'START')
        reader, data = await self.send(self.viewer, 'DATA', ticket + ' PRIVATE')
        self.assertEqual(await reader.readline(), b'OK\n')
        self.assertEqual(await reader.readline(), b'keyboard\n')
        self.assertTrue(self.service.roles.selected('keyboard', self.viewer['key']))
        return reader, data

    async def observe(self, reader, data):
        data.write(b'?')
        size = int.from_bytes(await reader.readexactly(4), 'big')
        return self.dimensions(await reader.readexactly(size))

    def dimensions(self, image):
        self.assertEqual(image[:8], b'\x89PNG\r\n\x1a\n')
        return struct.unpack('>II', image[16:24])

    def form_dimensions(self):
        tree = subprocess.check_output(['swaymsg', '-rt', 'get_tree'], env=self.env)
        pending = [json.loads(tree)]
        while pending:
            node = pending.pop()
            if node.get('pid') and node['name'] == 'Form':
                rect = node['window_rect']
                return rect['width'], rect['height']
            pending.extend(node['nodes'])
        self.fail('Form is not mapped on the disposable seat')

    @unittest.skipUnless(shutil.which('tesseract', path='/usr/bin'), 'Needs local Tesseract')
    async def test_stdio_click_text_on_native_button(self):
        async with asyncio.timeout(20), self.desktop() as (_, call):
            windows = (await call('list_windows'))['windows']
            form = dict(window_id=next(w['window_id'] for w in windows if w['name'] == 'Form'))
            tree = await call('inspect_window', **form)
            entry = next(e for e in tree['elements'] if e['name'] == 'Input')
            button = next(e for e in tree['elements'] if e['name'] == 'Apply')
            # Press copies the entry to the button. Replace the entry so the
            # rendered label occurs once and a second press is observable.
            await call('set_value', element_id=entry['element_id'], value='Continue')
            await call('press', element_id=button['element_id'])
            await call('wait_for', **form, role='button', name='Continue')
            await call('set_value', element_id=entry['element_id'], value='Done')
            await call('wait_for', **form, role='textbox', value='Done')

            reading = await call('read_text', **form)
            shot = reading['screenshot']
            self.assertEqual(shot['window_id'], form['window_id'])
            self.assertTrue(shot['clickable'])
            self.assertEqual((shot['width'], shot['height']), self.form_dimensions())
            ocr = reading['ocr']
            self.assertFalse(ocr['truncated'])
            self.assertIn('Continue', [line['text'] for line in ocr['lines']])
            line, = [line for line in ocr['lines'] if line['text'] == 'Continue']
            (x, y, width, height, confidence), = line['words']
            self.assertTrue(0 <= x < x + width <= shot['width'])
            self.assertTrue(0 <= y < y + height <= shot['height'])
            self.assertGreater(confidence, 0)

            await call('click_text', **form, screenshot_id=shot['screenshot_id'], text='Continue')
            result = await call('wait_for', **form, role='button', name='Done')
            self.assertEqual(result['element']['element_id'], button['element_id'])

    async def test_stdio_accessibility_without_video_and_independent_viewer(self):
        grant = self.config.directory / self.profile['key']
        async with asyncio.timeout(20), self.desktop() as (client, call):
            windows = {w['name']: w['window_id'] for w in (await call('list_windows'))['windows']}
            self.assertEqual(set(windows), {'Form', 'Other'})
            form = dict(window_id=windows['Form'])
            tree = await call('inspect_window', **form)
            self.assertNotIn('ocr', tree)
            self.assertNotIn('screenshot', tree)
            self.assertNotIn('not-for-agents', str(tree))
            entry = next(e for e in tree['elements'] if e['name'] == 'Input')
            self.assertEqual(entry['value'], 'initial')
            button, = (await call('find', **form, name='Apply', role='button', enabled=True))['elements']
            text = 'Reçu'
            await call('set_value', element_id=entry['element_id'], value=text)
            await call('press', element_id=button['element_id'])
            result = await call('wait_for', **form, role='button', name=text)
            self.assertEqual(result['element']['element_id'], button['element_id'])
            await call('set_value', element_id=entry['element_id'], value='Clicked')
            shot = await client.call_tool('screenshot', form)
            self.assertFalse(shot.isError, shot.content)
            image, metadata = shot.content
            self.assertEqual((image.type, image.mimeType), ('image', 'image/png'))
            window_size = self.dimensions(base64.b64decode(image.data, validate=True))
            self.assertEqual(window_size, self.form_dimensions())
            click = dict(**form, screenshot_id=json.loads(metadata.text)['screenshot_id'], x=12, y=12)
            await call('click', **click)
            await call('wait_for', **form, role='button', name='Clicked')
            self.assertTrue((await client.call_tool('click', click)).isError)
            region = dict(x=13, y=21, width=96, height=48)
            crop = await client.call_tool('screenshot', dict(**form, region=region))
            self.assertFalse(crop.isError, crop.content)
            image, _ = crop.content
            self.assertEqual(self.dimensions(base64.b64decode(image.data, validate=True)), (96, 48))
            metadata = crop.structuredContent
            self.assertEqual((metadata['origin_x'], metadata['origin_y']), (13, 21))
            self.assertEqual((metadata['width'], metadata['height']), (96, 48))
            self.assertFalse(self.service.controls)
            self.assertFalse(self.service.screens)
            self.assertEqual({r for r, _ in self.service.roles.snapshot()}, {'accessibility', 'screenshot'})

            viewer = await self.attach_viewer()
            screen = await self.observe(*viewer)
            self.assertLess(window_size[0], screen[0])
            self.assertLess(window_size[1], screen[1])
            # The original IDs still work with an independently authorized viewer.
            await call('set_value', element_id=entry['element_id'], value='Attached')
            await call('wait_for', **form, role='textbox', value='Attached')
            grant.write_text(json.dumps(dict(self.profile, roles=['accessibility'])))
            self.service.grants = self.config.grants()
            self.assertTrue((await client.call_tool('screenshot', form)).isError)

        # Reconnect with the unchanged client profile. The host, not the tool
        # list, decides whether a fresh window ID is eligible for capture.
        async with asyncio.timeout(10), self.desktop() as (client, _):
            listing = await client.call_tool('list_windows', {})
            form = dict(window_id=next(w['window_id'] for w in listing.structuredContent['windows']
                                       if w['name'] == 'Form'))
            self.assertTrue((await client.call_tool('screenshot', form)).isError)
            tree = await client.call_tool('inspect_window', form)
            self.assertIn('Attached', [e.get('value') for e in tree.structuredContent['elements']])
            entry = next(e for e in tree.structuredContent['elements'] if e['name'] == 'Input')
            grant.unlink()
            # No grant refresh: the next write must already be fenced, not
            # merely lose its acknowledgement after reaching the application.
            result = await client.call_tool('set_value', {'element_id': entry['element_id'], 'value': 'Revoked'})
            self.assertTrue(result.isError)
            self.assertEqual(linux.LinuxAgentTests.find(self, 'Input')['value'], 'Attached')
            self.assertTrue((await client.call_tool('list_windows', {})).isError)
            self.assertEqual(await self.observe(*viewer), screen)
            self.assertEqual({r for r, _ in self.service.roles.snapshot()}, {'display', 'keyboard'})
