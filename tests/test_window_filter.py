"""host/build-vm window-filter && python3 -m unittest discover -s tests -p test_window_filter.py"""

import io
import os
from pathlib import Path
import shutil
import struct
import subprocess as sp
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import fleet_vm

FILTER = ROOT / 'build/screenferry-window-filter'


def block(magic, w, h, data):
    payload = sp.check_output(['brotli', '-q', '1', '-c'], input=data)
    return magic + struct.pack('>HHI', w, h, len(payload)) + payload


@unittest.skipUnless(FILTER.exists() and shutil.which('brotli') and shutil.which('ffmpeg'),
                     'Requires window-filter, brotli and ffmpeg')
class WindowFilterTests(unittest.TestCase):
    def test_chroma_survives_guest_delta_and_resize(self):
        # One-pixel red and blue strokes, swapped by the second block. A
        # 4:2:0 conversion followed by 4:4:4 upsampling cannot reproduce these.
        red, blue = b'\0\0\xff\xff', b'\xff\0\0\xff'
        wire = (block(b'SFBG', 320, 240, (red + blue) * (320 * 120)) +
                block(b'SFBG', 320, 240, b'\xff\0\xff\0' * (320 * 240)) +
                block(b'SFBG', 322, 246, (red + blue) * (322 * 123)))
        stream = io.BytesIO(sp.check_output([FILTER, '--text-clarity'], input=wire))
        self.assertEqual(stream.read(12), struct.pack('>HHff', 320, 240, 1, 1))
        frames = []
        for dims in ((320, 240), None, (322, 246)):
            size, _ = struct.unpack('>IQ', stream.read(12))
            frame = stream.read(size)
            if dims:
                self.assertEqual(fleet_vm._mode(frame, allow_444=True), dims)
                self.assertEqual(frame[5], 244)
            frames.append(frame)
        self.assertFalse(stream.read(1))
        rgb = sp.check_output(['ffmpeg', '-v', 'error', '-f', 'h264', '-i', '-', '-pix_fmt', 'rgb24',
                               '-f', 'rawvideo', '-'], input=b''.join(frames[:2]))
        for start, channel in ((0, 0), (320 * 240 * 3, 2)):
            self.assertGreater(rgb[start + channel], 220)
            self.assertLess(rgb[start + 2 - channel], 35)
            self.assertGreater(rgb[start + 5 - channel], 220)
            self.assertLess(rgb[start + 3 + channel], 35)

    def test_large_redraw_preserves_the_last_delta_even_at_eof(self):
        # A busy first picture can leave the last two deltas pending together.
        # Both must apply, even when only the final result is encoded.
        w, h = 1920, 1080
        row = bytes.fromhex('202020ff' * 2 + 'eeeeeeff' * 6) * (w // 8)
        base = (row * 6 + b'\xff' * len(row) * 2) * (h // 8)
        half = len(base) // 2
        invert = bytes(range(255, -1, -1))
        wire = (block(b'SFBG', w, h, base) +
                block(b'SFBG', w, h, base[:half] + bytes(half)) +
                block(b'SFBG', w, h, bytes(half) + base[half:].translate(invert)))
        stream = io.BytesIO(sp.check_output([FILTER, '--text-clarity'], input=wire))
        stream.read(12)
        frames = []
        while header := stream.read(12):
            size, _ = struct.unpack('>IQ', header)
            frames.append(stream.read(size))
        gray = sp.check_output(['ffmpeg', '-v', 'error', '-f', 'h264', '-i', '-', '-pix_fmt', 'gray',
                                '-f', 'rawvideo', '-'], input=b''.join(frames))
        self.assertGreaterEqual(len(gray), 2 * w * h)
        self.assertLess(gray[-w*h + w*100 + 100], 65)
        self.assertGreater(gray[-w*100 + 96], 190)

    def test_ultrawide_coded_frame_budget(self):
        env = {**os.environ, 'SCREENFERRY_ENCODER': ''}
        for height in (1080, 1600, 1840, 1842, 2160):
            with self.subTest(height=height):
                wire = block(b'SFNB', 5120, height, bytes(5120 * height * 3 // 2))
                result = sp.run([FILTER], input=wire, capture_output=True, env=env)
                if height <= 1840:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(fleet_vm._mode(result.stdout[24:], wide=True), (5120, height))
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout)

    def test_raw_modes_never_reinterpret_each_other(self):
        legacy = block(b'SFNB', 320, 240, bytes(320 * 240 * 3 // 2))
        bgra = block(b'SFBG', 320, 240, bytes(320 * 240 * 4))
        for args, wire in ((['--text-clarity'], legacy), ([], bgra), (['--hevc', '--text-clarity'], bgra),
                           (['--text-clarity', '--low-bandwidth'], bgra)):
            result = sp.run([FILTER, *args], input=wire, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
        legacy_stream = sp.check_output([FILTER], input=legacy, env={**os.environ, 'SCREENFERRY_ENCODER': ''})
        self.assertEqual(fleet_vm._mode(legacy_stream[24:]), (320, 240))
