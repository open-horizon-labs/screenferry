"""An explicitly authorized forwarding session. No keyboard data is stored or logged."""

import json
import os
from pathlib import Path
import socket
import subprocess
import time

import dbus
from gi.repository import GLib

from hid_descriptor import keyboard, mouse

RUNTIME = Path(os.environ['XDG_RUNTIME_DIR'])
LOGIN = 'org.freedesktop.login1'


def target():
    matches = []
    for path in (RUNTIME / 'daylight-display').glob('*.json'):
        try:
            state = json.loads(path.read_text())
            if state.get('vision') and state.get('phase') == 'displaying':
                os.kill(state['pid'], 0)
                matches.append(path.stem)
        except (OSError, ValueError):
            continue
    if len(matches) != 1:
        raise SystemExit('Start one Vision Pro display with Share pointer enabled first.')
    return matches[0]


def run_forwarder(bridge, auto):
    # Only the internal keyboard and trackpad on the same platform device.
    candidates = []
    for kbd in Path('/dev/input/by-path').glob('platform-*-event-kbd'):
        pad = kbd.with_name(kbd.name.removesuffix('kbd')+'mouse')
        if pad.exists():
            candidates.append((str(kbd.resolve()), str(pad.resolve())))
    if len(candidates) != 1:
        raise SystemExit('Expected one built-in keyboard and trackpad pair.')
    kbd, pad = candidates[0]
    viewer = target() if auto else ''
    session = os.environ['XDG_SESSION_ID']
    endpoint = bridge.Attach(session, viewer, timeout=35).take()
    # Keep the command in the foreground: Ctrl+C or losing the terminal closes
    # the socket. DeviceAllow scopes access to the two approved event nodes.
    with socket.socket(fileno=endpoint) as channel:
        cmd = ['systemd-run', '--collect', '--quiet', '--wait', '--pipe', '--unit=screenferry-input',
               '--description=Screenferry: forward built-in keyboard and trackpad to Vision Pro',
               f'--uid={os.getuid()}', f'--gid={os.getgid()}', '-p', 'SupplementaryGroups=input',
               '-p', 'DevicePolicy=closed', '-p', f'DeviceAllow={kbd} r', '-p', f'DeviceAllow={pad} r',
               '-p', 'NoNewPrivileges=yes', '-p', 'PrivateNetwork=yes', '-p', 'LimitCORE=0',
               '-p', f'BindsTo=session-{session}.scope',
               str(Path(__file__).resolve().parents[2] / 'build/screenferry-input'), kbd, pad]
        print('Swipe with four fingers to release input, or run tools/share-input local.', flush=True)
        with subprocess.Popen(cmd, stdin=channel, stdout=channel) as proc:
            channel.close()
            raise SystemExit(proc.wait())


class Sharing:
    def __init__(self, bus, send):
        self.bus = bus
        self.send = send
        self.channel = None
        self.viewer = None
        self.mode = 'Linux'
        self.last = {}
        self.focus = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.address = RUNTIME / 'screenferry-input.sock'
        self.address.unlink(missing_ok=True)
        self.focus.bind(str(self.address))
        self.focus.setblocking(False)
        GLib.io_add_watch(self.focus.fileno(), GLib.IO_IN, self.focus_event)
        GLib.timeout_add(400, self.guard)

    def close(self):
        self.stop()
        self.focus.close()
        self.address.unlink(missing_ok=True)

    def active(self):
        props = self.login.GetAll(LOGIN+'.Session', timeout=1)
        return (props['Active'] and not props['LockedHint'] and not props['Remote'] and
                props['User'][0] == os.getuid() and props['Type'] == 'wayland')

    def start(self, session, viewer):
        if self.channel:
            raise RuntimeError('Input is already being shared')
        mgr = dbus.Interface(self.bus.get_object(LOGIN, '/org/freedesktop/login1'), LOGIN+'.Manager')
        self.login = dbus.Interface(self.bus.get_object(LOGIN, mgr.GetSession(session)),
                                    'org.freedesktop.DBus.Properties')
        if not self.active():
            raise RuntimeError('Unlock the local Wayland session first')
        # The laptop's approval menu blocked the main loop. Process any
        # heartbeats or disconnect that arrived while it was open.
        if viewer:
            self.focus_event(None, None)
        if viewer and time.monotonic()-self.last.get(viewer, -float('inf')) > 3:
            raise RuntimeError('Enable Share pointer on the connected headset first')
        self.viewer = viewer
        self.channel, client = socket.socketpair(type=socket.SOCK_SEQPACKET)
        self.channel.setblocking(False)
        self.watch = GLib.io_add_watch(self.channel.fileno(), GLib.IO_IN|GLib.IO_HUP|GLib.IO_ERR, self.forward)
        self.command(b'L' if viewer else b'V')
        with client:
            return dbus.types.UnixFd(client)

    def command(self, data):
        try:
            self.channel.send(data)
        except OSError:
            self.stop()

    def guard(self):
        if self.channel:
            try:
                if self.active() and (not self.viewer or time.monotonic()-self.last.get(self.viewer, 0) < 3):
                    self.command(b'.')
                else:
                    self.stop()
            except dbus.DBusException:
                self.stop()
        return True

    def focus_event(self, source, condition):
        while True:
            try:
                data = self.focus.recv(32)
            except BlockingIOError:
                return True
            if len(data) == 17:
                self.focus_change(data)

    def focus_change(self, data):
        viewer, event = data[:16].decode('ascii', 'ignore'), data[16]
        if event == 4:
            self.last[viewer] = time.monotonic()
        elif event == 5:
            self.last.pop(viewer, None)
        if self.channel and viewer == self.viewer:
            if event == 5:
                self.stop()
            elif event in (0, 1, 2, 3):
                # A hidden pointer isn't proof of focus loss. Arm transfer on
                # leave, then require a click outside or an explicit focus change.
                self.command((b'O', b'L', b'L', b'V')[event])

    def forward(self, source, condition):
        try:
            data = self.channel.recv(32)
            if data in (b'L', b'V'):
                self.mode = 'Linux' if data == b'L' else 'Vision Pro'
                print('Keyboard:', self.mode)
                subprocess.Popen(['notify-send', '-a', 'Screenferry', '-t', '1600', 'Keyboard: ' + self.mode])
            elif (data[:2] == b'\xa1\x01' and len(data)==10) or (data[:2] == b'\xa1\x02' and len(data)==7):
                self.send(data)
            else:
                self.stop()
                return False
        except OSError:
            self.stop()
            return False
        return True

    def stop(self):
        if self.channel:
            GLib.source_remove(self.watch)
            self.channel.close()
            self.channel = None
            self.viewer = None
            self.mode = 'Linux'
            try:
                self.send(keyboard())
                self.send(mouse())
            except OSError:
                pass
            print('Keyboard and trackpad released.')
