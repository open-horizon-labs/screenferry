"""Synthetic SSH pipes and an isolated GTK display only. Never use a live KVM."""

import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import time
import unittest
from unittest.mock import patch

HOST = Path(__file__).resolve().parents[1] / 'host'
sys.path.insert(0, str(HOST))
import clipferry_kvm as kvm

GO = ('kvm-dbda.example.ts.net', True)
ORIGINAL = ('kvm-2857.example.ts.net', False)
TEXT = 'café\n$()\n'.encode()


def framed(data):
    return len(data).to_bytes(4, 'big') + data


class KvmClipboard(unittest.TestCase):
    def setUp(self):
        self.offers = self.enterContext(patch.object(kvm.kvm_tether, 'offers', return_value=[ORIGINAL, GO]))
        self.popen = sp.Popen
        self.ssh = self.enterContext(patch.object(sp, 'Popen', side_effect=AssertionError('unexpected SSH')))

    def exchange(self, target, action, *, received=b'', reply=b'OK\n', exitcode=0):
        def pipe(command, **kwargs):
            self.assertEqual(command, ['tailscale', 'ssh', 'root@' + target[0],
                                       'KVMFERRY_CLIP_FRAMED=1 /usr/local/bin/kvmferry clipboard ' + action])
            self.assertEqual(kwargs['stderr'], sp.DEVNULL)
            self.assertEqual(kwargs['env']['SSH_ASKPASS_REQUIRE'], 'never')
            self.assertTrue(kwargs['start_new_session'])
            # Exercise actual partial reads and pipe backpressure. Never pass
            # clipboard bytes on the SSH command line, including on failure.
            script = ("import sys; data = sys.stdin.buffer.read(); "
                      f"assert data == {received!r}; sys.stdout.buffer.write({reply!r}); "
                      f"sys.exit({exitcode})")
            return self.popen([sys.executable, '-c', script], **kwargs)

        self.ssh.side_effect = pipe

    def test_usb_is_not_a_condition_for_staging_or_receiving(self):
        self.assertEqual([d for d, _ in kvm.destinations()], [ORIGINAL, GO])
        self.ssh.assert_not_called()
        self.exchange(ORIGINAL, 'put', received=framed(TEXT))
        self.assertIn('No keys', kvm.transfer(ORIGINAL, 'put', TEXT))
        self.exchange(ORIGINAL, 'get', reply=framed(TEXT))
        self.assertEqual(kvm.transfer(ORIGINAL, 'get'), TEXT)
        self.assertEqual(self.ssh.call_count, 2)

    def test_local_and_staged_typing_are_distinct(self):
        data = b'one "quoted" item $();!'
        self.exchange(GO, 'type', received=framed(data))
        kvm.transfer(GO, 'type', data)
        self.exchange(GO, 'type-staged')
        kvm.transfer(GO, 'type-staged')
        self.assertEqual(self.ssh.call_count, 2)

    def test_reject_entire_item_before_typing(self):
        for data in (b'', b'a\0b', b'safe\n', b'a\rb', b'a\tb', b'a\x1b', b'a\x7f',
                     'café'.encode(), b'x' * 257):
            with self.assertRaises(ValueError):
                kvm.transfer(GO, 'type', data)
        for data in (b'', b'\xff', b'a\0b', b'x' * (kvm.LIMIT + 1)):
            with self.assertRaises(ValueError):
                kvm.transfer(GO, 'put', data)
        self.ssh.assert_not_called()

    def test_unavailable_changed_or_unoffered_destination_never_falls_back(self):
        for offers in (None, [], [ORIGINAL], [(GO[0], False)]):
            self.offers.return_value = offers
            with self.assertRaises(RuntimeError):
                kvm.transfer(GO, 'type', b'x')
            with self.assertRaises(RuntimeError):
                kvm.transfer(GO, 'type-staged')
        with self.assertRaises(RuntimeError):
            kvm.transfer(('kvm-dbda;exit', True), 'put', b'x')
        with self.assertRaises(ValueError):
            kvm.transfer(GO, 'get;exit')
        self.ssh.assert_not_called()

    def test_partial_greeting_invalid_and_failed_reads_never_supply_clipboard_data(self):
        for reply, rc in ((framed(TEXT)[:-1], 0), (b'hello\n' + framed(TEXT), 0),
                          (framed(TEXT) + b'x', 0), (framed(TEXT), 1), (framed(b'\xff'), 0),
                          (framed(b'bad\0text'), 0), ((kvm.LIMIT + 1).to_bytes(4, 'big'), 0)):
            self.exchange(GO, 'get', reply=reply, exitcode=rc)
            with self.assertRaises((RuntimeError, ValueError)) as error:
                kvm.transfer(GO, 'get')
            self.assertNotIn('café', str(error.exception))

    def test_failed_confirmation_does_not_retry_or_show_text(self):
        for reply, rc in ((b'OK\n', 1), (b'private test', 0), (b'OK\nextra', 0)):
            self.exchange(GO, 'type', received=framed(b'private test'), reply=reply, exitcode=rc)
            with self.assertRaises(RuntimeError) as error:
                kvm.transfer(GO, 'type', b'private test')
            self.assertNotIn('private test', str(error.exception))
        self.assertEqual(self.ssh.call_count, 3)


