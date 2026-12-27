"""Address-free pairing and computer discovery for Screenferry."""

import ipaddress
import json
import os
import signal
import socket
import subprocess as sp
import threading
import time
from pathlib import Path

from broker import runtime
from devices import SCALES, display_devices, digest, tablet

ROOT = Path(__file__).resolve().parents[1]
PORT = os.environ.get("ANDROID_ADB_SERVER_PORT", "5049")
ADB = [os.environ.get("ADB", "/usr/bin/adb"), "-P", PORT]
# DNS-SD instance names distinguish computers with the same hostname.
HOST = (
    socket.gethostname().split(".")[0][:48]
    + "-"
    + digest(Path("/etc/machine-id").read_text().strip())[:4]
)
SERVICE = "_screenferry._tcp"
KNOWN = (
    Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    / "daylight-display"
    / "wifi"
)
ABSTRACT = "localabstract:screenferry.discovery"


def browse(kind):
    result = sp.run(
        ["avahi-browse", "-prt", kind],
        check=False,
        text=True,
        capture_output=True,
        timeout=6,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.strip() or "Start avahi-daemon to discover Wi-Fi tablets."
        )
    found = {}
    for line in result.stdout.splitlines():
        fields = line.split(";")
        if len(fields) < 9 or fields[0] != "=":
            continue
        _, iface, _, name, _, _, _, address, port = fields[:9]
        ip = ipaddress.ip_address(address)
        if ip.version == 6:
            scope = "%" + iface if ip.is_link_local else ""
            endpoint = f"[{ip}{scope}]:{port}"
        else:
            endpoint = f"{ip}:{port}"
        if name not in found or ip.version == 4:
            found[name] = endpoint
    return found


def trusted_file(name):
    return KNOWN / digest(name)


def known_label(name):
    try:
        return trusted_file(name).read_text().strip() or name
    except OSError:
        return name


def remember(name, model=None):
    KNOWN.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = trusted_file(name)
    if model:
        label = "DC-1" if model == "DC_1" else model.replace("_", " ")
        if known_label(name) != label:
            path.write_text(label)
    elif not path.exists():
        path.touch(mode=0o600)


def setting(name, key):
    try:
        return (KNOWN.parent / name / key).read_text().strip()
    except OSError:
        return ""


def save_setting(name, key, value):
    path = KNOWN.parent / name / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(value))


def resolution(key):
    value = setting("resolution", key)
    return int(value) if value in ("50", "75", "100") else 100


def save_resolution(key, pct):
    save_setting("resolution", key, pct)


def only_screen(key):
    return setting("only", key) == "1"


def trusted_display(key, enabled=None):
    if enabled is not None:
        save_setting("aquamarine", key, int(enabled))
    return setting("aquamarine", key) == "1"


def headset_defaults(key):
    # A headset shows a window, not a dense panel, and stands in for the computer's own screen.
    for name, value in (("scale", "native"), ("only", "1")):
        if not setting(name, key):
            save_setting(name, key, value)


def display_status(key):
    try:
        info = json.loads((runtime() / (key + ".json")).read_text())
        if info.get("phase") == "error" or Path(f"/proc/{info['pid']}").exists():
            return info
    except (ValueError, OSError, KeyError):
        pass
    return {}


def session_status(key):
    info = display_status(key)
    return {} if info.get("phase") == "error" else info


def start_command(unit, serial, encoder="hardware", mirror=None, fps=60, *, backend=None, apps=None,
                  pick_apps=False):
    key = unit.removeprefix("daylight-tablet-").removesuffix(".service")
    restore = str(ROOT / "host/only.py").replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    cmd = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--unit=" + unit,
        "--expand-environment=no",
        "--setenv=WAYLAND_DISPLAY",
        "--setenv=HYPRLAND_INSTANCE_SIGNATURE",
        # However the sender ends, the displays it turned off come back.
        f'--property=ExecStopPost=/usr/bin/python3 "{restore}" leave {key}',
        str(ROOT / "screenferry"),
        "--adb-port",
        PORT,
        "--serial",
        serial,
        "--encoder",
        encoder,
    ]
    cmd += ["--resolution-percent", str(resolution(key)), "--fps", str(fps)]
    if setting("scale", key) in SCALES:
        cmd += ["--scale", setting("scale", key)]
    if pick_apps:
        if apps is not None or mirror is not None or backend == "aquamarine":
            raise ValueError("Choosing apps needs a dedicated tablet display.")
        cmd.append("--pick-apps")
    elif apps is not None:
        if not apps or mirror or backend == "aquamarine":
            raise ValueError("Send apps needs a selection and its own tablet display.")
        # Neither a saved private-display choice nor an only-screen preference
        # applies when moving selected apps off the laptop.
        for token in apps:
            cmd += ["--send-app", token]
    elif mirror:
        cmd += ["--mirror", mirror]
    else:
        if backend is None:
            backend = "aquamarine" if trusted_display(key) else "screencopy"
        if serial.startswith("ipad:") and backend == "aquamarine":
            cmd.append("--aquamarine")
        if only_screen(key):
            cmd.append("--only-screen")
    return cmd


