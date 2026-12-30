"""Pick local PipeWire devices for a workspace or physical computer without a display session."""

from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import socket
import struct
import tempfile

import gi

gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk, Pango

from blurcam_settings import settings_button
from fleet_call_panel import CallPanel
from fleet_client import preview_error
from kvm_media import Unavailable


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


def _write_live_status(phase, *, client=None, roles=(), devices=None, hidden=False):
    if phase not in ('connecting', 'live'):
        existing = read_live_status()
        if existing and existing['pid'] != os.getpid():
            return
    payload = {'pid': os.getpid(), 'phase': phase, 'roles': list(roles), 'hidden': bool(hidden)}
    if client is not None and phase in ('connecting', 'live'):
        payload.update(host=client.host, workspace=client.workspace, target=client.target)
    if phase in ('connecting', 'live') and devices:
        payload['devices'] = {role: str(devices[role]) for role in roles if devices.get(role)}
    _write_json(live_status_file(), payload)


def read_live_status():
    """Return active live Mediaferry status dict if its PID is alive, else None."""
    try:
        data = json.loads(live_status_file().read_text())
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('phase') not in ('connecting', 'live'):
        return None
    pid = data.get('pid')
    if type(pid) is not int or not 0 < pid < 2**31:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    if not isinstance(data.get('roles'), list):
        return None
    roles = [r for r in data['roles'] if isinstance(r, str) and r in ROLES]
    if not roles:
        return None
    raw_devices = data.get('devices')
    devices = ({r: str(raw_devices[r]) for r in roles if raw_devices.get(r)}
               if isinstance(raw_devices, dict) else {})
    return {
        'pid': pid,
        'phase': data['phase'],
        'roles': roles,
        'devices': devices,
        'workspace': str(data.get('workspace') or ''),
        'host': str(data.get('host') or ''),
        'target': str(data.get('target') or ''),
        'hidden': bool(data.get('hidden')),
    }


def send_instance_command(command, *, owner_pid=None):
    """Return None for no listener, False on refusal/timeout, True on acknowledgement."""
    path = control_socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            try:
                sock.connect(str(path))
            except (FileNotFoundError, ConnectionRefusedError):
                return None
            if owner_pid is not None:
                peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
                if struct.unpack('3i', peer)[0] != owner_pid:
                    return False
            sock.sendall((command + '\n').encode('ascii'))
            return sock.recv(16).strip() == b'OK'
    except OSError:
        return False


def destination(client):
    return [client.host, client.workspace, client.target]


def present_instance(client=None):
    """Reopen only the requested picker. An absent status file need not mean idle."""
    status = read_live_status()
    if status:
        if client and destination(client) != [status['host'], status['workspace'], status['target']]:
            return False
        # Existing versions also support SHOW. Don't believe a stale status
        # record if the socket now belongs to a different process.
        return bool(send_instance_command('SHOW', owner_pid=status['pid']))
    command = 'OPEN ' + json.dumps(destination(client)) if client else 'SHOW'
    return send_instance_command(command)


INSTANCE_ERROR = ('Could not open the requested devices. Check the destination in the existing '
                  'Mediaferry window or reopen it from the tray. No devices were changed.')


