"""Local controls for the recipe's BlurCam worker. No network or media grants."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

import gi

gi.require_version('Gtk', '3.0')
from gi.repository import Gio, GLib, Gtk, Pango

from fleet_endpoint import _local_blurcam


VIDEO = Path('/sys/class/video4linux')


def _config(folder):
    try:
        settings = json.loads((folder / 'config.json').read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(settings, dict) or type(settings.get('blur', 35)) not in (int, float):
        raise ValueError('Invalid BlurCam config.json')
    return settings


def load_settings():
    folder = Path.home() / '.config/blurcam'
    try:
        source = (folder / 'source').read_text().strip()
    except FileNotFoundError:
        source = 'off'
    return source, _config(folder).get('blur', 35) > 1


def _write(path, text):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as temp:
        try:
            temp.write(text + '\n')
            temp.flush()
            os.replace(temp.name, path)
        except OSError:
            Path(temp.name).unlink(missing_ok=True)
            raise


def save_settings(source, blur):
    folder = Path.home() / '.config/blurcam'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = _config(folder)  # Keep edits made by other controls while the dialog was open.
    settings['blur'] = 151 if blur else 1
    _write(folder / 'config.json', json.dumps(settings))
    _write(folder / 'source', source)


def _cameras():
    """Match the worker's source labels, excluding virtual and metadata nodes."""
    sources = {}
    for path in sorted(VIDEO.glob('video*/name')):
        try:
            label = path.read_text().strip()
            if not label or label in ('BlurCam', 'off') or 'virtual' in path.resolve().parts:
                continue
            node = '/dev/' + path.parent.name
            info = subprocess.check_output(['udevadm', 'info', '-q', 'property', '-n', node], timeout=1)
            if b':capture:' in info:
                sources.setdefault(label, node)
        except FileNotFoundError as error:
            if error.filename == 'udevadm':
                raise
        except subprocess.CalledProcessError:
            continue  # Unplugged while listing.
    return sources


def _zoom(node, label, value=None):
    if (VIDEO / Path(node).name / 'name').read_text().strip() != label:
        raise ValueError('Camera changed')
    command = ['v4l2-ctl', '-d', node]
    if value is None:
        result = subprocess.check_output([*command, '-C', 'zoom_absolute'], timeout=1)
        return int(result.rsplit(b':', 1)[-1])
    subprocess.run([*command, '-c', f'zoom_absolute={value}'], check=True, timeout=1)


def settings_button():
    button = Gtk.Button.new_with_mnemonic('BlurCam _settings…')
    button.set_tooltip_text('Choose the local camera, background blur and BRIO zoom.')

    def open_dialog(button):
        dialog = BlurCamSettingsDialog(button.get_toplevel())
        button.set_sensitive(False)
        dialog.connect('destroy', lambda *_: button.set_sensitive(True))
        dialog.show_all()

    button.connect('clicked', open_dialog)
    return button


