import io
import json
import os
from pathlib import Path
import queue
import socket
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import broker
from delivery import Fanout, Viewer
from spatial import Atlas, AppPointer, WorkspaceService, pack, _workspace_payload, MAX_STATE


class AtlasTests(unittest.TestCase):
    def test_artwork_reused_but_not_required_for_window_delivery(self):
        state = dict(apps=[], windows=[dict(id='first')], icons={'Browser': 'png'})
        first, known = _workspace_payload(state, {})
        self.assertEqual(json.loads(first)['icons']['Browser'], 'png')
        update, _ = _workspace_payload(state, known)
        self.assertEqual(json.loads(update)['icons']['Browser'], '')
        reconnect, _ = _workspace_payload(state, {})
        self.assertEqual(first, reconnect)
        state['icons'] = {'Browser': 'p' * 16384}
        state['catalog'] = ['x' * (MAX_STATE - 500)]
        packet, known = _workspace_payload(state, {})
        self.assertLessEqual(len(packet), MAX_STATE)
        self.assertFalse(known)
        self.assertEqual(json.loads(packet)['windows'], state['windows'])
        self.assertEqual(json.loads(packet)['catalog'], state['catalog'])

    def test_large_launcher_page_never_displaces_the_picker_or_active_icons(self):
        state = dict(apps=[], windows=[dict(id='only')], icons={'Browser': 'window-icon'},
                     catalog=['a' * (MAX_STATE - 500)], launcherIcons={'app.desktop': 'x' * 16384})
        packet, known = _workspace_payload(state, {})
        self.assertLessEqual(len(packet), MAX_STATE)
        self.assertEqual(known, state['icons'])
        self.assertEqual(json.loads(packet), {k: v for k, v in state.items() if k != 'launcherIcons'})

    def test_non_overlapping_420_rects_across_shapes_and_counts(self):
        for width, height in [(1120, 630), (2944, 1260), (4096, 1152), (5120, 1440)]:
            sizes = {}
            self.assertEqual(pack(width, height, sizes), {0: (0, 0, width, height)})
            for i in range(1, 9):
                sizes[2*i] = (640, 2304) if i % 2 else (4096, 360)
                rects = pack(width, height, sizes)
                self.assertEqual(set(rects), {0, *sizes})
                for key, (x, y, w, h) in rects.items():
                    self.assertTrue(min(x, y) >= 0 and min(w, h) > 0 and x+w <= width and y+h <= height)
                    self.assertEqual((x | y | w | h) & 1, 0)
                    for other, (a, b, c, d) in rects.items():
                        if other != key:
                            self.assertTrue(x+w <= a or a+c <= x or y+h <= b or b+d <= y)
            with self.assertRaises(ValueError):
                pack(width, height, {**sizes, 17: (900, 900)})

    def test_portrait_desktop_fits_at_native_resolution_beside_app(self):
        rects = pack(2240, 1260, {3: (1440, 900)}, (800, 1200))
        self.assertEqual(rects[0][2:], (800, 1200))
        self.assertEqual(rects[3][2:], (1440, 900))
        left, right = sorted(rects.values())
        self.assertEqual(left[0] + left[2], right[0])

    def test_desktop_is_not_the_leftover_below_a_tall_app(self):
        apps = {2: (1440, 900), 5: (1012, 1114)}
        desktop = (2240, 1260)
        atlas = Atlas('SCREENFERRY-IPAD-abcdef01', 3136, 1764, desktop)
        rects = atlas.plan(apps)
        self.assertEqual(rects[0][2:], desktop)
        for i, (w, h) in apps.items():
            self.assertGreaterEqual(rects[i][2], w * .6)
            self.assertGreaterEqual(rects[i][3], h * .6)
        self.assertEqual(atlas.plan({}), {0: (0, 0, 3136, 1764)})
        # Even a host without spare encoder capacity should share the frame.
        self.assertGreaterEqual(pack(*desktop, apps)[0][2], 1120)

    def test_extra_capacity_does_not_shrink_two_native_wide_apps(self):
        apps = {4: (1440, 900), 9: (1440, 900)}
        rects = pack(3680, 1574, apps, (2944, 1260))
        for i in apps:
            self.assertEqual(rects[i][2:], apps[i])
        self.assertGreaterEqual(rects[0][3], 630)

    def test_wide_preserves_two_native_windows_and_keeps_desktop_usable(self):
        for sizes in ({4: (1440, 900)}, {4: (1440, 900), 9: (1440, 900)}):
            rects = pack(2944, 1260, sizes)
            for i, size in sizes.items():
                self.assertEqual(rects[i][2:], size)
            self.assertGreaterEqual(rects[0][3], 360)

    def test_tall_neighbor_does_not_force_both_apps_into_half_height_cells(self):
        sizes = {1: (1440, 900), 3: (1720, 1438)}
        rects = pack(2944, 1260, sizes)
        self.assertEqual(rects[1][2:], sizes[1])
        self.assertGreaterEqual(rects[3][3], 1200)
        for i, (x, y, w, h) in rects.items():
            for other, (a, b, c, d) in rects.items():
                if other != i:
                    self.assertTrue(x+w <= a or a+c <= x or y+h <= b or b+d <= y)

    def test_failed_layout_and_retired_pointer_cannot_retarget_input(self):
        atlas = Atlas('SCREENFERRY-IPAD-abcdef01', 2240, 1260)
        with patch('spatial.compositor', side_effect=['ok', 'rejected', 'ok']):
            epoch = atlas.apply(atlas.plan({1: (1440, 900)}))
            with self.assertRaises(RuntimeError):
                atlas.apply(atlas.plan({2: (1440, 900)}))
            self.assertEqual((atlas.epoch, set(atlas.rects)), (epoch, {0, 1}))
            atlas.apply(atlas.plan({2: (1440, 900)}))
        pointer = AppPointer(atlas)
        # No workspace is supplied: dispatching even a focus call would fail.
        for target, generation in [(1, epoch), (2, epoch), (1, epoch+1), (0, epoch+1)]:
            pointer.send(None, struct.pack('>BHHHBHHH', 15, target, generation, 7, 1, 0, 0, 0))
        with self.assertRaises(ValueError):
            pointer.send(None, struct.pack('>BHHHBHHH', 15, 2, epoch+1, 7, 5, 0, 0, 0))

    def test_full_and_sparse_video_keep_layout_without_corrupting_feedback(self):
        key = b'\0\0\1\x67a\0\0\1\x68b\0\0\1\x65c'
        for tiled in (False, True):
            first = struct.pack('>III', len(key), len(key) if tiled else 0, 65534) + key * (1 + tiled)
            second = struct.pack('>III', len(key), 0, 65535) + key
            with patch('broker.time.monotonic_ns', return_value=1234567890123000):
                packets = broker.video_frames(io.BytesIO(first+second), tiled, native=True, spatial=True)
                for epoch in (65534, 65535):
                    packet, sync = next(packets)
                    n, pts = struct.unpack_from('>IQ', packet)
                    self.assertEqual((n, pts >> 48, pts & ((1 << 48)-1)), (len(packet)-12, epoch, 1234567890123))
                    self.assertEqual(sync, epoch == 65534 or not tiled)
            with self.assertRaises(RuntimeError):
                next(broker.video_frames(io.BytesIO(struct.pack('>III', 1, 0, 65536)+b'x'), tiled, True, spatial=True))


