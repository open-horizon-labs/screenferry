"""Screenferry status notifier menu for Omarchy."""

import select
import subprocess as sp
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as Indicator
from gi.repository import GLib, Gtk

from devices import is_app_output
from doctor import session_notes
from fleet_media_window import ROLES as MEDIA_ROLES, read_live_status as read_media_status
import ipad_wifi


def mediaferry_menu_lines(live_media):
    prefix = "Live" if live_media["phase"] == "live" else "Connecting"
    dest = f" · {live_media['workspace']}" if live_media.get("workspace") else ""
    lines = [f"Mediaferry · {prefix}{dest}"]
    devices = live_media.get("devices") or {}
    for role in ("camera", "mic", "speaker"):
        if role not in live_media["roles"]:
            continue
        label = MEDIA_ROLES[role].replace("_", "")
        device = devices.get(role) or "Active"
        lines.append(f"  {label}: {device}")
    return lines


class Request:
    def __init__(self, model, route, disconnect, scope):
        self.model = model
        self.route = route
        self.action = "disconnect" if disconnect else "connect"
        self.allow = "Stop sharing" if disconnect else "Share workspace and touch"
        self.details = None
        if scope == "apps":
            self.action = "choose Linux apps"
            self.allow = "Allow app access"
            self.details = (
                "This tablet can list installed apps and open window titles, launch apps, "
                "move windows to the tablet and control them by touch."
            )
        elif scope == "mirror":
            self.action = "mirror a display"
            self.allow = "Allow mirroring"
            self.details = (
                "This iPad can list your physical displays, choose any one of them "
                "and see and control its contents by touch."
            )
        elif scope == "extend":
            self.action = "extend the desktop"
        self.done = threading.Event()
        self.accepted = False
        self.remember = False
        self.window = None
        self.expires = time.monotonic() + 55


