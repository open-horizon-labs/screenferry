"""A synthetic console under a test-only private runtime; no VM or user input."""
import os
from pathlib import Path
import selectors
import socket
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import vm_pointer
from vm_pointer_client import ACK, SELECTOR, pipe

FIXTURE_SELECTOR = b'a' * 32


def private_runtime(runtime):
    root = Path(runtime)
    if root != Path(os.environ['XDG_RUNTIME_DIR']) or root != Path(os.environ['HOME']):
        raise RuntimeError('The disposable console requires its own runtime')
    return root


def bridge(runtime, domain, frame_file):
    root = private_runtime(runtime)
    frame = Path(frame_file).read_bytes()
    drop = root / 'drop-data.sock'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as interrupt, \
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as native_sink:
        interrupt.bind(str(drop))
        interrupt.listen(1)
        native_sink.connect(str(root / 'native-events.sock'))
        try:
            with vm_pointer.input_route(root, domain, 1, 'ua-screenferry-aux') as route:
                if route is None:
                    raise RuntimeError('The disposable console must use the aux pointer route')
                inputs, native = route
                sys.stdout.buffer.write(struct.pack('>HHffIQ', 320, 240, 1., 1., len(frame), 1234) + frame)
                sys.stdout.buffer.flush()
                with selectors.DefaultSelector() as selector:
                    selector.register(0, selectors.EVENT_READ, 'viewer')
                    selector.register(native, selectors.EVENT_READ, 'native')
                    selector.register(interrupt, selectors.EVENT_READ, 'drop')
                    pending, delivered = bytearray(), bytearray()
                    while True:
                        for which, _ in selector.select():
                            if which.data == 'drop':
                                with interrupt.accept()[0]:
                                    return
                            if which.data == 'viewer':
                                chunk = os.read(0, 4096)
                                if not chunk:
                                    return
                                pending.extend(chunk)
                                size = len(pending) // 7 * 7
                                if size:
                                    inputs.forward(pending[:size])
                                    del pending[:size]
                            else:
                                delivered.extend(native.recv(4096))
                                while len(delivered) >= 7:
                                    native_sink.send(delivered[:7])
                                    del delivered[:7]
        finally:
            drop.unlink()


def pointer_target(runtime):
    root = private_runtime(runtime)

    def acknowledge():
        # Behave like the non-echoing guest PTY, not a clean binary pipe.
        os.write(1, b'\x1b[?25l' + ACK + b'\x1b[?25h\r\n')

    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as observed:
        observed.connect(str(root / 'pointer-events.sock'))
        attached = False
        pending = b''
        selected = False
        os.write(1, b'\x1b[?25l' + SELECTOR + b'\x1b[?25h\r\n')
        while chunk := os.read(0, 4096):
            *lines, pending = (pending + chunk).split(b'\r')
            for line in lines:
                if not selected:
                    assert line == FIXTURE_SELECTOR
                    selected = True
                    acknowledge()
                    continue
                for record in struct.iter_unpack('>BHHh', bytes.fromhex(line.decode())):
                    action = record[0]
                    if action == vm_pointer.BEGIN:
                        assert not attached
                        attached = True
                        acknowledge()
                    elif action == vm_pointer.END:
                        assert attached
                        attached = False
                        acknowledge()
                    elif action != vm_pointer.PULSE:
                        assert attached and (action in vm_pointer.POINTER or action == vm_pointer.RELEASE)
                        if action in (1, 2):
                            observed.send(struct.pack('>BHHh', *record))


def link(runtime, domain):
    private_runtime(runtime)
    pipe([sys.executable, vm_pointer.__file__, domain],
         [sys.executable, __file__, 'pointer', runtime], FIXTURE_SELECTOR)


if __name__ == '__main__':
    {'bridge': bridge, 'link': link, 'pointer': pointer_target}[sys.argv[1]](*sys.argv[2:])
