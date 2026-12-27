#!/usr/bin/python3
"""Copy one text item. No desktop session, key injection or clipboard watcher."""

import os
import shutil
import subprocess
import sys
import threading

import clipferry_linux as linux

# The remote SSH command only bridges into an already waiting local window.
if __name__ == '__main__' and sys.argv[1:] == ['--deliver']:
    try:
        sys.exit(linux.deliver())
    except (OSError, ValueError, RuntimeError, KeyError, IndexError):
        sys.exit(1)

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GLib, Gtk, Pango

import clipferry_flux as flux
import clipferry_windows as windows
from remote_shell import validate_host


DESCRIPTIONS = {
    'windows': 'Send text to the selected Windows clipboard now. Paste in Windows with Ctrl+V. No keys are sent.',
    'from-windows': 'Read the selected Windows clipboard once and copy its text here. No keys are sent.',
    'linux': 'On the other Linux computer, choose Receive in Clipferry first. It has 60 seconds to accept.',
    'flux': 'Offer text to a paired iPhone. Flux keeps sharing history and may queue it for 15 minutes. Tap Copy there to accept.',
    'receive': 'Wait up to 60 seconds for one Linux sender over SSH. Review the source before replacing this clipboard.',
}


def _write_local_clipboard(data, text):
    # On Wayland, Gtk.Clipboard.set_text() drops the selection when Clipferry
    # closes (store() is a no-op) or lacks a fresh input serial. wl-copy holds
    # the selection via wlr-data-control, matching clipferry_linux.receive().
    if os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-copy'):
        subprocess.run(['wl-copy', '--type', 'text/plain;charset=utf-8'], input=data,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=4)
        return

    done = threading.Event()

    def copy_here():
        try:
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(text, -1)
            clipboard.store()
        finally:
            done.set()

    GLib.idle_add(copy_here)
    if not done.wait(4):
        raise RuntimeError('Could not update this clipboard.')


