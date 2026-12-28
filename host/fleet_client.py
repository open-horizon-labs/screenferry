"""Fleet clients: verified MagicDNS HTTPS or a separately pinned private profile."""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import time
from typing import NamedTuple

import fleet_opus
import fleet_tailnet
from fleet_config import DEVICE, NETWORKS, TARGETS
from fleet_tailnet import NoReply, PreviewDenied


def read_profile(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 16384):
            raise PermissionError('Use an owner-only pairing profile (chmod 600)')
        profile = json.load(source)
    fields = {'key': DEVICE, 'token': r'[0-9a-f]{64}', 'pin': r'[0-9a-f]{64}',
              'workspace': r'[A-Za-z0-9_.:-]{1,128}', 'target': '|'.join(TARGETS),
              'address': r'[0-9.]+', 'host': r'[^\x00-\x1f\x7f]{1,255}'}
    if (not isinstance(profile, dict)
            or any(not isinstance(profile.get(k), str) or not re.fullmatch(pattern, profile[k])
                   for k, pattern in fields.items())
            or not isinstance(profile.get('roles'), list)
            or not all(isinstance(role, str) for role in profile['roles'])):
        raise ValueError('Invalid pairing profile')
    address = ipaddress.IPv4Address(profile['address'])
    if not any(address in net for net in NETWORKS):
        raise ValueError('Expected a private IPv4 address')
    return profile


@contextmanager
def paired(profile, mode, *args):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # Pin the self-signed certificate below instead of using public CAs.
    with socket.create_connection((profile['address'], 47834), timeout=8) as raw:
        with context.wrap_socket(raw) as peer:
            digest = hashlib.sha256(peer.getpeercert(binary_form=True)).hexdigest()
            if not hmac.compare_digest(digest, profile['pin']):
                raise PermissionError('Paired certificate changed')
            fields = (mode, profile['key'], profile['token'], profile['workspace'], *args)
            peer.sendall((' '.join(fields) + '\n').encode('ascii'))
            expected = f"OK {profile['target']}\n".encode('ascii')
            with peer.makefile('rb', buffering=0) as reply:
                if reply.readline(len(expected) + 1) != expected:
                    raise PermissionError('Connection refused or wrong desktop target')
            yield peer


class CameraFormat(NamedTuple):
    codec: str = 'h264'
    width: int = 640
    height: int = 360
    fps: int = 15
    blurred: bool = False


class Screen(NamedTuple):
    device: str
    session: str
    head: int | None
    name: str


def _status_error(exc):
    if isinstance(exc, TimeoutError):
        return 'timeout'
    if isinstance(exc, ssl.SSLError):  # Certificate verification errors are also ValueErrors.
        return 'tls_error'
    if isinstance(exc, PreviewDenied):
        return 'denied'
    if isinstance(exc, NoReply):
        return 'no_reply'
    if isinstance(exc, ValueError):
        return 'invalid_reply'
    return 'connection_error'


def preview_error(feature, exc):
    # Never include arbitrary remote text or local file paths in a viewer.
    reason = {
        'denied': 'The host declined this check. Check workspace support and permissions.',
        'no_reply': 'The host closed the connection without replying.',
        'invalid_reply': 'Unexpected reply. Check the Screenferry host version.',
        'tls_error': 'Secure connection failed. Check the host name and certificate.',
        'timeout': 'The host took too long to reply. Try again.',
    }.get(_status_error(exc), 'Check the connection and try again.')
    return f'Could not check {feature}. {reason}'


