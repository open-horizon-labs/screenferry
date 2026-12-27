"""One PNG clipboard item or one file over the existing trusted Linux SSH route."""

import argparse
from contextlib import contextmanager, nullcontext, suppress
import ipaddress
import os
import secrets
import select
import shutil
import socket
import stat
import struct
import subprocess as sp
import sys
import threading
import zlib

import clipferry_linux as linux
from remote_shell import ssh, validate_host

PNG = b'I'
FILE = b'F'
LIMITS = {PNG: 32 << 20, FILE: 1 << 30}
ITEM = b'CFI1'  # Greater than any legacy inbox's four-byte text length.
HEADER = struct.Struct('!cQ')
DONE = b'D'
CHUNK = 64 << 10


def _source_ip(value):
    address = ipaddress.ip_address(value)
    if getattr(address, 'scope_id', None):
        raise ValueError('Use an SSH source IP address without a zone.')
    return address


def _wait(fd, deadline, write=False):
    delay = deadline - linux.now()
    if delay <= 0:
        raise TimeoutError('The transfer expired.')
    active = select.select([], [fd], [], delay)[1] if write else select.select([fd], [], [], delay)[0]
    if not active or linux.now() >= deadline:
        raise TimeoutError('The transfer expired.')


def read_chunk(fd, size, deadline):
    _wait(fd, deadline)
    return os.read(fd, size)


def write_all(fd, data, deadline):
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        _wait(fd, deadline, write=True)
        try:
            offset += os.write(fd, view[offset:])
        except BlockingIOError:
            continue


def _stream(source, destination, size, deadline):
    while size:
        part = read_chunk(source, min(size, CHUNK), deadline)
        if not part:
            raise RuntimeError('The item was incomplete. Nothing accepted.')
        write_all(destination, part, deadline)
        size -= len(part)


def read_payload(fd, size, deadline):
    data = bytearray()
    while len(data) < size:
        part = read_chunk(fd, min(size - len(data), CHUNK), deadline)
        if not part:
            raise RuntimeError('The item was incomplete. Nothing accepted.')
        data.extend(part)
    return data


def _finish_read(fd, deadline):
    if read_chunk(fd, 1, deadline) != DONE or read_chunk(fd, 1, deadline):
        raise RuntimeError('The item was incomplete or had extra data. Nothing accepted.')


def _header(kind, size):
    if kind not in LIMITS or not int(kind == PNG) <= size <= LIMITS[kind]:
        raise ValueError('Choose one PNG up to 32 MiB or one file up to 1 GiB.')
    return HEADER.pack(kind, size)


def _send(host, kind, size, payload):
    header = _header(kind, size)
    deadline = linux.now() + linux.LIFETIME
    with sp.Popen(ssh(host, '.local/bin/clipferry', '--deliver-item'),
                  stdin=sp.PIPE, stdout=sp.PIPE) as link:
        try:
            out, incoming = link.stdin.fileno(), link.stdout.fileno()
            os.set_blocking(out, False)
            write_all(out, header, deadline)
            if read_chunk(incoming, 1, deadline) != b'Y':
                raise RuntimeError('The Linux receiver did not accept this offer.')
            payload(out, deadline)
            write_all(out, DONE, deadline)
            link.stdin.close()
            if linux.read_exact(incoming, 2, deadline) != b'OK' or read_chunk(incoming, 1, deadline):
                raise RuntimeError('Delivery not confirmed. Check the receiving computer.')
            if link.wait(timeout=max(0, deadline - linux.now())):
                raise RuntimeError('Delivery not confirmed. Check the receiving computer.')
        finally:
            if link.poll() is None:
                link.kill()


def deliver():
    """Bridge an authenticated SSH process into the same user's waiting inbox."""
    source = _source_ip(os.environ['SSH_CONNECTION'].split()[0])
    deadline = linux.now() + linux.LIFETIME
    header = linux.read_exact(0, HEADER.size, deadline)
    kind, size = HEADER.unpack(header)
    _header(kind, size)
    with socket.socket(socket.AF_UNIX) as link:
        link.settimeout(5)
        link.connect(linux.path())
        link.setblocking(False)
        fd = link.fileno()
        write_all(fd, source.packed.rjust(16, b'\0') + bytes([source.version]) + ITEM + header, deadline)
        if read_chunk(fd, 1, deadline) != b'Y':
            return 1
        os.write(1, b'Y')
        _stream(0, fd, size, deadline)
        _finish_read(0, deadline)
        write_all(fd, DONE, deadline)
        link.shutdown(socket.SHUT_WR)
        if linux.read_exact(fd, 2, deadline) != b'OK':
            return 1
        os.write(1, b'OK')
    return 0


