"""One guest application per authenticated connection, independent of display leases."""
import asyncio
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import socket


_TOKEN = re.compile('[0-9a-f]{32}')
_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff]')
WINDOW_LIMIT = 65536
APP_LIMIT = 524288
LIST_TIMEOUT = 12
LAUNCH_TIMEOUT = 22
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
        self.legacy_device = None
        self.controller = None
        self.minimized = set()
        self.batons = set()
        self.generation = 0

    def status(self):
        viewing = [key for key, window in self.windows.items() if window.visible]
        result = {'state': 'busy' if self.legacy_apps or self.controller else 'agent', 'viewing': viewing}
        if self.owner:
            _, key = self.owner
            window = self.windows.get(key)
            result.update(state='human' if window and window.controlling else 'paused', window_id=key)
        return result

    def _compatible(self, device):
        return ((self.controller is None or self.controller.device == device)
                and (not self.legacy or self.legacy_device == device))

    def _notify(self):
        for window in self.batons:
            window.update()

    def control(self, baton):
        if baton is not self.controller:
            self.controller = baton
            self.generation += 1
            # A third observer still sees Busy, but a delayed Take aimed at
            # the previous controller must not preempt the new one.
            for window in self.batons:
                window.update(reply=True)

    def inventory(self, raw):
        # Older brokers don't accept --restore. Only send it for a capability
        # the guest advertised as minimized; the guest rechecks the actual HWND.
        items = parse_windows(raw)
        self.minimized = {w['id'] for w in items if re.match(r'^(?:\[Desktop \d+\] )?\[Minimized\] ', w['title'])}
        return items

    @contextmanager
    def legacy_input(self, device=None, *, app=False):
        # Older routes cannot negotiate a pause. Their explicitly requested
        # input must disconnect before another Windows node can take the seat.
        if self.owner or (app and self.writing) or not self._compatible(device):
            raise PermissionError
        self.legacy_device = device
        self.legacy += 1
        self._notify()
        if app:
            self.generation += 1
            self.legacy_apps += 1
        try:
            yield
        finally:
            self.legacy -= 1
            if app:
                self.legacy_apps -= 1
            if not self.legacy:
                self.legacy_device = None
                self._notify()

    @contextmanager
    def launch(self, device):
        # Opening another app alongside ordinary viewers is allowed, but it
        # can change focus. Never queue it behind an agent action or takeover.
        if self.owner or self.writing or not self._compatible(device):
            raise PermissionError
        self.writing = True
        self.generation += 1
        try:
            yield
        finally:
            # Discard agent handles acquired during startup, too.
            self.generation += 1
            self.finish_write()

    def finish_write(self):
        self.writing = False
        self._notify()

    def continue_interrupted(self, device, token):
        # Closing the guest window itself can make reattaching impossible.
        # Only that same viewer node may hand back the exact suspended claim.
        if self.owner != (device, token) or token in self.windows:
            raise PermissionError
        self.owner = None
        self._notify()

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


class WindowBaton:
    """An APPS3 channel on a verified node. All mutations run on the service loop.

    Only an explicit, current-epoch Take selects this connection. A second
    window on the same node is a separate contender, never another owner.
    """

    def __init__(self, seat, device):
        self.seat = seat
        self.device = device
        self.changed = asyncio.Event()
        self.epoch = 0
        self.state = None
        self.armed = False

    @contextmanager
    def join(self, release):
        seat = self.seat
        self.release = release
        seat.batons.add(self)
        self.update()
        try:
            yield
        finally:
            if seat.controller is self:
                seat.control(None)
            seat.batons.remove(self)

    def available(self):
        return (self.seat.controller is None and not self.seat.owner and not self.seat.writing
                and self.seat._compatible(self.device))

    def update(self, *, reply=False):
        state = 1 if self.seat.controller is self else 0 if self.available() else 3
        if state == self.state and not reply:
            return
        if self.state == 1 and state != 1:
            # Do not wait on a slow viewer or on its next input packet to
            # revoke selection and release every held key and mouse button.
            self.armed = False
            self.release()
        self.state = state
        self.epoch += 1
        self.changed.set()

    def command(self, epoch, action):
        """Return true only at the first ACK of a published ownership grant."""
        if action not in (0, 1, 2):
            raise PermissionError
        if epoch != self.epoch or self.changed.is_set():
            return False
        if action == 2:
            # The viewer has consumed this exact grant. Old input still in
            # flight on the same stream before this barrier cannot be replayed.
            if self.state == 1 and not self.armed:
                self.armed = True
                return True
        elif action == 1:
            if not self.seat.owner and not self.seat.writing and (
                    not self.seat.legacy or self.seat.legacy_device == self.device):
                self.seat.control(self)
            elif self.state != 1:
                self.update(reply=True)
        elif self.state == 1:
            self.seat.control(None)
        else:
            self.update(reply=True)
        return False


