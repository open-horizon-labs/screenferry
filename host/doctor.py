#!/usr/bin/python3
"""Check this computer's Screenferry setup and its sessions.

    doctor.py                    what is broken, what costs performance, and what is fine
    doctor.py --still            also count frames for five seconds; leave the desktop alone meanwhile
    doctor.py --fleet-windows    check Fleet Windows VDI passt RTT, GPU overrides, and app frame times
    doctor.py --timing           summarize Screenferry timing logs in $XDG_RUNTIME_DIR/screenferry-timing
    doctor.py --window           show the report in a window
"""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess as sp
import sys
import time

from broker import HEADROOM, ave_rate, encoders, hardware_usable, path_for, runtime

ROOT = Path(__file__).resolve().parents[1]
ORDER = ("problem", "note", "ok")


def out(*command):
    """A command's output, or None when it is missing or fails."""
    try:
        done = sp.run(command, capture_output=True, text=True, timeout=10)
    except (OSError, sp.SubprocessError):
        return None
    return None if done.returncode else done.stdout.strip()


def session_notes(status):
    """What a running session is giving up, for the tray and the report."""
    if status.get("phase") != "displaying":
        return []
    notes = []
    if status.get("backend") == "aquamarine":
        notes.append("Aquamarine display: private windows are visible on this device, including password prompts.")
    if status.get("encoder") == "software":
        notes.append("Encoding in software, which takes more CPU than a hardware encoder.")
    asked, refresh = status.get("fps", 60), status.get("refresh", 60)
    if status.get("mode") == "extend" and refresh < asked:
        notes.append(
            f"Refreshing {refresh} times a second, not {asked}: "
            f"the hardware encoder cannot keep up with {status['width']} × {status['height']} any faster."
        )
    return notes


def check_tools():
    missing = [name for name in ("hyprctl", "ffmpeg") if not shutil.which(name)]
    missing += [name for name in ("build/capture/wf-recorder", "build/daylight-touch") if not (ROOT / name).exists()]
    if missing:
        yield "problem", f"Nothing can be captured without {', '.join(missing)}. Install what is missing and run host/build."
    optional = {"idevice_id": "iPads and headsets over USB", "avahi-browse": "devices over Wi-Fi", "adb": "Android tablets"}
    for name, purpose in optional.items():
        if not shutil.which(name):
            yield "note", f"{name} is not installed, so {purpose} are not found."
    if out("systemctl", "--user", "is-active", "--quiet", "screenferry-discovery") is None:
        yield "problem", ("The Screenferry service is not running, so devices cannot ask to connect and the tray "
                          "is gone. Start it: systemctl --user start screenferry-discovery")


def check_encoder():
    count = len(encoders())
    if not count and not hardware_usable():
        unloaded = out("modinfo", "-n", "apple_ave") and not Path("/sys/module/apple_ave").exists()
        yield "note", ("No hardware H.264 encoder can be opened, so sessions encode in software. That takes "
                       "about two CPU cores at 2240 × 1260 while the picture changes."
                       + (" This kernel has the apple-ave driver, but it is not loaded." if unloaded else ""))
        return
    yield "ok", f"Hardware encoder: {count} Apple encoder{'s' * (count != 1)}." if count else "A hardware encoder is available."
    for cache in sorted(runtime().glob("encoder-budget-*")):
        dimensions = cache.name.removeprefix("encoder-budget-")
        width, height = map(int, dimensions.removesuffix("-shared").split("x"))
        context = " alongside the other encoder" if dimensions.endswith("-shared") else ""
        budget = float(cache.read_text())
        yield "ok", (f"Encoder timed at {width} × {height}{context}: {budget / HEADROOM / 1e6:.0f} megapixels a second, "
                     f"so that size refreshes {ave_rate(width, height, 60, budget)} times a second.")


