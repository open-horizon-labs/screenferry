import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import doctor

UDID = "00008112-0123456789ABCDEF"
HEADSET = dict(product="Apple Vision Pro", serial=UDID.replace("-", ""), pid=0x12B1, speed=480)


class EncoderTests(unittest.TestCase):
    def test_distinguishes_concurrent_throughput_from_solo(self):
        with tempfile.TemporaryDirectory() as root, patch.object(doctor, "runtime", return_value=Path(root)), \
                patch.object(doctor, "encoders", return_value=["left", "right"]):
            for suffix, rate in [("", 306), ("-shared", 240)]:
                (Path(root) / f"encoder-budget-2560x1440{suffix}").write_text(str(rate * doctor.HEADROOM * 1e6))
            _, solo, concurrent = list(doctor.check_encoder())
            self.assertIn("306 megapixels", solo[1])
            self.assertNotIn("alongside", solo[1])
            self.assertIn("alongside the other encoder: 240 megapixels", concurrent[1])


class UsbTests(unittest.TestCase):
    def found(self, bus, listed, trusted=True, release=True):
        return list(doctor.usb_findings(bus, listed, lambda udid: trusted, release))

    def test_a_headset_a_stock_usbmuxd_ignores_is_a_problem_with_its_fix(self):
        (level, text), = self.found([HEADSET], [])
        self.assertEqual(level, "problem")
        self.assertIn("usbmuxd-git", text)
        (level, text), = self.found([HEADSET], [], release=False)
        self.assertEqual(level, "problem")
        self.assertNotIn("usbmuxd-git", text)
        (level, text), = self.found([dict(HEADSET, product="iPad", pid=0x12AB)], [])
        self.assertNotIn("usbmuxd-git", text)

    def test_a_reachable_device_is_checked_for_trust_and_link_speed(self):
        self.assertEqual(self.found([HEADSET], [UDID], trusted=False)[0][0], "problem")
        self.assertEqual(self.found([dict(HEADSET, speed=12)], [UDID])[0][0], "note")
        self.assertEqual(self.found([HEADSET], ["other", UDID]), [("ok", "Apple Vision Pro is on USB at 480 Mb/s.")])


class PrivacyTests(unittest.TestCase):
    def test_output_specific_rules_do_not_leak_window_titles(self):
        clients = [
            dict(mapped=True, monitor=1, address="0x1", title="private item", **{"class": "1Password"}),
            dict(mapped=True, monitor=2, address="0x2", title="private item", **{"class": "com.onepassword.OnePassword"}),
            dict(mapped=True, monitor=2, address="0x3", **{"class": "foot"}),
        ]
        def query(_, command, target, *args):
            if command == "clients":
                return json.dumps(clients)
            if command == "monitors":
                return json.dumps([dict(id=1, name="eDP-1"), dict(id=2, name="SCREENFERRY-IPAD-test")])
            self.assertEqual((command, args), ("getprop", ("no_screen_share",)))
            return {"address:0x1": "true", "address:0x2": "false"}[target]
        with patch.object(doctor, "out", query):
            hidden, visible = list(doctor.check_capture_privacy())
        self.assertIn("eDP-1: Hyprland hides 1Password", hidden[1])
        self.assertIn("SCREENFERRY-IPAD-test: 1Password is visible", visible[1])
        self.assertNotIn("private item", str((hidden, visible)))


class SessionTests(unittest.TestCase):
    def test_a_session_notes_software_encoding_and_a_slower_refresh(self):
        session = dict(phase="displaying", mode="extend", encoder="hardware", fps=60, refresh=60, width=2240, height=1260)
        self.assertEqual(doctor.session_notes(session), [])
        self.assertEqual(doctor.session_notes(dict(session, fps=30, refresh=30)), [])
        self.assertEqual(len(doctor.session_notes(dict(session, encoder="software"))), 1)
        note, = doctor.session_notes(dict(session, refresh=45, width=2944))
        self.assertIn("45 times a second, not 60", note)
        self.assertIn("2944 × 1260", note)
        self.assertEqual(doctor.session_notes(dict(session, phase="connecting", encoder="software")), [])

    def test_displays_left_off_after_a_session_are_a_problem_only_once_it_has_ended(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp):
            directory = doctor.runtime()
            (directory / "only-abc.json").write_text("{}")
            (level, text), = doctor.check_sessions()
            self.assertEqual(level, "problem")
            self.assertIn("only.py panic", text)
            (directory / "abc.json").write_text(json.dumps(dict(
                pid=os.getpid(), phase="displaying", serial="ipad:wifi:abc", output="SCREENFERRY-IPAD-1",
                mode="extend", encoder="software", fps=60, refresh=60, width=2240, height=1260)))
            levels = sorted(level for level, _ in doctor.check_sessions())
            self.assertEqual(levels, ["note", "ok"])
