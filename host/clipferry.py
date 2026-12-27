#!/usr/bin/python3
"""Transfer one clipboard item or file. Only an explicit KVM typing request sends keys."""

import os
import shutil
import subprocess
import sys
import threading

import clipferry_linux as linux
import clipferry_transfer as binary

# An SSH relay can only bridge into an existing one-shot inbox, never touch the clipboard.
if __name__ == '__main__' and len(sys.argv) > 1:
    if sys.argv[1:] in (['--deliver'], ['--deliver-item']):
        try:
            deliver = linux.deliver if sys.argv[1] == '--deliver' else binary.deliver
            sys.exit(deliver())
        except (OSError, ValueError, RuntimeError, KeyError, IndexError):
            sys.exit(1)
    if not (len(sys.argv) == 3 and sys.argv[1] == '--kvm'):
        sys.exit(binary.cli(sys.argv[1:]))

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GLib, Gtk, Pango

import clipferry_flux as flux
import clipferry_kvm as kvm
import clipferry_windows as windows
from remote_shell import validate_host


KVM_MODES = {'kvm': 'put', 'from-kvm': 'get', 'type-kvm': 'type', 'type-staged': 'type-staged'}
LINUX_SEND = {'linux', 'send-image', 'send-file'}
LINUX_RECEIVE = {'receive', 'receive-image', 'receive-file'}
FILE_MODES = {'send-file', 'receive-file'}
WINDOWS_RECEIVE = {'from-windows', 'from-windows-png'}
WINDOWS_MODES = WINDOWS_RECEIVE | {'windows', 'windows-png'}
DESCRIPTIONS = {
    'windows': 'Send text to the selected Windows clipboard now. Paste in Windows with Ctrl+V. No keys are sent.',
    'from-windows': 'Read the selected Windows clipboard once and copy its text here. No keys are sent.',
    'windows-png': 'Send one PNG to a mapped Windows guest. Accept the offer on that desktop before its clipboard changes.',
    'from-windows-png': 'Copy one PNG from the selected Windows guest to this Wayland clipboard. No keys are sent.',
    'linux': 'On the other Linux computer, choose Receive text in Clipferry first. It has 60 seconds to accept.',
    'flux': 'Offer text to a paired iPhone. Flux keeps sharing history and may queue it for 15 minutes. Tap Copy there to accept.',
    'receive': 'Wait up to 60 seconds for one Linux sender over SSH. Review the source before replacing this clipboard.',
    'send-image': 'On the other Linux computer, choose Receive PNG first. Send the PNG on this Wayland clipboard as-is (up to 32 MiB).',
    'receive-image': 'Wait up to 60 seconds for one PNG over SSH. Review the source before replacing this Wayland clipboard.',
    'send-file': 'Choose one file (up to 1 GiB). On the receiving Linux computer, choose Receive file first.',
    'receive-file': 'Choose a new filename. Wait up to 60 seconds for one Linux sender over SSH. Existing files are never replaced.',
    'kvm': 'Replace the KVM’s temporary text for 60 seconds (up to 64 KiB). This does not type or change the attached computer’s clipboard.',
    'from-kvm': 'Move staged text from the KVM to this clipboard. This cannot read the attached computer’s clipboard.',
    'type-kvm': 'Type this clipboard into the focused field on the attached computer. ' + kvm.TYPE_HINT,
    'type-staged': 'Use the KVM’s staged text once in the focused field on the attached computer. ' + kvm.TYPE_HINT,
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


def receive_from_kvm(destination):
    data = kvm.transfer(destination, 'get')
    _write_local_clipboard(data, data.decode('utf-8'))
    return 'Copied staged KVM text here. Press Ctrl+V to paste.'


def transfer(mode, destination, text):
    if mode in ('kvm', 'type-kvm'):
        return kvm.transfer(destination, KVM_MODES[mode], text.encode('utf-8'))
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
    def __init__(self, kvm_host=None):
        super().__init__(title='Clipferry', border_width=18, default_width=460, resizable=False)
        self.kvm_host = kvm_host
        self.busy = False
        self.listener = None
        self.request = None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(box)
        self.setup = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add(self.setup)
        self.mode = Gtk.ComboBoxText()
        self.mode.get_accessible().set_name('Transfer direction')
        for key, label in [('windows', 'Send text to Windows'), ('from-windows', 'Receive text from Windows'),
                           ('windows-png', 'Send PNG to Windows'), ('from-windows-png', 'Receive PNG from Windows'),
                           ('linux', 'Send text to Linux'), ('receive', 'Receive text from Linux'),
                           ('send-image', 'Send PNG to Linux'), ('receive-image', 'Receive PNG from Linux'),
                           ('send-file', 'Send file to Linux'), ('receive-file', 'Receive file from Linux'),
                           ('flux', 'Send to iPhone with Flux'),
                           ('kvm', 'Stage text on a KVM'), ('from-kvm', 'Receive staged text from a KVM'),
                           ('type-kvm', 'Type this clipboard via KVM'),
                           ('type-staged', 'Type staged text via KVM')]:
            self.mode.append(key, label)
        self.setup.add(self.mode)
        self.description = Gtk.Label(xalign=0, wrap=True, max_width_chars=49)
        self.setup.add(self.description)
        self.host = Gtk.Entry(placeholder_text='SSH host or user@host')
        self.host.get_accessible().set_name('Receiving Linux computer')
        self.setup.add(self.host)
        self.file_path = None
        self.file = Gtk.Button()
        self.file.connect('clicked', self.choose_file)
        self.setup.add(self.file)
        self.file_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.setup.add(self.file_label)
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
        self.file.set_no_show_all(True)
        self.file_label.set_no_show_all(True)
        self.mode.set_active_id('kvm' if kvm_host is not None else 'windows')

    def choose_file(self, *_):
        save = self.mode.get_active_id() == 'receive-file'
        chooser = Gtk.FileChooserNative.new(
            'Choose where to save the file' if save else 'Choose one file to send',
            self, Gtk.FileChooserAction.SAVE if save else Gtk.FileChooserAction.OPEN, '_Choose', '_Cancel')
        chooser.set_local_only(True)
        if self.file_path:
            chooser.set_filename(self.file_path)
        if chooser.run() == Gtk.ResponseType.ACCEPT:
            self.file_path = chooser.get_filename()
            self.changed()
        chooser.destroy()

    def reset(self, *_):
        mode = self.mode.get_active_id()
        self.description.set_text(DESCRIPTIONS[mode])
        self.request = token = object()
        self.items = []
        self.destination.remove_all()
        kvm_mode = mode in KVM_MODES
        self.destination.append_text('Choose a KVM' if kvm_mode else 'Choose a destination')
        self.destination.get_accessible().set_name('KVM' if kvm_mode else 'Transfer device')
        self.destination.set_active(0)
        windows_mode = mode in WINDOWS_MODES
        self.row.set_visible(windows_mode or kvm_mode or mode == 'flux')
        self.host.set_visible(mode in LINUX_SEND)
        self.file_path = None
        self.file.set_visible(mode in FILE_MODES)
        self.file_label.hide()
        self.file.set_label('Choose where to save…' if mode == 'receive-file' else 'Choose a file…')
        self.action.set_label({
            'receive': '_Wait for text', 'from-windows': '_Receive clipboard text once',
            'send-image': '_Send PNG once', 'receive-image': '_Wait for PNG',
            'windows-png': '_Send PNG once', 'from-windows-png': '_Receive clipboard PNG once',
            'send-file': '_Send file once', 'receive-file': '_Wait for file',
            'kvm': '_Stage this clipboard once', 'from-kvm': '_Copy staged text here',
            'type-kvm': '_Type this clipboard…', 'type-staged': '_Type staged text…',
        }.get(mode, '_Send clipboard text once'))
        self.changed()
        if not windows_mode and not kvm_mode and mode != 'flux':
            return
        self.status.set_text('Checking available destinations…')

        def populate(items, message):
            if token is not self.request:
                return
            self.items = items
            for _, label in items:
                self.destination.append_text(label)
            if kvm_mode and items:
                for index, ((host, _), _) in enumerate(items, 1):
                    if self.kvm_host in (host, host.partition('.')[0]):
                        self.destination.set_active(index)
                        return
                self.status.set_text('Choose a KVM. No text read yet.')
                return
            ready = ('Only the selected guest is read.' if mode in WINDOWS_RECEIVE else
                     'Only the selected device receives this item.')
            self.status.set_text(ready if items else message)

        def load():
            try:
                if windows_mode:
                    items = [(route, f'{route.domain} on {route.host} · {route.alias}')
                             for route in windows.routes()]
                    message = 'No Windows guests mapped. Add a guest in screenferry/clipboard.toml.'
                elif kvm_mode:
                    items = kvm.destinations()
                    message = 'No online KVMs found. Check KVMferry and Tailscale SSH, then refresh.'
                else:
                    items = flux.destinations()
                    message = 'No paired iPhone with explicit Flux offers enabled.'
            except (OSError, RuntimeError, ValueError):
                items = []
                message = ('Check screenferry/clipboard.toml.' if windows_mode else
                           'Check Tailscale and refresh.' if kvm_mode else
                           'Flux unavailable. Check the daemon and iPhone versions and pairing.')
            GLib.idle_add(populate, items, message)

        threading.Thread(target=load, daemon=True).start()

    def changed(self, *_):
        mode = self.mode.get_active_id()
        index = self.destination.get_active()
        valid = False
        if mode in FILE_MODES:
            self.file_label.set_text(self.file_path or '')
            self.file_label.set_tooltip_text(self.file_path)
            self.file_label.set_visible(bool(self.file_path))
        if mode in LINUX_RECEIVE:
            valid = mode != 'receive-file' or bool(self.file_path)
            self.status.set_text('Not listening. Nothing will be copied without approval.' if valid else
                                 'Choose the new file’s name and folder.')
        elif mode in LINUX_SEND:
            try:
                validate_host(self.host.get_text().strip())
                valid = True
            except ValueError:
                pass
            if not valid:
                self.status.set_text('Enter the receiving computer’s SSH host.')
            elif mode == 'send-file' and not self.file_path:
                valid = False
                self.status.set_text('Choose one local file to send.')
            else:
                self.status.set_text('Send once over an existing trusted SSH connection.')
        elif index > 0 and mode in KVM_MODES:
            self.kvm_host, ready = self.items[index - 1][0]
            typing = KVM_MODES[mode] in kvm.TYPING
            valid = not typing or ready
            if not valid:
                self.status.set_text(kvm.USB_HINT)
            else:
                prefix = 'USB keyboard: ' if typing else 'From: ' if mode == 'from-kvm' else 'To: '
                self.status.set_text(prefix + self.kvm_host)
        elif index > 0:
            self.status.set_text(('From: ' if mode in WINDOWS_RECEIVE else 'To: ') + self.items[index - 1][1])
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
            if isinstance(self.listener, binary.Inbox):
                self.listener.cancel()
            self.listener.close()
            self.listener = None

    def approve(self, source, size, deadline, *, item='text item', path=None):
        result = threading.Event()
        accepted = False

        def ask():
            nonlocal accepted
            if not self.listener or linux.now() >= deadline:
                result.set()
                return
            prompt = Gtk.MessageDialog(transient_for=self, modal=True, destroy_with_parent=True,
                                       text='Save one file?' if path else 'Replace this clipboard?')
            details = f'One {item} ({size:,} bytes) from SSH source {source}.'
            prompt.format_secondary_text(f'{details}\nSave to: {path}' if path else details)
            prompt.add_button('_Decline', Gtk.ResponseType.CANCEL)
            prompt.add_button('_Save file' if path else '_Copy here', Gtk.ResponseType.ACCEPT)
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

    def run_task(self, task, *, finish_before_exit=False):
        def run():
            try:
                message = task()
            except TimeoutError:
                message = 'Transfer expired. No retry scheduled.'
            except (ValueError, RuntimeError, FileExistsError) as exc:
                message = str(exc)
            except (OSError, subprocess.SubprocessError):
                message = 'Transfer not confirmed. Check both computers before retrying.'
            GLib.idle_add(self.finish, message)

        threading.Thread(target=run, daemon=not finish_before_exit).start()

    def confirm_typing(self, host, staged):
        source = 'staged text' if staged else 'this clipboard'
        prompt = Gtk.MessageDialog(transient_for=self, modal=True, destroy_with_parent=True,
                                   text=f'Type {source} through {host}?')
        prompt.format_secondary_text('Check the focused field on the attached computer. Use a US keyboard '
                                     'layout with Caps Lock off. Release other keys. No Enter will be sent.')
        prompt.add_button('_Cancel', Gtk.ResponseType.CANCEL)
        prompt.add_button('_Type once', Gtk.ResponseType.ACCEPT)
        prompt.set_default_response(Gtk.ResponseType.CANCEL)
        accepted = prompt.run() == Gtk.ResponseType.ACCEPT
        prompt.destroy()
        return accepted

    def submit(self, *_):
        if self.busy or not self.action.get_sensitive():
            return
        self.busy = True
        self.setup.set_sensitive(False)
        self.action.set_sensitive(False)
        mode = self.mode.get_active_id()
        if mode in LINUX_RECEIVE:
            try:
                self.listener = linux.Inbox() if mode == 'receive' else binary.Inbox()
            except (RuntimeError, OSError) as exc:
                self.finish(str(exc))
                return
            listener = self.listener
            path = self.file_path

            def ready():
                GLib.idle_add(self.status.set_text, 'Waiting for one offer for 60 seconds. Close to stop.')

            if mode == 'receive-file':
                self.status.set_text('Checking the destination…')
                self.run_task(lambda: binary.receive_file(path, lambda source, size, deadline:
                    self.approve(source, size, deadline, item='file', path=path),
                    ready=ready, listener=listener), finish_before_exit=True)
            elif mode == 'receive-image':
                self.run_task(lambda: binary.receive_image(lambda source, size, deadline:
                    self.approve(source, size, deadline, item='PNG image'), ready=ready, listener=listener))
            else:
                ready()
                deadline = linux.now() + linux.LIFETIME
                self.run_task(lambda: linux.receive(listener, deadline, self.approve))
            return
        target = (self.host.get_text().strip() if mode in LINUX_SEND else
                  self.items[self.destination.get_active() - 1][0])
        if mode == 'send-file':
            path = self.file_path
            self.status.set_text('Sending one file after receiver approval…')
            self.run_task(lambda: binary.send_file(target, path))
            return
        if mode in ('send-image', 'windows-png', 'from-windows-png'):
            action = {'send-image': binary.send_image, 'windows-png': windows.send_png,
                      'from-windows-png': windows.receive_png}[mode]
            self.status.set_text('Reading the selected clipboard once…' if mode == 'from-windows-png' else
                                 'Sending one PNG after receiver approval…')
            self.run_task(lambda: action(target))
            return
        if mode == 'from-kvm':
            self.status.set_text('Retrieving staged text…')
            self.run_task(lambda: receive_from_kvm(target))
            return
        if KVM_MODES.get(mode) in kvm.TYPING:
            if not self.confirm_typing(target[0], mode == 'type-staged'):
                self.finish('Canceled. No keys sent.')
                return
            if mode == 'type-staged':
                self.status.set_text('Sending staged text as keystrokes…')
                self.run_task(lambda: kvm.transfer(target, 'type-staged'))
                return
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
    GLib.set_prgname('clipferry')
    window = ClipWindow(kvm_host=sys.argv[2] if len(sys.argv) == 3 else None)
    window.connect('destroy', Gtk.main_quit)
    window.show()
    Gtk.main()