class Tailnet:
    def __init__(self, host, workspace, target='linux', port=47834):
        self.host = fleet_tailnet.hostname(host)
        if target not in TARGETS or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', workspace):
            raise ValueError('Invalid workspace or target')
        self.workspace, self.target, self.port = workspace, target, port

    @contextmanager
    def channel(self, mode, *args):
        if mode == 'APPS3' and (self.target != 'windows' or len(args) != 2
                                or not isinstance(args[0], str) or not re.fullmatch('[0-9a-f]{32}', args[0])
                                or args[1] not in ('1', '2', '3')):
            raise ValueError('Expected a Windows application window and explicit input roles.')
        if mode == 'APPS2' and (self.target not in ('windows', 'macos') or not args
                                or args[1:] not in ((), ('continue',)) or not isinstance(args[0], str)
                                or not re.fullmatch('[0-9a-f]{32}', args[0])):
            raise ValueError('Expected exactly one fleet application window')
        if mode == 'LAUNCH1' and (self.target != 'windows' or len(args) > 1
                                  or args and (not isinstance(args[0], str) or not re.fullmatch('[0-9a-f]{32}', args[0]))):
            raise ValueError('Choose a Windows application by ID.')
        fields = ('TAILNET', mode, self.workspace, self.target, *args)
        if not all(re.fullmatch('[A-Za-z0-9_,.:-]{1,128}', field) for field in fields):
            raise ValueError('Invalid channel arguments')
        with fleet_tailnet.connect(self.host, self.port) as peer:
            peer.sendall((' '.join(fields) + '\n').encode('ascii'))
            yield peer

    @staticmethod
    def _reply(peer, pattern):
        with peer.makefile('rb', buffering=0) as stream:
            reply = re.fullmatch(pattern + rb'\n', stream.readline(128))
            if not reply:
                raise PermissionError('Fleet channel denied or unavailable')
            return reply

    @contextmanager
    def audio_demand(self, generation):
        """Negotiate once per granted share. Only an old host may omit the first byte."""
        if (self.target not in ('linux', 'windows') or not re.fullmatch('[1-9][0-9]{0,19}', generation)
                or int(generation) >= 1 << 64):
            raise ValueError('Expected a granted audio generation')
        with self.channel('DEMAND1', generation) as peer:
            try:
                first = peer.recv(1)
            except (ConnectionResetError, ssl.SSLEOFError):
                first = b''
            if first == b'D':
                with peer.makefile('rb', buffering=0) as stream:
                    first += stream.readline(7)
            if first not in (b'', b'DENIED\n'):
                if first not in (b'0', b'1', b'2', b'3'):
                    raise ValueError('Invalid audio demand signal')
                peer.settimeout(None)  # Idle is an explicit state, not a timeout.
                yield peer, int(first)
                return
        yield None

    @contextmanager
    def aux(self, generation, role):
        """Offer compression only on audio. Never retry an established lane."""
        if role in ('mic', 'speaker') and fleet_opus.available():
            with ExitStack() as attempt:
                try:
                    peer = attempt.enter_context(self.channel('AUX1', generation, role, 'opus'))
                    reply = self._reply(peer, rb'AUX1 OK( opus)?')
                except (EOFError, OSError):
                    # Older servers close or deny requests with extra fields.
                    pass
                else:
                    yield peer, bool(reply[1])
                    return
        with self.channel('AUX1', generation, role) as peer:
            self._reply(peer, b'AUX1 OK')
            yield peer, False

    @contextmanager
    def camera(self, generation, *, hevc, blurred):
        """Retry bare AUX1 only after a pre-acknowledgement close or denial."""
        options = (['hevc'] if hevc else []) + (['blurred'] if blurred else []) or ['cam']
        with self.channel('AUX1', generation, 'camera', *options) as peer:
            try:
                with peer.makefile('rb', buffering=0) as stream:
                    line = stream.readline(128)
            except (ConnectionResetError, ssl.SSLEOFError):
                line = b''
            if line not in (b'', b'DENIED\n'):
                match = re.fullmatch(
                    rb'AUX1 OK( hevc)?( blurred)? cam=([1-9][0-9]{0,3})x([1-9][0-9]{0,3})@([1-9][0-9]?)\n', line)
                if not match or (match[1] and not hevc) or (match[2] and not blurred):
                    raise ValueError('Invalid camera negotiation')
                width, height, fps = map(int, match.groups()[2:])
                if (width % 2 or height % 2 or max(width, height) > 1920
                        or width * height > 1920 * 1080 or fps > 60):
                    raise ValueError('Invalid camera dimensions or frame rate')
                yield peer, CameraFormat('hevc' if match[1] else 'h264', width, height, fps, bool(match[2]))
                return
        with self.aux(generation, 'camera') as (peer, _):
            yield peer, CameraFormat()

    def _discovery(self, mode, *args, limit=128, timeout=8):
        """One finite reply, including EOF. Stream and grant channels stay open."""
        deadline = time.clock_gettime(time.CLOCK_BOOTTIME) + timeout
        with self.channel(mode, *args) as peer:
            reply = bytearray()
            while True:
                remaining = deadline - time.clock_gettime(time.CLOCK_BOOTTIME)
                if remaining <= 0:
                    raise TimeoutError('Fleet lookup timed out.')
                peer.settimeout(remaining)
                chunk = peer.recv(limit + 1 - len(reply))
                if not chunk:
                    # A buffered EOF may become readable only after waking up.
                    if time.clock_gettime(time.CLOCK_BOOTTIME) >= deadline:
                        raise TimeoutError('Fleet lookup timed out.')
                    return bytes(reply)
                reply.extend(chunk)
                if len(reply) > limit:
                    raise ValueError('Fleet reply too large.')

    def _preview(self, mode, *args, limit=128):
        reply = self._discovery(mode, *args, limit=limit)
        if reply == b'DENIED\n':
            raise PreviewDenied('The host declined this check.')
        if not reply:
            raise NoReply('The host closed the connection without replying.')
        return reply

    def identity(self):
        match = re.fullmatch(rb'ID ([a-f0-9]{16})\n', self._preview('ID'))
        if not match:
            raise ValueError('Invalid fleet identity reply')
        return match[1].decode('ascii')

    def continue_show(self, token):
        """Explicit handback only after a viewer has disconnected. Never retry."""
        reply = self._discovery('APPS2', token, 'continue')
        if reply == b'DENIED\n':
            raise PermissionError('No interrupted takeover for this window on this device. '
                                  'Use F9 in the active viewer, or the original device and window ID.')
        if reply != b'OK\n':
            raise RuntimeError('Handback not confirmed. Check control status before continuing.')

    def app_windows(self):
        from fleet_apps import LIST_TIMEOUT, WINDOW_LIMIT, parse_windows
        if self.target not in ('windows', 'macos'):
            raise ValueError('Choose a Windows or macOS window.')
        # Leave time for the guest's 12-second lookup and transit.
        raw = self._discovery('APPS1', limit=WINDOW_LIMIT, timeout=LIST_TIMEOUT + 3)
        if raw == b'DENIED\n':
            raise PermissionError('App windows not allowed for this workspace. It may offer only a desktop.')
        if not raw:
            raise RuntimeError('Window sharing is unavailable. Check the fleet application route and guest host.')
        try:
            return parse_windows(raw)
        except ValueError as exc:
            raise ValueError('Invalid window list. Check the guest host version and try again.') from exc

    def installed_apps(self):
        from fleet_apps import APP_LIMIT, LIST_TIMEOUT, parse_apps

        raw = self._discovery('LAUNCH1', limit=APP_LIMIT, timeout=LIST_TIMEOUT + 3)
        if raw == b'DENIED\n':
            raise PermissionError('This workspace does not offer installed Windows apps.')
        if not raw:
            raise RuntimeError('Could not list installed apps. Check the Windows guest and signed-in session.')
        return parse_apps(raw)

    def launch_app(self, token):
        """Never retry: a lost reply does not mean the guest failed to start the app."""
        from fleet_apps import LAUNCH_TIMEOUT, WINDOW_LIMIT, parse_windows

        raw = self._discovery('LAUNCH1', token, limit=WINDOW_LIMIT, timeout=LAUNCH_TIMEOUT + 3)
        if raw == b'DENIED\n':
            raise PermissionError('Cannot start this app. Check workspace support and who has control.')
        if not raw:
            raise RuntimeError('Windows did not confirm the launch. Check running windows before trying again.')
        return parse_windows(raw)

    def probe(self):
        """Prove both legs without issuing REQUEST or starting any display."""
        with self.channel('CONTROL', 'display') as control:
            ticket = self._reply(control, rb'PROBE ([a-f0-9]{32})')[1].decode('ascii')
            with self.channel('DATA', ticket) as data:
                control.sendall(self._reply(data, rb'PROOF [a-f0-9]{32}')[0])
                self._reply(control, b'READY')

    def media_roles(self):
        """Check availability without reserving any media roles."""
        if self.target not in ('linux', 'windows'):
            raise ValueError('Choose a Linux or Windows workspace')
        match = re.fullmatch(rb'ROLES (-|mic|speaker|mic,speaker|(?:mic,)?(?:speaker,)?camera)\n',
                             self._preview('MEDIA1'))
        if not match:
            raise ValueError('Invalid media availability reply')
        roles = match[1]
        return frozenset() if roles == b'-' else frozenset(roles.decode('ascii').split(','))

    def _attachments(self, role):
        if role not in ('keyboard', 'mouse', 'trackpad'):
            raise ValueError('Choose a keyboard, mouse or trackpad')
        if self.target not in ('linux', 'windows'):
            raise ValueError('Choose a Linux or Windows workspace')
        rows = {}
        args = () if role == 'keyboard' else (role,)
        reply = self._preview('SCREENS1', *args, limit=65536)
        if not reply.endswith(b'END\n'):
            raise ValueError(f'{role.capitalize()} destinations unavailable. Check the fleet host version.')
        for line in reply.removesuffix(b'END\n').splitlines(keepends=True):
            match = re.fullmatch(rb'SCREEN ([a-f0-9]{16}) ([a-f0-9]{32}) ([-01])\n', line)
            if not match or len(rows) >= 1024:
                raise ValueError(f'Invalid {role} destination')
            device, session, head = (item.decode('ascii') for item in match.groups())
            if device in rows or (head == '-') != (self.target == 'linux'):
                raise ValueError(f'Invalid {role} destination')
            rows[device] = (session, None if head == '-' else int(head))
        return rows

    def status(self):
        """Independent, advisory checks. No CONTROL, device names or session IDs."""
        if self.target not in ('linux', 'windows'):
            raise ValueError('Choose a Linux or Windows workspace')
        self.identity()
        result = {'host': self.host, 'workspace': self.workspace, 'target': self.target,
                  'listener': 'verified', 'media': None, 'inputScreens': {}}
        errors = {}
        try:
            result['media'] = sorted(self.media_roles())
        except (OSError, ValueError, EOFError) as exc:
            errors['media'] = _status_error(exc)
        for role in ('keyboard', 'mouse', 'trackpad'):
            try:
                count = len(self._attachments(role))
            except (OSError, ValueError, EOFError) as exc:
                count = None
                errors[role] = _status_error(exc)
            result['inputScreens'][role] = count
        if errors:
            result['checkErrors'] = errors
        return result

    def screens(self, role='keyboard'):
        """List current display attachments accepting this independent input."""
        rows = self._attachments(role)
        names = fleet_tailnet.display_names() if rows else {}
        return [Screen(key, session, head, names.get(key, ''))
                for key, (session, head) in rows.items()]

    def keyboard(self, screen):
        return self._screen_input(screen, 'KEYBOARD1')

    def point_at(self, screen):
        return self._screen_input(screen, 'POINTER1', 'mouse')

    @contextmanager
    def _screen_input(self, screen, mode, *args):
        if (self.target not in ('linux', 'windows') or not DEVICE.fullmatch(screen.device)
                or not re.fullmatch('[a-f0-9]{32}', screen.session)):
            raise ValueError('Select a live Linux or Windows screen')
        with self.channel(mode, *args, screen.device, screen.session) as peer:
            self._reply(peer, b'OK ' + self.target.encode('ascii'))
            yield peer

    @contextmanager
    def pointer(self, role, display):
        if role not in ('mouse', 'trackpad') or (display != 'self' and not DEVICE.fullmatch(display)):
            raise ValueError('Select a pointer and a 16-character display ID or self')
        if self.target == 'macos':
            with self.channel('POINTER1', role, display) as peer:
                self._reply(peer, b'OK macos')
                yield peer
            return
        # A tablet can replace its DATA stream under the same CONTROL.
        # Resolve once, and never follow a reconnect while a button is down.
        device = self.identity() if display == 'self' else display
        attachment = self._attachments(role).get(device)
        if attachment is None:
            raise PermissionError(f'The selected display is not accepting {role} input')
        session, head = attachment
        with self._screen_input(Screen(device, session, head, ''), 'POINTER1', role) as peer:
            yield peer