class BlurCamSettingsDialog(Gtk.Dialog):
    def __init__(self, parent):
        # Leave Stop sharing accessible while adjusting a live camera.
        super().__init__(title='BlurCam settings', transient_for=parent, destroy_with_parent=True,
                         resizable=False)
        self.add_button('_Close', Gtk.ResponseType.CLOSE)
        self.apply = self.add_button('_Apply', Gtk.ResponseType.APPLY)
        self.apply.get_style_context().add_class('suggested-action')
        self.apply.set_sensitive(False)
        self.connect('response', self.respond)
        self.connect('destroy', self.shutdown)
        self.player = None
        self.request = None
        area = self.get_content_area()
        area.set_border_width(16)
        area.set_spacing(12)
        area.add(Gtk.Label(label='Changes affect every app using BlurCam on this computer.',
                           xalign=0, wrap=True, max_width_chars=44))
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        area.add(grid)
        self.source = Gtk.ComboBoxText(hexpand=True, sensitive=False)
        cell = self.source.get_cells()[0]
        cell.set_property('ellipsize', Pango.EllipsizeMode.END)
        cell.set_property('max-width-chars', 28)
        self.blur = Gtk.CheckButton.new_with_mnemonic('_Background blur')
        self.zoom = Gtk.SpinButton.new_with_range(100, 500, 10)
        self.zoom.set_sensitive(False)
        for row, (text, widget) in enumerate((('_Camera', self.source), ('BRIO _zoom (%)', self.zoom))):
            label = Gtk.Label(label=text, xalign=0, use_underline=True)
            label.set_mnemonic_widget(widget)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(widget, 1, row, 1, 1)
        grid.attach(self.blur, 1, 2, 1, 1)
        self.preview = Gtk.Button.new_with_mnemonic('_Preview BlurCam')
        self.preview.connect('clicked', self.preview_feed)
        area.add(self.preview)
        self.status = Gtk.Label(label='Finding local cameras…', xalign=0, wrap=True, max_width_chars=44)
        area.add(self.status)
        try:
            saved, blur = load_settings()
        except (OSError, ValueError):
            self.status.set_text('Cannot read BlurCam settings. Check source and config.json in ~/.config/blurcam.')
            return
        self.blur.set_active(blur)

        def populate(cameras):
            if cameras is None:
                self.status.set_text('Cannot list cameras. Check udevadm and reopen settings.')
                return
            self.cameras = cameras
            self.source.append('off', 'Off')
            for name in cameras:
                self.source.append(name, name)
            self.source.set_sensitive(True)
            self.source.connect('changed', self.changed)
            if not self.source.set_active_id(saved):
                self.status.set_text('Saved camera unavailable. Choose another camera or Off.')

        self.query(_cameras, populate)

    def query(self, read, done):
        self.request = token = object()

        def finish(result):
            if self.request is token:
                done(result)

        def work():
            try:
                result = read()
            except (OSError, ValueError, subprocess.SubprocessError):
                result = None
            GLib.idle_add(finish, result)

        threading.Thread(target=work, daemon=True).start()

    def changed(self, *_):
        self.request = None
        label = self.source.get_active_id()
        self.zoom.set_sensitive(False)
        self.apply.set_sensitive(label is not None)
        self.status.set_text('Apply changes before previewing.' if self.cameras else 'No physical cameras found.')
        if label and 'BRIO' in label.upper():
            def update(value):
                if value is not None and 100 <= value <= 500:
                    self.zoom.set_value(value)
                    self.zoom.set_sensitive(True)
                else:
                    self.status.set_text('Zoom unavailable. Check the BRIO connection and v4l2-ctl.')

            self.query(lambda: _zoom(self.cameras[label], label), update)

    def respond(self, _, response):
        if response != Gtk.ResponseType.APPLY:
            self.destroy()
            return
        label = self.source.get_active_id()
        try:
            save_settings(label, self.blur.get_active())
        except (OSError, ValueError):
            self.status.set_text('Cannot save changes. Check ~/.config/blurcam and try again.')
            return
        if self.zoom.get_sensitive():
            try:
                _zoom(self.cameras[label], label, self.zoom.get_value_as_int())
            except (OSError, ValueError, subprocess.SubprocessError):
                self.status.set_text('Camera and blur saved, but zoom failed. Reconnect the BRIO and try again.')
                return
        self.status.set_text('Applied to local BlurCam.')

    def preview_feed(self, *_):
        devices = [f'/dev/{p.name}' for p in VIDEO.glob('video*') if _local_blurcam(f'/dev/{p.name}')]
        if len(devices) != 1:
            self.status.set_text('Preview needs one local BlurCam device. Check that BlurCam is running.')
            return
        try:
            self.player = Gio.Subprocess.new(['ffplay', '-loglevel', 'error', '-window_title', 'BlurCam',
                                             '-f', 'v4l2', '-i', devices[0]], Gio.SubprocessFlags.NONE)
        except GLib.Error:
            self.status.set_text('Cannot start preview. Check that ffplay is installed.')
            return
        self.preview.set_sensitive(False)
        self.status.set_text('Close the preview window when finished.')
        self.player.wait_async(None, self.preview_ended)

    def preview_ended(self, player, result):
        player.wait_finish(result)
        if player is self.player:
            self.player = None
            self.preview.set_sensitive(True)
            self.status.set_text('Preview closed.' if player.get_successful() else 'Preview failed. Check BlurCam.')

    def shutdown(self, *_):
        self.request = None
        if self.player:
            self.player.force_exit()
            self.player = None
