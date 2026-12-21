"""Choose existing windows and application launchers for a tablet display."""

import subprocess
import threading
from collections import Counter

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango


def _row(token, title, detail, icon):
    row = Gtk.ListBoxRow(activatable=False, can_focus=False)
    row.token = token
    row.group = "Move open windows" if token.startswith("window:") else "Launch apps"
    row.search_text = f"{title} {detail}".casefold()
    check = Gtk.CheckButton(margin_start=8, margin_end=8)
    check.get_accessible().set_name(f"{row.group}: {title}, {detail}")
    check.set_tooltip_text(f"{title}\n{detail}")
    row.add(check)
    line = Gtk.Box(spacing=10, margin=5)
    check.add(line)
    if icon and Gtk.IconTheme.get_default().lookup_by_gicon(icon, 32, 0):
        image = Gtk.Image.new_from_gicon(icon, Gtk.IconSize.DND)
    else:
        image = Gtk.Image.new_from_icon_name("application-x-executable", Gtk.IconSize.DND)
    line.pack_start(image, False, False, 0)
    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    line.pack_start(text, True, True, 0)
    text.add(Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END))
    if detail:
        subtitle = Gtk.Label(label=detail, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        subtitle.get_style_context().add_class("dim-label")
        text.add(subtitle)
    return row


def _header(row, previous):
    if previous and previous.group == row.group:
        row.set_header(None)
    elif not row.get_header():
        label = Gtk.Label(xalign=0, margin_start=12, margin_top=10, margin_bottom=4)
        label.set_markup(f"<b>{row.group}</b>")
        row.set_header(label)
        label.show()


def pick_apps(parent, tablet):
    """Return tokens in selection order, or an empty list on cancellation."""
    dialog = Gtk.Dialog(title="Send apps", transient_for=parent, modal=True, destroy_with_parent=True)
    dialog.set_default_size(520, 580)
    dialog.add_button("_Cancel", Gtk.ResponseType.CANCEL)
    send = dialog.add_button("_Send apps", Gtk.ResponseType.OK)
    send.get_style_context().add_class("suggested-action")
    send.set_sensitive(False)
    area = dialog.get_content_area()
    area.set_border_width(16)
    area.set_spacing(10)
    heading = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
    heading.set_markup(f"<big><b>Send apps to {GLib.markup_escape_text(tablet)}</b></big>")
    area.add(heading)
    area.add(Gtk.Label(label="One window fills the tablet. Select several to tile them.", xalign=0, wrap=True))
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
    footer = Gtk.Box(spacing=8)
    area.add(footer)
    summary = Gtk.Label(label="0 selected", xalign=0)
    footer.pack_start(summary, True, True, 0)
    clear = Gtk.Button(label="Clear selection", sensitive=False)
    footer.add(clear)
    area.add(Gtk.Label(
        label="This is a dedicated display, not a privacy filter. The tablet shows everything that appears there.",
        xalign=0, wrap=True, max_width_chars=55,
    ))

    selected = {}
    terms = []
    closed = False

    def update():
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

    def filter_rows(entry):
        nonlocal terms
        terms = entry.get_text().casefold().split()
        rows.invalidate_filter()
        scroll.get_vadjustment().set_value(0)
        update()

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
        # Keep the provider's focus order for windows and alphabetical order for apps.
        counts = Counter((token.split(":", 1)[0], title, detail) for token, title, detail, _ in entries)
        seen = Counter()
        for token, title, detail, icon in entries:
            kind, key = token.split(":", 1)
            identity = kind, title, detail
            if counts[identity] > 1:
                seen[identity] += 1
                name = f"Window {seen[identity]}" if kind == "window" else key.removesuffix(".desktop")
                detail = f"{name} · {detail}" if detail else name
            row = _row(token, title, detail, icon)
            row.get_child().connect("toggled", toggle, row)
            rows.add(row)
        rows.set_header_func(_header)
        rows.set_filter_func(lambda row: all(term in row.search_text for term in terms))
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
    search.connect("changed", filter_rows)
    search.connect("activate", toggle_first)
    dialog.show_all()
    search.grab_focus()
    threading.Thread(target=load, daemon=True).start()
    try:
        return list(selected) if dialog.run() == Gtk.ResponseType.OK else []
    finally:
        closed = True
        dialog.destroy()
