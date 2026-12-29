"""Receive a desktop, VM, physical KVM or individual Mac or Windows application window."""

import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import ssl
import stat
import struct
import subprocess as sp
import sys
import syslog
import tempfile
import threading
import time

import clipferry_windows
from remote_shell import ssh

ROOT = Path(__file__).resolve().parents[1]
SERVE = '.local/bin/screenferry-serve'
VIEWER = ROOT / 'build/screenferry-view'
READ_REQUEST = 0xffffffff


def displays(host):
    result = sp.run(ssh(host, SERVE, '--list'), stdin=sp.DEVNULL, capture_output=True,
                    text=True, errors='replace', timeout=12)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-400:] or 'Could not list the remote displays.')
    try:
        names = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError('Expected a display list from screenferry-serve. Check the remote installation.') from None
    if not isinstance(names, list) or not all(is_output(n) for n in names):
        raise RuntimeError('The remote computer sent an invalid display list.')
    if not names:
        raise RuntimeError('No displays available. Check that the remote desktop is unlocked.')
    return names


def is_output(name):
    return isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', name)


def vm_head(head):
    # TOML booleans and floats compare equal to 0 or 1 in Python.
    if type(head) is not int or head not in (0, 1):
        raise ValueError('Expected VM head 0 or 1 as an integer.')
    return head


def vm_command(host, domain, head=0):
    if not is_output(domain):
        raise ValueError('Enter the VM domain name, not a path or network address.')
    # The same SSH channel carries this head's video and its input in reverse.
    return ssh(host, '.local/bin/screenferry-serve-vm', domain, str(vm_head(head)))


def _inputs(keyboard, mouse):
    return ' + '.join(name for name, on in [('keyboard', keyboard), ('mouse', mouse)] if on) or 'view only'


def commands(host, target, windows, *, head=0, keyboard=True, mouse=True, native_text=False):
    if native_text and (windows or not keyboard):
        raise ValueError('Native text requires the keyboard on a Linux SSH desktop.')
    if windows:
        remote = vm_command(host, target, head)
        # VM mode changes supply new SPS/PPS and a keyframe, not a new connection.
        title = f'{target} (head {head}) on {host} — Screenferry — {_inputs(keyboard, mouse)}'
        mask = int(keyboard) | (int(mouse) << 1)
        return remote, [str(VIEWER), title, '--dynamic', str(mask)]
    if not is_output(target) or type(head) is not int or head != 0:
        raise ValueError('Choose a display from the remote computer.')
    flags = ('--native-text',) if native_text else ()
    title = f'{target} on {host} — Screenferry' + (' — Local IME' if native_text else '')
    return ssh(host, SERVE, target, *flags), [str(VIEWER), title, *flags]


def _paste(channel, route):
    # Isolated from both the 7-byte video input records and pause/resume SCM_RIGHTS.
    try:
        with channel, channel.makefile('rb') as stream:
            verified = False
            while len(header := stream.read(4)) == 4:
                length = int.from_bytes(header, 'big')
                if length == 0:  # New video attachment or explicit retry; never a copy.
                    status = clipferry_windows.clipboard_status(route)
                    verified = status == b'r'
                    channel.sendall(status)
                    continue
                if length == READ_REQUEST:
                    if not verified:
                        channel.sendall(b'-')
                        continue
                    status, data = clipferry_windows.read_clipboard(route)
                    if status == b'r' and data and len(data) <= clipferry_windows.PASTE_LIMIT:
                        channel.sendall(b'<' + len(data).to_bytes(4, 'big'))
                        channel.sendall(data)
                    elif status in (b'e', b'b', b't'):
                        channel.sendall(b'.')
                    else:
                        verified = False
                        channel.sendall(b'l' if status == b'l' else b'-')
                    del data
                    continue
                if length > clipferry_windows.PASTE_LIMIT:
                    return
                data = stream.read(length)
                if len(data) != length:
                    return
                verified = verified and clipferry_windows.copy_text(route, data)
                del data
                channel.sendall(b'+' if verified else b'-')
    except OSError:
        return  # Viewer closed.


def _stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=1)
        except sp.TimeoutExpired:
            process.kill()
            process.wait()
    if process.stderr is not None:
        process.stderr.close()


def _viewer_env():
    # Never let a stale environment variable give an unrelated viewer a capability.
    env = os.environ.copy()
    for key in ('SCREENFERRY_CONTROL_FD', 'SCREENFERRY_PASTE_FD', 'SCREENFERRY_VIEWER_FD',
                'SCREENFERRY_ACTIONS_FD', 'SCREENFERRY_HEVC', 'SCREENFERRY_VM_FIT_HINT'):
        env.pop(key, None)
    return env


def _open_mediaferry(host, workspace):
    # The launcher presents its existing window, or opens the device picker with sharing off.
    command = ['/usr/bin/python3', str(ROOT / 'host/mediaferry.py'), '--target', 'windows', host, workspace]
    child = sp.Popen(command, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                     start_new_session=True, env=_viewer_env())
    try:
        return b'm' if child.wait(timeout=.25) == 0 else b'-'
    except sp.TimeoutExpired:
        threading.Thread(target=child.wait, daemon=True).start()
        return b'm'


def _send_clipboard(host, workspace, route):
    if route is None or clipferry_windows.clipboard_guest(host, workspace) != route:
        return b'u'
    if not os.environ.get('WAYLAND_DISPLAY'):
        return b'-'
    offered = _bounded_output(['wl-paste', '--list-types'], 65536, 4, 'list clipboard types')
    types = (offered or b'').splitlines()
    if b'image/png' in types:
        clipferry_windows.send_png(route)
        return b'p'
    if b'text/uri-list' in types or b'x-special/gnome-copied-files' in types:
        return b'n'
    for mime in ('text/plain;charset=utf-8', 'text/plain;charset=UTF-8', 'text/plain', 'UTF8_STRING'):
        if mime.encode() in types:
            data = _bounded_output(['wl-paste', '--no-newline', '--type', mime],
                                   clipferry_windows.PASTE_LIMIT, 4, 'read clipboard text')
            if not data:
                return b'n'
            if clipferry_windows.clipboard_status(route) != b'r':
                return b'-'
            return b'+' if clipferry_windows.copy_text(route, data) else b'-'
    return b'n'


