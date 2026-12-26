"""Run one Linux meeting app against a workspace's private microphone and speaker.

    python3 host/fleet_meeting.py WORKSPACE [--pipewire-camera | --camera /dev/videoN] [--offline] -- COMMAND [ARG...]

The app is sandboxed: it has no sound hardware, desktop audio socket, D-Bus, X11
or (unless named with --camera) video device, so losing a phone or the private
graph cannot make it open another microphone, and it cannot hand a meeting link
to a browser already running on the desktop. Windows need Wayland. It has its own
network namespace, so local sockets and ports of this machine are out of reach;
pasta provides the outside network unless --offline. PulseAudio clients such as
browsers use a private pipewire-pulse on the graph started by fleet_pipewire.py.
The app starts once a device has joined meeting audio. One playback and one
capture stream at a time are linked to the Screenferry endpoints; existing links
are never replaced. Stopping this command stops the app.

--pipewire-camera also links the workspace's private PipeWire camera. The app
then gets its own session bus with only the stock camera portal (fleet_portal.py),
whose PipeWire connections are held until each is granted that one camera
(build host/build-fleet-grant once);
browsers must have their PipeWire camera support switched on (Chrome:
--enable-features=WebRtcPipeWireCamera). It needs Wayland, and the source must
carry media.role=Camera, a node.description and, for Chrome, YUY2 frames.
"""
import argparse
from contextlib import ExitStack, suppress
import fcntl
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

import fleet_portal
from fleet_pipewire import remote_name


_ISOLATED = ('node.autoconnect = false node.dont-fallback = true node.dont-reconnect = true '
             'node.dont-move = true screenferry.meeting = {token} '
             'adapter.auto-port-config = {{ mode = dsp monitor = false position = preserve }}')
_PULSE = '''context.properties = {{ remote.name = {remote} }}
context.spa-libs = {{
    support.* = support/libspa-support
    audio.convert.* = audioconvert/libspa-audioconvert
}}
context.modules = [
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-metadata }}
    {{ name = libpipewire-module-protocol-pulse }}
]
pulse.properties = {{ server.address = [ {address} ] }}
stream.properties = {{ {props} }}
'''
_MONO = ('{{ direction: {}, mode: dsp, format: {{ mediaType: audio, mediaSubtype: raw, '
         'format: F32P, rate: 48000, channels: 1, position: [ MONO ] }} }}')
_DNS = '169.254.1.53'  # pasta answers here inside the app's namespace
_NS_GET_USERNS = 0xb701
_GRANT = str(Path(__file__).resolve().parents[1] / 'build' / 'fleet-grant')
# Endpoint suffix, app stream class, endpoint class, app port direction.
_AUDIO = (('microphone', '.mic', 'Stream/Input/Audio', 'Audio/Source', 'in'),
          ('speaker', '.speaker', 'Stream/Output/Audio', 'Audio/Sink', 'out'))
_CAMERA = ('camera', '.camera', 'Stream/Input/Video', 'Video/Source', 'in')


