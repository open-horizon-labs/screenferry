"""Physical tablet identities and ADB transports used by the launcher and sender."""

import json
import hashlib
import os
from pathlib import Path
import re
import subprocess


SCALES = {"native": 1, "compact": 1.25, "comfortable": 1.5625, "large": 2}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def devices(adb):
    rows = subprocess.check_output([*adb, "devices", "-l"], text=True, timeout=5)
    result = {}
    for line in rows.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 2 or fields[1] != "device":
            continue
        props = dict(f.split(":", 1) for f in fields[2:] if ":" in f)
        serial = fields[0]
        result[serial] = (
            props.get("model", "Android"),
            "USB"
            if "usb" in props
            else "Wi-Fi"
            if ":" in serial or "_tcp" in serial
            else "ADB"
            if serial.startswith("emulator-")
            else "USB",
        )
    return result


def display_devices(adb):
    from ipad import attached
    try:
        rows = devices(adb)
    except (OSError, subprocess.SubprocessError):
        rows = {}
    from ipad_wifi import wireless_rows
    rows.update(attached())
    rows.update(wireless_rows())
    return rows


def tablet(adb, serial, model):
    if serial.startswith("ipad:"):
        key = serial.split(":")[2] if serial.startswith("ipad:wifi:") else digest(serial)
        return key, "SCREENFERRY-IPAD-" + key[:8]
    physical = subprocess.check_output(
        [*adb, "-s", serial, "shell", "getprop", "ro.serialno"], text=True, timeout=5
    ).strip()
    if not physical or physical == "unknown":
        physical = subprocess.check_output(
            [*adb, "-s", serial, "shell", "settings", "get", "secure", "android_id"],
            text=True,
            timeout=5,
        ).strip()
    if not physical or physical in ("unknown", "null"):
        raise RuntimeError("Android did not provide a stable device identity")
    key = digest(physical)
    return key, output_name(model, key)


def app_output(serial):
    # A new selection must never subscribe to an earlier capture during its
    # disconnect grace period. Only a transport handoff reuses this name.
    prefix = "SCREENFERRY-IPAD-" if serial.startswith("ipad:") else "SCREENFERRY-"
    return prefix + "APPS-" + os.urandom(8).hex()


def is_app_output(name):
    return bool(re.fullmatch(r"SCREENFERRY-(?:IPAD-)?APPS-[0-9a-f]{16}", name))


def _profiles():
    config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    for profile in (config / "hyprmoncfg/profiles").glob("*.json"):
        try:
            data = json.loads(profile.read_text())
        except (OSError, ValueError):
            continue
        outputs = data.get("outputs") if isinstance(data, dict) else None
        if isinstance(outputs, list):
            yield [out for out in outputs if isinstance(out, dict)]


def ipad_desktop(name):
    """A fixed-mode profile must never own the resizable iPad connector."""
    reserved = {out["name"] for outputs in _profiles() for out in outputs
                if isinstance(out.get("name"), str) and out["name"].startswith(name)}
    if name not in reserved:
        return name
    # Keep the existing profile intact. hyprmoncfg positions an unclaimed
    # output beside the desktop without enforcing a stale size on every poll.
    connector = name + "-WINDOW"
    index = 1
    while connector in reserved:
        index += 1
        connector = f"{name}-WINDOW-{index}"
    return connector


def output_name(model, key):
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    primary = state / "daylight-display/primary-dc1"
    if model == "DC_1" and primary.is_file() and primary.read_text().strip() == key:
        return "DAYLIGHT-DC1"

    suffix = re.sub(r"[^A-Za-z0-9-]", "-", model)[:32] + "-" + key[:8]
    legacy = "DAYLIGHT-" + suffix
    for outputs in _profiles():
        if any(out.get("name") == legacy for out in outputs):
            return legacy
    return "SCREENFERRY-" + suffix
