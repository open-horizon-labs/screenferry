"""Choose existing windows and application launchers for a tablet display."""

import base64
import subprocess
import threading
from collections import Counter

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib, Gtk, Pango


def _row(group, title, detail, image):
    row = Gtk.ListBoxRow(activatable=False, can_focus=False)
    row.group = group
    row.search_text = f"{title} {detail}".casefold()
    row.set_tooltip_text(f"{title}\n{detail}")
    line = Gtk.Box(spacing=10, margin=5)
    if image is None:
        image = Gtk.Image.new_from_icon_name("application-x-executable", Gtk.IconSize.DND)
    line.pack_start(image, False, False, 0)
    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    line.pack_start(text, True, True, 0)
    text.add(Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END))
    if detail:
        subtitle = Gtk.Label(label=detail, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        subtitle.get_style_context().add_class("dim-label")
        text.add(subtitle)
    return row, line


def _choice(token, title, detail, icon):
    image = None
    if icon and Gtk.IconTheme.get_default().lookup_by_gicon(icon, 32, 0):
        image = Gtk.Image.new_from_gicon(icon, Gtk.IconSize.DND)
    group = "Move open windows" if token.startswith("window:") else "Launch apps"
    row, line = _row(group, title, detail, image)
    row.token = token
    check = Gtk.CheckButton(margin_start=8, margin_end=8)
    check.get_accessible().set_name(f"{group}: {title}, {detail}")
    check.add(line)
    row.add(check)
    return row


def _header(row, previous):
    if previous and previous.group == row.group:
        row.set_header(None)
    elif not row.get_header():
        label = Gtk.Label(xalign=0, margin_start=12, margin_top=10, margin_bottom=4)
        label.set_markup(f"<b>{row.group}</b>")
        row.set_header(label)
        label.show()


def _dialog(parent, title, heading_text):
    dialog = Gtk.Dialog(title=title, transient_for=parent, modal=True, destroy_with_parent=True)
    dialog.set_default_size(520, 580)
    area = dialog.get_content_area()
    area.set_border_width(16)
    area.set_spacing(10)
    heading = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
    heading.set_markup(f"<big><b>{GLib.markup_escape_text(heading_text)}</b></big>")
    area.add(heading)
    return dialog, area


def _catalog(area):
    search = Gtk.SearchEntry(placeholder_text="Search apps and window titles")
    area.add(search)
    scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN, min_content_height=150)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    area.pack_start(scroll, True, True, 0)
    rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    scroll.add(rows)
    empty = Gtk.Label(
        label="Finding windows and apps…", margin=18, wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=44, visible=True,
    )
    rows.set_placeholder(empty)
    terms = []

    def filter_rows(entry):
        nonlocal terms
        terms = entry.get_text().casefold().split()
        rows.invalidate_filter()
        scroll.get_vadjustment().set_value(0)

    rows.set_header_func(_header)
    rows.set_filter_func(lambda row: all(term in row.search_text for term in terms))
    search.connect("changed", filter_rows)
    return search, rows, empty


def _distinct(entries, kind=None):
    """Disambiguate identical labels without changing the provider's IDs or order."""
    counts = Counter((kind or token.partition(":")[0], title, detail) for token, title, detail, _ in entries)
    seen = Counter()
    for token, title, detail, icon in entries:
        identity = kind or token.partition(":")[0], title, detail
        if counts[identity] > 1:
            seen[identity] += 1
            name = (f"Window {seen[identity]}" if identity[0] == "window"
                    else token.removeprefix("app:").removesuffix(".desktop"))
            detail = f"{name} · {detail}" if detail else name
        yield token, title, detail, icon


