"""Standalone fleet input relays and the POINTER1 mouse/trackpad sender.

Each stream carries one server-selected role and a heartbeat. Only the server
chooses the output and issues DCS6 arm/disarm records.
"""

import argparse
import asyncio
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import re
import select
import signal
import socket
import struct
import sys
import time

from fleet_client import paired, read_profile
from fleet_config import DEVICE, TARGETS
from fleet_roles import Session
import fleet_workspace
from ipad_input import KEY_CODES


_MASK = {'mouse': 2, 'trackpad': 4}
_EVENT = struct.Struct('!BHHh')
_HEARTBEAT = _EVENT.pack(255, 0, 0, 0)
_TIMEOUT = 3


def _linux_channel(pin, output, session, role):
    from ipad_input import open_channel
    env = fleet_workspace.discover(pin)
    return open_channel(env, output, session.device_id, session.generation, (role,))


def _pointer_only(record):
    action, x, y, steps = _EVENT.unpack(record)
    if action == 4:
        return x == y == steps == 0
    if action in (3, 10):
        return 0 < abs(steps) <= 16
    return action in (0, 1, 2, 8, 9) and steps == 0


def _keyboard_only(record):
    action, x, y, usage = struct.unpack('!BHHH', record)
    return action in (17, 18) and x == y == 0 and usage in KEY_CODES


def _valid_source(session, role, output):
    return (isinstance(session, Session) and session.channel in ('default', role)
            and isinstance(session.workspace_id, str)
            and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', session.workspace_id)
            and isinstance(session.session_id, str) and session.session_id
            and session.session_id.strip() == session.session_id
            and isinstance(session.device_id, str) and DEVICE.fullmatch(session.device_id)
            and type(session.generation) is int and 0 < session.generation < 2**64
            and isinstance(output, str) and re.fullmatch('SCREENFERRY-(IPAD|ANDROID)-[0-9a-f]{16}', output))


async def serve_pointer(reader, writer, session, role, output, valid, *, pin=None, vm=None, target='linux'):
    await _serve_input(reader, writer, session, role, output, valid, _MASK.get(role), _pointer_only,
                       pin=pin, vm=vm, target=target)


async def serve_keyboard(reader, writer, session, output, valid, *, pin=None, vm=None, target='linux'):
    await _serve_input(reader, writer, session, 'keyboard', output, valid, 1, _keyboard_only,
                       pin=pin, vm=vm, target=target)


async def _serve_input(reader, writer, session, role, output, valid, mask, accepts, *, pin, vm, target):
    """Own an authorized TLS stream and release just this source on every exit."""
    channel = None
    active = False
    try:
        if (writer.get_extra_info('ssl_object') is None or not mask or target not in TARGETS
                or (role == 'keyboard' and (target == 'macos' or not _valid_source(session, role, output)))
                or (pin is None) == (vm is None)
                or (target == 'linux') != (pin is not None) or not valid()):
            return
        if pin is not None:
            if pin.workspace_id != session.workspace_id:
                return
            # The channel can own a headless seat process. Even if the TLS
            # task is cancelled mid-open, collect it for explicit teardown.
            opening = asyncio.create_task(asyncio.to_thread(_linux_channel, pin, output, session, role))
            try:
                channel = await asyncio.shield(opening)
            except asyncio.CancelledError:
                with suppress(OSError, RuntimeError, ValueError):
                    channel = await opening
                raise
            except (RuntimeError, ValueError):
                return  # Missing input plugin, changed peer or invalid lease.
            if not valid():
                return
            channel.setblocking(False)
            channel.send(_EVENT.pack(19, 0, 0, mask))
        active = True
        writer.write(f'OK {target}\n'.encode('ascii'))
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(_TIMEOUT) as heartbeat:
            await writer.drain()
            while True:
                try:
                    async with asyncio.timeout(0.25):
                        record = await reader.readexactly(_EVENT.size)
                except TimeoutError:
                    if not valid():
                        return
                    continue
                if not valid():
                    return
                if record == _HEARTBEAT:
                    if channel is not None:
                        # A removed output or locked compositor can close the
                        # channel while a key or button is still held.
                        with suppress(BlockingIOError):
                            channel.recv(1, socket.MSG_PEEK)
                            return
                    heartbeat.reschedule(loop.time() + _TIMEOUT)
                    writer.write(b'\x06')
                    await writer.drain()
                elif not accepts(record):
                    return
                elif channel is not None:
                    # SOCK_SEQPACKET is atomic. Fail closed rather than queue
                    # stale input or drop a release when the sink stalls.
                    channel.send(record)
                else:
                    await vm(record)
                await asyncio.sleep(0)  # A buffered sender must not starve revocation.
    except (OSError, asyncio.IncompleteReadError):
        return
    finally:
        writer.close()
        if channel is not None:
            if active:
                with suppress(OSError):
                    channel.send(_EVENT.pack(19, 0, 0, 0))
            await asyncio.to_thread(channel.close)
        elif active:
            await vm(None)


