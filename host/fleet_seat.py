"""Run one persistent Hyprland seat under a dedicated, non-graphical PAM login.

Run host/build-fleet-headless first. Start the listener independently with
fleet_config.py --config <printed path> serve; restarting it never ends apps.
For input, build host/build-aquamarine and set top-level aquamarine = true
in the base TOML. A missing or incompatible plugin then blocks publication.
"""
import argparse
from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import time
import tomllib

from fleet_pipewire import remote_name
import fleet_workspace as workspace


_BACKEND = Path(__file__).resolve().parents[1] / 'build/fleet-headless.so'
_PLUGIN = _BACKEND.with_name('screenferry-aquamarine.so')

# Hyprland can move a window's workspace from FALLBACK (or a disconnected
# output) to a display but leave a newly created empty workspace active.
# Wait until monitor teardown completes; never replace an occupied desktop.
_LAYOUT = '''hl.config({
    xwayland = { enabled = false },
    ecosystem = { no_update_news = true, no_donation_nag = true }
})
local function resume(name)
    -- An existing screen may be deliberately empty (e.g. its window is
    -- in space). Never switch it to a departing neighbour's workspace.
    for _, monitor in ipairs(hl.get_monitors()) do
        local active = monitor.active_workspace
        if monitor.name == name and active and active.windows == 0 then
            for _, ws in ipairs(hl.get_workspaces()) do
                if ws.monitor and ws.monitor.name == monitor.name and ws.id and ws.id > 0 and ws.windows > 0 then
                    hl.dispatch(hl.dsp.focus({ workspace = tostring(ws.id) }))
                    break
                end
            end
        end
    end
end
hl.on("monitor.added", function(m)
    local name = m.name
    if not name:match("^SCREENFERRY%-APP%-") then
        hl.timer(function() resume(name) end, { type = "oneshot", timeout = 1 })
    end
end)

-- Only a flat display that confirmed its first frame can leave work behind.
-- Keep the compositor objects, not reusable desktop numbers or device labels.
local flat, parked = {}, {}
hl.on("workspace.active", function(ws)
    -- FALLBACK may briefly activate a parked workspace with no viewer.
    if ws.monitor and flat[ws.monitor.name] then
        flat[ws.monitor.name] = ws
        if ws.id then parked[ws.id] = nil end
    end
end)
hl.on("monitor.removed", function(m)
    local ws = flat[m.name]
    flat[m.name] = nil
    if not ws or not ws.id or ws.id <= 0 or ws.windows == 0 then return end
    local clients = {}
    for _, w in ipairs(ws:get_windows()) do clients[w.stable_id] = true end
    parked[ws.id] = {workspace=ws, clients=clients, count=ws.windows}
end)

function screenferry_flat(name, allowed)
    local target = assert(hl.get_monitor(name))
    local dest = assert(target.active_workspace)
    flat[name] = dest
    local source, count = nil, 0
    for id, entry in pairs(parked) do
        local ws = entry.workspace
        if ws.id ~= id or ws.visible or ws.windows == 0 then
            parked[id] = nil
        else
            source, count = entry, count + 1
        end
    end
    if not allowed or count ~= 1 or dest.windows ~= 0 or target.active_special_workspace then return end
    local ws = source.workspace
    if not ws.monitor or not flat[ws.monitor.name] or ws.monitor.active_special_workspace then return end
    local clients = ws:get_windows()
    if #clients ~= source.count or ws.windows ~= source.count then return end
    for _, w in ipairs(clients) do
        if not source.clients[w.stable_id] or not allowed[w.stable_id]
            or not w.mapped or w.hidden or w.pinned or w.group or w.workspace ~= ws then return end
    end
    -- Moving the workspace itself retains its old monitor affinity: the old
    -- tablet would steal it back on reconnect. Rehome the clients together.
    parked[ws.id] = nil
    table.sort(clients, function(a, b)
        if a.at.x == b.at.x then return a.at.y < b.at.y end
        return a.at.x < b.at.x
    end)
    for _, w in ipairs(clients) do
        hl.dispatch(hl.dsp.window.move({window=w, monitor=name, follow=false}))
    end
end
'''


