"""Send keys or surface-local pointer events to an existing fleet display while focused."""

import ssl
import struct
import threading
import time

import gi

gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, GLib, Gtk, Pango

from fleet_client import preview_error
from ipad_input import KEY_CODES


# GDK on Linux reports XKB keycodes. Prefer the first usage for aliases
# such as the two USB positions mapped to KEY_BACKSLASH.
USAGES = {}
for usage, code in KEY_CODES.items():
    USAGES.setdefault(code + 8, usage)

RECORD = struct.Struct('!BHHH')
POINTER = struct.Struct('!BHHh')
HEARTBEAT = RECORD.pack(255, 0, 0, 0)


def screen_label(screen):
    name = f'{screen.name} · ' if screen.name else ''
    head = f' · Head {screen.head}' if screen.head is not None else ''
    return f'{name}{screen.device}{head}'


class InputWindow(Gtk.Window):
    def __init__(self, client, *, pointing=False):
        self.pointing = pointing
        self.role = 'Pointer' if pointing else 'Keyboard'
        self.start_label = 'Start pointing' if pointing else 'Start sending keys'
        super().__init__(title=f'Screenferry {self.role}', border_width=18, default_width=440)
        self.client = client
        self.screens = []
        self.cancel = None
        self.sock = None
        self.held = set()
        self.sources = []

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.add(box)
        target = f'{client.target.capitalize()} · {client.workspace} on {client.host}'
        destination = Gtk.Label(label=target, xalign=0, wrap=True, width_chars=42, max_width_chars=48)
        destination.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.add(destination)

        self.choice = Gtk.ComboBoxText()
        self.choice.get_accessible().set_name('Destination screen')
        self.choice.get_cells()[0].set_property('ellipsize', Pango.EllipsizeMode.MIDDLE)
        self.choice.connect('changed', self.choose)
        self.refresh = Gtk.Button.new_with_mnemonic('_Refresh')
        self.refresh.connect('clicked', self.discover)
        row = Gtk.Box(spacing=8)
        row.pack_start(self.choice, True, True, 0)
        row.add(self.refresh)
        box.add(row)

        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
        self.status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.add(self.status)
        if pointing:
            self.scroll = [0., 0.]
            self.pad = Gtk.EventBox()
            self.pad.get_accessible().set_name('Pointer surface')
            self.pad.set_size_request(352, 198)
            self.pad.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_PRESS_MASK |
                                Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.SCROLL_MASK |
                                Gdk.EventMask.SMOOTH_SCROLL_MASK)
            for event in ('motion-notify', 'button-press', 'button-release', 'scroll'):
                self.pad.connect(event + '-event', self.point)
            frame = Gtk.Frame()
            frame.add(Gtk.Label(label='Move, click, drag or scroll here'))
            self.pad.add(frame)
            self.pad.set_sensitive(False)
            box.add(self.pad)
        self.action = Gtk.Button(label=self.start_label)
        self.action.get_style_context().add_class('suggested-action')
        self.action.connect('clicked', self.toggle)
        box.add(self.action)

        self.connect('key-press-event', self.key)
        self.connect('key-release-event', self.key)
        self.connect('focus-out-event', self.blur)
        self.connect('unmap', self.blur)
        self.discover()

    def discover(self, *_):
        self.refresh.set_sensitive(False)
        self.choice.set_sensitive(False)
        self.choice.remove_all()
        self.action.set_sensitive(False)
        self.status.set_text('Looking for connected screens…')

        def work():
            try:
                screens = self.client.screens('mouse') if self.pointing else self.client.screens()
            except (OSError, ValueError, EOFError) as exc:
                GLib.idle_add(self.discovered, [], preview_error(f'{self.role.lower()} destinations', exc))
                return
            GLib.idle_add(self.discovered, screens)

        threading.Thread(target=work, daemon=True).start()

    def discovered(self, screens, error=None):
        if not self.get_visible():
            return
        self.refresh.set_sensitive(True)
        self.screens = screens
        if not screens:
            self.status.set_text(error or 'No connected screens. Connect a display, then refresh.')
            return
        for screen in screens:
            self.choice.append_text(screen_label(screen))
        self.choice.set_sensitive(True)
        if len(screens) == 1:
            self.choice.set_active(0)
        else:
            self.status.set_text('Choose the screen you want to control.')

    def choose(self, *_):
        self.choice.set_tooltip_text(self.choice.get_active_text())
        selected = self.choice.get_active() >= 0
        self.action.set_sensitive(selected)
        if selected:
            self.status.set_text('Switching away from this window stops sharing.')

    def focused(self):
        return self.get_mapped() and self.has_toplevel_focus()

    def toggle(self, *_):
        if self.cancel:
            self.stop(f'{self.role} sharing stopped.')
            return
        index = self.choice.get_active()
        if index < 0 or not self.focused():
            return
        screen = self.screens[index]
        self.choice.set_sensitive(False)
        self.refresh.set_sensitive(False)
        self.status.set_text('Connecting… Input is still local.')
        self.action.set_label('Cancel')
        self.action.get_style_context().remove_class('suggested-action')
        self.cancel = cancel = threading.Event()

        def work():
            try:
                connect = self.client.point_at if self.pointing else self.client.keyboard
                with connect(screen) as sock:
                    # The GTK loop owns nonblocking I/O until it signals release.
                    sock.setblocking(False)
                    GLib.idle_add(self.connected, cancel, sock)
                    cancel.wait()
            except (OSError, ValueError):
                GLib.idle_add(self.failed, cancel)

        threading.Thread(target=work, daemon=True).start()

    def connected(self, cancel, sock):
        if cancel.is_set():
            return
        if not self.focused():
            self.blur()
            return
        self.sock = sock
        self.deadline = time.monotonic() + 3
        self.sources = [GLib.io_add_watch(sock.fileno(), GLib.PRIORITY_DEFAULT,
                                          GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.ack),
                        GLib.timeout_add(1000, self.send, HEARTBEAT)]
        name = GLib.markup_escape_text(self.choice.get_active_text())
        if self.pointing:
            self.pad.set_sensitive(True)
            self.status.set_markup(f'<b>Pointing at {name}</b>\nPress Esc or switch windows to stop.')
            self.action.set_label('Stop pointing')
        else:
            self.status.set_markup(f'<b>Sending keys to {name}</b>\nSwitch windows or click Stop to disconnect.')
            self.action.set_label('Stop sending keys')
        self.action.get_style_context().add_class('destructive-action')
        self.send(HEARTBEAT)

    def send(self, packet):
        if not self.focused():
            self.blur()
            return False
        # Backpressure, even a short write, ends this lease. Never buffer
        # input to retry after a stall, focus change or reconnect.
        try:
            if time.monotonic() < self.deadline and self.sock.send(packet) == len(packet):
                return True
        except OSError:
            pass
        self.failed(self.cancel)
        return False

    def ack(self, _fd, condition):
        try:
            if condition == GLib.IO_IN and time.monotonic() < self.deadline and self.sock.recv(1) == b'\x06':
                self.deadline = time.monotonic() + 3
                return True
        except (BlockingIOError, ssl.SSLWantReadError):
            return True  # TLS has not received a whole record yet.
        except OSError:
            pass
        self.failed(self.cancel)
        return False

    def point(self, pad, event):
        if self.sock is None:
            return False
        # GTK continues delivering a drag outside the pad until button-up.
        # Clamp it to the nearest edge, including the release.
        x = max(0, min(65535, round(event.x * 65535 / max(1, pad.get_allocated_width() - 1))))
        y = max(0, min(65535, round(event.y * 65535 / max(1, pad.get_allocated_height() - 1))))
        if event.type == Gdk.EventType.MOTION_NOTIFY:
            self.send(POINTER.pack(0, x, y, 0))
        elif event.type in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE):
            button = event.button
            down = event.type == Gdk.EventType.BUTTON_PRESS
            if button in (1, 3) and down != (button in self.held):
                if down:
                    self.held.add(button)
                else:
                    self.held.remove(button)
                action = 1 if button == 1 else 8
                self.send(POINTER.pack(action if down else action + 1, x, y, 0))
        elif event.type == Gdk.EventType.SCROLL:
            smooth, dx, dy = event.get_scroll_deltas()
            if not smooth:
                direction = Gdk.ScrollDirection
                dx = (event.direction == direction.RIGHT) - (event.direction == direction.LEFT)
                dy = (event.direction == direction.DOWN) - (event.direction == direction.UP)
            for axis, delta in enumerate((dy, dx)):
                self.scroll[axis] += delta
                steps = int(self.scroll[axis])
                self.scroll[axis] -= steps
                if steps and not self.send(POINTER.pack((3, 10)[axis], x, y, max(-16, min(16, steps)))):
                    break
        return True

    def key(self, _window, event):
        if self.cancel is None:
            return False  # Leave the controls keyboard-accessible when idle.
        if self.pointing:
            if event.type == Gdk.EventType.KEY_PRESS and event.keyval == Gdk.KEY_Escape:
                self.stop('Pointer sharing stopped.')
                return True
            return False
        if self.sock is not None:
            usage = USAGES.get(event.hardware_keycode)
            down = event.type == Gdk.EventType.KEY_PRESS
            if usage is not None and down != (usage in self.held):
                if down:
                    self.held.add(usage)
                else:
                    self.held.remove(usage)
                self.send(RECORD.pack(17 if down else 18, 0, 0, usage))
        return True

    def blur(self, *_):
        if self.cancel:
            self.stop('Stopped because this window lost focus. Start again to share input.')

    def failed(self, cancel):
        if self.cancel is cancel:
            self.stop(f'{self.role} unavailable. Refresh to check which screens are connected.')
            self.choice.remove_all()
            self.choice.set_sensitive(False)

    def stop(self, message):
        for source in self.sources:
            GLib.source_remove(source)
        self.sources.clear()
        self.held.clear()
        self.sock = None
        if self.pointing:
            self.pad.set_sensitive(False)
            self.scroll = [0., 0.]
        self.cancel.set()
        self.cancel = None
        self.set_focus(None)
        self.choice.set_sensitive(True)
        self.refresh.set_sensitive(True)
        self.action.get_style_context().remove_class('destructive-action')
        self.action.get_style_context().add_class('suggested-action')
        self.action.set_label(self.start_label)
        self.status.set_text(message)


def run(client):
    window = InputWindow(client)
    window.connect('destroy', Gtk.main_quit)
    window.show_all()
    Gtk.main()
    return 0