class InstanceServer:
    """Show or stop a window; standalone pickers also accept camera requests while idle."""

    def __init__(self, on_show, on_stop, on_camera=None, *, on_open=None):
        self._on_show = on_show
        self._on_stop = on_stop
        self._on_camera = on_camera
        self._on_open = on_open
        self._path = control_socket_path()
        self._sock = None
        self._watch = None
        self._identity = None
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Serialize stale cleanup through listen(): a concurrent bind
            # before listen also looks like a refused connection.
            directory = os.open(self._path.parent, os.O_DIRECTORY)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if self._path.is_socket():
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.settimeout(0.2)
                        try:
                            probe.connect(str(self._path))
                        except ConnectionRefusedError:
                            self._path.unlink()
                        else:
                            return
                self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self._sock.bind(str(self._path))
                self._identity = self._path.stat()
                os.chmod(self._path, 0o600)
                self._sock.listen(4)
            finally:
                os.close(directory)
            self._sock.setblocking(False)
            self._watch = GLib.io_add_watch(self._sock.fileno(), GLib.IO_IN, self._accept)
        except OSError:
            self.close()

    @property
    def listening(self):
        try:
            return self._sock is not None and os.path.samestat(self._identity, self._path.stat())
        except OSError:
            return False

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
                    with conn.makefile('rb') as stream:
                        line = stream.readline(4096)
                    if not line.endswith(b'\n'):
                        continue
                    cmd = line[:-1].decode('ascii')
                except (OSError, UnicodeError):
                    continue
                try:
                    if cmd == 'SHOW':
                        GLib.idle_add(self._on_show)
                        conn.sendall(b'OK\n')
                    elif cmd == 'STOP':
                        GLib.idle_add(self._on_stop)
                        conn.sendall(b'OK\n')
                    elif cmd.startswith('OPEN ') and self._on_open:
                        try:
                            requested = json.loads(cmd[5:])
                        except ValueError:
                            continue
                        if self._on_open(requested):
                            GLib.idle_add(self._on_show)
                            conn.sendall(b'OK\n')
                    elif cmd.startswith('CAMERA ') and self._on_camera:
                        # Run on the GTK thread and acknowledge only an accepted scan.
                        if self._on_camera(cmd[7:]):
                            GLib.idle_add(self._on_show)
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
        if self._identity is not None:
            try:
                if os.path.samestat(self._identity, self._path.stat()):
                    self._path.unlink()
            except OSError:
                pass
            self._identity = None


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
    prefs = {role: name for role, name in entry.items()
             if role in ROLES and isinstance(name, str) and name}
    if entry.get('voice_boost') is True:
        prefs['voice_boost'] = True
    return prefs


def _preference(role, item):
    # Camera names can refer to several sensors or be renumbered on reconnect.
    # Prefer the hardware sensor key when PipeWire provides one; '@' cannot
    # occur in a node name, so old name-only saves stay Off.
    if role == 'camera':
        stable = item.get('stable_id')
        if isinstance(stable, str) and stable:
            return f'sensor@{stable}'
        return f"{item['name']}@{item['identity']}"
    return item['name']


def _save_prefs(client, remote, selected, *, voice_boost=False):
    file = _prefs_file()
    try:
        existing = json.loads(file.read_text())
        if not isinstance(existing, dict):
            existing = {}
    except (FileNotFoundError, OSError, ValueError):
        existing = {}
    entry = {role: _preference(role, item) for role, item in selected.items() if role in ROLES}
    if voice_boost and 'speaker' in entry:
        entry['voice_boost'] = True
    existing[_prefs_key(client, remote)] = entry
    _write_json(file, existing)


