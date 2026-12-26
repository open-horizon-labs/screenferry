"""Opt-in live test: host/build-vm && python3 tests/qemu_dual.py /path/to/QEMU_EFI.fd

Requires modular session libvirt, qemu-system-aarch64 (TCG + D-Bus + VirtIO
GPU), EDK2 ARM64, clang, lld-link, GNU EFI headers and ffmpeg. No installed
VM, network, desktop bus, KVM or guest OS is involved.
"""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import shutil
import struct
import subprocess as sp
import tempfile
import time
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]


def until(predicate, what, timeout=4):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise TimeoutError(what)
        time.sleep(.02)


def read(client, count):
    data = bytearray()
    while len(data) < count:
        if not select.select([client.stdout], [], [], 5)[0]:
            raise TimeoutError('No H.264 from VM')
        chunk = client.stdout.read(count - len(data))
        if not chunk:
            raise RuntimeError(client.stderr.read().decode())
        data.extend(chunk)
    return data


def picture(client, head):
    width, height, _, _ = struct.unpack('!HHff', read(client, 12))
    size, _ = struct.unpack('!IQ', read(client, 12))
    assert 0 < size <= 8 * 1024 * 1024
    rgb = sp.check_output(['ffmpeg', '-loglevel', 'error', '-f', 'h264', '-i', '-', '-vf', 'scale=1:1',
                           '-frames:v', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], input=read(client, size))
    print(f'Head {head}: {width}x{height} RGB {tuple(rgb)}')
    assert width == (1024, 800)[head] and rgb[head] > 245 and rgb[1 - head] < 10


def probe_peers(guest):
    """Measure the installed QEMU's p2p policy before attaching any clients."""
    from gi.repository import Gio, GLib

    def peer():
        socket = Gio.Socket.new_from_fd(guest.openGraphicsFD(0, 0))
        return Gio.DBusConnection.new_sync(Gio.UnixConnection(socket=socket), None,
                                           Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT, None, None)

    def consoles(connection):
        response = connection.call_sync(None, '/org/qemu/Display1/VM', 'org.freedesktop.DBus.Properties',
                                        'Get', GLib.Variant('(ss)', ('org.qemu.Display1.VM', 'ConsoleIDs')),
                                        None, 0, 1500, None)
        return response.unpack()[0]

    first = peer()
    ids = consoles(first)
    second = peer()
    assert ids == consoles(second) and len(ids) == 2
    try:
        assert consoles(first) == ids
        print('Two simultaneous QEMU control peers supported')
    except GLib.Error:
        if not first.is_closed():
            raise
        print('Second openGraphicsFD closed the first QEMU control peer')
    finally:
        for connection in (first, second):
            if not connection.is_closed():
                connection.close_sync()


def exercise(tmp, guest, stack):
    import libvirt_qemu

    def qmp(command, **args):
        message = json.dumps({'execute': command, 'arguments': args})
        result = json.loads(libvirt_qemu.qemuMonitorCommand(guest, message, 0))
        assert 'return' in result, result

    def booted():
        for head, label in enumerate(('ua-screenferry', 'ua-screenferry-aux')):
            ppm = tmp / 'monitor.ppm'
            qmp('screendump', device=label, head=0, filename=str(ppm))
            with ppm.open('rb') as source:
                source.readline()
                width = int(source.readline().split()[0])
                source.readline()
                if width != (1024, 800)[head] or source.read(3)[head] != 255:
                    return False
        return True

    def attach(*args):
        p = sp.Popen([ROOT / 'host/serve-vm', guest.name(), *args], stdin=sp.PIPE, stdout=sp.PIPE,
                     stderr=sp.PIPE, bufsize=0)
        stack.callback(stop, p)
        return p

    def disconnect(p):
        p.stdin.close()
        assert p.wait(3) == 0, p.stderr.read()

    def key(p, code, down=True):
        p.stdin.write(struct.pack('!BHHH', 17 if down else 18, code, 0, 0))

    def trace():
        return (tmp / 'cache/libvirt/qemu/log' / f'{guest.name()}.log').read_text()

    def event(head, name, down):
        match = f'con {head}, key qcode {name}, down {down}'
        until(lambda: match in trace(), match)

    until(booted, 'UEFI did not paint separate red and green VirtIO screens', 12)
    qmp('trace-event-set-state', name='input_event_*', enable=True)
    private = tmp / 'run' / f'sf-vm-{guest.UUIDString()}'
    private.mkdir(mode=0o700)
    private.chmod(0o755)
    insecure = attach()
    assert insecure.wait(3) != 0 and b'private' in insecure.stderr.read()
    private.chmod(0o700)
    # Race registration, not just a second attach once the first is stable.
    laptop, ipad = attach(), attach('1')
    picture(laptop, 0)
    picture(ipad, 1)
    duplicate = attach('1')
    assert duplicate.wait(3) != 0 and b'already connected' in duplicate.stderr.read()
    key(laptop, 29)
    event(0, 'ctrl', 1)
    key(ipad, 29)
    key(ipad, 31)
    event(1, 's', 1)
    disconnect(laptop)
    key(ipad, 32)
    event(1, 'd', 1)
    assert 'key qcode ctrl, down 0' not in trace() and 'key qcode s, down 0' not in trace()
    laptop = attach('0')
    picture(laptop, 0)
    key(ipad, 29, False)
    event(0, 'ctrl', 0)
    key(laptop, 33)
    event(0, 'f', 1)
    ipad.kill()  # Control disconnect with both passed pipes still open.
    ipad.wait(3)
    event(1, 's', 0)
    key(laptop, 34)
    event(0, 'g', 1)
    assert 'key qcode f, down 0' not in trace()
    ipad = attach('1')
    picture(ipad, 1)
    disconnect(ipad)
    disconnect(laptop)
    event(0, 'f', 0)
    until(lambda: not list((tmp / 'run').glob('sf-vm-*/*')), 'broker still listening')