def usb_findings(bus, listed, trusted, release):
    """bus: Apple mobile devices on USB. listed: identifiers usbmuxd reports. release: usbmuxd is a stock release."""
    if not bus:
        yield "ok", "No iPad or headset is plugged in."
    for device in bus:
        name = device["product"] or "An Apple device"
        udid = next((u for u in listed if u.replace("-", "") == device["serial"]), None)
        if not udid:
            # Releases up to 1.1.1 only claim product numbers through 12af; Apple Vision Pro is 12b1.
            fix = ("This usbmuxd release ignores it: install a build of usbmuxd's current source (usbmuxd-git)."
                   if release and device["pid"] > 0x12AF else "Check that usbmuxd is installed and can start.")
            yield "problem", f"{name} is plugged in but cannot be reached over USB. {fix}"
        elif not trusted(udid):
            yield "problem", f"{name} does not trust this computer. Unlock it, plug it in again and accept Trust This Computer."
        elif device["speed"] < 480:
            yield "note", f"{name} is on a {device['speed']} Mb/s USB link, too slow for a sharp picture. Try another cable or port."
        else:
            yield "ok", f"{name} is on USB at {device['speed']} Mb/s."


def check_usb():
    bus = []
    for vendor in Path("/sys/bus/usb/devices").glob("*/idVendor"):
        def read(name):
            path = vendor.with_name(name)
            return path.read_text().strip() if path.exists() else ""
        pid = int(read("idProduct") or "0", 16)
        if read("idVendor") == "05ac" and 0x1290 <= pid <= 0x12FF:
            bus.append(dict(product=read("product"), serial=read("serial"), pid=pid, speed=int(float(read("speed") or 0))))
    yield from usb_findings(
        bus,
        (out("idevice_id", "-l") or "").split(),
        lambda udid: out("idevicepair", "-u", udid, "validate") is not None,
        "-g" not in (out("usbmuxd", "--version") or ""),
    )


def check_wifi():
    from ipad import usb_serial
    from ipad_wifi import STATE
    if shutil.which("avahi-browse") and out("systemctl", "is-active", "--quiet", "avahi-daemon") is None:
        yield "problem", ("avahi-daemon is not running, so devices cannot find this computer over Wi-Fi. "
                          "Start it: sudo systemctl enable --now avahi-daemon")
    for line in (out("iw", "dev") or "").splitlines():
        if line.split()[:1] == ["Interface"]:
            interface = line.split()[1]
            if (out("iw", "dev", interface, "get", "power_save") or "").endswith("on"):
                yield "note", (f"Wi-Fi power saving is on for {interface}, which can delay frames sent over Wi-Fi. "
                               f"Turn it off: sudo iw dev {interface} set power_save off")
    for record in STATE.glob("*"):
        if "." in record.name:
            continue
        name = json.loads(record.read_text()).get("name", record.name)
        if (runtime() / f"wifi-{record.name}.sock").is_socket():
            yield "ok", f"{name} is linked over Wi-Fi."
        elif usb_serial(record.name):
            yield "note", (f"{name} is plugged in but not linked over Wi-Fi, so its display cannot carry on if "
                           "the cable drops. Open Screenferry on it, on this network.")
        else:
            yield "ok", f"{name} is paired for Wi-Fi and not connected now."


def check_capture_privacy():
    # Ask Hyprland for the effective rule on each window. A class default can
    # be overridden per workspace; never include window titles in the report.
    clients = out("hyprctl", "clients", "-j")
    if not clients:
        return
    states = set()
    for window in json.loads(clients):
        if not window.get("mapped") or window.get("class", "").lower() not in (
            "1password", "com.onepassword.onepassword"
        ):
            continue
        value = out("hyprctl", "getprop", "address:" + window["address"], "no_screen_share")
        if value in ("true", "false"):
            states.add((window["monitor"], value))
    if not states:
        if Path("/usr/share/omarchy/default/hypr/apps/1password.lua").is_file():
            yield "note", ("Omarchy hides 1Password from screen capture by default. If an approval looks like "
                           "a black rectangle, run Check setup with the prompt open or use a physical display.")
        return
    outputs = {m["id"]: m["name"] for m in json.loads(out("hyprctl", "monitors", "-j") or "[]")}
    for monitor, value in sorted(states):
        name = outputs.get(monitor, f"monitor {monitor}")
        if value == "true" and name.startswith("SCREENFERRY-IPAD-") and path_for(name, aquamarine=True).is_socket():
            yield "note", (f"{name}: 1Password is visible on the Aquamarine display. "
                           "Hyprland still hides it from ordinary screen capture.")
        elif value == "true":
            yield "note", (f"{name}: Hyprland hides 1Password from Screenferry (no_screen_share). "
                           "For a blank approval prompt, use the laptop display or move the window to a trusted output.")
        else:
            yield "note", (f"{name}: 1Password is visible to screen capture. Other recorders and viewers "
                           "of this output can also see the vault and approval prompts.")


