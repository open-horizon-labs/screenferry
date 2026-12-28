"""Exercise the local companion without connecting to an audio graph or reading a real call."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class LocalCompanionTests(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and shutil.which('sway') and Path('/usr/bin/python3').exists(), 'Needs private Sway')
    def test_private_companion(self):
        from test_receiver_fleet import private_desktop
        env = private_desktop(self)
        if subprocess.call(['/usr/bin/python3', '-c', 'import gi; gi.require_version("Gtk", "3.0")'], env=env):
            self.skipTest('Needs GTK3 GI bindings')
        subprocess.run(['/usr/bin/python3', '-B', '-c', 'from test_fleet_call_panel import exercise; exercise()'],
                       env=env, cwd=Path(__file__).parent, check=True, timeout=12)


def exercise():
    if os.environ.get('WLR_BACKENDS') != 'headless' or os.environ['HOME'] != os.environ['XDG_RUNTIME_DIR']:
        raise RuntimeError('Requires a private compositor')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
    from fleet_call_panel import CallPanel, Gtk, _text, _save
    from test_receiver_fleet import eventually

    def pump():
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    class Source:
        def __init__(self, roles):
            self.roles = roles
            self.closed = False

        def close(self):
            self.closed = True

    class Session:
        def __init__(self, source, on_text, on_end, asr_label):
            self.asr_label = asr_label
            self.source, self.on_text, self.on_end = source, on_text, on_end

        def start(self):
            assert not self.source.closed

        def stop(self):
            self.source.close()

    sources = []

    def open_source(roles):
        sources.append(Source(roles))
        return sources[-1]

    owner = Gtk.Window()
    owner.client = SimpleNamespace(workspace='desk', host='desk.example.ts.net')
    controller = SimpleNamespace(open_captions=open_source)
    panel = CallPanel(owner, controller)
    owner.add(panel)
    owner.show_all()
    asr, notes = 'Homelab → Local Whisper', 'Mercury → ChatGPT'
    with (patch('fleet_call_panel.CaptionSession', Session),
          patch('fleet_call_panel.provider_labels', return_value=('', '')) as labels,
          patch('fleet_call_panel.draft_notes', return_value='Draft') as draft):
        panel.open_notes.clicked()
        panel.notes.get_buffer().set_text('Typed without audio')
        panel.sharing(('mic', 'speaker', 'camera'))
        panel.open_captions.clicked()
        pump()
        assert not sources and not panel.start_button.get_sensitive() and not draft.called
        panel.start_button.clicked()
        assert not sources
        panel.sources['speaker'].set_active(True)
        assert not panel.start_button.get_sensitive() and 'set up' in panel.help.get_text()
        assert 'set up' in panel.notes_help.get_text()
        panel.start_button.clicked()
        labels.return_value = (asr, notes)
        panel.open_captions.clicked()
        assert asr in panel.help.get_text() and 'fallbacks' in panel.help.get_text()
        assert not sources and panel.start_button.get_sensitive()
        panel.start_button.clicked()
        first = panel.session
        assert sources[0].roles == ('speaker',) and panel.stop_button.get_visible()
        first.on_text('speaker', 'Please review')
        first.on_text('mic', 'Excluded')
        eventually(lambda: 'Please review' in _text(panel.captions), pump)
        assert 'Excluded' not in _text(panel.captions) and not draft.called
        assert _text(panel.notes) == 'Typed without audio'
        labels.return_value = ('', '')
        panel.open_notes.clicked()
        assert first.asr_label == asr and asr in panel.help.get_text()
        assert notes in panel.notes_help.get_text() and 'fallbacks' in panel.notes_help.get_text()
        assert panel.generate.get_sensitive() and not draft.called
        panel.insert.clicked()
        panel.generate.clicked()
        eventually(lambda: 'Draft' in _text(panel.notes), pump)
        draft.assert_called_once_with('Call: Please review\n', notes)
        assert _text(panel.notes).startswith('Typed without audio\nCall: Please review')
        first.on_text('speaker', 'Late reply')
        panel.sharing(())
        assert sources[0].closed and panel.session is None and not panel.sources['speaker'].get_active()
        labels.return_value = (asr, '')
        panel.open_notes.clicked()
        assert not panel.generate.get_sensitive() and panel.insert.get_sensitive()
        panel.generate.clicked()
        assert panel.draft is None and draft.call_count == 1
        panel.sharing(('mic',))
        pump()
        assert 'Late reply' not in _text(panel.captions) and len(sources) == 1
        assert not panel.sources['speaker'].get_sensitive() and not panel.start_button.get_sensitive()
        panel.sources['mic'].set_active(True)
        panel.start_button.clicked()
        second = panel.session
        first.on_end('Disconnected')
        pump()
        assert second is panel.session and not _text(panel.captions)
        panel.stop_button.clicked()
        assert sources[1].closed and not panel.session
        panel.sources['mic'].set_active(True)
        panel.start_button.clicked()
        third = panel.session
        panel.window.close()
        eventually(lambda: third.source.closed, pump)
        assert not panel.sources['mic'].get_active() and not panel.window.get_visible()
        panel.open_notes.clicked()
        assert not _text(panel.captions) and 'Typed without audio' in _text(panel.notes)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'notes.txt'
            _save(path, _text(panel.notes))
            assert path.stat().st_mode & 0o777 == 0o600
            try:
                _save(path, 'overwrite')
            except FileExistsError:
                pass
            else:
                raise AssertionError('overwrote private notes')
            assert 'Draft' in path.read_text()
        panel.close()
        owner.destroy()
