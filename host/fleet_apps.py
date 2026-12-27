"""One guest application per authenticated connection, independent of display leases."""
import asyncio
import json
import os
from pathlib import Path
import re
import socket
import struct


_TOKEN = re.compile('[0-9a-f]{32}')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff]')
_LIMIT = 65536
_FILTER = Path(__file__).resolve().parents[1] / 'build/screenferry-window-filter'


def _window(fields):
    item = dict(fields)
    if len(fields) != 3 or item.keys() != {'id', 'app', 'title'}:
        raise ValueError('Expected exactly one id, app and title')
    token, app, title = item['id'], item['app'], item['title']
    if (not isinstance(token, str) or not _TOKEN.fullmatch(token)
            or not isinstance(app, str) or not 1 <= len(app) <= 160 or _CONTROL.search(app)
            or not isinstance(title, str) or len(title) > 512 or _CONTROL.search(title)):
        raise ValueError('Invalid guest window')
    return item


def parse_windows(raw: bytes) -> list[dict]:
    """Validate the entire guest response, including its single LF terminator."""
    if not isinstance(raw, bytes) or len(raw) > _LIMIT or not raw.endswith(b']\n'):
        raise ValueError('Expected a bounded window list')
    try:
        text = raw.decode('utf-8')
        windows = json.loads(text, object_pairs_hook=_window)
    except RecursionError:
        raise ValueError('Invalid window list') from None
    if (not isinstance(windows, list) or len(windows) > 128
            or not all(isinstance(w, dict) for w in windows)
            or len({w['id'] for w in windows}) != len(windows)):
        raise ValueError('Expected distinct guest windows')
    # Allow different JSON string escapes from native serializers, but no
    # whitespace outside strings except the terminator (including extra lines).
    for match in re.finditer(r'"(?:[^"\\]++|\\.)*"|[ \t\r\n]', text):
        if text[match.start()] != '"' and match.end() != len(text):
            raise ValueError('Expected compact window list')
    return windows


def guest_command(target, alias, args, *, nv12=False):
    """Build the same fixed guest command for direct SSH and APPS1."""
    import receiver

    if target == 'windows':
        program = 'screenferry-accessibility.exe'
    elif target == 'macos':
        program = receiver.SERVE
    else:
        raise ValueError('Expected a Windows or macOS guest')
    if args == []:
        return receiver.ssh(alias, program, '--list-windows')
    if (not isinstance(args, list) or len(args) != 2 or not isinstance(args[0], str)
            or not _TOKEN.fullmatch(args[0]) or args[1] not in ('0', '1', '2', '3')):
        raise ValueError('Expected a guest window ID and an explicit input mask')
    return receiver.ssh(alias, program, '--window-nv12' if nv12 and target == 'windows' else '--window', *args)


async def _list(source, proc, writer, valid):
    async with asyncio.timeout(12):
        raw = await source.readline()
        parse_windows(raw)
        if await source.read(1) or await proc.wait() or not valid():
            return
        writer.write(raw)
        await writer.drain()


async def serve(reader, writer, target, alias, args, valid):
    # Keep the shared parser independent of host and platform dependencies.
    import fleet_vm

    try:
        # Only the operator can designate a local guest for uncompressed frames.
        # Direct SSH, listing, macOS and all other aliases keep the original wire.
        offload = bool(args and target == 'windows' and os.getenv('SCREENFERRY_ENCODER')
                       and alias == os.getenv('SCREENFERRY_NV12_GUEST') and os.access(_FILTER, os.X_OK))
        command = guest_command(target, alias, args, nv12=offload)
    except ValueError:
        raise PermissionError from None
    if args:
        async with asyncio.timeout(15):
            version, w, h = struct.unpack('>BHH', await reader.readexactly(5))
            if version != 6 or not (320 <= w <= 16384 and 240 <= h <= 16384):
                raise ValueError('Expected DCS6 greeting')

    async def disconnected():
        # A peer can leave while the guest is still starting or not drawing.
        while valid():
            await asyncio.sleep(.1)

    if not valid():
        return
    # As in serve_vm, a socketpair lets us discard a flooding guest's output
    # and reap SSH without waiting on a paused subprocess stdout transport.
    local, child = socket.socketpair()
    source, sink = await asyncio.open_unix_connection(sock=local, limit=_LIMIT)
    proc = encoder = None
    try:
        with child:
            if offload:
                # Input still goes straight to SSH. Never expose raw pixels to
                # the viewer or buffer them in the asyncio event loop.
                raw, capture = socket.socketpair()
                with raw, capture:
                    encoder = await asyncio.create_subprocess_exec(_FILTER, stdin=raw, stdout=child)
                    proc = await asyncio.create_subprocess_exec(*command, stdin=child, stdout=capture,
                                                                stderr=asyncio.subprocess.DEVNULL)
            else:
                proc = await asyncio.create_subprocess_exec(*command, stdin=child, stdout=child,
                                                            stderr=asyncio.subprocess.DEVNULL)
        if args:
            # SFI2 still requires explicit selection within the requested mask.
            # No external input, QEMU feedback or display presentation callback.
            job = fleet_vm._session(reader, writer, source, sink, valid, int(args[1]),
                                    extra_input=None, adaptive=False, presented=None)
        else:
            sink.write_eof()
            job = _list(source, proc, writer, valid)
        # SSH also owns a copy of child for input, so the encoder exiting
        # won't necessarily produce EOF on source. Revoke both together.
        if encoder is not None:
            await fleet_vm._race(disconnected(), job, encoder.wait())
        else:
            await fleet_vm._race(disconnected(), job)
    finally:
        # EOF ends this guest's input ownership even before its first frame.
        sink.close()
        await asyncio.gather(*(fleet_vm._stop(p) for p in (proc, encoder) if p is not None))
