"""A single Linux text transfer. The receiver is present only while the user waits."""

from contextlib import ExitStack
import fcntl
import ipaddress
import os
from pathlib import Path
import select
import socket
import subprocess as sp
import time

from remote_shell import ssh

LIMIT = 1 << 20
LIFETIME = 60


def now():
    # The offer must expire even if the laptop was asleep for the whole minute.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def path():
    root = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
    info = root.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError('A private user runtime directory is required.')
    return str(root / 'clipferry.sock')


def read_exact(fd, size, deadline):
    data = bytearray()
    while len(data) < size:
        left = deadline - now()
        if left <= 0 or not select.select([fd], [], [], left)[0] or now() >= deadline:
            raise TimeoutError('The transfer expired.')
        part = os.read(fd, size - len(data))
        if not part:
            raise RuntimeError('The other device closed the transfer.')
        data.extend(part)
    return bytes(data)


def checked(data):
    if not data or len(data) > LIMIT or b'\0' in data:
        raise ValueError('Choose nonempty text up to 1 MiB.')
    try:
        data.decode('utf-8')
    except UnicodeError:
        raise ValueError('Only UTF-8 text can be sent.') from None
    return data


def send(host, data):
    checked(data)
    deadline = now() + LIFETIME
    command = ssh(host, '.local/bin/clipferry', '--deliver')
    with sp.Popen(command, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL) as link:
        try:
            link.stdin.write(len(data).to_bytes(4, 'big'))
            link.stdin.flush()
            if read_exact(link.stdout.fileno(), 1, deadline) != b'Y':
                raise RuntimeError('The other computer did not accept the transfer.')
            reply, _ = link.communicate(data, timeout=max(0, deadline - now()))
            if link.returncode or reply != b'OK':
                raise RuntimeError('Copy not confirmed. Check the other computer.')
        finally:
            if link.poll() is None:
                link.kill()
    return 'Copied to the selected Linux computer.'


def deliver():
    """SSH helper. Never touch a clipboard or start a graphical session here."""
    peer = ipaddress.ip_address(os.environ['SSH_CONNECTION'].split()[0])
    deadline = now() + LIFETIME
    header = read_exact(0, 4, deadline)
    size = int.from_bytes(header, 'big')
    if not 0 < size <= LIMIT:
        raise ValueError('Invalid text size.')
    with socket.socket(socket.AF_UNIX) as link:
        link.settimeout(5)
        link.connect(path())
        link.sendall(peer.packed.rjust(16, b'\0') + bytes([peer.version]) + header)
        if read_exact(link.fileno(), 1, deadline) != b'Y':
            return 1
        os.write(1, b'Y')
        link.sendall(read_exact(0, size, deadline))
        if read_exact(link.fileno(), 2, deadline) != b'OK':
            return 1
        os.write(1, b'OK')
    return 0


def receive(listener, deadline, approve):
    """The local user approves the SSH source and size before any content crosses."""
    listener.socket.settimeout(max(0, deadline - now()))
    link, _ = listener.socket.accept()
    with link:
        header = read_exact(link.fileno(), 21, deadline)
        source = ipaddress.ip_address(header[12:16] if header[16] == 4 else header[:16])
        size = int.from_bytes(header[17:], 'big')
        if not 0 < size <= LIMIT or not approve(str(source), size, deadline):
            raise RuntimeError('No text accepted.')
        if now() >= deadline:
            raise TimeoutError('The offer expired.')
        link.sendall(b'Y')
        data = checked(read_exact(link.fileno(), size, deadline))
        sp.run(['wl-copy', '--type', 'text/plain;charset=utf-8'], input=data,
               stdout=sp.DEVNULL, stderr=sp.DEVNULL, check=True, timeout=4)
        link.sendall(b'OK')
    return 'Copied to this computer. Paste when ready.'


class Inbox(ExitStack):
    """Keep the local reservation until the listener and its address are gone."""

    def __init__(self):
        super().__init__()
        address = Path(path())
        try:
            lock = self.enter_context(address.with_suffix('.lock').open('a'))
            # Never probe a waiting socket: even a probe would consume its one offer.
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if address.is_socket():
                address.unlink()  # A previous process exited without closing.
            self.socket = self.enter_context(socket.socket(socket.AF_UNIX))
            self.socket.bind(str(address))
            self.callback(address.unlink, missing_ok=True)
            self.socket.listen(1)
        except OSError:
            self.close()
            raise RuntimeError('Cannot listen. Check for another open Clipferry receiver.') from None
