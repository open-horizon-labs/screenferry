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


def _adb_rows(adb):
    rows = subprocess.check_output([*adb, "devices", "-l"], text=True, timeout=5)
    for line in rows.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "device":
            yield fields[0], dict(f.split(":", 1) for f in fields[2:] if ":" in f)


def devices(adb):
    result = {}
    for serial, props in _adb_rows(adb):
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
    key = _android_key([*adb, "-s", serial])
    return key, output_name(model, key)


def _android_key(adb):
    physical = subprocess.check_output(
        [*adb, "shell", "getprop", "ro.serialno"], text=True, timeout=5
    ).strip()
    if not physical or physical in ("unknown", "null"):
        physical = subprocess.check_output(
            [*adb, "shell", "settings", "get", "secure", "android_id"],
            text=True,
            timeout=5,
        ).strip()
    if not physical or physical in ("unknown", "null"):
        raise RuntimeError("Android did not provide a stable device identity")
    return digest(physical)


def fleet_output(device_id, serial):
    """The private display slot is independent of local models and profiles."""
    if (not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{16}", device_id)
            or not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9_\[][A-Za-z0-9_.:%\[\]-]*", serial)):
        raise RuntimeError("Require a canonical fleet device and an explicit transport")
    if serial.startswith("ipad:"):
        if serial != "ipad:wifi:" + device_id:
            raise RuntimeError("Require the selected iPad's authenticated Wi-Fi link")
        return "SCREENFERRY-IPAD-" + device_id
    return "SCREENFERRY-ANDROID-" + device_id


def fleet_adb(adb, serial, device_id):
    """Pin one already authorized ADB connection, not an address that can be reused."""
    matches = [props.get("transport_id", "") for name, props in _adb_rows(adb) if name == serial]
    if len(matches) != 1 or not re.fullmatch(r"[1-9][0-9]*", matches[0]):
        raise RuntimeError("Require one connected authorized Android transport")
    target = [*adb, "-t", matches[0]]
    if _android_key(target) != device_id:
        raise RuntimeError("Android transport belongs to a different device")
    return target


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


def tablet_desktop(name):
    """A fixed-mode profile must never own the resizable tablet connector."""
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