def plan(graph, remote, token, roles=_AUDIO):
    """Return (linked, commands) for one pw-dump snapshot.

    linked maps a role to the app node carrying it. commands are pw-cli/pw-link
    argument lists still needed. Only streams tagged with this run's token are
    considered, and an endpoint with any existing link is left alone.
    """
    nodes, ports, links, held, factory = {}, {}, [], [], None
    for row in graph:
        info = row.get('info') or {}
        kind = row.get('type', '').rpartition(':')[2]
        if kind == 'Node':
            nodes[row['id']] = info.get('props') or {}
        elif kind == 'Port':
            props = info.get('props') or {}
            ports.setdefault(int(props['node.id']), []).append((row['id'], props))
        elif kind == 'Client':
            props = info.get('props') or {}
            if props.get('pipewire.access') == 'restricted':
                held.append((row['id'], props['object.serial']))
        elif kind == 'Factory':
            if (info.get('props') or {}).get('factory.name') == 'client-node':
                factory = row['id']
        elif kind == 'Link':
            links.append((info['output-node-id'], info['input-node-id']))
    linked, commands = {}, []
    for role, suffix, stream_class, endpoint_class, direction in roles:
        endpoints = [i for i, p in nodes.items()
                     if p.get('node.name') == remote + suffix and p.get('media.class') == endpoint_class]
        if role == 'camera':
            # Connections from the portal wait until they are granted. Each gets its
            # whole set at once; without the camera it is released seeing none.
            camera = endpoints[0] if len(endpoints) == 1 else 0
            commands += [[_GRANT, str(client), str(serial), str(factory), str(camera),
                          str(nodes[camera]['object.serial'] if camera else 0)] for client, serial in held]
        if len(endpoints) != 1:
            continue
        endpoint = endpoints[0]
        capture = direction == 'in'
        peers = {(inp if capture else out) for out, inp in links
                 if (out if capture else inp) == endpoint}
        streams = sorted(
            (i for i, p in nodes.items()
             if p.get('media.class') == stream_class and p.get('screenferry.meeting') == token
             and str(p.get('node.dont-fallback')).lower() == 'true'
             and str(p.get('node.dont-reconnect')).lower() == 'true'),
            key=lambda i: int(nodes[i]['object.serial']))
        if role == 'camera':
            # A source may feed several consumers: a browser's preview and its call.
            if received := [stream for stream in streams if stream in peers]:
                linked[role] = received[0]
            out = [i for i, p in ports.get(endpoint, ()) if p.get('port.direction') == 'out']
            for stream in streams:
                into = [i for i, p in ports.get(stream, ()) if p.get('port.direction') == 'in']
                if stream not in peers and len(out) == 1 and len(into) == 1:
                    commands.append(['pw-link', str(out[0]), str(into[0])])
            continue
        if peers:
            if len(peers) == 1 and (peer := next(iter(peers))) in streams:
                linked[role] = peer
            continue
        if not streams:
            continue
        stream = streams[0]
        own = [(i, p) for i, p in ports.get(stream, ()) if p.get('port.direction') == direction]
        other = [i for i, p in ports.get(endpoint, ()) if p.get('port.direction') != direction]
        if not own or len(other) != 1:
            continue
        if (len(own) != 1 or not str(own[0][1].get('port.name')).endswith('_MONO')):
            # Downmix in the app's adapter; linking two channels would sum them.
            commands.append(['pw-cli', 'set-param', str(stream), 'PortConfig',
                             _MONO.format('Input' if capture else 'Output')])
            continue
        pair = (other[0], own[0][0]) if capture else (own[0][0], other[0])
        commands.append(['pw-link', str(pair[0]), str(pair[1])])
    return linked, commands


