import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import discovery
from devices import devices


class DiscoveryTests(unittest.TestCase):
    def test_device_routes_with_and_without_adb_usb_metadata(self):
        output = (
            "List of devices attached\nSERIAL device model:DC_1 transport_id:1\n"
            "192.0.2.2:40001 device model:DC_1 transport_id:2\n"
            "adb-unit._adb-tls-connect._tcp device model:Pixel_Tablet\n"
            "OTHER unauthorized usb:2-1\n"
        )
        with patch("subprocess.check_output", return_value=output):
            self.assertEqual(
                [v[1] for v in devices(["adb"]).values()], ["USB", "Wi-Fi", "Wi-Fi"]
            )

    def test_discovery_prefers_ipv4_and_preserves_ipv6_scope(self):
        output = (
            "=;wlan0;IPv4;one;_adb-tls-connect._tcp;local;tablet.local;192.0.2.2;40111;\n"
            "=;wlan0;IPv6;one;_adb-tls-connect._tcp;local;tablet.local;fe80::2;40111;\n"
            "=;wlan1;IPv6;two;_adb-tls-connect._tcp;local;other.local;fe80::3;40112;\n"
        )
        with patch("subprocess.run", return_value=Mock(returncode=0, stdout=output)):
            self.assertEqual(
                discovery.browse("_adb-tls-connect._tcp"),
                {"one": "192.0.2.2:40111", "two": "[fe80::3%wlan1]:40112"},
            )

    def test_each_transport_announces_computer_and_requires_approval(self):
        for route in ("USB", "Wi-Fi"):
            with self.subTest(route=route), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(2)
                port = str(listener.getsockname()[1])
                stop = threading.Event()
                tray = Mock()
                tray.ask.return_value = False
                with (
                    patch("subprocess.check_output", return_value=port),
                    patch("subprocess.run") as run,
                    patch.object(discovery, "session_status", return_value={}),
                ):
                    worker = threading.Thread(
                        target=discovery.advertise_to_tablet,
                        args=("SERIAL", "DC-1", "key", route, stop, tray),
                    )
                    worker.start()
                    try:
                        conn, _ = listener.accept()
                        with conn, conn.makefile("rb") as reply:
                            conn.settimeout(2)
                            self.assertEqual(
                                reply.readline().decode().strip().split("\t"),
                                ["SF1", discovery.HOST, route],
                            )
                            conn.sendall(b"START\n")
                            self.assertEqual(reply.readline(), b"DECLINED\n")
                            tray.ask.assert_called_once()
                            run.assert_not_called()
                    finally:
                        stop.set()
                        worker.join(3)
                    self.assertFalse(worker.is_alive())