def _login():
    uid = os.getuid()
    runtime = Path(f'/run/user/{uid}')
    session = os.environ.get('XDG_SESSION_ID')
    if (uid == 0 or os.environ.get('XDG_RUNTIME_DIR') != str(runtime)
            or any(os.environ.get(key) for key in ('DISPLAY', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET',
                                                   'HYPRLAND_INSTANCE_SIGNATURE', 'XDG_SEAT'))):
        raise workspace.WorkspaceError('Run under a dedicated non-graphical PAM session')
    workspace._private_directory(runtime, uid)
    workspace._check_scope(Path('/proc/self'), workspace._session_scope(session, uid))
    return runtime, session


def _environment(runtime, session, name):
    # Do not import session, D-Bus activation, display or capture overrides
    # from the provisioner. Use only this dedicated account's runtime.
    return dict(PATH='/usr/bin', HOME=str(Path.home()), LANG='C.UTF-8',
                XDG_RUNTIME_DIR=str(runtime), XDG_SESSION_ID=session, XDG_SESSION_TYPE='wayland',
                DBUS_SESSION_BUS_ADDRESS=f'unix:path={runtime}/bus', PIPEWIRE_REMOTE=remote_name(name))


def _new_instance(child, root, previous):
    # Only a newly created instance belonging to our still-unreaped child
    # can supply its signature. Never choose the first or most recent lock.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise workspace.WorkspaceError(f'Hyprland exited during startup ({child.returncode})')
        instances = set(root.glob('*/hyprland.lock')) - previous
        if len(instances) > 1:
            raise workspace.WorkspaceError('Ambiguous Hyprland launch')
        if instances:
            lock = instances.pop()
            workspace._private_directory(lock.parent, os.getuid())
            if lock.is_symlink():
                raise workspace.WorkspaceError('Invalid Hyprland lock')
            rows = lock.read_text().splitlines()
            if len(rows) >= 2 and (lock.parent / '.socket.sock').is_socket():
                if rows[0] != str(child.pid):
                    raise workspace.WorkspaceError('Hyprland lock does not belong to the new process')
                return lock.parent.name
        time.sleep(.05)
    raise workspace.WorkspaceError('Timed out waiting for Hyprland')


