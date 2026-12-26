import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import clipferry_flux as flux


PHONE = 'a' * 32


def phone(**changes):
    return dict({'id': PHONE, 'name': 'Phone', 'paired': True, 'pairState': 'paired',
                 'fingerprint': 'ABCDEF0123456789', 'pairedAt': '2026-01-01T00:00:00Z',
                 'app': 'ios', 'appVersion': '0.20.2', 'oldApp': False, 'online': True,
                 'pushReady': True, 'plugins': ['clipboard']}, **changes)


class FluxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / 'fluxd.sock')
        env = patch.dict(os.environ, FLUX_SOCKET=path)
        env.start()
        self.addCleanup(env.stop)
        self.state = {'self': {'version': 'v0.20.2-18-ge02c89d'}, 'devices': [phone()],
                      'settings': {'deviceRules': None}, 'clipboard': [{'text': 'private history'}]}
        self.result = {'result': {'ok': True, 'queued': False}}
        self.requests = []
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen()
        worker = threading.Thread(target=self.serve, args=(listener,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(listener.shutdown, socket.SHUT_RDWR)

    def serve(self, listener):
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with client, client.makefile('rb') as stream:
                for line in stream:
                    request = json.loads(line)
                    self.requests.append(request)
                    response = {'result': self.state} if request['method'] == 'state' else self.result
                    if response is None:
                        break
                    client.sendall(json.dumps({'id': request['id'], **response}).encode() + b'\n')

    def test_one_explicit_offer_to_second_same_name_peer(self):
        self.state['devices'].insert(0, phone(id='b' * 32, fingerprint='0' * 16))
        first, second = flux.destinations()
        self.assertNotEqual(first[1], second[1])
        self.assertNotIn('private history', repr(second))
        text = 'one\n雪 "copy"\n'
        status = flux.send(second[0], text.encode())
        self.assertIn('Delivery not confirmed', status)
        self.assertNotIn(text, status)
        self.assertEqual([r['method'] for r in self.requests], ['state', 'state', 'clipboard.send'])
        self.assertEqual(self.requests[-1]['params'], {'device': PHONE, 'text': text})

    def test_never_select_by_default_name_or_unpinned_id(self):
        for handle in ('', 'Phone', PHONE):
            with self.assertRaises(ValueError):
                flux.send(handle, b'text')
        self.assertTrue(all(r['method'] == 'state' for r in self.requests))

    def test_reconnect_rechecks_pairing_policy_and_aliases(self):
        handle, _ = flux.destinations()[0]
        for replacement in (phone(id='b' * 32, name=PHONE), phone(fingerprint='0' * 16),
                            phone(pairedAt='later'), phone(paired=False), phone(pushReady=False),
                            phone(appVersion=''), phone(appVersion='0.20.1'), phone(app='android'),
                            phone(plugins=['share']), phone(pairState='incoming')):
            self.state['devices'] = [replacement]
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                flux.send(handle, b'text')
        self.state['devices'] = [phone(), phone(id='b' * 32, name=PHONE.upper())]
        with self.assertRaises(ValueError):
            flux.send(handle, b'text')
        self.state['devices'] = [phone()]
        self.state['settings']['deviceRules'] = {PHONE: {'clipboard': False}}
        with self.assertRaises(ValueError):
            flux.send(handle, b'text')
        self.assertTrue(all(r['method'] == 'state' for r in self.requests))

    def test_no_empty_fallback_or_invalid_text(self):
        handle, _ = flux.destinations()[0]
        for data in (b'', b'\xff', b'x\0y', b'a' * (256 * 1024 + 1)):
            with self.assertRaises(ValueError):
                flux.send(handle, data)
        self.assertEqual(len(self.requests), 1)

    def test_old_daemon_cannot_receive_text_after_restart(self):
        handle, _ = flux.destinations()[0]
        for version in ('v0.20.2', 'v0.20.2-3-gccb52e8', 'dev'):
            self.state['self']['version'] = version
            with self.assertRaises(RuntimeError):
                flux.send(handle, b'text')
        self.assertTrue(all(r['method'] == 'state' for r in self.requests))

    def test_offline_queue_deadline_is_not_a_receipt(self):
        self.state['devices'] = [phone(online=False)]
        self.result['result']['queued'] = True
        handle, label = flux.destinations()[0]
        self.assertIn('offline', label)
        status = flux.send(handle, b'text')
        self.assertIn('Queued', status)
        self.assertIn('15 minutes', status)
        self.assertIn('Delivery not confirmed', status)

    def test_no_replay_or_daemon_error_text(self):
        handle, _ = flux.destinations()[0]
        for response in (None, {'error': {'message': 'private text'}}, {'result': {'ok': True}},
                         {'id': 99, 'result': {'ok': True, 'queued': False}}):
            self.result = response
            self.requests.clear()
            with self.assertRaises(RuntimeError) as error:
                flux.send(handle, b'private text')
            self.assertNotIn('private text', str(error.exception))
            self.assertEqual([r['method'] for r in self.requests], ['state', 'clipboard.send'])
