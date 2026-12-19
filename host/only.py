#!/usr/bin/python3
"""Make a tablet's extended display the only screen, and bring the others back.

    only.py enter KEY OUTPUT   turn off every other physical display
    only.py leave KEY          turn them back on; safe to repeat
    only.py panic              leave for every tablet and stop those sessions
"""

import json
import os
from pathlib import Path
import subprocess as sp
import sys

from broker import runtime

VIRTUAL = ("SCREENFERRY-", "DAYLIGHT-", "HEADLESS-")
PROFILE = "screenferry-only"


def state(key):
    return runtime() / f"only-{key}.json"


def monitors():
    return json.loads(sp.check_output(["hyprctl", "monitors", "all", "-j"], text=True, timeout=10))


def rule(text):
    sp.run(["hyprctl", "eval", f"hl.monitor({{{text}}})"], capture_output=True, timeout=10)


def enable(m):
    rule(
        f'output="{m["name"]}",disabled=false,mode="{m["width"]}x{m["height"]}@{m["refreshRate"]:.2f}",'
        f'position="{m["x"]}x{m["y"]}",scale={m["scale"]:.5f},transform={m["transform"]}'
    )


def manager(*args):
    return sp.run(["hyprmoncfg", *args], capture_output=True, text=True, timeout=20)


def managed_profile():
    """The profile hyprmoncfg is enforcing, when its daemon owns the monitor layout."""
    try:
        status = manager("status")
    except (OSError, sp.SubprocessError):
        return None
    fields = dict(line.split(": ", 1) for line in status.stdout.splitlines() if ": " in line)
    if status.returncode or fields.get("Daemon") != "running":
        return None
    return fields.get("Active profile")


def enter(key, output):
    path = state(key)
    if path.exists():
        return
    others = [
        m for m in monitors()
        if not m["disabled"] and m["name"] != output and not m["name"].startswith(VIRTUAL)
    ]
    if not others:
        return
    profile = managed_profile()
    # Record how to undo this before any display goes dark.
    path.write_text(json.dumps(dict(profile=profile, monitors=others)))
    if profile:
        # A layout daemon turns a display it expects back on, so the change has to be one of its profiles.
        saved = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "hyprmoncfg/profiles" / (PROFILE + ".json")
        try:
            if manager("save", PROFILE).returncode:
                raise OSError("hyprmoncfg could not save the layout")
            layout = json.loads(saved.read_text())
            names = {m["name"] for m in others}
            for entry in layout["outputs"]:
                if entry["name"] in names:
                    entry["enabled"] = False
            saved.write_text(json.dumps(layout, indent=2))
            if manager("apply", PROFILE, "--confirm-timeout", "0").returncode:
                raise OSError("hyprmoncfg could not apply the layout")
            return
        except (OSError, ValueError, KeyError, sp.SubprocessError):
            manager("apply", profile, "--confirm-timeout", "0")
            manager("delete", PROFILE)
            path.write_text(json.dumps(dict(profile=None, monitors=others)))
    for m in others:
        rule(f'output="{m["name"]}",disabled=true')


def leave(key):
    path = state(key)
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    try:
        if saved["profile"]:
            manager("apply", saved["profile"], "--confirm-timeout", "0")
            manager("delete", PROFILE)
    except (OSError, sp.SubprocessError):
        pass
    # Whatever the layout daemon did, no display this session turned off may stay off.
    dark = {m["name"] for m in monitors() if m["disabled"]}
    for m in saved["monitors"]:
        if m["name"] in dark:
            enable(m)
    path.unlink(missing_ok=True)


def panic():
    for path in runtime().glob("only-*.json"):
        key = path.stem.removeprefix("only-")
        sp.run(["systemctl", "--user", "stop", "daylight-tablet-" + key], capture_output=True)
        leave(key)
    for m in monitors():
        if m["disabled"] and not m["name"].startswith(VIRTUAL):
            rule(f'output="{m["name"]}",disabled=false,mode="preferred",position="auto",scale="auto"')


if __name__ == "__main__":
    command, *rest = sys.argv[1:] or [""]
    if command == "enter" and len(rest) == 2:
        enter(*rest)
    elif command == "leave" and len(rest) == 1:
        leave(*rest)
    elif command == "panic" and not rest:
        panic()
    else:
        sys.exit(__doc__)
