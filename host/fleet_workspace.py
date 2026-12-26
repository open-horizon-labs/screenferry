"""Display-only attachment to a provisioner's pinned, persistent Linux desktop.

The local provisioner, not the receiver, supplies the headless process identity.
One Workspace per pin in the host controller. Authorization and transport-to-device
binding precede attach; a running sender is not proof of receiver readiness.
"""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
from threading import Lock

from devices import fleet_output
from fleet_roles import INPUT


class WorkspaceError(RuntimeError):
    pass


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value)


def _session_id(value):
    return (isinstance(value, str) and value not in ('self', 'auto')
            and re.fullmatch(r'[a-zA-Z0-9_]+', value))


@dataclass(frozen=True)
class HeadlessSession:
    workspace_id: str
    seat_id: str
    session_id: str
    signature: str
    pid: int
    start_ticks: int  # /proc/PID/stat field 22, from the trusted launch record

    def __post_init__(self):
        if (not _identifier(self.workspace_id) or self.seat_id != 'seatless'
                or not _session_id(self.session_id)
                or not isinstance(self.signature, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', self.signature)
                or type(self.pid) is not int or self.pid <= 1
                or type(self.start_ticks) is not int or self.start_ticks <= 0):
            raise WorkspaceError('Require an explicit seatless Hyprland launch record')


def _session_scope(session_id, uid):
    if not _session_id(session_id):
        raise WorkspaceError('Require an explicit login session')
    expected = {'Id': session_id, 'User': str(uid), 'Seat': '', 'VTNr': '0',
                'TTY': '', 'LockedHint': 'no', 'Active': 'yes'}
    result = subprocess.check_output(
        ['loginctl', 'show-session', session_id, '--all', '--no-pager',
         *('--property=' + key for key in (*expected, 'Scope'))], text=True, timeout=3)
    rows = result.splitlines()
    fields = dict(row.split('=', 1) for row in rows)
    scope = fields.pop('Scope', '')
    if (fields != expected or len(rows) != len(expected) + 1
            or scope != f'session-{session_id}.scope'):
        raise WorkspaceError('Not an active, unlocked, seatless login session')
    return scope


def _start_ticks(proc, pid):
    # comm may contain spaces and closing parentheses.
    record = (proc / 'stat').read_bytes()
    fields = record.rsplit(b')', 1)[-1].split()
    if (not record.startswith(f'{pid} ('.encode()) or len(fields) < 20
            or fields[0] in (b'Z', b'X') or not re.fullmatch(rb'[1-9][0-9]*', fields[19])
            or (proc / 'exe').readlink().name != 'Hyprland'):
        raise WorkspaceError('Provisioned compositor changed')
    return int(fields[19])


def _check_scope(proc, scope):
    groups = [line[3:].split('/') for line in (proc / 'cgroup').read_text().splitlines()
              if line.startswith('0::')]
    if len(groups) != 1 or scope not in groups[0]:
        raise WorkspaceError('Process is outside the selected login scope')


def _check_process(proc, pin, scope):
    if _start_ticks(proc, pin.pid) != pin.start_ticks:
        raise WorkspaceError('Provisioned compositor changed')
    _check_scope(proc, scope)
    # Reject direct input and primary DRM access, even with no monitor lit.
    # GPU render nodes (minor >= 128) do not own physical connectors.
    for fd in (proc / 'fd').iterdir():
        try:
            info = fd.stat()
        except FileNotFoundError:
            # Wayland clients close FDs while /proc is enumerated. The peer
            # checks below still require a live compositor.
            continue
        if stat.S_ISCHR(info.st_mode):
            major, minor = os.major(info.st_rdev), os.minor(info.st_rdev)
            if major == 13 or (major == 226 and minor < 128):
                raise WorkspaceError('Compositor has physical seat devices')


def _check_outputs(client):
    # Query the verified socket itself, not hyprctl's ambient instance.
    client.sendall(b'j/monitors all')
    with client.makefile('rb') as reply:
        monitors = json.load(reply)
    if not isinstance(monitors, list):
        raise WorkspaceError('Cannot verify the compositor outputs')
    names = set()
    parents = set()
    for monitor in monitors:
        if not isinstance(monitor, dict):
            raise WorkspaceError('Cannot verify the compositor outputs')
        name = monitor.get('name')
        if 'hardwareDetails' in monitor:
            hardware = monitor['hardwareDetails']
            if not isinstance(hardware, dict) or hardware.get('backend') != 'headless':
                raise WorkspaceError('Refusing a non-headless output backend')
        if (not isinstance(name, str) or name in names or monitor.get('mirrorOf') not in (None, '', 'none')
                or monitor.get('locked') or monitor.get('private')):
            raise WorkspaceError('Refusing a physical, unknown, mirrored or locked display')
        names.add(name)
        app = re.fullmatch(r'SCREENFERRY-APP-([0-9a-f]{8})-([1-9][0-9]{0,4})', name)
        if app and int(app[2]) <= 65535 and not monitor.get('disabled'):
            parents.add(app[1])
        elif not re.fullmatch(r'FALLBACK|HEADLESS-[0-9]+|SCREENFERRY-(?:IPAD|ANDROID)-[0-9a-f]{16}', name):
            raise WorkspaceError('Refusing an unknown display')
    if not parents <= {name[-8:] for name in names if name.startswith('SCREENFERRY-IPAD-')}:
        raise WorkspaceError('Missing spatial parent display')
    return bool(parents)


def _check_peer(path, pid, uid, *, compositor=False, spatial=False):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(str(path))
        creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack('3i', creds)[:2] != (pid, uid):
            raise WorkspaceError('Socket belongs to another process or user')
        if compositor and (_check_outputs(client) or spatial):
            # A matching suffix isn't ownership. Check the first spatial
            # attach too: older v2 plugins lack the fleet commands.
            with socket.socket(socket.AF_UNIX) as check:
                check.settimeout(2)
                check.connect(str(path))
                if check.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12) != creds:
                    raise WorkspaceError('Compositor changed during spatial discovery')
                check.sendall(b'/screenferry:fleet1 all')
                with check.makefile('rb') as reply:
                    if reply.read(64).strip() != b'ok':
                        raise WorkspaceError('Unowned spatial output or unavailable fleet plugin')


