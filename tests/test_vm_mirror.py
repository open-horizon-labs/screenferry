"""host/build-vm mirror-0 && python3 -m unittest discover -s tests -p test_vm_mirror.py"""

import json
import os
from pathlib import Path
import random
import runpy
import select
import shutil
import socket
import struct
import subprocess as sp
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]


def fixture():
    """Run the real launcher with an isolated, capture-only libvirt session."""
    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def lookupByName(self, name):
            assert name == 'guest'
            return guest

    case = os.environ['CASE']
    label = 'other' if case == 'wrong' else 'ua-screenferry'
    xml = ("<domain><devices><graphics type='dbus' p2p='yes'/>"
           f"<video><model type='virtio'/><alias name='{label}'/></video></devices></domain>")
    guest = SimpleNamespace(isActive=lambda: case != 'inactive', XMLDesc=lambda _: xml)
    count = 0

    def capture(domain, command, flags):
        nonlocal count
        count += 1
        print('capture', file=sys.stderr, flush=True)
        assert domain is guest and flags == 0
        request = json.loads(command)
        path = Path(request['arguments'].pop('filename'))
        assert request == {'execute': 'screendump', 'arguments': {
            'device': 'ua-screenferry', 'head': 0, 'format': 'ppm'}}
        assert path.parent.parent == Path(os.environ['XDG_RUNTIME_DIR'])
        assert path.parent.stat().st_mode & 0o777 == 0o700 and not path.exists()
        if case in ('error', 'truncated'):
            path.write_bytes(b'P6\n64 64\n255\nprivate-raster')
            if case == 'error':
                return '{"error": {"desc":"private-raster"}}'
        elif case == 'blocked':
            path.write_bytes(b'P6\n1024 768\n255\n' + random.Random(1).randbytes(1024 * 768 * 3))
        elif case == 'ultrawide':
            w, h = {2: (5120, 1080), 3: (5120, 1440), 4: (5120, 1842)}.get(count, (320, 240))
            with path.open('wb') as ppm:
                ppm.write(f'P6\n{w} {h}\n255\n'.encode())
                ppm.truncate(ppm.tell() + w * h * 3)
        elif count <= 2:
            path.write_bytes(b'P6\n64 48\n255\n' + b'\n\0\xff' * (64 * 48))
        else:
            path.write_bytes(b'P6\n80 48\n255\n' + b'\xff\0\0' * (80 * 48))
        return '{"return": {}}'

    sys.modules['libvirt'] = SimpleNamespace(open=lambda uri: {'qemu:///session': Session()}[uri],
                                            libvirtError=RuntimeError)
    sys.modules['libvirt_qemu'] = SimpleNamespace(qemuMonitorCommand=capture)
    sys.argv.pop(0)
    runpy.run_path(sys.argv[0], run_name='__main__')


@unittest.skipUnless((ROOT / 'build/screenferry-qemu-mirror').is_file() and Path('/dev/shm').is_dir(),
                     'requires host/build-vm mirror-0 and tmpfs')
