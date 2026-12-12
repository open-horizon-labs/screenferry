import runpy
import socket
import struct
import threading
from unittest.mock import patch
import unittest
from pathlib import Path

sender = runpy.run_path(str(Path(__file__).resolve().parents[1] / "daylight-display"))


class PresentationTests(unittest.TestCase):
    def test_native_ipad_dimensions_fit_proportionally(self):
        for native, expected in [
            ((2732, 2048), (2732, 2048)),
            ((4096, 3072), (3072, 2304)),
            ((5120, 2160), (4096, 1728)),
            ((6000, 4000), (3456, 2304)),
        ]:
            peer, tablet = socket.socketpair()
            with self.subTest(native=native), peer, tablet, patch("ipad.connect", return_value=peer):
                tablet.sendall(struct.pack(">BHH", 6, *native))
                _, version, size = sender["connect"](None, "ipad:test")
                self.assertEqual(version, 6)
                self.assertEqual(size, expected)

    def test_video_is_forwarded_but_touch_stays_queued_after_ack(self):
        peer, tablet = socket.socketpair()
        source, encoder = socket.socketpair()
        with peer, tablet, source, encoder:
            encoder.sendall(b"frame")
            result = []

            def wait():
                sender["wait_for_render"](peer, source, 2)
                result.append(True)

            thread = threading.Thread(target=wait)
            thread.start()
            tablet.settimeout(2)
            self.assertEqual(tablet.recv(10), b"frame")
            self.assertEqual(result, [])
            tablet.sendall(b"Rtouch")
            thread.join(2)
            self.assertEqual(result, [True])
            self.assertEqual(peer.recv(5), b"touch")

    def test_encoder_exit_before_first_frame_is_reported(self):
        peer, tablet = socket.socketpair()
        source, encoder = socket.socketpair()
        with peer, tablet, source, encoder:
            encoder.shutdown(socket.SHUT_WR)
            with self.assertRaisesRegex(RuntimeError, "Encoder stopped"):
                sender["wait_for_render"](peer, source, 2)
