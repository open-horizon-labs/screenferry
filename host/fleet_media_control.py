"""Own the Linux endpoint for the lifetime of its visible media window."""
import asyncio
import ctypes
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time

from gi.repository import GLib

import fleet_caption_tap
import fleet_endpoint
import kvm_media
from fleet_client import Tailnet


_COMMAND = (sys.executable, '-B', os.path.abspath(__file__))
_VOICE_TIMEOUT_MS = 1500

# Only these failures cross the child status pipe. Never display a subprocess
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


async def _voice_control(set_enabled):
    # After startup stdin carries only small private commands. A monotonic
    # deadline doubles as the reply ID: never apply a queued, expired toggle.
    reader = asyncio.StreamReader(limit=32)
    loop = asyncio.get_running_loop()
    try:
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        try:
            while line := await reader.readline():
                deadline, _, value = line.partition(b':')
                if not deadline.isdigit() or value not in (b'1\n', b'0\n'):
                    break
                ok = time.monotonic_ns() < int(deadline) and set_enabled(value == b'1\n')
                os.write(1, b'V' + deadline + (b':1\n' if ok else b':0\n'))
        finally:
            transport.close()
    except (OSError, ValueError):
        pass
    # Losing optional controls must not win the endpoint's task race.
    await asyncio.Future()


def _share(parent, caption_fd=None):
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
        host, workspace, target, port, remote, selection, expected = json.loads(sys.stdin.buffer.readline())
        client = kvm_media.Client(host) if target == 'kvm' else Tailnet(host, workspace, target, port)
        voice = _voice_control if 'speaker' in selection and target != 'kvm' else None

        async def forward():
            tap = fleet_caption_tap.CaptionTap(caption_fd, selection) if caption_fd is not None else None
            try:
                await fleet_endpoint.join(client, remote, expected=expected, voice_control=voice, captions=tap,
                                          ready=lambda: os.write(1, b'R\n'), **selection)
            finally:
                if tap is not None:
                    tap.close()

        asyncio.run(forward())
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, subprocess.SubprocessError) as error:
        os.write(1, _failure(error) + b'\n')


class MediaController:
    def __init__(self, client):
        if client.target not in ('linux', 'windows', 'kvm'):
            raise ValueError('Media requires a Linux or Windows workspace or a physical KVM')
        self.client = client
        self._scan = None
        self._active = None
        self._caption_control = None
        self._caption_roles = frozenset()
        self._voice = None
        self._pending = None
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

    def open_captions(self, roles: tuple[str, ...]) -> socket.socket:
        """After local confirmation only. Closing the returned reader revokes this request."""
        if (self._caption_control is None or self._closed or self._stopping or self._active.poll() is not None
                or not isinstance(roles, tuple) or not roles or not self._caption_roles.issuperset(roles)
                or len(set(roles)) != len(roles)):
            raise RuntimeError('Captions require the selected audio to be shared by this window.')
        try:
            return fleet_caption_tap.request(self._caption_control, roles)
        except OSError as error:
            raise RuntimeError('Local captions are unavailable for this share.') from error

    def _close_captions(self):
        self._caption_roles = frozenset()
        if self._caption_control is not None:
            self._caption_control.close()
            self._caption_control = None

    def set_voice_boost(self, enabled: bool, done):
        """Request one change on the live speaker. Only the media worker can confirm it."""
        if self._closed:
            return
        if self._voice and not self._stopping and not self._pending:
            deadline = str(time.monotonic_ns() + _VOICE_TIMEOUT_MS * 1_000_000).encode('ascii')
            command = deadline + (b':1\n' if enabled else b':0\n')
            try:
                # A single nonblocking write below PIPE_BUF is all or nothing.
                if self._voice.write(command) == len(command):
                    timer = GLib.timeout_add(_VOICE_TIMEOUT_MS, self._voice_done, deadline, False)
                    self._pending = deadline, timer, done
                    return
            except OSError:
                pass

        def rejected():
            if not self._closed:
                done(False)

        GLib.idle_add(rejected)

    def _voice_done(self, deadline, ok):
        if self._pending and self._pending[0] == deadline:
            _, timer, done = self._pending
            self._pending = None
            GLib.source_remove(timer)
            if not self._closed:
                done(ok and not self._stopping and self._active.poll() is None)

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
        audio = fleet_endpoint.AUDIO.intersection(selected) if client.target != 'kvm' else frozenset()
        child = None
        if audio:
            try:
                self._caption_control, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
            except OSError:
                # Optional local captions must not prevent an ordinary media share.
                audio = frozenset()
        try:
            if child is not None:
                self._caption_control.setblocking(False)
            fds = (child.fileno(),) if child is not None else ()
            proc = subprocess.Popen([*_COMMAND, str(os.getpid()), *map(str, fds)], pass_fds=fds,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            self._close_captions()
            ended('Could not start Mediaferry. Check the local installation.')
            return
        finally:
            if child is not None:
                child.close()
        self._active = proc
        self._stopping = False

        can_boost = 'speaker' in selected and client.target != 'kvm'

        def connected():
            if not self._closed and not self._stopping and self._active is proc and proc.poll() is None:
                if can_boost:
                    self._voice = proc.stdin.raw
                self._caption_roles = audio
                ready()

        def finished(reason):
            self._close_captions()
            self._voice = None
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass  # The child may have exited before the initial flush.
            if self._pending:
                self._voice_done(self._pending[0], False)
            self._active = None
            if not self._closed:
                ended(None if self._stopping else reason)

        def supervise():
            reason = None
            try:
                with proc.stdout:
                    proc.stdin.write(payload + b'\n')
                    proc.stdin.flush()
                    os.set_blocking(proc.stdin.fileno(), False)
                    status = proc.stdout.readline(64)
                    if status == b'R\n':
                        GLib.idle_add(connected)
                        status = proc.stdout.readline(64)
                        while status.startswith(b'V'):
                            deadline, _, value = status[1:].partition(b':')
                            GLib.idle_add(self._voice_done, deadline, value == b'1\n')
                            status = proc.stdout.readline(64)
                    reason = _FAILURES.get(status.rstrip(b'\n'))
            except BrokenPipeError:
                pass  # Stop or launcher teardown while Python was starting.
            finally:
                proc.wait()
                GLib.idle_add(finished, reason)

        threading.Thread(target=supervise, daemon=True).start()

    def stop(self):
        if self._active and not self._stopping:
            self._stopping = True
            self._close_captions()
            self._active.terminate()

    def close(self):
        self._closed = True
        self._scan = None
        self.stop()


if __name__ == '__main__':
    try:
        _share(*map(int, sys.argv[1:]))
    except KeyboardInterrupt:
        pass