def pick_apps(parent, tablet):
    """Return tokens in selection order, or an empty list on cancellation."""
    dialog, area = _dialog(parent, "Send apps", f"Send apps to {tablet}")
    dialog.add_button("_Cancel", Gtk.ResponseType.CANCEL)
    send = dialog.add_button("_Send apps", Gtk.ResponseType.OK)
    send.get_style_context().add_class("suggested-action")
    send.set_sensitive(False)
    area.add(Gtk.Label(label="One window fills the tablet. Select several to tile them.", xalign=0, wrap=True))
    search, rows, empty = _catalog(area)
    footer = Gtk.Box(spacing=8)
    area.add(footer)
    summary = Gtk.Label(label="0 selected", xalign=0)
    footer.pack_start(summary, True, True, 0)
    clear = Gtk.Button(label="Clear selection", sensitive=False)
    footer.add(clear)
    area.add(Gtk.Label(
        label="The tablet shows everything on this display. With live app controls it can also list window titles, move windows and launch apps.",
        xalign=0, wrap=True, max_width_chars=55,
    ))

    selected = {}
    closed = False

    def update(*_):
        hidden = sum(not row.get_child_visible() for row in selected.values())
        count = f"{len(selected)} selected"
        if hidden:
            count += f" · {hidden} hidden by search"
        summary.set_text(count)
        send.set_sensitive(bool(selected))
        clear.set_sensitive(bool(selected))

    def toggle(check, row):
        if check.get_active():
            selected[row.token] = row
        else:
            del selected[row.token]
        update()

    def clear_selection(*_):
        for row in list(selected.values()):
            row.get_child().set_active(False)

    def toggle_first(*_):
        for row in rows.get_children():
            if row.get_child_visible():
                check = row.get_child()
                check.set_active(not check.get_active())
                break

    def populate(entries, error=None):
        if closed:
            return False
        if not entries:
            empty.set_text(error or "No windows or apps available. Open a window and try again.")
            search.set_sensitive(False)
            return False
        for entry in _distinct(entries):
            row = _choice(*entry)
            row.get_child().connect("toggled", toggle, row)
            rows.add(row)
        empty.set_text("No matches. Try another app name or window title.")
        rows.show_all()
        return False

    def load():
        try:
            from tablet_apps import choices

            entries = choices()
        except (ImportError, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, GLib.Error) as e:
            GLib.idle_add(populate, [], f"Could not list windows and apps.\n{e}")
        else:
            GLib.idle_add(populate, entries)

    clear.connect("clicked", clear_selection)
    search.connect("changed", update)
    search.connect("activate", toggle_first)
    dialog.show_all()
    search.grab_focus()
    threading.Thread(target=load, daemon=True).start()
    try:
        return list(selected) if dialog.run() == Gtk.ResponseType.OK else []
    finally:
        closed = True
        dialog.destroy()


def _png(icon):
    if not icon:
        return None
    try:
        data = base64.b64decode(icon, validate=True)
        loader = GdkPixbuf.PixbufLoader.new_with_type("png")
        loader.set_size(32, 32)
        try:
            loader.write(data)
        finally:
            loader.close()
        return loader.get_pixbuf()
    except (ValueError, GLib.Error):
        return None


# Closing the dialog doesn't cancel an action already sent to the output owner.
_request_lock = threading.Lock()


def manage_apps(parent, tablet, output, is_current):
    """Edit this Send apps session only, even if the tablet reconnects."""
    from tablet_control import request

    dialog, area = _dialog(parent, "Manage apps", f"Manage apps on {tablet}")
    dialog.add_button("_Close", Gtk.ResponseType.CLOSE)
    _, rows, empty = _catalog(area)
    footer = Gtk.Box(spacing=8)
    area.add(footer)
    status = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=42)
    footer.pack_start(status, True, True, 0)
    refresh = Gtk.Button(label="Refresh", valign=Gtk.Align.CENTER)
    footer.add(refresh)
    closed = False
    sections = (
        ("here", "On the tablet", "put", "Put away"),
        ("windows", "Open windows", "bring", "Bring"),
        ("apps", "New windows", "launch", "Launch"),
    )

    def populate(reply):
        if closed:
            return False
        for row in rows.get_children():
            row.destroy()
        error = reply.get("error")
        rows.set_sensitive(True)
        refresh.set_sensitive(True)
        refresh.set_label("Try again" if error else "Refresh")
        if "here" not in reply:
            empty.set_text(error)
            status.set_text("")
            return False

        count = len(reply["here"])
        status.set_text(error or ("1 window on the tablet" if count == 1 else f"{count} windows on the tablet"))
        for key, group, op, label in sections:
            for token, title, detail, icon in _distinct(reply[key], "app" if key == "apps" else "window"):
                row, line = _row(group, title, detail, Gtk.Image.new_from_pixbuf(icon) if icon else None)
                button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
                button.get_accessible().set_name(f"{label}: {title}, {detail}")
                button.connect("clicked", submit, op, token)
                line.pack_end(button, False, False, 0)
                row.add(line)
                rows.add(row)
        empty.set_text("No matches. Try another app name or window title." if rows.get_row_at_index(0)
                       else "No windows or apps available. Open a window and refresh.")
        rows.show_all()
        return False

    def submit(_, op="list", token=None):
        if closed or not refresh.get_sensitive():
            return
        command = {"op": op}
        if token is not None:
            command["id"] = token
        refresh.set_sensitive(False)
        rows.set_sensitive(False)
        status.set_text({"list": "Refreshing…", "put": "Putting window away…",
                         "bring": "Bringing window…", "launch": "Launching app…"}[op])

        def run():
            try:
                with _request_lock:
                    if closed:
                        return
                    response = request(output, command) if is_current() else None
                if closed:
                    return
                if response is None or not is_current():
                    raise RuntimeError("The tablet session changed. Close this dialog and select the tablet again.")
                reply = {"error": response.get("error")}
                if "here" in response:
                    for key, *_ in sections:
                        reply[key] = [(r["id"], r["name"], r["detail"], _png(r.get("icon"))) for r in response[key]]
            except (OSError, RuntimeError) as exc:
                reply = {"error": str(exc)}
            GLib.idle_add(populate, reply)

        threading.Thread(target=run, daemon=True).start()

    refresh.connect("clicked", submit)
    dialog.show_all()
    submit(refresh)
    try:
        dialog.run()
    finally:
        closed = True
        dialog.destroy()
