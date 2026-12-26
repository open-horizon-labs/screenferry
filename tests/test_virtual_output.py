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
from devices import tablet_desktop, output_name
from spatial_topology import adjacent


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

    def test_resizable_ipad_avoids_daemon_owned_connector(self):
        name = "SCREENFERRY-IPAD-12345678"
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_CONFIG_HOME=root):
            profiles = Path(root) / "hyprmoncfg/profiles"
            profiles.mkdir(parents=True)
            self.assertEqual(tablet_desktop(name), name)
            saved = dict(name=name, x=4227, y=640, width=2048, height=1536)
            (profiles / "dock.json").write_text(json.dumps(dict(outputs=[saved])))
            output = tablet_desktop(name)
            self.assertNotEqual(output, name)
            self.assertEqual(tablet_desktop(name), output)
            (profiles / "another.json").write_text(json.dumps(dict(outputs=[dict(name=output)])))
            self.assertNotIn(tablet_desktop(name), (output, name))

    def test_ipad_reaches_laptop_at_half_size_and_after_resize(self):
        args = SimpleNamespace(output="SCREENFERRY-IPAD-12345678-WINDOW", tablet_window=True, apps=None,
                               width=1360, height=1016, scale=1.6, fps=60)
        dock = [
            dict(name="eDP-1", x=3239, y=1600, width=3024, height=1964, scale=1.3333334, transform=0),
            dict(name="DP-3", x=-601, y=1473, width=3840, height=1600, scale=1, transform=0),
            dict(name="DP-6", x=-2041, y=513, width=3840, height=2160, scale=1.5, transform=1),
        ]
        current = dict(name=args.output, x=4227, y=640, width=2048, height=1536, scale=1.6, transform=0)
        for width, height in ((1360, 1016), (1024, 1368), (2720, 2040), (1360, 1016)):
            args.width, args.height = width, height
            updated = dict(current, width=width, height=height, y=1600-round(height/1.6))
            with patch("broker.monitors", return_value=[*dock, current]), patch("broker.find", return_value=updated), \
                    patch("broker.subprocess.run") as run:
                current = broker.set_mode(args, current)
                run.assert_called_once()
                rule = run.call_args.args[0][-1]
                self.assertIn(f'output="{args.output}"', rule)
                self.assertIn(f'position="4227x{updated["y"]}"', rule)

    def test_ipad_stays_centered_on_dock_edge_after_resize(self):
        args = SimpleNamespace(output="SCREENFERRY-IPAD-12345678-WINDOW", tablet_window=True, apps=None,
                               width=1360, height=1016, scale=1.6, fps=60)
        laptop = dict(name="eDP-1", x=3239, y=1600, width=3024, height=1964, scale=1.3333334, transform=0)
        portrait = dict(name=args.output, x=5507, y=1977, width=864, height=1152, scale=1.6, transform=0)
        with patch("broker.monitors", return_value=[laptop, portrait]), \
                patch("broker.find", return_value=dict(width=1360, height=1016)), patch("broker.subprocess.run") as run:
            broker.set_mode(args, portrait)
            self.assertIn('position="5507x2019"', run.call_args.args[0][-1])

    def test_ipad_placement_respects_free_edges_and_negative_origins(self):
        self.assertEqual(adjacent((0, 0, 800, 600), (400, 300), []), (0, 0))
        self.assertEqual(adjacent((-800, 100, 800, 600), (640, 480), [(0, 0, 1200, 900)]), (-640, 100))
        # The closest edge on the right is blocked by another monitor.
        screens = [(0, 0, 1200, 900), (1200, 0, 800, 900)]
        self.assertEqual(adjacent((1200, 10, 800, 600), (800, 600), screens), (1200, -600))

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

    def test_tablet_window_keeps_portrait_shape_and_percent_after_encoder_alignment(self):
        for pixels in ((1365, 2048), (2048, 2732), (2732, 2048), (666, 1721)):
            for percent in (50, 75, 100):
                with self.subTest(pixels=pixels, percent=percent):
                    width, height = broker.tablet_mode(pixels, percent, True)
                    self.assertEqual(width % 16, 0)
                    self.assertEqual(height % 8, 0)
                    self.assertLessEqual(height, 2304)
                    self.assertAlmostEqual(width, min(pixels[0], pixels[0]*2304/pixels[1])*percent/100,
                                           delta=16)
                    self.assertAlmostEqual(height, width*pixels[1]/pixels[0], delta=6)
                    self.assertEqual((width, height), broker.tablet_mode(broker.even_size(*pixels), percent, True))
        self.assertEqual(broker.tablet_mode((900, 1600), 75, False), (672, 1192))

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
