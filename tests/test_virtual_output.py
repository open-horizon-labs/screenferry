import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import broker
from devices import output_name


class VirtualOutputTests(unittest.TestCase):
    def test_names_separate_devices_and_keep_saved_layout(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, XDG_CONFIG_HOME=root, XDG_STATE_HOME=root
        ):
            self.assertEqual(output_name("A B", "123456789"), "SCREENFERRY-A-B-12345678")
            profiles = Path(root) / "hyprmoncfg/profiles"
            profiles.mkdir(parents=True)
            legacy = "DAYLIGHT-A-B-12345678"
            (profiles / "desk.json").write_text(json.dumps({"outputs": [{"name": legacy}]}))
            self.assertEqual(output_name("A B", "123456789"), legacy)
            self.assertEqual(output_name("A B", "abcdefghi"), "SCREENFERRY-A-B-abcdefgh")

    def test_recovery_only_owns_extended_output(self):
        args = SimpleNamespace(output="test", width=2754, height=1892,
                               scale=2, fps=60, extend=False)
        with patch("broker.find") as find, patch("broker.subprocess.run") as run:
            self.assertFalse(broker.restore_mode(args))
            find.assert_not_called()
            args.extend = True
            live = dict(width=2754, height=1892)
            find.side_effect = [None, live, dict(width=1920, height=1080, x=-50, y=20), live]
            self.assertFalse(broker.restore_mode(args))
            self.assertFalse(broker.restore_mode(args))
            self.assertTrue(broker.restore_mode(args))
            run.assert_called_once()
            self.assertIn('mode="2754x1892@60",position="-50x20"', run.call_args.args[0][-1])

    def test_pacing_native_ipad_and_scaled_android_before_conversion(self):
        for source, target in [((2048, 1536), (2048, 1536)), ((2754, 1892), (2752, 1890))]:
            filters = broker.capture_filters(source, target, 60, True, True)
            self.assertTrue(filters.startswith("select="))
            self.assertIn(str(0.95 / 30), filters)
            self.assertEqual("scale=" in filters, source != target)
        for fps, hardware, size in [(60, False, (2048, 1536)), (60, True, (1920, 1080)),
                                    (15, True, (2752, 1890)), (30, True, (2752, 1890))]:
            self.assertEqual(broker.capture_filters(size, size, fps, hardware, True), "null")
