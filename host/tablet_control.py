"""Serialize live Send apps changes with the broker's workspace checks."""
import contextlib
import json
import socket
import struct

from broker import path_for
from devices import is_app_output

MAX_REQUEST = 4096
MAX_REPLY = 2 * 1024 * 1024


def _path(output):
    if not is_app_output(output):
        raise RuntimeError('Choose a connected Send apps display.')
    return path_for(output).with_suffix('.apps')


def _read(sock, limit):
    with sock.makefile('rb') as reader:
        data = reader.readline(limit + 1)
    if len(data) > limit or not data.endswith(b'\n'):
        raise RuntimeError('The Send apps session changed. Reopen the picker.')
    return data[:-1]


def request(output, command):
    """One request on the local, user-private socket for this exact session."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(16)
        sock.connect(str(_path(output)))
        sock.sendall(json.dumps(command).encode() + b'\n')
        return json.loads(_read(sock, MAX_REPLY + 1))


def _encode(state):
    def encode():
        return json.dumps(state, separators=(',', ':'), ensure_ascii=False).encode()

    data = encode()
    if len(data) > MAX_REPLY:
        for group in ('apps', 'windows', 'here'):
            for row in state[group]:
                row.pop('icon', None)
        data = encode()
    if len(data) > MAX_REPLY:
        return b'{"error":"The application list is too large."}'
    return data


class TabletControl:
    def __init__(self, apps, fan, cleanup):
        self.apps = apps
        self.fan = fan
        fan.paused = apps.empty
        self.owner = None
        self.enabled = False
        self.pending = None
        path = _path(apps.output)
        self.listener = cleanup.enter_context(socket.socket(socket.AF_UNIX))
        self.listener.bind(str(path))
        cleanup.callback(path.unlink, missing_ok=True)
        self.listener.listen(4)
        self.listener.setblocking(False)

    # Called under the fan lock. Only the active tablet gets catalog replies;
    # neither a capture hold nor another subscriber can receive window titles.
    def attach(self, viewer):
        if self.owner:
            self.owner.closed = True
        self.owner = viewer
        self.pending = None
        self.enabled = self.fan.paused
        if self.enabled:
            self._notice()

    def _notice(self):
        if self.enabled and self.owner and not self.owner.closed:
            self.owner.app_notice = struct.pack('>IQ', 0, 7 if self.fan.paused else 6)
            self.fan.lock.notify_all()

    def probe(self, viewer):
        if viewer is self.owner:
            self.enabled = True
            self._notice()

    def post(self, viewer, payload):
        if viewer is self.owner and self.enabled and self.pending is None and viewer.app_reply is None:
            self.pending = payload

    def _pause(self, paused):
        fan = self.fan
        with fan.lock:
            if fan.paused == paused:
                return
            fan.paused = paused
            for viewer in fan.viewers:
                fan.discard(viewer)
            self._notice()
        if not paused:
            fan.request_keyframe()

    def _handle(self, payload):
        try:
            command = json.loads(payload)
            if not isinstance(command, dict):
                raise ValueError
            op, key = command.get('op'), command.get('id')
            if op != 'list' and (not isinstance(key, str) or not key or len(key) > 256):
                raise ValueError
        except (ValueError, RecursionError):
            return b'{"error":"Invalid app request."}'
        error = None
        try:
            if op == 'put':
                if self.apps.is_last(key):
                    if not self.enabled:
                        raise RuntimeError('Bring another window here before returning the last one.')
                    # Stop publishing *before* moving the last window off the
                    # display. Keep the connection alive, not a bare desktop.
                    self._pause(True)
                self.apps.put(key)
            elif op in ('bring', 'launch'):
                self.apps.bring(key, launch=op == 'launch')
            elif op != 'list':
                raise RuntimeError('Unknown app action.')
        except RuntimeError as exc:
            error = str(exc)
        # A real workspace switch or unrelated client is still fatal, even
        # when it occurred while resolving a launch or returning a window.
        self.apps.tick()
        self._pause(self.apps.empty)
        state = self.apps.catalog()
        if error:
            state['error'] = error
        return _encode(state)

    def poll(self):
        with self.fan.lock:
            owner, payload = self.owner, self.pending
            self.pending = None
        if payload is not None and not owner.closed:
            reply = self._handle(payload)
            with self.fan.lock:
                if owner is self.owner and not owner.closed:
                    owner.app_reply = struct.pack('>IQ', len(reply), 6) + reply
                    self.fan.lock.notify_all()
            if self.fan.paused:
                # Let the broker retire the old encoder before a local bring.
                return
        try:
            client, _ = self.listener.accept()
        except BlockingIOError:
            return
        with client:
            client.settimeout(1)
            try:
                payload = _read(client, MAX_REQUEST + 1)
            except (RuntimeError, OSError):
                return
            reply = self._handle(payload)
            with contextlib.suppress(OSError):
                client.sendall(reply + b'\n')
