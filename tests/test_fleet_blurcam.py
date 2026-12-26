"""Exercise the camera processor over real private sockets, without devices."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_blurcam import BlurCam


FRAME = bytes(range(12))
WORKER = '''
import socket, struct, sys
channel = socket.socket(fileno=0)
mode, width, height = sys.argv[1:]
if mode != '--screenferry-nv12':
    raise SystemExit(1)
width, height = int(width), int(height)
channel.sendall(struct.pack('!4sHH', b'BC12', width, height))
def receive():
    return channel.recv(width * height * 3 // 2, socket.MSG_WAITALL)
'''


class BlurCamTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        python = root / 'venv/bin/python'
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        self.script = root / 'blurcam-nv12.py'

    def start(self, behavior):
        self.script.write_text(WORKER + behavior)
        processor = BlurCam(str(self.script), 4, 2)
        self.addCleanup(processor.close)
        return processor

    def test_requires_absolute_adapter_and_matching_negotiation(self):
        for path in ('', 'blurcam-nv12.py', '/dev/video0'):
            with self.assertRaises(ValueError):
                BlurCam(path, 4, 2)
        self.script.write_text(WORKER.replace("b'BC12', width, height", "b'BC12', height, width"))
        with self.assertRaises(OSError):
            BlurCam(str(self.script), 4, 2)

    def test_legacy_camera_adapter_never_runs_as_a_filter(self):
        ran = self.script.with_suffix('.started')
        self.script.write_text(f'from pathlib import Path\nPath({str(ran)!r}).touch()\n')
        with self.assertRaisesRegex(OSError, 'offline'):
            BlurCam(str(self.script), 4, 2)
        self.assertFalse(ran.exists())

    def test_privacy_black_is_safe_but_a_color_only_echo_is_not(self):
        black = bytes([16]) * 8 + bytes([128]) * 4
        processor = self.start('channel.sendall(receive())\nchannel.sendall(receive())')
        self.assertEqual(processor.process(black), black)
        with self.assertRaises(OSError):
            processor.process(black[:-1] + b'\xff')

    def test_partial_second_frame_never_reuses_previous_result(self):
        processor = self.start('channel.sendall(receive()[::-1])\nchannel.sendall(receive()[:5])')
        self.assertEqual(processor.process(FRAME), FRAME[::-1])
        with self.assertRaises(EOFError):
            processor.process(FRAME)
        with self.assertRaises(OSError):
            processor.process(FRAME)

    def test_unfiltered_stalled_and_wrong_size_frames_fail_closed(self):
        for behavior, data, exception in (
                ('channel.sendall(receive())', FRAME, OSError),
                ('receive(); receive()', FRAME, TimeoutError),
                ('receive()', FRAME[:-1], ValueError)):
            with self.subTest(behavior=behavior):
                processor = self.start(behavior)
                child = processor.proc
                with self.assertRaises(exception):
                    processor.process(data)
                self.assertIsNotNone(child.returncode)


if __name__ == '__main__':
    unittest.main()