def _profile(path, role, display):
    if not DEVICE.fullmatch(display):
        raise ValueError('Invalid display device ID')
    profile = read_profile(path)
    if role not in _MASK or role not in profile['roles']:
        raise PermissionError('Pointer role not granted by profile')
    return profile


@contextmanager
def _connect(profile, role, display):
    with paired(profile, 'POINTER1', role, display) as peer:
        peer.settimeout(_TIMEOUT)
        yield peer


class _Pointer:
    """Integrate libinput motion into a virtual 1920x1080 pointing surface."""
    def __init__(self):
        self.x, self.y = 960.0, 540.0
        self.scroll = [0.0, 0.0]

    def event(self, action, value=0):
        return _EVENT.pack(action, round(65535 * self.x / 1920), round(65535 * self.y / 1080), value)

    def move(self, dx, dy):
        self.x = min(1920, max(0, self.x + dx))
        self.y = min(1080, max(0, self.y + dy))
        return self.event(0)

    def wheel(self, axis, delta):
        self.scroll[axis] += delta
        steps = int(self.scroll[axis])
        self.scroll[axis] -= steps
        if steps:
            return self.event((3, 10)[axis], max(-16, min(16, steps)))


def _check_device(keys, direct, relative, role):
    # Reject keyboards and combined nodes before reading events. Permit only
    # mouse buttons and, for indirect pads, finger-count and touch indicators.
    buttons = 0xffff << 0x110
    finger = 1 << 0x145  # BTN_TOOL_FINGER
    pad = finger | (1 << 0x148) | (1 << 0x14a) | (7 << 0x14d)
    if not direct:
        if role == 'mouse' and relative & 3 == 3 and keys & (1 << 0x110) and not keys & ~buttons:
            return
        if role == 'trackpad' and keys & finger and not keys & ~(buttons | pad):
            return
    raise PermissionError('Expected a dedicated input node of the selected pointer type')


@contextmanager
def _capture(device, role):
    """Use only libinput's single-path backend, never seat discovery or uinput."""
    import ctypes as c
    import fcntl

    selected = os.stat(device)
    path = str(Path(device).resolve(strict=True))
    if not re.fullmatch(r'/dev/input/event[0-9]+', path):
        raise ValueError('Select one Linux input event node or its by-id symlink')
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(selected, os.fstat(fd)):
            raise OSError('Selected pointer changed during setup')
        # EVIOCGBIT(EV_KEY/EV_REL), EVIOCGPROP. Check the same open file
        # description we pass to libinput; do not reopen after a hotplug.
        keys = int.from_bytes(fcntl.ioctl(fd, 0x80604521, bytes(96)), sys.byteorder)
        props = int.from_bytes(fcntl.ioctl(fd, 0x80044509, bytes(4)), sys.byteorder)
        relative = int.from_bytes(fcntl.ioctl(fd, 0x80044522, bytes(4)), sys.byteorder)
        _check_device(keys, props & 2, relative, role)
        # Don't take a press away from the local desktop mid-drag, or replay
        # events queued while the node was still shared with it.
        def require_idle():
            if any(fcntl.ioctl(fd, 0x80604518, bytes(96))):  # EVIOCGKEY
                raise PermissionError('Release all buttons and lift fingers before connecting')

        require_idle()
        fcntl.ioctl(fd, 0x40044590, 1)  # EVIOCGRAB
        while True:
            try:
                if not os.read(fd, 4096):
                    raise OSError('Selected pointer disconnected')
            except BlockingIOError:
                break
        require_idle()
        lib = c.CDLL('libinput.so.10')
        ptr, integer = c.c_void_p, c.c_int

        def bind(name, result, *args):
            fn = getattr(lib, 'libinput_' + name)
            fn.restype, fn.argtypes = result, args
            return fn

        Open = c.CFUNCTYPE(integer, c.c_char_p, integer, ptr)
        Close = c.CFUNCTYPE(None, integer, ptr)

        class Interface(c.Structure):
            _fields_ = [('open', Open), ('close', Close)]

        @Open
        def restricted(name, flags, data):
            if name != os.fsencode(path):
                return -13  # -EACCES
            try:
                return os.dup(fd)
            except OSError as exc:
                return -exc.errno

        callbacks = Interface(restricted, Close(lambda n, _: os.close(n)))
        ctx = bind('path_create_context', ptr, ptr, ptr)(c.byref(callbacks), None)
        if not ctx:
            raise OSError('Cannot initialize libinput')
        try:
            source = bind('path_add_device', ptr, ptr, c.c_char_p)(ctx, os.fsencode(path))
            has = bind('device_has_capability', integer, ptr, integer)
            if not source or not has(source, 1) or has(source, 0) or has(source, 2):
                raise PermissionError('libinput requires a pointer-only device')
            if role == 'trackpad':
                bind('device_config_tap_set_enabled', integer, ptr, integer)(source, 1)
            yield bind('get_fd', integer, ptr)(ctx), _records(bind, ctx, ptr, integer, c.c_double), fd
        finally:
            bind('unref', ptr, ptr)(ctx)
    finally:
        os.close(fd)


