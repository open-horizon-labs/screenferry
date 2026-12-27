"""Two MCP agents on different fixture nodes share one synthetic APPS2 guest seat."""
import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fleet_apps as apps
from test_fleet_apps import BACK, SELECT, TAKE, packet, record, state, tailnet
from fleet_client import Tailnet
import fleet_tailnet


# Both accessibility providers deliberately accept the same stable ID forever.
# A denied write must not reach either provider, even if MCP reports an error.
_GUEST = f'''
import json, sys
from pathlib import Path
if sys.argv[-1].endswith('--list-windows'):
    sys.stdout.buffer.write({apps.listing([apps.ENTRY])!r})
    sys.exit()
if sys.argv[-1] == 'screenferry-accessibility':
    notes = Path.home() / 'notes'
    for line in sys.stdin:
        request = json.loads(line)
        if request['op'] == 'inspect_window':
            field = dict(element_id='field', role='text', name='Notes', value=notes.read_text())
            reply = dict(elements=[field], truncated=False)
        elif request['op'] == 'set_value':
            notes.write_text(request['value'])
            reply = dict(ok=True)
        else:
            reply = dict(error='Unsupported guest request')
        print(json.dumps(reply), flush=True)
    sys.exit()
''' + apps._STREAM


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'Needs MCP SDK')
class WatchHandoffTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = apps.ApplicationTests.asyncSetUp
    asyncTearDown = apps.ApplicationTests.asyncTearDown
    localapi = apps.ApplicationTests.localapi
    send = apps.ApplicationTests.send
    expect = apps.ApplicationTests.expect
    handshake = apps.ApplicationTests.handshake
    show = apps.ApplicationTests.show

    async def test_recovery_does_not_refresh_an_idle_agents_previous_handback(self):
        from agent_mcp import Desktop, server
        from mcp.shared.memory import create_connected_server_and_client_session

        self.code = _GUEST
        (self.root / 'notes').write_text('original')
        self.enterContext(patch('socket.gethostbyname', return_value=tailnet.IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        fleet = Tailnet(tailnet.NAME, 'desk', 'windows', self.port)

        def session():
            desktop = Desktop(fleet)
            self.enterContext(desktop.connection)
            return create_connected_server_and_client_session(server(desktop))

        async def inspect(client):
            result = await client.call_tool('inspect_window', {'window_id': 'editor'})
            self.assertFalse(result.isError, result.content)
            return result.structuredContent['elements'][0]

        async def denied(client, field, reason):
            result = await client.call_tool('set_value', {'element_id': field['element_id'], 'value': 'stale'})
            self.assertTrue(result.isError)
            self.assertIn(reason, result.content[0].text)

        async with asyncio.timeout(10), session() as active, session() as idle:
            shown = await active.call_tool('show_me', {'window_id': apps.A})
            self.assertFalse(shown.isError, shown.content)
            token = shown.structuredContent['window']['id']
            view, owner = await self.show(token, ip=tailnet.IP)

            # Pre-takeover selection must neither pass input nor arm the next epoch.
            owner.write(SELECT + record(0, 1, 2, 0) + TAKE)
            await self.expect(view, state(1))
            move = record(0, 7, 8, 0)
            owner.write(record(0, 3, 4, 0) + SELECT + move)
            await self.expect(view, packet(b'\0\0\1\x41' + move))
            owner.write(BACK)
            await self.expect(view, state(0))

            # Establish valid handles *after* a first handback. A one-time
            # 'inspected since takeover' flag cannot protect the next one.
            current = await inspect(active)
            # ACCESS1 replaces an older session from the same node. Bind the
            # second client to its own fixture address for its initial connect.
            make_socket = fleet_tailnet._socket

            def tablet_socket():
                sock = make_socket()
                sock.bind((tailnet.TABLET, 0))
                return sock

            with patch.object(fleet_tailnet, '_socket', tablet_socket):
                previous = await inspect(idle)
            self.assertEqual(current['element_id'], previous['element_id'])
            owner.write(TAKE)
            await self.expect(view, state(1))
            await denied(active, current, 'Continue')
            owner.write(record(5, 0, 0, 0))
            self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')
            status = await active.call_tool('control_status', {})
            self.assertEqual(status.structuredContent, {'state': 'paused', 'window_id': token, 'viewing': []})
            await denied(active, current, 'Continue')
            await asyncio.to_thread(fleet.continue_show, token)
            await denied(active, current, 'Inspect')

            fresh = await inspect(active)
            self.assertEqual(fresh['value'], 'original')
            saved = await active.call_tool('set_value', {'element_id': fresh['element_id'], 'value': 'resumed'})
            self.assertFalse(saved.isError, saved.content)
            self.assertEqual((await inspect(active))['value'], 'resumed')
            # This session missed the entire second takeover. Even a successful
            # edit of the same control by its sibling cannot refresh it.
            await denied(idle, previous, 'Inspect')
            self.assertEqual((await inspect(idle))['value'], 'resumed')