class Tray:
    def __init__(self, change_session, set_resolution, read_status, read_only, set_only, trusted_display):
        self.trusted_display = trusted_display
        self.change_session = change_session
        self.set_resolution = set_resolution
        self.read_status = read_status
        self.read_only = read_only
        self.set_only = set_only
        self.resizing = set()
        self.launching = {}
        self.tablets = {}
        self.live_media = None
        GLib.timeout_add(250, self.refresh_status)
        self.requests = []
        self.dimensions = {}
        self.item = Indicator.Indicator.new_with_path(
            "screenferry",
            "screenferry",
            Indicator.IndicatorCategory.APPLICATION_STATUS,
            str(Path(__file__).resolve().parents[1] / "assets"),
        )
        self.item.set_title("Screenferry")
        self.item.set_status(Indicator.IndicatorStatus.ACTIVE)
        self.render()

    def update(self, tablets):
        for key, (_, _, status, _) in tablets.items():
            if "native_width" in status:
                self.dimensions[key] = (status["native_width"], status["native_height"])
        changed = False
        for key, (previous, started, error, serial) in list(self.launching.items()):
            if key not in tablets or tablets[key][2] != previous:
                self.launching.pop(key)
                changed = True
            elif not error and time.monotonic() - started > 30:
                self.launching[key] = (
                    previous,
                    started,
                    "Sender did not start.",
                    serial,
                )
                changed = True
        live_media = read_media_status()
        if changed or tablets != self.tablets or live_media != self.live_media:
            self.tablets = tablets
            self.live_media = live_media
            self.render()
        return False

    def refresh_status(self):
        self.update(
            {
                key: (name, routes, self.read_status(key), preference)
                for key, (name, routes, _, preference) in self.tablets.items()
            }
        )
        return True

    def connect(self, key, serial):
        self.launching[key] = (self.read_status(key), time.monotonic(), "", serial)
        self.render()
        self.change_session(key, serial, True)

    def resize_finished(self, key, percent, error):
        self.resizing.discard(key)
        if key in self.tablets:
            name, routes, status, _ = self.tablets[key]
            self.tablets[key] = name, routes, self.read_status(key), percent
        if error:
            sp.Popen(["notify-send", "Screenferry resolution change", error])
        self.render()
        return False

    def launch_failed(self, key, message):
        self.launching[key] = (self.read_status(key), time.monotonic(), message, None)
        self.render()
        return False

    def ask(self, model, route, disconnect, connection, *, remember=None, private=False, scope=None):
        req = Request(model, route, disconnect, scope)

        def add():
            self.requests.append(req)
            self.render()
            self.prompt(req, remember is not None and not disconnect, private)
            return False

        GLib.idle_add(add)
        while time.monotonic() < req.expires and not req.done.wait(0.2):
            if select.select([connection], [], [], 0)[0]:
                break
        GLib.idle_add(self.decide, req, False)
        if not req.accepted or select.select([connection], [], [], 0)[0]:
            return False
        if req.remember:
            try:
                remember()
            except OSError:
                sp.Popen(["notify-send", "Screenferry", "Couldn’t save approval. You’ll be asked next time."])
            else:
                GLib.idle_add(self.render)
        return True

    def prompt(self, req, can_remember, private):
        disconnect = req.action == "disconnect"
        req.window = Gtk.MessageDialog(
            message_type=Gtk.MessageType.QUESTION,
            text=f"{req.model} wants to {req.action} over {req.route}",
        )
        req.window.set_title("Screenferry")
        always = None
        if req.details:
            req.window.format_secondary_text(req.details)
        if can_remember:
            if private and not req.details:
                req.window.format_secondary_text(
                    "This device can see private windows, including password prompts, and launch apps."
                )
            always = Gtk.CheckButton(label=f"Always allow this device to {req.action}")
            req.window.get_message_area().pack_start(always, False, False, 0)
        req.window.add_button(
            "Keep sharing" if disconnect else "Decline", Gtk.ResponseType.REJECT
        )
        req.window.add_button(req.allow, Gtk.ResponseType.ACCEPT)
        # The window can appear mid-typing; a stray Enter must not approve.
        req.window.set_default_response(Gtk.ResponseType.REJECT)
        req.window.set_keep_above(True)
        req.window.connect(
            "response",
            lambda _, response: self.decide(req, response == Gtk.ResponseType.ACCEPT,
                                            always is not None and always.get_active()),
        )
        req.window.show_all()

    def decide(self, req, approved, remember=False):
        if req.window:
            req.window.destroy()
            req.window = None
        if req in self.requests:
            self.requests.remove(req)
            req.accepted = approved and time.monotonic() < req.expires
            req.remember = req.accepted and remember
            req.done.set()
            self.render()
        return False

    def revoke(self, key):
        try:
            ipad_wifi.forget_approvals(key)
        except OSError:
            sp.Popen(["notify-send", "Screenferry", "Couldn’t remove automatic approval. Try again."])
        self.render()

    def render(self):
        menu = Gtk.Menu()

        def entry(parent, label, callback=None, submenu=None):
            item = Gtk.MenuItem(label=label)
            parent.append(item)
            if submenu is not None:
                item.set_submenu(submenu)
            elif callback:
                item.connect("activate", lambda *_: callback())
            else:
                item.set_sensitive(False)
            return item

        for req in self.requests:
            disconnect = req.action == "disconnect"
            entry(menu, f"{req.model} wants to {req.action} over {req.route}")
            if req.details:
                # Don't allow a new permission from the menu without showing its scope.
                entry(menu, "Review request…", lambda r=req: r.window and r.window.present())
            else:
                entry(menu, f"{req.allow} with {req.model}", lambda r=req: self.decide(r, True))
            entry(
                menu,
                "Keep sharing" if disconnect else "Decline request",
                lambda r=req: self.decide(r, False),
            )
            menu.append(Gtk.SeparatorMenuItem())
        approved = ipad_wifi.approved_devices()
        if not self.tablets:
            entry(menu, "Waiting for a tablet")
        names = [row[0] for row in self.tablets.values()]
        for key, (name, routes, status, preference) in self.tablets.items():
            if names.count(name) > 1:
                name += " · " + key[-6:]
            sub = Gtk.Menu()
            active = status.get("serial")
            size = (
                f"{status['width']} × {status['height']}" if "width" in status else ""
            )
            apps = is_app_output(status.get("output", ""))
            phase = status.get("phase", "unconfirmed" if active else "")
            error = status.get("error", "")
            if key in self.launching:
                error, active = self.launching[key][2:]
                phase = "error" if error else "connecting"
            if key in self.resizing:
                phase = "connecting"
            if phase == "connecting":
                size = "Connecting…"
            elif phase == "error":
                size = "Connection failed"
                active = None
            elif phase == "unconfirmed":
                size = "Display unconfirmed"
            summary = " · ".join(filter(None, [name, routes.get(active), size]))
            entry(menu, summary, submenu=sub)
            if error:
                entry(sub, error)
            for note in session_notes(status):
                entry(sub, note)
            if phase == "connecting":
                entry(sub, "Waiting for the tablet’s first frame")
            elif active:
                if apps:
                    entry(sub, "Sending apps")
                else:
                    entry(
                        sub,
                        "Mirror / extend, frame rate and diagnostics…",
                        lambda k=key: sp.Popen(
                            [str(Path(__file__).with_name("session-settings")), k]
                        ),
                    )
                entry(
                    sub,
                    "Disconnect",
                    lambda k=key, s=active: self.change_session(k, s, False),
                )
            else:
                for serial, route in routes.items():
                    entry(
                        sub,
                        "Connect over " + route,
                        lambda k=key, s=serial: self.connect(k, s),
                    )
            only = Gtk.CheckMenuItem(label="Turn off other displays while extending")
            only.set_active(self.read_only(key))
            only.set_sensitive(not apps or not active)
            only.connect("toggled", lambda item, k=key: self.set_only(k, item.get_active()))
            sub.append(only)
            if any(s.startswith("ipad:") for s in routes):
                private = Gtk.CheckMenuItem(label="Aquamarine extension · show private windows")
                private.set_active(self.trusted_display(key))
                private.set_sensitive(not active and phase != "connecting")
                private.connect("toggled", lambda item, k=key: self.trusted_display(k, item.get_active()))
                sub.append(private)
                if key in approved:
                    approved.remove(key)
                    entry(sub, "Ask before connecting again", lambda k=key: self.revoke(k))
            sizes = Gtk.Menu()
            entry(sub, "Resolution", submenu=sizes).set_sensitive(
                not (apps and active) and key not in self.resizing and phase != "connecting"
            )
            group = None
            for pct in (100, 75, 50):
                label = "Native" if pct == 100 else f"{pct}%"
                if key in self.dimensions:
                    w, h = (int(v * pct / 100) // 2 * 2 for v in self.dimensions[key])
                    label += f" · {w} × {h}"
                choice = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
                if group is None:
                    group = choice
                choice.set_active(pct == preference)
                sizes.append(choice)
            for choice, pct in zip(sizes.get_children(), (100, 75, 50)):
                choice.connect(
                    "activate",
                    lambda item, k=key, p=pct: (
                        self.set_resolution(k, p) if item.get_active() and k not in self.resizing else None
                    ),
                )
        if approved:
            offline = Gtk.Menu()
            entry(menu, "Ask before connecting again", submenu=offline)
            for key in sorted(approved):
                entry(offline, f"{ipad_wifi.label(key)} · {key[-6:]}", lambda k=key: self.revoke(k))
        if self.live_media:
            menu.append(Gtk.SeparatorMenuItem())
            for line in mediaferry_menu_lines(self.live_media):
                entry(menu, line)
            media_bin = str(Path(__file__).with_name("mediaferry.py"))
            entry(menu, "Show Mediaferry", lambda: sp.Popen(["/usr/bin/python3", media_bin, "--show"]))
            entry(menu, "Stop Mediaferry", lambda: sp.Popen(["/usr/bin/python3", media_bin, "--stop"]))
        menu.append(Gtk.SeparatorMenuItem())
        entry(
            menu,
            "Check setup…",
            lambda: sp.Popen([str(Path(__file__).with_name("doctor.py")), "--window"]),
        )
        entry(
            menu,
            "Open Screenferry…",
            lambda: sp.Popen([str(Path(__file__).with_name("control"))]),
        )
        menu.show_all()
        self.item.set_menu(menu)
        self.menu = menu
        self.item.set_status(
            Indicator.IndicatorStatus.ATTENTION
            if self.requests
            else Indicator.IndicatorStatus.ACTIVE
        )
        self.item.set_attention_icon_full("dialog-question", "Screenferry request")