def check_desktop():
    def on(option):
        value = out("hyprctl", "getoption", option)
        return bool(value) and value.splitlines()[0].split()[-1] == "true"
    if on("animations:enabled"):
        yield "note", ("Hyprland animations are on. Each window or workspace change is a burst of full-screen "
                       "motion to encode, and wide pictures can drop frames during it.")
    if on("decoration:blur:enabled"):
        yield "note", "Hyprland blur is on. Text over a blurred background takes more data and looks softer when it changes."


def delivery_findings(key):
    try:
        flow = json.loads((runtime() / (key + ".flow")).read_text())
    except FileNotFoundError:
        return
    if time.monotonic() - flow["timestamp"] > 3:
        return

    def duration(value):
        return "idle" if value is None else f"{value:.1f} ms"

    capture = flow["capture"]
    if capture:
        source = "shared memory"
        if capture["gpu"]:
            source = "GPU with NV12 readback" if capture["readback"] else "GPU to encoder"
        cursor = "separate" if capture.get("cursor") else "in picture"
        yield "ok", (
            f"Capture: {source}, cursor {cursor}. "
            f"Capture {duration(capture['capture_ms'])}, conversion {duration(capture['convert_ms'])}, "
            f"encode {duration(capture['encode_ms'])}, decode {duration(flow['decode_ms'])}.")
        saved = capture["saved_bytes"]
        yield "ok", (
            f"Last capture sample: {capture['damage_pct']:.1f}% changed block area; "
            f"{capture['skipped']} of {capture['frames']} frames and {capture['skipped_tiles']} additional halves skipped. "
            f"Estimated video avoided: {saved / 1024:.1f} KiB, based on encoded sizes.")
    else:
        yield "ok", f"Standard recorder. Decode {duration(flow['decode_ms'])}."
    yield "note" if flow["drops"] else "ok", (
        f"Queue peak {flow['queue']} frames, {flow['inflight']} of {flow['window']} in flight, "
        f"{flow['drops']} dropped awaiting resync. Frame age to render acknowledgement (p95): {duration(flow['age_ms'])}.")
    if flow["rtt_ms"] is not None:
        rate = (f" Encoder target {capture.get('bitrate', flow['target_bps']) / 1e6:.1f} Mb/s."
                if flow["adaptive"] else "")
        yield "ok", f"Round trip {duration(flow['rtt_ms'])}, jitter {duration(flow['jitter_ms'])}.{rate}"


def check_sessions():
    from discovery import display_status
    for state in runtime().glob("*.json"):
        if state.name.startswith("only-"):
            status = display_status(state.stem.removeprefix("only-"))
            if status.get("phase", "error") == "error":
                yield "problem", ("Other displays were turned off for a session that has ended. "
                                  f"Turn them back on: {ROOT / 'host/only.py'} panic")
            continue
        status = display_status(state.stem)
        if status.get("phase") == "error":
            yield "problem", f"{status['output']}: {status.get('error', 'The session failed.')}"
        elif status.get("phase") == "displaying":
            link = "Wi-Fi" if status["serial"].startswith("ipad:wifi:") else "USB"
            encoder = "software" if status.get("encoder") == "software" else "hardware"
            yield "ok", f"{status['output']}: {status['width']} × {status['height']} over {link}, {encoder} encoding."
            for note in session_notes(status):
                yield "note", f"{status['output']}: {note}"
            if status.get("vision"):
                yield from delivery_findings(state.stem)


def check_still(seconds=5):
    """Frames an iPad or headset showed while nobody touched the desktop."""
    def frames():
        counts = {}
        for path in runtime().glob("*.perf"):
            data = json.loads(path.read_text())
            if time.monotonic() - data["timestamp"] < 3:
                counts[path.stem] = data["frames"], data["elapsed"]
        return counts
    before = frames()
    if not before:
        yield "note", "No iPad or headset is displaying, so there are no frames to count."
        return
    time.sleep(seconds)
    for key, (shown, elapsed) in frames().items():
        if key in before and elapsed > before[key][1]:
            rate = (shown - before[key][0]) * 1000 / (elapsed - before[key][1])
            if rate > 5:
                yield "note", (f"{rate:.0f} frames a second were sent while the desktop was left alone. Something "
                               "on it repaints all the time: a clock with seconds, an animated border, a video "
                               "wallpaper, a visualizer.")
            else:
                yield "ok", f"{rate:.0f} frames a second while the desktop was left alone."


