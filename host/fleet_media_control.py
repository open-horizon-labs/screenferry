"""Own the Linux endpoint for the lifetime of its visible media window."""
import asyncio
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading

from gi.repository import GLib

import fleet_endpoint
from fleet_client import Tailnet


_COMMAND = (sys.executable, '-B', os.path.abspath(__file__))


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
    host, workspace, target, port, remote, selection, expected = json.load(sys.stdin)
    client = Tailnet(host, workspace, target, port)
    asyncio.run(fleet_endpoint.join(client, remote, expected=expected,
                                    ready=lambda: os.write(1, b'R'), **selection))


class MediaController:
    def __init__(self, client):
        if client.target not in ('linux', 'windows'):
            raise ValueError('Media requires a Linux or Windows workspace')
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
            ended()
            return
        self._active = proc
        self._stopping = False

        def connected():
            if not self._closed and not self._stopping and self._active is proc and proc.poll() is None:
                ready()

        def finished():
            self._active = None
            if not self._closed:
                ended()

        def supervise():
            try:
                with proc:
                    with proc.stdin:
                        proc.stdin.write(payload)
                    if proc.stdout.read(1) == b'R':
                        GLib.idle_add(connected)
            except BrokenPipeError:
                pass  # Stop or launcher teardown while Python was starting.
            finally:
                GLib.idle_add(finished)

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
