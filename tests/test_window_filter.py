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


def region(x, y, w, h, pixels):
    return struct.pack('>HHHH', x, y, w, h) + pixels


def receipt(payload):
    return struct.pack('>IQ', 0, 0x5346430400000000 | payload)


@unittest.skipUnless(FILTER.exists() and shutil.which('brotli') and shutil.which('ffmpeg'),
                     'Requires window-filter, brotli and ffmpeg')
class WindowFilterTests(unittest.TestCase):
    def test_click_receipts_follow_first_picture_without_a_redraw(self):
        self.assertEqual(sp.check_output([FILTER, '--probe-click-receipts']), b'CLICKS\n')
        nv12 = block(b'SFNB', 320, 240, bytes(320 * 240 * 3 // 2))
        bgra = block(b'SFBG', 320, 240, bytes(320 * 240 * 4))
        replies = receipt(0) + receipt(2) + receipt(0xffff)
        for args, base in (([], nv12), (['--low-bandwidth'], nv12), (['--text-clarity'], bgra)):
            with self.subTest(args=args):
                wire = io.BytesIO(sp.check_output([FILTER, *args], input=base + replies,
                                                   env={**os.environ, 'SCREENFERRY_ENCODER': ''}, timeout=5))
                self.assertEqual(wire.read(12), struct.pack('>HHff', 320, 240, 1, 1))
                size, _ = struct.unpack('>IQ', wire.read(12))
                self.assertGreater(size, 0)
                self.assertEqual(len(wire.read(size)), size)
                self.assertEqual(wire.read(), replies)

    def test_reject_early_or_malformed_click_receipts(self):
        base = block(b'SFBG', 320, 240, bytes(320 * 240 * 4))
        for name, wire in {
            'early': receipt(0) + base,
            'zero tag blocked': base + receipt(1),
            'oversize tag': base + receipt(0x10000),
            'other control': base + struct.pack('>IQ', 0, 0x5346430100),
            'short': base + receipt(2)[:-1],
        }.items():
            with self.subTest(name=name):
                result = sp.run([FILTER, '--text-clarity'], input=wire, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1, result.stderr)
                stream = io.BytesIO(result.stdout)
                if name != 'early':
                    stream.read(12)
                    size, _ = struct.unpack('>IQ', stream.read(12))
                    stream.read(size)
                self.assertFalse(stream.read())

    def test_armed_timing_matches_source_blocks_and_actual_picture_tags(self):
        blocks = [block(b'SFBG', 320, 240, color * (320 * 240))
                  for color in (b'\0\0\xff\xff', b'\xff\0\xff\0')]
        blocks.insert(1, block(b'SFBR', 320, 240, region(3, 5, 1, 1, b'\xff' * 4)))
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

    def test_regions_replace_absolute_pixels_between_full_xor_frames_and_resizes(self):
        self.assertEqual(sp.check_output([FILTER, '--probe-window-regions']), b'REGIONS\n')
        red, blue = b'\0\0\xff\xff', b'\xff\0\0\xff'
        w, h = 642, 322
        # Odd-sized, tightly packed strokes across tile boundaries, and a
        # second rectangle reaching the very last pixel of a narrow edge tile.
        strokes = region(95, 29, 159, 39, ((blue + red) * 79 + blue) * 39)
        corner = region(621, 296, 21, 26, blue * (21 * 26))
        rw, rh = 538, 274
        # Hit both inclusive limits together. The 256 headers take the
        # space of 512 pixels, left untouched at the end of the last row.
        limit = (region(0, 0, rw, rh - 255, blue * (rw * (rh - 255))) +
                 b''.join(region(0, y, rw, 1, blue * rw) for y in range(rh - 255, rh - 1)) +
                 region(0, rh - 1, rw - 512, 1, blue * (rw - 512)))
        wire = (block(b'SFBG', w, h, red * (w * h)) +
                block(b'SFBR', w, h, strokes + corner) +
                block(b'SFBG', w, h, b'\xff\0\xff\0' * (w * h)) +
                block(b'SFBG', rw, rh, red * (rw * rh)) +
                block(b'SFBR', rw, rh, region(515, 242, 23, 32, blue * (23 * 32))) +
                block(b'SFBR', rw, rh, limit))
        stream = io.BytesIO(sp.check_output([FILTER, '--text-clarity'], input=wire, timeout=5))
        self.assertEqual(stream.read(12), struct.pack('>HHff', w, h, 1, 1))

        def decode(width, height, count):
            frames = []
            for _ in range(count):
                size, _ = struct.unpack('>IQ', stream.read(12))
                frames.append(stream.read(size))
            self.assertEqual(fleet_vm._mode(frames[0], allow_444=True), (width, height))
            rgb = sp.check_output(['ffmpeg', '-v', 'error', '-xerror', '-f', 'h264', '-i', '-',
                                   '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], input=b''.join(frames), timeout=5)
            self.assertEqual(len(rgb), count * width * height * 3)

            def check(i, x, y, expected):
                offset = ((i * height + y) * width + x) * 3
                for actual, target in zip(rgb[offset:offset+3], expected[2::-1]):
                    self.assertLess(abs(actual - target), 40, (i, x, y))
            return check

        check = decode(w, h, 3)
        for x, y in ((125, 42), (129, 66), (w - 1, h - 1)):
            check(0, x, y, red)
            check(1, x, y, blue)
            check(2, x, y, red)
        for x, y in ((128, 42), (92, 42), (200, 210)):
            check(1, x, y, red)
            check(2, x, y, blue)
        check = decode(rw, rh, 3)
        check(0, rw - 1, rh - 1, red)
        check(1, rw - 1, rh - 1, blue)
        check(1, 480, 259, red)
        check(2, 480, 259, blue)
        check(2, 480, rh - 1, red)
        check(2, 10, rh - 1, blue)
        self.assertFalse(stream.read(1))

    def test_regions_require_a_matching_base_and_one_bounded_brotli_stream(self):
        w, h = 320, 240
        base = block(b'SFBG', w, h, bytes(w * h * 4))
        pixel = region(0, 0, 1, 1, b'\xff' * 4)
        patch = block(b'SFBR', w, h, pixel)
        extra = patch[12:] * 2
        bad = {
            'missing base': patch,
            'resize': base + block(b'SFBR', w + 2, h, pixel),
            'truncated block': base + patch[:-1],
            'extra block': base + patch[:8] + struct.pack('>I', len(extra)) + extra,
            'oversized length': base + patch[:8] + struct.pack('>I', w * h * 4 + 65537),
        }
        for name, payload in {
            'empty': b'',
            'partial header': pixel + pixel[:7],
            'partial pixels': pixel[:-1],
            'zero width': region(0, 0, 0, 1, b''),
            'zero height': region(0, 0, 1, 0, b''),
            'past right': region(w - 1, 0, 2, 1, bytes(8)),
            'past bottom': region(0, h - 1, 1, 2, bytes(8)),
            'overflow': region(65535, 65535, 65535, 65535, b''),
            '257 rectangles': b''.join(region(i, 0, 1, 1, bytes(4)) for i in range(257)),
            'headers exceed budget': region(0, 0, w, h, bytes(w * h * 4)),
        }.items():
            bad[name] = base + block(b'SFBR', w, h, payload)
        for name, wire in bad.items():
            with self.subTest(name=name):
                result = sp.run([FILTER, '--text-clarity'], input=wire, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1, result.stderr)
                if wire.startswith(base):
                    size, _ = struct.unpack('>IQ', result.stdout[12:24])
                    self.assertEqual(len(result.stdout), 24 + size)
                else:
                    self.assertFalse(result.stdout)

    def test_idle_text_refines_once_and_keeps_the_delta_base(self):
        # Tile two small glyphs with one-pixel strokes across the desktop.
        w, h = 1920, 1080
        bar, stem, gap = '#...#.#####.', '#...#.#.....', '.' * 12
        rows = (bar, stem, stem, '#####.####..', stem, stem, bar, gap, gap, gap)
        ink, paper = b'\x20\x20\x20\xff', b'\xee\xee\xee\xff'
        base = b''.join(b''.join(ink if c == '#' else paper for c in row) * (w // len(row))
                        for row in rows) * (h // len(rows))
        first = block(b'SFBG', w, h, base)
        # Queue disjoint patches behind the expensive first picture. Both
        # changes must survive pacing and the subsequent idle repair.
        left = block(b'SFBR', w, h, region(0, 0, 128, 64, bytes(128 * 64 * 4)))
        right = block(b'SFBR', w, h, region(w - 128, 0, 128, 64, b'\xff' * (128 * 64 * 4)))
        # XOR the updated strip with itself after refinement.
        strip = w * 64
        updated = b''.join(bytes(128 * 4) + base[(y*w+128)*4:((y+1)*w-128)*4] + b'\xff' * (128 * 4)
                           for y in range(64))
        delta = block(b'SFBG', w, h, updated + bytes(len(base) - 4*strip))

        client, child = socket.socketpair()
        with client, child, client.makefile('rb', buffering=12) as stream:
            client.settimeout(5)

            receipts = []

            def picture():
                size, pts = struct.unpack('>IQ', stream.read(12))
                while not size:
                    receipts.append(struct.pack('>IQ', size, pts))
                    size, pts = struct.unpack('>IQ', stream.read(12))
                data = stream.read(size)
                self.assertEqual(len(data), size)
                return data

            with sp.Popen([FILTER, '--text-clarity'], stdin=child, stdout=child) as proc:
                child.close()
                try:
                    client.sendall(first + receipt(0) + left + receipt(3) + right)
                    self.assertEqual(stream.read(12), struct.pack('>HHff', w, h, 1, 1))
                    frames = [picture(), picture(), picture()]
                    self.assertEqual(receipts, [receipt(0), receipt(3)])
                    # On a slow encoder the two patches may be sent separately.
                    if select.select([client], [], [], 0.8)[0]:
                        frames.append(picture())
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
             '-f', 'rawvideo', '-'], input=b''.join(frames) + changed, timeout=5))
        pixels = w * h
        self.assertEqual(len(gray), (len(frames) + 1) * pixels)

        def mean_error(frame, source):
            # Stride across all phases of the 12-pixel glyph pair.
            sample = frame[::17]
            return sum(abs(a - b) for a, b in zip(sample, source[::17])) / len(sample)

        source = memoryview(base)[::4]
        before = mean_error(gray[strip:pixels], source[strip:])
        after = mean_error(gray[-2*pixels+strip:-pixels], source[strip:])
        self.assertLess(after, 0.8 * before)
        if len(frames) == 4:  # Two separate updates, not a second repair.
            self.assertLess(gray[pixels + 32*w + w - 66], 160)
        for start in (-3*pixels, -2*pixels):
            self.assertLess(gray[start + 32*w + 68], 15)
            self.assertGreater(gray[start + 32*w + w - 66], 240)
        self.assertLess(sum(gray[-pixels:-pixels+strip]) / strip, 15)
        self.assertLess(mean_error(gray[-pixels+strip:], source[strip:]), 20)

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
                block(b'SFBG', w, h, bytes(half) + base[half:].translate(invert)) +
                block(b'SFBR', w, h, region(0, 0, 64, 64, b'\xff' * (64 * 64 * 4))))
        stream = io.BytesIO(sp.check_output([FILTER, '--text-clarity'], input=wire))
        stream.read(12)
        frames = []
        while header := stream.read(12):
            size, _ = struct.unpack('>IQ', header)
            frames.append(stream.read(size))
        gray = sp.check_output(['ffmpeg', '-v', 'error', '-f', 'h264', '-i', '-', '-pix_fmt', 'gray',
                                '-f', 'rawvideo', '-'], input=b''.join(frames))
        self.assertGreaterEqual(len(gray), 2 * w * h)
        self.assertGreater(gray[-w*h + w*30 + 30], 220)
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
        patch = block(b'SFBR', 320, 240, region(0, 0, 1, 1, bytes(4)))
        for args, wire in ((['--text-clarity'], legacy), ([], bgra), (['--hevc', '--text-clarity'], bgra),
                           (['--text-clarity', '--low-bandwidth'], bgra)):
            result = sp.run([FILTER, *args], input=wire, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
        env = {**os.environ, 'SCREENFERRY_ENCODER': ''}
        self.assertEqual(sp.run([FILTER], input=legacy + patch, capture_output=True, env=env).returncode, 1)
        legacy_stream = sp.check_output([FILTER], input=legacy, env=env)
        self.assertEqual(fleet_vm._mode(legacy_stream[24:]), (320, 240))
