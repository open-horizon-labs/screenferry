"""Run with: uv run --with mcp==1.30.0 --with 'pillow>=11.3' python -m unittest discover -s tests -p test_agent_api.py"""
import asyncio
import importlib.util
import json
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import agent_api as api
from fleet_client import read_profile
from fleet_config import Config
from fleet_service import Service


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_requests_never_reach_native_code(self):
        native = AsyncMock()
        for request in [dict(op='shell'), dict(op='set_value', element_id='a'),
                        dict(op='press', element_id='x', command='other'),
                        dict(op='set_value', element_id='a', value='\ud800'),
                        dict(op='set_value', element_id='a', value='x' * 4097),
                        dict(op='inspect_window', window_id='x', limit=True),
                        dict(op='wait_for', window_id='x', role='button', timeout_ms=30001),
                        dict(op='find', window_id='x'), dict(op='press', element_id=['a'])]:
            with self.subTest(request=request):
                self.assertIn('error', await api.execute(request, {'accessibility'}, native))
        click = dict(op='click', window_id='a', screenshot_id='s', x=0, y=1)
        for values in [dict(x=True), dict(y=-1), dict(x=32768), dict(y=0.5), dict(screenshot_id='')]:
            self.assertIn('error', await api.execute(click | values, {'accessibility', 'screenshot'}, native))
        self.assertIn('error', await api.execute(click, {'accessibility'}, native))
        for request, roles in [(dict(op='screenshot', window_id='a'), {'accessibility'}),
                               (dict(op='list_windows'), {'display', 'mouse', 'keyboard'})]:
            self.assertIn('error', await api.execute(request, roles, native))
        native.assert_not_awaited()

    async def test_wait_cannot_report_absence_for_a_partial_or_inaccessible_tree(self):
        req = dict(op='wait_for', window_id='w', name='Confirm', present=False, timeout_ms=10)
        for reply in [dict(elements=[], truncated=True), {'error': 'window closed'}]:
            result = await api.execute(req, {'accessibility'}, AsyncMock(return_value=reply))
            self.assertIn('error', result)
        result = await api.execute(req, {'accessibility'}, AsyncMock(return_value=dict(elements=[], truncated=False)))
        self.assertEqual(result, {'present': False})

    async def test_wait_rechecks_state_without_conflating_missing_and_disabled(self):
        req = dict(op='wait_for', window_id='w', name='Continue', enabled=False)
        target = dict(name='Continue', enabled=False, element_id='button2')
        missing = dict(elements=[dict(name='Continue')], truncated=False)
        found = dict(elements=[target], truncated=False)
        provider = AsyncMock(side_effect=[missing, found])
        result = await api.execute(req, {'accessibility'}, provider)
        self.assertEqual(result['element'], target)
        provider = AsyncMock(side_effect=[missing, found])
        result = await api.execute(dict(req, timeout_ms=1), {'accessibility'}, provider)
        self.assertIn('Timed out', result['error'])
        provider.assert_awaited_once()

    def test_no_ambient_session_or_peer_chosen_command(self):
        with self.assertRaises(PermissionError):
            api._command('linux', True)
        with self.assertRaises(ValueError):
            api._command('macos', '-oProxyCommand=unexpected')
        self.assertEqual(api._command('macos', 'guest')[-1], '.local/bin/screenferry-serve --accessibility')
        self.assertEqual(api._command('windows', 'guest')[-1], 'screenferry-accessibility')


