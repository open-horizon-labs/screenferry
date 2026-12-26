"""Pick local PipeWire devices for one fleet workspace, independently of any display."""

from collections import Counter
import json
import os
from pathlib import Path
import tempfile

import gi

gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk, Pango

from blurcam_settings import settings_button
from fleet_client import preview_error


ROLES = {'mic': '_Microphone', 'speaker': 'S_peaker', 'camera': '_Camera'}
TITLE = 'Mediaferry'


def _runtime_dir():
    return Path(os.environ.get('XDG_RUNTIME_DIR') or tempfile.gettempdir()) / 'daylight-display'


def live_status_file():
    return _runtime_dir() / 'mediaferry-live.json'


def control_socket_path():
    return _runtime_dir() / 'mediaferry.sock'


def _write_json(path, payload):
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as temp:
            try:
                os.chmod(temp.name, 0o600)
                json.dump(payload, temp, indent=2)
                temp.write('\n')
                temp.flush()
                os.replace(temp.name, path)
            except OSError:
                Path(temp.name).unlink(missing_ok=True)
                raise
    except OSError:
        pass


def _write_live_status(phase, *, client=None, roles=(), hidden=False):
    payload = {'pid': os.getpid(), 'phase': phase, 'roles': list(roles), 'hidden': bool(hidden)}
    if client is not None and phase in ('connecting', 'live'):
        payload.update(host=client.host, workspace=client.workspace, target=client.target)
    _write_json(live_status_file(), payload)


class _MediaTray:
    """StatusNotifier tray icon shown only while Mediaferry is connecting or live."""

    def __init__(self, on_show, on_stop):
        self._on_show = on_show
        self._on_stop = on_stop
        self._item = None
        self._menu = None
        self._Indicator = None
        self._tried = False

    def _ensure(self):
        if self._item is not None or self._tried:
            return self._item is not None
        self._tried = True
        if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
            return False
        try:
            gi.require_version('AyatanaAppIndicator3', '0.1')
            from gi.repository import AyatanaAppIndicator3 as Indicator
            self._Indicator = Indicator
            item = Indicator.Indicator.new(
                'mediaferry',
                'audio-input-microphone-symbolic',
                Indicator.IndicatorCategory.APPLICATION_STATUS,
            )
            item.set_title(TITLE)
            item.set_status(Indicator.IndicatorStatus.PASSIVE)
            self._item = item
            return True
        except (ImportError, ValueError, RuntimeError):
            return False

    def update(self, phase, *, client=None, roles=()):
        if phase not in ('connecting', 'live'):
            if self._item:
                self._item.set_status(self._Indicator.IndicatorStatus.PASSIVE)
            return
        if not self._ensure():
            return
        Indicator = self._Indicator
        Indicator = self._Indicator
        if 'camera' in roles:
            icon = 'camera-web-symbolic'
        elif 'mic' in roles:
            icon = 'audio-input-microphone-symbolic'
        else:
            icon = 'audio-speakers-symbolic'
        self._item.set_icon_full(icon, TITLE)
        labels = ', '.join(ROLES[r].replace('_', '') for r in roles if r in ROLES)
        prefix = 'Live' if phase == 'live' else 'Connecting'
        dest = f' · {client.workspace}' if client else ''
        summary = f'{prefix}: {labels}{dest}' if labels else f'{prefix}{dest}'
        menu = Gtk.Menu()
        header = Gtk.MenuItem(label=summary)
        header.set_sensitive(False)
        menu.append(header)
        menu.append(Gtk.SeparatorMenuItem())
        show_item = Gtk.MenuItem(label='Show Mediaferry')
        show_item.connect('activate', lambda *_: self._on_show())
        menu.append(show_item)
        stop_item = Gtk.MenuItem(label='Stop sharing')
        stop_item.connect('activate', lambda *_: self._on_stop())
        menu.append(stop_item)
        menu.show_all()
        self._item.set_menu(menu)
        self._menu = menu
        self._item.set_status(Indicator.IndicatorStatus.ACTIVE)

    def close(self):
        if self._item:
            self._item.set_status(self._Indicator.IndicatorStatus.PASSIVE)


