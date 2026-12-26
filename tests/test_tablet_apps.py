import contextlib
import json
import os
import struct
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import broker
import tablet_apps as tablet
import tablet_control
from delivery import Fanout, Viewer


TABLET = 'SCREENFERRY-IPAD-01234567'
DESK = 'eDP-1'


class Display(tablet._Hyprland):
    """Exercise the real client filtering; model only Hyprland IPC and dispatch."""

    def __init__(self):
        self.primary = TABLET
        self.screens = {DESK: 1, TABLET: 2, 'DP-1': 3, 'DAYLIGHT-DC1': 4}
        self.workspaces = {name: str(i) for name, i in self.screens.items()}
        self.focused = DESK
        self.clients = {}
        self.busy = False

    def add(self, key, name='Editor', screen=DESK, **attrs):
        self.clients[key] = dict(stableId=key, address='0x' + key, monitor=self.screens[screen],
                                 workspace=dict(address=self.workspaces[screen]), initialClass=name,
                                 mapped=True, acceptsInput=True, hidden=False, pinned=False, grouped=[],
                                 pid=123, title='Untitled', floating=False, at=[15, 25], size=[800, 600],
                                 fullscreen=0, fullscreenClient=0, focusHistoryID=0, **{'class': name})
        self.clients[key].update(attrs)

    def _json(self, command):
        if self.busy:
            self.busy = False
            raise tablet.CompositorBusy()
        if command == 'j/monitors':
            return [dict(name=name, id=i, focused=name == self.focused,
                         activeWorkspace=dict(address=self.workspaces[name])) for name, i in self.screens.items()]
        if command == 'j/clients':
            return list(self.clients.values())
        raise AssertionError(command)

    def place(self, w, output, workspace, single):
        self.clients[w.key].update(monitor=self.screens[output], workspace=dict(address=workspace),
                                   floating=False, fullscreen=2 if single else 0, fullscreenClient=0)

    def restore(self, w, home, child=False):
        target = home.output if home.output in self.screens else self.primary
        workspace = home.workspace if target == home.output else self.workspaces[target]
        self.clients[w.key].update(monitor=self.screens[target], workspace=dict(address=workspace),
                                   floating=home.floating, fullscreen=home.fullscreen, fullscreenClient=home.client)

    def window(self, key):
        return self.windows(relations=False, placement=True)[key]


