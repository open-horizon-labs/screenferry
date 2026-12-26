"""Send one text offer via the same user's fluxd. No subscription or clipboard reads."""

import json
import os
import re
import socket
import struct
from contextlib import contextmanager

MAX_TEXT = 256 << 10


@contextmanager
def _connect():
    uid = os.getuid()
    runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{uid}'
    path = os.environ.get('FLUX_SOCKET') or os.path.join(runtime, 'flux', 'fluxd.sock')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(path)
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII'))
        if struct.unpack('iII', creds)[1] != uid:
            raise RuntimeError('Flux is not running as this user.')
        with sock.makefile('rwb') as stream:
            yield stream


def _call(stream, number, method, **params):
    request = {'id': number, 'method': method, 'params': params}
    stream.write(json.dumps(request, ensure_ascii=False).encode() + b'\n')
    stream.flush()
    line = stream.readline(64 << 20)  # fluxd client frame limit
    if not line.endswith(b'\n'):
        raise RuntimeError('Incomplete Flux reply.')
    try:
        reply = json.loads(line)
    except (ValueError, RecursionError):
        raise RuntimeError('Invalid Flux reply.') from None
    # Neither state nor an RPC error is safe to print.
    if (not isinstance(reply, dict) or type(reply.get('id')) is not int or reply['id'] != number
            or 'error' in reply or not isinstance(reply.get('result'), dict)):
        raise RuntimeError('Flux request failed.')
    return reply['result']


def _supports_offers(version, daemon=False):
    # Both changes landed AFTER v0.20.2. The iOS build still reports the last
    # release tag, so require its simultaneous opt-in push registration too.
    if not isinstance(version, str):
        return False
    match = re.fullmatch(r'v?(\d{1,5})\.(\d{1,5})\.(\d{1,5})(?:-(\d{1,6})-g[0-9a-f]+)?', version)
    if not match:
        return False
    release = tuple(map(int, match.group(1, 2, 3)))
    return release > (0, 20, 2) or (release == (0, 20, 2) and (not daemon or int(match[4] or 0) >= 4))


def _peers(stream):
    # State is Flux's only device listing. Never return or cache its other data.
    state = _call(stream, 1, 'state')
    local = state.get('self')
    if not isinstance(local, dict) or not _supports_offers(local.get('version'), daemon=True):
        raise RuntimeError('This Flux daemon does not support explicit clipboard offers.')
    devices = state.get('devices')
    settings = state.get('settings')
    if not isinstance(devices, list) or not isinstance(settings, dict):
        raise RuntimeError('Invalid Flux device list.')
    rules = settings.get('deviceRules') or {}
    if not isinstance(rules, dict):
        raise RuntimeError('Invalid Flux device rules.')
    ids = set()
    names = set()
    for dev in devices:
        if not isinstance(dev, dict) or not isinstance(dev.get('name'), str):
            raise RuntimeError('Invalid Flux device.')
        key = dev.get('id')
        if not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{32,38}', key) or key in ids:
            raise RuntimeError('Invalid or duplicate Flux device ID.')
        ids.add(key)
        names.add(dev['name'].casefold())

    peers = {}
    for dev in devices:
        key = dev['id']
        fingerprint = dev.get('fingerprint')
        paired = dev.get('pairedAt')
        policy = rules.get(key, {})
        # fluxd also accepts names. Never pass a key that could select an alias.
        if (key.casefold() in names or dev.get('paired') is not True or dev.get('pairState') != 'paired'
                or not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9A-F]{16}', fingerprint)
                or not isinstance(paired, str) or not paired or dev.get('oldApp') is not False
                or dev.get('app') != 'ios' or not _supports_offers(dev.get('appVersion'))
                or dev.get('pushReady') is not True or type(dev.get('online')) is not bool
                or not isinstance(dev.get('plugins'), list) or 'clipboard' not in dev['plugins']
                or not isinstance(policy, dict) or policy.get('clipboard', True) is not True):
            continue
        handle = f'{key}:{fingerprint}:{paired}'
        status = 'online' if dev['online'] else 'offline, queue up to 15 min'
        peers[handle] = (key, f"{dev['name']} · {fingerprint} · {status}")
    return peers


def destinations() -> list[tuple[str, str]]:
    with _connect() as stream:
        return [(handle, label) for handle, (_, label) in _peers(stream).items()]


def send(device_id: str, data: bytes) -> str:
    # Empty clipboard.send makes fluxd read its own live clipboard instead.
    if not isinstance(device_id, str) or not device_id:
        raise ValueError('Choose a Flux device.')
    if not isinstance(data, bytes) or not data or len(data) > MAX_TEXT or b'\0' in data:
        raise ValueError('Flux requires nonempty text up to 256 KiB without NUL.')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('Flux requires UTF-8 text.') from None
    with _connect() as stream:
        # Recheck on the sending connection. The daemon has no atomic
        # fingerprint predicate; never reconnect or retry a failed send.
        peer = _peers(stream).get(device_id)
        if peer is None:
            raise ValueError('Flux pairing or availability changed. Choose the device again.')
        result = _call(stream, 2, 'clipboard.send', device=peer[0], text=text)
    if result.get('ok') is not True or type(result.get('queued')) is not bool:
        raise RuntimeError('Flux send status unknown. Check the receiving device.')
    if result['queued']:
        return 'Queued in Flux for up to 15 minutes. Delivery not confirmed.'
    return 'Sent to Flux. Delivery not confirmed. Tap Copy on the receiving device.'
