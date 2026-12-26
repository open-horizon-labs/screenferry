"""Pick local PipeWire devices for one fleet workspace, independently of any display."""

from collections import Counter

import gi

gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk, Pango

from fleet_client import preview_error


ROLES = {'mic': '_Microphone', 'speaker': 'S_peaker', 'camera': '_Camera'}
TITLE = 'Mediaferry'


class MediaWindow(Gtk.Window):
    def __init__(self, client, controller, *, available, on_end=None, allow_registration=False):
        # Keep the independent stop window above a floating, fixed-size launcher
        # without making it transient (the launcher hides when video connects).
        super().__init__(title=TITLE, border_width=18, default_width=460, resizable=False)
        self.controller = controller
        self.available = available
        self.on_end = on_end
        self.client = client
        windows = client.target == 'windows'
        self.phase = 'idle'
        self.devices = None

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.add(box)
        destination = Gtk.Label(xalign=0, wrap=True, width_chars=40, max_width_chars=50)
        destination.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        target = GLib.markup_escape_text(f'{client.workspace} on {client.host}')
        system = 'Windows VM' if windows else 'Linux workspace'
        destination.set_markup(f'<b>{TITLE}</b>\n{system}: {target}')
        box.add(destination)
        description = ('Send your microphone to Windows or play Windows audio on this computer.'
                       if windows else 'Send your microphone or camera to the workspace, '
                       'or play its sound on this computer.')
        box.add(Gtk.Label(label=description, xalign=0, wrap=True, max_width_chars=50))

        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        box.add(grid)

        def field(row, text, control):
            label = Gtk.Label(label=text, xalign=0, use_underline=True)
            label.set_mnemonic_widget(control)
            grid.attach(label, 0, row, 1, 1)

        self.remote = Gtk.Entry(text='pipewire-0', hexpand=True)
        field(0, 'PipeWire _graph', self.remote)
        self.scan = Gtk.Button.new_with_mnemonic('Sca_n devices')
        grid.attach(self.remote, 1, 0, 1, 1)
        grid.attach(self.scan, 2, 0, 1, 1)
        system = 'Windows' if windows else 'Linux'
        directions = {'mic': f'Audio _input to {system}', 'speaker': f'Audio _output from {system}',
                      'camera': '_Camera to Linux'}
        self.choices = {}
        for row, role in enumerate(ROLES, 1):
            if windows and role == 'camera':
                continue
            choice = Gtk.ComboBoxText()
            choice.get_cells()[0].set_property('ellipsize', Pango.EllipsizeMode.MIDDLE)
            choice.get_cells()[0].set_property('max-width-chars', 32)
            choice.connect('changed', self.choose)
            self.choices[role] = choice
            field(row, directions[role], choice)
            grid.attach(choice, 1, row, 2, 1)

        self.blurcam = None
        if allow_registration and not windows:
            self.blurcam = Gtk.Button.new_with_mnemonic('Register local _BlurCam')
            self.blurcam.set_tooltip_text('List BlurCam first on pipewire-0. You still choose whether to share it.')
            self.blurcam.connect('clicked', self.register)
            grid.attach(self.blurcam, 1, 4, 2, 1)

        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=50)
        self.status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.add(self.status)
        self.action = Gtk.Button.new_with_mnemonic('_Start sharing')
        self.action.connect('clicked', self.toggle)
        box.add(self.action)
        self.scan.connect('clicked', self.discover)
        self.remote.connect('activate', self.discover)
        self.remote.connect('changed', self.reset)
        self.connect('destroy', self.shutdown)
        self.reset()
        self.scan.grab_focus()

    def focus_role(self, role):
        if self.phase != 'idle':
            self.action.grab_focus()
        elif self.choices[role].get_sensitive():
            self.choices[role].grab_focus()
        else:
            self.scan.grab_focus()

    def populate(self, devices):
        # Rebuilding the menus emits changed signals. No selection is valid until all are Off.
        self.devices = None
        self.action.set_sensitive(False)
        for role, choice in self.choices.items():
            items = devices.get(role, ()) if devices is not None else ()
            choice.remove_all()
            if devices is not None and role not in devices:
                choice.append_text('Off — unavailable on this workspace')
            else:
                choice.append_text('Off' if devices is None or items else 'Off — none found')
            labels = Counter(item['label'] for item in items)
            for item in items:
                label = item['label']
                if labels[label] > 1 or label == 'Off':
                    label = f"{label} — {item['name']}"
                choice.append_text(label)
            choice.set_active(0)
            choice.set_tooltip_text(None)
            choice.set_sensitive(bool(items))
        self.devices = devices

    def scan_controls(self, enabled):
        remote = self.remote.get_text().strip()
        self.remote.set_sensitive(enabled)
        self.scan.set_sensitive(enabled and bool(remote))
        if self.blurcam:
            self.blurcam.set_sensitive(enabled and remote == 'pipewire-0')

    def reset(self, *_):
        if self.phase != 'idle':
            return
        self.populate(None)
        self.scan_controls(True)
        self.status.set_text('Scan to check the workspace and local devices. Nothing is shared until you start.')

    def register(self, *_):
        if not self.blurcam.get_sensitive() or not self.available():
            return
        self.phase = 'scanning'
        self.populate(None)
        self.scan_controls(False)
        self.status.set_text('Checking local BlurCam…')

        def done(result):
            if not self.available():
                return
            self.phase = 'idle'
            self.reset()
            registered, message = result
            self.status.set_text('BlurCam registered. Scan devices to select it.' if registered else message)

        self.controller.register_blurcam(done)

    def discover(self, *_):
        if not self.scan.get_sensitive() or not self.available():
            return
        self.phase = 'scanning'
        self.populate(None)
        self.scan_controls(False)
        self.status.set_text('Checking Windows audio and local devices…' if self.client.target == 'windows'
                             else 'Checking Linux media and local devices…')
        remote = self.remote.get_text().strip()

        def done(devices):
            if not self.available():
                return
            self.phase = 'idle'
            if self.remote.get_text().strip() != remote:
                self.reset()
                return
            self.scan_controls(True)
            if isinstance(devices, Exception):
                self.populate(None)
                name = 'Windows audio' if self.client.target == 'windows' else 'Linux media'
                self.status.set_text(preview_error(name, devices))
                return
            if devices is None:
                self.status.set_text('Could not scan PipeWire. Check the local graph and scan again.')
                return
            self.populate(devices)
            if not devices:
                media = 'Windows audio' if self.client.target == 'windows' else 'Linux media'
                self.status.set_text(f'{media} is unavailable. Check the workspace and scan again.')
            elif any(devices.values()):
                self.choose()
            else:
                self.status.set_text('No devices found. Connect a device or change the graph and scan again.')

        self.controller.scan(remote, done)

    def selected(self):
        return {role: self.devices[role][choice.get_active() - 1]
                for role, choice in self.choices.items() if choice.get_active() > 0}

    def choose(self, *_):
        if self.phase != 'idle' or self.devices is None:
            return
        selected = self.selected()
        for role, choice in self.choices.items():
            choice.set_tooltip_text(selected[role]['name'] if role in selected else None)
        self.action.set_sensitive(bool(selected))
        if self.blurcam:
            self.blurcam.set_sensitive(not selected and self.remote.get_text().strip() == 'pipewire-0')
        self.action.get_style_context().add_class('suggested-action')
        self.status.set_text('Sharing continues when you switch windows.'
                             if selected else 'Choose at least one device. All others stay off.')

    def toggle(self, *_):
        if not self.action.get_sensitive():
            return
        if self.phase in ('connecting', 'live'):
            self.phase = 'stopping'
            self.action.set_sensitive(False)
            self.status.set_text('Stopping sharing…')
            self.controller.stop()
            return

        if not self.available():
            return
        selected = self.selected()
        self.phase = 'connecting'
        self.scan_controls(False)
        for choice in self.choices.values():
            choice.set_sensitive(False)
        self.status.set_text('Connecting selected devices…')
        self.action.set_label('_Stop sharing')
        style = self.action.get_style_context()
        style.remove_class('suggested-action')
        style.add_class('destructive-action')

        def ready():
            if self.phase != 'connecting':
                return
            self.phase = 'live'
            roles = ', '.join(ROLES[role].replace('_', '') for role in selected)
            self.set_title(f'Live: {roles} — {TITLE}')
            self.status.set_markup(f'<b>Live: {roles}</b>')

        self.controller.start(self.remote.get_text().strip(), selected, ready, self.ended)

    def ended(self):
        message = {'connecting': 'Could not connect.', 'live': 'Connection lost.',
                   'stopping': 'Sharing stopped.'}[self.phase]
        self.phase = 'idle'
        self.set_title(TITLE)
        self.action.set_label('_Start sharing')
        self.action.get_style_context().remove_class('destructive-action')
        self.reset()
        self.status.set_text(f'{message} Scan again to choose devices.')
        if self.on_end:
            self.on_end()

    def shutdown(self, *_):
        self.controller.close()