def _prefs_file():
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return config / 'screenferry/media-devices.json'


def _prefs_key(client, remote):
    return f'{client.target}:{client.host}:{client.workspace}:{remote}'


def _load_prefs(client, remote):
    try:
        data = json.loads(_prefs_file().read_text())
    except (FileNotFoundError, OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    entry = data.get(_prefs_key(client, remote))
    if not isinstance(entry, dict):
        return {}
    return {role: name for role, name in entry.items()
            if role in ROLES and isinstance(name, str) and name}


def _save_prefs(client, remote, selected):
    file = _prefs_file()
    try:
        existing = json.loads(file.read_text())
        if not isinstance(existing, dict):
            existing = {}
    except (FileNotFoundError, OSError, ValueError):
        existing = {}
    existing[_prefs_key(client, remote)] = {
        role: item['name'] for role, item in selected.items() if role in ROLES
    }
    _write_json(file, existing)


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
        self._active_roles = ()
        self._hidden = False
        self._tray = _MediaTray(self.present_window, self.stop_sharing)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.add(box)
        destination = Gtk.Label(xalign=0, wrap=True, width_chars=40, max_width_chars=50)
        destination.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        target = GLib.markup_escape_text(f'{client.workspace} on {client.host}')
        system = 'Windows VM' if windows else 'Linux workspace'
        destination.set_markup(f'<b>{TITLE}</b>\n{system}: {target}')
        box.add(destination)
        system = 'Windows' if windows else 'Linux'
        self.media_name = f'{system} media'
        description = (f'Send your microphone or camera to {system}, '
                       f'or play {system} audio on this computer.')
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
        directions = {'mic': f'Audio _input to {system}', 'speaker': f'Audio _output from {system}',
                      'camera': f'_Camera to {system}'}
        self.choices = {}
        for row, role in enumerate(ROLES, 1):
            choice = Gtk.ComboBoxText()
            choice.get_cells()[0].set_property('ellipsize', Pango.EllipsizeMode.MIDDLE)
            choice.get_cells()[0].set_property('max-width-chars', 32)
            choice.connect('changed', self.choose)
            self.choices[role] = choice
            field(row, directions[role], choice)
            grid.attach(choice, 1, row, 2, 1)

        self.blurcam = None
        if allow_registration:
            self.blurcam = Gtk.Button.new_with_mnemonic('Register local _BlurCam')
            self.blurcam.set_tooltip_text('List BlurCam first on pipewire-0. You still choose whether to share it.')
            self.blurcam.connect('clicked', self.register)
            grid.attach(self.blurcam, 0, 4, 2, 1)
        self.blur_settings = settings_button()
        grid.attach(self.blur_settings, 2, 4, 1, 1)

        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=50)
        self.status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.add(self.status)
        actions = Gtk.Box(spacing=8)
        self.action = Gtk.Button.new_with_mnemonic('_Start sharing')
        self.action.connect('clicked', self.toggle)
        actions.pack_start(self.action, True, True, 0)
        self.hide_button = Gtk.Button.new_with_mnemonic('_Hide')
        self.hide_button.set_tooltip_text('Keep sharing in the background. Reopen from the bar, tray, or Mediaferry.')
        self.hide_button.set_no_show_all(True)
        self.hide_button.set_visible(False)
        self.hide_button.connect('clicked', self.hide_live)
        actions.pack_start(self.hide_button, False, False, 0)
        box.add(actions)
        self.scan.connect('clicked', self.discover)
        self.remote.connect('activate', self.discover)
        self.remote.connect('changed', self.reset)
        self.connect('delete-event', self._on_delete)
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

    def populate(self, devices, *, saved=None):
        # Rebuilding the menus emits changed signals. No selection is valid until populated.
        self.devices = None
        self.action.set_sensitive(False)
        saved = saved or {}
        for role, choice in self.choices.items():
            items = devices.get(role, ()) if devices is not None else ()
            choice.remove_all()
            if devices is not None and role not in devices:
                choice.append_text('Off — unavailable on this workspace')
            else:
                choice.append_text('Off' if devices is None or items else 'Off — none found')
            labels = Counter(item['label'] for item in items)
            active = 0
            wanted = saved.get(role)
            for index, item in enumerate(items, 1):
                label = item['label']
                if labels[label] > 1 or label == 'Off':
                    label = f"{label} — {item['name']}"
                choice.append_text(label)
                if wanted and item['name'] == wanted:
                    active = index
            choice.set_active(active)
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
        self.status.set_text(f'Checking {self.media_name} and local devices…')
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
                self.status.set_text(preview_error(self.media_name, devices))
                return
            if devices is None:
                self.status.set_text('Could not scan PipeWire. Check the local graph and scan again.')
                return
            self.populate(devices, saved=_load_prefs(self.client, remote))
            if not devices:
                self.status.set_text(f'{self.media_name} is unavailable. Check the workspace and scan again.')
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

    def _sync_live(self):
        live = self.phase in ('connecting', 'live')
        self.hide_button.set_visible(live)
        roles = self._active_roles if live else ()
        _write_live_status(self.phase if live else 'idle', client=self.client if live else None,
                           roles=roles, hidden=self._hidden if live else False)
        self._tray.update(self.phase if live else 'idle', client=self.client if live else None, roles=roles)

    def hide_live(self, *_):
        if self.phase not in ('connecting', 'live'):
            return
        self._hidden = True
        self.hide()
        self._sync_live()

    def present_window(self, *_):
        self._hidden = False
        self.show_all()
        self._sync_live()
        self.present()

    def stop_sharing(self, *_):
        if self.phase in ('connecting', 'live'):
            self.toggle()

    def _on_delete(self, *_):
        if self.phase in ('connecting', 'live'):
            self.hide_live()
            return True
        return False

    def toggle(self, *_):
        if not self.action.get_sensitive():
            return
        if self.phase in ('connecting', 'live'):
            self.phase = 'stopping'
            self.action.set_sensitive(False)
            self.hide_button.set_visible(False)
            self.status.set_text('Stopping sharing…')
            self.controller.stop()
            return

        if not self.available():
            return
        selected = self.selected()
        remote = self.remote.get_text().strip()
        self.phase = 'connecting'
        self._active_roles = tuple(selected)
        self.scan_controls(False)
        for choice in self.choices.values():
            choice.set_sensitive(False)
        self.status.set_text('Connecting selected devices…')
        self.action.set_label('_Stop sharing')
        style = self.action.get_style_context()
        style.remove_class('suggested-action')
        style.add_class('destructive-action')
        self._sync_live()

        def ready():
            if self.phase != 'connecting':
                return
            self.phase = 'live'
            _save_prefs(self.client, remote, selected)
            roles = ', '.join(ROLES[role].replace('_', '') for role in selected)
            self.set_title(f'Live: {roles} — {TITLE}')
            self.status.set_markup(f'<b>Live: {roles}</b>')
            self._sync_live()

        self.controller.start(remote, selected, ready, self.ended)

    def ended(self, reason=None):
        was_stopping = self.phase == 'stopping'
        was_hidden = self._hidden
        message = {'connecting': 'Could not connect', 'live': 'Connection lost',
                   'stopping': 'Sharing stopped'}[self.phase]
        if reason and not was_stopping:
            message += f': {reason}'
        else:
            message += '. Scan again to choose devices.'
        self.phase = 'idle'
        self._active_roles = ()
        self._hidden = False
        self.set_title(TITLE)
        self.action.set_label('_Start sharing')
        self.action.get_style_context().remove_class('destructive-action')
        self._sync_live()
        self.reset()
        self.status.set_text(message)
        if self.on_end:
            self.on_end()
        if was_hidden:
            if was_stopping:
                self.destroy()
            elif not self.in_destruction():
                self.present_window()

    def shutdown(self, *_):
        self._active_roles = ()
        self._hidden = False
        _write_live_status('idle')
        self._tray.close()
        self.controller.close()