def _fit_desktop(host, workspace, route, size):
    if len(size) != 4:
        return b'-'
    width, height = struct.unpack('>HH', size)
    if not width or not height or width % 2 or height % 2:
        return b'-'
    if route is None or clipferry_windows.clipboard_guest(host, workspace) != route:
        return b'u'
    result = sp.run(ssh(route.alias, 'screenferry-accessibility.exe', '--fit-desktop', str(width), str(height)),
                    stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=20)
    reply = re.fullmatch(rb'DESKTOP ([0-9]{1,4}) ([0-9]{1,4})\r?\n', result.stdout)
    if result.returncode or not reply:
        return b'-'
    width, height = int(reply[1]), int(reply[2])
    # Only a mode the video path can carry is a success.
    if (not 0 < width <= 5120 or not 0 < height <= 2304 or width % 2 or height % 2
            or (width + 15 & ~15) * (height + 15 & ~15) > 4096 * 2304):
        return b'-'
    return b'D' + struct.pack('>HH', width, height)


def _actions(channel, host, workspace, keyboard, route, allow_media, desktop_fit=False):
    # Only the local viewer owns the peer. App viewers check live baton ownership before requesting C.
    # The viewer sends D only while its mouse role is unpaused.
    with channel:
        try:
            while request := channel.recv(1):
                result = b'-'
                # Consume the size even when refusing, so it is never read as further requests.
                size = channel.recv(4, socket.MSG_WAITALL) if request == b'D' else b''
                try:
                    if request == b'M' and allow_media:
                        result = _open_mediaferry(host, workspace)
                    elif request == b'C' and keyboard:
                        result = _send_clipboard(host, workspace, route)
                    elif request == b'D' and desktop_fit:
                        result = _fit_desktop(host, workspace, route, size)
                except (OSError, ValueError, RuntimeError, sp.SubprocessError):
                    pass  # Never log clipboard contents or return diagnostics over the socket.
                channel.sendall(result)
        except OSError:
            return  # Viewer closed.


@contextmanager
def _viewer_channel(paste, control=None, viewer=None, actions=None, *, actions_media=True):
    env = _viewer_env()
    fds = []
    if control is not None:
        fds.append(control.fileno())
        env['SCREENFERRY_CONTROL_FD'] = str(control.fileno())
    with ExitStack() as children:
        def bridge(name, target, *args):
            server, child = socket.socketpair()
            children.enter_context(child)
            try:
                threading.Thread(target=target, args=(server, *args), daemon=True).start()
            except (OSError, RuntimeError):
                server.close()
                raise
            env[name] = str(child.fileno())
            fds.append(child.fileno())

        if paste:
            bridge('SCREENFERRY_PASTE_FD', _paste, paste)
        if actions:
            # Only primary-desktop viewers add the fourth, mouse-granted Fit Desktop permission.
            host, workspace, keyboard, desktop_fit = (*actions, False)[:4]
            # Pin the exact route on attachment even when automatic clipboard sharing is off.
            route = (paste or _clipboard_route(host, workspace)) if keyboard or desktop_fit else None
            if desktop_fit and route is not None:
                env['SCREENFERRY_VM_FIT_HINT'] = '1'
            bridge('SCREENFERRY_ACTIONS_FD', _actions, host, workspace, keyboard, route, actions_media,
                   desktop_fit)
        if viewer:
            import receiver_viewer
            try:
                bridge('SCREENFERRY_VIEWER_FD', receiver_viewer.relay, *viewer)
            except (OSError, RuntimeError):
                pass  # The optional control lane must never prevent viewing.
        yield dict(env=env, pass_fds=tuple(fds))


def _viewer_ready(data):
    return data.startswith(b'READY\n') or b'\nREADY\n' in data


def _viewer_error(data):
    # The viewer multiplexes status events and diagnostics on stderr. A former
    # attachment's paste state is neither an error nor a promise for the next one.
    return b'\n'.join(line for line in data.splitlines()
                      if line != b'READY' and not line.startswith((b'PASTE ', b'HEVC decoder: '))).decode(errors='replace').strip()


def _hevc_mode():
    mode = os.getenv('SCREENFERRY_HEVC', 'auto')
    return mode if mode in ('auto', 'software') else None


_LOW_UNAVAILABLE = 'This host does not support Low bandwidth. Update the host or turn off Low bandwidth.'


def _check_quality(low_bandwidth, text_clarity, allowed):
    if low_bandwidth and text_clarity:
        raise ValueError('Choose either Low bandwidth or Text clarity.')
    if not allowed and (low_bandwidth or text_clarity):
        choice = 'Low bandwidth' if low_bandwidth else 'Text clarity'
        raise ValueError(f'{choice} requires a Windows VM or a Windows app via a fleet host.')


def _viewer_supports(option):
    try:
        return sp.run([VIEWER, option], stdin=sp.DEVNULL, stdout=sp.DEVNULL,
                      stderr=sp.DEVNULL, timeout=3, env=_viewer_env()).returncode == 0
    except (OSError, sp.TimeoutExpired):
        return False


def _ssh_video(remote, local, low_bandwidth, text_clarity):
    if text_clarity and _viewer_supports('--probe-text-clarity'):
        command = '.local/bin/screenferry-serve-vm --codecs --text-clarity'
        try:
            probe = sp.run([*remote[:-1], command], stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=3)
            if not probe.returncode and probe.stdout == b'AVC AVC444\n':
                remote[-1] += ' --text-clarity'
                local.append('--text-clarity')
                return None
        except (OSError, sp.TimeoutExpired):
            pass
    hevc = _ssh_hevc(remote, low_bandwidth)
    if hevc:
        remote[-1] += ' --hevc'
    if low_bandwidth:
        remote[-1] += ' --low-bandwidth'
    return hevc


