"""SFI2 input for a host-authorized fleet lease, not a desktop selector."""

import contextlib
import os
from pathlib import Path
import re
import select
import socket
import struct
import subprocess


BITS = {'keyboard': 1, 'mouse': 2, 'trackpad': 4}
OFFER = 0x5346490200

# USB keyboard-page positions to Linux evdev, matching ipad_input_state.hpp.
# Usages 49 and 50 share KEY_BACKSLASH; 102 (Power) is not authorized.
KEY_CODES: dict[int, int] = {usage: code for usage, code in enumerate((
    30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50, 49, 24, 25,
    16, 19, 31, 20, 22, 47, 17, 45, 21, 44, 2, 3, 4, 5, 6, 7, 8, 9,
    10, 11, 28, 1, 14, 15, 57, 12, 13, 26, 27, 43, 43, 39, 40, 41,
    51, 52, 53, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88,
    99, 70, 119, 110, 102, 104, 111, 107, 109, 106, 105, 108, 103, 69, 98, 55,
    74, 78, 96, 79, 80, 81, 75, 76, 77, 71, 72, 73, 82, 83, 86, 127, 0, 117,
), 4) if code}
KEY_CODES.update(enumerate((29, 42, 56, 125, 97, 54, 100, 126), 224))


def role_mask(roles):
    mask = 0
    for role in roles:
        if role not in BITS or mask & BITS[role]:
            raise ValueError('Invalid input roles')
        mask |= BITS[role]
    return mask


def _identity(link):
    return struct.unpack('3i', link.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]


class _Channel(socket.socket):
    """Keep any missing seat devices alive exactly as long as the grant."""
    seat = None

    def provide_seat(self, display, owner, output, devices):
        with socket.socket(socket.AF_UNIX) as wayland:
            wayland.settimeout(2)
            wayland.connect(str(display))
            if _identity(wayland) != owner:
                raise RuntimeError('Fleet Wayland socket changed')
            wayland.setblocking(True)
            fd = wayland.fileno()
            touch = Path(__file__).resolve().parents[1] / 'build/daylight-touch'
            self.seat = subprocess.Popen([touch, output, '1', '1', 'seat', devices],
                                         pass_fds=(fd,), env={'WAYLAND_SOCKET': str(fd)},
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        with self.seat.stdout as ready:
            if not select.select([ready], [], [], 2)[0] or ready.read(1) != b'Y':
                raise RuntimeError('Cannot provide headless seat devices')

    def close(self):
        if self.fileno() >= 0:
            with contextlib.suppress(OSError):
                self.shutdown(socket.SHUT_WR)
                if self.seat:
                    # Give the compositor a chance to release held keys while
                    # it still has the corresponding seat and keymap.
                    self.settimeout(0.25)
                    self.recv(1)
            super().close()
        if self.seat:
            self.seat.stdin.close()
            try:
                self.seat.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.seat.kill()
                self.seat.wait()
            self.seat = None


def open_channel(env, output, device_id, generation, roles, *, spatial_epoch=None):
    """Return the lease's connected SOCK_SEQPACKET writer. Close on revocation.

    env is from discover(pin); output may belong to a different display lease
    when the policy explicitly assigns a standalone pointer or keyboard to it.
    """
    mask = role_mask(roles)
    if (not mask or not re.fullmatch('[a-f0-9]{16}', device_id) or type(generation) is not int
            or not 0 <= generation < 2**64):
        raise ValueError('Invalid fleet input lease')
    suffix = ''
    if spatial_epoch is not None:
        app = re.fullmatch(r'SCREENFERRY-APP-([a-f0-9]{8})-([1-9][0-9]{0,4})', output)
        if (not app or app[1] != device_id[-8:] or int(app[2]) > 65535 or not generation
                or mask != BITS['trackpad'] or type(spatial_epoch) is not int or not 1 <= spatial_epoch <= 65535):
            raise ValueError('Invalid spatial input lease')
        suffix = f' {spatial_epoch}'
    elif not re.fullmatch(r'SCREENFERRY-(IPAD|ANDROID)-[a-f0-9]{16}', output):
        raise ValueError('Invalid fleet output')
    runtime = Path(env['XDG_RUNTIME_DIR'])
    signature = env['HYPRLAND_INSTANCE_SIGNATURE']
    display = env['WAYLAND_DISPLAY']
    if (not runtime.is_absolute() or not re.fullmatch('[a-zA-Z0-9_-]+', signature)
            or not re.fullmatch('wayland-[0-9]+', display)):
        raise ValueError('Invalid fleet compositor identity')
    instance = runtime / 'hypr' / signature
    pid, wayland = (instance / 'hyprland.lock').read_text().splitlines()
    owner = (int(pid), os.getuid())
    if spatial_epoch is not None and owner[0] != int(env['SCREENFERRY_FLEET_PID']):
        raise RuntimeError('Spatial compositor changed')
    nonce = os.urandom(8).hex()
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, socket.socket(socket.AF_UNIX) as control:
        server.bind(f'\0screenferry.input2.{os.getpid()}.{nonce}')
        server.listen(1)
        server.settimeout(2)
        control.settimeout(2)
        control.connect(str(instance / '.socket.sock'))
        if wayland != display or _identity(control) != owner:
            raise RuntimeError('Fleet compositor changed')
        control.sendall(f'/screenferry:input2 {output} {device_id} {generation} {mask} {nonce}{suffix}'.encode())
        response = control.recv(256).strip()
        if not re.fullmatch(b'ok [0-3]', response):
            raise RuntimeError('No scoped input endpoint on this fleet output')
        link, _ = server.accept()
    with link:
        if _identity(link) != owner:
            raise RuntimeError('Input channel is not from the pinned compositor')
        channel = _Channel(fileno=link.detach())
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(channel.close)
        if response != b'ok 0':
            channel.provide_seat(runtime / display, owner, output, response[-1:].decode())
        channel.settimeout(0.25)
        cleanup.pop_all()
        return channel
