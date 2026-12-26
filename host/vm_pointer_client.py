#!/usr/bin/env python3
"""Join the VM host relay to the guest's same-user pointer endpoint."""

import argparse
import base64
import os
from pathlib import Path
import re
import selectors
import socket
import subprocess
import time

from remote_shell import ssh
from vm_pointer import GREETING, RECORD

ACK = b'SFVDP1_ACK'
SELECTOR = b'SFVDP1_SELECTOR'
FRAME = 2 * RECORD  # One record in hex.
MOVE = b'00'
# The guest terminal takes about 2 ms per frame, so sending every move from a
# fast mouse would only build a queue. Anything but a move goes out at once.
MOTION_GAP = .006


def latest_motion(lines):
    """Drop moves superseded by the next frame. Frames are never merged, so
    BEGIN and END stay alone on the lines the guest acknowledges."""
    kept = []
    for line in lines:
        if line.startswith(MOVE) and kept and kept[-1][-FRAME:].startswith(MOVE):
            last = kept.pop()[:-FRAME]
            if last:
                kept.append(last)
        kept.append(line)
    return kept


def relay_command():
    """Encode the guest relay without its layout. Windows refuses a terminal
    session whose command nears 8000 characters."""
    source = Path(__file__).resolve().parents[1] / 'windows' / 'VmPointerRelay.ps1'
    lines = map(str.strip, source.read_text().splitlines())
    script = '\n'.join(line for line in lines if line and not line.startswith(('#', '//')))
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return 'powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded


def pipe(hypervisor, guest, pipe_id=None):
    operator, remote = socket.socketpair()
    with operator, remote:
        # PTY output includes terminal control sequences; only the exact ACK
        # is forwarded to the VM host. Mouse coordinates never enter a log.
        with subprocess.Popen(guest, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              bufsize=0) as terminal:
            try:
                with subprocess.Popen(hypervisor, stdin=remote, stdout=remote) as bridge:
                    remote.close()
                    try:
                        return shuttle(operator, terminal, pipe_id)
                    finally:
                        if bridge.poll() is None:
                            bridge.terminate()
            finally:
                if terminal.poll() is None:
                    terminal.terminate()


def shuttle(operator, terminal, pipe_id=None):
    tail = b''
    partial = b''
    held, sent = [], 0
    output = terminal.stdin.fileno()
    os.set_blocking(output, False)
    operator.settimeout(2)
    with selectors.DefaultSelector() as selector, selectors.DefaultSelector() as writable:
        selector.register(operator, selectors.EVENT_READ, False)
        selector.register(terminal.stdout, selectors.EVENT_READ, True)
        writable.register(output, selectors.EVENT_WRITE)

        def write_terminal(data):
            pending = memoryview(data)
            while pending:
                if not writable.select(2):
                    raise TimeoutError('Guest pointer terminal stopped reading')
                pending = pending[os.write(output, pending):]

        while True:
            timeout = max(0, sent + MOTION_GAP - time.monotonic()) if held else None
            for readable, _ in selector.select(timeout):
                data = os.read(readable.fd, 8192)
                if not data:
                    return 'guest SSH terminal ended' if readable.data else 'VM host relay ended'
                if readable.data:
                    text = tail + data
                    while True:
                        expected = SELECTOR if pipe_id is not None else ACK
                        marker = text.find(expected)
                        if marker < 0:
                            break
                        text = text[marker + len(expected):]
                        if pipe_id is not None:
                            write_terminal(pipe_id + b'\r')
                            pipe_id = None
                        else:
                            operator.sendall(GREETING)
                    tail = text[-(max(len(ACK), len(SELECTOR)) - 1):]
                    continue
                *lines, partial = (partial + data).split(b'\n')
                held = latest_motion(held + lines)
            motion = len(held) == 1 and len(held[0]) == FRAME and held[0].startswith(MOVE)
            if held and (not motion or time.monotonic() >= sent + MOTION_GAP):
                write_terminal(b''.join(line + b'\r' for line in held))
                held, sent = [], time.monotonic()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host')
    parser.add_argument('guest')
    parser.add_argument('guest_uuid')
    parser.add_argument('--pipe-id-file', required=True, type=Path)
    parser.add_argument('--host-user', required=True)
    parser.add_argument('--host-program', required=True)
    args = parser.parse_args()
    try:
        fd = os.open(args.pipe_id_file, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as credential:
            info = os.fstat(credential.fileno())
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                parser.error('guest selector must belong to this user and be private')
            pipe_id = credential.read(64).strip()
    except OSError:
        parser.error('cannot read the private guest selector')
    if not re.fullmatch(rb'[a-f0-9]{32}', pipe_id):
        parser.error('expected the provisioned guest selector')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', args.host_user) or not args.host_program.startswith('/'):
        parser.error('expected the configured Unix owner and absolute relay program path')
    host = ssh(args.host, 'sudo', '-n', '-u', args.host_user, '/usr/bin/python3', args.host_program, args.guest_uuid)
    guest = ssh(args.guest, *relay_command())
    # A terminal session otherwise holds input for 20 ms ticks to hide typing
    # cadence. Only the mouse crosses this link, never the keyboard.
    guest[1:2] = ['-tt', '-oObscureKeystrokeTiming=no']
    try:
        ended = pipe(host, guest, pipe_id)
    except OSError as exc:
        parser.exit(1, f'VM pointer link: {exc}\n')
    parser.exit(1, f'VM pointer link disconnected: {ended}\n')


if __name__ == '__main__':
    main()