class _LiveWindow:
    def __init__(self, seat, key):
        self.seat, self.key = seat, key
        self.visible = self.controlling = False

    def state(self):
        self.visible = True
        if self.seat.owner == self.key:
            return 1 if self.controlling else 2
        return 3 if self.seat.owner or self.seat.legacy or self.seat.controller else 0

    def change(self, take):
        seat = self.seat
        if take:
            if seat.writing or seat.legacy or seat.controller or seat.owner not in (None, self.key):
                return 3
            if seat.owner is None:
                seat.generation += 1
                seat.owner = self.key
            self.controlling = True
        elif seat.owner == self.key:
            self.controlling = False
            seat.owner = None
        seat._notify()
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


def _app(fields):
    item = dict(fields)
    if len(fields) != 2 or item.keys() != {'id', 'name'}:
        raise ValueError('Expected exactly one id and name')
    token, name = item['id'], item['name']
    if (not isinstance(token, str) or not _TOKEN.fullmatch(token)
            or not isinstance(name, str) or not 1 <= len(name) <= 256 or _CONTROL.search(name)):
        raise ValueError('Invalid guest application')
    return item


def _parse_list(raw, entry, limit, count):
    """Validate the entire guest response, including its single LF terminator."""
    if not isinstance(raw, bytes) or len(raw) > limit or not raw.endswith(b']\n'):
        raise ValueError('Expected a bounded guest list')
    try:
        text = raw.decode('utf-8')
        items = json.loads(text, object_pairs_hook=entry)
    except RecursionError:
        raise ValueError('Invalid guest list') from None
    if (not isinstance(items, list) or len(items) > count
            or not all(isinstance(item, dict) for item in items)
            or len({item['id'] for item in items}) != len(items)):
        raise ValueError('Expected distinct guest IDs')
    # Allow different JSON string escapes from native serializers, but no
    # whitespace outside strings except the terminator (including extra lines).
    for match in re.finditer(r'"(?:[^"\\]++|\\.)*"|[ \t\r\n]', text):
        if text[match.start()] != '"' and match.end() != len(text):
            raise ValueError('Expected compact guest list')
    return items


def parse_windows(raw: bytes) -> list[dict]:
    return _parse_list(raw, _window, WINDOW_LIMIT, 128)


def parse_apps(raw: bytes) -> list[dict]:
    return _parse_list(raw, _app, APP_LIMIT, 2048)


def launch_command(alias, token=None):
    """An installed launcher is not a window, command line or input grant."""
    from remote_shell import ssh

    program = 'screenferry-accessibility.exe'
    if token is None:
        return ssh(alias, program, '--list-apps')
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError('Expected a guest application ID')
    return ssh(alias, program, '--launch-app', token)


def guest_command(target, alias, args, *, nv12=False, bgra=False, regions=False):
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
        if regions:
            mode = '--window-regions'
        elif bgra:
            mode = '--window-bgra'
        elif nv12:
            mode = '--window-nv12'
    return receiver.ssh(alias, program, mode, *args)


async def _disconnected(valid):
    while valid():
        await asyncio.sleep(.1)


async def _query(writer, command, valid, parse, limit, timeout):
    """Forward one complete successful reply, never input or diagnostic output."""
    import fleet_vm

    async def reply():
        raw = await source.readline()
        if await source.read(1) or await proc.wait() or not valid():
            return
        parse(raw)
        writer.write(raw)
        await writer.drain()

    local, child = socket.socketpair()
    proc = None
    with child:
        source, sink = await asyncio.open_unix_connection(sock=local, limit=limit)
        try:
            if not valid():
                return
            async with asyncio.timeout(timeout):
                proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL,
                                                            stdout=child, stderr=asyncio.subprocess.DEVNULL)
                child.close()  # EOF now depends only on the guest.
                await fleet_vm._race(_disconnected(valid), reply())
        finally:
            sink.close()
            if proc is not None:
                await fleet_vm._stop(proc)