def _passt_year(version_line):
    match = re.search(r"\b(20\d{2})[_-]\d{2}[_-]\d{2}\b", version_line or "")
    return int(match.group(1)) if match else None


def passt_findings(binaries, rtt_ms):
    """Evaluate running passt versions and per-packet SSH RTT into the Windows VM."""
    for path, version in binaries:
        year = _passt_year(version)
        if year is None or year < 2025:
            yield ("problem", f"Old passt binary {path} ({version or 'unknown version'}) can stall every TCP "
                              "packet by ~500 ms. Switch to a 2025+ build (e.g. /usr/local/libexec/occ-vpn/passt).")
        else:
            yield ("ok", f"passt {path} ({version.splitlines()[0].strip()}) is current.")
    if rtt_ms is None:
        yield ("note", "Could not measure per-packet SSH RTT into the Windows VM.")
    elif rtt_ms > 50:
        yield ("problem", f"Windows VM SSH per-packet RTT is {rtt_ms:.1f} ms (expected < 5 ms). "
                          "Check passt version and port-forward socket.")
    elif rtt_ms > 15:
        yield ("note", f"Windows VM SSH per-packet RTT is elevated ({rtt_ms:.1f} ms).")
    else:
        yield ("ok", f"Windows VM SSH per-packet RTT is {rtt_ms:.1f} ms.")


def windows_app_findings(gpu_prefs, display_adapters, workspaces_metrics, horizon_rend_ms):
    """Flag cross-adapter GPU stalls and slow remote VDI client frame times."""
    virtio = any("virtio" in adapter.lower() for adapter in display_adapters)
    vdi_apps = ("workspacespersonal.exe", "workspaces.exe", "horizon-client.exe", "horizon-protocol.exe")
    bad_gpu = [name for name, val in gpu_prefs.items()
               if any(app in name.lower() for app in vdi_apps) and "gpupreference=2" in val.lower()]
    if virtio and bad_gpu:
        yield ("problem", "Windows UserGpuPreferences forces GpuPreference=2 on "
                          f"{', '.join(bad_gpu)} while VirtIO GPU DOD is the display adapter "
                          "(causes 150–400 ms/frame cross-adapter stalls). Remove those overrides.")
    elif bad_gpu:
        yield ("note", f"UserGpuPreferences forces GpuPreference=2 on {', '.join(bad_gpu)}.")
    else:
        yield ("ok", "No conflicting UserGpuPreferences GpuPreference=2 overrides on VDI clients.")

    client_ms = workspaces_metrics.get("client_ms")
    staleness_ms = workspaces_metrics.get("staleness_ms")
    fallbacks = workspaces_metrics.get("fallbacks", 0)
    if client_ms is not None:
        if client_ms > 30:
            yield ("problem", f"WorkSpaces client render time is {client_ms:.1f} ms (expected < 5 ms).")
        else:
            yield ("ok", f"WorkSpaces client render time is {client_ms:.1f} ms.")
    if staleness_ms is not None and staleness_ms > 120:
        yield ("note", f"WorkSpaces CaptureStalenessTime is {staleness_ms:.0f} ms "
                       "(remote WorkSpace capture/TCP pacing, not local Screenferry).")
    if fallbacks:
        yield ("note", f"WorkSpaces fell back from QUIC/UDP {fallbacks} time(s) during connect.")

    if horizon_rend_ms is not None:
        if horizon_rend_ms > 40:
            yield ("problem", f"Horizon video render time is {horizon_rend_ms:.1f} ms (expected < 15 ms).")
        else:
            yield ("ok", f"Horizon video render time is {horizon_rend_ms:.1f} ms.")