def advertise_to_tablet(serial, model, key, transport, stop, tray):
    args = [*ADB, "-s", serial, "forward"]
    while not stop.is_set():
        port = None
        try:
            port = sp.check_output(
                [*args, "tcp:0", ABSTRACT], text=True, timeout=4
            ).strip()
            with socket.create_connection(("127.0.0.1", int(port)), timeout=3) as conn:
                conn.settimeout(25)
                conn.sendall(f"SF1\t{HOST}\t{transport}\n".encode())
                with conn.makefile("rb") as reader:
                    while not stop.is_set():
                        action = reader.readline(64)
                        if action == b"PING\n":
                            state = session_status(key)
                            active = (
                                state.get("serial") == serial
                                and state.get("phase") != "connecting"
                            )
                            # Old receivers only test for ACTIVE. Advertise the
                            # new mode here so their SF1 greeting stays valid.
                            conn.sendall(b"ACTIVE\n" if active else b"OK APPS\n")
                        elif action in (b"START\n", b"APPS\n", b"STOP\n"):
                            disconnect = action == b"STOP\n"
                            pick_apps = action == b"APPS\n"
                            unit = "daylight-tablet-" + key
                            current = session_status(key)
                            if disconnect and current.get("serial") != serial:
                                conn.sendall(b"FAILED\n")
                            elif not disconnect and current:
                                conn.sendall(b"ACTIVE\n")
                            elif not tray.ask(model, transport, disconnect, conn, scope="apps" if pick_apps else None):
                                conn.sendall(b"DECLINED\n")
                            elif disconnect:
                                if session_status(key) != current:
                                    conn.sendall(b"FAILED\n")
                                    continue
                                result = sp.run(
                                    ["systemctl", "--user", "stop", unit], check=False
                                )
                                conn.sendall(
                                    b"STOPPED\n"
                                    if result.returncode == 0
                                    else b"FAILED\n"
                                )
                            else:
                                result = sp.run(
                                    start_command(unit, serial, pick_apps=pick_apps), check=False
                                )
                                conn.sendall(
                                    b"STARTING\n"
                                    if result.returncode == 0
                                    else b"FAILED\n"
                                )
                        else:
                            break
        except (OSError, ValueError, KeyError, sp.SubprocessError):
            pass
        finally:
            if port and port.isdigit():
                sp.run(
                    [*args, "--remove", "tcp:" + port],
                    check=False,
                    capture_output=True,
                    timeout=4,
                )
        stop.wait(3)


def invites(server):
    last = 0
    while True:
        conn, _ = server.accept()
        with conn:
            conn.settimeout(1)
            try:
                if conn.makefile("rb").readline(32) != b"SF1 PAIR\n":
                    continue
                if time.monotonic() - last > 20:
                    last = time.monotonic()
                    sp.run(
                        [
                            "notify-send",
                            "Screenferry pairing request",
                            "Open Screenferry and choose Find Wi-Fi tablet to pair.",
                        ],
                        check=False,
                        timeout=3,
                    )
                conn.sendall(b"OPEN PAIRING\n")
            except (OSError, sp.SubprocessError):
                continue