def _ssh_hevc(remote, low_bandwidth=False):
    # Probe over the already authenticated master, before claiming a head.
    # A missing codec can fall back to AVC. A missing data limit cannot.
    mode = _hevc_mode()
    if mode and not _viewer_supports('--probe-hevc'):
        mode = None
    if mode or low_bandwidth:
        command = '.local/bin/screenferry-serve-vm --codecs' + (' --low-bandwidth' if low_bandwidth else '')
        try:
            probe = sp.run([*remote[:-1], command], stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=3)
            if not probe.returncode:
                if probe.stdout == (b'AVC HEVC LOW\n' if low_bandwidth else b'AVC HEVC\n'):
                    return mode
                if low_bandwidth and probe.stdout == b'AVC LOW\n':
                    return None
        except (OSError, sp.TimeoutExpired):
            pass
    if low_bandwidth:
        raise RuntimeError(_LOW_UNAVAILABLE)
    return None


def _viewer_stopped(command):
    window = any(flag in command for flag in ('--window', '--show', '--baton'))
    action = 'Find the window again.' if window else 'Choose Connect to try again.'
    return f'The viewer stopped unexpectedly. {action}'


def _paste_events(previous, data, callback):
    if callback is not None:
        for line in (previous.rpartition(b'\n')[2] + data).split(b'\n')[:-1]:
            if line.startswith(b'PASTE '):
                callback(line[6:].decode('ascii', errors='replace'))


def _supervise(remote, local, path, cancel, ready, selector, control=None, child=None, paste=None, on_paste=None,
               *, low_bandwidth=False, text_clarity=False, actions=None):
    errors = {}
    master = view = link = None
    hevc = None

    def launch(command, **kwargs):
        process = sp.Popen(command, stderr=sp.PIPE, **kwargs)
        errors[process] = b''
        os.set_blocking(process.stderr.fileno(), False)
        selector.register(process.stderr, selectors.EVENT_READ, process)
        return process

    def attach():
        nonlocal view, link
        # Only the endpoints keep video fds. The launcher never copies video
        # or retains a duplicate that would mask EOF.
        a, b = socket.socketpair()
        with a, b:
            link = launch(remote, stdin=a, stdout=a)
            if view is None:
                # The SSH host and VM domain do not identify a fleet media workspace.
                with child, _viewer_channel(paste, child, actions=actions, actions_media=False) as options:
                    if hevc:
                        options['env']['SCREENFERRY_HEVC'] = hevc
                    view = launch(local, stdin=b, stdout=b, **options)
                selector.register(control, selectors.EVENT_READ)
            else:
                socket.send_fds(control, [b'V'], [b.fileno()])

    def failure():
        # An exit can race the selector. Include the underlying SSH error as
        # well as decoder/SDL diagnostics, without waiting on a live writer.
        details = []
        if master and view is not None and link is None and master.poll() is not None:
            action = 'Find the window again.' if '--window' in local else 'Choose Connect to reopen it.'
            details.append(f'The connection closed while this display was hidden. {action}')
        elif view is not None and view.returncode is not None and view.returncode < 0:
            # A signal leaves no final diagnostic. Earlier renderer warnings
            # are useful context, but do not explain how to get back in.
            details.append(_viewer_stopped(local))
        elif '--window' in local and not deadline:
            details.append('Lost the selected app window. Find the window again.')
        for process, tail in errors.items():
            data = tail + (process.stderr.read(4096) or b'')
            detail = _viewer_error(data) if process is view else data.decode(errors='replace').strip()
            if detail:
                details.append(detail[-400:])
        return RuntimeError('\n'.join(details) or 'The remote session ended. Reconnect to try again.')

    try:
        deadline = time.monotonic() + 20
        if path is None:
            # Tailscale SSH owns one duplex session, without a resumable
            # OpenSSH master or any clipboard, pause or viewer-control lane.
            a, b = socket.socketpair()
            with a, b, _viewer_channel(None) as options:
                link = launch(remote, stdin=a, stdout=a, **options)
                view = launch(local, stdin=b, stdout=b, **options)
        else:
            # Replace -S none only for this viewer. A foreground, non-persistent
            # master can be reaped even if cancelled during authentication.
            remote[remote.index('-S') + 1] = str(path)
            remote[1:1] = ['-oControlPersist=no', '-oForkAfterAuthentication=no']
            master_command = ['ssh', '-MN', *remote[1:-1]]
            # A missing master must fail the session, not silently authenticate again.
            remote[1:1] = ['-oControlMaster=no', '-oProxyCommand=false']
            master = launch(master_command, stdin=sp.DEVNULL, stdout=sp.DEVNULL)
        while not cancel.is_set():
            if master and view is None and path.is_socket():
                if '--dynamic' in local:
                    hevc = _ssh_video(remote, local, low_bandwidth, text_clarity)
                attach()
            for key, _ in selector.select(0.15 if view else 0.05):
                process = key.data
                if process is None:  # Drain control below, even if it arrived after select.
                    continue
                data = os.read(key.fd, 4096)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                if process is view and paste:
                    _paste_events(errors[process], data, on_paste)
                errors[process] = (errors[process] + data)[-4096:]
                if process is view and deadline and _viewer_ready(errors[view]):
                    deadline = None
                    ready()

            # Snapshot before draining: P is queued *before* the viewer shuts
            # down video. Never mistake that link's exit for a new link's EOF.
            ended = link if link and link.poll() is not None else None
            closed = False
            while view and control is not None:
                try:
                    request = control.recv(2, socket.MSG_DONTWAIT)
                except BlockingIOError:
                    break
                except ConnectionResetError:
                    request = b''
                if request == b'P' and link:
                    if link.stderr in selector.get_map():
                        selector.unregister(link.stderr)
                    _stop(link)
                    del errors[link]
                    link = None
                elif request == b'R' and link is None:
                    try:
                        attach()
                    except (BrokenPipeError, ConnectionResetError):
                        closed = True
                        break
                elif not request:
                    closed = True
                    break
                else:
                    raise RuntimeError('Invalid viewer control request.')

            disconnected = closed or (master and master.poll() is not None) or (ended and ended is link)
            if view and disconnected:
                # The normal close path can release the sockets before waitpid
                # sees the exit. Don't hang on a live viewer with no control fd.
                try:
                    view.wait(timeout=0.25)
                except sp.TimeoutExpired:
                    raise failure() from None
            if view and view.poll() == 0:
                return
            if disconnected or (view and view.returncode is not None):
                raise failure()
            if deadline and time.monotonic() >= deadline:
                raise RuntimeError('The display did not respond. Check the remote session and try again.')
    finally:
        for process in reversed(errors):
            _stop(process)


