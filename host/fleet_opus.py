"""Optional system libopus for one 20 ms, mono S16LE AUX1 lane."""
import ctypes as c
from ctypes.util import find_library
from functools import cache
import sys


SAMPLES = 960
PCM_BYTES = SAMPLES * 2
MAX_OPUS = 4000

_OPUS_APPLICATION_VOIP = 2048
_OPUS_SET_BITRATE_REQUEST = 4002
_OPUS_SET_VBR_REQUEST = 4006
_OPUS_SET_COMPLEXITY_REQUEST = 4010
_OPUS_SET_SIGNAL_REQUEST = 4024
_OPUS_SIGNAL_VOICE = 3001


@cache
def _library():
    if sys.byteorder != 'little':
        return None
    try:
        lib = c.CDLL(find_library('opus') or 'libopus.so.0')
        error = c.POINTER(c.c_int)
        lib.opus_encoder_create.argtypes = [c.c_int32, c.c_int, c.c_int, error]
        lib.opus_encoder_create.restype = c.c_void_p
        lib.opus_decoder_create.argtypes = [c.c_int32, c.c_int, error]
        lib.opus_decoder_create.restype = c.c_void_p
        for destroy in (lib.opus_encoder_destroy, lib.opus_decoder_destroy):
            destroy.argtypes = [c.c_void_p]
            destroy.restype = None
        # Only use the integer setters of this variadic API.
        lib.opus_encoder_ctl.argtypes = [c.c_void_p, c.c_int, c.c_int32]
        lib.opus_encoder_ctl.restype = c.c_int
        lib.opus_encode.argtypes = [c.c_void_p, c.c_char_p, c.c_int, c.c_void_p, c.c_int32]
        lib.opus_encode.restype = c.c_int32
        lib.opus_decode.argtypes = [c.c_void_p, c.c_char_p, c.c_int32, c.c_void_p, c.c_int, c.c_int]
        lib.opus_decode.restype = c.c_int
    except (OSError, AttributeError):
        return None
    return lib


def available() -> bool:
    return _library() is not None


class _Codec:
    _state = None

    def __init__(self, rate, channels):
        if rate != 48000 or channels != 1:
            raise ValueError('AUX1 requires 48 kHz mono audio')
        self._lib = _library()
        if self._lib is None:
            raise OSError('libopus unavailable')

    def close(self):
        if self._state:
            self._destroy(self._state)
            self._state = None

    def __del__(self):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class OpusEncoder(_Codec):
    def __init__(self, rate=48000, channels=1, bitrate=32000):
        super().__init__(rate, channels)
        self._packet = c.create_string_buffer(MAX_OPUS)
        self._destroy = self._lib.opus_encoder_destroy
        error = c.c_int()
        self._state = self._lib.opus_encoder_create(rate, channels, _OPUS_APPLICATION_VOIP, c.byref(error))
        if not self._state or error.value:
            raise ValueError(f'Opus encoder creation failed: {error.value}')
        # Leave DTX disabled: silence must still advance the capture clock and lease.
        for request, value in ((_OPUS_SET_BITRATE_REQUEST, bitrate), (_OPUS_SET_VBR_REQUEST, 1),
                               (_OPUS_SET_COMPLEXITY_REQUEST, 5), (_OPUS_SET_SIGNAL_REQUEST, _OPUS_SIGNAL_VOICE)):
            result = self._lib.opus_encoder_ctl(self._state, request, c.c_int32(value))
            if result:
                self.close()
                raise ValueError(f'Opus encoder setting {request} failed: {result}')

    def encode(self, pcm: bytes) -> bytes:
        if not self._state or len(pcm) != PCM_BYTES:
            raise ValueError('Expected one PCM frame on an open Opus encoder')
        size = self._lib.opus_encode(self._state, pcm, SAMPLES, self._packet, MAX_OPUS)
        if size <= 0:
            raise ValueError(f'Opus encoding failed: {size}')
        return self._packet[:size]


class OpusDecoder(_Codec):
    def __init__(self, rate=48000, channels=1):
        super().__init__(rate, channels)
        self._pcm = c.create_string_buffer(PCM_BYTES)
        self._destroy = self._lib.opus_decoder_destroy
        error = c.c_int()
        self._state = self._lib.opus_decoder_create(rate, channels, c.byref(error))
        if not self._state or error.value:
            raise ValueError(f'Opus decoder creation failed: {error.value}')

    def decode(self, packet: bytes) -> bytes:
        # A zero-length packet requests loss concealment, never valid on AUX1.
        if not self._state or not 1 <= len(packet) <= MAX_OPUS:
            raise ValueError('Expected one packet on an open Opus decoder')
        samples = self._lib.opus_decode(self._state, packet, len(packet), self._pcm, SAMPLES, 0)
        if samples != SAMPLES:
            raise ValueError(f'Invalid Opus frame: {samples}')
        return self._pcm.raw
