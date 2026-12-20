import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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

    def test_spatial_hotplug_renews_manual_selection_not_the_restore_snapshot(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        snapshot = only.state("key").read_bytes()
        self.calls.clear()
        events = ["monitoradded>>SCREENFERRY-APP-2-1\n", "monitoradded>>HDMI-A-1\n",
                  "monitorremoved>>SCREENFERRY-APP-10-1\n", "monitoraddedv2>>3,SCREENFERRY-APP-1-1,\n"]
        only._follow_apps(events, "key", VIRTUAL["name"], threading.Event())
        self.assertEqual(self.calls, [])
        for event in ("monitoradded", "monitorremoved"):
            self.screens[0]["disabled"] = False  # The normal laptop layout took over.
            only._follow_apps([event + ">>SCREENFERRY-APP-1-1\n"], "key", VIRTUAL["name"], threading.Event())
            self.assertEqual(self.dark(), ["eDP-1"])
        self.assertEqual(self.calls, [("apply", "screenferry-only", "--confirm-timeout", "0")] * 2)
        self.assertEqual(only.state("key").read_bytes(), snapshot)
        only.leave("key")
        self.assertEqual(self.dark(), [])
        self.assertIn(("apply", "desk", "--confirm-timeout", "0"), self.calls)

    def test_teardown_never_reapplies_dark_profile_without_live_primary(self):
        self.profile = "desk"
        only.enter("key", VIRTUAL["name"])
        event = ["monitorremoved>>SCREENFERRY-APP-1-1\n"]
        self.calls.clear()
        stopped = threading.Event()
        stopped.set()
        only._follow_apps(event, "key", VIRTUAL["name"], stopped)
        self.screens.remove(VIRTUAL)
        only._follow_apps(event, "key", VIRTUAL["name"], threading.Event())
        self.assertEqual(self.calls, [])
        only.leave("key")
        self.screens.append(dict(VIRTUAL))
        self.calls.clear()
        only._follow_apps(event, "key", VIRTUAL["name"], threading.Event())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.dark(), [])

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
