"""Explicit one-item clipboard transfers to and from mapped Windows guests.

Nothing watches either clipboard: each call moves one item on request.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import struct
import subprocess as sp
import tomllib

import clipferry_linux as linux
import clipferry_transfer as binary
from remote_shell import ssh, validate_host

PASTE_LIMIT = 1 << 20
# LOCKED also covers an unlocked session on the saver or a secure prompt.
DESKTOP_HINT = 'Return to the Windows desktop. Dismiss the screen saver or unlock if needed.'


@dataclass(frozen=True)
class Route:
    host: str
    domain: str
    alias: str

    def __post_init__(self):
        validate_host(self.host)
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}', self.domain):
            raise ValueError('Expected a VM domain name or fleet workspace ID.')
        validate_host(self.alias)


def _config():
    path = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'screenferry/clipboard.toml'
    try:
        with path.open('rb') as source:
            return tomllib.load(source)
    except FileNotFoundError:
        return {}


def routes():
    """Snapshot exact destinations for selection without probing them."""
    for host, guests in _config().items():
        if not isinstance(guests, dict):
            continue
        for domain, alias in guests.items():
            try:
                yield Route(host, domain, alias)
            except ValueError:
                continue


def clipboard_guest(host, domain):
    """The guest SSH principal is never inferred from the host or VM name."""
    guests = _config().get(host, {})
    if not isinstance(guests, dict):
        raise ValueError('Expected a table of VM names and guest SSH aliases.')
    if domain not in guests:
        return None
    return Route(host, domain, guests[domain])


def _current(route):
    # A long-lived viewer must neither keep a revoked destination nor follow a remap.
    return isinstance(route, Route) and clipboard_guest(route.host, route.domain) == route


def clipboard_status(route):
    """Probe the same guest, SSH principal and interactive broker as the write."""
    try:
        if not _current(route):
            return b'u'
        result = sp.run(ssh(route.alias, 'screenferry-accessibility', '--clipboard-check'),
                        stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=10)
    except (OSError, ValueError, sp.TimeoutExpired):
        return b'u'
    # A greeting, old broker, partial reply or SSH error is not a capability.
    return {(0, b'READY\n'): b'r', (1, b'LOCKED\n'): b'l', (1, b'BUSY\n'): b'b'}.get(
        (result.returncode, result.stdout.replace(b'\r\n', b'\n')), b'u')


def read_clipboard(route) -> tuple[bytes, bytes | None]:
    """Read the guest clipboard once.

    Return (b'r', utf8_bytes), or a refusal: b'l' locked, b'b' busy, b'e' empty,
    b't' too large or not transferable, b'u' unavailable.
    """
    try:
        if not _current(route):
            return b'u', None
        result = sp.run(ssh(route.alias, 'screenferry-accessibility', '--clipboard-read'),
                        stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE, timeout=10)
    except (OSError, ValueError, sp.TimeoutExpired):
        return b'u', None
    if result.returncode != 0:
        # SSH can print its own warnings first. The broker's refusal is the last line.
        refusals = {b'LOCKED': b'l', b'BUSY': b'b', b'EMPTY': b'e', b'TOO_LARGE': b't'}
        last = (result.stderr.splitlines() or [b''])[-1]
        return refusals.get(last, b'u') if result.returncode == 1 else b'u', None
    data = result.stdout
    if not data:
        return b'e', None
    if len(data) > PASTE_LIMIT or b'\0' in data:
        return b't', None
    try:
        data.decode('utf-8')
    except UnicodeDecodeError:
        return b't', None
    return b'r', data


def read_text(route) -> bytes | None:
    """The guest's clipboard text as UTF-8, or None for any refusal."""
    return read_clipboard(route)[1]


def copy_text(route, data):
    if not isinstance(data, bytes) or not data or len(data) > PASTE_LIMIT or b'\0' in data:
        return False
    try:
        data.decode('utf-8')
        if not _current(route):
            return False
        result = sp.run(ssh(route.alias, 'screenferry-accessibility', '--clipboard'),
                        input=data, stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=10)
    except (OSError, ValueError, sp.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout in (b'OK\n', b'OK\r\n')


PNG_LENGTH = struct.Struct('<I')


def _png_ready(status):
    if status != b'r':
        raise RuntimeError({
            b'l': DESKTOP_HINT,
            b'b': 'Windows clipboard is busy or changed during this offer.',
            b'd': 'The Windows receiver declined or did not accept the PNG.',
            b'e': 'The Windows clipboard does not offer a PNG. Copy a PNG image there first.',
            b't': 'The Windows clipboard PNG is invalid or over 32 MiB.',
        }.get(status, 'Windows PNG clipboard unavailable. Check the guest mapping and broker version.'))


@contextmanager
def _png_connection(route, command):
    if not _current(route):
        raise RuntimeError('The Windows guest is not mapped to this destination.')
    deadline = linux.now() + 50
    with sp.Popen(ssh(route.alias, 'screenferry-accessibility', command),
                  stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL) as link:
        try:
            os.set_blocking(link.stdin.fileno(), False)
            yield link, deadline
            if binary.read_chunk(link.stdout.fileno(), 1, deadline) or link.wait(timeout=max(0, deadline - linux.now())):
                raise RuntimeError('Windows PNG transfer not confirmed. Check the guest before retrying.')
        finally:
            if link.poll() is None:
                link.kill()


def send_png(route):
    if not _current(route):
        raise RuntimeError('The Windows guest is not mapped to this destination.')
    data = binary.read_png()
    with _png_connection(route, '--clipboard-png') as (link, deadline):
        out, incoming = link.stdin.fileno(), link.stdout.fileno()
        binary.write_all(out, PNG_LENGTH.pack(len(data)), deadline)
        _png_ready(binary.read_chunk(incoming, 1, deadline))
        if not _current(route):
            raise RuntimeError('The Windows guest mapping changed. Nothing sent.')
        binary.write_all(out, data, deadline)
        link.stdin.close()
        _png_ready(binary.read_chunk(incoming, 1, deadline))
    return 'Copied one PNG to the Windows clipboard.'


def receive_png(route):
    with _png_connection(route, '--clipboard-png-read') as (link, deadline):
        link.stdin.close()
        incoming = link.stdout.fileno()
        _png_ready(binary.read_chunk(incoming, 1, deadline))
        size, = PNG_LENGTH.unpack(linux.read_exact(incoming, PNG_LENGTH.size, deadline))
        if not 0 < size <= binary.LIMITS[binary.PNG]:
            raise ValueError('The Windows clipboard PNG is invalid or over 32 MiB.')
        data = binary.read_payload(incoming, size, deadline)
    if not _current(route):
        raise RuntimeError('The Windows guest mapping changed. Nothing copied.')
    binary.write_png(data)
    return 'Copied one PNG from the Windows clipboard.'
