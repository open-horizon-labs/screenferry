import io
import os
from pathlib import Path
import runpy
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import broker
import ipad_metrics
import vision

sender = runpy.run_path(str(ROOT / 'daylight-display'))


def tile_pair(a, b):
    return struct.pack('>II', len(a), len(b)) + a + b


class PairTests(unittest.TestCase):
    def test_only_vision_can_negotiate_a_full_5k_desktop(self):
        for version, size in ((6, (4096, 1152)), (7, (5120, 1440)), (8, (5120, 1440)), (9, (5120, 1440))):
            left, right = socket.socketpair()
            with left, right, patch('ipad.connect', return_value=left):
                right.sendall(struct.pack('>BHH', version, 5120, 1440))
                self.assertEqual(sender['connect'](None, 'ipad:abc', 1)[2], size)

    def test_uneven_idrs_are_not_join_points_and_parameter_sets_stay_separate(self):
        sps, pps, idr, delta = (b'\0\0\0\1'+bytes([n]) for n in (7, 8, 5, 1))
        a, b = sps+b'a'+pps, sps+b'b'+pps
        frames = broker.video_frames(io.BytesIO(tile_pair(a+idr, b+delta)+tile_pair(idr,idr)), True)
        self.assertFalse(next(frames)[1])
        packet, sync = next(frames)
        self.assertTrue(sync)
        size, _, split = struct.unpack('>IQI',packet[:16])
        self.assertEqual(size, len(packet)-12)
        self.assertEqual(packet[16:16+split], a+idr)
        self.assertEqual(packet[16+split:], b+idr)

    def test_truncated_or_oversized_pair_never_reaches_viewers(self):
        for data in (b'x',tile_pair(b'a',b'b')[:-1],tile_pair(b'', b'b'),struct.pack('>II',2**32-1,1)):
            with self.assertRaises(RuntimeError):
                next(broker.video_frames(io.BytesIO(data), True))


class ClipboardTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        environment = patch.dict(os.environ, XDG_RUNTIME_DIR=root.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.view = vision.Vision('1234567890abcdef')
        self.addCleanup(self.view.close)

    def test_manual_request_is_framed_without_turning_on_sync(self):
        text = 'café\nsecond line'.encode()
        with patch('vision.read_text', return_value=text) as read:
            self.view.clipboard(vision.REQUEST, b'')
            packet = self.view.take()
            self.assertEqual(packet,struct.pack('>IQB',len(text)+1,2,vision.RECEIVED)+text)
            self.assertIsNone(self.view.watch)
            read.assert_called_once()

    def test_failed_monitor_disables_sync_but_not_manual_transfers(self):
        with patch('vision.read_text', side_effect=FileNotFoundError):
            self.view.clipboard(vision.WATCH, b'')
        self.assertEqual(self.view.take()[12], vision.WATCH_FAILED)
        with patch('vision.write_text') as write:
            self.view.clipboard(vision.CHANGED, b'private')
            self.view.clipboard(vision.SEND, b'explicit')
            write.assert_called_once_with(b'explicit')
        self.assertEqual(self.view.take()[12], vision.SENT)

    def test_binary_body_cannot_be_interpreted_as_session_commands(self):
        payload = b'abc\nresolution 0\nmetrics 7 7 7\n'
        data = f'clipboard 1 {len(payload)}\n'.encode() + payload + b'resolution 0\n'
        events = []
        with patch('vision.write_text', side_effect=events.append):
            ipad_metrics.reports(io.BytesIO(data), 'key', lambda:0, lambda:events.append('metrics'),
                                 lambda:events.append('left'), self.view)
        self.assertEqual(events,[payload,'left'])
        self.assertEqual(self.view.take()[-1], vision.SENT)

    def test_reject_oversized_or_non_utf8_text_and_updates_while_off(self):
        with patch('vision.subprocess.run') as write:
            self.view.clipboard(vision.SEND, b'\xff')
            self.assertEqual(self.view.take()[12],vision.ERROR)
            self.view.clipboard(vision.SEND,b'x'*65536)
            self.assertEqual(self.view.take()[12],vision.ERROR)
            self.view.clipboard(vision.CHANGED,b'should not arrive')
            write.assert_not_called()
