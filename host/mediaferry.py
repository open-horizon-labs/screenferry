"""Choose local devices for a Linux or Windows workspace without a viewer."""

import argparse
import os
import socket
import threading
import time

from fleet_client import Tailnet
from fleet_media_control import MediaController
from fleet_media_window import GLib, Gtk, MediaWindow, Pango, TITLE, control_socket_path
from fleet_tether import fleet_offers


def send_instance_command(command):
    path = control_socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(str(path))
            sock.sendall((command + '\n').encode('ascii'))
            return sock.recv(16).strip() == b'OK'
    except OSError:
        return False


class _InstanceServer:
    def __init__(self, on_show, on_stop):
        self._on_show = on_show
        self._on_stop = on_stop
        self._path = control_socket_path()
        self._sock = None
        self._watch = None
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._path.unlink(missing_ok=True)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self._path))
            os.chmod(self._path, 0o600)
            sock.listen(4)
            sock.setblocking(False)
            self._sock = sock
            self._watch = GLib.io_add_watch(sock.fileno(), GLib.IO_IN, self._accept)
        except OSError:
            self.close()

    def _accept(self, *_):
        if not self._sock:
            return False
        while True:
            try:
                conn, _ = self._sock.accept()
            except BlockingIOError:
                break
            except OSError:
                return False
            with conn:
                conn.settimeout(0.2)
                try:
                    cmd = conn.recv(32).decode('ascii', errors='ignore').strip()
                except OSError:
                    continue
                try:
                    if cmd == 'SHOW':
                        GLib.idle_add(self._on_show)
                        conn.sendall(b'OK\n')
                    elif cmd == 'STOP':
                        GLib.idle_add(self._on_stop)
                        conn.sendall(b'OK\n')
                except OSError:
                    pass
        return True

    def close(self):
        if self._watch is not None:
            GLib.source_remove(self._watch)
            self._watch = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            pass