async def serve_launch(writer, alias, valid, seat, device, token=None):
    try:
        command = launch_command(alias, token)
    except ValueError:
        raise PermissionError from None
    if token is None:
        await _query(writer, command, valid, parse_apps, APP_LIMIT, LIST_TIMEOUT)
    else:
        with seat.launch(device):
            await _query(writer, command, valid, parse_windows, WINDOW_LIMIT, LAUNCH_TIMEOUT)


async def serve(reader, writer, target, alias, args, valid, *, live=None, baton=None, inventory=None):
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
    if not args:
        return await _query(writer, command, valid, inventory or parse_windows, WINDOW_LIMIT, LIST_TIMEOUT)
    flags = await fleet_vm._greeting(reader, target, eligible=offload)
    if '--text-clarity' in flags:
        # Only switch the wire when both the filter and the signed-in
        # broker can carry the original RGB pixels. Never upsample NV12.
        from remote_shell import ssh
        if not (pinned and valid() and await fleet_vm._supports([_FILTER, '--probe-text-clarity'], b'AVC444')):
            flags.clear()
        elif (valid() and await fleet_vm._supports([_FILTER, '--probe-window-regions'], b'REGIONS')
              and valid() and await fleet_vm._supports(
                  ssh(alias, 'screenferry-accessibility.exe', '--window-region-codecs'), b'REGIONS')):
            command = guest_command(target, alias, args, regions=True)
        elif valid() and await fleet_vm._supports(
                ssh(alias, 'screenferry-accessibility.exe', '--window-codecs'), b'BGRA'):
            command = guest_command(target, alias, args, bgra=True)
        else:
            flags.clear()
    filtered = offload or '--text-clarity' in flags
    # Finish the local capability check before opening the input channel.
    # The broker itself negotiates in-band; never start SSH on a mouse press.
    click_receipts = baton is not None and target == 'windows' and bool(int(args[1]) & fleet_vm.BITS['mouse'])
    if click_receipts and filtered and valid():
        click_receipts = await fleet_vm._supports([_FILTER, '--probe-click-receipts'], b'CLICKS')
    if baton and baton.available() and args[0] in baton.seat.minimized:
        command[-1] += ' --restore'
    async def supports_fit():
        from remote_shell import ssh
        return await fleet_vm._supports(ssh(alias, 'screenferry-accessibility.exe', '--window-fit'), b'FIT')


    if not valid():
        return
    # As in serve_vm, a socketpair lets us discard a flooding guest's output
    # and reap SSH without waiting on a paused subprocess stdout transport.
    local, child = socket.socketpair()
    source, sink = await asyncio.open_unix_connection(sock=local, limit=WINDOW_LIMIT)
    proc = encoder = None
    try:
        with child:
            if filtered:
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
        # SFI2 still requires explicit selection within the requested mask.
        # No external input, QEMU feedback or display presentation callback.
        job = fleet_vm._session(reader, writer, source, sink, valid, int(args[1]),
                                extra_input=None, adaptive=False, presented=None, allow_hevc='--hevc' in flags,
                                low_bandwidth='--low-bandwidth' in flags, allow_444='--text-clarity' in flags,
                                live=live, baton=baton, wide=target == 'windows',
                                click_receipts=click_receipts,
                                fit_probe=supports_fit if baton and target == 'windows' else None)
        # SSH also owns a copy of child for input, so the encoder exiting
        # won't necessarily produce EOF on source. Revoke both together.
        if encoder is not None:
            await fleet_vm._race(_disconnected(valid), job, encoder.wait())
            if baton and valid() and encoder.returncode is not None:
                logging.warning('Window filter ended: exit=%s guest=%s', encoder.returncode, proc.returncode)
        else:
            await fleet_vm._race(_disconnected(valid), job)
    except (ValueError, OSError, asyncio.IncompleteReadError) as exc:
        if baton and valid():
            logging.warning('App stream ended: error=%s guest=%s filter=%s eof=%s',
                            type(exc).__name__, proc.returncode if proc else None,
                            encoder.returncode if encoder else None, source.at_eof())
        raise
    finally:
        # EOF ends this guest's input ownership even before its first frame.
        sink.close()
        # Service shutdown can cancel a session already reaping its guests
        # after a revocation. Join those children before returning the seat.
        stopping = asyncio.gather(*(fleet_vm._stop(p) for p in (proc, encoder) if p is not None))
        try:
            await asyncio.shield(stopping)
        finally:
            await stopping