def serve(tray, quitting):
    from gi.repository import GLib

    import ipad_wifi
    from ipad import vision as ipad_vision
    ipad_wifi.launch(HOST, tray, quitting, start_command)
    identities = {}
    workers = {}
    attempted = {}
    with socket.socket(socket.AF_INET6) as server:
        server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        server.bind(("", 0))
        server.listen(8)
        threading.Thread(target=invites, args=(server,), daemon=True).start()
        publisher = None
        try:
            while not quitting.is_set():
                if publisher is None or publisher.poll() is not None:
                    try:
                        publisher = sp.Popen(
                            [
                                "avahi-publish-service",
                                HOST,
                                SERVICE,
                                str(server.getsockname()[1]),
                            ],
                            stderr=sp.DEVNULL,
                        )
                    except FileNotFoundError:
                        pass
                try:
                    rows = display_devices(ADB)
                    for serial in workers.keys() - rows.keys():
                        workers.pop(serial)[0].set()
                    identities = {s: val for s, val in identities.items() if s in rows}
                    tablets = {}
                    for serial, (model, transport) in rows.items():
                        if serial not in identities:
                            identities[serial] = tablet(ADB, serial, model)[0]
                            if serial.startswith("ipad:") and ipad_vision(serial):
                                headset_defaults(identities[serial])
                        key = identities[serial]
                        label = "DC-1" if model == "DC_1" else model.replace("_", " ")
                        if key not in tablets:
                            tablets[key] = (
                                label,
                                {},
                                display_status(key),
                                resolution(key),
                            )
                        tablets[key][1][serial] = transport
                        if serial.startswith("ipad:"):
                            continue
                        if serial not in workers or not workers[serial][1].is_alive():
                            stop = threading.Event()
                            thread = threading.Thread(
                                target=advertise_to_tablet,
                                args=(serial, label, key, transport, stop, tray),
                                daemon=True,
                            )
                            workers[serial] = stop, thread
                            thread.start()
                    GLib.idle_add(tray.update, tablets)
                    for name, addr in browse("_adb-tls-connect._tcp").items():
                        serial = next(
                            (s for s in rows if s == addr or s.startswith(name + ".")),
                            None,
                        )
                        if serial:
                            remember(name, rows[serial][0])
                        elif trusted_file(
                            name
                        ).exists() and time.monotonic() >= attempted.get(addr, 0):
                            attempted[addr] = time.monotonic() + 30
                            sp.run(
                                [*ADB, "connect", addr],
                                check=False,
                                capture_output=True,
                                timeout=4,
                            )
                except (OSError, ValueError, RuntimeError, sp.SubprocessError) as exc:
                    print(exc, flush=True)
                quitting.wait(3)
        finally:
            for stop, _ in workers.values():
                stop.set()
            for _, thread in workers.values():
                thread.join(6)
            if publisher:
                publisher.terminate()


if __name__ == "__main__":
    import kvm_tether
    from tray import GLib, Gtk, Tray

    quitting = threading.Event()

    def change(key, serial, connect):
        def work():
            try:
                unit = "daylight-tablet-" + key
                if connect:
                    if not serial.startswith("ipad:"):
                        pkg = sp.check_output(
                            [
                                *ADB,
                                "-s",
                                serial,
                                "shell",
                                "pm",
                                "path",
                                "dev.daylight.display",
                            ],
                            text=True,
                        )
                        if not pkg.startswith("package:"):
                            sp.run(
                                [
                                    *ADB,
                                    "-s",
                                    serial,
                                    "install",
                                    "-r",
                                    str(ROOT / "build/daylight-display.apk"),
                                ],
                                check=True,
                            )
                    sp.run(start_command(unit, serial), check=True)
                elif session_status(key).get("serial") == serial:
                    sp.run(["systemctl", "--user", "stop", unit], check=True)
            except (OSError, sp.SubprocessError) as exc:
                GLib.idle_add(tray.launch_failed, key, str(exc))
                sp.run(
                    ["notify-send", "Screenferry session failed", str(exc)], check=False
                )

        threading.Thread(target=work, daemon=True).start()

    def resize(key, percent):
        from reconfigure import capture_settings, switch
        original = session_status(key)
        if not original:
            save_resolution(key, percent)
            return
        def work():
            error = ""
            try:
                source, fps, _ = capture_settings(original)
                switch(key, original, source, fps, percent)
            except (KeyError, OSError, RuntimeError, sp.SubprocessError) as exc:
                error = str(exc)
            GLib.idle_add(tray.resize_finished, key, resolution(key), error)
        tray.resizing.add(key)
        tray.render()
        threading.Thread(target=work, daemon=True).start()

    def only(key, enabled):
        save_setting("only", key, "1" if enabled else "0")
        status = session_status(key)
        if status.get("mode") == "extend" and status.get("phase") == "displaying":
            action = ["enter", key, status["output"]] if enabled else ["leave", key]
            sp.Popen(["/usr/bin/python3", str(ROOT / "host/only.py"), *action])

    tray = Tray(change, resize, display_status, only_screen, only, trusted_display)
    worker = threading.Thread(target=serve, args=(tray, quitting), daemon=True)
    worker.start()
    observer = threading.Thread(target=kvm_tether.observe, args=(quitting,), daemon=True)
    observer.start()

    def shutdown(*_):
        quitting.set()
        Gtk.main_quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, shutdown)
    try:
        Gtk.main()
    finally:
        quitting.set()
        worker.join(8)
        observer.join(6)