class DestinationWindow(Gtk.Window):
    def __init__(self, target='linux'):
        super().__init__(title=TITLE, border_width=18, default_width=460, resizable=False)
        self.media_window = None
        self._request = None
        self._timer = None
        self._deadline = None
        self.destinations = []

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(box)
        heading = Gtk.Label(xalign=0)
        heading.set_markup(f'<b>{TITLE}</b>\nChoose a workspace for your audio or camera.')
        box.add(heading)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        box.add(grid)

        def field(row, text, widget):
            label = Gtk.Label(label=text, xalign=0, use_underline=True)
            label.set_mnemonic_widget(widget)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(widget, 1, row, 2, 1)

        self.target = Gtk.ComboBoxText(hexpand=True)
        self.target.append('linux', 'Linux workspace')
        self.target.append('windows', 'Windows VM')
        self.target.set_active_id(target)
        field(0, '_Destination', self.target)
        self.offers = Gtk.ComboBoxText(hexpand=True)
        self.offers.get_accessible().set_name('Tether suggestions')
        self.offers.get_cells()[0].set_property('ellipsize', Pango.EllipsizeMode.END)
        self.offers.get_cells()[0].set_property('max-width-chars', 32)
        self.search = Gtk.Button.new_with_mnemonic('Find on _Tether')
        grid.attach(self.offers, 0, 1, 2, 1)
        grid.attach(self.search, 2, 1, 1, 1)
        self.host = Gtk.Entry(placeholder_text='machine.tailnet.ts.net')
        self.workspace = Gtk.Entry(placeholder_text='Workspace ID')
        field(2, '_MagicDNS host', self.host)
        field(3, '_Workspace', self.workspace)
        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=50)
        box.add(self.status)
        self.action = Gtk.Button.new_with_mnemonic('_Choose devices…')
        self.action.get_style_context().add_class('suggested-action')
        box.add(self.action)

        self.target.connect('changed', self.reset)
        self.search.connect('clicked', self.discover)
        self.offers.connect('changed', self.choose)
        self.host.connect('changed', self.edited)
        self.workspace.connect('changed', self.edited)
        self.workspace.connect('activate', self.open_devices)
        self.action.connect('clicked', self.open_devices)
        self.connect('destroy', self.shutdown)
        self.reset()
        self.host.grab_focus()

    def shutdown(self, *_):
        self._request = None
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = None
        if self.media_window:
            self.media_window.destroy()

    def reset(self, *_):
        self._request = None
        self.search.set_sensitive(True)
        if self._deadline is not None:
            self.host.set_text('')
            self.workspace.set_text('')
        self.destinations = []
        self.refresh()
        self.edited()

    def edited(self, *_):
        self._deadline = None  # Typing a destination is independent of discovery.
        self.action.set_sensitive(bool(self.host.get_text().strip() and self.workspace.get_text().strip()))
        self.status.set_text('Nothing is shared until you select devices and start sharing.')

    def discover(self, *_):
        self.reset()
        self._request = request = object()
        target = self.target.get_active_id()
        self.search.set_sensitive(False)
        self.status.set_text('Looking for workspaces on Tether…')

        def finish(destinations):
            if request is not self._request:
                return
            self._request = None
            self.search.set_sensitive(True)
            self.destinations = destinations or []
            self.refresh()
            if destinations is None:
                self.status.set_text('Tether unavailable. Try again or enter a MagicDNS host and workspace ID.')
            elif self.destinations:
                self.status.set_text('Choose a suggestion and check the host and workspace.')
            else:
                self.status.set_text('No suggestions found. Enter a MagicDNS host and workspace ID.')

        def work():
            GLib.idle_add(finish, fleet_offers(target))

        threading.Thread(target=work, daemon=True).start()

    def refresh(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = None
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        self.destinations = [row for row in self.destinations if row[2] > now]
        self.offers.remove_all()
        self.offers.append_text('Choose a suggestion' if self.destinations else 'Enter a destination below')
        for host, workspace, _ in self.destinations:
            self.offers.append_text(f'{workspace} on {host}')
        self.offers.set_active(0)
        self.offers.set_sensitive(bool(self.destinations))
        self.available()
        if self.destinations:
            self._timer = GLib.timeout_add(1000, self.expire)

    def expire(self):
        # GLib timers pause during suspend. Also check boot time on each use.
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        if all(end > now for _, _, end in self.destinations):
            return True
        self._timer = None
        self.refresh()
        return False

    def choose(self, *_):
        index = self.offers.get_active()
        if index > 0:
            host, workspace, end = self.destinations[index - 1]
            self.offers.set_active(0)
            self.host.set_text(host)
            self.workspace.set_text(workspace)
            self._deadline = end
            self.available()

    def available(self):
        if self._deadline is None or self._deadline > time.clock_gettime(time.CLOCK_BOOTTIME):
            return True
        # Never hide Stop or retarget an established share. Recheck on end.
        if self.media_window and self.media_window.phase not in ('idle', 'scanning'):
            return False
        self.host.set_text('')
        self.workspace.set_text('')
        self.status.set_text('Suggestion expired. Find it again or enter a destination.')
        if self.media_window:
            self.media_window.destroy()
        return False

    def open_devices(self, *_):
        if self.media_window or not self.action.get_sensitive() or not self.available():
            return
        try:
            client = Tailnet(self.host.get_text().strip(), self.workspace.get_text().strip(), self.target.get_active_id())
        except ValueError as error:
            self.status.set_text(str(error))
            return

        def closed(_):
            self.media_window = None
            if not self.in_destruction():
                self.available()
                self.present()

        self._request = None
        self.search.set_sensitive(True)
        self.media_window = window = MediaWindow(client, MediaController(client), available=self.available,
                                                 on_end=self.available, allow_registration=True)
        window.connect('destroy', closed)
        self.hide()
        window.show_all()
        window.present()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', nargs='?', help='Full MagicDNS hostname')
    parser.add_argument('workspace', nargs='?', help='Workspace ID')
    parser.add_argument('--target', choices=('linux', 'windows'), default='linux')
    parser.add_argument('--scan', action='store_true',
                        help='Scan available devices immediately when HOST and WORKSPACE are given')
    parser.add_argument('--show', action='store_true',
                        help='Bring an already-running Mediaferry window forward')
    parser.add_argument('--stop', action='store_true',
                        help='Stop active Mediaferry sharing in the running instance')
    args = parser.parse_args(argv)
    if args.show and args.stop:
        parser.error('Choose either --show or --stop.')
    if args.show:
        return 0 if send_instance_command('SHOW') else 1
    if args.stop:
        return 0 if send_instance_command('STOP') else 1
    if (args.host is None) != (args.workspace is None):
        parser.error('Provide both HOST and WORKSPACE, or neither to choose a destination.')
    if args.scan and args.host is None:
        parser.error('--scan requires both HOST and WORKSPACE.')
    try:
        client = Tailnet(args.host, args.workspace, args.target) if args.host is not None else None
    except ValueError as error:
        parser.error(str(error))
    if send_instance_command('SHOW'):
        return 0
    if not Gtk.init_check()[0]:
        parser.exit(1, 'Mediaferry needs a local graphical session.\n')
    GLib.set_application_name(TITLE)
    if client:
        window = MediaWindow(client, MediaController(client), available=lambda: True, allow_registration=True)
    else:
        window = DestinationWindow(args.target)

    def show_running():
        target = window.media_window if isinstance(window, DestinationWindow) and window.media_window else window
        if isinstance(target, MediaWindow):
            target.present_window()
        else:
            target.show_all()
            target.present()
        return False

    def stop_running():
        target = window.media_window if isinstance(window, DestinationWindow) and window.media_window else window
        if isinstance(target, MediaWindow):
            target.stop_sharing()
        return False

    server = _InstanceServer(show_running, stop_running)

    def finished(*_):
        server.close()
        Gtk.main_quit()

    window.connect('destroy', finished)
    window.show_all()
    if client and args.scan:
        GLib.idle_add(window.discover)
    Gtk.main()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
