"""Exercise the authenticated channel boundary without devices, certificates or media."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import ipad_wifi as wifi


class RoutePolicy(unittest.TestCase):
    def test_client_private_addresses_and_wrong_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp)/'route'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-I', str(ROOT), '-x', 'c', '-', '-o', exe],
                           check=True, text=True, input=r'''
#include <assert.h>
#include "ipados/WiFi.inc"
int main(void) {
    assert(privateIPv4("10.0.0.1") && privateIPv4("192.168.0.1"));
    assert(privateIPv4("172.16.0.1") && privateIPv4("172.31.255.254"));
    assert(privateIPv4("100.64.0.1") && privateIPv4("100.127.255.254"));
    assert(!privateIPv4("100.63.0.1") && !privateIPv4("100.128.0.1"));
    assert(!privateIPv4("172.32.0.1") && !privateIPv4("127.0.0.1"));
    assert(!privateIPv4("example.com") && !privateIPv4("10.0.0.1:443") && !privateIPv4(NULL));
    unsigned char digest[32]={0xab};
    const char *pin="ab00000000000000000000000000000000000000000000000000000000000000";
    assert(pairedPin(digest,pin));
    digest[31]=1;
    assert(!pairedPin(digest,pin) && !pairedPin(digest,"ab"));
}
''')
            subprocess.run([exe], check=True)

    def test_legacy_requires_direct_broadcast_network(self):
        local = '192.168.1.5'
        dev = {'ifname': 'wlan0', 'flags': ['BROADCAST'], 'addr_info': [{'local': local, 'prefixlen': 24}]}
        for peer, route, allowed in [('192.168.1.8', {'dev': 'wlan0'}, True),
                                     ('10.0.0.1', {'dev': 'wlan0'}, False),
                                     ('192.168.1.8', {'dev': 'tun0'}, False),
                                     ('192.168.1.8', {'dev': 'wlan0', 'gateway': '192.168.1.1'}, False)]:
            with patch('subprocess.check_output', side_effect=[json.dumps([route]), json.dumps([dev])]):
                self.assertEqual(wifi._on_lan(peer, local), allowed)
        with patch('subprocess.check_output', side_effect=FileNotFoundError):
            self.assertFalse(wifi._on_lan('192.168.1.8', local))


class Channel:
    """In-memory TLS plaintext boundary. The Unix listener is real and temporary."""
    def __init__(self, peer):
        self.peer = peer
        self.reader = asyncio.StreamReader()
        self.reply = asyncio.StreamReader()

    def get_extra_info(self, field):
        return (self.peer if field == 'peername' else '100.64.0.2', 47834)

    def write(self, data):
        self.reply.feed_data(data)

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        self.reply.feed_eof()
        self.reader.feed_eof()

    def is_closing(self):
        return self.reader.at_eof()

    async def line(self):
        return await asyncio.wait_for(self.reply.readline(), 2)


class Routes(unittest.IsolatedAsyncioTestCase):
    key = '0123456789abcdef'
    token = 'a'*64

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(wifi, 'STATE', self.root))
        self.enterContext(patch.object(wifi, 'runtime', return_value=self.root))
        self.lan = self.enterContext(patch.object(wifi, '_on_lan', return_value=False))
        self.record = {'name': 'Tablet', 'token': self.token}
        (self.root/self.key).write_text(json.dumps(self.record))
        self.sock = self.root/f'wifi-{self.key}.sock'
        self.controls = {}
        self.tray = Mock()
        self.tray.trusted_display.return_value = False
        self.tray.ask.return_value = False
        self.start = Mock()

    def channel(self, ticket=None, private=True, peer='100.64.0.1', token=None):
        channel = Channel(peer)
        mode = 'DATA' if ticket else 'CONTROL'
        line = f'{mode} {self.key} {token or self.token}'
        if ticket:
            line += ' ' + ticket
        if private:
            line += ' PRIVATE'
        channel.reader.feed_data((line+'\n').encode())
        channel.task = asyncio.create_task(wifi._incoming(channel.reader, channel, self.controls, self.tray, self.start))
        return channel

    async def ready(self, stale=None):
        control = self.channel()
        probe = await control.line()
        self.assertTrue(probe.startswith(b'PROBE '))
        ticket = probe.split()[1].decode()
        if stale:
            self.assertEqual(await self.channel(stale).line(), b'')
        self.assertEqual(await self.channel(ticket, peer='100.64.0.9').line(), b'')
        self.assertEqual(await self.channel(ticket, token='b'*64).line(), b'')
        self.lan.return_value = True
        self.assertEqual(await self.channel(ticket, private=False).line(), b'')
        data = self.channel(ticket)
        proof = await data.line()
        self.assertRegex(proof, rb'^PROOF [0-9a-f]{32}\n$')
        self.assertFalse(self.sock.exists())
        control.reader.feed_data(proof)
        self.assertEqual(await control.line(), b'READY\n')
        self.assertEqual(await control.line(), b'MODES\n')
        self.assertTrue(self.sock.is_socket())
        await data.task
        return control, ticket

    async def test_control_only_never_ready(self):
        wifi.set_private_route(self.key, True)
        control = self.channel()
        self.assertTrue((await control.line()).startswith(b'PROBE '))
        self.assertFalse(self.sock.exists())
        self.controls[self.key].pending[1].set_exception(TimeoutError())
        self.assertEqual(await control.line(), b'')
        self.assertFalse(self.sock.exists())
        self.assertFalse(self.controls)

    async def test_invalid_proof_never_ready(self):
        wifi.set_private_route(self.key, True)
        control = self.channel()
        data = self.channel((await control.line()).split()[1].decode())
        self.assertTrue((await data.line()).startswith(b'PROOF '))
        control.reader.feed_data(b'PROOF invalid\n')
        self.assertEqual(await control.line(), b'')
        await data.task
        self.assertFalse(self.sock.exists())

    async def test_denial_downgrade_and_repair(self):
        self.assertEqual(await self.channel().line(), b'DENIED\n')
        wifi.set_private_route(self.key, True)
        self.assertEqual(await self.channel(private=False).line(), b'')
        self.assertEqual(await self.channel(token='b'*64).line(), b'')
        (self.root/self.key).write_text(json.dumps(dict(self.record, token='b'*64)))
        self.assertFalse(wifi.private_route_enabled(self.key))
        self.assertEqual(await self.channel(token='b'*64).line(), b'DENIED\n')

    async def test_reconnect_fresh_ticket_and_live_revoke(self):
        wifi.set_private_route(self.key, True)
        first, stale = await self.ready()
        first.reader.feed_eof()
        await first.task
        self.assertFalse(self.sock.exists())
        control, _ = await self.ready(stale)
        reader, writer = await asyncio.open_unix_connection(str(self.sock))
        try:
            start = await control.line()
            self.assertTrue(start.startswith(b'START '))
            data = self.channel(start.split()[1].decode())
            self.assertEqual(await data.line(), b'OK\n')
            wifi.set_private_route(self.key, False)
            self.assertEqual(await control.line(), b'')
            self.assertEqual(await data.line(), b'')
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
            self.assertFalse(self.sock.exists())
            self.assertEqual(await self.channel().line(), b'DENIED\n')
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_local_display_approval_does_not_authorize_private_display(self):
        self.tray.ask.side_effect = lambda *a, **kw: kw['remember']() or True
        wifi.approve_request(self.tray, self.key, self.record, object(), 'screencopy')
        self.tray.ask.side_effect = None
        wifi.set_private_route(self.key, True)
        control, _ = await self.ready()
        control.reader.feed_data(b'REQUEST\n')
        self.assertEqual(await control.line(), b'DECLINED\n')
        self.start.assert_not_called()
        self.assertEqual(self.tray.ask.call_args.args[1], 'Private network')
        control.reader.feed_eof()
        await control.task
        wifi.forget_approvals(self.key)
        self.assertFalse(wifi.private_route_enabled(self.key))

    async def test_legacy_no_probe_or_data_prefix(self):
        self.lan.return_value = True
        control = self.channel(private=False)
        self.assertEqual(await control.line(), b'READY\n')
        self.assertEqual(await control.line(), b'MODES\n')
        _, writer = await asyncio.open_unix_connection(str(self.sock))
        data = self.channel((await control.line()).split()[1].decode(), private=False)
        writer.write(b'legacy\n')
        self.assertEqual(await data.line(), b'legacy\n')
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(data.task, 2)
        control.reader.feed_eof()
        await control.task