def _private_directory(path, uid):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise WorkspaceError('Require an owner-private runtime directory')


def _resolve(pin, runtime, proc, uid, *, spatial=False):
    scope = _session_scope(pin.session_id, uid)
    _private_directory(runtime, uid)
    _check_process(proc, pin, scope)
    instance = runtime / 'hypr' / pin.signature
    rows = (instance / 'hyprland.lock').read_text().splitlines()
    if (len(rows) != 2 or rows[0] != str(pin.pid)
            or not re.fullmatch(r'wayland-[0-9]+', rows[1])):
        raise WorkspaceError('Missing or ambiguous Hyprland socket identity')
    _check_peer(instance / '.socket.sock', pin.pid, uid, compositor=True, spatial=spatial)
    _check_peer(runtime / rows[1], pin.pid, uid)
    return {'XDG_RUNTIME_DIR': str(runtime), 'XDG_SESSION_ID': pin.session_id,
            'DBUS_SESSION_BUS_ADDRESS': f'unix:path={runtime}/bus',
            'XDG_SESSION_TYPE': 'wayland', 'HYPRLAND_INSTANCE_SIGNATURE': pin.signature,
            'WAYLAND_DISPLAY': rows[1]}


def discover(pin: HeadlessSession, *, spatial=False):
    """Resolve only the pinned instance. Never fall back to the caller's desktop."""
    if sys.platform != 'linux':
        raise WorkspaceError('Linux is required')
    uid = os.getuid()
    try:
        return _resolve(pin, Path(f'/run/user/{uid}'), Path(f'/proc/{pin.pid}'), uid, spatial=spatial)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise WorkspaceError('Cannot verify the provisioned Hyprland session') from exc


def _check_route(runtime, device_id):
    # Opening the socket would consume the authenticated DATA offer. The
    # controller owns this listener and fences replacements before detach.
    directory = Path(runtime) / 'daylight-display'
    path = directory / f'wifi-{device_id}.sock'
    try:
        _private_directory(directory, os.getuid())
        info = path.lstat()
        if (os.environ.get('XDG_RUNTIME_DIR') != runtime or not stat.S_ISSOCK(info.st_mode)
                or info.st_uid != os.getuid() or not os.access(path, os.W_OK)):
            raise WorkspaceError('Unreachable or foreign iPad transport')
    except OSError as exc:
        raise WorkspaceError('Missing private iPad transport') from exc


def _stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)


def present_flat(output, resume):
    """Register only a rendered flat screen. The seat owns the dormant workspace handles."""
    from spatial_workspace import _Hyprland, _quote
    hypr = _Hyprland(output)
    if resume:
        # Use the same system-window exclusions as the tablet picker. Do not
        # interpolate app names, titles or any receiver-supplied expressions.
        windows = hypr.windows(relations=False, placement=True)
        allowed = ','.join(f'[{_quote(key)}]=true' for key in windows)
        hypr._eval(f'screenferry_flat({_quote(output)},{{{allowed}}})')
    else:
        # A separately provisioned seat need not implement recovery.
        hypr._eval(f'if screenferry_flat then screenferry_flat({_quote(output)}) end')


