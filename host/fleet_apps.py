"""One guest application per authenticated connection, independent of display leases."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import socket


_TOKEN = re.compile('[0-9a-f]{32}')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff]')
_LIMIT = 65536
_FILTER = Path(__file__).resolve().parents[1] / 'build/screenferry-window-filter'


class LiveControl:
    """One authority per guest seat, not per ACCESS1 process or window.

    Native actions (including foreground changes) can cross window boundaries.
    Claims are synchronous on the service event loop. Never queue a mutation
    to run after a handback or infer handback from a dead transport.
    """

    def __init__(self):
        self.windows = {}
        self.owner = None
        self.writing = False
        self.legacy = 0
        self.legacy_apps = 0
        self.generation = 0

    def status(self):
        viewing = [key for key, window in self.windows.items() if window.visible]
        result = {'state': 'busy' if self.legacy_apps else 'agent', 'viewing': viewing}
        if self.owner:
            _, key = self.owner
            window = self.windows.get(key)
            result.update(state='human' if window and window.controlling else 'paused', window_id=key)
        return result

    @contextmanager
    def legacy_input(self, *, app=False):
        # Older app, display and auxiliary HID routes cannot negotiate a pause.
        # Preserve their existing coexistence, but never mix them with takeover.
        if self.owner or (app and self.writing):
            raise PermissionError
        self.legacy += 1
        if app:
            self.generation += 1
            self.legacy_apps += 1
        try:
            yield
        finally:
            self.legacy -= 1
            if app:
                self.legacy_apps -= 1

    def continue_interrupted(self, device, token):
        # Closing the guest window itself can make reattaching impossible.
        # Only that same viewer node may hand back the exact suspended claim.
        if self.owner != (device, token) or token in self.windows:
            raise PermissionError
        self.owner = None

    @contextmanager
    def attach(self, device, token):
        if (not _TOKEN.fullmatch(token) or token in self.windows
                or (self.owner and self.owner[1] == token and self.owner[0] != device)):
            raise PermissionError
        window = self.windows[token] = _LiveWindow(self, (device, token))
        try:
            yield window
        finally:
            # Keep only the authenticated node and exact window on interruption.
            # A replacement starts view-only even on the very same node.
            del self.windows[token]


class _LiveWindow:
    def __init__(self, seat, key):
        self.seat, self.key = seat, key
        self.visible = self.controlling = False

    def state(self):
        self.visible = True
        if self.seat.owner == self.key:
            return 1 if self.controlling else 2
        return 3 if self.seat.owner or self.seat.legacy else 0

    def change(self, take):
        seat = self.seat
        if take:
            if seat.writing or seat.legacy or seat.owner not in (None, self.key):
                return 3
            if seat.owner is None:
                seat.generation += 1
                seat.owner = self.key
            self.controlling = True
        elif seat.owner == self.key:
            self.controlling = False
            seat.owner = None
        return self.state()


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


def guest_command(target, alias, args, *, nv12=False, bgra=False):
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
    mode = '--window'
    if target == 'windows':
        mode = '--window-bgra' if bgra else '--window-nv12' if nv12 else '--window'
    return receiver.ssh(alias, program, mode, *args)


async def _list(source, proc, writer, valid):
    async with asyncio.timeout(12):
        raw = await source.readline()
        parse_windows(raw)
        if await source.read(1) or await proc.wait() or not valid():
            return
        writer.write(raw)
        await writer.drain()


async def serve(reader, writer, target, alias, args, valid, *, live=None):
    # Keep the shared parser independent of host and platform dependencies.
    import fleet_vm

    try:
        # Only the operator can designate a local guest for uncompressed frames.
        # Direct SSH, listing, macOS and all other aliases keep the original wire.
        pinned = (bool(args) and target == 'windows' and alias == os.getenv('SCREENFERRY_NV12_GUEST')
                  and os.access(_FILTER, os.X_OK))
        offload = pinned and bool(os.getenv('SCREENFERRY_ENCODER'))
        command = guest_command(target, alias, args, nv12=offload)
    except ValueError:
        raise PermissionError from None
    if args:
        flags = await fleet_vm._greeting(reader, target, eligible=offload)
        if '--text-clarity' in flags:
            # Only switch the wire when both the filter and the signed-in
            # broker can carry the original RGB pixels. Never upsample NV12.
            from remote_shell import ssh
            if (pinned and valid() and await fleet_vm._supports([_FILTER, '--probe-text-clarity'], b'AVC444')
                    and valid() and await fleet_vm._supports(
                        ssh(alias, 'screenferry-accessibility.exe', '--window-codecs'), b'BGRA')):
                command = guest_command(target, alias, args, bgra=True)
            else:
                flags.clear()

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
            if offload or (args and '--text-clarity' in flags):
                # Input still goes straight to SSH. Never expose raw pixels to
                # the viewer or buffer them in the asyncio event loop.
                raw, capture = socket.socketpair()
                with raw, capture:
                    encoder = await asyncio.create_subprocess_exec(_FILTER, *flags, stdin=raw, stdout=child)
                    proc = await asyncio.create_subprocess_exec(*command, stdin=child, stdout=capture,
                                                                stderr=asyncio.subprocess.DEVNULL)
            else:
                proc = await asyncio.create_subprocess_exec(*command, stdin=child, stdout=child,
                                                            stderr=asyncio.subprocess.DEVNULL)
        if args:
            # SFI2 still requires explicit selection within the requested mask.
            # No external input, QEMU feedback or display presentation callback.
            job = fleet_vm._session(reader, writer, source, sink, valid, int(args[1]),
                                    extra_input=None, adaptive=False, presented=None, allow_hevc='--hevc' in flags,
                                    low_bandwidth='--low-bandwidth' in flags, allow_444='--text-clarity' in flags,
                                    live=live)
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