def stop(p):
    if p.poll() is None:
        p.terminate()
        p.wait(3)


def run(tmp, stack, args):
    # Set these before loading libvirt, including for the SSH-side launcher.
    for key, subdir in [('HOME', 'home'), ('XDG_RUNTIME_DIR', 'run'), ('XDG_CONFIG_HOME', 'config'),
                        ('XDG_CACHE_HOME', 'cache'), ('XDG_DATA_HOME', 'data')]:
        (tmp / subdir).mkdir(mode=0o700)
        os.environ[key] = str(tmp / subdir)
    import libvirt

    boot = tmp / 'fat/EFI/BOOT'
    boot.mkdir(parents=True)
    sp.run(['clang', '--target=aarch64-unknown-windows', '-ffreestanding', '-fshort-wchar', '-nostdlib',
            '-I', args.include, '-I', args.include / 'aarch64', '-c', ROOT / 'tests/qemu_displays.c',
            '-o', tmp / 'test.obj'], check=True)
    sp.run(['lld-link', '/subsystem:efi_application', '/entry:efi_main', '/nodefaultlib',
            f'/out:{boot}/BOOTAA64.EFI', tmp / 'test.obj'], check=True)
    for daemon in ('virtlogd', 'virtqemud'):
        process = sp.Popen([daemon])
        stack.callback(stop, process)
        sock = tmp / f'run/libvirt/{daemon}-sock'
        until(sock.is_socket, f'{daemon} did not create its private socket')
    xml = f"""<domain type='qemu'>
      <name>sf-two-screens</name><memory unit='MiB'>256</memory><cpu mode='maximum'/>
      <os><type arch='aarch64' machine='virt'>hvm</type>
          <loader readonly='yes' type='rom'>{escape(str(args.firmware.resolve()))}</loader></os>
      <devices><emulator>{escape(shutil.which('qemu-system-aarch64'))}</emulator>
        <graphics type='dbus' p2p='yes'/>
        <video><model type='virtio' heads='1'/><alias name='ua-screenferry'/></video>
        <video><model type='virtio' heads='1'/><alias name='ua-screenferry-aux'/></video>
        <disk type='dir' device='disk'><driver name='qemu' type='fat'/><source dir='{tmp}/fat'/>
          <target dev='vda' bus='virtio'/><readonly/></disk>
      </devices></domain>"""
    socket_path = tmp / 'run/libvirt/virtqemud-sock'
    conn = stack.enter_context(libvirt.open(f'qemu+unix:///session?socket={socket_path}'))
    guest = conn.createXML(xml, libvirt.VIR_DOMAIN_START_AUTODESTROY)
    stack.callback(guest.destroy)
    if args.probe:
        probe_peers(guest)
    exercise(tmp, guest, stack)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('firmware', type=Path)
    parser.add_argument('--probe', action='store_true', help='also probe raw graphics FDs using PyGObject')
    parser.add_argument('--include', type=Path, default=Path('/usr/include/efi'))
    if os.getuid() == 0:
        parser.error('Run as an unprivileged user for private session libvirt.')
    with tempfile.TemporaryDirectory(dir='/tmp') as folder, ExitStack() as cleanup:
        run(Path(folder), cleanup, parser.parse_args())
