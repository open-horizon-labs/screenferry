"""Choose local devices for a workspace or physical computer without a viewer."""

import argparse
import json
import subprocess
import sys
import threading
import time

import fleet_endpoint
from fleet_client import Tailnet
from fleet_media_control import MediaController
from fleet_media_window import (
    GLib,
    Gtk,
    INSTANCE_ERROR,
    InstanceServer,
    MediaWindow,
    Pango,
    TITLE,
    destination,
    present_instance,
    read_live_status,
    send_instance_command,
)
from fleet_tether import fleet_offers
import kvm_media
import kvm_tether


def _client(host, workspace, target):
    if target == 'kvm':
        return kvm_media.Client(host)
    return Tailnet(host, workspace, target)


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
        heading.set_markup(f'<b>{TITLE}</b>\nChoose a destination for your audio or camera.')
        box.add(heading)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        box.add(grid)

        def field(row, text, widget):
            label = Gtk.Label(label=text, xalign=0, use_underline=True)
            label.set_mnemonic_widget(widget)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(widget, 1, row, 2, 1)
            return label

        self.target = Gtk.ComboBoxText(hexpand=True)
        self.target.append('linux', 'Linux workspace')
        self.target.append('windows', 'Windows VM')
        self.target.append('kvm', 'Physical computer · NanoKVM')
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
        self.workspace_label = field(3, '_Workspace', self.workspace)
        for widget in (self.workspace_label, self.workspace):
            widget.set_no_show_all(True)
        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=50)
        box.add(self.status)
        self.action = Gtk.Button.new_with_mnemonic('_Choose devices…')
        self.action.get_style_context().add_class('suggested-action')
        box.add(self.action)

        self.target.connect('changed', self.change_target)
        self.search.connect('clicked', self.discover)
        self.offers.connect('changed', self.choose)
        self.host.connect('changed', self.edited)
        self.workspace.connect('changed', self.edited)
        self.workspace.connect('activate', self.open_devices)
        self.action.connect('clicked', self.open_devices)
        self.connect('destroy', self.shutdown)
        self.change_target()
        self.host.grab_focus()

    def change_target(self, *_):
        kvm = self.target.get_active_id() == 'kvm'
        self.workspace_label.set_visible(not kvm)
        self.workspace.set_visible(not kvm)
        if kvm:
            self.host.set_text('')
            self.workspace.set_text('')
            self.discover()
        else:
            self.reset()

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
        self.action.set_sensitive(bool(self.host.get_text().strip() and
                                       (self.target.get_active_id() == 'kvm' or self.workspace.get_text().strip())))
        self.status.set_text('Nothing is shared until you select devices and start sharing.')

    def discover(self, *_):
        self.reset()
        self._request = request = object()
        target = self.target.get_active_id()
        self.search.set_sensitive(False)
        kvm = target == 'kvm'
        self.status.set_text('Looking for physical computers on Tether…' if kvm else 'Looking for workspaces on Tether…')

        def finish(destinations):
            if request is not self._request:
                return
            self._request = None
            self.search.set_sensitive(True)
            self.destinations = destinations or []
            self.refresh()
            if kvm:
                self.status.set_text('Choose a NanoKVM or enter its full MagicDNS name.' if self.destinations
                                     else 'No NanoKVM found. Check Tailscale SSH or enter its full MagicDNS name.')
            elif destinations is None:
                self.status.set_text('Tether unavailable. Try again or enter a MagicDNS host and workspace ID.')
            elif self.destinations:
                self.status.set_text('Choose a suggestion and check the host and workspace.')
            else:
                self.status.set_text('No suggestions found. Enter a MagicDNS host and workspace ID.')

        def work():
            if kvm:
                devices = kvm_tether.offers() or []
                end = time.clock_gettime(time.CLOCK_BOOTTIME) + 30
                GLib.idle_add(finish, [(host, '', end) for host, _ in devices])
            else:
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
            self.offers.append_text(f'{workspace} on {host}' if workspace else host)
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
            client = _client(self.host.get_text().strip(), self.workspace.get_text().strip(), self.target.get_active_id())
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
                                                 on_end=self.available, allow_registration=True,
                                                 external_server=True)
        window.connect('destroy', closed)
        self.hide()
        window.show_all()
        window.present()
        if client.target == 'kvm':
            window.discover()


