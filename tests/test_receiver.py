from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
import socket
import shutil
import struct
import tempfile
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import clipferry_windows
import receiver


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=root))
        self.mapping = Path(root) / 'screenferry/clipboard.toml'
        self.mapping.parent.mkdir()

    def _route(self):
        self.mapping.write_text('[box]\none="guest"\n')
        return clipferry_windows.clipboard_guest('box', 'one')

    def _actions_channel(self, actions):
        with receiver._viewer_channel(None, actions=actions) as options:
            channel = self.enterContext(socket.socket(fileno=os.dup(int(options['env']['SCREENFERRY_ACTIONS_FD']))))
        channel.settimeout(2)
        return channel

    def test_fit_desktop_runs_only_on_the_pinned_guest_and_returns_only_a_bounded_size(self):
        self._route()
        channel = self._actions_channel(('box', 'one', False, True))
        request = b'D' + struct.pack('>HH', 2560, 1440)
        replies = [(0, b'DESKTOP 1920 1080\n'), (0, b'DESKTOP 5120 1600\r\n'), (1, b'DESKTOP 1920 1080\n'),
                   (0, b'DESKTOP 1920 1080\nextra\n'), (0, b'warning\n'), (0, b'DESKTOP 1921 1080\n'),
                   (0, b'DESKTOP 0 1080\n'), (0, b'DESKTOP 5122 1440\n'), (0, b'DESKTOP 1920 2306\n'),
                   (0, b'DESKTOP 5120 2304\n')]
        outcomes = [subprocess.CompletedProcess([], *reply) for reply in replies]
        outcomes.append(subprocess.TimeoutExpired('ssh', 20))
        with patch.object(subprocess, 'run', side_effect=outcomes) as run:
            for expected in [b'D' + struct.pack('>HH', 1920, 1080), b'D' + struct.pack('>HH', 5120, 1600),
                             *[b'-'] * 9]:
                channel.sendall(request)
                self.assertEqual(channel.recv(5), expected)
        command = run.call_args_list[0].args[0]
        self.assertEqual(command[-2:], ['guest', 'screenferry-accessibility.exe --fit-desktop 2560 1440'])
        self.assertIn('-oBatchMode=yes', command)

    def test_fit_desktop_refuses_bad_sizes_remaps_and_viewers_without_the_permission(self):
        self._route()
        channel = self._actions_channel(('box', 'one', False, True))
        with patch.object(subprocess, 'run') as run:
            for width, height in ((0, 1080), (1920, 0), (1921, 1080), (1920, 1081)):
                channel.sendall(b'D' + struct.pack('>HH', width, height))
                self.assertEqual(channel.recv(5), b'-')
            # A truncated request is an error, not a shorter size.
            channel.sendall(b'D\x07\x80')
            channel.shutdown(socket.SHUT_WR)
            self.assertEqual(channel.recv(5), b'-')
            # 'CC' and 'MM' as sizes must not be replayed as clipboard or media requests.
            for actions in (('box', 'one', True), ('box', 'one', True, False)):
                denied = self._actions_channel(actions)
                with patch.object(receiver, '_send_clipboard') as copy, \
                        patch.object(receiver, '_open_mediaferry') as media:
                    denied.sendall(b'DCCMM')
                    self.assertEqual(denied.recv(5), b'-')
                    denied.shutdown(socket.SHUT_WR)
                    self.assertEqual(denied.recv(5), b'')
                    copy.assert_not_called()
                    media.assert_not_called()
            channel = self._actions_channel(('box', 'one', False, True))
            unmapped = self._actions_channel(('box', 'other', False, True))
            for mapping, peer in (('[box]\none="replacement"\n', channel), ('', channel),
                                  ('[box]\none="guest"\n', unmapped)):
                self.mapping.write_text(mapping)
                peer.sendall(b'D' + struct.pack('>HH', 1920, 1080))
                self.assertEqual(peer.recv(5), b'u')
            run.assert_not_called()

    def test_fit_desktop_is_granted_only_to_the_primary_display_with_the_mouse(self):
        for head, mouse, granted in ((0, True, True), (1, True, False), (0, False, False)):
            with self.subTest(head=head, mouse=mouse), patch.object(receiver, '_ssh_view') as viewer:
                receiver.connect('box', 'one', True, threading.Event(), None, head=head, mouse=mouse,
                                 keyboard=False, clipboard=False)
                self.assertEqual(viewer.call_args.kwargs['actions'], ('box', 'one', False, granted))

    def test_paste_requires_exact_vm_pair_and_safe_guest_name(self):
        self.assertIsNone(clipferry_windows.clipboard_guest('box', 'one'))
        self.assertEqual(list(clipferry_windows.routes()), [])
        self.mapping.write_text('[box]\none="user@inner"\ntwo="-oProxyCommand=invalid"\n'
                                '["fleet.example.ts.net"]\n"desk:1"="other-guest"\n')
        with patch.object(subprocess, 'run') as run:
            self.assertEqual(list(clipferry_windows.routes()), [
                clipferry_windows.Route('box', 'one', 'user@inner'),
                clipferry_windows.Route('fleet.example.ts.net', 'desk:1', 'other-guest')])
            self.assertIsNone(clipferry_windows.clipboard_guest('other', 'one'))
            self.assertIsNone(clipferry_windows.clipboard_guest('box', 'other'))
            self.assertEqual(clipferry_windows.clipboard_guest('box', 'one').alias, 'user@inner')
            with self.assertRaises(ValueError):
                clipferry_windows.clipboard_guest('box', 'two')
            run.assert_not_called()

    def test_missing_or_invalid_mapping_keeps_video_without_falling_back_to_guest_paste(self):
        for config in ('', '[box]\none="-oBad"', '[broken'):
            with self.subTest(config=config), patch.object(receiver, '_ssh_view') as viewer:
                self.mapping.write_text(config)
                events = []
                receiver.connect('box', 'one', True, threading.Event(), None, clipboard=True,
                                 ctrl_v=True, on_paste=events.append)
                self.assertEqual(events, ['unmapped'])
                self.assertIn('--clipferry-ctrl-v', viewer.call_args.args[1])
                self.assertIsNone(viewer.call_args.args[4])
                receiver.connect('box', 'one', True, threading.Event(), None, clipboard=True,
                                 paste_mode='terminal', on_paste=events.append)
                self.assertIn('--clipferry-paste=terminal', viewer.call_args.args[1])
                receiver.connect('box', 'one', True, threading.Event(), None, clipboard=True,
                                 paste_mode='ctrl-alt-v', on_paste=events.append)
                self.assertIn('--clipferry-paste=ctrl-alt-v', viewer.call_args.args[1])
                receiver.connect('box', 'one', True, threading.Event(), None, clipboard=False,
                                 ctrl_v=True, on_paste=events.append)
                self.assertNotIn('--clipferry-ctrl-v', viewer.call_args.args[1])
                self.assertIsNone(viewer.call_args.args[4])
                self.assertEqual(events, ['unmapped', 'unmapped', 'unmapped'])

    def test_paste_requires_successful_ack_and_keeps_unicode_off_argv(self):
        data = '£\n漢字 " ; $(exit)'.encode()
        route = self._route()
        command = receiver.ssh('guest', 'screenferry-accessibility', '--clipboard')
        with patch.object(subprocess, 'run') as run:
            for invalid in (b'', b'x\0y', b'\xff', b'a' * (clipferry_windows.PASTE_LIMIT + 1), 'not bytes'):
                self.assertFalse(clipferry_windows.copy_text(route, invalid))
            run.assert_not_called()
            for code, output in ((0, b''), (1, b'OK\n'), (0, b'other\n')):
                run.return_value = subprocess.CompletedProcess(command, code, output)
                self.assertFalse(clipferry_windows.copy_text(route, data))
            run.return_value = subprocess.CompletedProcess(command, 0, b'OK\r\n')
            self.assertTrue(clipferry_windows.copy_text(route, data))
            self.assertEqual(run.call_args.args, (command,))
            self.assertEqual(run.call_args.kwargs['input'], data)

    def test_clipboard_probe_never_sends_text_or_accepts_an_ambiguous_reply(self):
        route = self._route()
        command = receiver.ssh('guest', 'screenferry-accessibility', '--clipboard-check')
        with patch.object(subprocess, 'run') as run:
            for code, reply, status in [(0, b'READY\r\n', b'r'), (1, b'LOCKED\n', b'l'),
                                        (1, b'BUSY\n', b'b'), (0, b'OK\n', b'u'),
                                        (255, b'READY\n', b'u'), (0, b'READY\nREADY\n', b'u'),
                                        (0, b'READY', b'u'), (0, b'LOCKED\n', b'u')]:
                run.return_value = subprocess.CompletedProcess(command, code, reply)
                self.assertEqual(clipferry_windows.clipboard_status(route), status)
            self.assertEqual(run.call_args.args[0], command)
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('input', run.call_args.kwargs)
            run.side_effect = subprocess.TimeoutExpired(command, 10)
            self.assertEqual(clipferry_windows.clipboard_status(route), b'u')

    def test_ready_route_never_follows_a_remap_or_writes_to_a_revoked_guest(self):
        for replacement in ('[box]\none="other"', '[box]\ntwo="guest"', '[other]\none="guest"',
                            '[box]\none="-oBad"', '[invalid', ''):
            with self.subTest(mapping=replacement), patch.object(subprocess, 'run') as run:
                route = self._route()
                run.return_value = subprocess.CompletedProcess([], 0, b'READY\n')
                self.assertEqual(clipferry_windows.clipboard_status(route), b'r')
                self.mapping.write_text(replacement)
                run.reset_mock()
                self.assertFalse(clipferry_windows.copy_text(route, b'private'))
                self.assertEqual(clipferry_windows.clipboard_status(route), b'u')
                run.assert_not_called()

    def test_rechecking_revokes_previous_readiness_and_requires_a_fresh_ack(self):
        probe = bytes(4)
        send = b'\0\0\0\3one'
        client, server = socket.socketpair()
        route = self._route()
        with client, patch.object(clipferry_windows, 'clipboard_status', side_effect=[b'r', b'l', b'r']), \
                patch.object(clipferry_windows, 'copy_text', return_value=True) as transfer:
            worker = threading.Thread(target=receiver._paste, args=(server, route), daemon=True)
            worker.start()
            client.settimeout(2)
            client.sendall(send + probe + probe + send + probe + send)
            client.shutdown(socket.SHUT_WR)
            with client.makefile('rb') as replies:
                self.assertEqual(replies.read(), b'-rl-r+')
            worker.join(2)
            self.assertFalse(worker.is_alive())
            transfer.assert_called_once_with(route, b'one')

    def test_pull_requires_readiness_and_only_fatal_replies_revoke_it(self):
        route = self._route()
        text = '£\n漢字'.encode()
        probe, pull = bytes(4), b'\xff' * 4
        client, server = socket.socketpair()
        results = [(b'e', None), (b'b', None), (b't', None), (b'r', text), (b'l', None), (b'u', None)]
        with client, patch.object(clipferry_windows, 'clipboard_status', return_value=b'r'), \
                patch.object(clipferry_windows, 'read_clipboard', side_effect=results) as read, \
                patch.object(clipferry_windows, 'copy_text', return_value=True) as send:
            worker = threading.Thread(target=receiver._paste, args=(server, route), daemon=True)
            worker.start()
            client.settimeout(2)
            client.sendall(pull + probe + pull * 3 + b'\0\0\0\3one' + pull * 3 + probe + pull * 2)
            client.shutdown(socket.SHUT_WR)
            with client.makefile('rb') as replies:
                self.assertEqual(replies.read(), b'-r...+<' + len(text).to_bytes(4, 'big') + text + b'l-r--')
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual([call.args for call in read.call_args_list], [(route,)] * len(results))
            send.assert_called_once_with(route, b'one')

    def test_pull_rejects_empty_and_oversized_success_frames(self):
        for text in (b'', b'x' * (clipferry_windows.PASTE_LIMIT + 1)):
            client, server = socket.socketpair()
            with self.subTest(size=len(text)), client, \
                    patch.object(clipferry_windows, 'clipboard_status', return_value=b'r'), \
                    patch.object(clipferry_windows, 'read_clipboard', return_value=(b'r', text)) as read:
                route = self._route()
                worker = threading.Thread(target=receiver._paste, args=(server, route), daemon=True)
                worker.start()
                client.settimeout(2)
                client.sendall(bytes(4) + b'\xff' * 8)
                client.shutdown(socket.SHUT_WR)
                with client.makefile('rb') as replies:
                    self.assertEqual(replies.read(), b'r--')
                worker.join(2)
                self.assertFalse(worker.is_alive())
                read.assert_called_once_with(route)

    def test_check_only_is_not_a_fleet_or_application_input_capability(self):
        with patch.object(clipferry_windows, 'clipboard_guest') as guest, patch('sys.stderr'):
            for args in (['--fleet', '--target', 'windows', 'host', 'vm'],
                         ['--window', '123', '--target', 'windows', 'guest'],
                         ['--desktop', 'host', 'DP-1']):
                with self.assertRaises(SystemExit) as error:
                    receiver.main(['--check-clipboard', *args])
                self.assertEqual(error.exception.code, 2)
            guest.assert_not_called()

    def test_failed_clipboard_preflight_does_not_consume_stdin(self):
        self._route()
        with patch.object(clipferry_windows, 'clipboard_status', return_value=b'l'), patch('sys.stdin') as source:
            with self.assertRaisesRegex(SystemExit, 'screen saver or unlock'):
                receiver.main(['--copy-clipboard', 'box', 'one'])
            source.buffer.read.assert_not_called()

    def test_paste_channel_never_copies_a_truncated_selection(self):
        client, server = socket.socketpair()
        with client, patch.object(clipferry_windows, 'clipboard_status', return_value=b'r'), \
                patch.object(clipferry_windows, 'copy_text', side_effect=[False, True]) as transfer:
            worker = threading.Thread(target=receiver._paste, args=(server, self._route()), daemon=True)
            worker.start()
            client.settimeout(2)
            client.sendall(bytes(4) + b'\0\0\0\3one\0\0\0\3bad' + bytes(4) + b'\0\0\0\3two\0\0\0\3x')
            client.shutdown(socket.SHUT_WR)
            with client.makefile('rb') as replies:
                self.assertEqual(replies.read(), b'r--r+')
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual([call.args[1] for call in transfer.call_args_list], [b'one', b'two'])

    def test_host_cannot_supply_ssh_options_or_shell_syntax(self):
        for host in ('-oProxyCommand=x', 'user@-oPort=22', 'my host', 'host;id', 'A\nB', ''):
            with self.subTest(host=host), self.assertRaises(ValueError):
                receiver.commands(host, 'DP-1', False)

    def test_remote_cannot_return_an_option_path_or_command_as_a_display(self):
        for output in ('--list', 'DP-1; id', '../foo', 'DP-1\nDP-2', None):
            result = subprocess.CompletedProcess([], 0, json.dumps(['DP-1', output]))
            with patch.object(receiver.sp, 'run', return_value=result), self.assertRaises(RuntimeError):
                receiver.displays('user@fleet')
            with self.assertRaises(ValueError):
                receiver.commands('fleet', output, True)

    def test_failed_ssh_never_offers_a_display(self):
        result = subprocess.CompletedProcess([], 255, '["DP-1"]', 'Host key verification failed.')
        with patch.object(receiver.sp, 'run', return_value=result), self.assertRaisesRegex(RuntimeError, 'Host key'):
            receiver.displays('fleet')

    def test_text_clarity_cli_routes_and_conflicts(self):
        fleet = ['--fleet', '--target', 'windows', 'desk.example.ts.net', 'work']
        for route, args in [('connect', ['host', 'vm']), ('connect_fleet', fleet),
                            ('connect_app', [*fleet, '--show', '1' * 32])]:
            with patch.object(receiver, route) as connect:
                receiver.main([*args, '--text-clarity'])
                self.assertTrue(connect.call_args.kwargs['text_clarity'])
                self.assertFalse(connect.call_args.kwargs['low_bandwidth'])
        for args in [['host', 'vm', '--low-bandwidth'], ['--desktop', 'host', 'DP-1'],
                     ['--fleet', 'host', 'desk'], ['--target', 'windows', '--window', '1' * 32, 'host'],
                     [*fleet, '--list-windows'], ['--fleet', '--target', 'macos', '--window', '1' * 32, 'host', 'desk']]:
            with self.subTest(args=args), patch.object(sys, 'stderr'), self.assertRaises(SystemExit) as error:
                receiver.main([*args, '--text-clarity'])
            self.assertEqual(error.exception.code, 2)

    def test_direct_text_clarity_requires_both_probes_and_falls_back_to_hevc(self):
        ok = subprocess.CompletedProcess([], 0)
        hevc = subprocess.CompletedProcess([], 0, b'AVC HEVC\n')
        for probes, selected in [([ok, subprocess.CompletedProcess([], 0, b'AVC AVC444\n')], True),
                                 ([ok, subprocess.CompletedProcess([], 0, b'AVC AVC444\nextra'), ok, hevc], False),
                                 ([subprocess.CompletedProcess([], 1), ok, hevc], False)]:
            remote, local = receiver.commands('host', 'vm', True)
            with patch.dict(os.environ, SCREENFERRY_HEVC='auto'), patch.object(subprocess, 'run', side_effect=probes) as run:
                mode = receiver._ssh_video(remote, local, False, True)
                self.assertEqual(run.call_args_list[0].args[0][-1], '--probe-text-clarity')
                if selected:
                    self.assertEqual(run.call_args.args[0], [*remote[:-1], '.local/bin/screenferry-serve-vm --codecs --text-clarity'])
                self.assertEqual(mode, None if selected else 'auto')
                self.assertEqual('--text-clarity' in local, selected)
                self.assertTrue(remote[-1].endswith(' vm 0 ' + ('--text-clarity' if selected else '--hevc')))

    def test_direct_hevc_requires_local_decoder_and_exact_master_reply(self):
        remote = receiver.vm_command('user@fleet', 'win-1', 1)
        with patch.dict(os.environ, SCREENFERRY_HEVC='auto'):
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)) as run:
                self.assertIsNone(receiver._ssh_hevc(remote))
                self.assertEqual(run.call_count, 1)
            for reply, expected in [(b'AVC\n', None), (b'AVC HEVC\nextra', None), (b'AVC HEVC\n', 'auto')]:
                with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, reply)) as run:
                    self.assertEqual(receiver._ssh_hevc(remote), expected)
                    self.assertEqual(run.call_args.args[0], [*remote[:-1], '.local/bin/screenferry-serve-vm --codecs'])

    def test_low_bandwidth_requires_explicit_server_support_even_without_hevc(self):
        remote = receiver.vm_command('user@fleet', 'win-1', 1)
        with patch.dict(os.environ, SCREENFERRY_HEVC='off'):
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'AVC HEVC\n')):
                with self.assertRaisesRegex(RuntimeError, 'Low bandwidth'):
                    receiver._ssh_hevc(remote, True)
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'AVC LOW\n')) as run:
                self.assertIsNone(receiver._ssh_hevc(remote, True))
                self.assertEqual(run.call_args.args[0][-1], '.local/bin/screenferry-serve-vm --codecs --low-bandwidth')

    def test_cli_selects_vm_head_on_the_duplex_connection(self):
        for args, head in (([], '0'), (['--head', '0'], '0'), (['--head', '1'], '1')):
            with self.subTest(args=args), patch.object(receiver, '_supervise') as session, \
                    patch.object(receiver.os, 'access', return_value=True):
                receiver.main(['user@fleet', 'win-1', *args])
                command = session.call_args.args[0]
                self.assertEqual(command[-2:], ['user@fleet', f'.local/bin/screenferry-serve-vm win-1 {head}'])

    def test_cli_desktop_forbids_even_explicit_head_zero(self):
        with patch.object(receiver, 'connect') as connect:
            receiver.main(['--desktop', 'fleet', 'DP-1'])
            self.assertEqual(connect.call_args.args[:3], ('fleet', 'DP-1', False))
            for head in ('0', '1'):
                with patch('sys.stderr'), self.assertRaises(SystemExit) as error:
                    receiver.main(['--desktop', 'fleet', 'DP-1', '--head', head])
                self.assertEqual(error.exception.code, 2)
            connect.assert_called_once()

    def test_invalid_vm_heads_never_open_a_connection(self):
        for head in ('-1', '2', '01', '+1', '1.0', '1;id', '0 1'):
            with self.subTest(head=head), patch('sys.stderr'), self.assertRaises(SystemExit) as error:
                receiver.main(['fleet', 'guest', '--head', head])
            self.assertEqual(error.exception.code, 2)
        with self.assertRaises(ValueError):
            receiver.commands('fleet', 'DP-1', False, head=1)
        remote, _ = receiver.commands('fleet', 'DP-1', False)
        self.assertEqual(remote[-1], '.local/bin/screenferry-serve DP-1')

    def test_kvm_rejects_non_hosts_and_other_connection_modes(self):
        invalid = ['', 'root@kvm-dbda', '-oPort', 'kvm.local:22', 'kvm;id', 'kvm dbda', 'kvm\n',
                   'kvm..ts.net', 'kvm.-bad.ts.net', 'kvm-', '100.64.0.1', 'a' * 64, '.'.join(['b' * 63] * 4)]
        conflicts = [['guest'], ['--target', 'linux'], ['--list-windows'], ['--window', '123'],
                     ['--head', '0'], ['--desktop'], ['--fleet'], ['--resume'], ['--reconnect'],
                     ['--copy-clipboard'], ['--check-clipboard'], ['--keyboard', '--clipferry-ctrl-v'],
                     ['--keyboard', '--clipferry-paste', 'standard'],
                     ['--view-only', '--keyboard'], ['--view-only', '--mouse']]
        with patch.object(receiver.sp, 'Popen') as spawn, patch('sys.stderr'):
            for args in [[host] for host in invalid] + [['kvm-dbda', *flags] for flags in conflicts]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                    receiver.main(['--kvm', '--', *args] if args == ['-oPort'] else ['--kvm', *args])
                self.assertEqual(error.exception.code, 2)
            spawn.assert_not_called()

    def test_kvm_duplex_uses_only_requested_inputs_and_reports_first_frame_once(self):
        self._children('''
assert os.read(0, 1) == b'V'
os.write(1, b'I')
assert os.read(0, 1) == b'A'
os.write(2, b'READY\\nREADY\\n')
''', '''
os.write(1, b'V')
assert os.read(0, 1) == b'I'
os.write(1, b'A')
signal.pause()
''', kvm=True)
        usb_ready = self.enterContext(patch('kvm_tether.usb_ready', side_effect=[True, False]))
        for flags, mask, inputs in (([], '3', 'keyboard + mouse'), ([], '0', 'view only'),
                                    (['--view-only'], '0', 'view only'), (['--keyboard'], '1', 'keyboard'),
                                    (['--mouse'], '2', 'mouse'), (['--keyboard', '--mouse'], '3', 'keyboard + mouse')):
            host = 'kvm-dbda' if not flags else 'kvm-dbda.tailnet.ts.net'
            with self.subTest(flags=flags), patch('builtins.print') as status, \
                    patch.dict(os.environ, SCREENFERRY_CONTROL_FD='4', SCREENFERRY_PASTE_FD='5', SCREENFERRY_VIEWER_FD='6'):
                receiver.main(['--kvm', host, *flags])
                remote, local = receiver.sp.Popen.call_args_list[-2:]
                self.assertEqual(remote.args[0], ['tailscale', 'ssh', 'root@' + host, '/usr/local/bin/kvmferry serve ' + mask])
                self.assertEqual(local.args[0][2:], ['--kvm', mask])
                self.assertEqual('Ctrl+Alt+V' in local.args[0][1], bool(int(mask) & 1))
                self.assertIn(inputs, local.args[0][1])
                status.assert_called_once_with(f'Connected to KVM ({inputs}) on {host}. F11 toggles full screen.', flush=True)
        self.assertEqual(usb_ready.call_count, 2)

    def test_kvm_transport_cannot_announce_ready_or_hide_its_error(self):
        self._children('signal.pause()', "sys.exit('READY\\nKVM busy')", kvm=True)
        with patch('builtins.print') as status, self.assertRaisesRegex(SystemExit, 'KVM busy'):
            receiver.main(['--kvm', 'kvm-dbda', '--view-only'])
        status.assert_not_called()

    def test_kvm_interrupt_reaps_both_ends(self):
        self._children("os.write(2, b'READY\\n'); signal.pause()", 'signal.pause()', kvm=True)
        with patch('builtins.print', side_effect=KeyboardInterrupt), self.assertRaises(SystemExit) as error:
            receiver.main(['--kvm', 'kvm-dbda', '--view-only'])
        self.assertEqual(error.exception.code, 130)

    def _children(self, viewer, video, master=None, *, kvm=False):
        # Real children, socketpairs and SCM_RIGHTS without an SSH account or SDL.
        spawn = subprocess.Popen
        self.children = []
        self.channels = []
        self.path = None

        def launch(command, **options):
            if kvm:
                self.assertIn(command[0], ('tailscale', str(receiver.VIEWER)))
                self.assertIs(options['stdin'], options['stdout'])
                self.assertFalse(options.get('pass_fds'))
                for key in ('SCREENFERRY_CONTROL_FD', 'SCREENFERRY_PASTE_FD', 'SCREENFERRY_VIEWER_FD',
                            'SCREENFERRY_ACTIONS_FD'):
                    self.assertNotIn(key, options.get('env', os.environ))
                code = video if command[0] == 'tailscale' else viewer
            elif command[0] == 'ssh':
                self.assertEqual(command.count('-S'), 1)
                path = Path(command[command.index('-S') + 1])
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                for option in ('-oClearAllForwardings=yes', '-oForwardAgent=no', '-oForwardX11=no',
                               '-oControlPersist=no', '-oForkAfterAuthentication=no'):
                    self.assertIn(option, command)
                if '-MN' in command:
                    self.assertIsNone(self.path)
                    self.path = path
                    code = master or 's = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); signal.pause()'
                else:
                    self.assertEqual(self.path, path)
                    self.assertIs(options['stdin'], options['stdout'])
                    if self.channels:
                        self.assertIsNotNone(self.channels[-1].returncode)
                    code = video
            else:
                code = viewer
            prelude = 'import os, signal, socket, sys\nsignal.alarm(4)\n'
            child = spawn([sys.executable, '-I', '-c', prelude + code, str(self.path)], **options)
            self.children.append(child)
            if command[0] == 'ssh' and '-MN' not in command:
                self.channels.append(child)
                self.assertEqual(command[-2:], ['user@fleet', '.local/bin/screenferry-serve-vm win-1 1'])
            return child

        self.enterContext(patch.object(receiver, 'VIEWER', Path(sys.executable)))
        self.enterContext(patch.dict(os.environ, SCREENFERRY_HEVC='off', SCREENFERRY_ACTIONS_FD='invalid'))
        self.enterContext(patch.object(receiver.sp, 'Popen', side_effect=launch))
        self.addCleanup(self._check_cleanup, kvm)

    def _check_cleanup(self, kvm):
        if not kvm:
            self.assertFalse(self.path.parent.exists())
        for child in self.children:
            self.assertIsNotNone(child.returncode, f'child {child.pid} was not reaped')
            self.assertTrue(child.stderr.closed)

    def _connect(self, ready=lambda: None, cancel=None):
        receiver.connect('user@fleet', 'win-1', True, cancel or threading.Event(), ready, head=1)

    def test_ssh_vm_one_shot_clipboard_pins_guest_without_enabling_paste_or_media(self):
        self.mapping.write_text('["user@fleet"]\nwin-1="guest"\n')
        route = clipferry_windows.clipboard_guest('user@fleet', 'win-1')
        self._children('''
assert 'SCREENFERRY_PASTE_FD' not in os.environ
actions = socket.socket(fileno=int(os.environ['SCREENFERRY_ACTIONS_FD']))
actions.settimeout(2)
for request, result in [(b'M', b'-'), (b'C', b'+'), (b'C', b'u')]:
    actions.sendall(request)
    assert actions.recv(1) == result
os.write(2, b'READY\\n')
signal.pause()
''', 'signal.pause()')

        def copy(pinned, data):
            self.assertEqual((pinned, data), (route, b'hello'))
            self.mapping.write_text('["user@fleet"]\nwin-1="other-guest"\n')
            return True

        cancel = threading.Event()
        with patch.dict(os.environ, WAYLAND_DISPLAY='test-only'), \
                patch.object(receiver, '_bounded_output', side_effect=[b'text/plain\n', b'hello']), \
                patch.object(receiver, '_open_mediaferry') as media, \
                patch.object(clipferry_windows, 'clipboard_status', return_value=b'r'), \
                patch.object(clipferry_windows, 'copy_text', side_effect=copy) as transfer:
            receiver.connect('user@fleet', 'win-1', True, cancel, cancel.set, head=1, clipboard=False)
            media.assert_not_called()
            transfer.assert_called_once_with(route, b'hello')
        self.assertTrue(cancel.is_set())

    def test_ssh_vm_view_only_cannot_read_clipboard(self):
        self._children('''
actions = socket.socket(fileno=int(os.environ['SCREENFERRY_ACTIONS_FD']))
actions.settimeout(2)
actions.sendall(b'C')
assert actions.recv(1) == b'-'
os.write(2, b'READY\\n')
signal.pause()
''', 'signal.pause()')
        cancel = threading.Event()
        with patch.object(clipferry_windows, 'clipboard_guest') as guest, \
                patch.object(receiver, '_send_clipboard') as transfer:
            receiver.connect('user@fleet', 'win-1', True, cancel, cancel.set,
                             head=1, keyboard=False, mouse=False, clipboard=False)
            guest.assert_not_called()
            transfer.assert_not_called()
        self.assertTrue(cancel.is_set())

    def test_pause_retires_only_video_and_restores_duplex_twice(self):
        self._children('''
control = socket.socket(fileno=int(os.environ['SCREENFERRY_CONTROL_FD']))
assert control.type == socket.SOCK_SEQPACKET
video = socket.socket(fileno=0)
os.close(1)
for turn in range(3):
    video.sendall(bytes([turn]))
    assert video.recv(2) == b'V' + bytes([turn])
    if not turn:
        os.write(2, b'READY\\n')
    if turn == 2:
        break
    control.send(b'P')
    video.shutdown(socket.SHUT_RDWR)
    video.close()
    control.send(b'R')
    message, fds, _, _ = socket.recv_fds(control, 1, 1)
    assert message == b'V'
    video = socket.socket(fileno=fds[0])
''', '''
os.write(1, b'V' + os.read(0, 1))
os.read(0, 1)
''')
        calls = []
        self._connect(lambda: calls.append(True))
        self.assertEqual(calls, [True])
        self.assertEqual(len(self.channels), 3)
        self.assertEqual(len(self.children), 5)

    def test_cancel_reaps_master_viewer_and_link(self):
        self._children("os.write(2, b'READY\\n'); signal.pause()", 'signal.pause()')
        cancel = threading.Event()
        self._connect(cancel.set, cancel)
        self.assertTrue(cancel.is_set())

    def test_early_viewer_close_reaps_link(self):
        self._children('sys.exit(0)', 'signal.pause()')
        self._connect()
        self.assertEqual(len(self.channels), 1)

    def test_lost_control_does_not_leave_running_video(self):
        self._children("os.close(int(os.environ['SCREENFERRY_CONTROL_FD'])); signal.pause()", 'signal.pause()')
        with self.assertRaisesRegex(RuntimeError, 'remote session ended'):
            self._connect()
        self.assertEqual(self.children[-1].returncode, -signal.SIGTERM)

    def test_lost_hidden_master_requests_reconnect_without_old_paste_status(self):
        # The video socket closing means the supervisor processed the pause.
        # Only then drop the master, without asking for another connection.
        self._children('''
control = socket.socket(fileno=int(os.environ['SCREENFERRY_CONTROL_FD']))
os.write(2, b'READY\\nPASTE checking\\nPASTE ready\\n')
control.send(b'P')
assert os.read(0, 1) == b''
os.write(2, b'PASTE paused\\n')
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
signal.pause()
''', 'signal.pause()', '''
s = socket.socket(socket.AF_UNIX)
s.bind(sys.argv[1])
s.listen()
s.accept()
sys.exit('Broken pipe')
''')
        self.mapping.write_text('["user@fleet"]\nwin-1="guest"\n')
        with self.assertRaises(RuntimeError) as result:
            self._connect()
        message = str(result.exception)
        self.assertIn('hidden', message)
        self.assertIn('Connect', message)
        self.assertIn('Broken pipe', message)
        self.assertNotIn('PASTE', message)
        self.assertEqual(len(self.channels), 1)

    def test_diagnostic_ending_in_ready_does_not_signal_first_frame(self):
        self._children("sys.exit('Decoder NOT READY')", 'signal.pause()')
        connected = []
        with self.assertRaisesRegex(RuntimeError, 'Decoder NOT READY'):
            self._connect(lambda: connected.append(True))
        self.assertFalse(connected)

    def test_error_on_resume_reaps_master_and_viewer(self):
        self._children('''
control = socket.socket(fileno=int(os.environ['SCREENFERRY_CONTROL_FD']))
os.write(1, b'A')
assert os.read(0, 1) == b'A'
os.write(2, b'READY\\n')
control.send(b'P')
os.close(0)
os.close(1)
control.send(b'R')
message, fds, _, _ = socket.recv_fds(control, 1, 1)
os.write(fds[0], b'B')
signal.pause()
''', '''
if os.read(0, 1) == b'B':
    sys.exit('Cannot reattach to VM')
os.write(1, b'A')
os.read(0, 1)
''')
        with self.assertRaisesRegex(RuntimeError, 'Cannot reattach to VM'):
            self._connect()
        self.assertEqual(len(self.channels), 2)

    def test_killed_viewer_reports_recovery_before_old_diagnostics(self):
        self._children("os.write(2, b'Renderer warning\\nPASTE ready\\n'); os.kill(os.getpid(), signal.SIGKILL)",
                       'signal.pause()')
        with self.assertRaises(RuntimeError) as result:
            self._connect()
        message = str(result.exception)
        self.assertIn('Connect', message.splitlines()[0])
        self.assertIn('Renderer warning', message)
        self.assertNotIn('PASTE', message)
        self.assertEqual(len(self.channels), 1)

    def test_viewer_failure_reports_cause_and_reaps_link(self):
        self._children("sys.exit('Cannot open SDL')", 'signal.pause()')
        with self.assertRaisesRegex(RuntimeError, 'Cannot open SDL'):
            self._connect()

    def test_master_failure_never_starts_video(self):
        self._children('signal.pause()', 'signal.pause()', "sys.exit('Host key verification failed')")
        with self.assertRaisesRegex(RuntimeError, 'Host key verification failed'):
            self._connect()
        self.assertFalse(self.channels)

    def test_active_link_failure_reports_remote_error(self):
        self._children('signal.pause()', "sys.exit('VM not running')")
        with self.assertRaisesRegex(RuntimeError, 'VM not running'):
            self._connect()

    def test_unexpected_clean_link_eof_is_an_error(self):
        self._children('signal.pause()', 'sys.exit(0)')
        with self.assertRaisesRegex(RuntimeError, 'remote session ended'):
            self._connect()

    def test_only_old_broker_rejection_retries_at_default_quality(self):
        serve = runpy.run_path(str(Path(receiver.__file__).with_name('serve-vm')))
        guest = unittest.mock.Mock()
        guest.UUIDString.return_value = 'test'
        guest.ID.return_value = 1
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp, patch.dict(os.environ, XDG_RUNTIME_DIR=tmp):
            path = Path(tmp) / 'sf-vm-test'
            path.mkdir(mode=0o700)
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener, ThreadPoolExecutor(1) as pool:
                listener.bind(str(path / '1'))
                listener.listen()
                listener.settimeout(2)

                def answer(*responses):
                    requests = []
                    for status in responses:
                        with listener.accept()[0] as conn:
                            data, fds, _, _ = socket.recv_fds(conn, 256, 2)
                            for fd in fds:
                                os.close(fd)
                            self.assertEqual(len(fds), 2)
                            requests.append(data)
                            conn.send(status)
                    return requests

                with ExitStack() as resources:
                    requests = pool.submit(answer, b'Invalid VM display request', b'OK')
                    serve['broker'](guest, resources, 0, 'gpu', 0, 1, text_clarity=True)
                    self.assertEqual(requests.result(), [b'\x21\x00gpu', b'\x01\x00gpu'])
                    requests = pool.submit(answer, b'already connected')
                    with self.assertRaisesRegex(RuntimeError, 'already connected'):
                        serve['broker'](guest, resources, 0, 'gpu', 0, 1, text_clarity=True)
                    self.assertEqual(requests.result(), [b'\x21\x00gpu'])

    def test_only_peer_to_peer_dbus_can_be_opened(self):
        target = runpy.run_path(str(receiver.ROOT / 'host/serve-vm'))['display_target']
        direct = "<graphics type='dbus' p2p='yes'/>"
        other = "<graphics type='spice'/><graphics type='dbus' p2p='no'/>"
        boot = "<video><model type='ramfb'/><alias name='video0'/></video>"
        gpu = "<video><model type='virtio'/><alias name='ua-dynamic-gpu'/></video>"
        xml = "<domain><devices>" + boot + "{}</devices></domain>"
        self.assertEqual(target(xml.format(other + direct + gpu)), (2, 'ua-dynamic-gpu', 0))
        with self.assertRaises(RuntimeError):
            target(xml.format(direct + gpu), 1)
        for devices in (direct, other + gpu, "<graphics type='dbus'/>" + gpu,
                        direct + direct + gpu, direct + gpu + gpu, direct + "<video><model type='virtio'/></video>"):
            with self.subTest(devices=devices), self.assertRaises(RuntimeError):
                target(xml.format(devices))

    def test_logical_heads_select_distinct_virtio_outputs_not_console_order(self):
        target = runpy.run_path(str(receiver.ROOT / 'host/serve-vm'))['display_target']
        xml = "<domain><devices><graphics type='dbus' p2p='yes'/>{}</devices></domain>"
        video = "<video><model type='virtio' heads='{}'/><alias name='{}'/></video>"
        primary, aux = 'ua-screenferry', 'ua-screenferry-aux'
        dual = xml.format(video.format(2, primary))
        self.assertEqual(target(dual, 0), (0, primary, 0))
        self.assertEqual(target(dual, 1), (0, primary, 1))
        split = xml.format(video.format(1, aux) + video.format(1, primary))
        self.assertEqual(target(split, 0), (0, primary, 0))
        self.assertEqual(target(split, 1), (0, aux, 0))
        for devices in (video.format(1, primary), video.format(1, primary) + video.format(1, 'other'),
                        video.format(2, primary) + video.format(1, aux)):
            with self.subTest(devices=devices), self.assertRaises(RuntimeError):
                target(xml.format(devices), 1)

    @unittest.skipUnless(os.getuid() and receiver.VIEWER.is_file() and all(shutil.which(c) for c in
                         ('sway', 'swaymsg', 'wl-copy', 'wl-paste', 'ffmpeg', 'wayland-scanner', 'cc', 'pkg-config')),
                         'Needs built viewer, Sway, wl-clipboard and Wayland development tools')
    def test_viewer_ctrl_c_sets_private_wayland_clipboard_without_stealing_focus(self):
        if __package__:
            from .test_receiver_fleet import eventually, private_desktop, video_frame
        else:
            from test_receiver_fleet import eventually, private_desktop, video_frame
        env = private_desktop(self)
        env['PATH'] += ':' + str(Path(shutil.which('wl-copy')).parent)
        root = Path(env['XDG_RUNTIME_DIR'])
        fixtures = Path(__file__).parent
        protocol = fixtures / 'fleet_input_seat.xml'
        for mode, output in [('client-header', 'fleet_input_seat.h'), ('private-code', 'seat.c')]:
            subprocess.run(['wayland-scanner', mode, protocol, root / output], check=True)
        flags = subprocess.check_output(['pkg-config', '--cflags', '--libs', 'wayland-client', 'xkbcommon']).decode()
        subprocess.run(['cc', '-I', root, fixtures / 'fleet_input_seat.c', root / 'seat.c',
                        *flags.split(), '-o', root / 'keys'], check=True)

        def launch(command, **kwargs):
            process = self.enterContext(subprocess.Popen(command, env=env, **kwargs))
            self.addCleanup(process.terminate)
            return process

        def pair():
            a, b = (self.enterContext(sock) for sock in socket.socketpair())
            a.settimeout(3)
            return a, b

        def focused():
            nodes = [json.loads(subprocess.check_output(['swaymsg', '-t', 'get_tree'], env=env, timeout=2))]
            while nodes:
                node = nodes.pop()
                if node.get('focused'):
                    return node.get('pid')
                nodes.extend(node['nodes'] + node['floating_nodes'])

        keys = launch([root / 'keys'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(keys.stdout.readline(), b'PRIVATE SEAT READY\n')
        picture = struct.pack('>HHff', 640, 360, 1., 1.) + video_frame(env, 'blue')
        # Another ordinary Wayland window, with no clipboard or input grant.
        other, screen = pair()
        target = launch([receiver.VIEWER, 'Linux', '--window', '0'], stdin=screen, stdout=screen,
                        stderr=subprocess.DEVNULL)
        screen.close()
        other.sendall(picture)
        eventually(lambda: focused() == target.pid)
        guest, screen = pair()
        clipboard, client = pair()
        status, report = pair()
        env['SCREENFERRY_PASTE_FD'] = str(client.fileno())
        viewer = launch([receiver.VIEWER, 'Windows', '--dynamic', '1'], stdin=screen, stdout=screen,
                        stderr=report, pass_fds=[client.fileno()])
        report.close()
        screen.close()
        client.close()
        guest.sendall(picture)
        self.assertEqual(clipboard.recv(4, socket.MSG_WAITALL), bytes(4))
        clipboard.sendall(b'r')
        with status.makefile('rb') as events:
            self.assertIn(b'PASTE ready\n', events)
        eventually(lambda: focused() == viewer.pid)
        records = self.enterContext(guest.makefile('rb'))

        def copy(text, destination):
            keys.stdin.write(b'ctrl-c\n')
            keys.stdin.flush()
            for action, code in [(17, 29), (17, 46), (18, 46), (18, 29)]:
                self.assertEqual(records.read(7), struct.pack('>BHHH', action, code, 0, 0))
            if destination is not viewer:
                subprocess.run(['swaymsg', f'[pid={destination.pid}]', 'focus'], env=env,
                               stdout=subprocess.DEVNULL, check=True)
                self.assertEqual(records.read(7), b'\x04' + bytes(6))
            self.assertEqual(clipboard.recv(4, socket.MSG_WAITALL), b'\xff' * 4)
            data = text.encode()
            clipboard.sendall(b'<' + len(data).to_bytes(4, 'big') + data)

            def pasted():
                result = subprocess.run([shutil.which('wl-paste'), '-n', '-t', 'text/plain;charset=utf-8'],
                                        env=env, capture_output=True, timeout=2)
                self.assertEqual(focused(), destination.pid)
                return result.returncode == 0 and result.stdout == data

            eventually(pasted)

        copy('Windows → Linux £ 漢字\n', target)
        subprocess.run(['swaymsg', f'[pid={viewer.pid}]', 'focus'], env=env, stdout=subprocess.DEVNULL, check=True)
        eventually(lambda: focused() == viewer.pid)
        copy('Focused café\n二', viewer)
        # SDL replaced the helper's selection. A zombie would still be listed.
        children = Path(f'/proc/{viewer.pid}/task/{viewer.pid}/children')
        eventually(lambda: not children.read_text().strip())

    def test_viewer_does_not_inhibit_screensaver_idle_or_display_sleep(self):
        viewer = receiver.ROOT / 'build/screenferry-view'
        xml = Path('/usr/share/wayland-protocols/staging/ext-idle-notify/ext-idle-notify-v1.xml')
        if not (viewer.exists() and xml.exists()):
            self.skipTest('Needs built screenferry-view and ext-idle-notify-v1 protocol')
        with tempfile.TemporaryDirectory(prefix='sf-idle-test-') as root:
            tmp = Path(root)
            subprocess.run(['wayland-scanner', 'client-header', str(xml), str(tmp / 'idle.h')], check=True)
            subprocess.run(['wayland-scanner', 'private-code', str(xml), str(tmp / 'idle.c')], check=True)
            (tmp / 'probe.c').write_text(
                '#include <stdio.h>\n#include <stdlib.h>\n#include <string.h>\n#include <time.h>\n'
                '#include <wayland-client.h>\n#include "idle.h"\n'
                'static struct ext_idle_notifier_v1 *notifier; static struct wl_seat *seat; static double t0;\n'
                'static double now_s(void){struct timespec ts;clock_gettime(CLOCK_MONOTONIC,&ts);return ts.tv_sec+ts.tv_nsec*1e-9;}\n'
                'static void idled(void *d,struct ext_idle_notification_v1 *n){(void)d;(void)n;printf("IDLED %.3f\\n",now_s()-t0);fflush(stdout);}\n'
                'static void resumed(void *d,struct ext_idle_notification_v1 *n){(void)d;(void)n;}\n'
                'static const struct ext_idle_notification_v1_listener nl={idled,resumed};\n'
                'static void gadd(void *d,struct wl_registry *r,uint32_t n,const char *i,uint32_t v){(void)d;(void)v;\n'
                ' if(!strcmp(i,ext_idle_notifier_v1_interface.name)) notifier=wl_registry_bind(r,n,&ext_idle_notifier_v1_interface,1);\n'
                ' else if(!strcmp(i,wl_seat_interface.name)&&!seat) seat=wl_registry_bind(r,n,&wl_seat_interface,1);}\n'
                'static void grem(void *d,struct wl_registry *r,uint32_t n){(void)d;(void)r;(void)n;}\n'
                'static const struct wl_registry_listener rl={gadd,grem};\n'
                'int main(int c,char **v){uint32_t ms=c>1?(uint32_t)atoi(v[1]):1200;struct wl_display *d=wl_display_connect(NULL);\n'
                ' if(!d) return 1; struct wl_registry *r=wl_display_get_registry(d); wl_registry_add_listener(r,&rl,NULL);\n'
                ' wl_display_roundtrip(d); if(!notifier||!seat) return 2; t0=now_s();\n'
                ' struct ext_idle_notification_v1 *n=ext_idle_notifier_v1_get_idle_notification(notifier,ms,seat);\n'
                ' ext_idle_notification_v1_add_listener(n,&nl,NULL); wl_display_flush(d);\n'
                ' while(wl_display_dispatch(d)>=0){} return 0;}\n'
            )
            subprocess.run(['cc', '-O2', f'-I{tmp}', str(tmp / 'probe.c'), str(tmp / 'idle.c'),
                            '-lwayland-client', '-o', str(tmp / 'probe')], check=True)
            (tmp / 'driver.py').write_text(
                'import json,os,selectors,socket,struct,subprocess,sys,time\n'
                'viewer,probe_bin,out_path=sys.argv[1:4]\n'
                'def frame(c): return subprocess.check_output(["ffmpeg","-loglevel","error","-f","lavfi","-i",\n'
                ' f"color=c={c}:s=320x240:r=1","-frames:v","1","-c:v","libx264","-tune","zerolatency","-pix_fmt","yuv420p","-f","h264","pipe:1"])\n'
                'f1,f2,f3=frame("red"),frame("green"),frame("blue")\n'
                'def sway_inhibit(name):\n'
                ' tree=json.loads(subprocess.check_output(["swaymsg","-t","get_tree"])); found=[]\n'
                ' def walk(n):\n'
                '  if n.get("name") and name in n["name"]: found.append(n.get("inhibit_idle"))\n'
                '  for c in n.get("nodes",[])+n.get("floating_nodes",[]): walk(c)\n'
                ' walk(tree); return found\n'
                'def wait_idle(p):\n'
                ' sel=selectors.DefaultSelector(); sel.register(p.stdout,selectors.EVENT_READ)\n'
                ' ev=sel.select(timeout=4.0); return p.stdout.readline().strip() if ev else ""\n'
                'res={}\n'
                'p0=subprocess.Popen([probe_bin,"1200"],stdout=subprocess.PIPE,text=True)\n'
                'try: res["baseline"]=wait_idle(p0)\n'
                'finally: p0.terminate(); p0.wait(timeout=5)\n'
                'mon=subprocess.Popen(["dbus-monitor","--session","member=\'Inhibit\'"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)\n'
                'time.sleep(0.15)\n'
                'p1=subprocess.Popen([probe_bin,"1200"],stdout=subprocess.PIPE,text=True)\n'
                'left,right=socket.socketpair()\n'
                'env=dict(os.environ,SDL_VIDEO_ALLOW_SCREENSAVER="0")\n'
                'v=subprocess.Popen([viewer,"IdleTest","--fleet","0"],stdin=right,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env)\n'
                'right.close()\n'
                'try:\n'
                ' assert v.stdout.read(5)[0]==6\n'
                ' left.sendall(struct.pack(">4sHHB",b"DCS6",320,240,100)); assert v.stdout.read(1)==b"Y"\n'
                ' left.sendall(struct.pack(">IQIQ",0,0,len(f1),1000)+f1); assert v.stdout.read(1)==b"R"\n'
                ' for i,fr in enumerate([f2,f3,f1,f2],1):\n'
                '  time.sleep(0.32); left.sendall(struct.pack(">IQ",len(fr),1000+i*400)+fr)\n'
                ' res["inhibit_windowed"]=sway_inhibit("IdleTest")\n'
                ' res["connected"]=wait_idle(p1)\n'
                ' subprocess.run(["swaymsg","[title=\\"IdleTest\\"]","fullscreen","enable"],check=True,stdout=subprocess.DEVNULL)\n'
                ' time.sleep(0.2); res["inhibit_fullscreen"]=sway_inhibit("IdleTest")\n'
                ' subprocess.run(["swaymsg","output","HEADLESS-1","dpms","off"],check=True,stdout=subprocess.DEVNULL)\n'
                ' res["dpms_off"]=[o.get("dpms") for o in json.loads(subprocess.check_output(["swaymsg","-t","get_outputs"]))]\n'
                ' time.sleep(0.25); left.sendall(struct.pack(">IQ",len(f3),5000)+f3); time.sleep(0.15)\n'
                ' subprocess.run(["swaymsg","output","HEADLESS-1","dpms","on"],check=True,stdout=subprocess.DEVNULL)\n'
                ' res["dpms_on"]=[o.get("dpms") for o in json.loads(subprocess.check_output(["swaymsg","-t","get_outputs"]))]\n'
                ' time.sleep(0.25); left.sendall(struct.pack(">IQ",len(f2),6000)+f2); time.sleep(0.2)\n'
                ' res["post_wake_alive"]=(v.poll() is None)\n'
                'finally:\n'
                ' left.close(); v.terminate(); v.wait(timeout=5); p1.terminate(); p1.wait(timeout=5)\n'
                'mon.terminate(); mout,_=mon.communicate(timeout=3)\n'
                'res["dbus_inhibit_calls"]=sum(1 for l in mout.splitlines() if "member=Inhibit" in l)\n'
                'open(out_path,"w").write(json.dumps(res))\n'
            )
            (tmp / 'sway.conf').write_text(
                f'exec /bin/sh -c \'dbus-run-session -- "{sys.executable}" -B "{tmp / "driver.py"}" '
                f'"{viewer}" "{tmp / "probe"}" "{tmp / "res.json"}" >"{tmp / "log"}" 2>&1; swaymsg exit\'\n'
            )
            env = {
                'HOME': root, 'PATH': os.environ['PATH'], 'XDG_RUNTIME_DIR': root, 'LANG': 'C.UTF-8',
                'WLR_BACKENDS': 'headless', 'WLR_RENDERER': 'pixman',
                'SDL_VIDEODRIVER': 'wayland', 'SDL_RENDER_DRIVER': 'software',
            }
            subprocess.run(['sway', '-c', str(tmp / 'sway.conf')], env=env, timeout=25,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            res = json.loads((tmp / 'res.json').read_text())
            self.assertEqual(res['inhibit_windowed'], [False])
            self.assertEqual(res['inhibit_fullscreen'], [False])
            self.assertEqual(res['dbus_inhibit_calls'], 0)
            self.assertTrue(res['baseline'].startswith('IDLED '), res)
            self.assertTrue(res['connected'].startswith('IDLED '), res)
            t_base = float(res['baseline'].split()[1])
            t_conn = float(res['connected'].split()[1])
            self.assertLess(abs(t_conn - t_base), 0.5, res)
            self.assertEqual(res['dpms_off'], [False])
            self.assertEqual(res['dpms_on'], [True])
            self.assertTrue(res['post_wake_alive'])
