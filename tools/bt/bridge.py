"""One approved Bluetooth peer, two encrypted HID channels, opt-in input forwarding."""

import ctypes
from pathlib import Path
import signal
import socket
import subprocess
import sys

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib, GLibUnix

from hid_descriptor import REPORT_DESCRIPTOR, control_reply, reports
from sharing import Sharing, run_forwarder

BLUEZ = 'org.bluez'
AGENT = 'org.bluez.Agent1'
ADAPTER = 'org.bluez.Adapter1'
PROPS = 'org.freedesktop.DBus.Properties'
UUID = '00001124-0000-1000-8000-00805f9b34fb'
NAME = 'org.screenferry.Input'
PATH = '/org/screenferry/Input'
CONTROL, INTERRUPT = 17, 19


def rejected(message):
    return dbus.DBusException(message, name='org.bluez.Error.Rejected')


class Pairing(dbus.service.Object):
    peer = None

    def approve(self, device, prompt):
        if self.peer is not None:
            raise rejected('A device was already approved')
        address = device.split('/dev_')[-1].replace('_', ':')
        result = subprocess.run(['timeout', '22', 'omarchy-menu-select',
                                 f'Screenferry · {address}', 'Cancel', prompt],
                                stdout=subprocess.PIPE, text=True)
        if result.returncode or result.stdout.strip() != prompt:
            raise rejected('Pairing not confirmed on the laptop')
        self.peer = device
        print('Pairing confirmed on laptop.')

    @dbus.service.method(AGENT, 'ou', '')
    def RequestConfirmation(self, device, passkey):
        self.approve(device, f'Pair if the headset shows {passkey:06d}')

    @dbus.service.method(AGENT, 'o', '')
    def RequestAuthorization(self, device):
        self.approve(device, 'Pair with this headset')

    @dbus.service.method(AGENT, 'os', '')
    def AuthorizeService(self, device, uuid):
        if device != self.peer or uuid != UUID:
            raise rejected('Not the approved HID connection')

    @dbus.service.method(AGENT, '', '')
    def Cancel(self):
        self.peer = None

    @dbus.service.method(AGENT, '', '')
    def Release(self):
        self.peer = None


class Bridge(dbus.service.Object):
    def __init__(self, session, bus, adapter, pairing):
        super().__init__(session, PATH)
        self.bus = bus
        self.adapter = adapter
        self.pairing = pairing
        self.channels = {}
        self.loop = GLib.MainLoop()
        self.sending = None
        self.sharing = Sharing(bus, lambda data: self.channels[INTERRUPT].sendall(data))
        GLib.timeout_add_seconds(600, self.pairing_timeout)

    def pairing_timeout(self):
        if len(self.channels) < 2:
            self.loop.quit()
        return False

    def paired(self, device):
        props = dbus.Interface(self.bus.get_object(BLUEZ, device), PROPS)
        return props.Get('org.bluez.Device1', 'Paired')

    def accept(self, source, condition, listener, port):
        try:
            link, (address, _) = listener.accept()
        except OSError as exc:
            print('HID accept:', exc)
            return True
        device = self.adapter + '/dev_' + address.replace(':', '_')
        try:
            if not self.paired(device):
                raise rejected('Not paired')
            if self.pairing.peer is None and not self.channels:
                self.pairing.approve(device, 'Use this paired device for input sharing')
            if self.pairing.peer != device or port in self.channels or (self.channels and self.device != device):
                raise rejected('Unexpected HID channel')
        except dbus.DBusException as exc:
            print('Declined HID channel:', exc)
            link.close()
            return True
        link.setblocking(False)
        self.device = device
        self.channels[port] = link
        GLib.io_add_watch(link.fileno(), GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.receive, port)
        print(f'HID channel {port} connected.')
        if len(self.channels) == 2:
            dbus.Interface(self.bus.get_object(BLUEZ, self.adapter), PROPS).Set(
                ADAPTER, 'Discoverable', dbus.Boolean(False))
            print('Keyboard and mouse connected. No input sent yet.')
        return True

    def receive(self, source, condition, port):
        link = self.channels[port]
        try:
            packet = link.recv(256)
            if packet and packet != b'\x15':  # virtual cable unplug
                if port == CONTROL:
                    reply = control_reply(packet)
                    if reply is not None:
                        link.sendall(reply)
                return True
        except OSError as exc:
            print('HID receive:', exc)
        print('Headset disconnected. Ending input sharing.')
        self.loop.quit()
        return False

    def send_next(self):
        report = next(self.sending, None)
        if report is None:
            self.sending = None
            print('Test reports sent.')
            return False
        try:
            self.channels[INTERRUPT].sendall(report)
        except OSError as exc:
            print('HID send:', exc)
            self.loop.quit()
            return False
        return True

    def connected(self):
        return len(self.channels) == 2 and self.pairing.peer == self.device and self.paired(self.device)

    @dbus.service.method(NAME, 'ss', 'h')
    def Attach(self, session, viewer):
        if not session.isalnum() or (viewer and (len(viewer)!=16 or not all(c in '0123456789abcdef' for c in viewer))):
            raise rejected('Invalid local session or viewer')
        if self.sharing.channel:
            raise rejected('Input is already being shared')
        if not self.connected() or self.sending is not None:
            raise rejected('Connect the headset first and finish any test')
        label = 'Switch with Screenferry' if viewer else 'Send keyboard and trackpad to Vision Pro'
        choice = subprocess.run(['timeout', '22', 'omarchy-menu-select',
                                 'Share input? Four-finger swipe stops sharing.', 'Cancel', label],
                                stdout=subprocess.PIPE, text=True)
        if choice.returncode or choice.stdout.strip() != label:
            raise rejected('Input sharing not confirmed')
        try:
            return self.sharing.start(session, viewer)
        except RuntimeError as exc:
            raise rejected(str(exc)) from exc

    @dbus.service.method(NAME, 's', 's')
    def Run(self, action):
        if action == 'stop':
            self.loop.quit()
            return 'Stopping Bluetooth sharing.'
        if action == 'status':
            mode = self.sharing.mode if self.sharing.channel else 'local (not sharing)'
            return f'{len(self.channels)}/2 HID channels connected. Keyboard: {mode}.'
        if action == 'local':
            self.sharing.stop()
            return 'Keyboard and trackpad local.'
        if action not in ('move', 'scroll', 'type') or self.sending is not None or self.sharing.channel:
            raise rejected('Invalid action or test in progress')
        if not self.connected():
            raise rejected('No approved headset connected')
        self.sending = reports(action)
        GLib.timeout_add({'move': 16, 'scroll': 160, 'type': 40}[action], self.send_next)
        return f'Started {action} test.'