class TabletAppsTests(unittest.TestCase):
    def setUp(self):
        self.wm = Display()
        self.enterContext(patch.object(tablet, '_Hyprland', return_value=self.wm))
        self.place = self.enterContext(patch.object(tablet, '_place', side_effect=Display.place))
        self.enterContext(patch.object(tablet.time, 'sleep'))
        self.launch = self.enterContext(patch.object(tablet, '_launch_detached'))
        self.app = Mock()
        self.app.get_display_name.return_value = 'Text Editor'
        self.app.get_startup_wm_class.return_value = 'EDITOR'
        self.enterContext(patch.object(tablet, '_applications', return_value={'org.test.Edit.desktop': self.app}))

    def test_picker_distinguishes_windows_and_launchers_and_omits_unsafe_clients(self):
        self.wm.add('1', title='Letter', focusHistoryID=3, acceptsInput=False)
        self.wm.add('2', name='Runner', workspace=dict(address='name:Code'))
        self.wm.add('3', name='pinentry')
        self.wm.add('4', screen='DAYLIGHT-DC1')
        self.wm.add('5', grouped=['0x5'])
        self.wm.add('6', workspace=dict(address='special:notes'))
        self.assertEqual(tablet.choices(), [
            ('window:2', 'Runner', 'Untitled · Workspace Code', None),
            ('window:1', 'Text Editor', 'Letter · Workspace 1', self.app.get_icon()),
            ('app:org.test.Edit.desktop', 'Text Editor', 'New window', self.app.get_icon()),
        ])

    def test_validate_every_token_before_launch_or_move(self):
        self.wm.add('1')
        for invalid in ('window:gone', 'app:Text Editor', 'window:1', 'app:missing.desktop'):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                tablet.TabletApps(TABLET, ['app:org.test.Edit.desktop', 'window:1', invalid]).start()
        self.launch.assert_not_called()
        self.place.assert_not_called()

    def test_launch_only_takes_new_matching_window_not_uncovered_or_unrelated_client(self):
        self.wm.add('1', hidden=True)
        self.wm.add('2')
        self.wm.focused = TABLET
        self.wm._eval = Mock(side_effect=lambda code: setattr(self.wm, 'focused', DESK))

        def launch(key):
            self.assertEqual(key, 'org.test.Edit.desktop')
            self.assertEqual(self.wm.focused, DESK)
            self.wm.clients['1']['hidden'] = False
            self.wm.add('3', name='Unrelated')
            self.wm.add('4', workspace=dict(address='name:writing'))

        self.launch.side_effect = launch
        session = tablet.TabletApps(TABLET, ['app:org.test.Edit.desktop'])
        session.start()
        self.assertEqual([self.wm.window(k).output for k in '1234'], [DESK, DESK, DESK, TABLET])
        self.assertEqual(self.wm.window('4').fullscreen, 2)
        session.close()
        self.assertEqual(self.wm.window('4').workspace, 'name:writing')

    def test_activation_without_unique_new_window_never_takes_a_sibling(self):
        self.wm.add('1')
        self.launch.side_effect = lambda key: self.wm.add('2', name='Unrelated')
        with patch.object(tablet.time, 'monotonic', side_effect=[0, 1, 2, 12]), self.assertRaises(RuntimeError):
            tablet.TabletApps(TABLET, ['app:org.test.Edit.desktop']).start()
        self.launch.side_effect = lambda key: (self.wm.add('3'), self.wm.add('4'))
        with self.assertRaises(RuntimeError):
            tablet.TabletApps(TABLET, ['app:org.test.Edit.desktop']).start()
        self.place.assert_not_called()

    def live(self, *, pick_apps=False):
        self.app.get_icon.return_value = None
        self.wm.add('1', floating=True, workspace=dict(address='name:notes'))
        self.wm.add('2')
        self.wm.add('3')
        session = tablet.TabletApps(TABLET, [] if pick_apps else ['window:1'])
        session.start(pick_apps=pick_apps)
        self.addCleanup(session.close)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'test.sock'
        self.enterContext(patch.object(tablet_control, '_path', return_value=path))
        self.fan = Fanout(b'')
        self.control = tablet_control.TabletControl(session, self.fan, self.enterContext(contextlib.ExitStack()))
        self.owner = Viewer()
        self.fan.viewers[self.owner] = True
        with self.fan.lock:
            self.control.attach(self.owner)

    def action(self, op, key):
        return json.loads(self.control._handle(json.dumps({'op': op, 'id': key}).encode()))

    def test_only_explicit_picker_can_start_empty_and_never_adopts_existing_windows(self):
        self.wm.add('1')
        with self.assertRaises(RuntimeError):
            tablet.TabletApps(TABLET, []).start()
        with self.assertRaises(RuntimeError):
            tablet.TabletApps(TABLET, ['window:1']).start(pick_apps=True)
        self.wm.add('2', screen=TABLET)
        with self.assertRaisesRegex(RuntimeError, 'already contains'):
            tablet.TabletApps(TABLET, []).start(pick_apps=True)
        self.place.assert_not_called()
        self.launch.assert_not_called()

    def test_parked_picker_handoff_only_greets_owner_and_resumes_on_fresh_keyframe(self):
        self.live(pick_apps=True)
        empty = struct.pack('>IQ', 0, 7)
        self.assertEqual(self.owner.app_notice, empty)
        self.fan.publish(b'bare desktop', True)
        self.assertTrue(self.owner.empty())
        self.place.assert_not_called()
        self.launch.assert_not_called()
        hold, new = Viewer(), Viewer()
        self.fan.viewers.update({hold: False, new: False})
        with self.fan.lock:
            self.control.probe(self.owner)
            self.control.post(self.owner, b'{"op":"bring","id":"2"}')
            self.control.attach(new)
            self.control.post(hold, b'{"op":"bring","id":"3"}')
        self.control.poll()
        self.fan.reset()
        self.fan.publish(b'resized desktop', True)
        self.assertTrue(new.empty())
        self.assertEqual(new.app_notice, empty)
        self.assertIsNone(hold.app_notice)
        with self.fan.lock:
            self.control.probe(new)
            self.control.post(new, b'{"op":"list"}')
        self.control.poll()
        self.assertEqual(json.loads(new.app_reply[12:])['here'], [])
        self.assertIsNone(hold.app_reply)
        self.assertIsNone(self.owner.app_reply)
        self.assertIn('error', self.action('bring', 'missing'))
        self.assertTrue(self.fan.paused)
        self.assertEqual([r['id'] for r in self.action('bring', '1')['here']], ['1'])
        self.assertEqual(new.app_notice, struct.pack('>IQ', 0, 6))
        self.fan.publish(b'delta', False)
        self.fan.publish(b'first selected picture', True)
        self.assertEqual(new.get_nowait(), b'first selected picture')
        self.control.apps.close()
        self.assertEqual(self.wm.window('1').workspace, 'name:notes')

    def test_broker_can_resize_and_exit_parked_without_ever_starting_video(self):
        output = 'SCREENFERRY-IPAD-APPS-0123456789abcdef'
        self.wm.screens[output] = 5
        self.wm.workspaces[output] = '5'
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        argv = ['broker.py', output, '1280', '720', '1.6', '12', 'software',
                '--extend', '--tablet-window', '--pick-apps']
        fan = Fanout(b'')
        fan.last_active = -float('inf')  # expire the broker after one pass
        with patch.object(sys, 'argv', argv), patch.object(broker, 'Fanout', return_value=fan), \
                patch.object(broker, 'configure', return_value=(1280, 720, 1280, 720)), \
                patch.object(broker, 'find', return_value={}), patch.object(broker, 'set_mode'), \
                patch.object(fan, 'take_window', return_value=(720, 1280)), \
                patch.object(broker.subprocess, 'Popen', side_effect=AssertionError('captured desktop')):
            broker.main()
        self.assertEqual(struct.unpack_from('>HH', fan.header), (720, 1280))
        self.assertTrue(fan.paused)
        self.assertFalse(broker.path_for(output).exists())
        self.assertFalse(tablet_control._path(output).exists())

    def test_live_same_titles_put_only_one_park_then_resume(self):
        self.live()
        state = self.action('bring', '2')
        self.assertEqual({r['id'] for r in state['here']}, {'1', '2'})
        self.assertEqual(len({r['detail'] for r in state['here']}), 2)
        self.assertEqual([r['id'] for r in state['windows']], ['3'])
        self.assertEqual([self.wm.window(k).fullscreen for k in '12'], [0, 0])
        self.action('put', '1')
        self.assertEqual(self.wm.window('1').workspace, 'name:notes')
        self.assertTrue(self.wm.window('1').floating)
        self.assertEqual(self.wm.window('2').fullscreen, 2)
        self.assertIn('error', self.action('put', '1'))
        self.assertIn('error', self.action('put', '2'))  # pre-picker client
        self.assertEqual(self.wm.window('2').output, TABLET)
        with self.fan.lock:
            self.control.probe(self.owner)
        self.fan.publish(b'old picture', True)
        self.assertEqual(self.action('put', '2')['here'], [])
        self.fan.publish(b'bare desktop', True)
        self.assertTrue(self.owner.empty())
        self.assertTrue(self.fan.paused)
        self.assertEqual([self.wm.window(k).output for k in '123'], [DESK] * 3)
        self.assertNotIn('error', self.action('bring', '1'))
        self.fan.publish(b'broken delta', False)
        self.fan.publish(b'new picture', True)
        self.assertEqual(self.owner.get_nowait(), b'new picture')
        self.assertEqual(self.wm.window('1').fullscreen, 2)
        self.assertEqual([self.wm.window(k).output for k in '23'], [DESK, DESK])

    def test_live_stale_id_failed_move_and_untrusted_launch_leave_original_selection(self):
        self.live()
        del self.wm.clients['2']
        self.wm.add('4', address='0x2')
        self.assertIn('error', self.action('bring', '2'))
        self.assertIn('error', self.action('launch', '/tmp/fake.desktop'))
        self.launch.assert_not_called()

        def lost_reply(*args):
            Display.place(*args)
            raise RuntimeError('lost reply')

        self.place.side_effect = lost_reply
        self.assertEqual(self.action('bring', '4')['error'], 'lost reply')
        self.assertEqual([self.wm.window(k).output for k in '134'], [TABLET, DESK, DESK])
        self.assertEqual(self.wm.window('1').fullscreen, 2)

    def test_live_launch_repeatedly_only_takes_new_instances(self):
        self.live()
        keys = iter(('4', '5'))
        self.launch.side_effect = lambda key: self.wm.add(next(keys))
        for _ in range(2):
            state = self.action('launch', 'org.test.Edit.desktop')
        self.assertEqual({r['id'] for r in state['here']}, {'1', '4', '5'})
        self.assertEqual({r['id'] for r in state['windows']}, {'2', '3'})
        self.control.apps.close()
        self.assertEqual([self.wm.window(k).output for k in '12345'], [DESK] * 5)

    def test_live_handoff_discards_old_actions_and_never_broadcasts_catalog(self):
        self.live()
        new = Viewer()
        self.fan.viewers[new] = True
        with self.fan.lock:
            self.control.probe(self.owner)
            self.control.post(self.owner, b'{"op":"bring","id":"2"}')
            self.control.attach(new)
            self.control.post(new, b'{"op":"bring","id":"3"}')
        self.control.poll()
        self.assertEqual([self.wm.window(k).output for k in '23'], [DESK, DESK])
        self.assertIsNone(new.app_reply)
        with self.fan.lock:
            self.control.probe(new)
            self.control.post(self.owner, b'{"op":"bring","id":"2"}')
            self.control.post(new, b'{"op":"list"}')
        self.control.poll()
        self.assertIsNone(self.owner.app_reply)
        self.assertEqual([r['id'] for r in json.loads(new.app_reply[12:])['here']], ['1'])

    def test_live_refuses_to_follow_a_switched_empty_workspace(self):
        self.live()
        with self.fan.lock:
            self.control.probe(self.owner)
        self.action('put', '1')
        self.wm.workspaces[TABLET] = '99'
        with self.assertRaisesRegex(RuntimeError, 'switched workspaces'):
            self.action('bring', '2')
        self.assertEqual(self.wm.window('2').output, DESK)
        self.assertTrue(self.fan.paused)

    def test_tiles_reflow_to_fullscreen_then_end_without_taking_reused_address(self):
        self.wm.add('1', floating=True)
        self.wm.add('2', fullscreen=2, fullscreenClient=2)
        self.wm.add('3')
        session = tablet.TabletApps(TABLET, ['window:1', 'window:2'])
        session.start()
        for key in '12':
            w = self.wm.window(key)
            self.assertEqual((w.output, w.floating, w.fullscreen), (TABLET, False, 0))
        del self.wm.clients['2']
        self.wm.add('4', address='0x2')
        self.wm.busy = True
        session.tick()
        self.assertEqual(self.wm.window('1').fullscreen, 2)
        self.wm.add('5', floating=True, screen=TABLET)
        self.wm.add('6', floating=True)
        session.tick()
        self.assertEqual(self.wm.window('5').output, TABLET)
        self.assertEqual(self.wm.window('6').output, DESK)
        del self.wm.clients['1']
        with self.assertRaisesRegex(RuntimeError, 'last selected'):
            session.tick()
        session.close()
        self.assertEqual([self.wm.window(k).output for k in '345'], [DESK, DESK, DESK])
        self.assertTrue(self.wm.window('5').floating)

    def test_partial_move_rolls_back_all_homes_even_when_one_return_is_busy(self):
        self.wm.add('1', floating=True, workspace=dict(address='name:notes'))
        self.wm.add('2', screen='DP-1', fullscreen=2, fullscreenClient=1)
        homes = [self.wm.window(k) for k in '12']

        def interrupted(*args):
            Display.place(*args)
            if args[1].key == '2':
                raise RuntimeError('lost reply')

        def busy_once(w, home):
            if self.wm.restore.call_count == 1:
                raise tablet.CompositorBusy()
            Display.restore(self.wm, w, home)

        self.place.side_effect = interrupted
        self.wm.restore = Mock(side_effect=busy_once)
        session = tablet.TabletApps(TABLET, ['window:1', 'window:2'])
        with self.assertRaisesRegex(RuntimeError, 'lost reply'):
            session.start()
        self.assertEqual([self.wm.window(k) for k in '12'], homes)
        session.close()

    def test_return_interrupted_after_the_move_still_restores_floating_and_fullscreen(self):
        self.wm.add('1', floating=True, fullscreen=1, fullscreenClient=1)
        home = self.wm.window('1')
        session = tablet.TabletApps(TABLET, ['window:1'])
        session.start()

        def interrupted(w, home):
            if self.wm.restore.call_count == 1:
                self.wm.clients[w.key].update(monitor=self.wm.screens[DESK])
                raise RuntimeError('interrupted')
            Display.restore(self.wm, w, home)

        self.wm.restore = Mock(side_effect=interrupted)
        session.close()
        self.assertEqual(self.wm.window('1'), home)

    def test_reused_address_on_tablet_is_not_restored_as_the_old_window(self):
        self.wm.add('1', floating=True)
        session = tablet.TabletApps(TABLET, ['window:1'])
        session.start()
        del self.wm.clients['1']
        self.wm.add('2', screen=TABLET, address='0x1')
        session.close()
        self.assertEqual(self.wm.window('2').output, TABLET)

    def test_renumbered_tablet_keeps_selection_and_restores_original_homes(self):
        self.wm.add('1')
        self.wm.add('2', screen='DP-1')
        homes = [self.wm.window(k) for k in '12']
        session = tablet.TabletApps(TABLET, ['window:1', 'window:2'])
        session.start()
        self.wm.workspaces[TABLET] = '322'
        for key in '12':
            self.wm.clients[key]['workspace']['address'] = '322'
        session.tick()
        self.wm.clients['1']['floating'] = True
        session.tick()
        self.assertFalse(self.wm.window('1').floating)
        self.assertEqual([self.wm.window(k).workspace for k in '12'], ['322', '322'])
        session.close()
        self.assertEqual([self.wm.window(k) for k in '12'], homes)

    def test_renumber_cannot_follow_a_partial_selection_or_a_replaced_output(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                self.wm.add('1')
                self.wm.add('2')
                session = tablet.TabletApps(TABLET, ['window:1', 'window:2'])
                session.start()
                self.wm.workspaces[TABLET] = '322' if not replaced else '332'
                self.wm.clients['1']['workspace']['address'] = self.wm.workspaces[TABLET]
                if replaced:
                    self.wm.screens[TABLET] = 5
                    for key in '12':
                        self.wm.clients[key].update(monitor=5, workspace=dict(address='332'))
                with self.assertRaisesRegex(RuntimeError, 'switched'):
                    session.tick()
                session.close()

    def test_switching_tablet_workspace_stops_capture_and_unplugged_home_falls_back_to_desktop(self):
        self.wm.add('1', screen='DP-1', floating=True)
        session = tablet.TabletApps(TABLET, ['window:1'])
        session.start()
        del self.wm.screens['DP-1']
        self.wm.workspaces[TABLET] = '9'
        self.wm.add('2', screen=TABLET)
        with self.assertRaisesRegex(RuntimeError, 'switched'):
            session.tick()
        session.close()
        w = self.wm.window('1')
        self.assertEqual((w.output, w.workspace, w.floating, w.fullscreen), (DESK, '1', True, 0))
        self.assertEqual(self.wm.window('2').output, TABLET)

    def test_unselected_sibling_on_tablet_stops_capture_but_is_not_moved(self):
        self.wm.add('1')
        self.wm.add('2', floating=True)
        session = tablet.TabletApps(TABLET, ['window:1'])
        session.start()
        self.wm.clients['2'].update(monitor=self.wm.screens[TABLET], workspace=dict(address='2'))
        with self.assertRaises(RuntimeError):
            session.tick()
        session.close()
        self.assertEqual(self.wm.window('2').output, TABLET)


if __name__ == '__main__':
    unittest.main()