PASTE_MODES = ('standard', 'terminal', 'ctrl-v', 'ctrl-alt-v')


def _paste_mode(paste_mode, ctrl_v):
    if paste_mode is None:
        return 'ctrl-v' if ctrl_v else 'standard'
    if paste_mode not in PASTE_MODES:
        raise ValueError(f'Unknown clipboard paste mode: {paste_mode}')
    return paste_mode


def _clipboard_route(host, target, direct_alias=False):
    try:
        if direct_alias:
            return next((r for r in clipferry_windows.routes() if r.alias == host), None)
        return clipferry_windows.clipboard_guest(host, target)
    except (OSError, ValueError):
        return None


def _viewer_clipboard(command, host, target, ctrl_v, on_paste, *, direct_alias=False, paste_mode=None):
    # Keep the requested shortcut even if the mapping is missing. Falling
    # through to native Ctrl+V could paste unrelated text from Windows.
    mode = _paste_mode(paste_mode, ctrl_v)
    if mode == 'ctrl-v':
        command.append('--clipferry-ctrl-v')
    elif mode != 'standard':
        command.append(f'--clipferry-paste={mode}')
    route = _clipboard_route(host, target, direct_alias)
    if route is None and on_paste:
        on_paste('unmapped')
    return route


def connect(host, target, windows, cancel, ready, *, head=0, keyboard=True, mouse=True,
            clipboard=True, on_paste=None, ctrl_v=False, paste_mode=None, low_bandwidth=False,
            native_text=False, text_clarity=False):
    _check_quality(low_bandwidth, text_clarity, windows)
    if windows and clipboard and not keyboard:
        raise ValueError('Windows clipboard sharing requires the keyboard for this display.')
    remote, local = commands(host, target, windows, head=head, keyboard=keyboard, mouse=mouse,
                             native_text=native_text)
    paste = (_viewer_clipboard(local, host, target, ctrl_v, on_paste, paste_mode=paste_mode)
             if windows and clipboard else None)
    _ssh_view(remote, local, cancel, ready, paste, on_paste, low_bandwidth=low_bandwidth, text_clarity=text_clarity,
              actions=(host, target, keyboard, mouse and head == 0) if windows else None)


def _ssh_view(remote, local, cancel, ready, paste=None, on_paste=None, *, multiplex=True,
              low_bandwidth=False, text_clarity=False, actions=None):
    if not os.access(VIEWER, os.X_OK):
        raise RuntimeError('Run host/build-receiver on this laptop to receive a desktop.')
    if cancel.is_set():
        return
    if not multiplex:
        with selectors.DefaultSelector() as selector:
            _supervise(remote, local, None, cancel, ready, selector)
        return
    # Short, private (0700) path, independent of shared SSH aliases and TMPDIR.
    with tempfile.TemporaryDirectory(prefix='screenferry-', dir='/tmp') as directory, \
            selectors.DefaultSelector() as selector:
        control, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with control, child:
            _supervise(remote, local, Path(directory) / 'ssh', cancel, ready, selector, control, child, paste, on_paste,
                       low_bandwidth=low_bandwidth, text_clarity=text_clarity, actions=actions)


FLEET_TARGETS = {'linux': 'Linux workspace', 'windows': 'Windows VM'}
APP_TARGETS = {'windows': 'Windows', 'macos': 'macOS'}


def _bounded_output(command, limit, timeout, action):
    with sp.Popen(command, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, bufsize=0) as proc:
        try:
            raw = bytearray()
            deadline = time.monotonic() + timeout
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.select(max(0, deadline - time.monotonic())):
                    chunk = proc.stdout.read(limit + 1 - len(raw))
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > limit:
                        raise ValueError('Command output too large.')
                else:
                    raise TimeoutError(f'Timed out trying to {action}.')
            return None if proc.wait(timeout=2) else bytes(raw)
        finally:
            _stop(proc)


def _guest_reply(command, limit, timeout, action):
    data = _bounded_output(command, limit, timeout, action)
    if data is None:
        raise RuntimeError(f'Could not {action}. Check the guest host and signed-in session.')
    return data


def app_windows(host, workspace, target):
    """None means an explicit SSH guest. Never infer a guest from a hypervisor."""
    from fleet_apps import guest_command, parse_windows, WINDOW_LIMIT, LIST_TIMEOUT
    if target not in APP_TARGETS:
        raise ValueError('Choose a Windows or macOS window.')
    if workspace is None:
        return parse_windows(_guest_reply(guest_command(target, host, []), WINDOW_LIMIT, LIST_TIMEOUT, 'list windows'))
    from fleet_client import Tailnet
    return Tailnet(host, workspace, target).app_windows()


def installed_apps(host, workspace, target):
    from fleet_apps import launch_command, parse_apps, APP_LIMIT, LIST_TIMEOUT
    if target != 'windows':
        raise ValueError('Choose a Windows guest to list installed apps.')
    if workspace is None:
        return parse_apps(_guest_reply(launch_command(host), APP_LIMIT, LIST_TIMEOUT, 'list installed apps'))
    from fleet_client import Tailnet
    return Tailnet(host, workspace, target).installed_apps()


def launch_app(host, workspace, target, token):
    from fleet_apps import launch_command, parse_windows, WINDOW_LIMIT, LAUNCH_TIMEOUT
    if target != 'windows' or not isinstance(token, str) or not re.fullmatch('[0-9a-f]{32}', token):
        raise ValueError('Choose an installed Windows app from the list.')
    if workspace is None:
        return parse_windows(_guest_reply(launch_command(host, token), WINDOW_LIMIT, LAUNCH_TIMEOUT, 'open the app'))
    from fleet_client import Tailnet
    return Tailnet(host, workspace, target).launch_app(token)