def listen(port):
    listener = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    listener.setsockopt(274, 4, b'\x02\x00')  # SOL_BLUETOOTH, BT_SECURITY_MEDIUM (encrypted)
    listener.bind((socket.BDADDR_ANY, port))
    listener.listen(1)
    return listener


def serve(session):
    bus = dbus.SystemBus()
    manager = bus.get_object(BLUEZ, '/org/bluez')
    agents = dbus.Interface(manager, 'org.bluez.AgentManager1')
    pairing = Pairing(bus, PATH)
    agents.RegisterAgent(PATH, 'DisplayYesNo')
    agents.RequestDefaultAgent(PATH)
    xml = Path(__file__).with_name('hid.xml').read_text().replace('{DESCRIPTOR_HEX}', REPORT_DESCRIPTOR.hex())
    profiles = dbus.Interface(manager, 'org.bluez.ProfileManager1')
    profiles.RegisterProfile(PATH, UUID, dbus.Dictionary({
        'Role': 'server', 'ServiceRecord': xml, 'RequireAuthentication': dbus.Boolean(True),
    }, signature='sv'))
    objects = dbus.Interface(bus.get_object(BLUEZ, '/'), 'org.freedesktop.DBus.ObjectManager')
    adapter, = [path for path, interfaces in objects.GetManagedObjects().items() if ADAPTER in interfaces]
    props = dbus.Interface(bus.get_object(BLUEZ, adapter), PROPS)
    if not props.Get(ADAPTER, 'Powered'):
        props.Set(ADAPTER, 'Powered', dbus.Boolean(True))
    bridge = Bridge(session, bus, adapter, pairing)
    with listen(CONTROL) as ctrl, listen(INTERRUPT) as intr:
        # Clear effective, permitted and inheritable capabilities together.
        cap = ctypes.CDLL('libcap.so.2')
        cap.cap_init.restype = ctypes.c_void_p
        empty = ctypes.c_void_p(cap.cap_init())
        if not empty or cap.cap_set_proc(empty) != 0:
            raise RuntimeError('Cannot drop bind capability')
        cap.cap_free(empty)
        for port, listener in ((CONTROL, ctrl), (INTERRUPT, intr)):
            GLib.io_add_watch(listener.fileno(), GLib.IO_IN, bridge.accept, listener, port)
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, sig, bridge.loop.quit)
        session.request_name(NAME, dbus.bus.NAME_FLAG_DO_NOT_QUEUE)
        state = props.GetAll(ADAPTER)
        try:
            props.Set(ADAPTER, 'DiscoverableTimeout', dbus.UInt32(600))
            props.Set(ADAPTER, 'Pairable', dbus.Boolean(True))
            props.Set(ADAPTER, 'Discoverable', dbus.Boolean(True))
            print(f"Ready to pair: {state['Alias']}.")
            bridge.loop.run()
        finally:
            bridge.sharing.close()
            props.Set(ADAPTER, 'Discoverable', dbus.Boolean(False))
            for key in ('DiscoverableTimeout', 'Pairable', 'Discoverable'):
                props.Set(ADAPTER, key, state[key])


if __name__ == '__main__':
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    session = dbus.SessionBus()
    if len(sys.argv) == 1:
        serve(session)
    else:
        try:
            if not session.name_has_owner(NAME):
                sys.exit('Bluetooth sharing is not running.')
            bridge = dbus.Interface(session.get_object(NAME, PATH), NAME)
            if sys.argv[1] in ('auto', 'share'):
                run_forwarder(bridge, sys.argv[1] == 'auto')
            else:
                print(bridge.Run(sys.argv[1]))
        except dbus.DBusException as exc:
            sys.exit(exc.get_dbus_message())