def _read_wayland_clipboard():
    if not (os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-paste')):
        return None
    for mime in ('text/plain;charset=utf-8', 'text/plain', 'UTF8_STRING'):
        result = subprocess.run(['wl-paste', '--no-newline', '--type', mime],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=4)
        if result.returncode == 0 and result.stdout:
            return result.stdout.decode('utf-8')
    return ''


def receive_from_windows(route):
    status, data = windows.read_clipboard(route)
    if status != b'r':
        raise RuntimeError({
            b'l': windows.DESKTOP_HINT,
            b'b': 'Windows clipboard is busy. Try again.',
            b'e': 'Windows clipboard has no text. Copy some text in Windows first.',
            b't': 'Windows clipboard text is over 1 MiB or has unsupported characters.',
        }.get(status, 'Windows not ready. Check your guest mapping and connection.'))
    text = data.decode('utf-8')
    _write_local_clipboard(data, text)
    return 'Copied from Windows. Press Ctrl+V here to paste.'


def transfer(mode, destination, text):
    data = linux.checked(text.encode('utf-8'))
    if mode == 'linux':
        return linux.send(destination, data)
    if mode == 'flux':
        return flux.send(destination, data)
    if mode != 'windows':
        raise ValueError('Select a destination.')
    status = windows.clipboard_status(destination)
    if status != b'r':
        raise RuntimeError({b'l': windows.DESKTOP_HINT, b'b': 'Windows clipboard is busy.'}.get(
            status, 'Windows not ready. Check your guest mapping and connection.'))
    if not windows.copy_text(destination, data):
        raise RuntimeError('Copy not confirmed. Check the Windows clipboard before trying again.')
    return 'Copied to Windows. Press Ctrl+V there to paste.'


class ClipWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title='Clipferry', border_width=18, default_width=460, resizable=False)
        self.busy = False
        self.listener = None
        self.request = None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(box)
        self.setup = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add(self.setup)
        self.mode = Gtk.ComboBoxText()
        self.mode.get_accessible().set_name('Transfer direction')
        for key, label in [('windows', 'Send to Windows'), ('from-windows', 'Receive from Windows'),
                           ('linux', 'Send to Linux over SSH'), ('flux', 'Send to iPhone with Flux'),
                           ('receive', 'Receive here from Linux')]:
            self.mode.append(key, label)
        self.setup.add(self.mode)
        self.description = Gtk.Label(xalign=0, wrap=True, max_width_chars=49)
        self.setup.add(self.description)
        self.host = Gtk.Entry(placeholder_text='SSH host or user@host')
        self.host.get_accessible().set_name('Receiving Linux computer')
        self.setup.add(self.host)
        self.row = Gtk.Box(spacing=8)
        self.setup.add(self.row)
        self.destination = Gtk.ComboBoxText(hexpand=True)
        self.destination.get_accessible().set_name('Send text to')
        cell = self.destination.get_cells()[0]
        cell.set_property('ellipsize', Pango.EllipsizeMode.MIDDLE)
        cell.set_property('max-width-chars', 32)
        self.row.add(self.destination)
        refresh = Gtk.Button.new_with_mnemonic('_Refresh')
        refresh.connect('clicked', self.reset)
        self.row.add(refresh)
        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=49)
        self.status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.add(self.status)
        self.action = Gtk.Button.new_with_mnemonic('_Send clipboard text once')
        self.action.get_style_context().add_class('suggested-action')
        self.action.connect('clicked', self.submit)
        box.add(self.action)
        self.mode.connect('changed', self.reset)
        self.destination.connect('changed', self.changed)
        self.host.connect('changed', self.changed)
        self.connect('destroy', self.close_listener)
        box.show_all()
        self.host.set_no_show_all(True)
        self.row.set_no_show_all(True)
        self.mode.set_active_id('windows')

    def reset(self, *_):
        mode = self.mode.get_active_id()
        self.description.set_text(DESCRIPTIONS[mode])
        self.request = token = object()
        self.items = []
        self.destination.remove_all()
        self.destination.append_text('Choose a destination')
        self.destination.set_active(0)
        windows_mode = mode in ('windows', 'from-windows')
        self.row.set_visible(windows_mode or mode == 'flux')
        self.host.set_visible(mode == 'linux')
        self.action.set_label({'receive': '_Wait for text', 'from-windows': '_Receive clipboard text once'}.get(
            mode, '_Send clipboard text once'))
        self.changed()
        if not windows_mode and mode != 'flux':
            return
        self.status.set_text('Checking available destinations…')

        def populate(items, message):
            if token is not self.request:
                return
            self.items = items
            for _, label in items:
                self.destination.append_text(label)
            ready = ('Only the selected guest is read.' if mode == 'from-windows' else
                     'Only the selected device gets this text.')
            self.status.set_text(ready if items else message)

        def load():
            try:
                if windows_mode:
                    items = [(route, f'{route.domain} on {route.host} · {route.alias}')
                             for route in windows.routes()]
                    message = 'No Windows guests mapped. Add a guest in screenferry/clipboard.toml.'
                else:
                    items = flux.destinations()
                    message = 'No paired iPhone with explicit Flux offers enabled.'
            except (OSError, RuntimeError, ValueError):
                items = []
                message = ('Check screenferry/clipboard.toml.' if windows_mode else
                           'Flux unavailable. Check the daemon and iPhone versions and pairing.')
            GLib.idle_add(populate, items, message)

        threading.Thread(target=load, daemon=True).start()

    def changed(self, *_):
        mode = self.mode.get_active_id()
        index = self.destination.get_active()
        valid = False
        if mode == 'receive':
            self.status.set_text('Not listening. Nothing will be copied without approval.')
            valid = True
        elif mode == 'linux':
            try:
                validate_host(self.host.get_text().strip())
                valid = True
            except ValueError:
                pass
            self.status.set_text('Send once over an existing trusted SSH connection.' if valid else
                                 'Enter the receiving computer’s SSH host.')
        elif index > 0:
            self.status.set_text(('From: ' if mode == 'from-windows' else 'To: ') + self.items[index - 1][1])
            valid = True
        else:
            self.status.set_text('Choose one destination. No text read yet.')
        self.action.set_sensitive(valid and not self.busy)

    def finish(self, message):
        self.close_listener()
        self.busy = False
        self.setup.set_sensitive(True)
        self.changed()
        self.status.set_text(message)

    def close_listener(self, *_):
        self.request = None
        if self.listener is not None:
            self.listener.close()
            self.listener = None

    def approve(self, source, size, deadline):
        result = threading.Event()
        accepted = False

        def ask():
            nonlocal accepted
            if not self.listener or linux.now() >= deadline:
                result.set()
                return
            prompt = Gtk.MessageDialog(transient_for=self, modal=True, destroy_with_parent=True,
                                       text='Replace this clipboard?')
            prompt.format_secondary_text(f'One text item ({size:,} bytes) from SSH source {source}.')
            prompt.add_button('_Decline', Gtk.ResponseType.CANCEL)
            prompt.add_button('_Copy here', Gtk.ResponseType.ACCEPT)
            prompt.set_default_response(Gtk.ResponseType.CANCEL)
            timeout = GLib.timeout_add(max(1, int(1000 * (deadline - linux.now()))),
                                       prompt.response, Gtk.ResponseType.CANCEL)
            accepted = prompt.run() == Gtk.ResponseType.ACCEPT
            if GLib.MainContext.default().find_source_by_id(timeout):
                GLib.source_remove(timeout)
            prompt.destroy()
            result.set()

        GLib.idle_add(ask)
        return result.wait(max(0, deadline - linux.now())) and accepted

    def run_task(self, task):
        def run():
            try:
                message = task()
            except TimeoutError:
                message = 'Transfer expired. No retry scheduled.'
            except (ValueError, RuntimeError) as exc:
                message = str(exc)
            except (OSError, subprocess.SubprocessError):
                message = 'Transfer not confirmed. Check both computers before retrying.'
            GLib.idle_add(self.finish, message)

        threading.Thread(target=run, daemon=True).start()

    def submit(self, *_):
        if self.busy or not self.action.get_sensitive():
            return
        self.busy = True
        self.setup.set_sensitive(False)
        self.action.set_sensitive(False)
        mode = self.mode.get_active_id()
        if mode == 'receive':
            try:
                self.listener = linux.Inbox()
            except (RuntimeError, OSError) as exc:
                self.finish(str(exc))
                return
            deadline = linux.now() + linux.LIFETIME
            self.status.set_text('Waiting for one offer for 60 seconds. Close to stop.')
            listener = self.listener
            self.run_task(lambda: linux.receive(listener, deadline, self.approve))
            return
        target = (self.host.get_text().strip() if mode == 'linux' else
                  self.items[self.destination.get_active() - 1][0])
        if mode == 'from-windows':
            self.status.set_text('Reading the Windows clipboard once…')
            self.run_task(lambda: receive_from_windows(target))
            return
        self.status.set_text('Reading this clipboard once…')

        def send_text(text):
            if not text:
                self.finish('Copy some text here first.')
                return
            self.status.set_text('Waiting for approval…' if mode == 'linux' else 'Sending one text item…')
            self.run_task(lambda: transfer(mode, target, text))

        if os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-paste'):
            def read_and_send():
                try:
                    text = _read_wayland_clipboard()
                except UnicodeDecodeError:
                    raise ValueError('Only UTF-8 text can be sent.') from None
                if not text:
                    return 'Copy some text here first.'
                GLib.idle_add(self.status.set_text,
                              'Waiting for approval…' if mode == 'linux' else 'Sending one text item…')
                return transfer(mode, target, text)

            self.run_task(read_and_send)
            return

        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).request_text(lambda _c, text, _d: send_text(text), None)


if __name__ == '__main__':
    if len(sys.argv) != 1:
        sys.exit('Usage: clipferry')
    GLib.set_prgname('clipferry')
    window = ClipWindow()
    window.connect('destroy', Gtk.main_quit)
    window.show()
    Gtk.main()