def sandbox(command, *, env, runtime, keep, camera=None, resolv=None):
    """bwrap argv and environment: everything per-user that can reach audio is absent.

    keep lists the paths under a masked runtime directory that the app may use.
    The network namespace starts with loopback only; X servers' abstract sockets
    and localhost ports belong to the outer one.
    """
    env = dict(env)
    for name in ('DBUS_SESSION_BUS_ADDRESS', 'PULSE_SINK', 'PULSE_SOURCE', 'PULSE_CLIENTCONFIG',
                 'PULSE_RUNTIME_PATH', 'PIPEWIRE_NODE', 'DISPLAY', 'XAUTHORITY',
                 'CHROME_CONFIG_HOME', 'CHROME_USER_DATA_DIR'):
        env.pop(name, None)
    argv = ['bwrap', '--die-with-parent', '--unshare-pid', '--unshare-net', '--dev-bind', '/', '/',
            '--proc', '/proc', '--dev', '/dev']
    for device in ('/dev/dri', '/dev/nvidia0', '/dev/nvidiactl', '/dev/nvidia-modeset', '/dev/nvidia-uvm'):
        argv += ['--dev-bind-try', device, device]
    if camera:
        argv += ['--dev-bind', camera, camera]
    masked = {str(runtime), f'/run/user/{os.getuid()}', env.get('XDG_RUNTIME_DIR') or str(runtime),
              '/run/pulse', '/run/pipewire', '/tmp/.X11-unix'}
    keep = [str(path) for path in keep]
    env['MOZ_NO_REMOTE'] = '1'
    if env.get('WAYLAND_DISPLAY'):
        # Absolute, because XDG_RUNTIME_DIR changes below.
        env['WAYLAND_DISPLAY'] = os.path.join(env.get('XDG_RUNTIME_DIR', ''), env['WAYLAND_DISPLAY'])
        if os.path.exists(env['WAYLAND_DISPLAY']):
            keep.append(env['WAYLAND_DISPLAY'])
        env.update(ELECTRON_OZONE_PLATFORM_HINT='wayland', MOZ_ENABLE_WAYLAND='1',
                   GDK_BACKEND='wayland', QT_QPA_PLATFORM='wayland')
    for path in sorted(masked):
        if os.path.isdir(path):
            argv += ['--tmpfs', os.path.realpath(path)]
    for path in keep:
        argv += ['--bind', path, path]
    if resolv:
        argv += ['--ro-bind', str(resolv), os.path.realpath('/etc/resolv.conf')]
    env['XDG_RUNTIME_DIR'] = str(runtime)
    return [*argv, '--', *command], env


def _private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f'expected a directory private to this user: {path}')
    return path


def _stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            process.kill()
    process.wait()


def _connect(pid):
    """Give the app's namespace the outside network; forward nothing of this machine into it."""
    netns = os.open(f'/proc/{pid}/ns/net', os.O_RDONLY)
    owner = None
    try:
        # bwrap moves the child into a nested user namespace while it sets up, so the
        # child's own one may no longer control the network. Name the owner instead.
        owner = fcntl.ioctl(netns, _NS_GET_USERNS)
        pasta = subprocess.run(['pasta', '--config-net', '--quiet', '--no-map-gw', '--dns-forward', _DNS,
                                '-t', 'none', '-u', 'none', '-T', 'none', '-U', 'none',
                                '--userns', f'/proc/{os.getpid()}/fd/{owner}', '--netns', f'/proc/{pid}/ns/net'],
                               timeout=10)
        if pasta.returncode:
            raise RuntimeError('pasta could not attach a network (is /dev/net/tun available?); '
                               '--offline runs without one')
        # This machine's other addresses (tailnet, LAN) would be reachable through pasta.
        # Claim them on the namespace's loopback so they stay inside it.
        rows = json.loads(subprocess.check_output(['ip', '-j', 'address', 'show', 'scope', 'global'], timeout=5))
        batch = ''.join(f"address add {a['local']}/{128 if a['family'] == 'inet6' else 32} dev lo\n"
                        for row in rows for a in row.get('addr_info', ()) if a.get('local'))

        def enter():
            os.setns(owner, os.CLONE_NEWUSER)
            os.setns(netns, os.CLONE_NEWNET)

        subprocess.run(['ip', '-batch', '-'], input=batch, text=True, preexec_fn=enter,
                       pass_fds=(owner, netns), check=True, timeout=5)
    finally:
        os.close(netns)
        if owner is not None:
            os.close(owner)


def _launch(argv, env, offline):
    """Start bwrap, holding the app until its namespace is ready."""
    info, info_write = os.pipe()
    go_read, go = os.pipe()
    with open(info) as info, open(go, 'wb', buffering=0) as go:
        try:
            app = subprocess.Popen([argv[0], '--info-fd', str(info_write), '--block-fd', str(go_read), *argv[1:]],
                                   env=env, pass_fds=(info_write, go_read))
        finally:
            os.close(info_write)
            os.close(go_read)
        started = ''
        try:
            started = info.read()
            if not started:
                raise RuntimeError('bubblewrap could not create the meeting sandbox')
            child = json.loads(started)['child-pid']
            if not offline:
                _connect(child)
            go.write(b'1')
        except BaseException:
            # bwrap treats end of file on go as permission to run, and is not yet tied to
            # its parent: kill the waiting child itself before go closes.
            if started:
                with suppress(ProcessLookupError):
                    os.kill(json.loads(started)['child-pid'], signal.SIGKILL)
            _stop(app)
            raise
    return app


