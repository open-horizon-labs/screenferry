import json
import os
import threading
from pathlib import Path
import queue
import socket
import struct
import tempfile
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import spatial_workspace as spatial
from broker import FleetSpatial
from delivery import Fanout, Viewer
from spatial import Atlas, WorkspaceService


DESKTOP = 'SCREENFERRY-IPAD-0abc1234'
PHYSICAL = 'eDP-1'
FOREIGN = 'SCREENFERRY-APP-01abcdef-3'


def output(i):
    return f'SCREENFERRY-APP-0abc1234-{i}'


class Compositor(spatial._Hyprland):
    """Model only the compositor boundary; use the real client/parent join."""

    def __init__(self, primary):
        self.primary = primary
        self.outputs = {DESKTOP: 11, PHYSICAL: 3, FOREIGN: 5}
        self.clients = {}
        self.relations = {}
        self.focused = None
        self.focused_output = DESKTOP
        self.sizes = {}
        self.modes = {}
        self.reject_layout = False
        self.reject_mode = False

    def add(self, key, monitor=DESKTOP, parent=None, modal=False, transient=False,
            override=False, address=None, name='Browser', workspace='41', **attrs):
        address = address or f'0x{key}'
        self.clients[key] = dict(stableId=key, address=address, monitor=self.outputs[monitor],
                                 workspace=dict(address=workspace), initialClass=name, mapped=True,
                                 acceptsInput=True, hidden=False, pinned=False, grouped=[], pid=4321,
                                 title='Same title', floating=False, at=[10, 25], size=[893, 702],
                                 fullscreen=0, fullscreenClient=0, focusHistoryID=0, **{'class': name})
        self.clients[key].update(attrs)
        self.relations[address] = [self.clients[parent]['address'] if parent else '', modal, transient, override]

    def _json(self, query):
        if query == 'j/monitors':
            return [dict(id=number, name=name, x=number * 2240, y=0, scale=1, transform=0, refreshRate=60,
                         focused=name == self.focused_output,
                         activeWorkspace=dict(address='100' if number > 100 else '41'),
                         width=self.modes.get(name, (2240, 1260))[0], height=self.modes.get(name, (2240, 1260))[1])
                    for name, number in self.outputs.items()]
        if query == 'j/clients':
            return list(self.clients.values())
        if query == '/screenferry:relations1 ' + self.primary:
            return self.relations
        raise AssertionError(query)

    def layout(self, rects, desktop=None):
        sizes = {i: rect[2:] for i, rect in rects.items() if i}
        if self.reject_layout:
            raise RuntimeError('layout failed')
        for i in self.sizes.keys() - sizes.keys():
            monitor = self.outputs.pop(output(i))
            if output(i) == self.focused_output:
                self.focus()
            if any(c['monitor'] == monitor for c in self.clients.values()):
                raise AssertionError('Output unplugged before windows returned')
        for i in sizes:
            self.outputs[output(i)] = 100 + i
        self.sizes = sizes
        return 1

    def _set_mode(self, name, size, x, y, scale, fps):
        if self.reject_mode:
            self.reject_mode = False
            raise RuntimeError('mode failed')
        self.modes[name] = size

    def host(self, w, name, child=False):
        self.clients[w.key].update(monitor=self.outputs[name], workspace=dict(address='100'),
                                   fullscreen=w.fullscreen if child else 2)

    def restore(self, w, home, child=False):
        self.clients[w.key].update(monitor=self.outputs[home.output], workspace=dict(address=home.workspace or '41'),
                                   floating=home.floating, fullscreen=home.fullscreen, fullscreenClient=home.client)

    def focus(self, w=None, *, if_active=False):
        if if_active and self.focused != w.key:
            return
        self.focused = w.key if w else DESKTOP
        self.focused_output = w.output if w else DESKTOP

    def on(self, key):
        return self.windows()[key].output


