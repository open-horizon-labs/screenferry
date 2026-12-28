"""Per-share captions and explicitly saved notes. Never open a system audio source."""

import os
import threading

import gi

gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk

from fleet_call_memory import CaptionSession, draft_notes, provider_labels


SOURCES = {'speaker': 'Incoming audio', 'mic': 'My microphone'}


def _text(view):
    buf = view.get_buffer()
    return buf.get_text(*buf.get_bounds(), False)


def _save(path, text):
    # Only create a new, private local file. Never replace a symlink or a previous call.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as file:
        file.write(text)


def _editor(label, editable):
    view = Gtk.TextView(editable=editable, cursor_visible=editable, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                        top_margin=10, bottom_margin=10, left_margin=12, right_margin=12, pixels_below_lines=5)
    view.get_accessible().set_name(label)
    scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN, vexpand=True, min_content_height=140)
    scroll.add(view)
    return view, scroll


class CallPanel(Gtk.Box):
    def __init__(self, parent, controller):
        super().__init__(spacing=8)
        self.parent = parent
        self.controller = controller
        self.roles = ()
        self.window = self.session = self.timer = self.draft = None
        self.open_captions = Gtk.Button(label='Live captions…')
        self.open_notes = Gtk.Button(label='Call notes…')
        self.open_captions.connect('clicked', lambda _: self.show_page(0))
        self.open_notes.connect('clicked', lambda _: self.show_page(1))
        for button in (self.open_captions, self.open_notes):
            self.pack_start(button, True, True, 0)

    def sharing(self, roles):
        current = tuple(role for role in SOURCES if role in roles)
        if current == self.roles:
            return
        self.roles = current
        if self.window:
            self.stop('Sharing changed. Captions stopped.')
            self._update()

    def show_page(self, number):
        if not self.window:
            self._build()
        if self.session is None and self.draft is None:
            self.asr_label, self.notes_label = provider_labels()
            self.notes_help.set_text(
                'Draft may send only the displayed captions to Call Memory’s configured providers '
                f'(including fallbacks): {self.notes_label}.'
                if self.notes_label else 'To draft from captions, set up a notes provider in Call Memory.')
            self._update()
        self.window.show_all()
        self.tabs.set_current_page(number)
        if number == 1:
            self.notes.grab_focus()
        self.window.present()

    def _build(self):
        # Match the floating picker on tiling desktops. A tiled companion
        # otherwise opens behind the picker, covering the consent controls.
        self.window = Gtk.Window(title='Captions and notes · Mediaferry', default_width=620, default_height=470,
                                 border_width=14, transient_for=self.parent, resizable=False)
        self.window.connect('delete-event', self._dismiss)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.window.add(body)
        label = self.parent.client
        body.add(Gtk.Label(label=f'{label.workspace} on {label.host}', xalign=0, wrap=True, max_width_chars=65))
        header = Gtk.Box(spacing=12)
        body.add(header)
        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=54, hexpand=True)
        header.add(self.status)
        self.stop_button = Gtk.Button(label='Stop captions')
        self.stop_button.get_style_context().add_class('destructive-action')
        self.stop_button.set_no_show_all(True)
        self.stop_button.connect('clicked', lambda _: self.stop('Captions stopped.'))
        header.add(self.stop_button)
        self.tabs = Gtk.Notebook(vexpand=True)
        body.add(self.tabs)
        captions, notes = (Gtk.Box(orientation=Gtk.Orientation.VERTICAL, border_width=12, spacing=10)
                           for _ in range(2))
        self.tabs.append_page(captions, Gtk.Label(label='Live captions'))
        self.tabs.append_page(notes, Gtk.Label(label='Call notes'))
        self.help = Gtk.Label(xalign=0, wrap=True, max_width_chars=66)
        captions.add(self.help)
        sources = Gtk.Box(spacing=16)
        captions.add(sources)
        self.sources = {}
        for role, title in SOURCES.items():
            toggle = Gtk.CheckButton(label=title)
            toggle.connect('toggled', self._update)
            self.sources[role] = toggle
            sources.add(toggle)
        self.start_button = Gtk.Button(label='Start captions')
        self.start_button.connect('clicked', self._start)
        self.start_button.get_style_context().add_class('suggested-action')
        sources.pack_end(self.start_button, False, False, 0)
        self.captions, scroll = _editor('Live captions', False)
        captions.add(scroll)
        self.note_status = Gtk.Label(label='No recording needed. Save your notes before quitting Mediaferry.',
                                    xalign=0, wrap=True, max_width_chars=65)
        notes.add(self.note_status)
        self.notes, scroll = _editor('Call notes', True)
        notes.add(scroll)
        self.notes_help = Gtk.Label(xalign=0, wrap=True, max_width_chars=65)
        notes.add(self.notes_help)
        actions = Gtk.Box(spacing=8)
        notes.add(actions)
        self.insert = Gtk.Button(label='Add captions')
        self.insert.connect('clicked', lambda _: self._append(_text(self.captions)))
        self.generate = Gtk.Button(label='Draft from captions')
        self.generate.connect('clicked', self._generate)
        save = Gtk.Button(label='Save notes…')
        save.connect('clicked', self._save_as)
        for button in (self.insert, self.generate):
            actions.add(button)
        actions.pack_end(save, False, False, 0)
        self.status.set_text('Captions off')

    def _update(self, *_):
        running = self.session is not None
        for role, button in self.sources.items():
            button.set_sensitive(not running and role in self.roles)
        selected = any(self.sources[role].get_active() for role in self.roles)
        self.start_button.set_sensitive(bool(self.asr_label) and not running and selected)
        self.stop_button.set_visible(running)
        self.open_captions.set_label('Captions live · Show…' if running else 'Live captions…')
        if not self.asr_label:
            self.help.set_text('To start captions, set up a transcription provider in Call Memory.')
        elif not self.roles:
            self.help.set_text('Share a microphone or incoming audio first. You can take notes without audio.')
        else:
            self.help.set_text('Start may send the selected audio to Call Memory’s configured providers '
                               f'(including fallbacks): {self.asr_label}. Closing or restarting clears captions.')
        have_text = self.captions.get_buffer().get_char_count() > 0
        self.insert.set_sensitive(have_text)
        self.generate.set_sensitive(bool(self.notes_label) and have_text and self.draft is None)

    def _start(self, *_):
        selected = tuple(role for role in self.roles if self.sources[role].get_active())
        if self.session or not selected or not self.asr_label:
            return
        try:
            source = self.controller.open_captions(selected)
            try:
                session = CaptionSession(source,
                    lambda role, text: GLib.idle_add(self._line, session, role, text),
                    lambda reason: GLib.idle_add(self._ended, session, reason),
                    self.asr_label)
                session.start()
            except (RuntimeError, OSError):
                source.close()
                raise
        except (RuntimeError, OSError):
            self.stop('Cannot start captions. Check audio sharing and Call Memory settings, then reopen captions.')
            return
        self.session = session
        self.timer = GLib.timeout_add_seconds(1800, self._ended, session, '30-minute limit reached. Captions stopped.')
        self.captions.get_buffer().set_text('')
        self.status.set_text('Transcribing for up to 30 min · ' + ' and '.join(SOURCES[r] for r in selected))
        self._update()

    def _line(self, session, role, text):
        if session is self.session and role in self.roles and self.sources[role].get_active():
            buf = self.captions.get_buffer()
            buf.insert(buf.get_end_iter(), f'{"Me" if role == "mic" else "Call"}: {text}\n')
            self.captions.scroll_to_iter(buf.get_end_iter(), 0, False, 0, 0)
            self._update()
        return False

    def _ended(self, session, reason):
        if self.session is session:
            self.stop(reason or 'Captions stopped.')
        return False

    def stop(self, message):
        session, self.session = self.session, None
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None
        if session:
            session.stop()
        for toggle in self.sources.values():
            toggle.set_active(False)
        self.status.set_text(message)
        self._update()

    def _append(self, text):
        buf = self.notes.get_buffer()
        buf.insert(buf.get_end_iter(), ('\n' if buf.get_char_count() else '') + text)
        self.note_status.set_text('Added to your notes. Review before saving.')

    def _generate(self, *_):
        notes_label = self.notes_label
        if not notes_label or self.draft:
            return
        text = _text(self.captions)
        if not text:
            return
        self.draft = job = object()
        self.note_status.set_text('Drafting from displayed captions…')
        self._update()

        def finish(result, error):
            if self.draft is job:
                self.draft = None
                if error:
                    self.note_status.set_text(error)
                else:
                    self._append(result)
                self._update()
            return False

        def work():
            try:
                GLib.idle_add(finish, draft_notes(text, notes_label), None)
            except RuntimeError as error:
                GLib.idle_add(finish, None, str(error))

        threading.Thread(target=work, daemon=True).start()

    def _save_as(self, *_):
        chooser = Gtk.FileChooserNative.new('Save call notes', self.window, Gtk.FileChooserAction.SAVE, '_Save', '_Cancel')
        chooser.set_current_name('Call notes.txt')
        chooser.set_local_only(True)
        try:
            if chooser.run() == Gtk.ResponseType.ACCEPT and self.window:
                try:
                    _save(chooser.get_filename(), _text(self.notes))
                except FileExistsError:
                    self.note_status.set_text('Choose a new filename. Existing notes were not changed.')
                except OSError:
                    self.note_status.set_text('Could not save notes. Check the folder permissions.')
                else:
                    self.note_status.set_text('Saved locally.')
        finally:
            chooser.destroy()

    def _dismiss(self, *_):
        self.stop('Captions off')
        self.captions.get_buffer().set_text('')
        self.draft = None
        self._update()
        self.window.hide()
        return True

    def close(self):
        if self.window:
            self._dismiss()
            self.window.destroy()
            self.window = None