def main():
    parser = argparse.ArgumentParser(description='Use the exact MagicDNS name of a Tailscale fleet host.')
    parser.add_argument('host')
    parser.add_argument('workspace')
    parser.add_argument('--target', choices=TARGETS, default='linux')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('id', help='Show this device ID for display selection')
    commands.add_parser('status', help='Check Linux or Windows media and input without taking a screen')
    commands.add_parser('probe', help='Check the control and display paths without opening a desktop')
    commands.add_parser('keyboard', help='Type into a selected fleet screen from a focused window')
    pointer = commands.add_parser('pointer', help='Forward an explicitly selected, exclusive input device')
    pointer.add_argument('--device', required=True)
    pointer.add_argument('--display', required=True, help='live display device ID, or self for this device')
    pointer.add_argument('--role', choices=('mouse', 'trackpad'), required=True)
    args = parser.parse_args()
    try:
        client = Tailnet(args.host, args.workspace, args.target)
        if args.command == 'id':
            print(client.identity())
        elif args.command == 'status':
            try:
                status = client.status()
            except (OSError, ValueError, EOFError) as exc:
                parser.exit(1, f'{parser.prog}: Fleet listener not verified: {_status_error(exc)}\n')
            print(json.dumps(status))
            if status['media'] is None or None in status['inputScreens'].values():
                parser.exit(2)
        elif args.command == 'probe':
            client.probe()
            print('READY')
        elif args.command == 'keyboard':
            from fleet_keyboard import run
            run(client)
        else:
            import signal
            from fleet_pointer import _capture, _send, _TIMEOUT
            signal.signal(signal.SIGTSTP, signal.default_int_handler)
            with client.pointer(args.role, args.display) as peer, _capture(args.device, args.role) as source:
                peer.settimeout(_TIMEOUT)
                _send(peer, *source)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')


if __name__ == '__main__':
    main()
