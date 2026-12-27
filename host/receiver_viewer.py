"""One VIEWER1 connection for the lifetime of one native fleet display."""
import json
import secrets
import select
import socket
import ssl
import struct
import time


# The inherited socketpair carries only fixed-size commands. The native viewer
# independently enforces focus, geometry, permission and single-use clicks.
_COMMAND = struct.Struct('>BHH')
_PICTURE = struct.Struct('>BHHI')
_MAX_PNG = 32 * 1024 * 1024


def _read(sock, size, deadline):
    data = bytearray(size)
    pending = memoryview(data)
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)
        count = sock.recv_into(pending)
        if not count:
            raise EOFError
        pending = pending[count:]
    return data


def _reply(peer, **fields):
    payload = json.dumps(fields, separators=(',', ':')).encode()
    peer.settimeout(8)
    peer.sendall(struct.pack('>I', len(payload)) + payload)


def _serve(peer, viewer):
    token = None
    while True:
        # An idle desktop can remain attached indefinitely. Watch for the
        # native viewer exiting even if the host never sends another request.
        peer.setblocking(False)
        if not peer.pending():
            ready, _, _ = select.select([peer, viewer], [], [])
            if viewer in ready:
                return
        try:
            first = peer.recv(1)
        except ssl.SSLWantReadError:
            continue  # TLS control records, not a partial application message.
        if not first:
            return
        deadline = time.monotonic() + 8
        size = int.from_bytes(first + _read(peer, 3, deadline), 'big')
        if not 0 < size <= 1024:
            _reply(peer, error='Invalid viewer request size')
            return
        try:
            request = json.loads(_read(peer, size, deadline).decode('utf-8'))
        except (ValueError, RecursionError):
            _reply(peer, error='Invalid viewer request')
            continue
        viewer.settimeout(2)
        if request == {'op': 'screenshot'}:
            token = None
            viewer.sendall(_COMMAND.pack(0, 0, 0))
            mode, width, height, length = _PICTURE.unpack(_read(viewer, _PICTURE.size, deadline))
            if not mode:
                _reply(peer, error='No active viewer picture')
                continue
            if mode not in (1, 2) or not 0 < length <= _MAX_PNG:
                return
            token = secrets.token_hex(16)
            _reply(peer, screenshot_id=token, width=width, height=height, clickable=mode == 2)
            peer.sendall(struct.pack('>I', length))
            while length:
                part = _read(viewer, min(length, 65536), deadline)
                peer.sendall(part)
                length -= len(part)
        elif (isinstance(request, dict) and request.get('op') == 'click' and
              request.keys() == {'op', 'screenshot_id', 'x', 'y'}):
            if token is None or request['screenshot_id'] != token:
                _reply(peer, error='Stale viewer screenshot')
                continue
            token = None
            x, y = request['x'], request['y']
            if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
                _reply(peer, error='Invalid screenshot coordinates')
                continue
            viewer.sendall(_COMMAND.pack(1, x, y))
            if _read(viewer, 1, deadline) == b'\x01':
                _reply(peer, ok=True)
            else:
                _reply(peer, error='Viewer screenshot stale or pointer unavailable')
        else:
            _reply(peer, error='Invalid viewer request')


def relay(viewer, client, ticket):
    with viewer:
        try:
            # R follows first presentation and the input offer, if requested.
            viewer.settimeout(25)
            if viewer.recv(1) != b'R':
                return
            with client.channel('VIEWER1', ticket) as peer:
                if _read(peer, 3, time.monotonic() + 8) == b'OK\n':
                    _serve(peer, viewer)
        except (OSError, EOFError, ValueError):
            # Optional channel, including older hosts. Never retry a click or
            # end the independent DATA attachment because this channel failed.
            return
