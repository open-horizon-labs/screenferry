"""Foreground, private PipeWire graph for one fleet workspace. No hardware.

Only clients explicitly connected to this remote and explicitly linked to one
another participate. The graph has no session manager, device discovery, D-Bus
or default routes. The owning account must be isolated from untrusted clients.
"""
import argparse
from contextlib import ExitStack
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import subprocess
import tempfile
import time


# Windows HDA can have two 448-frame capture descriptors at 44.1 kHz.
# A 20 ms write starting mid-descriptor can overrun QEMU's descriptor walk.
_CONFIG = '''context.properties = {
    core.daemon = true
    core.name = @REMOTE@
    default.clock.rate = 48000
    default.clock.quantum = @QUANTUM@
    default.clock.min-quantum = @QUANTUM@
    default.clock.max-quantum = @QUANTUM@
    clock.power-of-two-quantum = false
}
context.spa-libs = {
    support.* = support/libspa-support
    audio.convert.* = audioconvert/libspa-audioconvert
}
context.modules = [
    { name = libpipewire-module-protocol-native
      args = { sockets = [ { name = @REMOTE@ } { name = @REMOTE@-portal } ] } }
    # -portal is for the meeting sandbox's camera portal: its connections wait
    # until fleet_meeting.py grants them the one camera.
    { name = libpipewire-module-access
      args = { access.socket = { @REMOTE@ = "unrestricted", @REMOTE@-portal = "restricted" } } }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-spa-node-factory }
    { name = libpipewire-module-adapter }
    { name = libpipewire-module-link-factory }
    { name = libpipewire-module-metadata }
]
context.objects = [
    { factory = spa-node-factory args = {
        factory.name = support.node.driver
        node.name = Dummy-Driver
        priority.driver = 20000
    } }
]
'''


@cache
def supports(tool, option):
    help_text = subprocess.check_output(
        [tool, '--help'], env={'PATH': os.defpath, 'LC_ALL': 'C'},
        stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, timeout=2)
    return option.encode('ascii') in help_text.split()


def link_option():
    # On PipeWire 1.0 --linger is the default and there is no --wait.
    # In both cases the graph monitor must see the exact live links.
    return '-w' if supports('pw-link', '--wait') else '-L'


