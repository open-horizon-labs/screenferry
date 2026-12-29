"""host/build-vm window-filter && python3 -m unittest discover -s tests -p test_window_filter.py"""

import io
import os
from pathlib import Path
import select
import shutil
import socket
import struct
import subprocess as sp
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import fleet_vm

FILTER = ROOT / 'build/screenferry-window-filter'


def block(magic, w, h, data):
    payload = sp.check_output(['brotli', '-q', '1', '-c'], input=data, timeout=5)
    return magic + struct.pack('>HHI', w, h, len(payload)) + payload


@unittest.skipUnless(FILTER.exists() and shutil.which('brotli') and shutil.which('ffmpeg'),
                     'Requires window-filter, brotli and ffmpeg')
class WindowFilterTests(unittest.TestCase):
    def test_armed_timing_matches_source_blocks_and_actual_picture_tags(self):
        blocks = [block(b'SFBG', 320, 240, color * (320 * 240))
                  for color in (b'\0\0\xff\xff', b'\xff\0\xff\0')]
        with tempfile.TemporaryDirectory() as runtime:
            directory = Path(runtime, 'screenferry-timing')
            directory.mkdir(mode=0o700)
            arm = directory / 'arm'

            def encode():
                return io.BytesIO(sp.check_output([FILTER, '--text-clarity'], input=b''.join(blocks),
                                                   env=dict(os.environ, XDG_RUNTIME_DIR=runtime), timeout=5))

            encode()
            arm.touch()
            os.utime(arm, (time.time() - 360, time.time() - 360))
            encode()
            self.assertFalse(list(directory.glob('*.log')))
            arm.touch()
            wire = encode()
            path, = directory.glob('filter-*.log')
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            records = [line.split() for line in path.read_text().splitlines()]
            blocks_seen = [list(map(int, fields)) for kind, *fields in records if kind == 'D']
            self.assertEqual([fields[:2] for fields in blocks_seen],
                             [[i, len(data) - 12] for i, data in enumerate(blocks, 1)])
            wire.read(12)
            for kind, *fields in records:
                if kind == 'D':
                    continue
                sequence, start, encoded, sent, size = map(int, fields)
                self.assertIn(kind, ('E', 'R'))
                self.assertEqual(struct.unpack('>IQ', wire.read(12)), (size, encoded & ((1 << 48) - 1)))
                self.assertEqual(len(wire.read(size)), size)
                stamps = [*blocks_seen[sequence - 1][2:], start, encoded, sent]
                self.assertEqual(stamps, sorted(stamps))
            self.assertFalse(wire.read(1))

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

    def test_idle_text_refines_once_and_keeps_the_delta_base(self):
        # Tile two small glyphs with one-pixel strokes across the desktop.
        w, h = 1920, 1080
        bar, stem, gap = '#...#.#####.', '#...#.#.....', '.' * 12
        rows = (bar, stem, stem, '#####.####..', stem, stem, bar, gap, gap, gap)
        ink, paper = b'\x20\x20\x20\xff', b'\xee\xee\xee\xff'
        base = b''.join(b''.join(ink if c == '#' else paper for c in row) * (w // len(row))
                        for row in rows) * (h // len(rows))
        first = block(b'SFBG', w, h, base)
        # XOR the first 64 rows with themselves to clear only that strip.
        strip = w * 64
        delta = block(b'SFBG', w, h, base[:4*strip] + bytes(len(base) - 4*strip))

        client, child = socket.socketpair()
        with client, child, client.makefile('rb') as stream:
            client.settimeout(5)

            def picture():
                size, _ = struct.unpack('>IQ', stream.read(12))
                data = stream.read(size)
                self.assertEqual(len(data), size)
                return data

            with sp.Popen([FILTER, '--text-clarity'], stdin=child, stdout=child) as proc:
                child.close()
                try:
                    client.sendall(first)
                    self.assertEqual(stream.read(12), struct.pack('>HHff', w, h, 1, 1))
                    initial, refined = picture(), picture()
                    self.assertFalse(select.select([client], [], [], 0.8)[0], 'repeated idle refresh')
                    client.sendall(delta)
                    changed = picture()
                    client.shutdown(socket.SHUT_WR)
                    self.assertFalse(stream.read(1))
                    self.assertEqual(proc.wait(timeout=5), 0)
                finally:
                    proc.kill()

        gray = memoryview(sp.check_output(
            ['ffmpeg', '-v', 'error', '-xerror', '-f', 'h264', '-i', '-', '-pix_fmt', 'gray',
             '-f', 'rawvideo', '-'], input=initial + refined + changed, timeout=5))
        pixels = w * h
        self.assertEqual(len(gray), 3 * pixels)

        def mean_error(frame, source):
            # Stride across all phases of the 12-pixel glyph pair.
            sample = frame[::17]
            return sum(abs(a - b) for a, b in zip(sample, source[::17])) / len(sample)

        source = memoryview(base)[::4]
        before = mean_error(gray[:pixels], source)
        after = mean_error(gray[pixels:2*pixels], source)
        self.assertLess(after, 0.8 * before)
        self.assertLess(sum(gray[2*pixels:2*pixels+strip]) / strip, 15)
        self.assertLess(mean_error(gray[2*pixels+strip:], source[strip:]), 20)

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
