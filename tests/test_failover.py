import os
import runpy
import socket
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))
import ipad
from devices import digest

sender = runpy.run_path(str(ROOT / "daylight-display"))
USB, WIFI = "ipad:00008112-AAAA", "ipad:wifi:key"


def packet(payload, pts=7):
    return struct.pack(">IQ", len(payload), pts) + payload


class LinkChoiceTests(unittest.TestCase):
    def test_window_header_survives_packet_fragmentation_and_heartbeats(self):
        framing = sender["Framing"]()
        marker = struct.pack(">IHHHH", 0, 1340, 2048, 656, 1002)
        for byte in packet(marker) + bytes(12) + sender["BYE"]:
            framing.feed(bytes([byte]))
        self.assertIsNone(framing.window)
        for byte in marker + packet(b"keyframe"):
            framing.feed(bytes([byte]))
        self.assertEqual(framing.window, (1340, 2048, 656, 1002))
        self.assertTrue(framing.aligned)

    def test_usb_is_preferred_until_it_fails_and_again_once_rested(self):
        choose = sender["next_link"]
        self.assertEqual(choose([USB, WIFI], {}, 100), USB)
        self.assertEqual(choose([USB, WIFI], {USB: 220}, 100), WIFI)
        self.assertEqual(choose([USB, WIFI], {USB: 220}, 220), USB)

    def test_the_only_link_is_retried_even_while_resting(self):
        choose = sender["next_link"]
        self.assertEqual(choose([USB], {USB: 500}, 100), USB)
        self.assertEqual(choose([USB, WIFI], {USB: 500, WIFI: 300}, 100), WIFI)

    def test_a_device_is_found_on_usb_by_its_identity(self):
        key = digest(USB)
        with patch("subprocess.check_output", return_value="00008112-BBBB\n00008112-AAAA\n"):
            self.assertEqual(ipad.usb_serial(key), USB)
            self.assertIsNone(ipad.usb_serial(digest("ipad:absent")))


class EncoderChoiceTests(unittest.TestCase):
    def start(self, wanted, nodes, usable=True, busy=False):
        from types import SimpleNamespace
        args = SimpleNamespace(encoder=wanted)
        leased = []

        def open_capture(args, name, dims, legacy, nodes):
            if nodes and busy:
                raise sender["Busy"]("All Apple hardware encoders are in use.")
            leased.append(nodes)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp), \
                patch.dict(sender["subscribe"].__globals__, encoders=lambda: nodes,
                           hardware_usable=lambda: usable, open_capture=open_capture):
            sender["subscribe"](args, "output", (2240, 1260), False)
        return args.encoder, leased

    def test_hardware_is_used_when_an_encoder_is_free(self):
        self.assertEqual(self.start("hardware", ["video16", "video18"]), ("hardware", [["video16", "video18"]]))
        self.assertEqual(self.start("hardware", ["video16"], usable=False), ("hardware", [[]]))
        self.assertEqual(self.start("hardware", []), ("hardware", [[]]))

    def test_software_takes_over_when_no_hardware_encoder_is_free(self):
        self.assertEqual(self.start("hardware", [], usable=False), ("software", [[]]))
        self.assertEqual(self.start("hardware", ["video16", "video18"], busy=True), ("software", [[]]))

    def test_software_on_request_never_looks_for_hardware(self):
        self.assertEqual(self.start("software", ["video16", "video18"], busy=True), ("software", [[]]))


class FarewellTests(unittest.TestCase):
    def setUp(self):
        self.peer, self.tablet = socket.socketpair()
        self.source, self.capture = socket.socketpair()
        self.tablet.settimeout(2)
        for sock in (self.peer, self.tablet, self.source, self.capture):
            self.addCleanup(sock.close)
        self.framing = sender["Framing"]()

    def relay(self, data):
        self.peer.sendall(data)
        self.framing.feed(data)

    def received(self):
        self.peer.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := self.tablet.recv(65536):
            data += chunk
        return data

    def test_goodbye_follows_a_whole_packet_however_the_stream_was_chunked(self):
        stream = packet(b"a" * 40) + packet(b"") + packet(b"b" * 9)
        for cut in range(1, len(stream)):
            with self.subTest(cut=cut):
                self.setUp()
                self.relay(stream[:cut])
                self.capture.sendall(stream[cut:] + packet(b"later"))
                sender["farewell"](self.peer, self.source, self.framing)
                got = self.received()
                self.assertEqual(got[-12:], sender["BYE"])
                self.assertTrue(stream.startswith(got[:-12]))
                self.assertIn(len(got) - 12, (52, 64, 85))  # the three packet ends

    def test_no_goodbye_is_written_into_a_packet_that_cannot_be_finished(self):
        self.relay(packet(b"a" * 40)[:20])
        self.capture.close()
        sender["farewell"](self.peer, self.source, self.framing)
        self.assertEqual(self.received(), packet(b"a" * 40)[:20])

    def test_no_goodbye_after_an_interrupted_write(self):
        self.relay(packet(b"a" * 4))
        self.framing.torn = True
        sender["farewell"](self.peer, self.source, self.framing)
        self.assertEqual(self.received(), packet(b"a" * 4))