def remote_name(workspace):
    if not isinstance(workspace, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', workspace):
        raise ValueError('invalid fleet workspace identifier')
    return 'fleet.' + hashlib.sha256(workspace.encode('ascii')).hexdigest()[:32]


def _runtime(name):
    runtime = Path(os.environ.get('PIPEWIRE_RUNTIME_DIR') or os.environ.get('XDG_RUNTIME_DIR', ''))
    if not runtime.is_absolute() or not runtime.is_dir() or runtime.is_symlink():
        raise ValueError('expected an absolute private runtime directory')
    info = runtime.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('runtime directory must be private to the current user')
    endpoint = runtime / name
    if len(os.fsencode(endpoint)) >= 108:
        raise ValueError('PipeWire socket path too long')
    return runtime


def listening(workspace):
    """Preview the exact private socket, without subscribing to media."""
    name = remote_name(workspace)
    try:
        path = _runtime(name) / name
        if not stat.S_ISSOCK(path.lstat().st_mode):
            return False
        # A stale socket can survive a crash. Don't block the service loop
        # on a stopped graph or a full accept queue.
        with socket.socket(socket.AF_UNIX) as peer:
            peer.setblocking(False)
            peer.connect(str(path))
        return True
    except (OSError, ValueError):
        return False


class VideoSource:
    """Publish filtered NV12 as a YUY2 camera on the private graph, never a device.

    Give the child the connected graph socket itself. There is no session
    manager: the meeting app must explicitly link its input to this source.
    """

    def __init__(self, workspace, width, height):
        remote = remote_name(workspace)
        runtime = _runtime(remote)
        self.name = remote + '.camera'
        env = dict(HOME=str(runtime), PATH=os.defpath, XDG_RUNTIME_DIR=str(runtime), XDG_CACHE_HOME=str(runtime),
                   PIPEWIRE_RUNTIME_DIR=str(runtime), PIPEWIRE_REMOTE=remote)
        pixels = width * height
        self.black = b'\x10' * pixels + b'\x80' * (pixels // 2)
        with ExitStack() as stack:
            # Do not race the previous generation's final writes or let two
            # services publish the same named camera in a shared runtime.
            lock = os.open(runtime / (self.name + '.lock'), os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
            stack.callback(os.close, lock)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.sock, child = socket.socketpair()
            stack.callback(self.sock.close)
            with child:
                # The GStreamer sink can stay alive after the daemon exits.
                # Watch this same connection for hangup, never a replacement
                # daemon at the same path. Only the child reads graph traffic.
                graph = stack.enter_context(socket.socket(socket.AF_UNIX))
                graph.settimeout(1)
                graph.connect(str(runtime / remote))
                graph.setblocking(True)
                fd = graph.fileno()
                self._graph = select.poll()
                self._graph.register(fd, select.POLLRDHUP)
                props = (f'props,media.class=Video/Source,node.name={self.name},node.virtual=true,'
                         'media.role=Camera,node.description=Screenferry-Camera,'
                         'node.autoconnect=false,node.dont-fallback=true,node.dont-reconnect=true')
                # Chromium's portal camera path needs a labeled camera and a
                # packed format. Convert only after BlurCam, not at capture.
                args = [
                    'gst-launch-1.0', '-q', 'fdsrc', 'fd=0', 'is-live=true', 'do-timestamp=true',
                    f'blocksize={len(self.black)}', '!', 'rawvideoparse', 'format=nv12',
                    f'width={width}', f'height={height}', 'framerate=30/1',
                    f'plane-strides=<{width},{width}>', f'plane-offsets=<0,{pixels}>',
                    '!', 'videoconvert', '!', 'video/x-raw,format=YUY2',
                    '!', 'pipewiresink', 'mode=provide', 'sync=false', 'async=false',
                    'enable-last-sample=false', 'use-bufferpool=false', f'fd={fd}',
                    'stream-properties=' + props,
                ]
                self.proc = subprocess.Popen(args, stdin=child, stdout=subprocess.DEVNULL,
                                             pass_fds=(fd,), env=env)
                stack.callback(self._stop)
            # rawvideoparse negotiates only after receiving one full frame.
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, min(65536, len(self.black)))
            self.sock.settimeout(1)
            self.sock.sendall(self.black)
            self._ready(remote, env)
            self._resources = stack.pop_all()

    def _ready(self, remote, env):
        deadline = time.monotonic() + 1
        while self.proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('private camera did not publish')
            graph = json.loads(subprocess.check_output(['pw-dump', '-r', remote], env=env,
                                                       timeout=remaining))
            props = {item['id']: item['info']['props'] for item in graph
                     if item['type'].endswith((':Client', ':Node', ':Port'))}
            source = None
            for node, p in props.items():
                if p.get('node.name') == self.name:
                    client = props.get(p.get('client.id'), {})
                    if (source is not None or p.get('media.class') != 'Video/Source'
                            or client.get('application.process.id') != self.proc.pid):
                        raise PermissionError('private camera name already occupied')
                    source = node
            if source is not None and any(port.get('node.id') == source and port.get('port.name') == 'capture_1'
                                          for port in props.values()):
                return
            time.sleep(.02)
        raise BrokenPipeError('private camera producer exited')

    def write(self, frame, *, deadline_ns=None):
        if self.proc.poll() is not None or self._graph.poll(0) or len(frame) != len(self.black):
            raise BrokenPipeError('private camera unavailable or invalid NV12 size')
        budget = .05
        if deadline_ns is not None:
            budget = min(budget, (deadline_ns - time.monotonic_ns()) / 1e9)
            if budget <= 0:
                raise TimeoutError('camera publication expired')
        self.sock.settimeout(budget)
        self.sock.sendall(frame)

    def _stop(self):
        # Never send EOS and drain stale pictures on a lost selection.
        self.proc.kill()
        self.proc.wait(timeout=1)

    def close(self):
        self._resources.close()


def _run(workspace, *, windows_hda=False):
    name = remote_name(workspace)
    runtime = _runtime(f'{name}-portal')  # the longer of the two socket paths
    for endpoint in (runtime / name, runtime / f'{name}-portal'):
        if os.path.lexists(endpoint):
            raise FileExistsError(f'refusing existing PipeWire socket: {endpoint}')

    child = None
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        if child is not None:
            child.terminate()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    with tempfile.TemporaryDirectory(prefix='screenferry-pw-', dir=runtime) as home:
        config = Path(home) / 'fleet.conf'
        quantum = '480' if windows_hda else '960'
        config.write_text(_CONFIG.replace('@REMOTE@', name).replace('@QUANTUM@', quantum), encoding='ascii')
        # Do not inherit per-user module overrides, config paths or bus addresses.
        env = dict(HOME=home, PATH=os.defpath, XDG_RUNTIME_DIR=str(runtime),
                   PIPEWIRE_RUNTIME_DIR=str(runtime))
        with subprocess.Popen(['pipewire', '-c', str(config)], env=env, umask=0o077) as child:
            if stopping:
                child.terminate()
            return child.wait()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workspace')
    parser.add_argument('--windows-hda', action='store_true',
                        help='feed QEMU Windows audio in 10 ms blocks without changing network packets')
    args = parser.parse_args()
    try:
        raise SystemExit(_run(args.workspace, windows_hda=args.windows_hda))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