def _records(bind, ctx, ptr, integer, double):
    import ctypes as c

    dispatch = bind('dispatch', integer, ptr)
    pop = bind('get_event', ptr, ptr)
    destroy = bind('event_destroy', None, ptr)
    kind = bind('event_get_type', integer, ptr)
    pointer = bind('event_get_pointer_event', ptr, ptr)
    stamp = bind('event_pointer_get_time_usec', c.c_uint64, ptr)
    dx = bind('event_pointer_get_dx', double, ptr)
    dy = bind('event_pointer_get_dy', double, ptr)
    button = bind('event_pointer_get_button', integer, ptr)
    state = bind('event_pointer_get_button_state', integer, ptr)
    has_axis = bind('event_pointer_has_axis', integer, ptr, integer)
    axis_value = bind('event_pointer_get_axis_value', double, ptr, integer)
    cursor = _Pointer()

    def read():
        if dispatch(ctx) < 0:
            raise OSError('Pointer dispatch failed')
        while event := pop(ctx):
            try:
                action = kind(event)
                if action == 2:  # LIBINPUT_EVENT_DEVICE_REMOVED
                    raise OSError('Selected pointer disconnected')
                if action not in (400, 402, 403):  # motion, button, legacy combined axis
                    continue
                e = pointer(event)
                captured = stamp(e)
                if action == 400:
                    yield captured, cursor.move(dx(e), dy(e))
                elif action == 402:
                    code = button(e)
                    if code in (0x110, 0x111):
                        yield captured, cursor.event((1 if code == 0x110 else 8) + (not state(e)))
                else:
                    for axis in (0, 1):
                        if has_axis(e, axis):
                            record = cursor.wheel(axis, axis_value(e, axis) / 15)
                            if record:
                                yield captured, record
            finally:
                destroy(event)
    return read


def _send(peer, fd, records, device_fd):
    # The path backend has no udev hotplug monitor. Watch the original
    # evdev description for HUP/ERR even when libinput has nothing to emit.
    poll = select.poll()
    peer_fd = peer.fileno()
    poll.register(peer_fd, select.POLLIN)
    poll.register(fd, select.POLLIN)
    poll.register(device_fd, 0)
    # libinput timestamps use CLOCK_MONOTONIC, which stops during sleep.
    # Freeze its offset at attachment so even newly queued events on resume
    # cannot continue a drag from before suspend.
    offset = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000 - time.monotonic_ns() // 1000
    beat = time.monotonic()
    deadline = beat + _TIMEOUT
    while True:
        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError('Pointer host stopped responding')
        if now >= beat:
            peer.sendall(_HEARTBEAT)
            beat = now + 1
        ready = dict(poll.poll((min(deadline, beat) - now) * 1000))
        if device_fd in ready or ready.get(fd, 0) & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
            raise OSError('Selected pointer disconnected')
        if peer_fd in ready:
            if peer.recv(1) != b'\x06':
                raise ConnectionError('Pointer channel closed')
            deadline = time.monotonic() + _TIMEOUT
        if fd in ready:
            for captured, record in records():
                age = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000 - offset - captured
                if not 0 <= age <= 250_000:
                    # Dropping only a delayed release would leave a button held.
                    raise TimeoutError('Pointer input delayed. Reconnect the selected device.')
                peer.sendall(record)


def main():
    parser = argparse.ArgumentParser(description='Send only one dedicated Linux pointer via paired TLS. '
                                     'Requires libinput and read access to the selected event node.')
    parser.add_argument('--profile', required=True, help='owner-only pairing JSON')
    parser.add_argument('--device', required=True, help='/dev/input/eventN or by-id symlink (exclusive)')
    parser.add_argument('--display', required=True, help='paired display device ID, 16 lowercase hex digits')
    parser.add_argument('--role', choices=_MASK, required=True)
    args = parser.parse_args()
    try:
        profile = _profile(args.profile, args.role, args.display)
        # Never leave an exclusive device suspended in a stopped shell job.
        signal.signal(signal.SIGTSTP, signal.default_int_handler)
        with _connect(profile, args.role, args.display) as peer, _capture(args.device, args.role) as source:
            print(f"Sending {args.role} to {profile['host']} ({profile['target']}, {args.display}). "
                  'Ctrl-C to release.', file=sys.stderr)
            _send(peer, *source)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')
