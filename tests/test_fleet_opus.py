import gc
import math
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_opus as opus


class AvailabilityTests(unittest.TestCase):
    def test_missing_library_is_cached_and_does_not_require_a_codec(self):
        opus._library.cache_clear()
        self.addCleanup(opus._library.cache_clear)
        with patch.object(opus, 'find_library', return_value=None), patch.object(
                opus.c, 'CDLL', side_effect=OSError('not installed')) as load:
            self.assertFalse(opus.available())
            with self.assertRaises(OSError):
                opus.OpusEncoder()
            self.assertEqual(load.call_count, 1)


@unittest.skipUnless(opus.available(), 'requires system libopus')
class CodecTests(unittest.TestCase):
    def test_round_trip_preserves_440_hz_and_frame_duration(self):
        tone = [round(12000 * math.sin(math.tau * 440 * i / 48000)) for i in range(960 * 10)]
        decoded = []
        with opus.OpusEncoder() as encoder, opus.OpusDecoder() as decoder:
            for offset in range(0, len(tone), 960):
                packet = encoder.encode(struct.pack('<960h', *tone[offset:offset + 960]))
                decoded.extend(struct.unpack('<960h', decoder.decode(packet)))
        # Account for codec lookahead; compare after the initial transient.
        samples = decoded[1920:]
        def correlation(delay):
            reference = tone[1920 - delay:len(tone) - delay]
            return sum(a * b for a, b in zip(reference, samples)) / math.sqrt(
                sum(a * a for a in reference) * sum(b * b for b in samples))
        self.assertGreater(max(correlation(delay) for delay in range(300, 325)), .95)

    def test_silence_emits_a_small_packet_every_tick(self):
        with opus.OpusEncoder() as encoder, opus.OpusDecoder() as decoder:
            for _ in range(50):
                packet = encoder.encode(bytes(1920))
                self.assertTrue(0 < len(packet) < 64)
                self.assertEqual(len(decoder.decode(packet)), 1920)

    def test_invalid_input_and_non_20ms_packets_are_rejected(self):
        with opus.OpusEncoder() as encoder, opus.OpusDecoder() as decoder:
            for size in (0, 960, 1919, 1921, 3840):
                with self.subTest(size=size), self.assertRaises(ValueError):
                    encoder.encode(bytes(size))
            # 0xf0 is a valid 10 ms CELT frame; 0xff lacks its frame count.
            for packet in (b'', b'\xff', b'\xf0\xff\xfe', bytes(4001)):
                with self.subTest(length=len(packet)), self.assertRaises(ValueError):
                    decoder.decode(packet)

    def test_explicit_context_and_finalizer_destroy_once(self):
        lib = opus._library()
        for factory, destroy in [(opus.OpusEncoder, 'opus_encoder_destroy'),
                                 (opus.OpusDecoder, 'opus_decoder_destroy')]:
            with self.subTest(factory=factory), patch.object(lib, destroy, wraps=getattr(lib, destroy)) as free:
                with factory() as codec:
                    codec.close()
                    codec.close()
                with self.assertRaises(ValueError):
                    if factory is opus.OpusEncoder:
                        codec.encode(bytes(1920))
                    else:
                        codec.decode(b'\xf8\xff\xfe')
                del codec
                unclosed = factory()
                del unclosed
                gc.collect()
                self.assertEqual(free.call_count, 2)


if __name__ == '__main__':
    unittest.main()
