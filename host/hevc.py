"""Read the display mode from Screenferry's single-layer HEVC Annex B frames."""

import re


_START = b'\0\0\1'
_BAD_ESCAPE = re.compile(rb'\x00\x00(?:[\x00\x02]|\x03(?![\x00-\x03]))')


class _Bits:
    def __init__(self, payload):
        rbsp = payload.replace(b'\0\0\3', b'\0\0')
        self.value = int.from_bytes(rbsp, 'big')
        self.left = len(rbsp) * 8

    def read(self, count):
        self.left -= count
        if self.left < 0:
            raise ValueError('Truncated HEVC header')
        return (self.value >> self.left) & ((1 << count) - 1)

    def ue(self):  # unsigned Exp-Golomb
        zeros = 0
        while not self.read(1):
            zeros += 1
            if zeros > 16:
                raise ValueError('Invalid HEVC field')
        return (1 << zeros) - 1 + self.read(zeros)


def size(w, h, *, wide=False):
    """Bound every relayed picture. Windows desktops and app windows may use
    the wider axis; nobody gets more pixels."""
    if not (2 <= w <= (5120 if wide else 4096) and 2 <= h <= 2304
            and w * h <= 4096 * 2304) or (w | h) & 1:
        raise ValueError('Unsupported VM display size')
    return w, h


def _keyframe(vps, sps, pps, idr, wide):
    if vps.read(4) != sps.read(4):
        raise ValueError('HEVC SPS references another VPS')
    vps.read(8)  # base layer flags and max_layers_minus1
    layers = sps.read(3)  # sps_max_sub_layers_minus1
    max_layers = vps.read(3)
    vps.read(1)  # temporal nesting
    if layers > max_layers or max_layers > 6 or vps.read(16) != 0xffff:
        raise ValueError('Invalid HEVC VPS')
    vps.read(96)  # general profile_tier_level
    sps.read(1)  # temporal nesting

    # profile_tier_level: Main, or a stream explicitly compatible with Main.
    profile, compatible = sps.read(8), sps.read(32)
    if profile >> 6 or (profile & 31 != 1 and not compatible & (1 << 30)):
        raise ValueError('Expected HEVC Main profile')
    sps.read(56)  # constraint flags and level
    if layers:
        flags = [sps.read(2) for _ in range(layers)]
        sps.read(2 * (8 - layers))  # reserved_zero_2bits
        for flag in flags:
            if flag & 2:
                sps.read(88)  # sub-layer profile
            if flag & 1:
                sps.read(8)  # sub-layer level

    sps_id = sps.ue()
    if sps.ue() != 1:
        raise ValueError('Expected HEVC 4:2:0')
    w, h = size(sps.ue(), sps.ue(), wide=wide)
    if sps.read(1):  # conformance window offsets in 4:2:0 samples
        w -= 2 * (sps.ue() + sps.ue())
        h -= 2 * (sps.ue() + sps.ue())
    if sps.ue() or sps.ue():
        raise ValueError('Expected 8-bit HEVC')

    pps_id = pps.ue()
    if sps_id > 15 or pps.ue() != sps_id:
        raise ValueError('Invalid HEVC SPS reference')
    pps.read(2)  # dependent_slice_segments_enabled, output_flag_present
    extra = pps.read(3)
    idr.read(2)  # first_slice_segment_in_pic, no_output_of_prior_pics
    if pps_id > 63 or idr.ue() != pps_id:
        raise ValueError('Invalid HEVC PPS reference')
    idr.read(extra)
    if idr.ue() != 2:
        raise ValueError('Expected an HEVC intra slice')
    return size(w, h, wide=wide)


def _type(frame, start):
    if start + 4 > len(frame):
        raise ValueError('Truncated HEVC NAL')
    header, temporal = frame[start], frame[start + 1]
    kind = header >> 1
    # forbidden_zero_bit and nuh_layer_id must be zero. TemporalId is encoded +1.
    if header & 0x81 or not 1 <= temporal <= 7 or (kind in (19, 20, 32, 33) and temporal != 1):
        raise ValueError('Invalid HEVC NAL header')
    if kind < 32 and not frame[start + 2] & 0x80:
        raise ValueError('Expected the first HEVC slice')
    return kind


def mode(frame: bytes, *, wide: bool = False) -> tuple[int, int] | None:
    """Return the visible IDR size, or None for a delta. Never scan slice data."""
    start = 4 if frame.startswith(b'\0\0\0\1') else 3
    if not frame.startswith(_START, start - 3):
        raise ValueError('Expected an Annex B access unit')
    kind = _type(frame, start)
    if kind in (0, 1, 2, 3, 4, 5):  # TRAIL, TSA or STSA, reference or non-reference
        return None

    sets = []
    for _ in range(32):  # bound both the number and total size of prefix NALs
        if kind in (19, 20) and len(sets) == 3:  # IDR_W_RADL or IDR_N_LP
            return _keyframe(*sets, _Bits(frame[start + 2:start + 10]), wide)
        end = frame.find(_START, start + 2, 64 * 1024)
        if end < start + 3:
            raise ValueError('Missing HEVC parameter sets or IDR')
        if len(sets) < 3 and kind == 32 + len(sets):  # VPS, SPS, PPS in order
            if end - start > 4096:
                raise ValueError('Oversized HEVC parameter set')
            payload = frame[start + 2:end].rstrip(b'\0')
            if len(payload) < (17, 14, 4)[len(sets)] or _BAD_ESCAPE.search(payload):
                raise ValueError('Invalid HEVC parameter set')
            sets.append(_Bits(payload))
        elif kind != 39 or not sets:  # prefix SEI is allowed after the VPS
            raise ValueError('Expected HEVC VPS/SPS/PPS and IDR')
        start = end + 3
        kind = _type(frame, start)
    raise ValueError('Too many HEVC prefix NALs')