def _pin_graph(stack, paths):
    # Keep the original inodes alive, so a fast restart cannot reuse their
    # numbers. O_PATH does not open a stream or request any portal access.
    pins = {}
    for path in paths:
        try:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise ValueError(f'private PipeWire socket missing: {path.name}; start the workspace graph first') from None
        stack.callback(os.close, fd)
        identity = os.fstat(fd)
        if not stat.S_ISSOCK(identity.st_mode) or identity.st_uid != os.getuid():
            raise ValueError(f'expected a private PipeWire socket: {path.name}')
        pins[path] = identity

    def check():
        for path, identity in pins.items():
            with suppress(FileNotFoundError):
                if os.path.samestat(identity, path.lstat()):
                    continue
            raise RuntimeError(f'private PipeWire graph was lost: {path.name}')

    return check


def run(workspace, command, *, camera=None, pipewire_camera=False, offline=False,
        report=lambda line: print(line, file=sys.stderr, flush=True)):
    for tool in ('bwrap', 'pipewire', 'pw-dump', 'pw-cli', 'pw-link', *(() if offline else ('pasta', 'ip'))):
        if not shutil.which(tool):
            raise FileNotFoundError(f'{tool} is required')
    roles = _AUDIO
    if pipewire_camera:
        if camera:
            raise ValueError('choose --pipewire-camera or --camera, not both')
        if not os.environ.get('WAYLAND_DISPLAY'):
            raise ValueError('--pipewire-camera needs a Wayland desktop for the camera portal')
        if missing := fleet_portal.missing():
            raise FileNotFoundError(f'--pipewire-camera needs {", ".join(missing)}')
        if not os.access(_GRANT, os.X_OK):
            raise FileNotFoundError('--pipewire-camera needs host/build-fleet-grant run first')
        roles = (*_AUDIO, _CAMERA)
        command = [sys.executable, str(Path(fleet_portal.__file__).resolve()), *command]
    if camera and not (camera.startswith('/dev/video') and stat.S_ISCHR(os.stat(camera).st_mode)):
        raise ValueError('--camera needs a /dev/videoN device')
    remote = remote_name(workspace)
    runtime = Path(os.environ.get('PIPEWIRE_RUNTIME_DIR') or os.environ.get('XDG_RUNTIME_DIR', ''))
    if not runtime.is_absolute():
        raise ValueError('expected an absolute private runtime directory')
    _private_dir(runtime)
    paths = [runtime / remote]
    if pipewire_camera:
        paths.append(runtime / f'{remote}-portal')

    token = secrets.token_hex(12)
    with open(runtime / f'{remote}.meeting.lock', 'a') as lock, ExitStack() as pins:
        check_graph = _pin_graph(pins, paths)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('a meeting app is already running for this workspace') from None
        # A dedicated profile keeps a browser from handing the URL to an already
        # running instance that uses the desktop's microphone.
        state = _private_dir(Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
                             / 'screenferry' / 'meeting' / remote)
        with tempfile.TemporaryDirectory(prefix='sfm-', dir=runtime) as scratch:
            scratch = Path(scratch)
            pulse_dir = _private_dir(scratch / 'pulse')
            address = pulse_dir / 'native'
            props = _ISOLATED.format(token=token)
            config = scratch / 'pulse.conf'
            config.write_text(_PULSE.format(remote=remote, address=json.dumps(f'unix:{address}'),
                                            props=props), encoding='ascii')
            tools_env = dict(HOME=str(scratch), PATH=os.environ.get('PATH', os.defpath),
                             XDG_RUNTIME_DIR=str(runtime), PIPEWIRE_RUNTIME_DIR=str(runtime),
                             PIPEWIRE_REMOTE=remote)

            def graph_command(argv):
                check_graph()
                return subprocess.run(argv, env=tools_env, capture_output=True, text=True, timeout=5)

            app_env = dict(os.environ, PIPEWIRE_RUNTIME_DIR=str(runtime), PIPEWIRE_REMOTE=remote,
                           PIPEWIRE_PROPS=f'{{ {props} }}', PULSE_SERVER=f'unix:{address}',
                           XDG_CONFIG_HOME=str(_private_dir(state / 'config')),
                           XDG_CACHE_HOME=str(_private_dir(state / 'cache')))
            resolv = None
            if not offline:
                # Loopback resolvers do not exist in the namespace; pasta forwards to them.
                resolv = scratch / 'resolv.conf'
                kept = [line for line in Path('/etc/resolv.conf').read_text().splitlines()
                        if not line.startswith('nameserver')]
                resolv.write_text('\n'.join([*kept, f'nameserver {_DNS}', '']))
            argv, app_env = sandbox(command, env=app_env, runtime=runtime,
                                    keep=[*paths, pulse_dir],
                                    camera=camera, resolv=resolv)
            pulse = subprocess.Popen(['pipewire', '-c', str(config)], env=tools_env, umask=0o077)
            try:
                deadline = time.monotonic() + 5
                while not address.exists():
                    if pulse.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError('private PulseAudio server did not start')
                    time.sleep(.05)
                def snapshot():
                    if pulse.poll() is not None:
                        raise RuntimeError('private PulseAudio server exited')
                    try:
                        dumped = graph_command(['pw-dump'])
                    except subprocess.TimeoutExpired:
                        raise RuntimeError('private PipeWire graph was lost') from None
                    if dumped.returncode:
                        raise RuntimeError('private PipeWire graph was lost')
                    check_graph()
                    return json.loads(dumped.stdout)

                # A browser started without devices may not notice them later.
                if not _joined(snapshot(), remote, roles):
                    report('Waiting for a device to join meeting audio'
                           + (' and camera' if pipewire_camera else ''))
                    while not _joined(snapshot(), remote, roles):
                        time.sleep(.2)
                app = _launch(argv, app_env, offline)
                try:
                    return _bind(app, snapshot, remote, token, roles, graph_command, report)
                finally:
                    _stop(app)
            finally:
                _stop(pulse)