class MediaWindow(Gtk.Window):
    def __init__(self, client, controller, *, available, on_end=None, allow_registration=False,
                 external_server=False):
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
        self._requested_camera = None
        self._active_roles = ()
        self._active_devices = {}
        self._active_remote = None
        self._active_selected = {}
        self._hidden = False
        self._server = None
        # Receive owns its picker even while idle. A second launcher must
        # never replace the control socket as the first share goes live.
        if not external_server:
            self._server = InstanceServer(self.present_window, self.stop_sharing,
                                          on_open=lambda requested: requested == destination(self.client))

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.add(box)
        destination = Gtk.Label(xalign=0, wrap=True, width_chars=40, max_width_chars=50)
        destination.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        target = GLib.markup_escape_text(client.host if client.target == 'kvm'
                                         else f'{client.workspace} on {client.host}')
        system = 'Physical computer' if client.target == 'kvm' else 'Windows VM' if windows else 'Linux workspace'
        destination.set_markup(f'<b>{TITLE}</b>\n{system}: {target}')
        box.add(destination)
        system = 'NanoKVM' if client.target == 'kvm' else 'Windows' if windows else 'Linux'
        self.media_name = f'{system} media'
        description = (f'Send your microphone or camera to {system}, '
                       f'or play {system} audio on this computer.')
        if client.target == 'kvm':
            description = ('Choose the USB devices on the attached computer. On a Mac, look for UVC Camera, '
                           'Capture Inactive (microphone) and Playback Inactive (speakers).')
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

        self._boost_enabled = False
        self._boost_pending = None
        self._boost_requested = False
        self.voice_boost = Gtk.CheckButton.new_with_mnemonic('_Voice Boost')
        self._boost_handler = self.voice_boost.connect('toggled', self._toggle_voice_boost)
        self.voice_boost.set_tooltip_text(
            'Make quiet voices from the call louder on this computer. Your microphone is unchanged.')
        grid.attach(self.voice_boost, 0, 4, 3, 1)
        self.voice_boost_help = Gtk.Label(xalign=0, wrap=True, max_width_chars=50)
        grid.attach(self.voice_boost_help, 0, 5, 3, 1)

        self.blurcam = None
        if allow_registration:
            self.blurcam = Gtk.Button.new_with_mnemonic('Register local _BlurCam')
            self.blurcam.set_tooltip_text('List BlurCam first on pipewire-0. You still choose whether to share it.')
            self.blurcam.connect('clicked', self.register)
            grid.attach(self.blurcam, 0, 6, 2, 1)
        self.blur_settings = settings_button()
        grid.attach(self.blur_settings, 2, 6, 1, 1)

        self.call_panel = None if client.target == 'kvm' else CallPanel(self, self.controller)
        if self.call_panel is not None:
            box.add(self.call_panel)
            self.call_panel.sharing(())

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

    def owns_controls(self):
        return self._server is None or self._server.listening

    def _set_phase(self, phase):
        self.phase = phase
        if self.call_panel is not None:
            self.call_panel.sharing(self._active_roles if phase == 'live' else ())

    def focus_role(self, role):
        if role == 'speaker' and self.phase == 'live' and self.voice_boost.get_sensitive():
            self.voice_boost.grab_focus()
        elif self.phase != 'idle':
            self.action.grab_focus()
        elif self.choices[role].get_sensitive():
            self.choices[role].grab_focus()
        else:
            self.scan.grab_focus()

    def populate(self, devices, *, saved=None):
        # Rebuilding the menus emits changed signals. No selection is valid until populated.
        self.devices = None
        self._boost_requested = False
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
            prefs = Counter(_preference(role, item) for item in items)
            active = 0
            wanted = saved.get(role)
            for index, item in enumerate(items, 1):
                label = item['label']
                if labels[label] > 1 or label == 'Off':
                    detail = item['identity'] if role == 'camera' else item['name']
                    label = f'{label} — {detail}'
                choice.append_text(label)
                if wanted and prefs[wanted] == 1 and _preference(role, item) == wanted:
                    active = index
            choice.set_active(active)
            choice.set_tooltip_text(None)
            choice.set_sensitive(bool(items))
        self.devices = devices
        self._boost_requested = bool(saved.get('voice_boost')) and self._can_boost()
        self._update_voice_boost()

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
        self.status.set_text('Scan to check USB and local devices. Nothing is shared until you start.'
                             if self.client.target == 'kvm' else
                             'Scan to check the workspace and local devices. Nothing is shared until you start.')

    def register(self, *_):
        if not self.blurcam.get_sensitive() or not self.available():
            return
        self._set_phase('scanning')
        self.populate(None)
        self.scan_controls(False)
        self.status.set_text('Checking local BlurCam…')

        def done(result):
            if not self.available():
                return
            self._set_phase('idle')
            self.reset()
            registered, message = result
            self.status.set_text('BlurCam registered. Scan devices to select it.' if registered else message)

        self.controller.register_blurcam(done)

    def request_camera(self, camera):
        """Preselect one exact local camera, never start or alter a share."""
        if (self.client.target != 'windows' or self.phase != 'idle' or not self.available()
                or self.remote.get_text().strip() != 'pipewire-0'):
            return False
        self._requested_camera = camera
        self.discover()
        return True

    def discover(self, *_):
        if not self.scan.get_sensitive() or not self.available():
            return
        self._set_phase('scanning')
        self.populate(None)
        self.scan_controls(False)
        self.status.set_text(f'Checking {self.media_name} and local devices…')
        remote = self.remote.get_text().strip()

        def done(devices):
            if not self.available():
                return
            self._set_phase('idle')
            if self.remote.get_text().strip() != remote:
                self.reset()
                return
            self.scan_controls(True)
            if isinstance(devices, Exception):
                self.populate(None)
                self.status.set_text(str(devices) if isinstance(devices, Unavailable)
                                     else preview_error(self.media_name, devices))
                return
            if devices is None:
                self.status.set_text('Could not scan PipeWire. Check the local graph and scan again.')
                return
            if self._requested_camera is not None:
                # Keep this picker camera-only by default even on retries. Never
                # restore saved devices when a requested sensor is unavailable.
                pin = self._requested_camera
                matches = [item for item in devices.get('camera', ())
                           if (item['name'], item['identity']) == (pin['name'], pin['identity'])]
                if remote != 'pipewire-0' or len(matches) != 1:
                    self.status.set_text('The requested camera is busy or unavailable. '
                                         'Refresh Fleet VDI and choose a camera again.')
                    return
                saved = {'camera': _preference('camera', pin)}
            else:
                saved = _load_prefs(self.client, remote)
            self.populate(devices, saved=saved)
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

    def choose(self, choice=None):
        if self.phase != 'idle' or self.devices is None:
            return
        selected = self.selected()
        if choice is self.choices['speaker']:
            self._boost_requested = False
        self._update_voice_boost()
        for role, choice in self.choices.items():
            choice.set_tooltip_text(selected[role]['name'] if role in selected else None)
        self.action.set_sensitive(bool(selected))
        if self.blurcam:
            self.blurcam.set_sensitive(not selected and self.remote.get_text().strip() == 'pipewire-0')
        self.action.get_style_context().add_class('suggested-action')
        if self._requested_camera is not None and 'camera' in selected:
            self.status.set_text(f"Camera to Windows: {selected['camera']['label']}. "
                                 'Review your devices, then press Start sharing.')
        else:
            self.status.set_text('Sharing continues when you switch windows.'
                                 if selected else 'Choose at least one device. All others stay off.')

    def _sync_live(self):
        live = self.phase in ('connecting', 'live')
        self.hide_button.set_visible(live)
        roles = self._active_roles if live else ()
        devices = self._active_devices if live else {}
        _write_live_status(self.phase if live else 'idle', client=self.client if live else None,
                           roles=roles, devices=devices, hidden=self._hidden if live else False)

    def hide_live(self, *_):
        if self.phase not in ('connecting', 'live'):
            return
        self._hidden = True
        self.hide()
        self._sync_live()

    def present_window(self, *_):
        self._hidden = False
        self.show_all()
        if self.phase in ('connecting', 'live'):
            self._sync_live()
        self.present()
        if self.phase == 'live' and self.voice_boost.get_sensitive():
            self.voice_boost.grab_focus()

    def _can_boost(self):
        if self.client.target == 'kvm':
            return False
        if self.phase == 'idle':
            return self.devices is not None and self.choices['speaker'].get_active() > 0
        return self.phase == 'live' and 'speaker' in self._active_roles

    def _update_voice_boost(self, message=None):
        available = self._can_boost()
        self.voice_boost.handler_block(self._boost_handler)
        self.voice_boost.set_active(self._boost_requested or self._boost_enabled)
        self.voice_boost.handler_unblock(self._boost_handler)
        self.voice_boost.set_sensitive(available and self._boost_pending is None)
        if message is None:
            if self.client.target == 'kvm':
                message = 'Voice Boost is not available for physical computers.'
            elif self.phase == 'connecting' and 'speaker' in self._active_roles:
                message = ('Waiting for your speaker to connect before enabling Voice Boost.' if self._boost_requested
                           else 'You can change Voice Boost when your speaker connects.')
            elif self.phase == 'stopping':
                message = 'Sharing is stopping.'
            elif available:
                message = self.voice_boost.get_tooltip_text()
            elif self.phase in ('connecting', 'live'):
                message = 'No speaker is shared. Stop sharing and select an audio output to use Voice Boost.'
            elif self.devices is not None and not self.devices.get('speaker'):
                message = ('No speaker available here. If it’s already shared, open the Mediaferry '
                           'window that started sharing.')
            else:
                message = 'Select a speaker under Audio output to use Voice Boost.'
        self.voice_boost_help.set_text(message)

    def _toggle_voice_boost(self, button):
        if not self._can_boost() or self._boost_pending is not None:
            return
        if self.phase == 'idle':
            self._boost_requested = button.get_active()
            return
        self._apply_voice_boost(button.get_active())

    def _apply_voice_boost(self, enabled):
        def done(ok):
            if self._boost_pending is not done:
                return
            self._boost_pending = None
            if ok:
                self._boost_enabled = enabled
                if self._active_remote:
                    _save_prefs(self.client, self._active_remote, self._active_selected, voice_boost=enabled)
            state = 'on' if self._boost_enabled else 'off'
            self._update_voice_boost(None if ok else
                                     f'Could not turn Voice Boost {"on" if enabled else "off"}. '
                                     f'Voice Boost is still {state}. Sharing continues.')

        self._boost_pending = done
        self._update_voice_boost('Turning Voice Boost on…' if enabled else 'Turning Voice Boost off…')
        self.controller.set_voice_boost(enabled, done)

    def _reset_voice_boost(self):
        self._boost_requested = False
        self._boost_pending = None
        self._boost_enabled = False
        self._update_voice_boost()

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
            self._set_phase('stopping')
            self._reset_voice_boost()
            self.action.set_sensitive(False)
            self.hide_button.set_visible(False)
            self.status.set_text('Stopping sharing…')
            self.controller.stop()
            return

        if not self.available():
            return
        if not self.owns_controls():
            self.status.set_text(INSTANCE_ERROR)
            return
        selected = self.selected()
        remote = self.remote.get_text().strip()
        self._active_roles = tuple(selected)
        self._active_remote = remote
        self._active_selected = dict(selected)
        self._set_phase('connecting')
        self._update_voice_boost()
        self._active_devices = {
            role: (self.choices[role].get_active_text() or item.get('label', ''))
            for role, item in selected.items()
            if self.choices[role].get_active_text() or item.get('label')
        }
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
            self._set_phase('live')
            self._requested_camera = None
            requested = self._boost_requested
            self._boost_requested = False
            if requested and self._can_boost():
                self._apply_voice_boost(True)
            else:
                self._update_voice_boost()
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
        self._requested_camera = None
        self._active_roles = ()
        self._active_devices = {}
        self._active_remote = None
        self._active_selected = {}
        self._hidden = False
        self._set_phase('idle')
        self._reset_voice_boost()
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
        if self.phase in ('connecting', 'live', 'stopping'):
            _write_live_status('idle')
        self._boost_pending = None
        self._active_roles = ()
        self._active_devices = {}
        self._active_remote = None
        self._active_selected = {}
        self._hidden = False
        self._set_phase('closed')
        if self.call_panel is not None:
            self.call_panel.close()
        if self._server is not None:
            self._server.close()
            self._server = None
        self.controller.close()