# A subprocess boundary to exercise framing, opaque handles and lost acknowledgements
# without acting on the test runner's desktop. Native tests use real controls separately.
_PROVIDER = '''
import json, sys
value = 'before'
for line in sys.stdin:
    q = json.loads(line)
    op = q['op']
    if op == 'list_windows':
        r = {'windows': [{'window_id':'w1', 'name':'Editor', 'app':'Sample'}]}
    elif op == 'inspect_window' and q['window_id'] == 'nested':
        r = {'truncated': False, 'elements': [dict(role='window', name='Browser'), dict(role='pane', name='Display')]}
    elif op == 'inspect_window':
        r = {'truncated': False, 'elements': [dict(window_id='w1', element_id=i, role='textbox',
            name='Address', depth=1, enabled=True, value=v, actions=['set_value'])
            for i,v in [('first', 'different'), ('second', value)]]}
    elif op == 'press':
        if q['element_id'] == 'lost':
            sys.exit(0)
        r = {'error':'stale handle'}
    elif op == 'set_value' and q['element_id'] == 'second':
        value = q['value']
        r = {'ok':True}
    elif op == 'screenshot':
        r = {'png':'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
             'screenshot_id':'still'}
    elif op == 'click' and q == dict(op='click', window_id='w1', screenshot_id='still', x=0, y=0):
        r = {'ok':True}
    else:
        raise RuntimeError('unexpected request')
    print(json.dumps(r),flush=True)
'''


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'Run with the agent MCP script dependencies')
class AgentSession(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        import agent_mcp
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = Config(dict(address='100.80.0.7', workspace='desk', accessibility={'macos': 'guest'}), root)
        path = root / 'assistant.json'
        config.enroll(path, 'macos', ['accessibility', 'screenshot'])
        self.host = Service(config)
        self.addAsyncCleanup(self.host.close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(config.directory / 'host.pem', config.directory / 'host.key')
        listener = await asyncio.start_server(self.host.incoming, '127.0.0.1', 0, ssl=ctx, limit=4096)
        await self.enterAsyncContext(listener)
        address = listener.sockets[0].getsockname()
        connect = socket.create_connection
        self.enterContext(patch.object(socket, 'create_connection', lambda _, timeout: connect(address, timeout)))
        self.spawn = self.enterContext(patch.object(api, '_command', return_value=[sys.executable, '-c', _PROVIDER]))
        self.desktop = agent_mcp.Desktop(read_profile(path))
        self.enterContext(self.desktop.connection)
        self.session = create_connected_server_and_client_session(agent_mcp.server(self.desktop))

    async def test_sdk_tls_and_native_process_without_video(self):
        async with self.session as client:
            listing = await client.call_tool('list_windows', {})
            self.assertEqual(listing.structuredContent['windows'][0]['window_id'], 'w1')
            args = {'window_id': 'w1'}
            tree = await client.call_tool('inspect_window', args)
            self.assertEqual(tree.structuredContent['elements'][1]['value'], 'before')
            matches = await client.call_tool('find', dict(args, name='Address', role='textbox'))
            ids = [node['element_id'] for node in matches.structuredContent['elements']]
            self.assertEqual(ids, ['first', 'second'])
            value = '雪\n{"op":"press"}'
            result = await client.call_tool('set_value', {'element_id': ids[1], 'value': value})
            self.assertTrue(result.structuredContent['ok'])
            wait = await client.call_tool('wait_for', dict(args, value=value, timeout_ms=100))
            self.assertEqual(wait.structuredContent['element']['element_id'], ids[1])
            self.assertTrue((await client.call_tool('press', {'element_id': 'stale'})).isError)
            shot = await client.call_tool('screenshot', args)
            self.assertEqual((shot.content[0].type, shot.content[0].mimeType), ('image', 'image/png'))
            self.assertFalse(self.host.screens)
            self.assertFalse(self.host.controls)
            self.assertTrue((await client.call_tool('press', {'element_id': 'lost'})).isError)
            self.assertTrue((await client.call_tool('press', {'element_id': 'lost'})).isError)
            self.spawn.assert_called_once()

    async def test_ocr_fallback_keeps_search_result_and_clicks_exact_image(self):
        async with self.session as client:
            args = {'window_id': 'w1'}
            match = await client.call_tool('find', dict(args, name='Address'))
            self.assertNotIn('image', [part.type for part in match.content])
            self.assertNotIn('screenshot', match.structuredContent)
            missing = await client.call_tool('find', dict(args, name='Canvas'))
            self.assertEqual(missing.structuredContent['elements'], [])
            self.assertEqual([part.type for part in missing.content], ['text'])
            meta = missing.structuredContent['screenshot']
            self.assertEqual((meta['window_id'], meta['width'], meta['height']), ('w1', 1, 1))
            click = dict(args, screenshot_id=meta['screenshot_id'], x=0, y=0)
            self.assertTrue((await client.call_tool('click', click | {'x': True})).isError)
            self.assertTrue((await client.call_tool('click', click)).structuredContent['ok'])

    async def test_missing_ocr_keeps_native_tree_but_never_sends_pixels_implicitly(self):
        async with self.session as client, asyncio.timeout(5):
            args = {'window_id': 'nested'}
            with patch.dict('os.environ', PATH=''):
                result = await client.call_tool('inspect_window', args)
                self.assertFalse(result.isError)
                self.assertEqual(result.structuredContent['elements'][1]['name'], 'Display')
                self.assertIn('tesseract', result.structuredContent['ocr_error'].lower())
                self.assertEqual([p.type for p in result.content], ['text'])
                self.assertTrue((await client.call_tool('read_text', args)).isError)
                image = await client.call_tool('screenshot', args)
                self.assertEqual(image.content[0].type, 'image')

    async def test_region_must_be_inside_the_window(self):
        async with self.session as client:
            region = dict(x=0, y=0, width=1, height=1)
            for invalid in [dict(x=-1), dict(width=0), dict(y=True), dict(width=2), dict(y=1)]:
                args = dict(window_id='w1', region=region | invalid)
                self.assertTrue((await client.call_tool('screenshot', args)).isError)

    async def test_revocation_interrupts_a_live_wait_and_releases_lease(self):
        async with self.session as client:
            await client.call_tool('list_windows', {})
            self.assertTrue(self.host.roles.snapshot())
            request = asyncio.create_task(client.call_tool('wait_for', {
                'window_id': 'w1', 'name': 'Missing', 'timeout_ms': 30000}))
            await asyncio.sleep(.05)
            self.host.grants.clear()
            self.assertTrue((await asyncio.wait_for(request, 2)).isError)
            self.assertFalse(self.host.roles.snapshot())

    async def test_screenshot_requires_host_grant_even_after_profile_tampering(self):
        import agent_mcp
        key = self.desktop.profile['key']
        grant = self.host.config.directory / key
        grant.write_text(json.dumps(dict(self.desktop.profile, roles=['accessibility'])))
        self.host.grants = self.host.config.grants()
        async with self.session as client:
            shot = await client.call_tool('screenshot', {'window_id': 'w1'})
            self.assertTrue(shot.isError)
            self.assertFalse((await client.call_tool('list_windows', {})).isError)
        other = agent_mcp.Desktop(dict(self.desktop.profile, roles=['accessibility']))
        tools = {t.name for t in await agent_mcp.server(other).list_tools()}
        self.assertFalse(tools & {'screenshot', 'click', 'read_text', 'click_text'})
        with self.assertRaises(PermissionError):
            agent_mcp.Desktop(dict(self.desktop.profile, roles=['display']))
