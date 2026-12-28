"""Windows app picker on an isolated GTK desktop. No guest, stream or Tether access."""
import os
import shutil
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

if __package__:
    from .test_receiver_fleet import HOST, PYTHON, eventually, private_desktop
else:
    from test_receiver_fleet import HOST, PYTHON, eventually, private_desktop


class LaunchPickerTests(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and shutil.which('sway'), 'Needs private Sway')
    def test_windows_picker(self):
        if subprocess.call([PYTHON, '-c', "import gi; gi.require_version('Gtk', '3.0')"]):
            self.skipTest('Needs GTK 3')
        subprocess.run([PYTHON, '-B', __file__, '--exercise'], env=private_desktop(self), check=True, timeout=12)


def exercise():
    if os.environ.get('WLR_BACKENDS') != 'headless' or os.environ['HOME'] != os.environ['XDG_RUNTIME_DIR']:
        raise RuntimeError('Private display required')
    import gi
    gi.require_version('Gtk', '3.0')
    from gi.repository import GLib, Gtk
    import fleet_tether
    import receiver
    from receive_panel import ReceivePanel

    def pump():
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def until(predicate):
        eventually(predicate, pump)

    apps = [dict(id='a' * 32, name='Calculator'), dict(id='b' * 32, name='Photo Editor')]
    windows = [dict(id='1' * 32, app='Editor', title='Lake'), dict(id='2' * 32, app='Editor', title='Park')]
    ui = threading.get_ident()
    workers = []

    def installed(*args):
        workers.append(threading.get_ident())
        return apps

    def choose(panel):
        panel.find_apps.clicked()
        until(panel.catalog.get_visible)
        assert not panel.action.get_sensitive()
        panel.catalog.search.set_text('EDIt pho')
        panel.catalog.search.emit('activate')
        assert panel.action.get_sensitive() and panel.inputs.get_visible()

    with (patch.object(fleet_tether, 'fleet_offers', return_value=[]),
          patch.object(receiver, 'installed_apps', side_effect=installed) as listing,
          patch.object(receiver, 'launch_app', return_value=windows[:1]) as launch,
          patch.object(receiver, 'app_windows', return_value=windows) as running,
          patch.object(receiver, 'connect_app') as connect):
        window = Gtk.Window(title='Screenferry', default_width=480, resizable=False)
        panel = ReceivePanel()
        window.add(panel)
        window.show_all()
        assert not panel.find_apps.get_visible()
        panel.kind.set_active_id('macos-app')
        assert not panel.find_apps.get_visible()
        panel.kind.set_active_id('windows-app')
        assert not panel.find_apps.is_sensitive()
        panel.fleet_host.set_text(HOST)
        panel.workspace.set_text('desk')
        listing.assert_not_called()
        choose(panel)
        listing.assert_called_once_with(HOST, 'desk', 'windows')
        assert ui not in workers
        assert panel.catalog.name.get_text() == 'Photo Editor'
        panel.catalog.summary.get_children()[-1].clicked()
        panel.catalog.search.set_text('missing')
        assert panel.catalog.empty.get_visible() and not panel.action.get_sensitive() and not panel.inputs.get_visible()
        panel.catalog.search.set_text('photo')
        panel.catalog.rows.row_activated(Gtk.TreePath.new_first(), panel.catalog.rows.get_column(0))
        panel.workspace.emit('activate')
        launch.assert_not_called()
        panel.mouse.set_active(False)
        panel.clip_paste.set_active_id('ctrl-v')
        panel.text_clarity.set_active(True)
        panel.action.clicked()
        panel.action.clicked()
        until(lambda: connect.called and not panel.app_views)
        launch.assert_called_once_with(HOST, 'desk', 'windows', apps[1]['id'])
        assert connect.call_args.args[:6] == (HOST, 'desk', 'windows', windows[0]['id'], True, False)
        options = connect.call_args.kwargs
        assert options['clipboard'] and options['paste_mode'] == 'ctrl-v' and options['text_clarity']
        assert not options.get('show', False) and not panel.text_clarity.get_active()
        connect.reset_mock()

        launch.return_value = windows
        choose(panel)
        panel.keyboard.set_active(False)
        panel.mouse.set_active(False)
        panel.action.clicked()
        until(panel.app_row.get_visible)
        assert not panel.app_list.get_active_id()
        connect.assert_not_called()
        panel.app_list.set_active(2)
        assert not panel.keyboard.get_active() and not panel.mouse.get_active()
        panel.action.clicked()
        until(lambda: connect.called and not panel.app_views)
        assert connect.call_args.args[3:6] == (windows[1]['id'], False, False)
        assert not connect.call_args.kwargs['clipboard']
        assert launch.call_count == 2

        launch.return_value = []
        choose(panel)
        panel.action.clicked()
        until(lambda: 'App started' in panel.status.get_text())
        assert 'Find windows' in panel.status.get_text()
        panel.action.clicked()
        until(panel.app_row.get_visible)
        running.assert_called_once_with(HOST, 'desk', 'windows')
        panel.app_list.set_active(1)
        assert panel.inputs.get_visible() and panel.clip_box.get_visible()
        assert panel.keyboard.get_active() and panel.mouse.get_active()
        panel.clipboard.set_active(False)
        panel.action.clicked()
        until(lambda: connect.call_count == 2 and not panel.app_views)
        assert connect.call_args.args[3:6] == (windows[0]['id'], True, True)
        assert not connect.call_args.kwargs['clipboard'] and not connect.call_args.kwargs.get('show', False)
        assert launch.call_count == 3
        connect.reset_mock()

        panel.direct.set_active(True)
        panel.guest.set_text('guest')
        listing.side_effect = None
        listing.return_value = []
        panel.find_apps.clicked()
        until(lambda: 'No installed apps' in panel.status.get_text())
        assert not panel.catalog.get_visible() and panel.action.is_sensitive()
        listing.side_effect = installed
        launch.side_effect = RuntimeError('Cannot start app')
        choose(panel)
        assert listing.call_args.args == ('guest', None, 'windows')
        panel.action.clicked()
        until(lambda: 'Cannot start app' in panel.status.get_text())
        assert launch.call_args.args == ('guest', None, 'windows', apps[1]['id'])
        assert not panel.catalog.get_visible() and not panel.app_row.get_visible()
        panel.action.clicked()
        until(panel.app_row.get_visible)
        assert launch.call_count == 4

        # A late response must not attach even if the user re-enters the same alias.
        for change in ('cancel', 'edit', 'destroy'):
            started, release, delivered = threading.Event(), threading.Event(), threading.Event()

            def slow(*args):
                workers.append(threading.get_ident())
                started.set()
                assert release.wait(3)
                return windows[:1]

            def dispatch(callback, *args):
                idle(callback, *args)
                idle(delivered.set)

            launch.side_effect = slow
            choose(panel)
            idle = GLib.idle_add
            with patch.object(GLib, 'idle_add', dispatch):
                panel.action.clicked()
                until(started.is_set)
                if change == 'cancel':
                    panel.find_apps.clicked()
                elif change == 'edit':
                    panel.guest.set_text('second')
                    panel.guest.set_text('guest')
                else:
                    window.destroy()
                release.set()
                until(delivered.is_set)
            assert ui not in workers
            connect.assert_not_called()

        # The auxiliary picker hands off the window, never the launch selection.
        launch.side_effect = None
        launch.return_value = windows[:1]
        opened = Mock()
        window = Gtk.Window()
        picker = ReceivePanel(open_app=opened)
        picker.direct.set_active(True)
        picker.guest.set_text('guest')
        window.add(picker)
        window.show_all()
        choose(picker)
        picker.action.clicked()
        until(lambda: opened.called and not window.get_visible())
        assert opened.call_args.args[:6] == ('guest', None, 'windows', windows[0]['id'], True, True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--exercise']:
        exercise()
    else:
        unittest.main()
