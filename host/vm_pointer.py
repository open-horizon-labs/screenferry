"""Relay authorized VM mouse records to the signed-in guest's virtual desktop."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import selectors
import socket
import stat
import sys
import time
import uuid

POINTER = {0, 1, 2, 3, 8, 9, 10}
RELEASE = 4
BEGIN, END, PULSE = 30, 31, 32
RECORD = 7
GREETING = b'VDP1\n'
TIMEOUT = 2


def _control(action):
    return bytes((action, 0, 0, 0, 0, 0, 0))


def latest_motion(records):
    """Drop moves superseded by the next record; everything else keeps its order."""
    kept = bytearray()
    for offset in range(0, len(records), RECORD):
        if records[offset] == 0 and kept and kept[-RECORD] == 0:
            del kept[-RECORD:]
        kept += records[offset:offset + RECORD]
    return kept


def _route(root, guest):
    if str(uuid.UUID(guest)) != guest:
        raise ValueError('Expected a canonical guest UUID')
    return Path(root) / f'sf-pointer-{guest}'


def _enabled(domain):
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    return (state / 'screenferry' / 'vm-pointer' / domain).is_file()


def _private(path):
    info = Path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('Expected a private VM pointer runtime')


def _expect(source, expected, *, timeout=TIMEOUT):
    """Read one bounded acknowledgement without reading past its end."""
    with selectors.DefaultSelector() as selector:
        selector.register(source, selectors.EVENT_READ)
        received = bytearray()
        while len(received) < len(expected):
            if not selector.select(timeout):
                raise TimeoutError('VM pointer relay did not acknowledge')
            data = os.read(source if isinstance(source, int) else source.fileno(), len(expected) - len(received))
            if not data:
                break
            received.extend(data)
    if received != expected:
        raise ConnectionError('VM pointer relay refused the attachment')


class Input:
    def __init__(self, guest, bridge, address):
        self.guest = guest
        self.bridge = bridge
        self.address = address
        self.directory = Path(address).parent
        self.selector = None
        self.armed = guest is not None
        self.deadline = 0
        self.greeting = b''

    def close_guest(self):
        if self.guest is not None:
            if self.selector is not None:
                self.selector.unregister(self.guest)
            self.guest.close()
            self.guest = None
        self.armed = False
        self.greeting = b''
        self.deadline = time.monotonic() + 1

    def connect_guest(self):
        guest = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            _private(self.directory)
            guest.setblocking(False)
            guest.connect(self.address)
        except OSError:
            guest.close()
            self.deadline = time.monotonic() + 1
            return
        self.guest = guest
        self.selector.register(guest, selectors.EVENT_READ, 'guest')
        self.deadline = time.monotonic() + TIMEOUT

    def receive_guest(self):
        if self.armed:
            # An armed relay has no further incoming messages; readability
            # means the guest stopped. Only mouse delivery should retire.
            self.close_guest()
            return
        piece = self.guest.recv(len(GREETING) - len(self.greeting))
        self.greeting += piece
        if not piece or not GREETING.startswith(self.greeting):
            self.close_guest()
        elif self.greeting == GREETING:
            self.armed = True

    def forward(self, chunk):
        pointer, native = bytearray(), bytearray()
        for offset in range(0, len(chunk), RECORD):
            record = chunk[offset:offset + RECORD]
            action = record[0]
            if self.armed and (action in POINTER or action == RELEASE):
                pointer.extend(record)
            if action not in POINTER:
                native.extend(record)
        if native:
            self.bridge.sendall(native)
        if pointer:
            try:
                self.guest.sendall(latest_motion(pointer))
            except OSError:
                # Do not queue stale clicks or redirect them to the QEMU
                # tablet while the guest transport recovers.
                self.close_guest()

    def run(self, channel, source=0):
        pending = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(source, selectors.EVENT_READ, 'input')
            selector.register(channel, selectors.EVENT_READ, 'bridge')
            self.selector = selector
            if self.guest is not None:
                selector.register(self.guest, selectors.EVENT_READ, 'guest')
            try:
                while True:
                    if not self.armed and time.monotonic() >= self.deadline:
                        if self.guest is None:
                            self.connect_guest()
                        else:
                            self.close_guest()
                    timeout = None if self.armed else max(0, self.deadline - time.monotonic())
                    for key, _ in selector.select(timeout):
                        if key.data == 'bridge':
                            return channel.recv(1024)
                        if key.data == 'guest':
                            if key.fileobj is self.guest:
                                try:
                                    self.receive_guest()
                                except OSError:
                                    self.close_guest()
                            continue
                        data = os.read(source, 4096)
                        if not data:
                            raise ConnectionError('VM viewer input disconnected')
                        pending.extend(data)
                        size = len(pending) // RECORD * RECORD
                        if size:
                            self.forward(pending[:size])
                            del pending[:size]
            finally:
                self.selector = None


@contextmanager
def input_route(directory, domain, head, label):
    # The primary, mirror and conventional single GPU routes keep their
    # original devices. A configured aux route fails closed, never falling back
    # to a tablet click on Windows' primary screen.
    if head != 1 or label != 'ua-screenferry-aux':
        yield None
        return
    path = _route(directory, domain)
    if not path.exists() and not _enabled(domain):
        yield None
        return
    address = str(path / 'relay')
    guest = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        _private(path)
        guest.settimeout(.25)
        guest.connect(address)
        _expect(guest, GREETING, timeout=.25)
        guest.setblocking(False)
    except OSError:
        guest.close()
        guest = None
    bridge, fd = socket.socketpair()
    with bridge, fd:
        bridge.settimeout(TIMEOUT)
        inputs = Input(guest, bridge, address)
        try:
            yield inputs, fd
        finally:
            inputs.close_guest()


def serve(root, domain, source=0, destination=1):
    _private(root)
    path = _route(root, domain)
    path.mkdir(mode=0o700, exist_ok=True)
    _private(path)
    address = path / 'relay'
    # Do not unlink a live relay or weaken its filesystem ownership boundary.
    lock = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        address.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(address))
            try:
                address.chmod(0o600)
                _expect(source, GREETING, timeout=7)
                listener.listen(1)
                print('VM pointer relay ready', file=sys.stderr, flush=True)
                with selectors.DefaultSelector() as selector:
                    selector.register(source, selectors.EVENT_READ, 'guest')
                    selector.register(listener, selectors.EVENT_READ, 'attach')
                    while True:
                        events = selector.select(.6)
                        if not events:
                            _send(destination, _control(PULSE))
                            continue
                        if any(key.data == 'guest' for key, _ in events):
                            return
                        client, _ = listener.accept()
                        with client:
                            _attachment(client, source, destination)
            finally:
                address.unlink()
    finally:
        os.close(lock)


def _send(destination, data):
    for offset in range(0, len(data), 1022):
        view = memoryview(data[offset:offset + 1022].hex().encode('ascii') + b'\n')
        while view:
            count = os.write(destination, view)
            view = view[count:]


def _attachment(client, source, destination):
    # Only the relay emits begin/end; a transport EOF also releases guest state.
    _send(destination, _control(BEGIN))
    _expect(source, GREETING)
    try:
        client.sendall(GREETING)
        with selectors.DefaultSelector() as selector:
            selector.register(source, selectors.EVENT_READ, 'guest')
            selector.register(client, selectors.EVENT_READ, 'vm')
            pending = bytearray()
            while True:
                events = selector.select(.6)
                if not events:
                    _send(destination, _control(PULSE))
                    continue
                if any(key.data == 'guest' for key, _ in events):
                    raise ConnectionError('Windows pointer helper disconnected')
                chunk = client.recv(4096)
                if not chunk:
                    break
                pending.extend(chunk)
                size = len(pending) // RECORD * RECORD
                if size:
                    _send(destination, latest_motion(pending[:size]))
                    del pending[:size]
    except ConnectionResetError:
        pass
    finally:
        _send(destination, _control(END))
        _expect(source, GREETING)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('Usage: vm_pointer.py VM-UUID')
    try:
        serve(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}', sys.argv[1])
    except (ValueError, OSError) as exc:
        sys.exit(f'VM pointer relay: {exc}')