class FleetWorkspaceTests(unittest.TestCase):
    device = '001122330abc1234'
    desktop = 'SCREENFERRY-IPAD-' + device

    def setUp(self):
        self.guard, child = socket.socketpair()
        self.enterContext(self.guard)
        self.enterContext(child)
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, SCREENFERRY_FLEET='1', SCREENFERRY_FLEET_DEVICE=self.device,
                                     SCREENFERRY_FLEET_PID=str(os.getpid()), SCREENFERRY_FLEET_GENERATION='27',
                                     SCREENFERRY_FLEET_INPUT='trackpad', SCREENFERRY_FLEET_SPATIAL=str(child.fileno())))
        self.lease = FleetSpatial(self.desktop)
        self.wm = Compositor(self.desktop)
        self.wm.outputs[self.desktop] = self.wm.outputs.pop(DESKTOP)
        self.wm.focused_output = self.desktop
        self.wm.outputs['HEADLESS-1'] = 7
        self.wm.outputs['SCREENFERRY-ANDROID-0123456789abcdef'] = 8
        for name in self.wm.outputs:
            self.wm.add(name, name, title=name)
        self.wm.add('modal', self.desktop, parent=self.desktop, modal=True)
        self.wm.add('other', FOREIGN, parent=self.desktop, modal=True)
        self.enterContext(patch.object(spatial, '_Hyprland', return_value=self.wm))
        self.enterContext(patch.object(spatial, '_applications', side_effect=AssertionError('launcher exposed')))
        self.enterContext(patch('only.layout_changed', side_effect=AssertionError('global profile changed')))
        self.epoch = 0
        self.locked = False
        self.visible = None
        self.enterContext(patch('spatial.compositor', side_effect=self.plugin))
        self.hub = Fanout(b'header', directory=Path(root))
        self.service = self.hub.workspace = WorkspaceService(self.desktop, 2240, 1260, self.hub.workspace_state,
                                                             (2240, 1260), fleet=self.lease)
        self.addCleanup(self.service.close)
        self.client, server = socket.socketpair()
        self.client.settimeout(1)
        self.thread = threading.Thread(target=self.hub.serve, args=(server,), daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.enterContext(self.client)
        self.assertEqual(self.client.recv(6), b'header')

    def plugin(self, command):
        op, name, *values = command.split()
        self.assertEqual(name, self.desktop)
        if op == 'screenferry:fleet1':
            self.assertEqual(values, ['27', str(self.epoch)])
            return 'locked' if self.locked else 'ok'
        if op == 'screenferry:layout1':
            self.epoch = int(values[0])
            self.wm.layout({int(values[i]): tuple(map(int, values[i+1:i+5])) for i in range(5, len(values), 5)})
        elif op == 'screenferry:desktop1':
            self.visible = int(values[0])
        else:
            self.fail(f'Unscoped compositor command: {op}')
        return 'ok'

    def next_state(self):
        while True:
            header = self.client.recv(12, socket.MSG_WAITALL)
            size, pts = struct.unpack('>IQ', header)
            body = self.client.recv(size, socket.MSG_WAITALL)
            if pts == 4:
                continue
            self.assertEqual(pts, 5)
            return json.loads(body)

    def command(self, op, **fields):
        body = json.dumps(dict(op=op, **fields)).encode()
        self.client.sendall(struct.pack('>BHHH', 14, 0, 0, len(body)) + body)
        return self.next_state()

    def bring(self):
        self.client.sendall(b'W' + self.device.encode())
        state = self.next_state()
        self.assertEqual(state['focusDesktop'], 0)
        self.assertNotIn('edgeResistance', state)
        self.assertFalse(state['autoOpen'])
        self.assertTrue(state['supportsDesktopVisibility'])
        self.command('desktopVisibility', visible=False)
        self.assertEqual(self.visible, 0)
        picker = self.command('palette')
        self.assertEqual(picker['catalog'], [])
        self.assertEqual([item['title'] for item in picker['windows']], [self.desktop])
        brought = self.command('bring', window=picker['windows'][0]['id'])
        self.assertEqual([app['id'] for app in brought['apps']], [1])
        self.assertEqual(self.wm.on(self.desktop), output(1))
        self.assertEqual(self.wm.on('modal'), output(1))
        self.assertEqual(self.wm.on('other'), FOREIGN)
        return brought

    def test_parked_workspace_cannot_be_listed_or_brought_with_an_old_choice(self):
        self.client.sendall(b'W' + self.device.encode())
        self.next_state()
        self.wm.add('tablet', self.desktop, workspace='23', title='Tablet only')
        choices = self.command('palette')['windows']
        self.assertEqual([w['title'] for w in choices], [self.desktop])
        self.wm.clients[self.desktop]['workspace']['address'] = '23'
        self.assertIn('error', self.command('bring', window=choices[0]['id']))
        self.assertFalse(self.command('refresh')['windows'])
        self.assertFalse(self.wm.sizes)

    def test_wrong_device_cannot_receive_state_or_an_atlas(self):
        self.client.sendall(b'W' + b'f' * 16)
        self.assertEqual(self.client.recv(1), b'')

    def test_picker_control_and_disconnect_return_only_the_selected_app(self):
        state = self.bring()
        self.assertNotIn('error', self.command('focus', id=1))
        resized = self.command('resize', id=1, width=1280, height=720)
        self.assertGreater(resized['epoch'], state['epoch'])
        self.assertEqual(resized['apps'][0]['width'], 1280)
        self.assertEqual(self.command('put', id=1)['apps'], [])
        self.assertEqual(self.wm.on(self.desktop), self.desktop)
        picker = self.command('refresh')
        self.command('bring', window=picker['windows'][0]['id'])
        self.assertEqual(self.wm.on(self.desktop), output(2))
        self.guard.close()
        self.service.thread.join(1)
        self.assertFalse(self.service.thread.is_alive())
        self.assertEqual(self.wm.on(self.desktop), self.desktop)
        self.assertEqual(self.wm.on('modal'), self.desktop)
        self.assertEqual(self.wm.on('other'), FOREIGN)
        self.assertNotIn(output(2), self.wm.outputs)

    def test_reject_desktop_access_launch_and_hotkeys_then_restore_on_lock(self):
        self.bring()
        for op, fields in [('shortcuts', {}), ('launch', dict(app='term.desktop')), ('focus', dict(id=0)),
                           ('resize', dict(id=0, width=1440, height=900)), ('autoOpen', dict(enabled=True)),
                           ('edgeResistance', dict(enabled=True)), ('bring', dict(window='0x1234')),
                           ('launcherIcons', dict(app='term.desktop')), ('focus', dict(id=88))]:
            with self.subTest(op=op):
                self.assertIn('error', self.command(op, **fields))
        self.locked = True
        self.service.thread.join(1)
        self.assertFalse(self.service.thread.is_alive())
        self.assertEqual(self.wm.on(self.desktop), self.desktop)

    def test_trackpad_requires_selected_role_exact_app_and_current_epoch(self):
        epoch = self.bring()['epoch']
        sink, channel = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.enterContext(sink)
        self.enterContext(channel)
        sink.settimeout(1)
        point = struct.pack('>BHHh', 1, 123, 456, 0)
        def send(i, e):
            self.client.sendall(struct.pack('>BHHH', 15, i, e, 7) + point)
        with patch('ipad_input.open_channel', return_value=channel) as bind, \
                patch('subprocess.Popen', side_effect=AssertionError('global pointer created')):
            self.lease.trackpad = False
            send(1, epoch)
            self.command('refresh')
            self.lease.trackpad = True
            send(0, epoch)
            send(2, epoch)
            send(1, epoch - 1)
            self.command('refresh')
            bind.assert_not_called()
            send(1, epoch)
            self.assertEqual(sink.recv(7), struct.pack('>BHHH', 19, 0, 0, 4))
            self.assertEqual(sink.recv(7), point)
            bind.assert_called_once_with(os.environ, output(1), self.device, 27, ['trackpad'], spatial_epoch=epoch)
            self.command('putAll')
            self.assertEqual(sink.recv(7), b'')


class SessionHomeTests(unittest.TestCase):
    def setUp(self):
        self.wm = Compositor(DESKTOP)
        self.enterContext(patch.object(spatial, '_Hyprland', return_value=self.wm))
        self.active = '2'
        query = self.wm._json

        def snapshot(command):
            rows = query(command)
            if command == 'j/monitors':
                for m in rows:
                    m.update(focused=m['name'] == PHYSICAL, activeWorkspace=dict(address=self.active))
            return rows
        self.wm._json = snapshot
        del self.wm.outputs[DESKTOP]

    def plug(self):
        self.homes = spatial.SessionHomes(DESKTOP)
        self.wm.outputs[DESKTOP] = 11

    def unplug(self):
        self.homes.collect()
        del self.wm.outputs[DESKTOP]
        for c in self.wm.clients.values():
            if c['monitor'] == 11:
                c['monitor'] = self.wm.outputs[PHYSICAL]

    def test_only_screen_and_put_away_do_not_replace_original_homes(self):
        self.wm.add('1', PHYSICAL, workspace='name:writing', floating=True)
        self.wm.add('2', PHYSICAL, workspace='4')
        self.plug()
        for c in self.wm.clients.values():
            c.update(monitor=11, workspace=dict(address='115'))
        space = spatial.SpatialWorkspace(DESKTOP, Atlas(DESKTOP, 2240, 1260).plan, self.wm.layout)
        space.command(dict(op='bring', window=space.snapshot(True)['windows'][0]['id']))
        space.command(dict(op='put', id=1))
        space.close()
        self.wm.add('3', DESKTOP, workspace='112')
        self.wm.add('4', FOREIGN, workspace='81')
        self.wm.add('5', PHYSICAL, workspace='9')
        self.unplug()
        self.homes.restore()
        self.assertEqual({k: w.workspace for k, w in self.wm.windows().items()},
                         {'1': 'name:writing', '2': '4', '3': '2', '4': '81', '5': '9'})

    def test_waits_through_fallback_and_panel_overlap_before_restoring(self):
        self.wm.add('1', PHYSICAL, workspace='1')
        self.wm.add('2', PHYSICAL, workspace='4')
        self.plug()
        for c in self.wm.clients.values():
            c.update(monitor=11, workspace=dict(address='112'))
        self.homes.collect()
        self.wm.outputs = {'FALLBACK': 8}
        for c in self.wm.clients.values():
            c.update(monitor=8, workspace=dict(address='52'))

        def hotplug(_):
            if PHYSICAL not in self.wm.outputs:
                self.wm.outputs[PHYSICAL] = 3
            else:
                del self.wm.outputs['FALLBACK']
                for c in self.wm.clients.values():
                    c.update(monitor=3, workspace=dict(address='7'))

        with patch.object(spatial.time, 'sleep', side_effect=hotplug):
            self.homes.restore()
        self.assertEqual({k: (w.output, w.workspace) for k, w in self.wm.windows().items()},
                         {'1': (PHYSICAL, '1'), '2': (PHYSICAL, '4')})

    def test_covered_sibling_has_a_home_without_becoming_pickable(self):
        self.wm.add('1', PHYSICAL, workspace='4', fullscreen=2)
        self.wm.add('2', PHYSICAL, workspace='4', acceptsInput=False)
        self.plug()
        for c in self.wm.clients.values():
            c.update(monitor=11, workspace=dict(address='113'))
        self.assertNotIn('2', self.wm.windows())
        self.unplug()
        self.homes.restore()
        self.wm.clients['2']['acceptsInput'] = True
        self.assertEqual({k: w.workspace for k, w in self.wm.windows().items()}, {'1': '4', '2': '4'})

    def test_empty_hotplug_workspace_returns_to_previous_focus_but_not_over_a_live_window(self):
        self.wm.add('1', PHYSICAL, workspace='2')
        self.plug()
        self.active = '115'
        self.unplug()
        self.homes.restore()
        self.assertEqual(self.wm.focused, '1')

        self.active = '2'
        self.plug()
        self.wm.add('2', PHYSICAL, workspace='115')
        self.wm.focused = '2'
        self.active = '115'
        self.unplug()
        self.homes.restore()
        self.assertEqual(self.wm.focused, '2')

    def test_unplugged_home_and_recycled_address_never_steal_a_window(self):
        self.wm.outputs['DP-1'] = 7
        self.wm.add('1', 'DP-1', workspace='3')
        self.wm.add('2', PHYSICAL, workspace='7')
        self.plug()
        del self.wm.outputs['DP-1']
        for c in self.wm.clients.values():
            c.update(monitor=11, workspace=dict(address='115'))
        self.unplug()
        del self.wm.clients['2']
        self.wm.add('3', PHYSICAL, workspace='6', address='0x2')
        self.homes.restore()
        self.assertEqual(self.wm.windows()['1'].workspace, '2')
        self.assertEqual(self.wm.windows()['3'].workspace, '6')


class SpatialTest(unittest.TestCase):
    def setUp(self):
        self.wm = Compositor(DESKTOP)
        self.browser = Mock()
        self.browser.get_display_name.return_value = 'Browser'
        self.browser.list_actions.return_value = ['new-private-window', 'new-window']
        self.catalog = self.enterContext(patch.object(spatial, '_applications', return_value={'browser.desktop': self.browser}))
        self.enterContext(patch.object(spatial, '_Hyprland', return_value=self.wm))
        self.space = spatial.SpatialWorkspace(DESKTOP, Atlas(DESKTOP, 2240, 1260).plan, self.wm.layout)

    def command(self, op, **fields):
        self.space.command(dict(op=op, **fields))

    def apps(self):
        return self.space.snapshot(False)['apps']

    def picker(self):
        return self.space.snapshot(True)['windows']

    def test_refused_ipc_connection_is_distinct_from_an_uncertain_command_result(self):
        hypr = Compositor(DESKTOP)
        hypr.path = "test"
        with patch.object(spatial.socket, "socket") as connect:
            sock = connect.return_value.__enter__.return_value
            sock.connect.side_effect = BlockingIOError()
            with self.assertRaises(spatial.CompositorBusy):
                hypr._request("j/monitors")
            sock.sendall.assert_not_called()
            sock.connect.side_effect = None
            sock.sendall.side_effect = BlockingIOError()
            with self.assertRaises(RuntimeError) as error:
                hypr._request("/eval command")
            self.assertNotIsInstance(error.exception, spatial.CompositorBusy)
            sock.sendall.assert_called_once()

    def test_icon_follows_class_across_bring_and_put_without_identifying_twins(self):
        self.browser.get_startup_wm_class.return_value = 'WebBrowser'
        self.wm.add('1', name='webbrowser')
        self.wm.add('2', name='webbrowser')
        self.wm.add('3', name='/etc/hostname')
        with patch.object(spatial, '_app_icon', return_value='png') as icon:
            initial = self.space.snapshot(True)
            self.assertEqual(initial['icons'], {'webbrowser': 'png'})
            icon.assert_called_once_with(self.browser.get_icon())
            first, second, other = initial['windows']
            self.assertNotEqual(first['id'], second['id'])
            self.command('bring', window=second['id'])
            focused = self.space.snapshot(False)
            self.assertEqual(focused['icons'], initial['icons'])
            self.assertEqual(self.wm.on('1'), DESKTOP)
            self.assertEqual(self.wm.on('2'), output(1))
            self.command('put', id=1)
            self.assertEqual(self.space.snapshot(True)['icons'], initial['icons'])
        with patch.object(spatial, '_app_icon', return_value=None):
            state = self.space.snapshot(True)
            self.assertNotIn('icons', state)
            self.assertEqual(len(state['windows']), 3)

    def test_launcher_icons_start_at_search_match_and_never_execute_entries(self):
        for i in range(30):
            app = Mock()
            app.get_display_name.return_value = f'Editor {i:02}'
            app.get_icon.return_value = f'icon-{i}'
            self.catalog.return_value[f'{i}.desktop'] = app
        with patch.object(spatial, '_app_icon', side_effect=lambda value: value if value != 'icon-11' else None) as icon:
            self.assertEqual(self.space.snapshot(True)['launcherIcons'], {})
            self.command('launcherIcons', app='/etc/passwd')
            self.assertEqual(self.space.snapshot(True)['launcherIcons'], {})
            icon.assert_not_called()
            self.command('launcherIcons', app='10.desktop')
            page = self.space.snapshot(True)['launcherIcons']
            self.assertEqual(list(page), [f'{i}.desktop' for i in range(10, 22)])
            self.assertEqual(page['10.desktop'], 'icon-10')
            self.assertEqual(page['11.desktop'], '')
            self.assertEqual(page, self.space.snapshot(True)['launcherIcons'])
            self.assertEqual(icon.call_count, 12)
            self.command('launcherIcons', app='29.desktop')
            self.assertEqual(self.space.snapshot(True)['launcherIcons'], {'29.desktop': 'icon-29'})
            self.command('launcherIcons', app='')
            self.assertEqual(self.space.snapshot(True)['launcherIcons'], {})
            self.command('launcherIcons', app='27.desktop')
            self.assertNotIn('launcherIcons', self.space.snapshot(False))
            self.assertEqual(self.space.snapshot(True)['launcherIcons'], {})
            self.assertFalse(self.space.snapshot(True)['apps'])
            self.assertFalse(self.space._pending)

    def test_picker_permissions_and_stale_address(self):
        self.wm.add('1', PHYSICAL, address='0x123', floating=True)
        self.wm.add('2', FOREIGN)
        self.wm.add('3', parent='1')
        self.wm.add('4', name='org.kde.polkit-kde-authentication-agent-1')
        self.wm.add('5', override=True)
        self.wm.add('6', transient=True)
        self.wm.add('7', workspace='special:scratchpad')
        self.wm.add('8', pinned=True)
        self.wm.add('9', modal=True)
        only, = self.picker()
        self.assertEqual(only['id'], self.picker()[0]['id'])
        self.assertNotEqual(only['id'], '0x123')
        self.assertNotIn('windows', self.space.snapshot(False))
        self.assertNotIn('catalog', self.space.snapshot(False))
        del self.wm.clients['1']
        self.wm.add('a', PHYSICAL, address='0x123')
        for key in (only['id'], '0x123', 'a'):
            with self.assertRaises(ValueError):
                self.command('bring', window=key)
        self.assertFalse(self.wm.sizes)

    def test_open_picker_tracks_bring_and_put_across_link_changes(self):
        self.wm.add('1')
        self.wm.add('2')  # Same app and title, different Linux windows.
        sent = queue.Queue()

        def plugin(query):
            if not query.startswith('screenferry:layout1 '):
                return '0'
            tiles = list(map(int, query.split()[7:]))
            self.wm.layout({tiles[n]: tuple(tiles[n+1:n+5]) for n in range(0, len(tiles), 5)})
            return 'ok'

        self.enterContext(patch('spatial.compositor', side_effect=plugin))
        self.enterContext(patch('only.layout_changed'))
        service = WorkspaceService(DESKTOP, 2240, 1260,
                                   lambda owner, packet: sent.put(json.loads(packet[12:])))
        self.addCleanup(service.close)

        def attach(key='0abc123456789abc'):
            viewer = Viewer()
            viewer.path = Path(key + '.flow')
            service.post(viewer, None)
            return viewer, sent.get(timeout=2)

        def send(op, **fields):
            data = json.dumps(dict(op=op, **fields)).encode()
            service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(data)) + data)
            return sent.get(timeout=2)

        viewer, initial = attach()
        self.assertNotIn('windows', initial)
        first, second = send('palette')['windows']
        viewer.closed = True
        viewer, resumed = attach()
        self.assertEqual(resumed['windows'], [first, second])
        moved = send('bring', window=first['id'])
        self.assertEqual(moved['windows'], [second])
        returned = send('put', id=moved['apps'][0]['id'])
        self.assertEqual(returned['apps'], [])
        self.assertEqual(len(returned['windows']), 2)
        self.assertIn(second, returned['windows'])
        self.assertNotIn(first, returned['windows'])  # A returned window gets a fresh token.

        self.assertNotIn('windows', send('hide'))
        viewer, hidden = attach()
        self.assertNotIn('windows', hidden)
        self.assertEqual(send('bring', window=second['id'])['windows'],
                         [w for w in returned['windows'] if w != second])
        viewer, other = attach('0abc123400000000')
        self.assertNotIn('windows', other)
        self.assertNotIn('catalog', other)

    def test_only_allowlisted_desktop_actions_launch_and_no_injected_fields(self):
        self.picker()
        self.picker()
        self.catalog.assert_called_once()
        for request in ({'op': 'launch', 'app': '/tmp/browser.desktop'},
                        {'op': 'launch', 'app': 'browser.desktop', 'args': '--incognito'},
                        {'op': 'focus', 'id': False}, {'op': 'bring', 'window': []},
                        {'op': 'eval'}, {'op': []}, {'op': 'enter', 'id': 0}):
            with self.assertRaises(ValueError):
                self.space.command(request)
        self.browser.launch_action.assert_not_called()
        with patch.dict(sys.modules, {'gi.repository': Mock()}), patch.object(
                spatial, '_launch_detached', side_effect=lambda key: spatial._launch(self.catalog.return_value[key])):
            self.command('launch', app='browser.desktop')
            self.browser.launch_action.assert_called_once_with('new-window', None)
            self.browser.launch.assert_not_called()
            self.browser.list_actions.return_value = []
            self.command('launch', app='browser.desktop')
            self.browser.launch.assert_called_once_with([], None)
        self.assertEqual(self.wm.focused, DESKTOP)
        self.assertEqual(self.apps(), [])
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        self.assertEqual([self.wm.on(k) for k in '12'], [output(1), output(2)])
        self.assertEqual([app['opener'] for app in self.apps()], [0, 0])

    def test_routing_toggle_retains_windows_and_allows_explicit_bring_and_repeat_launch(self):
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        self.command('autoOpen', enabled=False)
        self.wm.add('2')
        self.space.tick()
        self.assertEqual(self.wm.on('1'), output(1))
        self.assertEqual(self.wm.on('2'), DESKTOP)
        row, = self.picker()
        self.command('bring', window=row['id'])
        self.wm.clients['2']['fullscreen'] = 0
        self.wm.add('3', output(2), fullscreen=2)
        self.space.tick()
        self.assertEqual((self.wm.on('3'), self.wm.clients['3']['fullscreen']), (DESKTOP, 0))
        self.assertEqual(self.wm.clients['2']['fullscreen'], 2)
        with patch.object(spatial, '_launch_detached'):
            for key in ('4', '5'):
                self.command('launch', app='browser.desktop')
                self.wm.add(key)
                self.space.tick()
        self.assertFalse(self.space.snapshot(False)['autoOpen'])
        self.assertEqual([a['id'] for a in self.apps()], [1, 2, 3, 4])
        self.command('autoOpen', enabled=True)
        self.space.tick()
        self.assertEqual(self.wm.on('3'), DESKTOP)
        self.command('putAll')
        self.space.tick()
        self.assertFalse(self.apps())
        self.assertTrue(all(self.wm.on(k) == DESKTOP for k in '12345'))
        self.wm.add('6')
        self.space.tick()
        self.assertEqual(self.wm.on('6'), output(5))
        with self.assertRaises(ValueError):
            self.command('autoOpen', enabled=1)

    def test_bring_either_fullscreen_twin_never_auto_opens_uncovered_sibling(self):
        for selected, other in [('1', '2'), ('2', '1')]:
            with self.subTest(selected=selected):
                self.command('desktop')
                for key in (selected, other):
                    self.wm.add(key, name='so.stencil.tern', title='Default',
                                acceptsInput=key == selected, fullscreen=2 if key == selected else 0)
                row, = self.picker()
                self.command('bring', window=row['id'])
                self.wm.clients[other]['acceptsInput'] = True
                for _ in range(3):
                    self.space.tick()
                    app, = self.apps()
                    self.assertEqual(self.wm.on(selected), output(app['id']))
                    self.assertEqual(self.wm.on(other), DESKTOP)
                self.command('put', id=app['id'])
                self.space.tick()
                self.assertFalse(self.apps())

    def test_put_stays_put_across_coverage_reordering_and_label_changes(self):
        self.command('enter')
        for key in ('1', '2'):
            self.wm.add(key, name='so.stencil.tern', title='Default')
        self.space.tick()
        self.command('put', id=1)
        self.wm.clients['1'].update(acceptsInput=False, focusHistoryID=8)
        self.space.tick()
        self.wm.clients['1'].update(acceptsInput=True, title='Renamed', focusHistoryID=0)
        self.wm.clients['2']['title'] = 'Renamed'
        self.space.tick()
        self.assertEqual([self.wm.on(k) for k in '12'], [DESKTOP, output(2)])
        row, = self.picker()
        self.assertEqual(row['id'], self.picker()[0]['id'])
        self.command('bring', window=row['id'])
        self.assertEqual([self.wm.on(k) for k in '12'], [output(3), output(2)])
        self.command('put', id=2)
        self.wm.clients['2']['hidden'] = True
        self.space.tick()
        self.wm.clients['2']['hidden'] = False
        self.space.tick()
        self.assertEqual([self.wm.on(k) for k in '12'], [output(3), DESKTOP])
        self.wm.add('3', output(3), name='so.stencil.tern', title='Renamed')
        self.space.tick()
        self.assertEqual([self.wm.on(k) for k in '123'], [output(3), DESKTOP, output(4)])

    def test_manual_bring_and_put_between_ticks_consumes_only_the_selected_id(self):
        self.command('enter')
        self.wm.add('1')
        row, = self.picker()
        self.command('bring', window=row['id'])
        self.command('put', id=1)
        self.wm.add('2')
        self.space.tick()
        self.assertEqual([self.wm.on(k) for k in '12'], [DESKTOP, output(2)])

    def test_same_process_default_windows_keep_their_number_and_output(self):
        tern = Mock()
        tern.get_display_name.return_value = 'Tern'
        self.catalog.return_value['so.stencil.tern.desktop'] = tern
        self.wm.add('1', name='so.stencil.tern', title='Default')
        first, = self.picker()
        self.command('bring', window=first['id'])
        self.wm.clients['1'].update(acceptsInput=False, fullscreen=0)
        self.wm.add('2', output(1), name='so.stencil.tern', title='Default', fullscreen=2, fullscreenClient=2)
        self.wm.add('3', PHYSICAL, acceptsInput=False)
        self.space.tick()
        self.assertEqual(self.wm.clients['1']['fullscreen'], 2)
        self.wm.clients['1']['acceptsInput'] = True
        self.assertEqual(self.picker(), [])
        self.assertEqual([(a['id'], a['label']) for a in self.apps()], [(1, 'Tern 1'), (2, 'Tern 2')])
        self.assertEqual([app['opener'] for app in self.apps()], [0, 1])
        self.assertEqual([self.wm.on(k) for k in '12'], [output(1), output(2)])
        for i in (2, 1):
            self.space.focus(i)
            self.assertEqual(self.wm.focused, str(i))
        self.command('put', id=1)
        self.space.tick()
        self.assertEqual(self.apps()[0]['label'], 'Tern 2')
        returned, = self.picker()
        self.assertEqual(returned['label'], 'Tern 1')
        self.command('bring', window=returned['id'])
        self.assertEqual([(a['id'], a['label']) for a in self.apps()], [(2, 'Tern 2'), (3, 'Tern 1')])
        self.assertEqual([self.wm.on(k) for k in '12'], [output(3), output(2)])
        self.command('put', id=2)
        self.assertEqual(self.wm.clients['2']['fullscreen'], 0)
        self.assertEqual(self.wm.clients['2']['fullscreenClient'], 0)

    def test_floating_prompt_stays_above_the_actual_opener_without_an_output(self):
        self.command('enter')
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        self.wm.clients['2']['focusHistoryID'] = 1
        self.wm.add('3', output(2), workspace='100', floating=True, size=[620, 550], name='Access', title='Default')
        for _ in range(2):
            self.space.tick()
            self.assertEqual([a['id'] for a in self.apps()], [1, 2])
            self.assertEqual(self.picker(), [])
        self.assertEqual(self.wm.on('3'), output(2))
        self.assertTrue(self.wm.clients['3']['floating'])
        self.assertEqual(self.wm.clients['3']['fullscreen'], 0)
        self.assertEqual(self.wm.clients['3']['size'], [620, 550])
        self.space.focus(1)
        self.assertEqual(self.wm.focused, '1')
        self.space.focus(2)
        self.assertEqual(self.wm.focused, '3')
        self.wm.clients['2']['focusHistoryID'] = 0
        self.wm.clients['3']['focusHistoryID'] = 1
        self.space.focus(2)
        self.assertEqual(self.wm.focused, '2')
        del self.wm.clients['3']
        self.space.tick()
        self.space.focus(2)
        self.assertEqual(self.wm.focused, '2')

    def test_new_foreground_prompt_follows_once_without_stealing_focus(self):
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        self.wm.clients['1']['focusHistoryID'] = 1
        self.wm.add('2', output(1), workspace='100', floating=True)
        self.wm.add('3', output(1), workspace='100', floating=True, focusHistoryID=2)
        with patch.object(self.wm, 'focus', wraps=self.wm.focus) as follow:
            self.space.tick()
            self.space.tick()
            follow.assert_called_once_with(self.wm.windows()['2'], if_active=True)
        # The user refocused the opener between querying clients and dispatch.
        self.assertEqual(self.wm.focused, '1')

    def test_put_with_open_float_returns_both_without_reopening_either(self):
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        self.wm.add('2', output(1), floating=True, name='Other process', workspace='100')
        self.command('put', id=1)
        self.space.tick()
        self.assertFalse(self.apps())
        self.assertEqual([self.wm.on(k) for k in '12'], [DESKTOP, DESKTOP])
        self.assertTrue(self.wm.clients['2']['floating'])

    def test_standalone_floating_window_on_desktop_fits_its_own_output(self):
        self.command('enter')
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        self.wm.add('3', DESKTOP, floating=True, size=[639, 569], name='Access', title='Default')
        self.space.tick()
        original, opener, prompt = self.apps()
        self.assertEqual((original['compact'], opener['compact'], prompt['compact']), (False, False, True))
        self.assertIsNone(prompt['opener'])
        self.assertEqual(self.wm.modes[output(3)], (640, 570))
        self.assertEqual(self.wm.clients['3']['fullscreen'], 0)
        self.command('resize', id=3, width=1440, height=900)
        self.command('resize', id=1, width=2240, height=1260)
        self.assertEqual(self.wm.modes[output(3)], (640, 570))
        self.wm.add('4', output(3), floating=True, parent='3', modal=True)
        self.space.tick()
        self.assertEqual(len(self.apps()), 3)
        self.space.focus(3)
        self.assertEqual(self.wm.focused, '4')
        del self.wm.clients['4'], self.wm.clients['3']
        self.space.tick()
        self.assertEqual([a['id'] for a in self.apps()], [1, 2])

    def test_same_pid_shortcuts_keep_roots_distinct_and_dialogs_with_owner(self):
        self.wm.add('1')
        self.command('enter')
        self.wm.add('2', floating=True)
        self.wm.add('3', parent='2', modal=True)
        self.wm.add('4', PHYSICAL)
        self.wm.add('5', FOREIGN)
        self.space.tick()
        self.assertEqual([self.wm.on(k) for k in '12345'], [DESKTOP, output(1), output(1), PHYSICAL, FOREIGN])
        self.wm.add('6', output(1))
        self.wm.add('7', parent='6', transient=True)
        self.space.tick()
        self.assertEqual(self.wm.on('6'), output(2))
        self.assertEqual(self.wm.on('7'), output(2))
        self.assertEqual([a['opener'] for a in self.apps()], [None, 1])
        self.space.focus(1)
        self.assertEqual(self.wm.focused, '3')
        self.space.focus(2)
        self.assertEqual(self.wm.focused, '7')
        self.wm.add('8', parent='7', modal=True)
        self.space.tick()
        self.space.focus(2)
        self.assertEqual(self.wm.focused, '8')
        self.command('focus', id=0)
        self.assertEqual(self.wm.focused, DESKTOP)
        self.command('put', id=1)
        self.space.tick()
        self.assertEqual([a['id'] for a in self.apps()], [2])
        self.assertEqual([self.wm.on(k) for k in '23'], [DESKTOP, DESKTOP])
        self.command('desktop')
        self.assertEqual([self.wm.on(k) for k in '678'], [DESKTOP] * 3)
        self.wm.add('9')
        self.space.tick()
        self.assertFalse(self.wm.sizes)

    def test_failure_does_not_consume_window_or_reuse_an_output_id(self):
        self.wm.add('1', PHYSICAL, workspace='name:writing', floating=True, fullscreen=1, fullscreenClient=1)
        original = self.wm.windows()['1']
        token = self.picker()[0]['id']
        self.wm.reject_mode = True
        with self.assertRaisesRegex(RuntimeError, 'mode'):
            self.command('bring', window=token)
        self.assertFalse(self.wm.sizes)
        self.assertEqual(self.wm.windows()['1'], original)
        self.command('bring', window=token)
        self.assertEqual(self.wm.on('1'), output(2))
        self.wm.reject_layout = True
        with self.assertRaisesRegex(RuntimeError, 'layout'):
            self.command('put', id=2)
        self.assertEqual(self.wm.on('1'), output(2))
        self.wm.reject_layout = False
        self.space.close()
        self.space.close()
        self.assertEqual(self.wm.windows()['1'], original)
        self.assertFalse(self.wm.sizes)

    def test_put_focused_app_returns_to_recent_survivor_and_its_modal(self):
        self.command('enter')
        for key in ('1', '2', '3'):
            self.wm.add(key)
        self.space.tick()
        self.wm.clients['1']['focusHistoryID'] = 2
        self.wm.clients['2']['focusHistoryID'] = 1
        self.wm.add('4', output(2), parent='2', modal=True)
        self.space.focus(3)
        self.command('put', id=3)
        self.assertEqual(self.wm.focused, '4')
        self.assertEqual(self.wm.on('3'), DESKTOP)

    def test_removing_background_app_does_not_steal_desktop_focus(self):
        self.command('enter')
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        self.space.focus(0)
        self.command('put', id=2)
        self.assertEqual(self.wm.focused, DESKTOP)

    def test_native_close_of_focused_app_returns_pointer_to_live_app(self):
        self.command('enter')
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        self.space.focus(2)
        del self.wm.clients['2']
        self.space.tick()
        self.assertEqual(self.wm.focused, '1')

    def test_close_in_linux_retires_only_its_output_and_title_changes_are_live(self):
        self.command('enter')
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        del self.wm.clients['1']
        self.wm.clients['2']['title'] = 'Another document'
        self.space.tick()
        self.assertEqual(list(self.wm.sizes), [2])
        self.assertEqual(self.apps()[0]['title'], 'Another document')
        self.assertEqual(self.apps()[0]['name'], 'Browser')
        self.wm.add('3', address='0x1')
        self.space.tick()
        self.assertEqual(self.wm.on('3'), output(3))
        with self.assertRaises(ValueError):
            self.space.focus(1)

    def watch_hidden_desktop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.wm.path = str(root / '.socket.sock')
        server = self.enterContext(socket.socket(socket.AF_UNIX))
        server.bind(str(root / '.socket2.sock'))
        server.listen()
        server.settimeout(1)
        self.space.set_desktop_visible(False)
        self.addCleanup(self.space.close)
        return self.enterContext(server.accept()[0])

    def test_picker_activates_one_existing_twin_on_hidden_desktop(self):
        events = self.watch_hidden_desktop()
        self.wm.add('a', focusHistoryID=2)
        self.wm.add('b', focusHistoryID=1, workspace='name:browser')
        self.command('enter')
        self.wm.add('c')
        self.space.tick()
        del self.wm.clients['c']
        self.wm.clients['b']['focusHistoryID'] = 0
        self.wm.focused_output = DESKTOP
        events.sendall(b'closewindow>>c\nactivewindowv2>>\nurgent>>b\nactivewind')
        self.space.tick()
        events.sendall(b'owv2>>b\nactivewindowv2>>b\n')
        self.space.tick()
        self.assertEqual((self.wm.on('a'), self.wm.on('b'), self.wm.focused), (DESKTOP, output(2), 'b'))
        self.command('put', id=2)
        self.space.tick()
        self.assertEqual(self.apps(), [])
        self.assertEqual(self.wm.windows()['b'].workspace, 'name:browser')

    def test_hidden_desktop_activation_survives_seat_return_to_spatial_app(self):
        events = self.watch_hidden_desktop()
        self.wm.add('a', focusHistoryID=1)
        self.command('enter')
        self.wm.add('b', name='Terminal', pid=999)
        self.wm.add('c')
        self.space.tick()
        del self.wm.clients['c']
        events.sendall(b'closewindow>>c\nactivewindowv2>>\n')
        self.space.tick()
        events.sendall(b'urgent>>a\nactivewindowv2>>a\nactivewindowv2>>b\n')
        self.space.tick()
        self.assertEqual(self.wm.on('a'), output(3))
        self.assertEqual(self.wm.focused, 'a')
        self.assertEqual(self.wm.on('b'), output(1))

    def test_closing_picker_does_not_import_fallback_focus_or_another_process(self):
        events = self.watch_hidden_desktop()
        self.wm.add('a')
        self.wm.add('b', pid=5678)
        self.wm.add('d', PHYSICAL)
        self.command('enter')
        for index, tail in enumerate((b'activewindowv2>>a\n', b'urgent>>a\n', b'urgent>>a\nactivewindowv2>>b\n',
                                      b'urgent>>b\nactivewindowv2>>b\n', b'urgent>>d\nactivewindowv2>>d\n',
                                      b'urgent>>a\nactivewindowv2>>a\nactivewindowv2>>b\n')):
            key = str(index)
            self.wm.add(key)
            self.space.tick()
            del self.wm.clients[key]
            events.sendall(f'closewindow>>{key}\n'.encode() + tail)
            self.space.tick()
            self.assertEqual(self.apps(), [])
        self.assertEqual(self.wm.on('d'), PHYSICAL)

    def test_picker_returning_to_an_existing_scene_only_raises_that_scene(self):
        events = self.watch_hidden_desktop()
        self.command('enter')
        self.wm.add('a')
        self.wm.add('c')
        self.space.tick()
        del self.wm.clients['c']
        self.wm.focused_output = output(1)
        events.sendall(b'closewindow>>c\nurgent>>a\nactivewindowv2>>a\n')
        self.space.tick()
        self.assertEqual(self.space.snapshot(False)['focusedOutput'], 1)
        self.assertEqual([app['id'] for app in self.apps()], [1])

    def test_visible_desktop_and_expired_choices_stay_put(self):
        events = self.watch_hidden_desktop()
        self.wm.add('a')
        self.command('enter')
        self.wm.add('c')
        self.space.tick()
        del self.wm.clients['c']
        events.sendall(b'closewindow>>c\n')
        with patch.object(spatial.time, 'monotonic', return_value=1):
            self.space.tick()
        events.sendall(b'urgent>>a\nactivewindowv2>>a\n')
        self.space.tick()
        self.assertEqual(self.apps(), [])
        self.wm.add('d')
        self.space.tick()
        events.sendall(b'closewindow>>d\nurgent>>a\nactivewindowv2>>a\n')
        self.space.set_desktop_visible(True)
        del self.wm.clients['d']
        self.space.tick()
        self.assertEqual(self.wm.on('a'), DESKTOP)

    def test_output_focus_tracks_identical_apps_and_their_prompts_without_changing_layout(self):
        self.assertNotIn('focusedOutput', self.space.snapshot(False))
        self.command('enter')
        self.wm.add('1')
        self.wm.add('2')
        self.space.tick()
        self.wm.add('3', output(2), parent='2', modal=True, floating=True)
        self.wm.clients['1']['focusHistoryID'] = 0
        layout = self.space.snapshot(False)['monitors']
        for monitor, expected in [(output(1), 1), (output(2), 2), (DESKTOP, 0),
                                  (FOREIGN, -1), (PHYSICAL, -1), (output(1), 1)]:
            self.wm.focused_output = monitor
            self.space.tick()
            state = self.space.snapshot(False)
            self.assertEqual(state['focusedOutput'], expected)
            self.assertEqual(state['monitors'], layout)
        self.command('focus', id=2)
        self.assertEqual(self.wm.focused, '3')
        self.assertEqual(self.space.snapshot(False)['focusedOutput'], 2)

    def test_monitor_positions_are_scoped_to_current_windows_and_epoch(self):
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        screen = self.space.snapshot(False)
        self.assertEqual([(m['id'], m['x']) for m in screen['monitors']], [(0, 11*2240), (1, 101*2240)])
        self.assertNotIn('catalog', screen)
        pair = [[0, 0, 0], [1, 0, -710]]
        with patch.object(spatial.spatial_monitors, 'arrange') as arrange:
            self.command('arrange', epoch=0, centers=pair)
            for invalid in [[], pair[1:], pair + [pair[0]], pair + [[3, 0, 0]], [[False, 0, 0], pair[1]],
                            [[0, 0, 0], [1, 1.5, 0]], [[0, 0, 0], [1, 0, 65536]], [pair[0], FOREIGN]]:
                with self.assertRaises(ValueError):
                    self.command('arrange', epoch=1, centers=invalid)
            arrange.assert_not_called()
            self.command('arrange', epoch=1, centers=pair)
            arrange.assert_called_once_with(self.wm, {0: DESKTOP, 1: output(1)}, {0: (0, 0), 1: (0, -710)})
            arrange.side_effect = RuntimeError('Blocked by a monitor.')
            self.command('arrange', epoch=1, centers=pair)
            self.assertEqual(self.space.snapshot(False)['arrangementError'], 'Blocked by a monitor.')
            self.command('put', id=1)
            self.assertEqual(self.space.snapshot(False)['monitors'], [])
            self.assertNotIn('arrangementError', self.space.snapshot(False))

    def test_desktop_resize_requires_capability_and_valid_integer_pair(self):
        self.assertNotIn('desktopSize', self.space.snapshot(False))
        with self.assertRaises(ValueError):
            self.command('resize', id=0, width=1000, height=1000)
        self.space = spatial.SpatialWorkspace(DESKTOP, Atlas(DESKTOP, 2240, 1260).plan,
                                              self.wm.layout, (2240, 1260))
        for i, w, h in [(False, 640, 360), (0, False, 0), (0, 0, 360), (0, 640, 0),
                        (0, 638, 360), (0, 640, 358), (0, 4098, 360), (0, 640, 2306),
                        (0, 641, 360), (0, 640, 361), (0, 640.0, 360)]:
            with self.assertRaises(ValueError):
                self.command('resize', id=i, width=w, height=h)
        self.assertEqual(self.wm.modes, {})

    def test_desktop_resize_with_apps_rollback_drift_and_restore(self):
        original = (2240, 1260)
        self.space = spatial.SpatialWorkspace(DESKTOP, Atlas(DESKTOP, *original).plan,
                                              self.wm.layout, original)
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        before = self.apps()
        modes = self.wm.modes.copy()
        self.wm.reject_mode = True
        with self.assertRaisesRegex(RuntimeError, 'mode failed'):
            self.command('resize', id=0, width=800, height=1200)
        self.assertEqual(self.wm.modes[DESKTOP], original)
        self.assertEqual(self.space.snapshot(False)['desktopSize'], original)
        self.wm.reject_layout = True
        with self.assertRaises(RuntimeError):
            self.command('resize', id=0, width=800, height=1200)
        self.assertEqual(self.wm.modes[DESKTOP], original)
        self.assertEqual(self.wm.modes[output(1)], modes[output(1)])
        self.assertEqual(self.space.snapshot(False)['desktopSize'], original)
        self.wm.reject_layout = False
        self.command('resize', id=0, width=800, height=1200)
        self.assertEqual(self.wm.modes[DESKTOP], (800, 1200))
        self.assertEqual(self.space.snapshot(False)['desktopSize'], (800, 1200))
        self.assertEqual(self.wm.modes[output(1)], self.wm.sizes[1])
        self.assertEqual(self.apps(), before)
        self.wm.modes[DESKTOP] = original
        self.space.tick()
        self.assertEqual(self.wm.modes[DESKTOP], (800, 1200))
        self.command('resize', id=0, width=0, height=0)
        self.assertEqual(self.wm.modes[DESKTOP], original)
        self.assertEqual(self.wm.modes[output(1)], modes[output(1)])
        self.assertEqual(self.apps(), before)

    def test_desktop_growth_uses_logical_size_and_preserves_scale(self):
        monitors = [dict(name=DESKTOP, x=-800, y=80, width=1200, height=900, scale=1.5,
                         transform=0, refreshRate=60),
                    dict(name=PHYSICAL, x=0, y=0, width=1920, height=1080, scale=1, transform=0)]
        with patch.object(self.wm, '_json', return_value=monitors), patch.object(self.wm, '_set_mode') as apply:
            self.wm.mode(DESKTOP, (1200, 1200))
            apply.assert_called_once_with(DESKTOP, (1200, 1200), -800, 80, 1.5, 60)
            self.wm.mode(DESKTOP, (1800, 1200))
            apply.assert_called_with(DESKTOP, (1800, 1200), 1920, 80, 1.5, 60)

    def test_resize_bounded_and_atomic(self):
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        self.command('resize', id=1, width=1920, height=1080)
        previous = self.wm.sizes.copy()
        for width, height in [(639, 500), (4098, 2304), (1920, 2306), (1921, 1080), (1920.0, 1080)]:
            with self.assertRaises(ValueError):
                self.command('resize', id=1, width=width, height=height)
        self.wm.reject_mode = True
        with self.assertRaises(RuntimeError):
            self.command('resize', id=1, width=1280, height=720)
        self.assertEqual(self.wm.sizes, previous)
        self.assertEqual(self.wm.modes[output(1)], previous[1])
        self.assertEqual(self.apps()[0]['width'], 1920)

    def test_large_browser_resize_renders_at_crop_and_recovers_after_put(self):
        self.command('enter')
        self.wm.add('1')
        self.space.tick()
        self.wm.add('2')
        self.space.tick()
        original = self.wm.sizes.copy()
        self.command('resize', id=1, width=3286, height=1774)
        large = self.wm.sizes.copy()
        self.assertGreater(large[1][0], 1450)
        self.assertGreater(large[1][1], 780)
        for i in (1, 2):
            self.assertEqual(self.wm.modes[output(i)], large[i])
        self.assertEqual(self.apps()[0]['width'], 3286)
        self.wm.reject_layout = True
        with self.assertRaises(RuntimeError):
            self.command('resize', id=1, width=1440, height=900)
        self.assertEqual(self.wm.sizes, large)
        for i in (1, 2):
            self.assertEqual(self.wm.modes[output(i)], large[i])
        self.wm.reject_layout = False
        self.command('resize', id=1, width=1440, height=900)
        self.assertEqual(self.wm.sizes, original)
        self.command('resize', id=1, width=3286, height=1774)
        self.command('put', id=2)
        self.assertGreater(self.wm.sizes[1][0], large[1][0])
        self.assertEqual(self.wm.modes[output(1)], self.wm.sizes[1])
        self.assertEqual(self.apps()[0]['width'], 3286)

    def test_small_crops_keep_a_usable_viewport_without_stretching(self):
        self.command('enter')
        for i in range(8):
            self.wm.add(str(i))
        self.space.tick()
        self.command('resize', id=1, width=900, height=1800)
        w, h = self.wm.modes[output(1)]
        self.assertEqual((w, h), (640, 1280))

    def test_capacity_never_launches_an_unhostable_window(self):
        self.picker()
        self.command('enter')
        for i in range(9):
            self.wm.add(str(i))
        self.space.tick()
        self.assertEqual(self.wm.on('8'), DESKTOP)
        with self.assertRaises(RuntimeError):
            self.command('launch', app='browser.desktop')
        self.browser.launch_action.assert_not_called()
        self.space.close()
        self.assertTrue(all(w.output == DESKTOP for w in self.wm.windows().values()))