_SENDER = Path(__file__).resolve().parents[1] / 'daylight-display'


class Workspace:
    """Own child senders, never the compositor, its apps, or any audio route."""

    def __init__(self, pin: HeadlessSession):
        self.pin = pin
        self._lock = Lock()
        self._active = {}
        self._last_generation = {}

    def _validate(self, workspace_id, device_id, generation, role):
        if (workspace_id != self.pin.workspace_id or role != 'display'
                or not isinstance(device_id, str) or not re.fullmatch(r'[0-9a-f]{16}', device_id)
                or type(generation) is not int or not 0 < generation < 2**64):
            raise WorkspaceError('Invalid workspace, display identity, generation or role')

    def attach(self, workspace_id, device_id, generation, role, *, serial, input_roles=(), spatial_fd=None,
               resume=None):
        """Start the existing sender in extend mode. Returns its PID, not a ready event."""
        self._validate(workspace_id, device_id, generation, role)
        try:
            fleet_output(device_id, serial)
        except RuntimeError as exc:
            raise WorkspaceError(str(exc)) from exc
        ipad = serial.startswith('ipad:')
        input_roles = frozenset(input_roles)
        if input_roles and (not ipad or not input_roles <= INPUT):
            raise WorkspaceError('Invalid display input grant')
        if spatial_fd is not None and (not ipad or not input_roles <= {'trackpad'}
                                       or type(spatial_fd) is not int or spatial_fd < 3):
            raise WorkspaceError('Invalid spatial display grant')
        if resume is not None and (type(resume) is not bool or spatial_fd is not None
                                   or serial != 'ipad:wifi:' + device_id):
            raise WorkspaceError('Resume requires a flat tailnet display')
        with self._lock:
            for key, (_, child) in list(self._active.items()):
                if child.poll() is not None:
                    del self._active[key]
            if generation <= self._last_generation.get(device_id, -1):
                raise WorkspaceError('Stale display generation')
            if device_id in self._active or any(s == serial for s, _ in self._active.values()):
                raise WorkspaceError('Display or transport already attached')
            env = os.environ.copy()
            for key in ('DISPLAY', 'WAYLAND_SOCKET', 'XDG_SEAT', 'XDG_VTNR', 'XAUTHORITY'):
                env.pop(key, None)
            env.update(discover(self.pin, spatial=spatial_fd is not None))
            if ipad:
                _check_route(env['XDG_RUNTIME_DIR'], device_id)
            env.update(SCREENFERRY_FLEET='1', SCREENFERRY_FLEET_DEVICE=device_id,
                       SCREENFERRY_FLEET_GENERATION=str(generation),
                       SCREENFERRY_FLEET_INPUT=','.join(sorted(input_roles)))
            env.pop('SCREENFERRY_FLEET_SPATIAL', None)
            env.pop('SCREENFERRY_FLEET_RESUME', None)
            if resume is not None:
                env.update(SCREENFERRY_FLEET_RESUME='1' if resume else '0', SCREENFERRY_FLEET_PID=str(self.pin.pid))
            options = {}
            if spatial_fd is not None:
                env.update(SCREENFERRY_FLEET_SPATIAL=str(spatial_fd),
                           SCREENFERRY_FLEET_PID=str(self.pin.pid))
                options['pass_fds'] = (spatial_fd,)
            child = subprocess.Popen([sys.executable, str(_SENDER), '--serial=' + serial], env=env, **options)
            self._active[device_id] = serial, child
            self._last_generation[device_id] = generation
            return child.pid

    def poll(self, workspace_id, device_id, generation, role):
        """Return sender exit status or None while running, never receiver readiness."""
        self._validate(workspace_id, device_id, generation, role)
        with self._lock:
            if device_id not in self._active or self._last_generation[device_id] != generation:
                raise WorkspaceError('Unknown display attachment')
            child = self._active[device_id][1]
            status = child.poll()
            if status is None:
                try:
                    discover(self.pin)
                except WorkspaceError:
                    _stop(child)
                    raise
            return status

    def detach(self, workspace_id, device_id, generation, role):
        """A late disconnect must never stop a newer display generation."""
        self._validate(workspace_id, device_id, generation, role)
        with self._lock:
            if device_id not in self._active or self._last_generation[device_id] != generation:
                return False
            _, child = self._active[device_id]
            _stop(child)
            del self._active[device_id]
            return True
