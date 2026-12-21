"""Apply settings to a running tablet and restore its previous session on failure."""
import fcntl
import json
import subprocess as sp
import time
from pathlib import Path

from broker import monitors, path_for, runtime
from discovery import display_status, save_resolution, start_command
from devices import is_app_output


def capture_settings(status):
    if "mode" in status and "fps" in status and "encoder" in status:
        return (
            status["output"] if status["mode"] == "mirror" else "",
            status["fps"],
            status["encoder"],
        )
    argv = Path(f"/proc/{status['pid']}/cmdline").read_bytes().decode().split("\0")

    def option(name, default):
        return argv[argv.index(name) + 1] if name in argv else default

    return (
        option("--mirror", ""),
        status.get("fps", int(option("--fps", 60))),
        option("--encoder", "hardware"),
    )


def other_viewer(key, output):
    for p in runtime().glob("*.json"):
        if p.stem != key:
            info = display_status(p.stem)
            if info.get("output") == output and info.get("phase") != "error":
                return True
    return False


def switch(key, original, source, fps, percent=None, reshape=False):
    """Restart a session with new settings. reshape: the receiver wants a different picture size."""
    if is_app_output(original["output"]) or (source and is_app_output(source)):
        # Rebuilding a session from its display geometry would lose the window
        # selection or run application launch actions a second time.
        raise RuntimeError("Disconnect Send apps before changing the display mode or resolution.")
    unit = "daylight-tablet-" + key
    serial = original["serial"]
    old_source, old_fps, encoder = capture_settings(original)
    with (runtime() / (key + ".settings.lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if display_status(key).get("pid") != original["pid"]:
            raise RuntimeError("The session changed. Reopen its settings.")
        if (percent is not None or reshape) and other_viewer(key, original["output"]):
            raise RuntimeError("This capture is shared. Disconnect the other viewers before resizing it.")
        old_percent = original.get("resolution_percent")
        if old_percent is None:
            argv = Path(f"/proc/{original['pid']}/cmdline").read_bytes().decode().split("\0")
            old_percent = int(argv[argv.index("--resolution-percent") + 1]) if "--resolution-percent" in argv else 100
        if (
            source == old_source
            and other_viewer(key, original["output"])
            and fps != old_fps
        ):
            raise RuntimeError(
                "This capture is shared. Disconnect the other viewers before changing its rate."
            )
        if source and source not in {m["name"] for m in monitors()}:
            raise RuntimeError("That monitor is no longer connected.")
        if source == old_source and fps == old_fps and percent in (None, old_percent) and not reshape:
            return

        def wait_idle(output):
            path = path_for(output, aquamarine=original.get("backend") == "aquamarine" and output == original["output"])
            end = time.monotonic() + 9
            while (
                path.exists()
                and not other_viewer(key, output)
                and time.monotonic() < end
            ):
                time.sleep(0.15)

        def start(mirror, rate):
            # Keep a CLI-only opt-in (or opt-out) across resolution and shape changes.
            backend = original.get("backend") if not old_source else None
            sp.run(start_command(unit, serial, encoder, mirror, rate, backend=backend), check=True)
            end = time.monotonic() + 30
            while time.monotonic() < end:
                state = display_status(key)
                if state.get("phase") in ("displaying", "unconfirmed"):
                    return
                if sp.run(
                    ["systemctl", "--user", "is-active", "--quiet", unit]
                ).returncode:
                    raise RuntimeError(
                        display_status(key).get("error", "The sender stopped.")
                    )
                time.sleep(0.2)
            raise RuntimeError("Timed out waiting for the tablet.")

        geometry = runtime() / (original["output"].removeprefix("SCREENFERRY-IPAD-") + ".desktop")
        if percent is not None:
            if not source and serial.startswith("ipad:"):
                m = next(m for m in monitors() if m["name"] == original["output"])
                geometry.write_text(json.dumps([m["width"], m["height"], m["scale"]]))
            save_resolution(key, percent)
        if reshape:
            # The desktop takes the new shape at full size.
            geometry.unlink(missing_ok=True)
            save_resolution(key, 100)
        sp.run(["systemctl", "--user", "stop", unit], check=True)
        wait_idle(original["output"])
        try:
            start(source, fps)
        except (RuntimeError, sp.SubprocessError) as failure:
            sp.run(["systemctl", "--user", "stop", unit], capture_output=True)
            wait_idle(source or original["output"])
            try:
                if percent is not None:
                    save_resolution(key, old_percent)
                start(old_source, old_fps)
            except (RuntimeError, sp.SubprocessError) as restore:
                raise RuntimeError(
                    f"{failure} Restoring the previous stream also failed: {restore}"
                ) from restore
            raise RuntimeError(
                f"{failure} The previous stream was restored."
            ) from failure



if __name__ == "__main__":
    import sys
    key, pid, request = sys.argv[1:]
    original = display_status(key)
    if original.get("pid") == int(pid) and request in ("reshape", "50", "75", "100"):
        source, fps, _ = capture_settings(original)
        try:
            if request == "reshape":
                switch(key, original, source, fps, reshape=True)
            else:
                switch(key, original, source, fps, int(request))
        except (RuntimeError, OSError, sp.SubprocessError) as exc:
            sp.run(["notify-send", "Screenferry resolution change", str(exc)])
            sys.exit(str(exc))