def timing_findings(guest_lines=(), filter_lines=(), viewer_lines=()):
    """Summarize Screenferry 3-stage timing logs for slow-update diagnosis."""
    inject_ms, pack_ms, poll_gaps_ms = [], [], []
    last_poll = None
    for line in guest_lines:
        parts = line.split()
        if len(parts) == 3 and parts[0] == "K":
            inject_ms.append((int(parts[2]) - int(parts[1])) / 1000.0)
        elif len(parts) == 7 and parts[0] == "F":
            poll, packed = int(parts[4]), int(parts[5])
            pack_ms.append((packed - poll) / 1000.0)
            if last_poll is not None:
                gap = (poll - last_poll) / 1000.0
                if gap < 100:
                    poll_gaps_ms.append(gap)
            last_poll = poll
    encode_ms = []
    for line in filter_lines:
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "E":
            encode_ms.append((int(parts[3]) - int(parts[2])) / 1000.0)
    present_ms = []
    for line in viewer_lines:
        parts = line.split()
        if len(parts) == 5 and parts[0] == "P":
            present_ms.append((int(parts[4]) - int(parts[2])) / 1000.0)

    if not (inject_ms or pack_ms or encode_ms or present_ms):
        yield ("note", "No timing samples found. Arm screenferry-timing/arm before starting a viewer to trace.")
        return
    if inject_ms:
        med = statistics.median(inject_ms)
        yield ("problem" if med > 25 else "ok", f"Guest SendInput median: {med:.2f} ms ({len(inject_ms)} keys).")
    if pack_ms:
        med = statistics.median(pack_ms)
        yield ("note" if med > 15 else "ok", f"Guest capture+pack median: {med:.2f} ms ({len(pack_ms)} frames).")
    if poll_gaps_ms:
        med = statistics.median(poll_gaps_ms)
        if med > 40:
            yield ("note", f"Guest burst frame interval median is {med:.1f} ms (~{1000 / med:.1f} FPS; "
                           "check high-resolution WindowCadence timer).")
    if encode_ms:
        med = statistics.median(encode_ms)
        yield ("note" if med > 15 else "ok", f"Filter encode median: {med:.2f} ms ({len(encode_ms)} frames).")
    if present_ms:
        med = statistics.median(present_ms)
        yield ("note" if med > 25 else "ok", f"Viewer decode+present median: {med:.2f} ms ({len(present_ms)} frames).")


def check_timing():
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "screenferry-timing"
    logs = sorted(base.glob("viewer-*.log"), key=lambda p: p.stat().st_mtime, reverse=True) if base.is_dir() else []
    viewer_lines = logs[0].read_text(errors="replace").splitlines() if logs else ()
    yield from timing_findings(viewer_lines=viewer_lines)