def _valid_camera(pin):
    return (isinstance(pin, dict) and pin.keys() == {'name', 'identity'}
            and all(isinstance(v, str) and 0 < len(v) <= 255 and v.isprintable() and v.strip() == v
                    for v in pin.values()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', nargs='?', help='Full MagicDNS hostname')
    parser.add_argument('workspace', nargs='?', help='Workspace ID')
    parser.add_argument('--target', choices=('linux', 'windows', 'kvm'), default='linux')
    parser.add_argument('--scan', action='store_true',
                        help='Scan available devices immediately when a destination is given')
    parser.add_argument('--show', action='store_true',
                        help='Bring an already-running Mediaferry window forward')
    parser.add_argument('--stop', action='store_true',
                        help='Stop active Mediaferry sharing in the running instance')
    parser.add_argument('--list-cameras', action='store_true',
                        help='Print local pipewire-0 camera choices as JSON without opening a stream')
    parser.add_argument('--camera-stdin', action='store_true',
                        help='Preselect only the Windows camera named by a JSON {name, identity} on stdin')
    args = parser.parse_args(argv)
    if args.list_cameras:
        if args.host or args.scan or args.camera_stdin or args.show or args.stop:
            parser.error('--list-cameras takes no destination or action.')
        try:
            print(json.dumps(fleet_endpoint.inventory('pipewire-0')['camera']))
        except (OSError, ValueError, subprocess.SubprocessError):
            parser.exit(1, 'Cannot list local cameras.\n')
        return 0
    camera = None
    if args.camera_stdin:
        if args.stop or args.target != 'windows' or not args.scan:
            parser.error('--camera-stdin requires --target windows and --scan, without --stop.')
        try:
            camera = json.loads(sys.stdin.read(2049))
        except ValueError:
            parser.error('Expected a JSON camera selection.')
        if not _valid_camera(camera):
            parser.error('Expected one camera name and identity.')
    if args.show and args.stop:
        parser.error('Choose either --show or --stop.')
    if args.show and camera is None and args.host is None:
        return 0 if send_instance_command('SHOW') else 1
    if args.stop:
        if args.host or args.workspace:
            parser.error('--stop takes no destination.')
        return 0 if send_instance_command('STOP') else 1
    if args.target == 'kvm':
        if args.workspace is not None:
            parser.error('A NanoKVM takes a MagicDNS host without a workspace.')
    elif (args.host is None) != (args.workspace is None):
        parser.error('Provide both HOST and WORKSPACE, or neither to choose a destination.')
    if args.scan and args.host is None:
        parser.error('--scan requires HOST.' if args.target == 'kvm' else '--scan requires both HOST and WORKSPACE.')
    try:
        client = _client(args.host, args.workspace, args.target) if args.host is not None else None
    except ValueError as error:
        parser.error(str(error))
    if camera is not None:
        # Do not surface an unrelated idle picker with its saved selections,
        # or replace a running instance that rejected or timed out on the request.
        request = json.dumps([client.host, client.workspace, camera])
        accepted = send_instance_command('CAMERA ' + request)
        if accepted is not None:
            return 0 if accepted else 1
        if args.show or read_live_status():
            return 1
    else:
        opened = present_instance(client)
        if opened:
            return 0
        if opened is False or args.show:
            print(INSTANCE_ERROR, file=sys.stderr)
            return 1
    if not Gtk.init_check()[0]:
        parser.exit(1, 'Mediaferry needs a local graphical session.\n')
    GLib.set_application_name(TITLE)
    if client:
        window = MediaWindow(client, MediaController(client), available=lambda: True,
                             allow_registration=True, external_server=True)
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

    def request_camera(payload):
        target = window.media_window if isinstance(window, DestinationWindow) else window
        if not target:
            return False
        try:
            host, workspace, pin = json.loads(payload)
        except (TypeError, ValueError):
            return False
        return ((host, workspace) == (target.client.host, target.client.workspace)
                and _valid_camera(pin) and target.request_camera(pin))

    def open_requested(requested):
        target = window.media_window if isinstance(window, DestinationWindow) else window
        if target is not None:
            return requested == destination(target.client)
        # Prefill only an empty launcher. Rewriting an existing suggestion
        # would turn it into a typed destination without an expiry.
        if not isinstance(requested, list) or len(requested) != 3:
            return False
        host, workspace, kind = requested
        if not all(isinstance(value, str) for value in requested) or kind not in ('linux', 'windows', 'kvm'):
            return False
        try:
            client = _client(host, workspace, kind)
        except ValueError:
            return False
        if window.host.get_text() or window.workspace.get_text():
            return (window.available() and window.target.get_active_id() == kind
                    and window.host.get_text() == client.host
                    and (kind == 'kvm' or window.workspace.get_text() == client.workspace))
        window.target.set_active_id(kind)
        window.host.set_text(client.host)
        if kind != 'kvm':
            window.workspace.set_text(client.workspace)
        return True

    server = InstanceServer(show_running, stop_running, request_camera, on_open=open_requested)
    if not server.listening:
        window.destroy()
        print(INSTANCE_ERROR, file=sys.stderr)
        return 1

    def finished(*_):
        server.close()
        Gtk.main_quit()

    window.connect('destroy', finished)
    window.show_all()
    if camera is not None:
        window.request_camera(camera)
    elif client and args.scan:
        GLib.idle_add(window.discover)
    Gtk.main()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
