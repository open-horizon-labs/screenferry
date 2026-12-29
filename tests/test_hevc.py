from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import hevc


# Two black frames from FFmpeg libx265, ultrafast, r=1, info=0:bframes=0.
# 126x70 is coded at 128x80, and both start-code lengths occur in the IDR.
VPS = bytes.fromhex('00000001 4001 0c01ffff01600000030090000003000003001eba0240')
SPS = bytes.fromhex('00000001 4201 0101600000030090000003000003001e a0102051d4d96e92930bc05a020000030002000003000210')
PPS = bytes.fromhex('00000001 4401 c073c089')
IDR = bytes.fromhex('000001 2801 ac4ed61ffffd1ff38339017140ca0690002560')
CROPPED = VPS + SPS + PPS + IDR
DELTA = bytes.fromhex('00000001 0201 d0097882709e808a80')

# Same encoder, at the VM fixture's 320x240.
SMALL = bytes.fromhex(
    '00000001 4001 0c01ffff01600000030090000003000003003cba0240 '
    '00000001 4201 0101600000030090000003000003003c a00a080f165ba4a4c2f016808000000300800000030084 '
    '00000001 4401 c073c089 '
    '000001 2801 ac4ed61ffffd1ff3833901713f323770000003000003000003000003000003000020ce00000301bb')


def picture(width, height, *, crop=None, chroma=1, luma_depth=8, chroma_depth=8):
    # Replace the SPS fields following profile_tier_level with chosen edge values.
    def ue(value):
        bits = bin(value + 1)[2:]
        return '0' * (len(bits) - 1) + bits

    fields = ue(0) + ue(chroma) + ue(width) + ue(height)
    fields += '0' if crop is None else '1' + ''.join(map(ue, crop))
    fields += ue(luma_depth - 8) + ue(chroma_depth - 8) + '1'
    fields += '0' * (-len(fields) % 8)
    data = int(fields, 2).to_bytes(len(fields) // 8, 'big')
    return VPS + SPS[:22] + data + PPS + IDR


class HevcModeTests(unittest.TestCase):
    def test_real_access_units(self):
        self.assertEqual(hevc.mode(SMALL), (320, 240))
        self.assertEqual(hevc.mode(CROPPED), (126, 70))
        self.assertIsNone(hevc.mode(DELTA))
        self.assertIsNone(hevc.mode(bytes.fromhex('000001 0002') + DELTA[6:]))

    def test_prefix_sei_and_idr_with_radl(self):
        sei = bytes.fromhex('000001 4e01 0510') + b'0123456789abcdef\x80'
        frame = VPS[1:] + sei + SPS + PPS + sei + b'\0\0\1\x26' + IDR[4:]
        self.assertEqual(hevc.mode(frame), (126, 70))

    def test_conformance_window_and_bounds(self):
        self.assertEqual(hevc.mode(picture(4096, 2304)), (4096, 2304))
        self.assertEqual(hevc.mode(picture(16, 16, crop=(1, 6, 3, 4))), (2, 2))
        for width, height in ((0, 8), (9, 8), (8, 9), (4098, 8), (8, 2306)):
            with self.subTest(size=(width, height)), self.assertRaises(ValueError):
                hevc.mode(picture(width, height))
        for crop in ((1, 7, 0, 0), (0, 0, 6, 4)):
            with self.subTest(crop=crop), self.assertRaises(ValueError):
                hevc.mode(picture(16, 16, crop=crop))

    def test_only_windows_guests_accept_ultrawide_within_coded_budget(self):
        cropped = picture(5120, 1088, crop=(0, 0, 0, 4))
        with self.assertRaises(ValueError):
            hevc.mode(cropped)
        self.assertEqual(hevc.mode(cropped, wide=True), (5120, 1080))
        self.assertEqual(hevc.mode(picture(5120, 1440), wide=True), (5120, 1440))
        self.assertEqual(hevc.mode(picture(5120, 1600), wide=True), (5120, 1600))
        for frame in (picture(5122, 1080), picture(5120, 1856, crop=(0, 0, 0, 8)),
                      picture(5120, 1088, crop=(0, 2560, 0, 0)), picture(5119, 1080)):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                hevc.mode(frame, wide=True)

    def test_unsupported_pixel_formats(self):
        for options in ({'chroma': 0}, {'chroma': 2}, {'chroma': 3},
                        {'luma_depth': 10}, {'chroma_depth': 10}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                hevc.mode(picture(128, 80, **options))

    def test_truncated_or_misordered_headers(self):
        for end in range(len(VPS + SPS + PPS) + 7):
            with self.subTest(end=end), self.assertRaises(ValueError):
                hevc.mode(CROPPED[:end])
        for frame in (IDR, SPS + PPS + IDR, VPS + PPS + SPS + IDR, VPS + SPS + IDR,
                      VPS + SPS + PPS + DELTA + IDR, VPS + SPS[:24] + PPS + IDR,
                      VPS + SPS + PPS + bytes.fromhex('000001 2a01') + IDR[5:],
                      VPS + SPS + PPS + bytes.fromhex('000001 4e01') + b'x' * 65536 + IDR):
            with self.subTest(prefix=frame[:20]), self.assertRaises(ValueError):
                hevc.mode(frame)

    def test_invalid_nal_headers_and_references(self):
        for header in ('8201', '0301', '0200', '0209', '4601', '4e01'):
            with self.subTest(header=header), self.assertRaises(ValueError):
                hevc.mode(b'\0\0\1' + bytes.fromhex(header) + DELTA[6:])
        for frame in (VPS[:6] + b'\x1c' + VPS[7:] + SPS + PPS + IDR,
                      VPS + SPS + PPS[:6] + b'\xa0' + PPS[7:] + IDR,
                      VPS + SPS + PPS + IDR[:5] + b'\x94' + IDR[6:],
                      DELTA[:6] + b'\x50' + DELTA[7:]):
            with self.subTest(prefix=frame[:20]), self.assertRaises(ValueError):
                hevc.mode(frame)
