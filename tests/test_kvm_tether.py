"""Physical computers: Tether hints never grant SSH targets or input."""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import kvm_tether as kvm


ZONE = 'example.ts.net'
GO = 'kvm-dbda.' + ZONE
ORIGINAL = 'kvm-2857.' + ZONE
VERSION = b'kvmferry 0.1.0\n'


def peer(name, **changes):
    node = dict(DNSName=name + '.', HostName=name.split('.')[0], ID=name, OS='linux', Online=True,
                sshHostKeys=['ssh-ed25519 local'])
    node.update(changes)
    return node


def status(*nodes):
    return dict(BackendState='Running', MagicDNSSuffix=ZONE,
                Peer={str(i): node for i, node in enumerate(nodes)})


def hint(name, *, source='here', ttl=30, roles=('display',)):
    return dict(peer=source, ttl=ttl, endpoints=[dict(device_id='kvmferry:' + name, roles=list(roles))])


class KvmTetherTests(unittest.TestCase):
    def setUp(self):
        self.local = self.enterContext(patch.object(kvm.fleet_tailnet, '_localapi'))
        self.tether = self.enterContext(patch.object(kvm.fleet_tether, '_request', return_value=None))
        self.replies = {}
        self.calls = []
        self.enterContext(patch.object(subprocess, 'Popen', self.ssh))

    @contextmanager
    def ssh(self, command, *, stdin, stdout, stderr, start_new_session, env):
        self.assertEqual(command[:2], ['tailscale', 'ssh'])
        self.assertTrue(command[2].startswith('root@'))
        self.assertEqual(stdin, subprocess.DEVNULL)
        self.assertTrue(start_new_session)
        self.assertEqual(env['SSH_ASKPASS_REQUIRE'], 'never')
        name = command[2][5:]
        self.calls.append((name, command[3]))
        reply = self.replies[name]
        if isinstance(reply, OSError):
            raise reply
        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb') as stream:
            with os.fdopen(writer, 'wb') as out:
                out.write(reply)
            yield SimpleNamespace(stdout=stream, wait=lambda timeout: 0)

    def test_explicit_host_distinguishes_missing_usb_from_failed_probe(self):
        self.replies = {GO: VERSION + b'configured\n', ORIGINAL: VERSION + b'unavailable\n'}
        self.assertTrue(kvm.usb_ready(GO))
        self.assertFalse(kvm.usb_ready(ORIGINAL))
        self.replies[GO] = OSError()
        with self.assertRaisesRegex(RuntimeError, 'Tailscale SSH'):
            kvm.usb_ready(GO)

    def test_picker_rechecks_both_inputs_without_a_publisher_or_tether(self):
        self.local.return_value = status(peer(GO.upper()), peer(ORIGINAL))
        self.replies = {GO: VERSION + b'configured\n', ORIGINAL: VERSION + b'unavailable\n'}
        self.assertEqual(kvm.offers(), [(ORIGINAL, False), (GO, True)])
        self.tether.return_value = dict(peer='here', offers=[])
        self.replies[GO] = VERSION + b'unavailable\n'
        self.assertEqual(kvm.offers(), [(ORIGINAL, False), (GO, False)])
        self.assertCountEqual([name for name, _ in self.calls], [GO, ORIGINAL] * 2)
        for _, command in self.calls:
            self.assertIn('/usr/local/bin/kvmferry --version', command)
            self.assertIn('/sys/class/udc/*/state', command)
            self.assertNotRegex(command, r'status|probe|serve|/api/ws')

    def test_renamed_device_needs_local_stock_identity_and_live_display_hint(self):
        renamed = 'studio-kvm.' + ZONE
        self.local.return_value = status(peer(renamed, HostName='NanoKVM-Go'), peer(GO))
        self.replies = {renamed: VERSION + b'configured\n', GO: VERSION + b'unavailable\n'}
        self.tether.return_value = dict(peer='here', offers=[hint(renamed, ttl=0), hint(renamed, roles=['mouse'])])
        self.assertEqual(kvm.offers(), [(GO, False)])
        self.calls.clear()
        self.tether.return_value = dict(peer='here', offers=[hint(renamed.upper()), hint(GO), hint(GO, source='other')])
        self.assertEqual(kvm.offers(), [(GO, False), (renamed, True)])
        self.assertCountEqual([name for name, _ in self.calls], [GO, renamed])

    def test_hints_cannot_direct_root_ssh_outside_online_local_kvms(self):
        nodes = [peer('desktop.' + ZONE), peer('kvm-router.' + ZONE),
                 peer(GO, Online=False), peer(ORIGINAL, sshHostKeys=[]),
                 peer('kvm-aaab.' + ZONE, Expired=True), peer('kvm-aaac.' + ZONE, OS='windows'),
                 peer('kvm-aaaa.other.ts.net'), peer('kvm-bbbb.sub.' + ZONE),
                 peer('kvm-eeee.' + ZONE + ':22'), peer('kvm-ffff@desktop.' + ZONE)]
        self.local.return_value = status(*nodes)
        self.tether.return_value = dict(peer='here', offers=[hint(n['DNSName'][:-1]) for n in nodes] +
                                        [hint('kvm-7777.' + ZONE), hint('kvm-abcd;id'), hint('-oProxyCommand')])
        self.assertEqual(kvm.offers(), [])
        self.assertEqual(self.calls, [])

    def test_picker_drops_unreachable_uninstalled_and_ambiguous_replies(self):
        self.replies = {GO: OSError(), ORIGINAL: b'configured\n', 'nanokvm-go.' + ZONE: VERSION,
                        'kvm-1111.' + ZONE: VERSION + b'unavailable\nconfigured\n',
                        'kvm-2222.' + ZONE: b'other 1.0.0\nconfigured\n'}
        self.local.return_value = status(*(peer(name) for name in self.replies))
        self.assertEqual(kvm.offers(), [])
        self.local.side_effect = [PermissionError(), dict(status(), BackendState='Stopped'), status()]
        self.assertIsNone(kvm.offers())
        self.assertIsNone(kvm.offers())
        self.assertEqual(kvm.offers(), [])

    def test_observer_caches_per_node_not_per_name_and_withdraws_on_loss(self):
        initial = status(peer(GO))
        replaced = status(peer(GO, ID='replacement'))
        steps = [(0, initial), (30, initial), (40, replaced), (50, replaced),
                 (100, replaced), (110, status(peer(GO, Online=False))),
                 (120, replaced), (130, PermissionError()), (140, replaced), (440, replaced)]
        quitting = Mock()
        quitting.is_set.side_effect = lambda: not steps
        quitting.wait.side_effect = lambda _: steps.pop(0)
        self.local.side_effect = [row for _, row in steps]
        checked, published = [], []

        def check(name, usb):
            checked.append((steps[0][0], name, usb))
            return None if steps[0][0] in (40, 440) else True

        with (patch.object(kvm.time, 'clock_gettime', side_effect=lambda _: steps[0][0]),
              patch.object(kvm, '_check', check), patch.object(kvm.fleet_tether, 'announce') as announce):
            announce.return_value.update.side_effect = lambda rows: published.append((steps[0][0], rows))
            kvm.observe(quitting)
        self.assertEqual(checked, [(t, GO, False) for t in (0, 40, 100, 120, 140, 440)])
        display = {'kvmferry:' + GO: ['display']}
        self.assertEqual(published, [(0, display), (40, {}), (100, display), (110, {}),
                                     (120, display), (130, {}), (140, display), (440, {})])
        announce.return_value.close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