def check_fleet_windows(vdi_host="screenferry-vdi-admin", win_host="screenferry-win-vdi"):
    """Live read-only slow-update probe of Fleet VDI passt + Windows guest VDI apps."""
    # Run combined passt version + 3-packet SSH RTT probe on vdi_host
    vdi_py = r"""
import json, subprocess, time
from pathlib import Path
bins, seen = [], set()
for line in subprocess.check_output(["ps", "-eo", "cmd"], text=True).splitlines():
    parts = line.strip().split()
    if parts and Path(parts[0]).name.startswith("passt") and parts[0] not in seen:
        seen.add(parts[0])
        try:
            ver = subprocess.check_output([parts[0], "--version"], stderr=subprocess.STDOUT, text=True, timeout=3).splitlines()[0]
        except Exception:
            ver = ""
        bins.append([parts[0], ver])
rtt = None
try:
    p = subprocess.Popen(
        ["sudo", "-n", "-u", "vdi", "ssh", "-o", "BatchMode=yes", "-T", "win-vdi-guest",
         "cmd", "/C", "echo READY& for /L %i in (1,1,3) do @(set /p x=& echo OK)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    if p.stdout.readline().strip() == b"READY":
        samples = []
        for i in range(3):
            t0 = time.monotonic()
            p.stdin.write(f"k{i}\r\n".encode())
            p.stdin.flush()
            if p.stdout.readline().strip() == b"OK":
                samples.append((time.monotonic() - t0) * 1000.0)
        if samples:
            rtt = sorted(samples)[len(samples) // 2]
    p.stdin.close()
    p.wait(timeout=4)
except Exception:
    pass
print(json.dumps({"bins": bins, "rtt_ms": rtt}))
"""
    vdi_b64 = base64.b64encode(vdi_py.encode("utf-8")).decode("ascii")
    raw_vdi = out("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", vdi_host,
                  f"python3 -c \"import base64; exec(base64.b64decode('{vdi_b64}'))\"")
    if not raw_vdi:
        yield ("note", f"Could not reach {vdi_host} to check passt and VM SSH RTT.")
    else:
        data = json.loads(raw_vdi)
        yield from passt_findings(data.get("bins", ()), data.get("rtt_ms"))

    ps_script = r"""
$prefs = @{}
$p = Get-ItemProperty 'HKCU:\Software\Microsoft\DirectX\UserGpuPreferences' -ErrorAction SilentlyContinue
if ($p) {
  $p.PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' } | ForEach-Object { $prefs[$_.Name] = [string]$_.Value }
}
$adapters = @(Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | ForEach-Object { [string]$_.Name })
$ws = @{}
$wp = Get-ChildItem "$env:LOCALAPPDATA\Amazon Web Services\Amazon WorkSpaces\Logs\WorkSpacesPersonal_*.log" -ErrorAction SilentlyContinue |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($wp) {
  $c = Select-String -Path $wp.FullName -Pattern 'FrameResponsivenessClientProcessingTime=([0-9.]+)' | Select-Object -Last 1
  if ($c) { $ws['client_ms'] = [double]$c.Matches[0].Groups[1].Value }
  $s = Select-String -Path $wp.FullName -Pattern 'FrameResponsivenessCaptureStalenessTime=([0-9.]+)' | Select-Object -Last 1
  if ($s) { $ws['staleness_ms'] = [double]$s.Matches[0].Groups[1].Value }
  $f = Select-String -Path $wp.FullName -Pattern 'StreamingFallbackCount=([0-9]+)' | Select-Object -Last 1
  if ($f) { $ws['fallbacks'] = [int]$f.Matches[0].Groups[1].Value }
}
$h_rend = $null
$hl = Get-ChildItem "$env:LOCALAPPDATA\Omnissa\Omnissa Horizon Client\Logs\horizon-protocol-*.log" -ErrorAction SilentlyContinue |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($hl) {
  $r = Select-String -Path $hl.FullName -Pattern 'VNCDECODE \d+ video rend ([0-9.]+)ms' | Select-Object -Last 1
  if ($r) { $h_rend = [double]$r.Matches[0].Groups[1].Value }
}
@{gpu_prefs=$prefs; adapters=$adapters; workspaces=$ws; horizon_rend_ms=$h_rend} | ConvertTo-Json -Compress
"""
    enc = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    raw_win = out("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", win_host,
                  f"powershell -NoProfile -EncodedCommand {enc}")
    if not raw_win:
        yield ("note", f"Could not reach {win_host} to check Windows VDI app metrics.")
    else:
        line = next((ln for ln in reversed(raw_win.splitlines()) if ln.strip().startswith("{")), "")
        if line:
            wdata = json.loads(line)
            yield from windows_app_findings(
                wdata.get("gpu_prefs") or {},
                wdata.get("adapters") or [],
                wdata.get("workspaces") or {},
                wdata.get("horizon_rend_ms"),
            )


def report(still=False, fleet_windows=False, timing=False):
    found = []
    checks = [check_tools, check_encoder, check_usb, check_wifi, check_desktop, check_capture_privacy, check_sessions]
    if still:
        checks.append(check_still)
    if fleet_windows:
        checks.append(check_fleet_windows)
    if timing:
        checks.append(check_timing)
    for check in checks:
        try:
            found += check()
        except (OSError, ValueError, KeyError) as exc:
            # The other checks still have something to say.
            found.append(("note", f"{check.__name__.removeprefix('check_')} could not be checked: {exc}"))
    return sorted(found, key=lambda finding: ORDER.index(finding[0]))


def show(found):
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk
    window = Gtk.Window(title="Screenferry setup")
    window.set_default_size(820, 420)
    label = Gtk.Label(xalign=0, yalign=0, selectable=True, margin=18)
    label.set_markup("\n\n".join(
        f"<b>{level.capitalize()}</b>\n{GLib.markup_escape_text(detail)}" for level, detail in found))
    label.set_line_wrap(True)
    scroll = Gtk.ScrolledWindow()
    scroll.add(label)
    window.add(scroll)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    label.select_region(0, 0)  # a selectable label opens with everything selected
    Gtk.main()


if __name__ == "__main__":
    options = set(sys.argv[1:])
    if options - {"--still", "--window", "--fleet-windows", "--timing"}:
        sys.exit(__doc__)
    if "--still" in options:
        print("Counting frames for five seconds. Leave the desktop alone.", flush=True)
    found = report("--still" in options, "--fleet-windows" in options, "--timing" in options)
    text = "\n".join(f"{level:<9}{detail}" for level, detail in found)
    if "--window" in options:
        show(found)
    else:
        print(text)
    sys.exit(any(level == "problem" for level, _ in found))
