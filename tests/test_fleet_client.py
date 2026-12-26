"""Tailnet discovery over isolated socket pairs."""
from itertools import combinations
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_client import NoReply, PreviewDenied, Tailnet


class DiscoveryTests(unittest.TestCase):
    def query(self, lookup, raw):
        peer, server = socket.socketpair()
        with peer, server, patch('fleet_tailnet.connect', return_value=peer):
            server.sendall(raw)
            server.shutdown(socket.SHUT_WR)
            return lookup()

    def test_rejects_conflicting_identity_or_trailing_screen_data(self):
        client = Tailnet('desk.example.ts.net', 'work', 'windows')
        identity = b'ID 0123456789abcdef\n'
        self.assertEqual(self.query(client.identity, identity), '0123456789abcdef')
        with self.assertRaises(ValueError):
            self.query(client.identity, identity + b'ID fedcba9876543210\n')
        self.assertEqual(self.query(client.screens, b'END\n'), [])
        for reply in (b'END\nDENIED\n', b'END\nEND\n', b'END', b'SCREEN ' + b'a' * 16 + b' ' + b'f' * 32 + b' 0END\n'):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                self.query(client.screens, reply)

    def test_only_a_complete_refusal_is_a_denial(self):
        client = Tailnet('desk.example.ts.net', 'work', 'windows')
        for lookup in (client.identity, client.media_roles, client.screens):
            for raw, error in [(b'DENIED\n', PreviewDenied), (b'', NoReply),
                               (b'DENIED\nEND\n', ValueError), (b'DENIED', ValueError)]:
                with self.subTest(lookup=lookup, raw=raw), self.assertRaises(error):
                    self.query(lookup, raw)

    def test_suspend_expires_buffered_discovery_before_use(self):
        client = Tailnet('desk.example.ts.net', 'work', 'windows')
        for lookup, reply in ((client.identity, b'ID 0123456789abcdef\n'),
                              (client.media_roles, b'ROLES mic\n'), (client.screens, b'END\n')):
            for readings in ([1, 10], [1, 2, 10], [1, 2, 3, 10]):
                with self.subTest(lookup=lookup, readings=readings), \
                        patch('time.clock_gettime', side_effect=readings), self.assertRaises(TimeoutError):
                    self.query(lookup, reply)


class MediaRolesTests(unittest.TestCase):
    def query(self, target, reply):
        client = Tailnet('desk.example.ts.net', 'work', target)
        peer, server = socket.socketpair()
        with peer, server, patch('fleet_tailnet.connect', return_value=peer):
            peer.settimeout(1)
            server.settimeout(1)
            server.sendall(reply)
            server.shutdown(socket.SHUT_WR)
            roles = client.media_roles()
            self.assertEqual(server.recv(128), f'TAILNET MEDIA1 work {target}\n'.encode('ascii'))
            return roles

    def test_all_ordered_subsets(self):
        for target, allowed in [('linux', ('mic', 'speaker', 'camera')), ('windows', ('mic', 'speaker'))]:
            for count in range(len(allowed) + 1):
                for roles in combinations(allowed, count):
                    names = ','.join(roles) or '-'
                    self.assertEqual(self.query(target, f'ROLES {names}\n'.encode('ascii')), set(roles))

    def test_rejects_malformed_partial_and_trailing_data(self):
        for reply in (b'ROLES \n', b'ROLES mic', b'ROLES mic\r\n', b'ROLES  mic\n',
                      b'ROLES mic,mic\n', b'ROLES speaker,mic\n', b'ROLES camera,speaker\n',
                      b'ROLES mic,\n', b'ROLES mic,recording\n', b'ROLES \xff\n', b'ROLES -\n\x00',
                      b'ROLES mic,speaker,camera\nROLES -\n'):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                self.query('linux', reply)
        for reply in (b'ROLES camera\n', b'ROLES mic,speaker,camera\n', b'ROLES speaker\n '):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                self.query('windows', reply)

    def test_unsupported_workspace_never_connects(self):
        client = Tailnet('desk.example.ts.net', 'work', 'macos')
        with patch('fleet_tailnet.connect') as connect, self.assertRaises(ValueError):
            client.media_roles()
        connect.assert_not_called()