class Inbox(linux.Inbox):
    """Abort an active offer as well as the listener when its window closes."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._link = None
        self._cancelled = False

    def accept(self):
        self.socket.settimeout(linux.LIFETIME)
        link, _ = self.socket.accept()
        with self._lock:
            if self._cancelled:
                link.close()
                raise RuntimeError('Transfer canceled. Nothing accepted.')
            self._link = link
        return link

    def cancel(self):
        with self._lock:
            self._cancelled = True
            for link in (self.socket, self._link):
                if link is not None:
                    with suppress(OSError):
                        link.shutdown(socket.SHUT_RDWR)

    def publish(self, action):
        with self._lock:
            if self._cancelled:
                raise RuntimeError('Transfer canceled. Nothing accepted.')
            action()


@contextmanager
def _offer(listener, kind, approve):
    deadline = linux.now() + linux.LIFETIME
    with listener.accept() as link:
        fd = link.fileno()
        header = linux.read_exact(fd, 21, deadline)
        if header[16] not in (4, 6) or header[17:] != ITEM:
            raise RuntimeError('This receiver is waiting for a different kind of offer.')
        source = ipaddress.ip_address(header[12:16] if header[16] == 4 else header[:16])
        offered_kind, size = HEADER.unpack(linux.read_exact(fd, HEADER.size, deadline))
        _header(offered_kind, size)
        if offered_kind != kind:
            raise RuntimeError('This receiver is waiting for a different kind of offer.')
        if not approve(source, size, deadline):
            raise RuntimeError(f'Offer from {source} declined. Nothing accepted.')
        link.setblocking(False)
        write_all(fd, b'Y', deadline)
        yield fd, size, deadline
        write_all(fd, b'OK', deadline)


def check_png(data):
    """Verify the PNG envelope and chunk integrity without decoding or re-encoding pixels."""
    view = memoryview(data)
    if len(view) <= LIMITS[PNG] and view[:8] == b'\x89PNG\r\n\x1a\n':
        offset, image = 8, False
        while offset + 12 <= len(view):
            size, tag = struct.unpack_from('!I4s', view, offset)
            end = offset + 8 + size
            if end + 4 > len(view) or zlib.crc32(view[offset + 4:end]) != struct.unpack_from('!I', view, end)[0]:
                break
            if offset == 8:
                if tag != b'IHDR' or size != 13:
                    break
                width, height = struct.unpack_from('!II', view, offset + 8)
                if not (0 < width < 2**31 and 0 < height < 2**31):
                    break
            elif tag == b'IHDR':
                break
            elif tag == b'IDAT' and size:
                image = True
            elif tag == b'IEND':
                if not size and image and end + 4 == len(view):
                    return
                break
            offset = end + 4
    raise ValueError('Choose a complete PNG clipboard image up to 32 MiB.')


def _clipboard_command(tool):
    if not os.environ.get('WAYLAND_DISPLAY') or not shutil.which(tool):
        raise RuntimeError('PNG clipboard transfer requires a Linux Wayland session with wl-clipboard.')


def read_png():
    _clipboard_command('wl-paste')
    deadline = linux.now() + 4
    data = bytearray()
    with sp.Popen(['wl-paste', '--no-newline', '--type', 'image/png'], stdin=sp.DEVNULL,
                  stdout=sp.PIPE, stderr=sp.DEVNULL) as selection:
        try:
            while len(data) <= LIMITS[PNG]:
                part = read_chunk(selection.stdout.fileno(), min(CHUNK, LIMITS[PNG] + 1 - len(data)), deadline)
                if not part:
                    break
                data.extend(part)
            if len(data) > LIMITS[PNG]:
                raise ValueError('The PNG clipboard image is over 32 MiB.')
            if selection.wait(timeout=max(0, deadline - linux.now())):
                raise RuntimeError('Copy a PNG image to this clipboard first.')
        finally:
            if selection.poll() is None:
                selection.kill()
    check_png(data)
    return data


def write_png(data):
    _clipboard_command('wl-copy')
    check_png(data)
    sp.run(['wl-copy', '--type', 'image/png'], input=data, check=True, timeout=4,
           stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def send_image(host):
    validate_host(host)
    data = read_png()
    _send(host, PNG, len(data), lambda fd, deadline: write_all(fd, data, deadline))
    return 'Copied one PNG to the receiving Linux clipboard.'


def receive_image(approve, *, ready=lambda: None, listener=None):
    _clipboard_command('wl-copy')
    with (Inbox() if listener is None else nullcontext(listener)) as inbox:
        ready()
        with _offer(inbox, PNG, approve) as (fd, size, deadline):
            data = read_payload(fd, size, deadline)
            _finish_read(fd, deadline)
            write_png(data)
    return 'Copied one PNG to this clipboard.'


def _parts(path):
    parts = os.fspath(path).split('/')
    if (len(parts) < 2 or parts[0] or any(not part or not part.isprintable() or part != part.strip()
            or part in ('.', '..') or '\\' in part for part in parts[1:])):
        raise ValueError('Use an absolute file path without traversal, links, or ambiguous names.')
    return parts[1:]


@contextmanager
def _parent(path):
    *parents, name = _parts(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open('/', flags)
    try:
        for parent in parents:
            child = os.open(parent, flags, dir_fd=directory)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                raise ValueError('Choose a path whose folders are controlled by you or the system.')
        yield directory, name
    finally:
        os.close(directory)


def _stamp(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def send_file(host, path):
    validate_host(host)
    with _parent(path) as (directory, name):
        if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
            raise ValueError('Choose one regular source file, not a link, folder, or device.')
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), 'rb') as file:
            fd = file.fileno()
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Choose one regular source file, not a link, folder, or device.')

            def payload(out, deadline):
                _stream(fd, out, info.st_size, deadline)
                if _stamp(os.fstat(fd)) != _stamp(info):
                    raise RuntimeError('The source file changed during the transfer. Nothing accepted.')

            _send(host, FILE, info.st_size, payload)
    return 'File delivered to the receiving Linux computer.'


def receive_file(path, approve, *, ready=lambda: None, listener=None):
    with _parent(path) as (directory, name):
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError('The destination already exists. Choose a new filename.')
        with (Inbox() if listener is None else nullcontext(listener)) as inbox:
            ready()
            with _offer(inbox, FILE, approve) as (fd, size, deadline):
                temporary = '.clipferry-' + secrets.token_hex(16)
                out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                try:
                    try:
                        _stream(fd, out, size, deadline)
                        _finish_read(fd, deadline)
                        os.fsync(out)
                    finally:
                        os.close(out)
                    def publish():
                        if linux.now() >= deadline:
                            raise TimeoutError('The transfer expired.')
                        try:
                            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                        except FileExistsError:
                            raise FileExistsError('The destination already exists. Choose a new filename.') from None

                    inbox.publish(publish)
                finally:
                    os.unlink(temporary, dir_fd=directory)
    return f'File saved to {path}.'


def cli(args):
    parser = argparse.ArgumentParser(prog='clipferry',
        epilog='With no command, open Clipferry. Use --kvm HOST for a KVM. File transfer is Linux-only.')
    commands = parser.add_subparsers(dest='command', required=True)
    for name, action, file in (
        ('send-image', 'Send this Linux Wayland clipboard PNG once', False),
        ('receive-image', 'Wait for one PNG and copy it to this Linux Wayland clipboard', False),
        ('send-file', 'Send one local file to a waiting Linux receiver over trusted SSH', True),
        ('receive-file', 'Wait for one file and save it to a new local path', True),
    ):
        command = commands.add_parser(name, help=action, description=action)
        if name.startswith('send-'):
            command.add_argument('host', help='trusted SSH host or user@host')
            if file:
                command.add_argument('source', help='absolute path to an existing regular file')
        else:
            if file:
                command.add_argument('destination', help='absolute path including the new filename')
            command.add_argument('--from', dest='peer', required=True, help='expected SSH source IP address')
    for direction in ('send-image-to-windows', 'receive-image-from-windows'):
        command = commands.add_parser(direction, help='Use the clipboard of one mapped Windows guest')
        command.add_argument('host', help='Screenferry VM host')
        command.add_argument('workspace', help='mapped VM domain or fleet workspace')
    options = parser.parse_args(args)
    try:
        if options.command.endswith('-windows'):
            import clipferry_windows as windows

            route = windows.clipboard_guest(options.host, options.workspace)
            if route is None:
                raise ValueError('No Windows guest is mapped to that host and workspace.')
            action = windows.send_png if options.command == 'send-image-to-windows' else windows.receive_png
            message = action(route)
        elif options.command == 'send-file':
            message = send_file(options.host, options.source)
        elif options.command == 'send-image':
            message = send_image(options.host)
        else:
            peer = _source_ip(options.peer)

            def approve(source, _size, _deadline):
                return source == peer

            def ready():
                print(f'Waiting for one offer from {peer} for {linux.LIFETIME} seconds.', flush=True)

            if options.command == 'receive-file':
                message = receive_file(options.destination, approve, ready=ready)
            else:
                message = receive_image(approve, ready=ready)
    except (OSError, RuntimeError, ValueError, sp.SubprocessError) as exc:
        print(f'Clipferry: {exc}', file=sys.stderr)
        return 1
    print(message)
    return 0
