"""Own the Linux endpoint for the lifetime of its visible media window."""
import asyncio
import ctypes
import json
import os
import signal
import ssl
import subprocess
import sys
import threading

from gi.repository import GLib

import fleet_endpoint
import kvm_media
from fleet_client import Tailnet


_COMMAND = (sys.executable, '-B', os.path.abspath(__file__))

# Only these codes cross the child status pipe. Never display a subprocess
# diagnostic, a remote reply, a command line or an exception's raw text.
_FAILURES = {
    b'denied': 'The workspace denied the media request. Check permissions and available roles.',
    b'kvm': 'Cannot open the NanoKVM media devices. Check USB, Tailscale SSH and other active shares.',
    b'busy': 'The selected PipeWire device is busy or linked elsewhere. Choose a free device.',
    b'changed': 'The selected PipeWire device or route changed. Scan again and reselect it.',
    b'pipewire': 'PipeWire could not open the selected route. Check the local graph and audio tools.',
    b'camera': 'The camera stream failed. Check GStreamer, its PipeWire plugin and FFmpeg.',
    b'camera_mode': 'Selected camera does not natively support the host resolution. Choose a matching camera or update BlurCam.',
    b'timeout': 'Media timed out. Check the host and local devices, then try again.',
    b'tls': 'Secure connection failed. Check the host name and certificate.',
    b'host': 'Cannot reach the workspace. Check Tailscale and the host address.',
    b'ended': 'The media channel closed. Check the workspace and reconnect.',
    b'invalid': 'Invalid media response. Check the host version and device selection.',
}


def _failure(error):
    if isinstance(error, kvm_media.Unavailable):
        return b'kvm'
    if isinstance(error, ssl.SSLError):
        return b'tls'
    if isinstance(error, subprocess.CalledProcessError):
        program = error.cmd[0] if isinstance(error.cmd, (tuple, list)) else error.cmd
    else:
        program = getattr(error, 'filename', None)
    detail = error.args[0] if error.args and isinstance(error.args[0], str) else ''
    if detail.startswith('Camera resolution unsupported'):
        return b'camera_mode'
    if (program in ('gst-launch-1.0', 'ffmpeg') or isinstance(error, asyncio.IncompleteReadError)
            or detail.startswith(('PipeWire camera', 'Invalid camera', 'Missing camera'))):
        return b'camera'
    if detail == 'Occupied or unexpected PipeWire route':
        return b'busy'
    if detail.startswith(('Selected PipeWire', 'Expected exactly one ', 'PipeWire object was replaced')):
        return b'changed'
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) and not detail.startswith('PipeWire'):
        return b'timeout'
    if isinstance(error, (subprocess.SubprocessError, FileNotFoundError)) or 'PipeWire' in detail:
        return b'pipewire'
    if isinstance(error, PermissionError):
        return b'denied'
    if isinstance(error, (EOFError, BrokenPipeError, ConnectionResetError)):
        return b'ended'
    if isinstance(error, OSError):
        return b'host'
    return b'invalid'


def _share(parent):
    # The GTK main thread starts this process. A crash or SIGKILL must also
    # revoke the endpoint, including during a blocking TLS handshake.
    def revoke(signum, _frame):
        # Stop and parent death can race. Interrupt blocked I/O once, never
        # interrupt the subsequent cleanup of pw-cat and the camera pipeline.
        signal.signal(signum, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, revoke)
    if ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) or os.getppid() != parent:  # PR_SET_PDEATHSIG
        return
    try:
        host, workspace, target, port, remote, selection, expected = json.load(sys.stdin)
        client = kvm_media.Client(host) if target == 'kvm' else Tailnet(host, workspace, target, port)
        asyncio.run(fleet_endpoint.join(client, remote, expected=expected,
                                        ready=lambda: os.write(1, b'R\n'), **selection))
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, subprocess.SubprocessError) as error:
        os.write(1, _failure(error) + b'\n')


class MediaController:
    def __init__(self, client):
        if client.target not in ('linux', 'windows', 'kvm'):
            raise ValueError('Media requires a Linux or Windows workspace or a physical KVM')
        self.client = client
        self._scan = None
        self._active = None
        self._stopping = False
        self._closed = False

    def _query(self, query, done):
        if self._closed or self._active:
            return
        self._scan = request = object()

        def finish(result):
            if self._scan is request:
                self._scan = None
                done(result)

        def work():
            GLib.idle_add(finish, query())

        threading.Thread(target=work, daemon=True).start()

    def scan(self, remote, done):
        def devices():
            try:
                roles = self.client.media_roles()
            except (OSError, ValueError, EOFError) as error:
                return error
            # Missing keys mean unavailable on the workspace; empty lists mean
            # the role is available but has no matching local device.
            if not roles:
                return {}
            try:
                inventory = fleet_endpoint.inventory(remote)
                return {role: inventory[role] for role in roles}
            except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, subprocess.SubprocessError):
                return None

        self._query(devices, done)

    def register_blurcam(self, done):
        def register():
            try:
                return fleet_endpoint.blurcam_registration(register=True)
            except (OSError, ValueError, subprocess.SubprocessError):
                return False, 'Check local BlurCam and PipeWire.'

        self._query(register, done)

    def start(self, remote, selected, ready, ended):
        if self._closed or self._active:
            return
        self._scan = None
        client = self.client
        # Local graph details must not appear in process listings or go to
        # the server. Only the selected role names cross the tailnet.
        payload = json.dumps([client.host, client.workspace, client.target, client.port, remote,
                              {role: item['name'] for role, item in selected.items()},
                              {role: item['identity'] for role, item in selected.items()}]).encode('ascii')
        try:
            proc = subprocess.Popen([*_COMMAND, str(os.getpid())], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            ended('Could not start Mediaferry. Check the local installation.')
            return
        self._active = proc
        self._stopping = False

        def connected():
            if not self._closed and not self._stopping and self._active is proc and proc.poll() is None:
                ready()

        def finished(reason):
            self._active = None
            if not self._closed:
                ended(None if self._stopping else reason)

        def supervise():
            reason = None
            try:
                with proc:
                    with proc.stdin:
                        proc.stdin.write(payload)
                    status = proc.stdout.readline(64)
                    if status == b'R\n':
                        GLib.idle_add(connected)
                        status = proc.stdout.readline(64)
                    reason = _FAILURES.get(status.rstrip(b'\n'))
            except BrokenPipeError:
                pass  # Stop or launcher teardown while Python was starting.
            finally:
                GLib.idle_add(finished, reason)

        threading.Thread(target=supervise, daemon=True).start()

    def stop(self):
        if self._active and not self._stopping:
            self._stopping = True
            self._active.terminate()

    def close(self):
        self._closed = True
        self._scan = None
        self.stop()


if __name__ == '__main__':
    try:
        _share(int(sys.argv[1]))
    except KeyboardInterrupt:
        pass
