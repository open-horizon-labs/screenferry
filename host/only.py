#!/usr/bin/python3
"""Make a tablet's extended display the only screen, and bring the others back.

    only.py enter KEY OUTPUT   turn off every other physical display
    only.py leave KEY          turn them back on; safe to repeat
    only.py panic              leave for every tablet and stop those sessions
"""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess as sp
import sys
import threading

from broker import runtime

VIRTUAL = ("SCREENFERRY-", "DAYLIGHT-", "HEADLESS-")
PROFILE = "screenferry-only"


def state(key):
    return runtime() / f"only-{key}.json"


def monitors():
    return json.loads(sp.check_output(["hyprctl", "monitors", "all", "-j"], text=True, timeout=10))


def rule(text):
    sp.run(["hyprctl", "eval", f"hl.monitor({{{text}}})"], capture_output=True, timeout=10)


def enable(m, screens):
    from spatial_monitors import _rect

    # The broker can still own its resized desktop and apps while the sender
    # exits. Don't issue an overlapping monitor rule if the manager failed.
    position = f'{m["x"]}x{m["y"]}'
    x, y, w, h = _rect(m)
    for screen in screens:
        if screen["disabled"] or not screen["name"].startswith(VIRTUAL):
            continue
        if not screen["width"] or not screen["height"]:
            continue
        a, b, u, v = _rect(screen)
        if x < a + u and a < x + w and y < b + v and b < y + h:
            position = "auto"
            break
    rule(
        f'output="{m["name"]}",disabled=false,mode="{m["width"]}x{m["height"]}@{m["refreshRate"]:.2f}",'
        f'position="{position}",scale={m["scale"]:.5f},transform={m["transform"]}'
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


@contextlib.contextmanager
def _profile_lock():
    # Tray toggles run in another process. Don't let an outstanding apply
    # put the dark profile back after leave has restored the laptop.
    with (runtime() / (PROFILE + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@_profile_lock()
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
        saved = _profile_path()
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


def _profile_path():
    config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return config / "hyprmoncfg/profiles" / (PROFILE + ".json")


def _layout_socket(output):
    return str(runtime() / (output + ".layout"))


def layout_changed(output):
    # The broker knows when all modes and positions have settled. A
    # monitoradded event fires earlier, with the initial headless fallback mode.
    path = _layout_socket(output)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        with contextlib.suppress(FileNotFoundError, ConnectionRefusedError, BlockingIOError):
            sock.sendto(b"update", path)


def _pin_apps(output, screens):
    # hyprmoncfgd pins a copy, not the file. Pin the settled desktop and
    # apps together, keeping the desktop's saved identity and other settings.
    path = _profile_path()
    previous = path.read_text()
    layout = json.loads(previous)
    prefix = "SCREENFERRY-APP-" + output.removeprefix("SCREENFERRY-IPAD-") + "-"
    base = [m for m in layout["outputs"] if not m["name"].startswith(prefix)]
    index = next((i for i, m in enumerate(base) if m["name"] == output), None)
    if index is None:
        return
    desktop = base[index]
    for m in screens:
        name = m["name"]
        if m["disabled"] or not (name == output or name.startswith(prefix)):
            continue
        w, h, hz = m["width"], m["height"], m["refreshRate"]
        entry = dict(desktop, enabled=True, mode=f"{w}x{h}@{hz:.2f}Hz", width=w, height=h, refresh=hz,
                     x=m["x"], y=m["y"], scale=m["scale"], transform=m["transform"])
        if name == output:
            base[index] = entry
        else:
            entry.update(name=name, key=name.lower(), match_key=name.lower())
            base.append(entry)
    if layout["outputs"] == base:
        return
    layout["outputs"] = base
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(layout, indent=2))
    pending.replace(path)
    try:
        if manager("apply", PROFILE, "--confirm-timeout", "0").returncode:
            raise OSError("Could not apply the temporary spatial arrangement.")
    except (OSError, sp.SubprocessError):
        # Don't mistake an unapplied file for a pinned layout on the next update.
        pending.write_text(previous)
        pending.replace(path)
        raise


def _follow_apps(sock, key, output, stopping):
    while not stopping.is_set() and sock.recv(16):
        try:
            with _profile_lock():
                path = state(key)
                if not path.exists() or not json.loads(path.read_text()).get("profile"):
                    continue
                screens = monitors()
                # Never darken the laptop during the broker's output teardown.
                if stopping.is_set() or not any(m["name"] == output and not m["disabled"] for m in screens):
                    return
                _pin_apps(output, screens)
        except (OSError, ValueError, KeyError, sp.SubprocessError) as exc:
            print(f"Only-screen profile unavailable: {exc}", file=sys.stderr)


@contextlib.contextmanager
def follow_apps(key, output):
    address = Path(_layout_socket(output))
    address.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.bind(str(address))
        stopping = threading.Event()
        worker = threading.Thread(target=_follow_apps, args=(sock, key, output, stopping), daemon=True)
        worker.start()
        try:
            yield
        finally:
            stopping.set()
            address.unlink(missing_ok=True)
            sock.shutdown(socket.SHUT_RD)
            # Finish any in-flight apply before leave restores the original layout.
            worker.join()


@_profile_lock()
def leave(key):
    path = state(key)
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if saved["profile"]:
        with contextlib.suppress(OSError, sp.SubprocessError):
            manager("apply", saved["profile"], "--confirm-timeout", "0")
        with contextlib.suppress(OSError, sp.SubprocessError):
            manager("delete", PROFILE)
    # Whatever the layout daemon did, no display this session turned off may stay off.
    screens = monitors()
    dark = {m["name"] for m in screens if m["disabled"]}
    for m in saved["monitors"]:
        if m["name"] in dark:
            enable(m, screens)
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