class MirrorTests(unittest.TestCase):
    def launch(self, case='ok', domain='guest', mode='mirror-0', base='/dev/shm', options=(), encoder=''):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))
        if case == 'public':
            self.root.chmod(0o755)
        proc = sp.Popen([sys.executable, '-c', 'from test_vm_mirror import fixture; fixture()',
                         ROOT / 'host/serve-vm', domain, mode, *options], cwd=ROOT / 'tests',
                        env=dict(os.environ, XDG_RUNTIME_DIR=str(self.root), CASE=case, SCREENFERRY_ENCODER=encoder),
                        stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE, bufsize=0)
        self.enterContext(proc)
        self.addCleanup(proc.kill)
        return proc

    def read(self, proc, size):
        data = bytearray()
        while len(data) < size:
            self.assertTrue(select.select([proc.stdout], [], [], 3)[0], 'mirror stalled')
            chunk = proc.stdout.read(size - len(data))
            if not chunk:
                self.fail(proc.stderr.read().decode())
            data.extend(chunk)
        return data

    def frame(self, proc):
        size, pts = struct.unpack('>IQ', self.read(proc, 12))
        self.assertTrue(0 < size <= 8 * 1024 * 1024 and 10 < pts < 1 << 48)
        return self.read(proc, size)

    def test_ultrawide_downgrades_live_hevc_once_and_resizes_back(self):
        from test_hevc import SMALL

        listener = self.enterContext(socket.create_server(('127.0.0.1', 0)))
        listener.settimeout(3)
        proc = self.launch('ultrawide', options=('--hevc',), encoder=f'lo:127.0.0.1:{listener.getsockname()[1]}')
        with listener.accept()[0] as worker, worker.makefile('rb') as requests:
            worker.settimeout(3)
            request = requests.read(16)
            self.assertEqual(request[:8], struct.pack('>4sHH', b'SFV1', 320, 240))
            self.assertEqual(request[14], 1)
            self.assertEqual(len(requests.read(320 * 240 * 3 // 2)), 320 * 240 * 3 // 2)
            worker.sendall(struct.pack('>I', len(SMALL)) + SMALL)
            self.assertEqual(struct.unpack('>HHff', self.read(proc, 12)), (320, 240, -1., 1.))
            self.assertEqual(self.frame(proc), SMALL)
            self.assertEqual(requests.read(1), b'')  # never send the wide scanout to SFV1
        self.assertEqual(struct.unpack('>IQ', self.read(proc, 12)), (0, 0x5346430100))
        # 5120x1842 fits before padding but not as 5120x1856 coded.
        for w, h in ((5120, 1080), (5120, 1440), (5120, 1840), (320, 240)):
            frame, = json.loads(sp.check_output(['ffprobe', '-v', 'error', '-f', 'h264', '-show_entries',
                                                 'frame=width,height,key_frame', '-of', 'json', '-'],
                                                input=self.frame(proc)))['frames']
            self.assertEqual((frame['width'], frame['height'], frame['key_frame']), (w, h, 1))
    def test_text_clarity_preserves_full_chroma_on_resize(self):
        proc = self.launch(options=('--text-clarity',))
        self.assertEqual(struct.unpack('>HHff', self.read(proc, 12)), (64, 48, 1., 1.))
        for dimensions in ('64,48', '80,48'):
            mode = sp.check_output(['ffprobe', '-v', 'error', '-f', 'h264', '-show_entries',
                                    'stream=width,height,pix_fmt', '-of', 'csv=p=0', '-'],
                                   input=self.frame(proc)).decode().strip()
            self.assertIn(mode, [f'{dimensions},yuv444p', f'{dimensions},yuvj444p'])

    def test_text_clarity_never_overrides_low_or_hevc(self):
        for options in (('--text-clarity', '--low-bandwidth'), ('--hevc', '--text-clarity')):
            proc = self.launch(options=options)
            self.assertNotEqual(proc.wait(3), 0)
            self.assertNotIn(b'capture', proc.stderr.read())

    def test_named_primary_only_no_fallback(self):
        for args in [('wrong',), ('inactive',), ('public',), ('ok', '../guest'), ('ok', 'guest', 'mirror-1')]:
            with self.subTest(args=args):
                proc = self.launch(*args)
                self.assertNotEqual(proc.wait(3), 0)
                self.assertNotIn(b'capture', proc.stderr.read())
                self.assertEqual(list(self.root.iterdir()), [])

    def test_disk_runtime_rejected_before_capture(self):
        base = ROOT / 'build'
        if sp.check_output(['stat', '-f', '-c', '%T', base]).strip() == b'tmpfs':
            self.skipTest('build directory is tmpfs')
        proc = self.launch(base=base)
        self.assertNotEqual(proc.wait(3), 0)
        error = proc.stderr.read()
        self.assertIn(b'tmpfs', error)
        self.assertNotIn(b'capture', error)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_capture_removes_partial_dump_without_logging_data(self):
        for case in ('error', 'truncated'):
            with self.subTest(case=case):
                proc = self.launch(case)
                self.assertNotEqual(proc.wait(3), 0)
                error = proc.stderr.read()
                self.assertIn(b'capture', error)
                self.assertNotIn(b'private-raster', error)
                self.assertEqual(proc.stdout.read(), b'')
                self.assertEqual(list(self.root.iterdir()), [])

    def test_first_picture_no_duplicate_and_resize_without_new_header(self):
        proc = self.launch()
        self.assertEqual(struct.unpack('>HHff', self.read(proc, 12)), (64, 48, 1., 1.))
        first = self.frame(proc)
        # Unexpected guest input interleaved with split delivery feedback.
        proc.stdin.write(struct.pack('>BHHH', 17, 30, 0, 0) + b'\x18')
        proc.stdin.write(struct.pack('>IHBIH', 12000000, 0, 25, 1, 0))
        resized = self.frame(proc)
        self.assertFalse(select.select([proc.stdout], [], [], 0.35)[0])
        proc.stdin.close()
        self.assertEqual(proc.wait(3), 0, proc.stderr.read())
        self.assertEqual(list(self.root.iterdir()), [])
        for frame, color in [(first, 2), (resized, 0)]:
            self.assertTrue(frame.startswith(b'\x00\x00\x00\x01\x67'))
            if shutil.which('ffmpeg'):
                rgb = sp.check_output(['ffmpeg', '-v', 'error', '-f', 'h264', '-i', '-', '-vf', 'scale=1:1',
                                       '-frames:v', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], input=frame)
                self.assertGreater(rgb[color], 240)
                self.assertLess(rgb[2 - color], 25)

    def test_disconnect_interrupts_blocked_write(self):
        proc = self.launch('blocked')
        self.read(proc, 24)
        proc.stdin.close()
        self.assertEqual(proc.wait(3), 0, proc.stderr.read())
        self.assertEqual(list(self.root.iterdir()), [])
