import json
import os
from pathlib import Path
import struct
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

    def test_spatial_mode_change_does_not_revert_or_restart_the_desktop(self):
        args = SimpleNamespace(extend=True, spatial=True, width=2944, height=1260, output="SCREENFERRY-IPAD-01234567")
        with patch("broker.find", return_value=dict(width=1640, height=1480)), patch("broker.set_mode") as change:
            self.assertFalse(broker.restore_mode(args))
            change.assert_not_called()

    def test_spatial_pointer_covers_the_entire_crop_even_on_a_wide_atlas(self):
        for spatial, expected in [(True, (-1, -1)), (False, (-.5, 1))]:
            header = broker._stream_header(1280, 1440, 2560, 1440, interactive=True, spatial=spatial)
            self.assertEqual(struct.unpack(">HHff", header), (2560, 1440, *expected))

    def test_ipad_window_keeps_portrait_shape_and_percent_after_encoder_alignment(self):
        for pixels in ((1365, 2048), (2048, 2732), (2732, 2048), (666, 1721)):
            for percent in (50, 75, 100):
                with self.subTest(pixels=pixels, percent=percent):
                    width, height = broker.ipad_mode(pixels, percent, True)
                    self.assertEqual(width % 16, 0)
                    self.assertEqual(height % 8, 0)
                    self.assertLessEqual(height, 2304)
                    self.assertAlmostEqual(width, min(pixels[0], pixels[0]*2304/pixels[1])*percent/100,
                                           delta=16)
                    self.assertAlmostEqual(height, width*pixels[1]/pixels[0], delta=6)
                    self.assertEqual((width, height), broker.ipad_mode(broker.even_size(*pixels), percent, True))
        self.assertEqual(broker.ipad_mode((900, 1600), 75, False), (672, 1192))

    def test_desktop_refresh_follows_what_the_encoder_sustains(self):
        rate = broker.ave_rate
        self.assertEqual(rate(2240, 1260, 60, 180e6), 60)
        self.assertEqual(rate(2944, 1260, 60, 180e6), 45)
        self.assertEqual(rate(4096, 1152, 60, 180e6), 30)
        self.assertEqual(rate(2720, 2038, 60, 180e6), 30)
        self.assertEqual(rate(4096, 1152, 60, 350e6), 60)
        self.assertEqual(rate(2944, 1260, 30, 350e6), 30)
        self.assertEqual(rate(4096, 2176, 15, 100e6), 15)

    def test_spatial_headroom_must_hold_at_the_actual_frame_size(self):
        with patch.object(broker, 'ave_budget', return_value=350e6) as timed:
            w, h = broker.spatial_frame(2240, 1260, 60, 350e6)
            self.assertGreater(w, 3000)
            self.assertEqual(w * 9, h * 16)
            self.assertLessEqual(w * h * 60, 350e6)
            timed.assert_called_once_with(w, h, fallback=0)
            timed.return_value = 250e6
            self.assertEqual(broker.spatial_frame(2240, 1260, 60, 350e6), (2240, 1260))
            timed.reset_mock()
            self.assertEqual(broker.spatial_frame(2240, 1260, 60, 175e6), (2240, 1260))
            self.assertEqual(broker.spatial_frame(4096, 1152, 60, 500e6), (4096, 1152))
            timed.assert_not_called()

    def test_unknown_speed_does_not_authorize_a_larger_frame(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp), \
                patch('broker.encoder_speed', return_value=None):
            self.assertEqual(broker.spatial_frame(2240, 1260, 30, broker.AVE_FALLBACK), (2240, 1260))

    def test_encoder_is_timed_once_per_size_and_a_tenth_is_kept_back(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp), \
                patch("broker.encoder_speed", return_value=150e6) as timed:
            slow = broker.ave_budget(2240, 1260)
            self.assertAlmostEqual(slow, 135e6)
            self.assertEqual(broker.ave_budget(2240, 1260), slow)
            timed.assert_called_once_with(2240, 1260)
            broker.ave_budget(4096, 1152)
            self.assertEqual(timed.call_count, 2)
            # A machine with a slower encoder paces the size this one carries at 60.
            self.assertEqual(broker.ave_rate(2240, 1260, 60, slow), 45)

    def test_an_encoder_that_cannot_be_timed_is_assumed_slow_and_timed_again(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp), \
                patch("broker.encoder_speed", side_effect=[None, 400e6]):
            self.assertEqual(broker.ave_budget(4096, 1152), 180e6)
            self.assertAlmostEqual(broker.ave_budget(4096, 1152), 360e6)

    def test_encoder_is_timed_again_while_the_other_encoder_is_busy(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp), \
                patch("broker.encoder_speed", return_value=200e6) as timed:
            directory = broker.runtime()
            (directory / "encoder-budget-4096x1152").write_text("373e6")
            with (directory / "video17.lock").open("a") as own, (directory / "video18.lock").open("a") as other:
                fcntl.flock(own, fcntl.LOCK_EX)
                self.assertEqual(broker.ave_budget(4096, 1152), 373e6)
                timed.assert_not_called()
                fcntl.flock(other, fcntl.LOCK_EX)
                # A machine whose encoders share their speed paces the second capture by what is left.
                self.assertAlmostEqual(broker.ave_budget(4096, 1152), 180e6)
                self.assertAlmostEqual(broker.ave_budget(4096, 1152), 180e6)
                timed.assert_called_once_with(4096, 1152)
            self.assertEqual(broker.ave_budget(4096, 1152), 373e6)

    def test_pacing_native_ipad_and_scaled_android_before_conversion(self):
        for source, target in [((2048, 1536), (2048, 1536)), ((2754, 1892), (2752, 1890))]:
            filters = broker.capture_filters(source, target, 60, True, True)
            self.assertTrue(filters.startswith("select="))
            self.assertIn(str(0.95 / 30), filters)
            self.assertEqual("scale=" in filters, source != target)
        for fps, hardware, size in [(60, False, (2048, 1536)), (60, True, (1920, 1080)),
                                    (15, True, (2752, 1890)), (30, True, (2752, 1890))]:
            self.assertEqual(broker.capture_filters(size, size, fps, hardware, True), "null")