class KvmWindow(unittest.TestCase):
    @unittest.skipUnless(os.getuid() and all(shutil.which(p) for p in ('sway', 'wl-copy', 'wl-paste')),
                         'Needs private Sway and wl-clipboard')
    def test_selection_consent_and_local_clipboard(self):
        if sp.call(['/usr/bin/python3', '-c', "import gi; gi.require_version('Gtk','3.0')"]):
            self.skipTest('Needs GTK 3')
        from test_receiver_fleet import private_desktop
        env = private_desktop(self)
        env['PATH'] = os.environ['PATH']
        sp.run(['/usr/bin/python3', '-B', __file__, '--exercise'], env=env, check=True, timeout=12)


def exercise():
    if os.environ.get('HOME') != os.environ.get('XDG_RUNTIME_DIR') or os.environ.get('WLR_BACKENDS') != 'headless':
        raise RuntimeError('Private display required')
    from clipferry import ClipWindow, Gtk, GLib

    def until(condition):
        end = time.monotonic() + 3
        while not condition():
            if time.monotonic() > end:
                raise AssertionError(window.status.get_text())
            GLib.MainContext.default().iteration(False)
            time.sleep(.002)

    def answer(response):
        for dialog in Gtk.Window.list_toplevels():
            if isinstance(dialog, Gtk.MessageDialog) and dialog.get_visible():
                assert GO[0] in dialog.props.text
                dialog.response(response)
                return False
        return True

    with (patch.object(kvm.kvm_tether, 'offers', return_value=[ORIGINAL, GO]),
          patch.object(kvm, 'transfer') as transfer):
        sp.run(['wl-copy', '--type', 'text/plain;charset=utf-8'], input=b'local item', check=True)
        window = ClipWindow(kvm_host=ORIGINAL[0])
        window.show()
        until(lambda: window.destination.get_active() == 1)
        assert window.action.get_sensitive()
        window.mode.set_active_id('type-kvm')
        until(lambda: window.destination.get_active() == 1)
        assert not window.action.get_sensitive()
        window.destination.set_active(2)
        GLib.timeout_add(10, answer, Gtk.ResponseType.CANCEL)
        window.action.clicked()
        transfer.assert_not_called()
        transfer.return_value = 'Keystrokes sent.'
        GLib.timeout_add(10, answer, Gtk.ResponseType.ACCEPT)
        window.action.clicked()
        until(lambda: not window.busy)
        transfer.assert_called_once_with(GO, 'type', b'local item')
        window.mode.set_active_id('type-staged')
        until(lambda: window.destination.get_active() == 2)
        GLib.timeout_add(10, answer, Gtk.ResponseType.ACCEPT)
        window.action.clicked()
        until(lambda: not window.busy)
        transfer.assert_called_with(GO, 'type-staged')
        assert sp.check_output(['wl-paste', '-n']) == b'local item'
        window.mode.set_active_id('from-kvm')
        until(lambda: window.destination.get_active() == 2)
        transfer.return_value = TEXT
        window.action.clicked()
        until(lambda: not window.busy)
        transfer.assert_called_with(GO, 'get')
        assert sp.check_output(['wl-paste', '-n']) == TEXT
        window.destroy()


if __name__ == '__main__':
    if sys.argv[1:] == ['--exercise']:
        exercise()
    else:
        unittest.main()
