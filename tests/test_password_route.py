"""Exercise optional local profile routing without a viewer, SDK or fleet connection."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import receiver

HOST = 'desk.example.test'
TOKEN = 'a' * 32
WINDOW = {'id': TOKEN, 'app': 'ExampleClient', 'title': 'Private title'}
PROFILE = 'Example Login'


class PasswordRoute(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=root))
        self.path = Path(root) / 'screenferry/passwords.json'
        self.path.parent.mkdir()
        self.route = dict(host=HOST, workspace='desk', app='exampleclient', profile=PROFILE, provider='1password')
        self.config = dict(targets=[self.route])
        self.save()
        self.enterContext(patch.object(receiver.os, 'access', return_value=True))
        self.fleet = self.enterContext(patch('fleet_client.Tailnet'))
        self.windows = self.fleet.return_value.app_windows
        self.windows.return_value = [WINDOW]
        self.view = self.enterContext(patch.object(receiver, '_fleet_view'))

    def save(self):
        self.path.write_text(json.dumps(self.config))
        self.path.chmod(0o600)

    def connect(self, target='windows', keyboard=True, mouse=False, show=False):
        self.view.reset_mock()
        receiver.connect_app(HOST, 'desk', target, TOKEN, keyboard, mouse, threading.Event(), None, show=show)
        self.view.assert_called_once()
        return self.view.call_args.args[2]

    def test_only_local_provider_and_name_reach_viewer_for_selected_process(self):
        self.windows.return_value = [dict(WINDOW, id='c' * 32, app='Other'), WINDOW]
        self.assertEqual(self.connect(), [str(receiver.VIEWER), f'Windows app on {HOST} — Screenferry',
                                          '--fleet', '1', '--baton', '--password-profile', '1password', PROFILE])
        self.assertEqual(self.fleet.call_args_list, [call(HOST, 'desk', 'windows')] * 2)
        self.windows.assert_called_once_with()
        self.fleet.return_value.channel.assert_called_once_with('APPS3', TOKEN, '1')

    def test_distinct_apps_can_select_different_providers(self):
        self.config['targets'].append(dict(self.route, app='Other', provider='example-2'))
        self.save()
        self.windows.return_value = [dict(WINDOW, app='Other')]
        self.assertEqual(self.connect()[-3:], ['--password-profile', 'example-2', PROFILE])

    def test_provider_required_unique_and_not_a_path(self):
        self.config['targets'].append(dict(self.route, provider='another'))
        self.save()
        self.assertNotIn('--password-profile', self.connect())
        self.config['targets'].pop()
        del self.route['provider']
        self.save()
        self.assertNotIn('--password-profile', self.connect())
        for provider in ('', '../name', '/bin/example', 'a/b', 'a.b', '-arg', 'Other', 'a' * 33, None):
            self.route['provider'] = provider
            self.save()
            self.assertNotIn('--password-profile', self.connect())
        self.windows.assert_not_called()

    def test_no_lookup_without_keyboard_windows_baton(self):
        for kwargs in (dict(target='macos'), dict(keyboard=False, mouse=True),
                       dict(keyboard=False), dict(keyboard=False, show=True)):
            with self.subTest(**kwargs):
                self.assertNotIn('--password-profile', self.connect(**kwargs))
        with patch('fleet_apps.guest_command'), patch.object(receiver, '_ssh_view') as ssh:
            receiver.connect_app(HOST, None, 'windows', TOKEN, True, True, threading.Event(), None)
            self.assertNotIn('--password-profile', ssh.call_args.args[1])
        self.windows.assert_not_called()

    def test_exact_destination_required_before_lookup(self):
        for changes in (dict(host=HOST.upper()), dict(workspace='Desk')):
            self.config['targets'] = [dict(self.route, **changes)]
            self.save()
            self.assertNotIn('--password-profile', self.connect())
        self.path.unlink()
        self.assertNotIn('--password-profile', self.connect())
        self.windows.assert_not_called()

    def test_ambiguous_mapping_or_invalid_profile_suppresses_lookup(self):
        self.config['targets'].append(dict(self.route, app='ExampleClient'))
        self.save()
        self.assertNotIn('--password-profile', self.connect())
        self.config['targets'].pop()
        for name in ('', '--option', 'a' * 25, 'Name\n', 'Náme'):
            self.route['profile'] = name
            self.save()
            self.assertNotIn('--password-profile', self.connect())
        self.windows.assert_not_called()

    def test_untrusted_or_invalid_file_cannot_enable_profile(self):
        with patch.object(receiver.os, 'getuid', return_value=os.getuid() + 1):
            self.assertNotIn('--password-profile', self.connect())
        self.path.chmod(0o644)
        self.assertNotIn('--password-profile', self.connect())
        self.path.chmod(0o600)
        raw = json.dumps(self.config)
        for invalid in ('{', '{"targets": [],' + raw[1:], ' ' * 65536 + raw):
            self.path.write_text(invalid)
            self.assertNotIn('--password-profile', self.connect())
        self.save()
        saved = self.path.rename(self.path.with_suffix('.saved'))
        self.path.symlink_to(saved)
        self.assertNotIn('--password-profile', self.connect())
        self.windows.assert_not_called()

    def test_no_profile_on_discovery_failure_missing_wrong_or_duplicate_window(self):
        wrong = dict(WINDOW, app='Other', title=WINDOW['app'])
        another = dict(WINDOW, id='c' * 32)
        for result in ([another], [wrong, another], [WINDOW, wrong], [WINDOW, WINDOW],
                       PermissionError(), RuntimeError(), ValueError()):
            with self.subTest(result=result):
                self.windows.side_effect = [result]
                self.assertNotIn('--password-profile', self.connect())