def _joined(graph, remote, roles):
    names = {(row.get('info') or {}).get('props', {}).get('node.name')
             for row in graph if row.get('type') == 'PipeWire:Interface:Node'}
    return {remote + suffix for _, suffix, *_ in roles} <= names


def _bind(app, snapshot, remote, token, roles, command, report):
    before, granted = {}, []
    while (status := app.poll()) is None:
        linked, commands = plan(snapshot(), remote, token, roles)
        for role, *_ in roles:
            if linked.get(role) != before.get(role):
                report(f'Meeting {role} {"connected" if role in linked else "disconnected"}')
        before = linked
        for argv in commands:
            # A stream can disappear between the snapshot and here; the next pass decides again.
            # A permission grant stays, so it is sent once.
            if argv not in granted:
                command(argv)
        granted = [argv for argv in commands if argv[0] == _GRANT]
        time.sleep(.2)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument('workspace')
    parser.add_argument('--camera', help='the only video device the app may open')
    parser.add_argument('--pipewire-camera', action='store_true',
                        help="link the workspace's private PipeWire camera")
    parser.add_argument('--offline', action='store_true', help='give the app no network interface besides loopback')
    # Everything after the first -- belongs to the app, including its own options.
    split = sys.argv.index('--') if '--' in sys.argv else len(sys.argv)
    args, command = parser.parse_args(sys.argv[1:split]), sys.argv[split + 1:]
    if not command:
        parser.error('name the meeting app after --')

    def stop(signum, frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        raise SystemExit(run(args.workspace, command, camera=args.camera,
                             pipewire_camera=args.pipewire_camera, offline=args.offline))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
