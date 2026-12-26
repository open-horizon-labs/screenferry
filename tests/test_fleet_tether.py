"""Exercise Screenferry's Tether HTTP boundary on a private loopback port."""

from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_tether as fleet


class LocalTether(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != '/fleet':
            self.send_error(404)
            return
        self.reply({'peer': 'here', 'offers': self.server.offers})

    def do_POST(self):
        if self.headers.get('Content-Type') != 'application/json':
            self.send_error(415)
            return
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.server.offline:
            self.send_error(503)
        else:
            self.reply({'ok': True, 'peer': 'here'})
        self.server.writes.put((self.path, data))


class FleetTetherTests(unittest.TestCase):
    def setUp(self):
        server = self.server = HTTPServer(('127.0.0.1', 0), LocalTether)
        server.offers = []
        server.offline = False
        server.writes = Queue()
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        env = patch.dict(os.environ, WMMM_BIND='127.0.0.1', WMMM_PORT=str(server.server_port),
                         WMMM_TETHER='http://must-not-be-contacted.invalid')
        env.start()
        self.addCleanup(env.stop)

    def receive(self, path='/fleet/publish'):
        actual, data = self.server.writes.get(timeout=3)
        self.assertEqual(actual, path)
        return data

    def test_accessibility_is_separate_from_display_targets(self):
        publisher = fleet.announce('desk', 'box:123', accessibility=['windows', 'macos'],
                                   endpoints={'agent': ['accessibility', 'screenshot']})
        self.addCleanup(publisher.close)
        row = self.receive()
        self.assertEqual(row['server'], {'workspace': 'desk', 'address': 'box:123',
                                         'targets': ['linux'], 'accessibility': ['macos', 'windows']})
        publisher.update({}, address='box:124')
        self.assertEqual(self.receive()['server']['accessibility'], ['macos', 'windows'])
        self.server.offers = [dict(row, peer='other'), dict(row, peer='bad',
                              server=dict(row['server'], accessibility=['guest@host']))]
        offers = fleet.discover()['offers']
        self.assertEqual([item['peer'] for item in offers], ['other'])
        self.assertEqual(offers[0]['server']['accessibility'], ['macos', 'windows'])
        self.assertEqual(offers[0]['endpoints'][0]['roles'], ['accessibility', 'screenshot'])

    def test_host_keeps_linux_and_duplex_when_displays_leave(self):
        p = fleet.announce('desk', '[fd00::1]:9090', ['windows', 'linux', 'macos'])
        try:
            first = self.receive()
            self.assertRegex(first['publisher'], '^[0-9a-f]{32}$')
            self.assertEqual(first, {'publisher': first['publisher'], 'ttl': 30,
                                     'server': {'workspace': 'desk', 'address': '[fd00::1]:9090',
                                                'targets': ['linux', 'macos', 'windows']}, 'endpoints': []})
            devices = {'phone': ['speaker', 'mic'], 'pad': ['trackpad', 'display', 'mouse'],
                       'android': ['display']}
            p.update(devices)
            devices['phone'].clear()
            attached = self.receive()
            self.assertEqual(attached['endpoints'], [
                {'device_id': 'phone', 'roles': ['mic', 'speaker']},
                {'device_id': 'pad', 'roles': ['display', 'mouse', 'trackpad']},
                {'device_id': 'android', 'roles': ['display']},
            ])
            p.update({'phone': ['mic', 'speaker']})
            self.assertEqual(self.receive(), dict(first, endpoints=attached['endpoints'][:1]))
            p.update({})
            self.assertEqual(self.receive(), first)
            p.update({}, address='work:7890', targets=['linux'])
            self.assertEqual(self.receive(), dict(first, server={
                'workspace': 'desk', 'address': 'work:7890', 'targets': ['linux']}))
        finally:
            p.close()
        self.assertEqual(self.receive('/fleet/unpublish'), {'publisher': first['publisher']})

    def test_endpoint_only_renews_and_withdraws_without_claiming_a_host(self):
        with patch.object(fleet, '_RENEW', 0.05):
            p = fleet.announce(endpoints={'usb:desk': ['camera']})
            try:
                first = self.receive()
                self.assertNotIn('server', first)
                self.assertEqual(self.receive(), first)
                p.update({})
            finally:
                p.close()
        path, last = self.server.writes.get(timeout=3)
        while path == '/fleet/publish':
            self.assertEqual(last, first)
            path, last = self.server.writes.get(timeout=3)
        self.assertEqual((path, last), ('/fleet/unpublish', {'publisher': first['publisher']}))

    def test_observed_workspace_expires_on_tls_failure_then_returns_without_reserving_display(self):
        from fleet_client import Tailnet
        observer = Tailnet('nuc.example.ts.net', 'desk')
        server = fleet._server('desk', 'nuc.example.ts.net:47834', ['linux'])
        publisher = fleet._Publisher(server, {})
        attempts = iter([False, True, False, True])
        def check():
            if not next(attempts, True):
                raise PermissionError('wrong certificate')
            return '1234567890abcdef'

        with patch.object(observer, 'identity', check), patch.object(fleet, '_RENEW', 0.05):
            publisher._thread = threading.Thread(target=publisher.run, kwargs={'observe': observer}, daemon=True)
            publisher._thread.start()
            try:
                first = self.receive()
                self.assertEqual(first['server'], server)
                self.assertEqual(first['endpoints'], [])
                self.assertNotIn('1234567890abcdef', json.dumps(first))
                self.assertEqual(self.receive('/fleet/unpublish'), {'publisher': first['publisher']})
                self.assertEqual(self.receive(), first)
            finally:
                publisher.close()
        self.assertEqual(self.receive('/fleet/unpublish'), {'publisher': first['publisher']})

    def test_cli_advertises_multiple_devices_and_withdraws_on_term(self):
        with subprocess.Popen([sys.executable, '-B', fleet.__file__, 'advertise',
                               '--endpoint', 'pad', 'display', 'keyboard',
                               '--endpoint', 'phone', 'mic', 'speaker'],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                published = self.receive()
                proc.terminate()
                proc.communicate(timeout=3)
            finally:
                if proc.poll() is None:
                    proc.kill()
            self.assertEqual(proc.returncode, 0)
        self.assertNotIn('server', published)
        self.assertEqual(published['endpoints'], [{'device_id': 'pad', 'roles': ['display', 'keyboard']},
                                                 {'device_id': 'phone', 'roles': ['mic', 'speaker']}])
        self.assertEqual(self.receive('/fleet/unpublish'), {'publisher': published['publisher']})

    def test_remote_only_by_default_stable_across_renewal_and_address_change(self):
        remote = {'peer': 'a', 'publisher': '1' * 32, 'ttl': 23,
                  'server': {'workspace': 'desk', 'address': 'box.local:123', 'targets': ['linux']},
                  'endpoints': [{'device_id': 'pad', 'roles': ['display']}]}
        other = {'peer': 'b', 'publisher': '2' * 32, 'ttl': 11,
                 'endpoints': [{'device_id': 'pad', 'roles': ['trackpad']}]}
        self.server.offers = [remote, dict(remote, peer='here'), other]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(fleet.main(['list']), 0)
        a, b = json.loads(output.getvalue())['offers']
        self.assertEqual(a['server']['id'], 'a/host/desk')
        self.assertEqual(a['endpoints'][0]['id'], 'a/device/pad')
        self.assertEqual(b['endpoints'][0]['id'], 'b/device/pad')
        self.assertNotIn('server', b)
        self.assertEqual(fleet.discover(include_local=True)['offers'][1]['peer'], 'here')
        remote['server']['address'] = '100.69.20.1:7000'
        remote['publisher'] = '3' * 32
        remote['endpoints'][0]['roles'] = ['keyboard']
        self.server.offers = [remote]
        self.assertEqual(fleet.discover()['offers'], [
            dict(a, server=dict(a['server'], address='100.69.20.1:7000'),
                 endpoints=[dict(a['endpoints'][0], roles=['keyboard'])])])
        self.server.offers.clear()
        self.assertEqual(fleet.discover(), {'peer': 'here', 'offers': []})

    def test_stale_or_malformed_peers_do_not_mask_or_inject_into_live_results(self):
        item = {'device_id': 'phone', 'roles': ['mic'], 'token': 'secret'}
        valid = {'peer': 'desk', 'publisher': 'a' * 32, 'ttl': 20, 'endpoints': [item],
                 'server': {'workspace': 'desk', 'address': 'box:9000', 'targets': ['linux'],
                            'command': 'secret'}}
        self.server.offers = [None, {}, 42, dict(valid, peer='x/host/y'),
                              *(dict(valid, ttl=t) for t in (True, -1, 0, 31, '5')),
                              dict(valid, endpoints=[item, item]),
                              dict(valid, endpoints=[dict(item, roles=['exec'])]),
                              dict(valid, endpoints=[dict(item, roles='mic')]),
                              dict(valid, server=dict(valid['server'], address='user:secret@box:2')),
                              valid]
        self.assertEqual(fleet.discover()['offers'], [
            {'peer': 'desk', 'ttl': 19,
             'server': {'id': 'desk/host/desk', 'workspace': 'desk', 'address': 'box:9000',
                        'targets': ['linux']},
             'endpoints': [{'id': 'desk/device/phone', 'device_id': 'phone', 'roles': ['mic']}]}])

    def test_expiry_in_transit(self):
        offer = {'peer': 'box', 'publisher': 'a' * 32, 'ttl': 1,
                 'endpoints': [{'device_id': 'pad', 'roles': ['display']}]}
        self.server.offers = [offer, dict(offer, peer='other', ttl=5)]
        with patch.object(fleet.time, 'clock_gettime', side_effect=[10, 11.5, 20, 80]):
            live, = fleet.discover()['offers']
            self.assertEqual((live['peer'], live['ttl']), ('other', 3))
            self.assertEqual(fleet.discover()['offers'], [])

    def test_desktop_deadline_counts_request_time_only_once(self):
        server = {'workspace': 'desk', 'address': 'box.example.ts.net:47834', 'targets': ['windows']}
        self.server.offers = [{'peer': 'box', 'ttl': 5, 'endpoints': [], 'server': server}]
        with patch.object(fleet.time, 'clock_gettime', side_effect=[10, 13, 15, 20]):
            self.assertEqual(fleet.fleet_offers('windows'), [('box.example.ts.net', 'desk', 15)])
            self.assertEqual(fleet.fleet_offers('windows'), [])

    def test_invalid_publication_rejected_before_io(self):
        for address in ('http://box:90', 'user:password@host:90', 'box:0', 'box:65536',
                        'box:90?secret', 'box:90/path', 'box:90\n'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                fleet.announce('desk', address)
        for devices in ({'phone': ['unknown']}, {'pad': ['mic', 'mic']}, {'a/b': ['display']}):
            with self.assertRaises(ValueError):
                fleet.announce(endpoints=devices)

    def test_absent_tether_is_optional_and_recovery_uses_current_snapshot(self):
        with patch.dict(os.environ, WMMM_BIND='', WMMM_TAILSCALE='/no/such/tailscale'):
            self.assertIsNone(fleet.discover())
        self.server.offline = True
        p = fleet.announce('desk', 'host:7890')
        try:
            self.assertEqual(self.receive()['endpoints'], [])
            self.server.offline = False
            p.update({'phone': ['speaker']})
            current = self.receive()
            self.assertEqual(current['endpoints'], [{'device_id': 'phone', 'roles': ['speaker']}])
            self.assertEqual(current['server']['targets'], ['linux'])
        finally:
            p.close()


if __name__ == '__main__':
    unittest.main()