def _password_profile(host, workspace, target, token):
    """Resolve a local provider and label without reading provider settings."""
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('Duplicate configuration key')
        return obj

    try:
        root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
        if not root.is_absolute():
            return None
        with open(root / 'screenferry/passwords.json', encoding='utf-8',
                  opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
            info = os.fstat(f.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
                return None
            config = json.load(f, object_pairs_hook=unique_object)

        if config.keys() != {'targets'} or not isinstance(config['targets'], list):
            return None
        routes = {}
        for row in config['targets']:
            if row.keys() != {'host', 'workspace', 'app', 'provider', 'profile'}:
                return None
            if row['host'] == host and row['workspace'] == workspace:
                app = row['app'].casefold()
                provider, name = row['provider'], row['profile']
                if (not app or app in routes or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', provider)
                        or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _.-]{0,23}', name)):
                    return None
                routes[app] = (provider, name)
        if not routes:
            return None

        # Recheck the selected ID, including uniqueness, before opening APPS3.
        (process,) = (w['app'] for w in app_windows(host, workspace, target) if w['id'] == token)
        return routes.get(process.casefold())
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        # Missing or invalid local settings and discovery errors must not block viewing.
        return None


def connect_app(host, workspace, target, token, keyboard, mouse, cancel, ready, *,
                clipboard=False, on_paste=None, ctrl_v=False, paste_mode=None, low_bandwidth=False, show=False,
                text_clarity=False):
    if show and (not workspace or keyboard or mouse or clipboard or ctrl_v or paste_mode):
        raise ValueError('Watch an agent through a fleet host without input or clipboard flags.')
    _check_quality(low_bandwidth, text_clarity, target == 'windows' and workspace is not None)
    if target not in APP_TARGETS or not re.fullmatch('[a-f0-9]{32}', token):
        raise ValueError('Choose a Windows or macOS window from the list.')
    if clipboard and (target != 'windows' or not keyboard):
        raise ValueError('Windows clipboard sharing requires the keyboard for this window.')
    if not os.access(VIEWER, os.X_OK):
        raise RuntimeError('Run host/build-receiver to receive application windows.')
    if cancel.is_set():
        return
    mask = str(int(keyboard) | (int(mouse) << 1))
    baton = workspace is not None and target == 'windows' and mask != '0' and not show
    # Keep guest window titles out of process listings and diagnostics.
    title = f'{APP_TARGETS[target]} app on {host} — Screenferry'
    if not show and not baton:
        title += f' — {_inputs(keyboard, mouse)}'
    command = [str(VIEWER), title]
    if workspace is None:
        from fleet_apps import guest_command
        remote = guest_command(target, host, [token, mask])
        view_command = [*command, '--window', mask]
        paste = (_viewer_clipboard(view_command, host, None, ctrl_v, on_paste,
                                   direct_alias=True, paste_mode=paste_mode)
                 if clipboard else None)
        _ssh_view(remote, view_command, cancel, ready, paste, on_paste)
    else:
        from fleet_client import Tailnet
        profile = None
        if show:
            # APPS2 offers both roles but neither is selected until explicit takeover.
            route = ('APPS2', token)
            view_command = [*command, '--fleet', '3', '--show']
        else:
            route = ('APPS3' if baton else 'APPS1', token, mask)
            view_command = [*command, '--fleet', mask, '--baton' if baton else '--window']
            if baton and keyboard:
                profile = _password_profile(host, workspace, target, token)
                if cancel.is_set():
                    return
        with Tailnet(host, workspace, target).channel(*route) as data:
            paste = (_viewer_clipboard(view_command, host, workspace, ctrl_v, on_paste,
                                       paste_mode=paste_mode)
                     if clipboard else None)
            if profile:
                view_command.extend(['--password-profile', *profile])
            _fleet_view(None, data, view_command, cancel, ready, paste, on_paste, windows=target == 'windows',
                        actions=(host, workspace, keyboard) if baton else None,
                        low_bandwidth=low_bandwidth, text_clarity=text_clarity)


def app_label(label, host, keyboard, mouse):
    return f'{_inputs(keyboard, mouse).capitalize()} · {label} on {host}'


def fleet_label(workspace, keyboard, mouse, target='linux'):
    return f'{FLEET_TARGETS[target]} {workspace} ({_inputs(keyboard, mouse)})'


class FleetDisplayLost(RuntimeError):
    """The display ended unexpectedly, without changing its authorization."""
    def __init__(self, message, *, reported=False):
        super().__init__(message)
        self.reported = reported


_DISPLAY_UNAVAILABLE = b'ERROR Display unavailable. Check the fleet host.\n'


def _fleet_view(control, data, command, cancel, ready, paste=None, on_paste=None, *, retry_display=False,
                viewer=None, actions=None, windows=False, low_bandwidth=False, text_clarity=False):
    # Keep both TLS sockets in one thread. SSL reads can consume multiple
    # records; pending() must be drained even when the TCP socket goes idle.
    # Each application has a dedicated connection, no desktop CONTROL lease.
    if control is not None:
        control.setblocking(False)
    # App streams have no preliminary OK. A TLS ticket can make the socket readable
    # before the viewer sends its greeting; never block the reverse direction.
    data.setblocking(False)
    # Bound backpressure from a stuck decoder; keep the reverse direction
    # on a pipe so concurrent, short feedback and input writes stay atomic.
    video, child = socket.socketpair()
    with video, selectors.DefaultSelector() as selector:
        with child, _viewer_channel(paste, viewer=viewer, actions=actions) as options:
            if windows:
                from fleet_tailnet import DISPLAY_ALPN, LOW_DISPLAY_ALPN, TEXT_DISPLAY_ALPN
                protocol = data.selected_alpn_protocol() if ssl.HAS_ALPN and isinstance(data, ssl.SSLSocket) else None
                if low_bandwidth:
                    if protocol not in (LOW_DISPLAY_ALPN, TEXT_DISPLAY_ALPN):
                        raise RuntimeError(_LOW_UNAVAILABLE)
                    # A pre-upgrade viewer must not start a normal-rate session.
                    command = [*command, '--low-bandwidth']
                if text_clarity and protocol == TEXT_DISPLAY_ALPN and _viewer_supports('--probe-text-clarity'):
                    command = [*command, '--text-clarity']
                else:
                    mode = _hevc_mode()
                    if mode and protocol in (DISPLAY_ALPN, LOW_DISPLAY_ALPN, TEXT_DISPLAY_ALPN):
                        options['env']['SCREENFERRY_HEVC'] = mode
            view = sp.Popen(command, stdin=child, stdout=sp.PIPE, stderr=sp.PIPE, bufsize=0, **options)
        stage = 'start'
        try:
            video.settimeout(1)
            if control is not None:
                selector.register(control, selectors.EVENT_READ)
            for source in (data, view.stdout, view.stderr):
                selector.register(source, selectors.EVENT_READ)
            last_video = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
            deadline = last_video + 25_000_000_000
            errors = b''
            while not cancel.is_set():
                stage = 'wait for video'
                pending = data.pending() or (control is not None and control.pending())
                events = selector.select(0 if pending else .1)
                # Check before draining either direction. A buffered heartbeat
                # after laptop sleep must not revive an expired input route.
                now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                if deadline and now >= deadline:
                    raise RuntimeError('The fleet display did not start. Check the selected workspace.')
                if not deadline and now - last_video >= 10_000_000_000:
                    raise RuntimeError('Lost contact with the fleet display. Reconnect to try again.')
                sources = [key.fileobj for key, _ in events]
                if control is not None and (control in sources or control.pending()):
                    try:
                        signal = control.recv(128)
                    except ssl.SSLWantReadError:
                        pass  # TLS session ticket, not an application message.
                    else:
                        if retry_display and signal == _DISPLAY_UNAVAILABLE:
                            raise FleetDisplayLost('Fleet display unavailable.', reported=True)
                        raise RuntimeError('Fleet workspace disconnected. Reconnect to try again.')
                if view.stderr in sources:
                    chunk = view.stderr.read(4096)
                    if paste:
                        _paste_events(errors, chunk, on_paste)
                    errors = (errors + chunk)[-4096:]
                    if deadline and _viewer_ready(errors):
                        deadline = None
                        ready()
                if view.stdout in sources:
                    stage = 'viewer output'
                    packet = view.stdout.read(4096)
                    if not packet:
                        if view.wait(timeout=1) == 0:
                            return
                        errors += view.stderr.read(4096)
                        detail = _viewer_error(errors)[-400:]
                        if view.returncode < 0:
                            detail = f'{_viewer_stopped(command)}\n{detail}'.rstrip()
                        raise RuntimeError(detail or 'Fleet viewer stopped.')
                    stage = 'send controls'
                    data.settimeout(1)
                    data.sendall(packet)
                    data.setblocking(False)
                if data in sources or data.pending():
                    stage = 'receive video'
                    try:
                        packet = data.recv(65536)
                    except ssl.SSLWantReadError:
                        pass
                    else:
                        if not packet:
                            if control is None:
                                raise RuntimeError('Window unavailable or closed. Find windows again.')
                            raise FleetDisplayLost('Fleet display disconnected. Reconnect to try again.')
                        last_video = now
                        stage = 'deliver video'
                        video.sendall(packet)
        except (OSError, RuntimeError, sp.SubprocessError) as exc:
            # Detached launchers discard stderr. Correlate the viewer's Fit
            # and decode events by PID without logging its title or data.
            if '--baton' in command and not cancel.is_set():
                syslog.syslog(syslog.LOG_WARNING, f'Screenferry app viewer={view.pid} stage={stage} '
                             f'error={type(exc).__name__} exit={view.poll()}')
            raise
        finally:
            _stop(view)
            view.stdout.close()


def connect_fleet(host, workspace, keyboard, mouse, cancel, ready, *, target='linux', resume=False,
                  clipboard=False, on_paste=None, ctrl_v=False, paste_mode=None, reconnect=False, low_bandwidth=False,
                  text_clarity=False):
    # fleet_config imports this module for the SSH VM command.
    from fleet_client import Tailnet
    from ipad_input import role_mask

    if target not in FLEET_TARGETS:
        raise ValueError('Choose Linux or Windows for the fleet display.')
    _check_quality(low_bandwidth, text_clarity, target == 'windows')
    if resume and target != 'linux':
        raise ValueError('Only a Linux fleet display can resume a workspace.')
    if clipboard and (target != 'windows' or not keyboard):
        raise ValueError('Windows clipboard sharing requires the keyboard for this display.')
    if reconnect and target != 'windows':
        raise ValueError('Automatic display reattachment is only supported for Windows.')
    client = Tailnet(host, workspace, target)
    roles = [role for role, on in [('keyboard', keyboard), ('mouse', mouse)] if on]
    title = f'{fleet_label(workspace, keyboard, mouse, target)} on {host} — Screenferry'
    command = [str(VIEWER), title, '--fleet', str(role_mask(roles))]
    if target == 'windows':
        command.append('--dynamic')
    if not os.access(VIEWER, os.X_OK):
        raise RuntimeError('Run host/build-receiver on this laptop to receive a desktop.')
    if cancel.is_set():
        return
    display = 'display,resume' if resume else 'display'
    with client.channel('CONTROL', ','.join([display, *roles])) as control:
        ticket = client._reply(control, rb'PROBE ([a-f0-9]{32})')[1].decode('ascii')
        with client.channel('DATA', ticket) as probe:
            control.sendall(client._reply(probe, rb'PROOF [a-f0-9]{32}')[0])
            client._reply(control, b'READY')
        late_error = False
        control_timeout = control.gettimeout() if reconnect else None
        start_reply = rb'(?:START ([a-f0-9]{32})|ERROR [^\n]+)'
        while not cancel.is_set():
            if reconnect:
                # Render I/O is nonblocking, whereas the same-grant protocol
                # request must wait for the broker's fresh START response.
                control.settimeout(control_timeout)
            control.sendall(b'REQUEST\n')
            start = client._reply(control, start_reply)
            if late_error and start[0] == _DISPLAY_UNAVAILABLE:
                start = client._reply(control, start_reply)
            if not start[1]:
                raise RuntimeError(f'Display unavailable. Check the {FLEET_TARGETS[target]} on the fleet host.')
            if cancel.is_set():
                return

            presented = False

            def presented_frame():
                nonlocal presented
                presented = True
                ready()

            try:
                ticket = start[1].decode('ascii')
                with client.channel('DATA', ticket) as data:
                    client._reply(data, b'OK')
                    if not cancel.is_set():
                        # Never contact a guest before the host grants input.
                        view_command = command.copy() if clipboard else command
                        paste = (_viewer_clipboard(view_command, host, workspace, ctrl_v, on_paste,
                                                   paste_mode=paste_mode)
                                 if clipboard else None)
                        _fleet_view(control, data, view_command, cancel, presented_frame if reconnect else ready,
                                    paste, on_paste, retry_display=reconnect, viewer=(client, ticket),
                                    actions=(host, workspace, keyboard, mouse) if target == 'windows' else None,
                                    windows=target == 'windows', low_bandwidth=low_bandwidth, text_clarity=text_clarity)
                return  # The owner closed the viewer; never open it again.
            except FleetDisplayLost as exc:
                if not reconnect or not presented or cancel.is_set():
                    raise
                # Reuse this exact live CONTROL grant. Never renew it on
                # CONTROL EOF, an explicit revocation, or a host denial.
                late_error = not exc.reported


def _kvm_host(host):
    label = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
    return (len(host) <= 253 and not host.rpartition('.')[2].isdigit()
            and all(re.fullmatch(label, part) for part in host.split('.')))


def connect_kvm(host, keyboard, mouse, cancel, ready):
    if not _kvm_host(host):
        raise ValueError('Expected a Tailscale node name without a username.')
    mask = str(int(keyboard) | (int(mouse) << 1))
    remote = ['tailscale', 'ssh', 'root@' + host, '/usr/local/bin/kvmferry serve ' + mask]
    title = f'KVM on {host} — Screenferry — {_inputs(keyboard, mouse)}'
    if keyboard:
        title += ' · Ctrl+Alt+V types local clipboard'
    _ssh_view(remote, [str(VIEWER), title, '--kvm', mask], cancel, ready, multiplex=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('host', help='Tailscale node name or FQDN for --kvm, full MagicDNS name for --fleet, '
                                     'otherwise SSH alias or user@host')
    parser.add_argument('target', nargs='?', help='Fleet workspace ID, libvirt domain name or desktop display name')
    parser.add_argument('--target', dest='fleet_target', choices=FLEET_TARGETS | APP_TARGETS,
                        help='Platform for a fleet display or application window')
    apps = parser.add_mutually_exclusive_group()
    apps.add_argument('--list-windows', action='store_true', help='List Mac or Windows guest windows as JSON')
    apps.add_argument('--list-apps', action='store_true', help='List installed Windows apps as JSON')
    apps.add_argument('--launch-app', metavar='ID', help='Open a listed Windows app and print matching windows as JSON')
    apps.add_argument('--window', metavar='ID', help='Receive one listed guest window, not a display')
    apps.add_argument('--show', metavar='ID', help='Watch a fleet app. F8 takes control; F9 returns it to the agent.')
    apps.add_argument('--continue-show', metavar='ID', help='Return control after a disconnected takeover')
    parser.add_argument('--resume', action='store_true',
                        help='Ask to resume a disconnected workspace if this Linux fleet display is empty')
    parser.add_argument('--keyboard', action='store_true', help='Share this keyboard with the focused viewer')
    parser.add_argument('--mouse', action='store_true', help='Share the pointer with the focused viewer')
    parser.add_argument('--view-only', action='store_true', help='Disable both keyboard and mouse for --kvm')
    parser.add_argument('--reconnect', action='store_true',
                        help='Reattach an interrupted Windows fleet display without renewing its permissions')
    parser.add_argument('--clipferry-ctrl-v', action='store_true',
                        help='Enable mapped Windows clipboard paste via Ctrl+V in the focused viewer')
    parser.add_argument('--clipferry-paste', choices=PASTE_MODES,
                        help='Enable mapped Windows clipboard paste with the selected shortcut mode')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--kvm', action='store_true', help='Control a NanoKVM over Tailscale SSH (both inputs by default when USB is ready)')
    mode.add_argument('--fleet', action='store_true', help='Receive a fleet display over Tailscale (view only unless input is selected)')
    mode.add_argument('--head', choices=('0', '1'), help='VM display (default: 0)')
    mode.add_argument('--desktop', action='store_true', help='View the named desktop display instead of a VM')
    mode.add_argument('--copy-clipboard', action='store_true', help='Copy UTF-8 stdin to the mapped Windows clipboard and exit')
    mode.add_argument('--check-clipboard', action='store_true', help='Check the mapped Windows clipboard without copying anything')
    parser.add_argument('--native-text', action='store_true',
                        help='Use the local input method on a Linux SSH desktop instead of the remote layout')
    quality = parser.add_mutually_exclusive_group()
    quality.add_argument('--low-bandwidth', action='store_true', help='Limit bandwidth for a Windows VM or fleet app')
    quality.add_argument('--text-clarity', action='store_true',
                         help='Prefer software 4:4:4 for sharper colored text in a Windows VM or fleet app')
    args = parser.parse_args(argv)
    fleet_target = args.fleet_target or 'linux'
    show = args.show is not None
    handback = args.continue_show is not None
    catalog = args.list_apps or args.launch_app is not None
    app = args.list_windows or args.window is not None or show or handback or catalog
    if catalog and (fleet_target != 'windows' or args.keyboard or args.mouse or args.low_bandwidth or args.text_clarity):
        parser.error('Installed apps require --target windows without input or video options')
    if args.launch_app is not None and not re.fullmatch('[a-f0-9]{32}', args.launch_app):
        parser.error('Choose an ID from --list-apps')
    if (show or handback) and (not args.fleet or args.keyboard or args.mouse or args.clipferry_ctrl_v or args.clipferry_paste):
        parser.error('Watching and returning control require --fleet without keyboard, mouse or clipboard flags')
    if handback and not re.fullmatch('[a-f0-9]{32}', args.continue_show):
        parser.error('Use the original window ID to return control')
    if args.native_text and (not args.desktop or app):
        parser.error('--native-text requires a Linux --desktop connection')
    if args.view_only and (not args.kvm or args.keyboard or args.mouse):
        parser.error('--view-only requires --kvm without --keyboard or --mouse')
    if args.kvm:
        if app or args.target is not None or args.fleet_target:
            parser.error('--kvm takes a host and optional --keyboard, --mouse or --view-only')
        if not _kvm_host(args.host):
            parser.error('--kvm requires a Tailscale node name or FQDN without a username')
    elif app:
        if fleet_target not in APP_TARGETS or args.desktop or args.head or args.copy_clipboard or args.check_clipboard or args.resume:
            parser.error('Window commands require --target windows or --target macos and no display options')
        if args.fleet != bool(args.target):
            parser.error('Specify a workspace only with --fleet; otherwise use the signed-in guest SSH host')
        if args.list_windows and (args.keyboard or args.mouse):
            parser.error('Listing windows cannot share input')
    elif not args.target or fleet_target not in FLEET_TARGETS:
        parser.error('A display requires a workspace, domain or display name and a supported target')
    elif (args.fleet_target or args.keyboard or args.mouse) and not args.fleet:
        parser.error('--target requires --fleet or a window command; --keyboard and --mouse also support --kvm')
    if args.low_bandwidth or args.text_clarity:
        vm = not (app or args.fleet or args.desktop or args.kvm or args.copy_clipboard or args.check_clipboard)
        fleet_view = args.fleet and fleet_target == 'windows' and not (args.list_windows or handback)
        if not (vm or fleet_view):
            parser.error('--low-bandwidth and --text-clarity require a Windows VM or Windows fleet app')
    if args.resume and (not args.fleet or fleet_target != 'linux'):
        parser.error('--resume requires a Linux --fleet display')
    if args.reconnect and (app or not args.fleet or fleet_target != 'windows'):
        parser.error('--reconnect requires a Windows --fleet display')
    if args.clipferry_ctrl_v and args.clipferry_paste and args.clipferry_paste != 'ctrl-v':
        parser.error('--clipferry-ctrl-v conflicts with --clipferry-paste')
    clip_enabled = bool(args.clipferry_ctrl_v or args.clipferry_paste)
    paste_mode = _paste_mode(args.clipferry_paste, args.clipferry_ctrl_v) if clip_enabled else None
    if clip_enabled and ((not app and not args.fleet) or fleet_target != 'windows'):
        parser.error('Windows clipboard paste flags require a Windows --fleet display or Windows window')
    if clip_enabled and not args.keyboard:
        parser.error('Windows clipboard paste flags require --keyboard')
    head = int(args.head or 0)

    def ready():
        target = args.target if args.desktop else f'{args.target} head {head}'
        if args.kvm:
            target = f'KVM ({_inputs(args.keyboard, args.mouse)})'
        elif app:
            target = f'{APP_TARGETS[fleet_target]} application window'
        elif args.fleet:
            target = fleet_label(args.target, args.keyboard, args.mouse, fleet_target)
        detail = '' if app or args.kvm or args.fleet or args.desktop else ' See the viewer title for Windows paste status.'
        # Fleet VDI uses the complete first stdout line as its ready signal.
        # Keep optional control hints off that pipe: it closes after readiness.
        print(f'Connected to {target} on {args.host}. F11 toggles full screen.{detail}', flush=True)
        if show:
            print('F8 takes control. F9 lets the agent continue.', file=sys.stderr)
        elif args.window and args.fleet and fleet_target == 'windows' and (args.keyboard or args.mouse):
            print('Click or type to take control of this window. Release control on the strip.', file=sys.stderr)

    cancel = threading.Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: cancel.set())
    try:
        if args.kvm:
            if not (args.view_only or args.keyboard or args.mouse):
                from kvm_tether import usb_ready
                args.keyboard = args.mouse = usb_ready(args.host)
            connect_kvm(args.host, args.keyboard, args.mouse, cancel, ready)
        elif args.list_windows:
            print(json.dumps(app_windows(args.host, args.target, fleet_target), ensure_ascii=False))
        elif args.list_apps:
            print(json.dumps(installed_apps(args.host, args.target, fleet_target), ensure_ascii=False))
        elif args.launch_app is not None:
            print(json.dumps(launch_app(args.host, args.target, fleet_target, args.launch_app), ensure_ascii=False))
        elif handback:
            from fleet_client import Tailnet
            Tailnet(args.host, args.target, fleet_target).continue_show(args.continue_show)
            print('Control returned to the agent.')
        elif app:
            connect_app(args.host, args.target, fleet_target, args.show if show else args.window,
                        args.keyboard, args.mouse, cancel, ready, clipboard=clip_enabled,
                        paste_mode=paste_mode, show=show, low_bandwidth=args.low_bandwidth, text_clarity=args.text_clarity)
        elif args.fleet:
            connect_fleet(args.host, args.target, args.keyboard, args.mouse, cancel, ready,
                          target=fleet_target, resume=args.resume, reconnect=args.reconnect,
                          clipboard=clip_enabled, paste_mode=paste_mode,
                          low_bandwidth=args.low_bandwidth, text_clarity=args.text_clarity)
            print('Disconnected.', flush=True)
        elif args.copy_clipboard or args.check_clipboard:
            route = clipferry_windows.clipboard_guest(args.host, args.target)
            if not route:
                raise ValueError('No clipboard guest configured for that host and VM.')
            status = clipferry_windows.clipboard_status(route)
            if status != b'r':
                raise RuntimeError({b'l': clipferry_windows.DESKTOP_HINT,
                                    b'b': 'Windows clipboard busy. Retry when it is free.',
                                    b'u': 'Windows paste unavailable. Check guest SSH and update the signed-in broker.'}[status])
            if args.check_clipboard:
                print('Windows clipboard ready. No text copied.')
            elif clipferry_windows.copy_text(route, sys.stdin.buffer.read(clipferry_windows.PASTE_LIMIT + 1)):
                print('Copied to Windows. Use Ctrl+V in the guest.')
            else:
                raise RuntimeError('Windows clipboard copy failed. Check text size, SSH and the signed-in broker.')
        else:
            connect(args.host, args.target, not args.desktop, cancel, ready, head=head,
                    native_text=args.native_text, low_bandwidth=args.low_bandwidth, text_clarity=args.text_clarity)
    except (OSError, ValueError, RuntimeError, sp.SubprocessError) as exc:
        raise SystemExit(f'Screenferry: {exc}') from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == '__main__':
    main()
