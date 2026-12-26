"""One guest application per authenticated connection, independent of display leases."""
import asyncio
import json
import re
import socket
import struct


_TOKEN = re.compile('[0-9a-f]{32}')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff]')
_LIMIT = 65536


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


def guest_command(target, alias, args):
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
    return receiver.ssh(alias, program, '--window', *args)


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
        command = guest_command(target, alias, args)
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
    with child:
        source, sink = await asyncio.open_unix_connection(sock=local, limit=_LIMIT)
        try:
            proc = await asyncio.create_subprocess_exec(*command, stdin=child, stdout=child,
                                                        stderr=asyncio.subprocess.DEVNULL)
        except BaseException:
            sink.close()
            raise
    try:
        if args:
            # SFI2 still requires explicit selection within the requested mask.
            # No external input, QEMU feedback or display presentation callback.
            job = fleet_vm._session(reader, writer, source, sink, valid, int(args[1]),
                                    extra_input=None, adaptive=False, presented=None)
        else:
            sink.write_eof()
            job = _list(source, proc, writer, valid)
        await fleet_vm._race(disconnected(), job)
    finally:
        # EOF ends this guest's input ownership even before its first frame.
        sink.close()
        await fleet_vm._stop(proc)
