import asyncio
import hashlib
import json
import socket
import sys
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import discovery
import ipad_wifi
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

    def test_apple_approval_is_bound_to_the_pairing_and_access_level(self):
        with tempfile.TemporaryDirectory() as root, patch.object(ipad_wifi, "STATE", Path(root)):
            tray = Mock()
            key = "0123456789abcdef"
            def request(device=key, token="first pairing", backend="screencopy"):
                return ipad_wifi.approve_request(tray, device, {"name": "Same name", "token": token},
                                                 object(), backend)

            tray.ask.return_value = False
            self.assertFalse(request())
            tray.ask.return_value = True
            self.assertTrue(request())  # Share once
            tray.ask.return_value = False
            self.assertFalse(request())
            def remember(*args, **kwargs):
                kwargs["remember"]()
                return True
            tray.ask.side_effect = remember
            self.assertTrue(request())
            tray.ask.side_effect = None
            self.assertTrue(request())
            self.assertFalse(request(device="fedcba9876543210"))
            self.assertFalse(request(token="replacement pairing"))
            self.assertFalse(request(backend="aquamarine"))
            ipad_wifi.approval_file(key).unlink()
            self.assertFalse(request())

    def test_legacy_extend_grant_never_authorizes_new_modes_or_loses_its_value(self):
        with tempfile.TemporaryDirectory() as root, patch.object(ipad_wifi, "STATE", Path(root)):
            key = "0123456789abcdef"
            tray = Mock()
            tray.ask.return_value = False
            legacy = "screencopy:" + hashlib.sha256(b"paired").hexdigest()
            (Path(root) / (key + ".approval")).write_text(legacy)

            def request(scope, token="paired"):
                record = {"name": "iPad", "token": token}
                return ipad_wifi.approve_request(tray, key, record, object(), "screencopy", scope=scope)

            def remember(*args, **kwargs):
                kwargs["remember"]()
                return True

            self.assertTrue(request("extend"))
            for scope in ("apps", "mirror"):
                self.assertFalse(request(scope))
                tray.ask.side_effect = remember
                self.assertTrue(request(scope))
                tray.ask.side_effect = None
                self.assertFalse(request(scope, "repaired"))
            self.assertEqual(ipad_wifi.approved_devices(), {key})
            for scope in ("extend", "apps", "mirror"):
                self.assertTrue(request(scope))
            ipad_wifi.forget_approvals(key)
            self.assertFalse(ipad_wifi.approved_devices())
            for scope in ("extend", "apps", "mirror"):
                self.assertFalse(request(scope))

    def test_pick_apps_cannot_mix_modes_or_default_to_a_desktop(self):
        with tempfile.TemporaryDirectory() as root, patch.object(discovery, "KNOWN", Path(root) / "wifi"):
            for kwargs in ({"apps": []}, {"apps": ["window:1"]}, {"mirror": "eDP-1"},
                           {"backend": "aquamarine"}):
                with self.assertRaises(ValueError):
                    discovery.start_command("unit", "ipad:usb", pick_apps=True, **kwargs)
            discovery.save_setting("only", "unit", "1")
            cmd = discovery.start_command("unit", "android", pick_apps=True)
            self.assertIn("--pick-apps", cmd)
            self.assertNotIn("--only-screen", cmd)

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
                            conn.sendall(b"PING\nSTART\nAPPS\n")
                            self.assertEqual(reply.readline(), b"OK APPS\n")
                            self.assertEqual(reply.readline(), b"DECLINED\n")
                            self.assertEqual(reply.readline(), b"DECLINED\n")
                            self.assertEqual([c.kwargs["scope"] for c in tray.ask.call_args_list], [None, "apps"])
                            run.assert_not_called()
                            tray.ask.return_value = True
                            run.return_value.returncode = 0
                            conn.sendall(b"APPS\n")
                            self.assertEqual(reply.readline(), b"STARTING\n")
                            self.assertIn("--pick-apps", run.call_args.args[0])
                    finally:
                        stop.set()
                        worker.join(3)
                    self.assertFalse(worker.is_alive())


class AppleControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(discovery, "KNOWN", root / "wifi"))
        self.enterContext(patch.object(ipad_wifi, "STATE", root))
        self.key = "0123456789abcdef"
        self.record = {"name": "iPad", "token": "paired"}
        self.tray = Mock()
        self.tray.trusted_display.return_value = True
        self.tray.ask.return_value = True
        self.run = self.enterContext(patch("subprocess.run", return_value=Mock(returncode=0)))
        self.panel = dict(id=1, name="eDP-1", make="Example", model="Panel", serial="private")
        self.monitors = self.enterContext(patch.object(ipad_wifi, "monitors", return_value=[self.panel]))

    async def exchange(self, request, choose=None):
        reader = asyncio.StreamReader()
        reader.feed_data(request)
        if not choose:
            reader.feed_eof()
        replies = []

        def reply(data):
            replies.extend(data.splitlines())
            if choose and data.startswith(b"DISPLAYS "):
                reader.feed_data(choose(json.loads(data[9:])))
                reader.feed_eof()
            elif choose and data.startswith((b"ERROR ", b"DECLINED")):
                reader.feed_eof()

        writer = Mock(drain=AsyncMock(), write=reply)
        await ipad_wifi._control(reader, writer, self.tray, self.key, self.record, discovery.start_command)
        self.assertEqual(replies[:2], [b"READY", b"MODES"])
        return replies[2:]

    async def test_extend_keeps_legacy_settings_but_picker_never_inherits_them(self):
        discovery.save_setting("only", self.key, "1")
        discovery.trusted_display(self.key, True)
        self.assertEqual(await self.exchange(b"REQUEST\nREQUEST APPS\n"), [])
        extend, picker = [call.args[0] for call in self.run.call_args_list]
        self.assertIn("--only-screen", extend)
        self.assertIn("--aquamarine", extend)
        self.assertIn("--pick-apps", picker)
        self.assertFalse({"--send-app", "--mirror", "--only-screen", "--aquamarine"}.intersection(picker))
        self.assertEqual([c.kwargs["scope"] for c in self.tray.ask.call_args_list], ["extend", "apps"])

    async def test_decline_cannot_expose_displays_or_launch_any_session(self):
        self.tray.ask.return_value = False
        replies = await self.exchange(b"REQUEST MIRROR\nREQUEST APPS\nREQUEST\n")
        self.assertEqual(replies, [b"DECLINED"] * 3)
        self.monitors.assert_not_called()
        self.run.assert_not_called()

    async def test_mirror_lists_only_physical_displays_and_starts_the_chosen_one_once(self):
        self.monitors.return_value += [
            dict(id=2, name="DP-2", model="Desk"),
            dict(id=3, name="HDMI-A-1", disabled=True),
            dict(id=4, name="DP-1", mirrorOf="SCREENFERRY-IPAD-APPS-0123456789abcdef"),
            dict(id=5, name="DP-3", dpmsStatus=False),
            *(dict(id=6, name=n) for n in ("FALLBACK", "HEADLESS-1", "DAYLIGHT-DC1", "SCREENFERRY-IPAD-x",
                                           "SCREENFERRY-IPAD-APPS-0123456789abcdef", "Virtual-1")),
        ]

        def choose(rows):
            self.assertEqual([row["name"] for row in rows], ["Example Panel (eDP-1)", "Desk (DP-2)"])
            for row in rows:
                self.assertEqual(set(row), {"name", "id"})
                self.assertRegex(row["id"], "^[0-9a-f]{32}$")
            selection = f"MIRROR {rows[1]['id']}\n".encode()
            return selection + selection

        replies = await self.exchange(b"REQUEST MIRROR\n", choose)
        self.assertTrue(replies[-1].startswith(b"ERROR "))
        self.run.assert_called_once()
        command = self.run.call_args.args[0]
        self.assertEqual(command[command.index("--mirror") + 1], "DP-2")
        self.assertFalse({"--pick-apps", "--only-screen", "--aquamarine"}.intersection(command))
        self.assertEqual(self.tray.ask.call_args.kwargs["scope"], "mirror")

    async def test_unplug_replacement_or_disabled_display_never_falls_back(self):
        for current in ([], [dict(self.panel, serial="replacement")], [dict(self.panel, id=2)],
                        [dict(self.panel, disabled=True)]):
            self.monitors.side_effect = [[self.panel], current]
            replies = await self.exchange(b"REQUEST MIRROR\n",
                                          lambda rows: f"MIRROR {rows[0]['id']}\n".encode())
            self.assertTrue(replies[-1].startswith(b"ERROR "))
            self.run.assert_not_called()

    async def test_mirror_rejects_connector_names_and_expires_choices(self):
        for invalid in (b"eDP-1", b"a" * 32):
            replies = await self.exchange(b"REQUEST MIRROR\n", lambda rows: b"MIRROR " + invalid + b"\n")
            self.assertTrue(replies[-1].startswith(b"ERROR "))

        with patch.object(ipad_wifi, "_CHOICE_TIMEOUT", 0):
            replies = await self.exchange(b"REQUEST MIRROR\n",
                                          lambda rows: f"MIRROR {rows[0]['id']}\n".encode())
            self.assertTrue(replies[-1].startswith(b"ERROR "))
        self.run.assert_not_called()

    async def test_offer_is_not_valid_after_a_new_request_or_on_a_new_connection(self):
        def choose(rows):
            self.tray.ask.return_value = False
            return f"REQUEST APPS\nMIRROR {rows[0]['id']}\n".encode()

        replies = await self.exchange(b"REQUEST MIRROR\n", choose)
        self.assertEqual(replies[1], b"DECLINED")
        self.assertTrue(replies[2].startswith(b"ERROR "))
        self.tray.ask.return_value = True
        offer, = await self.exchange(b"REQUEST MIRROR\n")
        token = json.loads(offer[9:])[0]["id"]
        error, = await self.exchange(f"MIRROR {token}\n".encode())
        self.assertTrue(error.startswith(b"ERROR "))
        self.run.assert_not_called()

    async def test_control_errors_do_not_leak_details_or_start_a_different_mode(self):
        self.monitors.side_effect = [[], [dict(self.panel, model="x" * 16384)], OSError("private")]
        self.run.side_effect = OSError("private")
        replies = await self.exchange(b"REQUEST MIRROR\n" * 3 + b"REQUEST UNKNOWN\nREQUEST APPS\n")
        self.assertEqual(len(replies), 5)
        for reply in replies:
            self.assertTrue(reply.startswith(b"ERROR "))
            self.assertNotIn(b"private", reply)
        self.run.assert_called_once()
        self.assertIn("--pick-apps", self.run.call_args.args[0])
