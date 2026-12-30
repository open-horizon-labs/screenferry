"""Drive the media picker on an isolated Wayland display with synthetic devices only."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


PYTHON = '/usr/bin/python3'


class MediaWindowTests(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and shutil.which('sway') and Path(PYTHON).exists(), 'Needs headless Sway')
    def test_picker(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = dict(PATH='/usr/bin', HOME=str(root), LANG='C.UTF-8', XDG_RUNTIME_DIR=str(root),
                   XDG_SESSION_TYPE='wayland', WLR_BACKENDS='headless', WLR_RENDERER='pixman',
                   GDK_BACKEND='wayland', GIO_USE_VFS='local', GSETTINGS_BACKEND='memory', NO_AT_BRIDGE='1',
                   DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/none', DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={root}/none')
        if subprocess.call([PYTHON, '-c', "import gi; gi.require_version('Gtk','3.0')"], env=env):
            self.skipTest('Needs GTK3 GI bindings')
        with subprocess.Popen(['sway', '-c', '/dev/null'], env=env, stderr=subprocess.DEVNULL) as sway:
            try:
                deadline = time.monotonic() + 5
                while not (display := next((p.name for p in root.glob('wayland-*') if p.is_socket()), None)):
                    if sway.poll() is not None or time.monotonic() >= deadline:
                        self.fail('Private Sway did not start')
                    time.sleep(.01)
                env['WAYLAND_DISPLAY'] = display
                subprocess.run([PYTHON, '-B', '-c', 'from test_fleet_media_window import exercise; exercise()'],
                               cwd=Path(__file__).parent, env=env, timeout=10, check=True)
            finally:
                sway.terminate()


def exercise():
    if os.environ['XDG_RUNTIME_DIR'] != os.environ['HOME'] or os.environ['WLR_BACKENDS'] != 'headless':
        raise RuntimeError('Private headless compositor required')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
    from fleet_media_window import Gtk, MediaWindow, read_live_status
    from gi.repository import Gdk

    class Controller:
        def __init__(self):
            self.calls = []

        def scan(self, remote, done):
            self.calls.append(('scan', remote))
            self.done = done

        def start(self, remote, selected, ready, ended):
            self.calls.append(('start', remote, selected))
            self.ready, self.ended = ready, ended

        def set_voice_boost(self, enabled, done):
            self.calls.append(('boost', enabled))
            self.boost_done = done

        def stop(self):
            self.calls.append('stop')

        def close(self):
            self.calls.append('close')

    mic = dict(label='Desk mic', name='usb.1', identity='graph:42')
    other = dict(label='Desk mic', name='usb.2', identity='graph:43')
    speaker = dict(label='Headphones', name='local.sink', identity='graph:44')
    camera = dict(label='Video input ' * 20, name='local.camera', identity='graph:45')
    devices = dict(mic=[mic, other], speaker=[speaker], camera=[camera])
    controller = Controller()
    client = SimpleNamespace(host='desk.example.ts.net', workspace='office', target='linux')
    window = MediaWindow(client, controller, available=lambda: True)
    window.show_all()
    while Gtk.events_pending():
        Gtk.main_iteration_do(False)
    assert window.get_mapped() and not controller.calls
    choices = window.choices
    boost = window.voice_boost

    def off():
        assert all(choice.get_active() == 0 for choice in choices.values())
        assert not window.action.get_sensitive()
        assert 'Live' not in window.get_title()

    off()
    assert not boost.get_sensitive() and 'Select a speaker' in window.voice_boost_help.get_text()
    window.scan.clicked()
    assert controller.calls == [('scan', 'pipewire-0')]
    assert not window.scan.get_sensitive()
    controller.done(devices)
    off()
    choices['mic'].set_active(2)
    assert 'usb.2' in choices['mic'].get_active_text()
    assert not boost.get_sensitive()
    choices['speaker'].set_active(1)
    assert boost.get_sensitive()
    boost.clicked()
    assert boost.get_active()
    choices['mic'].set_active(1)
    assert boost.get_active()
    choices['mic'].set_active(0)
    assert boost.get_active() and boost.get_sensitive()
    choices['speaker'].set_active(0)
    assert not boost.get_sensitive() and not boost.get_active() and not window.selected()
    choices['speaker'].set_active(1)
    boost.clicked()
    assert window.action.get_sensitive() and len(controller.calls) == 1
    window.remote.set_text('')
    off()
    assert not boost.get_active() and not boost.get_sensitive()
    assert not window.scan.get_sensitive()
    window.remote.set_text('private')
    off()
    assert len(controller.calls) == 1

    window.scan.clicked()
    controller.done(dict(mic=[], speaker=[], camera=[]))
    off()
    assert not any(c.get_sensitive() for c in choices.values())
    window.scan.clicked()
    controller.done(devices)
    choices['camera'].set_active(1)
    window.scan.clicked()
    off()
    controller.done(None)
    off()
    assert window.scan.get_sensitive() and not choices['camera'].get_sensitive()

    window.scan.clicked()
    controller.done(devices)
    choices['mic'].set_active(2)
    choices['speaker'].set_active(1)
    assert boost.get_sensitive() and not boost.get_active()
    window.action.clicked()
    assert controller.calls[-1] == ('start', 'private', dict(mic=other, speaker=speaker))
    assert not window.voice_boost.get_sensitive()
    assert not window.scan.get_sensitive() and not window.remote.get_sensitive()
    assert not any(c.get_sensitive() for c in choices.values())
    assert 'Live' not in window.status.get_text()
    controller.ready()
    window.emit('focus-out-event', Gdk.Event.new(Gdk.EventType.FOCUS_CHANGE))
    assert 'Live' in window.get_title() and 'Live' in window.status.get_text()
    assert 'Camera' not in window.status.get_text() and 'Stop' in window.action.get_label()
    assert boost.get_sensitive() and not boost.get_active()
    live = window.status.get_text()
    boost.clicked()
    assert controller.calls[-1] == ('boost', True)
    assert not boost.get_sensitive() and not boost.get_active()
    controller.boost_done(False)
    assert boost.get_sensitive() and not boost.get_active()
    assert 'Could not turn Voice Boost on' in window.voice_boost_help.get_text()
    assert window.phase == 'live' and window.status.get_text() == live
    boost.clicked()
    controller.boost_done(True)
    assert boost.get_sensitive() and boost.get_active()
    boost.clicked()
    assert controller.calls[-1] == ('boost', False)
    assert not boost.get_sensitive() and boost.get_active()
    controller.boost_done(False)
    assert boost.get_sensitive() and boost.get_active()
    assert 'still on' in window.voice_boost_help.get_text()
    boost.clicked()
    controller.boost_done(True)
    assert boost.get_sensitive() and not boost.get_active()
    boost.clicked()
    stale_boost = controller.boost_done
    window.action.clicked()
    assert controller.calls[-1] == 'stop' and controller.calls.count('stop') == 1
    assert not window.scan.get_sensitive() and not window.action.get_sensitive()
    assert not boost.get_sensitive() and not boost.get_active()
    controller.ended()
    stale_boost(True)
    off()
    assert not boost.get_sensitive() and not boost.get_active()
    assert window.status.get_text() == 'Sharing stopped. Scan again to choose devices.'

    # Saved devices from the live share restore on the next scan without auto-starting.
    window.scan.clicked()
    controller.done(devices)
    assert window.selected() == dict(mic=other, speaker=speaker)
    assert window.action.get_sensitive() and 'Live' not in window.get_title()
    assert not any(call[0] == 'start' for call in controller.calls[-1:])

    # Selecting boost is not a grant. Only the confirmed speaker may turn
    # it on, and only a confirmed boost preference restores on the next scan.
    for outcome in ('cancel', 'reject', 'accept'):
        assert boost.get_sensitive() and not boost.get_active()
        before = len(controller.calls)
        boost.clicked()
        choices['mic'].set_active(0)
        assert boost.get_active() and len(controller.calls) == before
        window.action.clicked()
        assert controller.calls[before:] == [('start', 'private', dict(speaker=speaker))]
        assert not boost.get_sensitive()
        if outcome == 'cancel':
            window.action.clicked()
            controller.ready()
            assert controller.calls[before + 1:] == ['stop']
        else:
            controller.ready()
            assert controller.calls[before + 1:] == [('boost', True)]
            assert not boost.get_sensitive() and not boost.get_active()
            controller.boost_done(outcome == 'accept')
            assert boost.get_sensitive() and boost.get_active() == (outcome == 'accept')
            if outcome == 'reject':
                assert 'still off' in window.voice_boost_help.get_text()
        controller.ended()
        assert not boost.get_sensitive() and not boost.get_active()
        window.scan.clicked()
        controller.done(devices)
        if outcome == 'accept':
            assert boost.get_sensitive() and boost.get_active()
            # Turning boost off while live clears the saved boost preference.
            window.action.clicked()
            controller.ready()
            controller.boost_done(True)
            boost.clicked()
            controller.boost_done(True)
            controller.ended()
            window.scan.clicked()
            controller.done(devices)
            assert boost.get_sensitive() and not boost.get_active()

    for outcome in ('cancel', 'failure', 'unknown', 'loss', 'destroy'):
        window.scan.clicked()
        controller.done(dict(mic=[], speaker=[], camera=[camera]))
        if outcome == 'destroy':
            # Previous live loss saved camera=camera; failed/cancelled runs did not overwrite prefs.
            assert window.selected() == dict(camera=camera)
        else:
            off()
            choices['camera'].set_active(1)
        window.action.clicked()
        assert controller.calls[-1] == ('start', 'private', dict(camera=camera))
        if outcome == 'cancel':
            window.action.clicked()
            assert controller.calls[-1] == 'stop'
            controller.ready()  # Stop wins even when the live notification was already in flight.
            assert 'Live' not in window.get_title()
        elif outcome not in ('failure', 'unknown'):
            controller.ready()
            assert 'Camera' in window.status.get_text()
            assert not boost.get_sensitive() and not boost.get_active()
        if outcome == 'destroy':
            window.destroy()
            assert controller.calls[-1] == 'close'
            break
        if outcome == 'unknown':
            controller.ended()
            assert window.status.get_text() == 'Could not connect. Scan again to choose devices.'
        else:
            controller.ended('Check GStreamer.')
            assert window.status.get_text() == {
                'cancel': 'Sharing stopped. Scan again to choose devices.',
                'failure': 'Could not connect: Check GStreamer.',
                'loss': 'Connection lost: Check GStreamer.',
            }[outcome]
        off()
        assert window.scan.get_sensitive()

    import fleet_client
    import fleet_endpoint
    import fleet_tether
    import mediaferry
    from gi.repository import GLib

    def until(predicate):
        deadline = time.monotonic() + 2
        while not predicate():
            assert time.monotonic() < deadline
            Gtk.main_iteration_do(False)

    # Settings here and in Receive use the same isolated HOME. Device discovery,
    # BRIO controls and preview must never touch actual hardware.
    import blurcam_settings as blurcam
    folder = Path.home() / '.config/blurcam'
    folder.mkdir(parents=True)
    config, source = folder / 'config.json', folder / 'source'
    config.write_text('{"blur": 35, "extra": {"preserve": true}}')
    source.write_text('BRIO 4K\n')
    cameras = {'BRIO 4K': '/dev/video9', 'Webcam': '/dev/video2'}
    with patch.object(blurcam, '_cameras', return_value=cameras), patch.object(blurcam, '_zoom', return_value=150) as zoom:
        dialog = blurcam.BlurCamSettingsDialog(None)
        dialog.show_all()
        until(dialog.zoom.get_sensitive)
        assert dialog.source.get_active_id() == 'BRIO 4K' and dialog.blur.get_active()
        assert dialog.zoom.get_value_as_int() == 150
        dialog.zoom.set_value(200)
        dialog.blur.set_active(False)
        config.write_text('{"extra": {"preserve": true}, "updated": 2}')
        with config.open() as previous, source.open() as old_source:
            dialog.apply.clicked()
            zoom.assert_called_with('/dev/video9', 'BRIO 4K', 200)
            assert json.loads(config.read_text()) == {'blur': 1, 'extra': {'preserve': True}, 'updated': 2}
            assert 'blur' not in json.load(previous)
            dialog.source.set_active_id('Webcam')
            assert not dialog.zoom.get_sensitive()
            dialog.blur.set_active(True)
            dialog.apply.clicked()
            assert source.read_text().strip() == 'Webcam' and old_source.read().strip() == 'BRIO 4K'
            assert json.loads(config.read_text())['blur'] == 151
        dialog.source.set_active_id('off')
        dialog.apply.clicked()
        dialog.destroy()
        assert blurcam.load_settings() == ('off', True)
        assert zoom.call_count == 2
        zoom.side_effect = subprocess.CalledProcessError(1, 'v4l2-ctl')
        dialog = blurcam.BlurCamSettingsDialog(None)
        dialog.show_all()
        until(dialog.source.get_sensitive)
        assert dialog.source.get_active_id() == 'off' and not dialog.zoom.get_sensitive()
        dialog.source.set_active_id('BRIO 4K')
        until(lambda: 'Zoom unavailable' in dialog.status.get_text())
        assert not dialog.zoom.get_sensitive()
        dialog.destroy()
        assert blurcam.load_settings() == ('off', True)

    # The direct CLI opens the right picker, not a viewer or a device stream.
    opened = []

    def inspect_picker():
        for picker in Gtk.Window.list_toplevels():
            if isinstance(picker, MediaWindow) and picker.get_visible():
                opened.append((picker.client.host, picker.client.workspace, picker.client.target,
                               set(picker.choices), picker.selected(), picker.blurcam.get_visible(),
                               picker.blur_settings.get_visible()))
                picker.destroy()
                return
        Gtk.main_quit()

    with (patch.object(fleet_client.Tailnet, 'media_roles', return_value={'mic', 'camera'}) as roles_query,
          patch.object(fleet_endpoint, 'inventory', return_value=devices) as inventory,
          patch.object(fleet_endpoint, 'blurcam_registration', return_value=(True, 'Registered')) as register,
          patch.object(fleet_tether, '_snapshot') as lookup):
        GLib.idle_add(inspect_picker)
        mediaferry.main([client.host, client.workspace, '--target', 'windows'])
        assert opened == [(client.host, client.workspace, 'windows', set(devices), {}, True, True)]
        roles_query.assert_not_called()
        inventory.assert_not_called()

        scanned = []

        def inspect_scanned():
            for picker in Gtk.Window.list_toplevels():
                if isinstance(picker, MediaWindow) and picker.get_visible():
                    if picker.devices is None:
                        return True
                    scanned.append((picker.selected(), picker.choices['mic'].get_sensitive(),
                                    picker.choices['speaker'].get_sensitive(),
                                    picker.choices['camera'].get_sensitive()))
                    picker.destroy()
                    return False
            Gtk.main_quit()
            return False

        GLib.timeout_add(10, inspect_scanned)
        mediaferry.main([client.host, client.workspace, '--target', 'windows', '--scan'])
        assert scanned == [({}, True, False, True)]
        roles_query.assert_called_once()
        inventory.assert_called_once_with('pipewire-0')
        roles_query.reset_mock()
        inventory.reset_mock()

        # Pre-saved Windows selections restore on --scan (missing/unavailable roles fall back to Off).
        from fleet_media_window import _prefs_file, _save_prefs
        saved_client = SimpleNamespace(host=client.host, workspace='saved-vdi', target='windows')
        _save_prefs(saved_client, 'pipewire-0', dict(mic=other, speaker=speaker, camera=camera))
        scanned.clear()
        GLib.timeout_add(10, inspect_scanned)
        mediaferry.main([client.host, 'saved-vdi', '--target', 'windows', '--scan'])
        assert scanned == [(dict(mic=other, camera=camera), True, False, True)]
        # A namesake after the selected sensor must not steal its selection.
        # A replacement alone must stay Off, even with the same name and label.
        namesake = dict(camera, identity='graph:46')
        for choices, selected in (([camera, namesake], dict(mic=other, camera=camera)),
                                  ([namesake], dict(mic=other))):
            inventory.return_value = dict(devices, camera=choices)
            scanned.clear()
            GLib.timeout_add(10, inspect_scanned)
            mediaferry.main([client.host, 'saved-vdi', '--target', 'windows', '--scan'])
            assert scanned == [(selected, True, False, True)]
        # A hardware camera with a stable_id restores across PipeWire serial
        # and node-name changes, without letting a sibling sensor or ambiguous
        # duplicate steal the selection.
        brio_color = dict(label='Logitech BRIO (V4L2) — Color · /dev/video1', name='usb.brio',
                          identity='graph:101', stable_id='v4l2-serial:BRIO1:NV12,YUY2')
        brio_gray = dict(label='Logitech BRIO (V4L2) — Grayscale · /dev/video3', name='usb.brio.2',
                         identity='graph:102', stable_id='v4l2-serial:BRIO1:GRAY8')
        _save_prefs(saved_client, 'pipewire-0', dict(mic=other, speaker=speaker, camera=brio_color))
        replugged_color = dict(brio_color, name='usb.brio.4', identity='graph2:901')
        replugged_gray = dict(brio_gray, name='usb.brio.5', identity='graph2:902')
        for choices, selected in (
            ([replugged_gray, replugged_color], dict(mic=other, camera=replugged_color)),
            ([replugged_gray], dict(mic=other)),
            ([replugged_color, dict(replugged_color, identity='graph2:903')], dict(mic=other)),
        ):
            inventory.return_value = dict(devices, camera=choices)
            scanned.clear()
            GLib.timeout_add(10, inspect_scanned)
            mediaferry.main([client.host, 'saved-vdi', '--target', 'windows', '--scan'])
            assert scanned == [(selected, True, False, True)]
        _save_prefs(saved_client, 'pipewire-0', dict(mic=other, speaker=speaker, camera=camera))
        # Fleet VDI passes only the pin, not the label or menu position. Even
        # a failed preference must never reactivate a saved mic or namesake.
        color = dict(camera, label='BRIO — Color')
        gray = dict(namesake, label='BRIO — Grayscale')
        inventory.return_value = dict(devices, camera=[gray, color])
        with patch('sys.stdout', new_callable=io.StringIO) as stdout:
            assert mediaferry.main(['--list-cameras']) == 0
            assert json.loads(stdout.getvalue()) == [gray, color]
        camera_args = [client.host, 'saved-vdi', '--target', 'windows', '--scan', '--camera-stdin']
        for item in (color, gray):
            pin = {key: item[key] for key in ('name', 'identity')}
            scanned.clear()
            with patch('sys.stdin', io.StringIO(json.dumps(pin))):
                GLib.timeout_add(10, inspect_scanned)
                assert mediaferry.main(camera_args) == 0
            assert scanned == [(dict(camera=item), True, False, True)]

        for invalid in ({}, {'name': gray['name']}, dict(pin, identity=''), dict(pin, label='BRIO')):
            with patch('sys.stdin', io.StringIO(json.dumps(invalid))), patch('sys.stderr', io.StringIO()):
                try:
                    mediaferry.main(camera_args)
                except SystemExit as exc:
                    assert exc.code == 2
                else:
                    raise AssertionError('Invalid camera pin accepted')

        # An open destination chooser has no live status. A targeted launch
        # should reach it without scanning, starting a share or silently
        # changing its destination on the next request.
        launched = []
        def address_launcher():
            with patch('sys.stderr', io.StringIO()):
                for ws in ('first', 'second'):
                    launched.append(mediaferry.main([client.host, ws, '--target', 'windows']))

        def check_launcher():
            if len(launched) != 2:
                return True
            launcher = next(w for w in Gtk.Window.list_toplevels() if isinstance(w, mediaferry.DestinationWindow))
            launched.append((launcher.host.get_text(), launcher.workspace.get_text(), launcher.target.get_active_id(),
                             launcher.media_window))
            launcher.destroy()
            return False

        inventory.reset_mock()
        GLib.idle_add(threading.Thread(target=address_launcher, daemon=True).start)
        GLib.timeout_add(10, check_launcher)
        assert mediaferry.main([]) == 0
        assert launched == [0, 1, (client.host, 'first', 'windows', None)]
        inventory.assert_not_called()

        # The generic Open / Connect path can leave the same picker idle.
        # An exact request rescans it; another destination must not replace it.
        replies = []
        def send_camera():
            for workspace in ('different', 'saved-vdi'):
                with patch('sys.stdin', io.StringIO(json.dumps(pin))):
                    replies.append(mediaferry.main([client.host, workspace, '--target', 'windows',
                                                    '--scan', '--camera-stdin', '--show']))

        def warm_picker():
            picker = next(w for w in Gtk.Window.list_toplevels() if isinstance(w, MediaWindow) and w.get_visible())
            if not replies and picker.phase == 'idle':
                threading.Thread(target=send_camera, daemon=True).start()
                GLib.timeout_add(10, check_warm)
            return False

        def check_warm():
            if len(replies) != 2:
                return True
            return inspect_scanned()

        scanned.clear()
        inventory.reset_mock()
        GLib.idle_add(warm_picker)
        assert mediaferry.main([client.host, 'saved-vdi', '--target', 'windows']) == 0
        assert replies == [1, 0] and scanned == [(dict(camera=gray), True, False, True)]
        inventory.assert_called_once_with('pipewire-0')

        control = Controller()
        requested = MediaWindow(saved_client, control, available=lambda: True)
        assert requested.request_camera(pin)
        for missing in (dict(mic=[mic]), devices, dict(devices, camera=[dict(gray, name='replaced')]),
                        dict(devices, camera=[gray, gray])):
            control.done(missing)
            assert not requested.selected() and not requested.action.get_sensitive()
            assert 'unavailable' in requested.status.get_text()
            requested.scan.clicked()
        control.done(dict(devices, camera=[color, gray]))
        assert requested.selected() == dict(camera=gray) and all(c[0] == 'scan' for c in control.calls)
        requested.action.clicked()
        assert control.calls[-1] == ('start', 'pipewire-0', dict(camera=gray))
        assert not requested.request_camera(dict(pin, identity=color['identity']))
        control.ended()
        requested.destroy()
        inventory.return_value = devices
        # Updating saved prefs with a role left Off persists Off.
        _save_prefs(saved_client, 'pipewire-0', dict(mic=other))
        scanned.clear()
        GLib.timeout_add(10, inspect_scanned)
        mediaferry.main([client.host, 'saved-vdi', '--target', 'windows', '--scan'])
        assert scanned == [(dict(mic=other), True, False, True)]
        # Corrupt prefs file is ignored cleanly.
        _prefs_file().write_text('{bad json')
        scanned.clear()
        GLib.timeout_add(10, inspect_scanned)
        mediaferry.main([client.host, 'saved-vdi', '--target', 'windows', '--scan'])
        assert scanned == [({}, True, False, True)]
        roles_query.reset_mock()
        inventory.reset_mock()
        try:
            mediaferry.main(['--scan'])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError('--scan without HOST and WORKSPACE should fail')

        destination = mediaferry.DestinationWindow()
        destination.show_all()
        assert not destination.action.get_sensitive()
        destination.host.set_text('100.64.0.1')
        destination.workspace.set_text(client.workspace)
        destination.action.clicked()
        assert destination.media_window is None and 'hostname' in destination.status.get_text()
        destination.host.set_text(client.host)
        destination.action.clicked()
        window = destination.media_window
        choices = window.choices
        assert set(choices) == {'mic', 'speaker', 'camera'} and not destination.get_visible()
        off()
        lookup.assert_not_called()
        roles_query.assert_not_called()
        inventory.assert_not_called()
        register.assert_not_called()
        window.remote.set_text('private')
        assert not window.blurcam.get_sensitive()
        window.remote.set_text('pipewire-0')
        window.blurcam.clicked()
        until(lambda: window.phase == 'idle')
        register.assert_called_once_with(register=True)
        roles_query.assert_not_called()
        off()
        window.scan.clicked()
        until(lambda: window.phase == 'idle')
        inventory.assert_called_once_with('pipewire-0')
        assert choices['camera'].get_sensitive()
        off()
        window.destroy()
        assert destination.get_visible()
        destination.destroy()

    with patch.object(fleet_tether, '_request', side_effect=[None, {'peer': 'here', 'offers': []}]):
        destination = mediaferry.DestinationWindow()
        destination.show_all()
        destination.host.set_text(client.host)
        destination.workspace.set_text(client.workspace)
        for message in ('Tether unavailable', 'No suggestions found'):
            destination.search.clicked()
            until(lambda: destination.search.get_sensitive())
            assert message in destination.status.get_text()
            assert destination.host.get_text() == client.host and destination.action.get_sensitive()
            assert not destination.destinations and destination.media_window is None
        destination.destroy()

    with (patch.object(mediaferry.kvm_tether, 'offers', return_value=[(client.host, False)]),
          patch.object(mediaferry.kvm_media.Client, 'media_roles',
                       side_effect=mediaferry.kvm_media.Unavailable('Connect the USB cable.')),
          patch.object(fleet_endpoint, 'inventory') as inventory):
        destination = mediaferry.DestinationWindow('kvm')
        destination.show_all()
        until(destination.search.get_sensitive)
        assert not destination.workspace.get_visible()
        destination.offers.set_active(1)
        assert destination.action.get_sensitive()
        destination.action.clicked()
        window = destination.media_window
        until(lambda: window.phase == 'idle')
        assert window.client.host == client.host and window.client.target == 'kvm'
        assert window.call_panel is None and not window.voice_boost.get_sensitive()
        assert window.status.get_text() == 'Connect the USB cable.'
        inventory.assert_not_called()
        window.destroy()
        destination.target.set_active_id('linux')
        assert destination.workspace.get_visible() and not destination.action.get_sensitive()
        destination.destroy()

    # A wake-up click can precede the offer timer. Expiry must close stale
    # selections but never take Stop away from a live share.
    server = dict(address=client.host + ':47834', workspace=client.workspace, targets=['windows'])
    with (patch.object(fleet_tether, '_snapshot', return_value={'offers': [dict(server=server, ttl=10)]}),
          patch.object(time, 'clock_gettime') as clock):
        for before in ('scan', 'result', 'start', 'live'):
            clock.return_value = 100
            destination = mediaferry.DestinationWindow('windows')
            destination.show_all()
            destination.search.clicked()
            until(destination.search.get_sensitive)
            destination.offers.set_active(1)
            control = Controller()
            with patch.object(mediaferry, 'MediaController', return_value=control):
                destination.action.clicked()
            window = destination.media_window
            assert window.client.target == 'windows' and not control.calls
            if before == 'scan':
                clock.return_value = 110
            window.scan.clicked()
            if before != 'scan':
                if before == 'result':
                    clock.return_value = 110
                control.done(dict(mic=[mic]))
            if before in ('start', 'live'):
                window.choices['mic'].set_active(1)
                if before == 'start':
                    clock.return_value = 110
                window.action.clicked()
            if before == 'live':
                assert control.calls[-1] == ('start', 'pipewire-0', dict(mic=mic))
                control.ready()
                clock.return_value = 110
                destination.refresh()
                assert destination.media_window is window and window.phase == 'live'
                assert not window.voice_boost.get_sensitive()
                window.action.clicked()
                assert control.calls[-1] == 'stop'
                control.ended()
            else:
                expected = [] if before == 'scan' else [('scan', 'pipewire-0')]
                assert control.calls == [*expected, 'close']
            assert destination.media_window is None and destination.get_visible()
            assert not destination.action.get_sensitive()
            destination.destroy()

    # DestinationWindow's live run saved mic for windows:office; clear prefs before ReceivePanel's clean scan checks.
    from fleet_media_window import _prefs_file, live_status_file
    _prefs_file().unlink(missing_ok=True)

    # Hide-while-live: delete-event and Hide button keep sharing running, update
    # mediaferry-live.json, and --show / duplicate launch / --stop control the instance.
    live_ctrl = Controller()
    live_steps = []

    def drive_hidden():
        pickers = [w for w in Gtk.Window.list_toplevels() if isinstance(w, MediaWindow)]
        if not pickers:
            return True
        picker = pickers[-1]
        if not live_steps:
            assert not picker.hide_button.get_visible()
            assert picker._on_delete() is False
            picker.scan.clicked()
            live_ctrl.done(dict(mic=[mic], speaker=[speaker], camera=[camera]))
            picker.choices['speaker'].set_active(1)
            picker.choices['camera'].set_active(1)
            picker.action.clicked()
            assert picker.hide_button.get_visible()
            live_ctrl.ready()
            status = json.loads(live_status_file().read_text())
            assert status['phase'] == 'live' and status['roles'] == ['speaker', 'camera'] and status['hidden'] is False
            assert status['devices'] == {'speaker': speaker['label'], 'camera': camera['label']}
            live_read = read_live_status()
            assert live_read['devices'] == {'speaker': speaker['label'], 'camera': camera['label']}
            from tray import mediaferry_menu_lines
            assert mediaferry_menu_lines(live_read) == [
                'Mediaferry · Live · hide-ws',
                f"  Camera: {camera['label']}",
                f"  Speaker: {speaker['label']}",
            ]
            assert picker._on_delete() is True
            assert not picker.get_visible() and picker.phase == 'live' and 'stop' not in live_ctrl.calls
            status = json.loads(live_status_file().read_text())
            assert status['hidden'] is True
            # Duplicate launch re-presents the hidden window from another thread without spawning a second window.
            live_steps.append('showing')
            def trigger_show():
                with patch('sys.stderr', io.StringIO()):
                    for host, ws, kind in ((client.host, 'other', 'windows'), (client.host, 'hide-ws', 'linux'),
                                           ('other.example.ts.net', 'hide-ws', 'windows')):
                        assert mediaferry.main([host, ws, '--target', kind]) == 1
                assert read_live_status()['hidden']
                # A missing status file shouldn't spawn another picker.
                live_status_file().unlink()
                assert mediaferry.main([client.host, 'hide-ws', '--target', 'windows']) == 0
                with patch('sys.stdin', io.StringIO(json.dumps(pin))):
                    assert mediaferry.main([client.host, 'hide-ws', '--target', 'windows',
                                            '--show', '--scan', '--camera-stdin']) == 1
                live_steps.append('shown')
            threading.Thread(target=trigger_show, daemon=True).start()
            return True
        if live_steps == ['showing', 'shown']:
            if not picker.get_visible():
                return True
            assert picker.phase == 'live' and picker.voice_boost.get_sensitive()
            assert picker.get_focus() is picker.voice_boost
            picker.voice_boost.clicked()
            assert live_ctrl.calls[-1] == ('boost', True)
            live_ctrl.boost_done(True)
            assert picker.voice_boost.get_active()
            status = json.loads(live_status_file().read_text())
            assert status['hidden'] is False
            picker.hide_button.clicked()
            assert not picker.get_visible() and picker.phase == 'live'
            # Unexpected connection drop while hidden re-presents the window with the error.
            live_ctrl.ended('Lost link.')
            assert picker.get_visible() and 'Lost link.' in picker.status.get_text()
            assert json.loads(live_status_file().read_text())['phase'] == 'idle'
            # Start again, hide, and stop remotely via --stop: destroys hidden window cleanly.
            picker.scan.clicked()
            live_ctrl.done(dict(mic=[mic], speaker=[speaker], camera=[camera]))
            assert picker.selected() == dict(speaker=speaker, camera=camera)
            assert picker.voice_boost.get_active()
            picker.action.clicked()
            live_ctrl.ready()
            assert live_ctrl.calls[-1] == ('boost', True)
            live_ctrl.boost_done(True)
            picker.hide_button.clicked()
            assert not picker.get_visible()
            live_steps.append('stopping_sent')
            def trigger_stop():
                assert mediaferry.main(['--stop']) == 0
                live_steps.append('stopping')
            threading.Thread(target=trigger_stop, daemon=True).start()
            return True
        if live_steps == ['showing', 'shown', 'stopping_sent', 'stopping']:
            if picker.phase != 'stopping':
                return True
            assert live_ctrl.calls[-1] == 'stop'
            live_ctrl.ended()
            assert json.loads(live_status_file().read_text())['phase'] == 'idle'
            live_steps.append('done')
            return False
        return True

    with patch.object(mediaferry, 'MediaController', return_value=live_ctrl):
        GLib.timeout_add(15, drive_hidden)
        assert mediaferry.main([client.host, 'hide-ws', '--target', 'windows']) == 0
    assert live_steps == ['showing', 'shown', 'stopping_sent', 'stopping', 'done']
    assert mediaferry.main(['--show']) == 1
    assert mediaferry.main(['--stop']) == 1
    _prefs_file().unlink(missing_ok=True)

    # Exercise the real Receive → controller scan, including rescans and a
    # target change. No network, PipeWire or display connection is needed.
    from receive_panel import ReceivePanel

    queries = []

    class Guest(fleet_client.Tailnet):
        def media_roles(self):
            queries.append((self.host, self.workspace, self.target, threading.current_thread()))
            if isinstance(roles, Exception):
                raise roles
            return roles

    def scan():
        before = len(queries)
        inventory.reset_mock()
        window.scan.clicked()
        off()
        until(lambda: window.phase != 'scanning')
        assert len(queries) == before + 1
        assert queries[-1][:3] == (panel.fleet_host.get_text(), client.workspace, window.client.target)
        assert queries[-1][3] is not threading.current_thread()
        if isinstance(roles, Exception) or not roles:
            inventory.assert_not_called()
            assert not any(c.get_sensitive() for c in choices.values())
            assert ('Could not check' if isinstance(roles, Exception) else 'unavailable') in window.status.get_text()
        else:
            inventory.assert_called_once_with('pipewire-0')
            assert {r for r, c in choices.items() if c.get_sensitive()} == roles
        off()

    with patch.object(fleet_client, 'Tailnet', Guest), \
            patch.object(fleet_endpoint, 'inventory', return_value=devices) as inventory:
        panel = ReceivePanel()
        panel.kind.set_active_id('fleet-windows')
        panel.fleet_host.set_text(client.host)
        panel.workspace.set_text(client.workspace)
        assert panel.media.get_sensitive() and 'Windows' in panel.media.get_label()
        assert 'input' in panel.device_states['mic'].get_text()
        assert 'output' in panel.device_states['speaker'].get_text()
        assert panel.device_buttons['camera'].get_visible() and panel.blur_settings.get_visible()
        assert panel.device_buttons['camera'].get_label() == 'Camera to Windows…'
        panel.device_buttons['camera'].clicked()
        window = panel.media_window
        choices = window.choices
        assert set(choices) == set(devices) and not queries and not panel.cancel
        off()
        roles = frozenset({'mic'})
        scan()
        assert choices['mic'].get_sensitive() and not choices['speaker'].get_sensitive()
        assert choices['camera'].get_active_text() == 'Off — unavailable on this workspace'
        assert len(choices['speaker'].get_model()) == 1
        assert 'already shared' in window.voice_boost_help.get_text()
        choices['mic'].set_active(2)
        assert window.action.get_sensitive()
        roles = frozenset({'speaker'})
        scan()
        assert choices['speaker'].get_sensitive() and not choices['mic'].get_sensitive()
        assert len(choices['mic'].get_model()) == 1
        choices['speaker'].set_active(1)
        for roles, message in [(fleet_client.PreviewDenied('private'), 'host declined'),
                               (fleet_client.NoReply('private'), 'without replying'),
                               (ValueError('private'), 'Unexpected reply')]:
            scan()
            assert message in window.status.get_text() and 'private' not in window.status.get_text()
        for roles in (frozenset(), PermissionError(), EOFError(), OSError()):
            scan()
        roles = frozenset({'camera'})
        scan()
        choices['camera'].set_active(1)
        assert window.selected() == {'camera': camera}
        roles = frozenset(devices)
        scan()
        assert all(c.get_sensitive() for c in choices.values())
        choices['mic'].set_active(1)
        panel.fleet_host.set_text('second.example.ts.net')
        assert panel.media_window is None
        panel.media.clicked()
        window = panel.media_window
        choices = window.choices
        off()
        assert window.client.host == 'second.example.ts.net'
        roles = frozenset({'speaker'})
        scan()
        choices['speaker'].set_active(1)
        with patch.object(window.controller, 'start', controller.start), \
                patch.object(window.controller, 'stop', controller.stop):
            window.action.clicked()
            assert controller.calls[-1] == ('start', 'pipewire-0', dict(speaker=speaker))
            assert 'Connecting' in panel.device_states['speaker'].get_text()
            controller.ready()
            assert 'Live' in panel.device_states['speaker'].get_text()
            assert 'Headphones' in panel.device_states['speaker'].get_text()
            assert 'Live' not in panel.device_states['mic'].get_text()
            assert panel.stop_media.get_visible()
            panel.kind.set_active_id('fleet')
            panel.fleet_host.set_text(client.host)
            assert 'Windows' in panel.media.get_label()
            assert panel.blurcam.get_visible() and panel.blur_state.get_visible()
            assert panel.device_buttons['camera'].get_label() == 'Camera to Windows…'
            panel.device_buttons['speaker'].clicked()
            assert panel.media_window is window and window.phase == 'live'
            assert window.get_focus() is window.voice_boost and window.voice_boost.get_sensitive()
            assert window.client.host == 'second.example.ts.net' and window.client.target == 'windows'
            assert 'second.example.ts.net' in panel.device_title.get_text()
            panel.stop_media.clicked()
            assert controller.calls[-1] == 'stop'
            controller.ended()
        assert panel.media_window is None and 'Windows' not in panel.media.get_label()
        assert panel.blurcam.get_visible() and panel.blur_state.get_visible()
        panel.media.clicked()
        window = panel.media_window
        choices = window.choices
        assert 'camera' in choices and window.client.target == 'linux' and window.client.host == client.host
        off()
        roles = frozenset({'mic', 'camera'})
        scan()
        assert 'unavailable' in choices['speaker'].get_active_text()
        choices['camera'].set_active(1)
        assert window.selected() == {'camera': camera}
        for roles in (PermissionError(), frozenset(), frozenset({'speaker'})):
            scan()
        assert len(choices['camera'].get_model()) == 1
        roles = frozenset({'mic', 'camera'})
        scan()
        choices['mic'].set_active(1)
        with patch.object(window.controller, 'start', controller.start), \
                patch.object(window.controller, 'stop', controller.stop):
            window.action.clicked()
            controller.ready()
            panel.kind.set_active_id('fleet-windows')
            assert panel.media_window is window and window.phase == 'live'
            assert panel.blurcam.get_visible() and panel.device_buttons['camera'].get_visible()
            assert 'Linux' in panel.media.get_label()
            panel.stop_media.clicked()
            controller.ended()
        assert panel.media_window is None and 'Windows' in panel.media.get_label()
        assert panel.blurcam.get_visible() and panel.device_buttons['camera'].get_visible()
        panel.destroy()

        # Before GLib runs its expiry timer after suspend, an already-open
        # picker still has a mic selection. Neither scan nor Start may use it.
        for kind in ('fleet-windows', 'fleet'):
            for before in ('scan', 'result', 'start', 'live', 'viewing'):
                panel = ReceivePanel()
                panel.kind.set_active_id(kind)
                with patch('receive_panel.time.clock_gettime', return_value=100) as clock:
                    panel._show_offers([(client.host, client.workspace, 110)])
                    panel.offers.set_active(1)
                    control = Controller()
                    with patch('fleet_media_control.MediaController', return_value=control):
                        panel.media.clicked()
                        window = panel.media_window
                        if before == 'scan':
                            clock.return_value = 110
                        window.scan.clicked()
                        if before != 'scan':
                            if before == 'result':
                                clock.return_value = 110
                            control.done(dict(mic=[mic]))
                        if before in ('start', 'live', 'viewing'):
                            window.choices['mic'].set_active(1)
                            if before == 'viewing':
                                panel.viewing = True
                                panel.cancel = threading.Event()
                            if before != 'live':
                                clock.return_value = 110
                            window.action.clicked()
                        if before in ('live', 'viewing'):
                            assert control.calls[-1] == ('start', 'pipewire-0', dict(mic=mic))
                            control.ready()
                            clock.return_value = 111
                            panel._show_offers([])
                            assert panel.media_window is window and window.phase == 'live'
                            window.action.clicked()
                            assert control.calls[-1] == 'stop'
                            control.ended()
                        else:
                            assert panel.media_window is None
                            expected = [] if before == 'scan' else [('scan', 'pipewire-0')]
                            assert control.calls == [*expected, 'close'], (kind, before, control.calls)
                    panel.destroy()

        # When standalone Mediaferry is already live for the workspace, Receive
        # surfaces its active devices and re-presents that window instead of
        # opening a duplicate picker whose role scan returns empty.
        import socket as _socket
        from fleet_media_window import control_socket_path, live_status_file
        ext_events = []
        sock_path = control_socket_path()
        sock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        sock_path.unlink(missing_ok=True)
        ext_sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        ext_sock.bind(str(sock_path))
        ext_sock.listen(4)
        ext_sock.settimeout(0.2)
        ext_stop = threading.Event()

        def ext_serve():
            while not ext_stop.is_set():
                try:
                    conn, _ = ext_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    cmd = conn.recv(32).decode('ascii', errors='ignore').strip()
                    if not cmd:
                        continue
                    ext_events.append(cmd)
                    conn.sendall(b'OK\n')

        ext_thread = threading.Thread(target=ext_serve, daemon=True)
        ext_thread.start()
        status_path = live_status_file()
        status_path.write_text(json.dumps({
            'pid': os.getpid(),
            'phase': 'live',
            'roles': ['mic', 'speaker', 'camera'],
            'hidden': True,
            'host': client.host,
            'workspace': client.workspace,
            'target': 'windows',
            'devices': {'mic': 'Headset Mic', 'speaker': 'MacBook Speakers', 'camera': 'BlurCam (registered)'},
        }))
        try:
            with patch('os.getpid', return_value=os.getpid() + 1):
                panel = ReceivePanel()
                panel.kind.set_active_id('fleet-windows')
                panel.fleet_host.set_text(client.host)
                panel.workspace.set_text(client.workspace)
                panel.update_media()
                assert panel.stop_media.get_visible()
                assert 'Live · Headset Mic' == panel.device_states['mic'].get_text()
                assert 'Live · MacBook Speakers' == panel.device_states['speaker'].get_text()
                assert 'Live · BlurCam (registered)' == panel.device_states['camera'].get_text()
                panel.media.clicked()
                assert panel.media_window is None
                assert ext_events == ['SHOW']
                panel.stop_media.clicked()
                assert ext_events == ['SHOW', 'STOP']
                panel.workspace.set_text('other')
                panel.media.clicked()
                assert 'destination' in panel.status.get_text() and panel.media_window is None
                assert ext_events == ['SHOW', 'STOP']
                panel.workspace.set_text(client.workspace)
                # Closing an idle MediaWindow in another process must never
                # clobber an active external Mediaferry's live status file.
                owner = sock_path.stat()
                other = MediaWindow(client, Controller(), available=lambda: True)
                assert not other.owns_controls()
                other.destroy()
                assert os.path.samestat(owner, sock_path.stat())
                kept = read_live_status()
                assert kept is not None and kept['roles'] == ['mic', 'speaker', 'camera']
                assert kept['devices']['camera'] == 'BlurCam (registered)'
                # A valid-looking file belonging to a different process must
                # not authorize commands to an unrelated listener.
                status_path.write_text(json.dumps(dict(kept, pid=os.getppid())))
                panel.media.clicked()
                assert panel.media_window is None and 'Mediaferry' in panel.status.get_text()
                assert ext_events == ['SHOW', 'STOP']
                panel.destroy()
        finally:
            ext_stop.set()
            ext_sock.close()
            ext_thread.join(timeout=1)
            sock_path.unlink(missing_ok=True)
            status_path.unlink(missing_ok=True)

        # A listening but unresponsive owner is not a stale socket. No
        # duplicate picker or replacement listener, even without live JSON.
        with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as hung:
            hung.bind(str(sock_path))
            hung.listen(4)
            owner = sock_path.stat()
            panel = ReceivePanel()
            panel.kind.set_active_id('fleet-windows')
            panel.fleet_host.set_text(client.host)
            panel.workspace.set_text(client.workspace)
            panel.media.clicked()
            assert panel.media_window is None and 'Mediaferry' in panel.status.get_text()
            assert os.path.samestat(owner, sock_path.stat())
            panel.destroy()

        # The abandoned socket can now be reclaimed. A corrupt status with
        # a reused PID is not a grant or a reason to send a command.
        status_path.write_text(json.dumps({'phase': 'live', 'pid': os.getpid(), 'roles': [None, {}]}))
        assert read_live_status() is None
        panel = ReceivePanel()
        panel.kind.set_active_id('fleet-windows')
        panel.fleet_host.set_text(client.host)
        panel.workspace.set_text(client.workspace)
        panel.media.clicked()
        assert panel.media_window.owns_controls() and not panel.media_window.selected()
        panel.destroy()
        assert not sock_path.exists()