class ControlTests(unittest.TestCase):
    def test_desktop_only_resize_retags_full_canvas_once_per_mode(self):
        sent = queue.Queue()
        original = (2240, 1260)
        current = dict(name='SCREENFERRY-IPAD-abcdef01', width=2240, height=1260)
        with patch('spatial_workspace._Hyprland') as wm, patch('spatial.compositor') as ipc, \
                patch('only.layout_changed') as changed:
            wm.return_value._json.return_value = [current]
            wm.return_value.mode.side_effect = lambda name, size, rollback: current.update(
                width=size[0], height=size[1])
            ipc.side_effect = lambda q: 'ok' if q.startswith('screenferry:layout1 ') else '0'
            service = WorkspaceService(current['name'], 3136, 1764,
                                       lambda owner, packet: sent.put(json.loads(packet[12:])), original)
            try:
                viewer = Viewer()
                service.post(viewer, None)
                self.assertEqual(sent.get(timeout=2)['desktopSize'], list(original))
                for w, h, epoch in [(900, 1600, 1), (900, 1600, 1), (4096, 360, 2), (0, 0, 3), (0, 0, 3)]:
                    data = json.dumps(dict(op='resize', id=0, width=w, height=h)).encode()
                    service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(data)) + data)
                    state = sent.get(timeout=2)
                    self.assertEqual(state['desktopSize'], [w, h] if w else list(original))
                    self.assertEqual(state['desktop'], [0, 0, 3136, 1764])
                    self.assertEqual(state['epoch'], epoch)
                    self.assertEqual(changed.call_count, epoch)
                    self.assertEqual(wm.return_value.mode.call_count, epoch)
            finally:
                service.close()

    def test_plugin_only_defers_a_full_listen_queue_before_delivery(self):
        from spatial import compositor
        from spatial_workspace import CompositorBusy
        query = 'screenferry:shortcuts1 SCREENFERRY-IPAD-abcdef01'
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=root, HYPRLAND_INSTANCE_SIGNATURE='test'))
        with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as filler:
            path = Path(root) / 'hypr/test/.socket.sock'
            path.parent.mkdir(parents=True)
            server.bind(str(path))
            server.listen(0)
            filler.connect(str(path))
            with self.assertRaises(CompositorBusy):
                compositor(query)
        with patch('spatial.socket.socket') as connect:
            sock = connect.return_value.__enter__.return_value
            sock.recv.side_effect = BlockingIOError()
            with self.assertRaises(RuntimeError) as failure:
                compositor(query)
            self.assertNotIsInstance(failure.exception, CompositorBusy)
            sock.sendall.assert_called_once()

    def test_hidden_desktop_and_shortcuts_recover_without_replaying_a_launch(self):
        from spatial_workspace import CompositorBusy
        sent, changes = queue.Queue(), []
        busy = {'desktop1 1', 'desktop1 0', 'palette1', 'shortcuts1'}
        def plugin(request):
            op, _, *args = request.removeprefix('screenferry:').split()
            key = ' '.join([op, *args])
            if key in busy:
                busy.remove(key)
                raise CompositorBusy('Hyprland is busy.')
            if op == 'desktop1':
                changes.append(args[0])
                return 'ok'
            return '1 0' if op == 'shortcuts1' else '0'

        with patch('spatial_workspace.SpatialWorkspace') as workspace, \
             patch('spatial.compositor', side_effect=plugin), patch('discovery.setting', return_value=''):
            workspace.return_value.snapshot.return_value = {'apps': [], 'windows': [{'id': 'ready'}]}
            service = WorkspaceService('SCREENFERRY-IPAD-abcdef01', 2240, 1260,
                                       lambda owner, packet: sent.put(json.loads(packet[12:])))
            try:
                viewer = Viewer()
                viewer.path = Path('first.flow')
                service.post(viewer, None)
                initial = sent.get(timeout=2)
                self.assertNotIn('error', initial)
                self.assertTrue(initial['supportsDesktopVisibility'])
                for command in [dict(op='desktopVisibility', visible=False), dict(op='shortcuts')]:
                    data = json.dumps(command).encode()
                    service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(data)) + data)
                    state = sent.get(timeout=2)
                    self.assertNotIn('error', state)
                    self.assertEqual(state['apps'], [])
                self.assertEqual(changes, ['1', '0'])
                self.assertEqual((state['palette'], state['focusDesktop']), (1, 0))
                self.assertEqual(state['windows'], [{'id': 'ready'}])
                workspace.return_value.command.side_effect = RuntimeError('Could not launch app.')
                data = b'{"op":"launch","app":"test"}'
                service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(data)) + data)
                self.assertEqual(sent.get(timeout=2)['error'], 'Could not launch app.')
                self.assertNotIn('error', sent.get(timeout=2))
                workspace.return_value.command.assert_called_once_with(dict(op='launch', app='test'))
            finally:
                service.close()

    def test_busy_compositor_defers_catalog_without_killing_capture(self):
        from spatial_workspace import CompositorBusy
        sent = queue.Queue()
        with patch('spatial_workspace.SpatialWorkspace') as workspace, patch('spatial.compositor', return_value='0'):
            workspace.return_value.snapshot.side_effect = [
                CompositorBusy('Hyprland is busy.'), {'active': True, 'apps': [], 'windows': []}]
            service = WorkspaceService('SCREENFERRY-IPAD-abcdef01', 2240, 1260,
                                       lambda owner, packet: sent.put(json.loads(packet[12:])))
            try:
                viewer = Viewer()
                service.post(viewer, None)
                state = sent.get(timeout=2)
                self.assertEqual(state['windows'], [])
                self.assertTrue(service.thread.is_alive())
                self.assertNotIn('error', state)
            finally:
                service.close()

    def test_focus_and_palette_shortcuts_are_independent_and_opt_in(self):
        for supported in (True, False):
            sent = queue.Queue()
            def plugin(request):
                if request.startswith('screenferry:shortcuts1 '):
                    return '0 1' if supported else 'unknown request'
                return '0' if supported else '1'

            with patch('spatial_workspace.SpatialWorkspace') as workspace, \
                 patch('spatial.compositor', side_effect=plugin), patch('discovery.setting', return_value=''):
                workspace.return_value.snapshot.return_value = {'active': True, 'apps': []}
                service = WorkspaceService('SCREENFERRY-IPAD-abcdef01', 2240, 1260,
                                           lambda owner, packet: sent.put(json.loads(packet[12:])))
                try:
                    viewer = Viewer()
                    viewer.path = Path('abcdef0123456789.flow')
                    service.post(viewer, None)
                    self.assertEqual(sent.get(timeout=1)['focusDesktop'], -1)
                    payload = b'{"op":"shortcuts"}'
                    service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(payload)) + payload)
                    state = sent.get(timeout=1)
                    self.assertEqual((state['palette'], state['focusDesktop']), (0, 1) if supported else (1, 0))
                    workspace.return_value.command.assert_not_called()
                finally:
                    service.close()

    def test_hidden_desktop_boundary_survives_failover_and_resets_for_a_new_viewer(self):
        sent, changes = queue.Queue(), []
        def plugin(request):
            if request.startswith('screenferry:desktop1 '):
                changes.append(request.split()[-1])
                return 'ok'
            return '0'

        with patch('spatial_workspace.SpatialWorkspace') as workspace, patch('spatial.compositor', side_effect=plugin):
            workspace.return_value.snapshot.return_value = {'active': True, 'apps': []}
            service = WorkspaceService('SCREENFERRY-IPAD-abcdef01', 2240, 1260,
                                       lambda owner, packet: sent.put(json.loads(packet[12:])))
            try:
                for index, name in enumerate(('first', 'first', 'other')):
                    viewer = Viewer()
                    viewer.path = Path(name + '.flow')
                    service.post(viewer, None)
                    self.assertTrue(sent.get(timeout=2)['supportsDesktopVisibility'])
                    if index == 0:
                        for value in (False, 1):
                            data = json.dumps(dict(op='desktopVisibility', visible=value)).encode()
                            service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(data)) + data)
                            self.assertEqual(bool(sent.get(timeout=2).get('error')), type(value) is int)
                    self.assertEqual(changes, ['1', '0'] if index != 2 else ['1', '0', '1'])
            finally:
                service.close()

    def test_edge_resistance_is_viewer_wide_and_survives_only_its_own_failover(self):
        from spatial_workspace import CompositorBusy
        sent, changes = queue.Queue(), []
        def plugin(request):
            if request.startswith('screenferry:edges1 '):
                changes.append(request.split()[-1])
                if len(changes) == 2:
                    raise CompositorBusy('Hyprland is busy.')
                return 'ok'
            return '0'

        with patch('spatial_workspace.SpatialWorkspace') as workspace, patch('spatial.compositor', side_effect=plugin):
            workspace.return_value.snapshot.return_value = {'active': True, 'apps': []}
            service = WorkspaceService('SCREENFERRY-IPAD-abcdef01', 2240, 1260,
                                       lambda owner, packet: sent.put(json.loads(packet[12:])))
            def send(viewer, **fields):
                data = json.dumps(dict(op='edgeResistance', **fields)).encode()
                service.post(viewer, struct.pack('>BHHH', 14, 0, 0, len(data)) + data)
                return sent.get(timeout=2)
            try:
                first, handoff, other = Viewer(), Viewer(), Viewer()
                first.path = handoff.path = Path('first.flow')
                other.path = Path('other.flow')
                service.post(first, None)
                self.assertIs(sent.get(timeout=2)['edgeResistance'], False)
                for invalid in (dict(enabled=True, id=2), dict(enabled=1)):
                    self.assertIn('error', send(first, **invalid))
                    cleared = sent.get(timeout=2)
                    self.assertNotIn('error', cleared)
                    self.assertIs(cleared['edgeResistance'], False)
                self.assertIs(send(first, enabled=True)['edgeResistance'], True)
                service.post(handoff, None)
                self.assertIs(sent.get(timeout=2)['edgeResistance'], True)
                self.assertIs(send(handoff, enabled=False)['edgeResistance'], False)
                self.assertIs(send(handoff, enabled=True)['edgeResistance'], True)
                service.post(other, None)
                self.assertIs(sent.get(timeout=2)['edgeResistance'], False)
                self.assertEqual(changes, ['0', '1', '1', '0', '1', '0'])
            finally:
                service.close()

    def test_fragmented_payload_cannot_inject_or_escape_negotiation(self):
        payload = json.dumps({'op': 'launch', 'app': 'terminal.desktop'}, indent=1).encode()
        record = struct.pack('>BHHH', 14, 0, 0, len(payload)) + payload
        for hello, spatial, expected in [(b'W', True, [None, record]), (b'V', True, []), (b'W', False, []), (b'V', False, [])]:
            received = []
            class Service:
                def post(self, owner, data):
                    received.append(data)
            with tempfile.TemporaryDirectory() as root:
                hub = Fanout(b'', directory=Path(root))
                if spatial:
                    hub.workspace = Service()
                client, server = socket.socketpair()
                with client, server:
                    q = Viewer()
                    reader = threading.Thread(target=hub.feedback, args=(server, q), daemon=True)
                    reader.start()
                    client.sendall(hello+b'1234567890abcdef'+record[:9])
                    client.sendall(record[9:]+b'\r\0\0\0\n\0\0'+record[:10])
                    client.shutdown(socket.SHUT_WR)
                    reader.join(1)
                    self.assertFalse(reader.is_alive())
                    self.assertTrue(q.closed)
                    self.assertEqual(received, expected)
