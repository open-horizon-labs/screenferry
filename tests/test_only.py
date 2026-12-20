import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import only

PANEL = dict(name="eDP-1", disabled=False, width=3024, height=1964, refreshRate=60.0,
             x=3239, y=1600, scale=1.3333334, transform=0)
VIRTUAL = dict(PANEL, name="SCREENFERRY-IPAD-1", width=2240, height=1260, x=0, y=0, scale=1)
OTHER_TABLET = dict(VIRTUAL, name="SCREENFERRY-IPAD-2")


class OnlyScreenTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.screens = [dict(PANEL), dict(VIRTUAL), dict(OTHER_TABLET)]
        self.rules = []
        self.calls = []
        self.profile = None
        self.fail = set()

        def rule(text):
            self.rules.append(text)
            name = text.split('"')[1]
            for screen in self.screens:
                if screen["name"] == name:
                    screen["disabled"] = "disabled=true" in text

        def manager(*args):
            self.calls.append(args)
            saved = self.root / "hyprmoncfg/profiles/screenferry-only.json"
            if args[0] == "save":
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_text(json.dumps(dict(
                    name=args[1], outputs=[dict(name=s["name"], enabled=True) for s in self.screens])))
            elif args[0] == "apply" and args[0] not in self.fail:
                wanted = {"screenferry-only": json.loads(saved.read_text())["outputs"] if saved.exists() else []}
                for entry in wanted.get(args[1], [dict(name=s["name"], enabled=True) for s in self.screens]):
                    next(s for s in self.screens if s["name"] == entry["name"])["disabled"] = not entry["enabled"]
            elif args[0] == "delete":
                saved.unlink(missing_ok=True)
            return SimpleNamespace(returncode=int(args[0] in self.fail), stdout="")

        for target, value in (("runtime", lambda: self.root), ("monitors", lambda: self.screens),
                              ("rule", rule), ("manager", manager),
                              ("managed_profile", lambda: self.profile)):
            patcher = patch.object(only, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def dark(self):
        return [s["name"] for s in self.screens if s["disabled"]]

    def test_only_physical_displays_go_dark_and_return_with_their_layout(self):
        only.enter("key", "SCREENFERRY-IPAD-1")
        self.assertEqual(self.dark(), ["eDP-1"])
        only.leave("key")
        self.assertEqual(self.dark(), [])
        self.assertIn('mode="3024x1964@60.00",position="3239x1600",scale=1.33333,transform=0', self.rules[-1])
        self.assertFalse(only.state("key").exists())
        before = list(self.rules)
        only.leave("key")
        self.assertEqual(self.rules, before)

    def test_a_layout_daemon_gets_a_profile_instead_of_being_overridden(self):
        self.profile = "desk"
        only.enter("key", "SCREENFERRY-IPAD-1")
        self.assertEqual(self.dark(), ["eDP-1"])
        self.assertEqual(self.rules, [])
        only.leave("key")
        self.assertEqual(self.dark(), [])
        self.assertIn(("apply", "desk", "--confirm-timeout", "0"), self.calls)
        self.assertFalse((self.root / "hyprmoncfg/profiles/screenferry-only.json").exists())

    def test_daemon_reconciliation_keeps_spatial_positions_and_drops_retired_monitors(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        snapshot = only.state("key").read_bytes()
        self.calls.clear()
        app = dict(VIRTUAL, name="SCREENFERRY-APP-1-1", x=0, y=-900, width=1440, height=900)
        self.screens.extend([app, dict(app, name="SCREENFERRY-APP-10-1")])

        def notify():
            channel = Mock()
            channel.recv.side_effect = [b"update", b""]
            only._follow_apps(channel, "key", VIRTUAL["name"], threading.Event())
            return json.loads(only._profile_path().read_text())["outputs"]

        pinned = notify()
        self.assertEqual([m["name"] for m in pinned], [PANEL["name"], VIRTUAL["name"],
                                                       OTHER_TABLET["name"], app["name"]])
        self.assertEqual((pinned[-1]["x"], pinned[-1]["y"], pinned[-1]["mode"]),
                         (0, -900, "1440x900@60.00Hz"))
        self.assertFalse(pinned[0]["enabled"])
        self.assertEqual(notify(), pinned)
        app.update(x=-1280, y=50, width=1280)
        changed = notify()[-1]
        self.assertEqual((changed["x"], changed["y"], changed["width"]), (-1280, 50, 1280))
        self.screens.remove(app)
        self.assertEqual(notify(), pinned[:-1])
        self.assertEqual(self.calls, [("apply", "screenferry-only", "--confirm-timeout", "0")] * 3)
        self.assertEqual(only.state("key").read_bytes(), snapshot)
        only.leave("key")
        self.assertEqual(self.dark(), [])

    def test_desktop_resize_alone_survives_profile_reapply_and_reset(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        path = only._profile_path()
        layout = json.loads(path.read_text())
        layout["outputs"][1].update(key="desktop-identity", match_key="desktop-match")
        path.write_text(json.dumps(layout))
        self.calls.clear()
        desktop = self.screens[1]
        desktop.update(width=1920, height=1600, x=-600, y=80, scale=1.25, refreshRate=45)
        channel = Mock()
        channel.recv.side_effect = [b"update", b"update", b""]
        only._follow_apps(channel, "key", VIRTUAL["name"], threading.Event())
        pinned = json.loads(path.read_text())["outputs"]
        self.assertEqual(pinned[1], dict(layout["outputs"][1], width=1920, height=1600,
                                         x=-600, y=80, scale=1.25, transform=0, refresh=45,
                                         mode="1920x1600@45.00Hz"))
        self.assertEqual(pinned[::2], layout["outputs"][::2])
        self.assertEqual(self.calls, [("apply", "screenferry-only", "--confirm-timeout", "0")])
        desktop.update(VIRTUAL)
        only._pin_apps(VIRTUAL["name"], self.screens)
        self.assertEqual(json.loads(path.read_text())["outputs"][1]["mode"], "2240x1260@60.00Hz")
        only.leave("key")
        self.assertFalse(path.exists())
        self.assertEqual(self.dark(), [])

    def test_unapplied_resize_is_not_mistaken_for_the_live_profile(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        self.screens[1]["width"] = 1800
        self.fail.add("apply")
        with self.assertRaises(OSError):
            only._pin_apps(VIRTUAL["name"], self.screens)
        self.fail.clear()
        self.calls.clear()
        only._pin_apps(VIRTUAL["name"], self.screens)
        self.assertEqual(self.calls, [("apply", "screenferry-only", "--confirm-timeout", "0")])

    def test_tray_toggles_do_not_end_the_profile_listener(self):
        self.profile = "desk"
        def toggles():
            yield b"update"
            self.assertEqual(self.calls, [])
            only.enter("key", VIRTUAL["name"])
            self.screens[1]["height"] = 1400
            yield b"update"
            self.assertEqual(json.loads(only._profile_path().read_text())["outputs"][1]["height"], 1400)
            only.leave("key")
            self.calls.clear()
            yield b"update"
            self.assertEqual(self.calls, [])
            self.assertEqual(self.dark(), [])
            only.enter("key", VIRTUAL["name"])
            self.screens[1]["height"] = 1600
            yield b"update"
            yield b""

        channel = Mock()
        channel.recv.side_effect = toggles()
        only._follow_apps(channel, "key", VIRTUAL["name"], threading.Event())
        self.assertEqual(json.loads(only._profile_path().read_text())["outputs"][1]["height"], 1600)

    def test_failed_restore_avoids_overlapping_a_live_spatial_output(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        self.screens.append(dict(VIRTUAL, name="SCREENFERRY-APP-1-1", x=2200, y=1300))
        self.fail.add("apply")
        only.leave("key")
        self.assertEqual(self.dark(), [])
        self.assertIn('position="auto"', self.rules[-1])

    def test_teardown_never_reapplies_dark_profile_without_live_primary(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        self.screens.append(dict(VIRTUAL, name="SCREENFERRY-APP-1-1"))
        self.calls.clear()
        stopped = threading.Event()
        stopped.set()
        channel = Mock()
        channel.recv.side_effect = [b"update", b"update", b""]
        only._follow_apps(channel, "key", VIRTUAL["name"], stopped)
        self.screens.remove(VIRTUAL)
        only._follow_apps(channel, "key", VIRTUAL["name"], threading.Event())
        self.assertEqual(self.calls, [])
        only.leave("key")
        self.screens.append(dict(VIRTUAL))
        self.calls.clear()
        only._follow_apps(channel, "key", VIRTUAL["name"], threading.Event())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.dark(), [])

    def test_broker_wakes_only_the_matching_monitor_profile_worker(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        self.screens.append(dict(VIRTUAL, name="SCREENFERRY-APP-1-2", x=-2240))
        applied = threading.Event()
        apply = only.manager
        def manager(*args):
            result = apply(*args)
            applied.set()
            return result
        self.calls.clear()
        with patch.object(only, "manager", manager), only.follow_apps("key", VIRTUAL["name"]):
            only.layout_changed(OTHER_TABLET["name"])
            only.layout_changed(VIRTUAL["name"])
            self.assertTrue(applied.wait(1))
        self.assertEqual(self.calls, [("apply", "screenferry-only", "--confirm-timeout", "0")])
        self.assertEqual(json.loads(only._profile_path().read_text())["outputs"][-1]["x"], -2240)

    def test_a_display_the_daemon_left_dark_is_still_turned_back_on(self):
        self.profile = "desk"
        only.enter("key", "SCREENFERRY-IPAD-1")
        self.fail.add("apply")
        only.leave("key")
        self.assertEqual(self.dark(), [])

    def test_a_refused_profile_leaves_no_display_dark_without_a_way_back(self):
        self.profile = "desk"
        self.fail.add("apply")
        only.enter("key", "SCREENFERRY-IPAD-1")
        self.assertTrue(only.state("key").exists())
        only.leave("key")
        self.assertEqual(self.dark(), [])

    def test_panic_restores_displays_no_session_recorded(self):
        self.screens[0]["disabled"] = True
        with patch("subprocess.run"):
            only.panic()
        self.assertEqual(self.dark(), [])
