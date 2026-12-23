import queue
import signal
import socket
import threading
from unittest.mock import Mock, patch
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from broker import ave_size, even_size
from delivery import Fanout, Viewer


class MultiviewTests(unittest.TestCase):
    def test_slow_subscriber_drops_until_idr_without_delaying_fast_subscriber(self):
        hub = Fanout(b"")
        fast = queue.Queue(maxsize=2)
        slow = queue.Queue(maxsize=2)
        hub.viewers = {fast: False, slow: False}
        hub.publish(b"unusable delta", False)
        self.assertTrue(fast.empty())
        for payload, key in [
            (b"key1", True),
            (b"delta1", False),
            (b"delta2", False),
            (b"delta3", False),
        ]:
            hub.publish(payload, key)
            self.assertEqual(fast.get_nowait(), payload)
        self.assertTrue(slow.empty())
        hub.publish(b"key2", True)
        self.assertEqual(slow.get_nowait(), b"key2")

    def test_window_request_waits_for_sole_viewer_and_does_not_outlive_it(self):
        hub = Fanout(b"header")
        owner, other = Viewer(), Viewer()
        hub.viewers = {owner: True, other: True}
        owner.window = (1040, 1950)
        self.assertIsNone(hub.take_window())
        del hub.viewers[other]
        self.assertEqual(hub.take_window(), (1040, 1950))
        self.assertIsNone(hub.take_window())
        owner.window = (1400, 1120)
        owner.closed = True
        self.assertIsNone(hub.take_window())

    def test_idle_heartbeat_is_opt_in_and_does_not_corrupt_video(self):
        hub = Fanout(b"header")
        broker, client = socket.socketpair()
        with patch("delivery.IDLE_INTERVAL", 0.03), client:
            worker = threading.Thread(target=hub.serve, args=(broker,), daemon=True)
            worker.start()
            client.settimeout(1)
            self.assertEqual(client.recv(6), b"header")
            client.settimeout(0.1)
            with self.assertRaises(socket.timeout):
                client.recv(1)
            client.settimeout(1)
            client.sendall(b"H")
            self.assertEqual(client.recv(12, socket.MSG_WAITALL), bytes(12))
            hub.publish(b"complete frame", True)
            self.assertEqual(client.recv(14, socket.MSG_WAITALL), b"complete frame")
            self.assertEqual(client.recv(12, socket.MSG_WAITALL), bytes(12))
            client.shutdown(socket.SHUT_RDWR)
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertFalse(hub.viewers)

    def test_joining_viewer_requests_a_keyframe_and_a_synced_one_does_not(self):
        hub = Fanout(b"header")
        hub.recorder = Mock()
        broker, client = socket.socketpair()
        with client:
            worker = threading.Thread(target=hub.serve, args=(broker,), daemon=True)
            worker.start()
            client.settimeout(1)
            self.assertEqual(client.recv(6), b"header")
            hub.recorder.send_signal.assert_called_once_with(signal.SIGUSR1)
            for payload, key in [(b"key", True), (b"delta1", False), (b"delta2", False)]:
                hub.publish(payload, key)
                self.assertEqual(client.recv(len(payload), socket.MSG_WAITALL), payload)
            hub.recorder.send_signal.assert_called_once()
            client.shutdown(socket.SHUT_RDWR)
            worker.join(1)

    def test_overflow_requests_one_keyframe_unless_the_frame_resyncs(self):
        hub = Fanout(b"")
        hub.recorder = Mock()
        slow = queue.Queue(maxsize=2)
        hub.viewers = {slow: False}
        hub.publish(b"key1", True)
        hub.publish(b"delta1", False)
        hub.recorder.send_signal.assert_not_called()
        hub.publish(b"delta2", False)
        self.assertTrue(slow.empty())
        hub.recorder.send_signal.assert_called_once_with(signal.SIGUSR1)
        hub.publish(b"delta3", False)
        hub.recorder.send_signal.assert_called_once()
        hub.publish(b"key2", True)
        hub.publish(b"delta4", False)
        hub.publish(b"key3", True)
        self.assertEqual(slow.get_nowait(), b"key3")
        hub.recorder.send_signal.assert_called_once()

    def test_even_dimensions_and_hardware_limits(self):
        self.assertEqual(ave_size(2732, 2048), (2720, 2040))
        self.assertEqual(even_size(1600, 1200), (1600, 1200))
        self.assertEqual(even_size(1281, 721), (1280, 720))
        self.assertEqual(even_size(5120, 2880), (4096, 2304))


if __name__ == "__main__":
    unittest.main()