def _remove_stale_socket(path):
    # Both libwayland and PipeWire flock a sibling .lock before binding.
    # After SIGKILL the files survive but the lock does not. Never remove a
    # live listener, an unrecognized endpoint or a socket being initialized.
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise workspace.WorkspaceError(f'Unexpected runtime entry: {path}')
    fd = os.open(str(path) + '.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as lock:
        owner = os.fstat(fd)
        if not stat.S_ISREG(owner.st_mode) or owner.st_uid != os.getuid():
            raise workspace.WorkspaceError(f'Invalid socket lock: {path}')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(.5)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                if path.lstat().st_ino == info.st_ino:
                    path.unlink()
                    return
        raise workspace.WorkspaceError(f'Runtime socket in use: {path}')


def _on_parent_loss():
    # PAM moves Hyprland into a login scope outside the service's cgroup.
    # Arrange the death signal before exec, while the launcher is single-threaded.
    parent = os.getpid()
    prctl = ctypes.CDLL(None).prctl

    def arm():
        if prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:  # PR_SET_PDEATHSIG
            os._exit(1)

    return arm


@contextmanager
def _compositor(directory, env):
    runtime = Path(env['XDG_RUNTIME_DIR'])
    root = runtime / 'hypr'
    root.mkdir(mode=0o700, exist_ok=True)
    workspace._private_directory(root, os.getuid())
    for path in runtime.glob('wayland-*'):
        if path.is_socket():
            if not re.fullmatch('wayland-[0-9]+', path.name):
                raise workspace.WorkspaceError('This account already has a Wayland display')
            _remove_stale_socket(path)
    previous = set(root.glob('*/hyprland.lock'))
    config = directory / 'hyprland.lua'
    config.write_text(_LAYOUT)
    # No seatd/logind graphics backend and no parent Wayland compositor.
    # /dev/null prevents libwayland's implicit connection to wayland-0.
    launch = dict(env, LIBSEAT_BACKEND='none', WAYLAND_DISPLAY='/dev/null', GSETTINGS_BACKEND='memory',
                  LD_PRELOAD=str(_BACKEND.resolve(strict=True)), HYPRLAND_NO_SD_VARS='1',
                  HYPRLAND_NO_SD_NOTIFY='1', HYPRLAND_NO_RT='1')
    child = subprocess.Popen(['Hyprland', '-c', str(config)], env=launch, preexec_fn=_on_parent_loss(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    try:
        signature = _new_instance(child, root, previous)
        yield child, signature
    finally:
        workspace._stop(child)


def _bootstrap(env):
    # With zero initial outputs even Wayland-native apps can refuse to start.
    # Removing the first headless output activates Hyprland's FALLBACK, which
    # relinquishes its windows automatically to the first attached display.
    for action in (['create', 'headless'], ['remove']):
        reply = subprocess.check_output(['hyprctl', 'output', *action, 'HEADLESS-1'],
                                        env=env, text=True, timeout=3)
        if reply.strip() != 'ok':
            raise workspace.WorkspaceError('Cannot initialize the headless desktop')


def _load_plugin(env):
    reply = subprocess.check_output(['hyprctl', 'plugin', 'load', str(_PLUGIN.resolve(strict=True))],
                                    env=env, text=True, timeout=5)
    if reply.strip() != 'ok':
        raise workspace.WorkspaceError(f'Cannot load Aquamarine: {reply.strip()}')
    plugins = json.loads(subprocess.check_output(['hyprctl', '-j', 'plugin', 'list'],
                                                 env=env, text=True, timeout=3))
    if not isinstance(plugins, list) or [
            p.get('version') for p in plugins if isinstance(p, dict) and p.get('name') == 'screenferry'
    ] != ['2']:
        raise workspace.WorkspaceError('Expected Screenferry Aquamarine plugin version 2')


def _notify_ready():
    address = os.getenv('NOTIFY_SOCKET')
    if address:
        if address.startswith('@'):
            address = '\0' + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.sendto(b'READY=1', address)


def _settings(base):
    settings = tomllib.loads(base)
    name = settings.get('workspace')
    if not workspace._identifier(name) or 'linux' in settings:
        raise ValueError('Supply a host configuration with a workspace and no existing [linux] pin')
    plugin = settings.get('aquamarine', False)
    if not isinstance(plugin, bool):
        raise ValueError('Expected aquamarine = true or false')
    return name, plugin


def _publish(base, pin, directory, destination):
    path = directory / 'host.toml'
    path.write_text(f'{base}\n[linux]\nsession_id = "{pin.session_id}"\n'
                    f'signature = "{pin.signature}"\npid = {pin.pid}\nstart_ticks = {pin.start_ticks}\n')
    path.chmod(0o600)
    path.replace(destination)


def run(base, app):
    name, plugin = _settings(base)
    runtime, session = _login()
    directory = runtime / 'screenferry-seat'
    directory.mkdir(mode=0o700, exist_ok=True)
    workspace._private_directory(directory, os.getuid())
    env = _environment(runtime, session, name)
    destination = directory / 'host.toml'
    with (directory / 'seat.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        destination.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp, _compositor(Path(tmp), env) as (child, signature):
            ticks = workspace._start_ticks(Path(f'/proc/{child.pid}'), child.pid)
            pin = workspace.HeadlessSession(name, 'seatless', session, signature, child.pid, ticks)
            env.update(workspace.discover(pin))
            _bootstrap(env)
            if plugin:
                _load_plugin(env)
            workspace.discover(pin)
            client = subprocess.Popen(app, env=env, stdin=subprocess.DEVNULL) if app else None
            try:
                _publish(base, pin, Path(tmp), destination)
                print(destination, flush=True)
                _notify_ready()
                if client:
                    Thread(target=client.wait, daemon=True).start()
                return child.wait()
            finally:
                destination.unlink(missing_ok=True)
                if client:
                    workspace._stop(client)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path, help='Base host TOML without [linux]')
    parser.add_argument('--app', nargs=argparse.REMAINDER, help='Optional initial Wayland app and arguments')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        return run(args.config.read_text(), args.app)
    except (OSError, ValueError, workspace.WorkspaceError, subprocess.SubprocessError) as exc:
        sys.exit(f'Screenferry seat: {exc}')
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
