"""One explicit transfer to an offered NanoKVM. Never query its attached OS."""

import os
import select
import signal
import subprocess as sp

import clipferry_linux as linux
import kvm_tether

LIMIT = 64 * 1024
TYPE_LIMIT = 256
TYPE_HINT = 'Use up to 256 printable US ASCII characters. No line breaks or tabs.'
USB_HINT = 'Connect the KVM’s USB keyboard cable to the computer, then refresh.'
TYPING = ('type', 'type-staged')


def destinations():
    offers = kvm_tether.offers()
    if offers is None:
        raise RuntimeError('Check Tailscale and refresh.')
    return [((host, ready), host + (' · USB ready' if ready else ' · No USB'))
            for host, ready in offers]


def _checked(data, typing=False):
    if not data or len(data) > LIMIT or b'\0' in data:
        raise ValueError('Choose nonempty text up to 64 KiB without NUL characters.')
    if typing and (len(data) > TYPE_LIMIT or not all(32 <= b <= 126 for b in data)):
        raise ValueError(TYPE_HINT)
    return linux.checked(data)


def _exchange(host, action, data):
    # Independent of the viewer. No PTY, shell interpolation of text, local
    # helper files, or diagnostic output from SSH. Require an exact response.
    command = ['tailscale', 'ssh', 'root@' + host,
               'KVMFERRY_CLIP_FRAMED=1 /usr/local/bin/kvmferry clipboard ' + action]
    deadline = linux.now() + (20 if action in TYPING else 10)
    with sp.Popen(command, stdin=sp.PIPE if data else sp.DEVNULL, stdout=sp.PIPE,
                  stderr=sp.DEVNULL, start_new_session=True,
                  env=dict(os.environ, SSH_ASKPASS_REQUIRE='never')) as link:
        try:
            if data:
                fd = link.stdin.fileno()
                os.set_blocking(fd, False)
                for part in (len(data).to_bytes(4, 'big'), data):
                    remaining = memoryview(part)
                    while remaining:
                        left = deadline - linux.now()
                        if left <= 0 or not select.select([], [fd], [], left)[1] or linux.now() >= deadline:
                            raise TimeoutError
                        remaining = remaining[os.write(fd, remaining):]
                link.stdin.close()
            fd = link.stdout.fileno()
            if action == 'get':
                size = int.from_bytes(linux.read_exact(fd, 4, deadline), 'big')
                if not 0 < size <= LIMIT:
                    raise RuntimeError('Invalid response size.')
                reply = linux.read_exact(fd, size, deadline)
            elif linux.read_exact(fd, 3, deadline) != b'OK\n':
                raise RuntimeError('No confirmation.')
            if link.wait(timeout=max(0, deadline - linux.now())) != 0:
                raise RuntimeError('KVMferry refused the transfer.')
            os.set_blocking(fd, False)
            if link.stdout.read(1) != b'':
                raise RuntimeError('Unexpected response.')
            return reply if action == 'get' else None
        finally:
            if link.poll() is None:
                try:
                    os.killpg(link.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def transfer(destination, action, data=None):
    """Recheck the exact selected offer. A missing or changed route never falls back."""
    if action in ('type', 'put'):
        _checked(data, typing=action == 'type')
    elif action not in ('get', 'type-staged') or data is not None:
        raise ValueError('Choose one KVM clipboard action.')
    host, ready = destination
    offers = dict(kvm_tether.offers() or ())
    if host not in offers:
        raise RuntimeError('This KVM is no longer available. Refresh and choose a KVM.')
    if action in TYPING and not (ready and offers[host]):
        raise RuntimeError(USB_HINT)
    try:
        result = _exchange(host, action, data)
    except (OSError, sp.SubprocessError, RuntimeError):
        if action in TYPING:
            raise RuntimeError('Typing not confirmed. Check the focused field before retrying. '
                               'Check USB and the KVM login. ' + TYPE_HINT) from None
        if action == 'get':
            raise RuntimeError('No text received. Check the 60-second limit and Tailscale SSH.') from None
        raise RuntimeError('Staging not confirmed. Check KVMferry and Tailscale SSH.') from None
    if action == 'get':
        return _checked(result)
    if action == 'put':
        return f'Staged on {host} for 60 seconds. No keys sent.'
    return f'Keystrokes sent through {host}. Check the focused field.'
