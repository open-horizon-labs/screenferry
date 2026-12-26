"""Run with --demo for a deterministic, device-free routing trace."""

from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_roles import WorkspaceRoles


AUDIO = ('mic', 'speaker')
OUTPUTS = {'ipad': 'EXT-1', 'android': 'EXT-2'}


def scenario(order):
    host = WorkspaceRoles('linux')
    phone = host.connect('iphone', 'call', allowed_roles=AUDIO)
    host.select(phone, *AUDIO)
    yield 'phone alone', host.snapshot()
    devices = {}
    for device in order:
        devices[device] = host.connect(device, 'first', allowed_roles=['display'])
        host.select(devices[device], 'display', output=OUTPUTS[device])
        yield 'add ' + device, host.snapshot()
    for device in order:
        host.disconnect(devices[device])
        yield 'remove ' + device, host.snapshot()
    for device in reversed(order):
        current = host.connect(device, 'next', allowed_roles=['display'])
        host.select(current, 'display', output=OUTPUTS[device])
        host.disconnect(devices[device])
        yield 'rejoin ' + device, host.snapshot()
    host.disconnect(phone)
    yield 'phone lost', host.snapshot()


class FleetRoleTests(unittest.TestCase):
    def test_screenshot_depends_on_the_same_accessibility_lease(self):
        roles = WorkspaceRoles('desk')
        for permissions in [('screenshot',), ('display', 'accessibility')]:
            with self.assertRaises(ValueError):
                roles.connect('agent', 'bad', allowed_roles=permissions)
        session = roles.connect('agent', 'one', allowed_roles=['accessibility', 'screenshot'])
        with self.assertRaises(ValueError):
            roles.select(session, 'screenshot')
        leases = roles.select(session, 'accessibility', 'screenshot')
        self.assertTrue(roles.permits(session, 'screenshot', leases['screenshot']))
        roles.revoke(session, 'accessibility')
        self.assertFalse(roles.permits(session, 'screenshot', leases['screenshot']))
        self.assertFalse(roles.snapshot())

    def test_spatial_fence_cannot_outlive_its_display_or_cross_a_generation(self):
        roles = WorkspaceRoles('desk')
        for bad in [('spatial',), ('display', 'spatial', 'keyboard'), ('display', 'spatial', 'mic')]:
            with self.assertRaises(ValueError):
                roles.connect('headset', 'bad', allowed_roles=bad)
        grant = ('display', 'spatial', 'trackpad')
        first = roles.connect('headset', 'one', allowed_roles=grant)
        with self.assertRaises(ValueError):
            roles.select(first, 'spatial')
        closed = set()
        leases = roles.select(first, *grant, output='own', fence=lambda: closed.add('one'))
        self.assertTrue(roles.deselect(first, leases['display']))
        self.assertEqual(closed, {'one'})
        self.assertFalse(roles.permits(first, 'spatial', leases['spatial']))
        second = roles.connect('headset', 'two', allowed_roles=grant)
        current = roles.select(second, *grant, output='own', fence=lambda: closed.add('two'))
        self.assertFalse(roles.disconnect(first))
        self.assertTrue(roles.permits(second, 'spatial', current['spatial']))
        self.assertEqual(closed, {'one'})
        roles.revoke(second, 'display')
        self.assertFalse(roles.permits(second, 'spatial', current['spatial']))
        self.assertEqual(closed, {'one', 'two'})

    def test_independent_channels_survive_display_reconnect_and_other_pointers(self):
        host = WorkspaceRoles('linux')
        display = host.connect('pad', 'one', channel='display', allowed_roles=['display'])
        host.select(display, 'display', output='screen')
        for name, role in [('pad', 'mic'), ('phone', 'speaker'), ('camera', 'camera')]:
            session = host.connect(name, 'av', channel='media', allowed_roles=[role])
            host.select(session, role)
        for n in range(32):
            device = 'pad' if not n else f'remote-{n}'
            for role in ('mouse', 'trackpad'):
                session = host.connect(device, 'pointer', channel=role, allowed_roles=[role])
                host.select(session, role)
        before = host.snapshot()
        self.assertEqual(len(before), 68)
        host.connect('pad', 'two', channel='display', allowed_roles=['display'])
        del before['display', 'screen']
        self.assertFalse(host.disconnect(display))
        self.assertEqual(host.snapshot(), before)
        host.disconnect(before.pop(('mouse', 'pad')).session)
        self.assertEqual(host.snapshot(), before)

    def test_extended_outputs_and_duplex_survive_either_removal_order(self):
        for a, b in [('ipad', 'android'), ('android', 'ipad')]:
            with self.subTest(first=a):
                trace = list(scenario((a, b)))
                audio = trace[0][1]
                self.assertEqual(set(audio), {('mic', None), ('speaker', None)})
                self.assertIs(audio['mic', None].session, audio['speaker', None].session)
                self.assertEqual(audio['mic', None].session.device_id, 'iphone')
                stages = [(), (a,), (a, b), (b,), (), (b,), (b, a), (b, a)]
                for i, displays in enumerate(stages):
                    event, routes = trace[i]
                    expected = {} if event == 'phone lost' else audio
                    self.assertEqual({k: v for k, v in routes.items() if k[0] != 'display'}, expected)
                    self.assertEqual({slot: lease.session.device_id for (role, slot), lease
                                      in routes.items() if role == 'display'},
                                     {OUTPUTS[d]: d for d in displays})

    def test_grants_are_not_selections_and_failed_duplex_is_atomic(self):
        host = WorkspaceRoles('linux')
        tablet = host.connect('ipad', 'screen', allowed_roles=['display'])
        host.select(tablet, 'display', output='EXT-1')
        with self.assertRaises(PermissionError):
            host.select(tablet, *AUDIO)
        phone = host.connect('iphone', 'call', allowed_roles=AUDIO)
        self.assertEqual(set(host.snapshot()), {('display', 'EXT-1')})
        audio = host.select(phone, *AUDIO)
        other = host.connect('other', 'input', allowed_roles=['mic'])
        before = host.snapshot()
        with self.assertRaises(PermissionError):
            host.select(other, *AUDIO)
        self.assertEqual(host.snapshot(), before)
        mic = host.select(other, 'mic')['mic']
        self.assertFalse(host.permits(phone, 'mic', audio['mic']))
        self.assertTrue(host.permits(other, 'mic', mic))
        self.assertTrue(host.permits(phone, 'speaker', audio['speaker']))
        host.disconnect(other)
        self.assertNotIn(('mic', None), host.snapshot())
        self.assertFalse(host.permits(phone, 'mic', audio['mic']))

    def test_loss_never_selects_an_authorized_bystander(self):
        host = WorkspaceRoles('linux')
        host.connect('room', 'idle', allowed_roles=AUDIO)
        for device, output in OUTPUTS.items():
            tablet = host.connect(device, 'screen', allowed_roles=['display', *AUDIO])
            host.select(tablet, 'display', output=output)
        displays = host.snapshot()
        phone = host.connect('iphone', 'call', allowed_roles=AUDIO)
        audio = host.select(phone, *AUDIO)
        self.assertTrue(host.disconnect(phone))
        self.assertEqual(host.snapshot(), displays)
        for role in AUDIO:
            self.assertFalse(host.permits(phone, role, audio[role]))
        with self.assertRaises(PermissionError):
            host.select(phone, *AUDIO)

    def test_reconnect_fences_old_transport_even_with_reused_session_id(self):
        host = WorkspaceRoles('linux')
        old = host.connect('iphone', 'call', allowed_roles=AUDIO)
        stale = host.select(old, *AUDIO)
        phone = host.connect('iphone', 'call', allowed_roles=AUDIO)
        self.assertGreater(phone.generation, old.generation)
        self.assertEqual(host.snapshot(), {})
        active = host.select(phone, *AUDIO)
        foreign = WorkspaceRoles('other').connect('iphone', 'call', allowed_roles=AUDIO)
        for wrong in (old, foreign, replace(phone), replace(phone, session_id='other'),
                      replace(phone, device_id='ipad')):
            self.assertFalse(host.disconnect(wrong))
            self.assertFalse(host.revoke(wrong))
            self.assertFalse(host.permits(wrong, 'mic', active['mic']))
            with self.assertRaises(PermissionError):
                host.select(wrong, *AUDIO)
        for role in AUDIO:
            self.assertFalse(host.permits(old, role, stale[role]))
            self.assertFalse(host.permits(phone, role, stale[role]))
            self.assertTrue(host.permits(phone, role, active[role]))
        self.assertFalse(host.permits(phone, 'speaker', active['mic']))

    def test_display_move_collision_and_late_release_leave_audio_alone(self):
        host = WorkspaceRoles('linux')
        one = host.connect('one', 'a', allowed_roles=['display', *AUDIO])
        two = host.connect('two', 'b', allowed_roles=['display', *AUDIO])
        leases = host.select(one, 'display', *AUDIO, output='left')
        host.select(two, 'display', output='right')
        before = host.snapshot()
        with self.assertRaises(ValueError):
            host.select(two, 'display', *AUDIO, output='left')
        self.assertEqual(host.snapshot(), before)
        moved = host.select(one, 'display', output='center')['display']
        self.assertNotIn(('display', 'left'), host.snapshot())
        self.assertFalse(host.deselect(one, leases['display']))
        self.assertFalse(host.deselect(two, moved))
        self.assertTrue(host.permits(one, 'display', moved))
        self.assertTrue(host.deselect(one, moved))
        for role in AUDIO:
            self.assertTrue(host.permits(one, role, leases[role]))

    def test_revocation_withdraws_active_and_unused_grants(self):
        host = WorkspaceRoles('linux')
        phone = host.connect('iphone', 'call', allowed_roles=[*AUDIO, 'camera', 'usb'])
        leases = host.select(phone, *AUDIO, 'camera')
        self.assertTrue(host.revoke(phone, 'mic', 'usb'))
        self.assertFalse(host.permits(phone, 'mic', leases['mic']))
        for role in ('mic', 'usb'):
            with self.assertRaises(PermissionError):
                host.select(phone, role)
        for role in ('speaker', 'camera'):
            self.assertTrue(host.permits(phone, role, leases[role]))
        host.revoke(phone)
        self.assertEqual(host.snapshot(), {})
        with self.assertRaises(PermissionError):
            host.select(phone, 'camera')
        fresh = host.connect('iphone', 'new', allowed_roles=['usb'])
        usb = host.select(fresh, 'usb')['usb']
        self.assertTrue(host.permits(fresh, 'usb', usb))
        with self.assertRaises(PermissionError):
            host.select(fresh, *AUDIO)

    def test_invalid_requests_cannot_replace_live_state(self):
        host = WorkspaceRoles('linux')
        phone = host.connect('iphone', 'call', allowed_roles=AUDIO)
        host.select(phone, *AUDIO)
        before = host.snapshot()
        with self.assertRaises(ValueError):
            host.connect('iphone', 'next', allowed_roles=['audio'])
        for roles, output in [(('display',), None), (('display',), ' '), (AUDIO, 'x'),
                              (('audio',), None), (('mic', 'mic'), None), ((), None)]:
            with self.assertRaises(ValueError):
                host.select(phone, *roles, output=output)
        self.assertEqual(host.snapshot(), before)


if __name__ == '__main__':
    if sys.argv[1:] == ['--demo']:
        for event, routes in scenario(('ipad', 'android')):
            print(event, {slot or role: lease.session.device_id
                          for (role, slot), lease in sorted(routes.items())})
    else:
        unittest.main()
