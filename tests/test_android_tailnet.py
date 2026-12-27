"""Exercise the Android network path without an Android device or a live tailnet."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import select
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import aux_channels
import fleet_opus
from fleet_config import Config
from fleet_service import Service


@unittest.skipUnless(all(shutil.which(cmd) for cmd in ('java', 'javac', 'openssl')), 'JDK and openssl required')
class AndroidTailnetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        subprocess.run(['javac', '--release', '8', '-d', cls.work, ROOT / 'android/Tailnet.java',
                        ROOT / 'android/GuestWindows.java', ROOT / 'android/ViewerWire.java',
                        ROOT / 'android/FrameFeedback.java', ROOT / 'android/FleetInput.java',
                        ROOT / 'android/MediaWire.java', ROOT / 'android/InputWire.java',
                        ROOT / 'tests/AndroidTailnetHarness.java'], check=True)

    @contextlib.contextmanager
    def client(self, mode, *, interactive=False, asynchronous=False):
        name = '*.lab.ts.net' if mode.endswith('wildcard') else 'demo.lab.ts.net'
        cert, key = self.work / 'cert.pem', self.work / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                        '-nodes', '-days', '1', '-keyout', key, '-out', cert, '-subj', '/CN=synthetic',
                        '-addext', 'subjectAltName=DNS:' + name], check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        # The client aborts a rejected TLS peer immediately. Don't race its
        # close with server-side session ticket writes after the handshake.
        context.num_tickets = 0
        context.load_cert_chain(cert, key)
        with socket.create_server(('127.0.0.1', 0)) as server:
            server.settimeout(6)

            def accept():
                peer, _ = server.accept()
                peer.settimeout(5)
                return context.wrap_socket(peer, server_side=True)

            with subprocess.Popen(['java', '-ea', '-cp', self.work, 'dev.daylight.display.AndroidTailnetHarness',
                                   cert, str(server.getsockname()[1]), mode],
                                  env=dict(os.environ, TEST_PYTHON=sys.executable, PYTHONPATH=str(ROOT / 'host')),
                                  stdin=subprocess.PIPE if interactive else None) as proc:
                try:
                    if asynchronous:
                        server.setblocking(False)
                        yield server, context, proc
                    else:
                        yield (accept, proc.stdin) if interactive else accept
                    self.assertEqual(proc.wait(timeout=6), 0)
                    if mode.startswith('apps:'):
                        self.assertFalse(select.select([server], [], [], 0)[0], 'Unexpected fallback or retry')
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_dns_timeout_cancellation_late_answer_and_recovery(self):
        subprocess.run(['java', '-ea', '-cp', self.work, 'dev.daylight.display.AndroidTailnetHarness', 'lookup'],
                       check=True, timeout=5)

    def test_workspace_links_allow_only_view_only_prefill(self):
        subprocess.run(['java', '-ea', '-cp', self.work, 'dev.daylight.display.AndroidTailnetHarness', 'workspace'],
                       check=True, timeout=5)

    def test_sfi2_view_only_denial_focus_loss_and_revocation(self):
        subprocess.run(['java', '-ea', '-cp', self.work, 'dev.daylight.display.AndroidTailnetHarness', 'input'],
                       check=True, timeout=5)

    def test_linux_and_windows_ask_only_for_selected_input(self):
        for mode, roles in [('linux', 'display'), ('keyboard', 'display,keyboard'), ('pointer', 'display,mouse'),
                            ('windows', 'display,keyboard,mouse')]:
            target = 'windows' if mode == 'windows' else 'linux'
            with self.subTest(mode=mode), self.client(mode) as accept:
                self.exercise_display(accept, target, roles)

    def test_resume_is_a_linux_display_option_independent_of_input(self):
        for mode, suffix in [('linux', ''), ('keyboard', ',keyboard'), ('pointer', ',mouse'),
                             ('both', ',keyboard,mouse')]:
            with self.subTest(mode=mode), self.client('resume:' + mode) as accept:
                self.exercise_display(accept, 'linux', 'display,resume' + suffix)

    def test_windows_resume_refused_before_connect(self):
        with self.client('resume:windows'):
            pass  # No server handshake: a connection attempt would block the client.

    def test_viewer_display_ticket_framing_single_use_and_pointer_grant(self):
        for mode, target, roles in [('windows', 'windows', 'display,keyboard,mouse'),
                                    ('linux', 'linux', 'display'), ('pointer', 'linux', 'display,mouse')]:
            with self.subTest(mode=mode), self.client('viewer:' + mode) as accept:
                self.exercise_display(accept, target, roles, viewer=mode)

    def viewer_requests(self, accept, target, mode, video, data):
        with accept() as lane, lane.makefile('rb') as stream:
            self.assertEqual(stream.readline(), f'TAILNET VIEWER1 desk {target} '.encode() + b'c'*32 + b'\n')
            if mode == 'pointer':
                lane.sendall(b'DENIED\n')
                self.assertEqual(stream.read(1), b'')
            else:
                lane.sendall(b'OK\n')

                def block():
                    size, = struct.unpack('>I', stream.read(4))
                    return stream.read(size)

                def send(body):
                    lane.sendall(struct.pack('>I', len(body)) + body)
                    return json.loads(block())

                def capture():
                    meta = send(b'{"op":"screenshot"}')
                    self.assertEqual((meta['width'], meta['height'], meta['clickable']), (3, 2, mode == 'windows'))
                    self.assertRegex(meta['screenshot_id'], r'^[a-zA-Z0-9]{1,128}$')
                    image = block()
                    self.assertEqual(image[:8], b'\x89PNG\r\n\x1a\n')
                    self.assertEqual(struct.unpack('>II', image[16:24]), (3, 2))
                    return meta['screenshot_id']

                def click(token, x=1, y=1):
                    return send(json.dumps(dict(x=x, y=y, screenshot_id=token, op='click')).encode())

                old, current = capture(), capture()
                self.assertIn('error', click(old))
                self.assertIn('error', click(current, 3))
                self.assertIn('error', click(current))
                current = capture()
                for x in (1.0, '1', True, 1 << 32):
                    self.assertIn('error', click(current, x))
                duplicate = '{"op":"click","x":0,"x":1,"y":1,"screenshot_id":"' + current + '"}'
                self.assertIn('error', send(duplicate.encode()))
                if mode == 'windows':
                    self.assertEqual(click(current), {'ok': True})
                else:
                    self.assertIn('error', click(current))
                self.assertIn('error', click(current))
                if mode == 'linux':
                    lane.sendall(struct.pack('>I', 1025))
                    self.assertIn('error', json.loads(block()))
                    self.assertEqual(stream.read(1), b'')
            video.sendall(b'*')
            if mode == 'windows':
                self.assertEqual(data.read(14), b''.join(struct.pack('>BHHH', action, 32768, 65535, 0)
                                                        for action in (1, 2)))
            self.assertEqual(data.read(1), b'+')
            self.assertEqual(stream.read(1), b'')  # An idle lane closes with DATA.

    def exercise_display(self, accept, target, roles, viewer=None):
        with accept() as control, control.makefile('rb') as lines:
            self.assertEqual(lines.readline(), f'TAILNET CONTROL desk {target} {roles}\n'.encode())
            control.sendall(b'PROBE ' + b'a'*32 + b'\n')
            with accept() as probe, probe.makefile('rb') as stream:
                self.assertEqual(stream.readline(), f'TAILNET DATA desk {target} '.encode() + b'a'*32 + b'\n')
                probe.sendall(b'PROOF ' + b'b'*32 + b'\n')
                self.assertEqual(lines.readline(), b'PROOF ' + b'b'*32 + b'\n')
                control.sendall(b'READY\n')
            self.assertEqual(lines.readline(), b'REQUEST\n')
            control.sendall(b'START ' + b'c'*32 + b'\n')
            with accept() as video, video.makefile('rb') as data:
                self.assertEqual(data.readline(), f'TAILNET DATA desk {target} '.encode() + b'c'*32 + b'\n')
                video.sendall(b'OK\nDCS6')
                self.assertEqual(data.read(5), b'\x06\x05\x00\x03\x00')
                if viewer:
                    self.viewer_requests(accept, target, viewer, video, data)
                self.assertEqual(lines.read(1), b'')

    app_token = b'0123456789abcdef0123456789abcdef'
    windows = (b'[{"app":"Editor","id":"' + b'a' * 32 + b'","title":""},'
               b'{"title":"\\u00dcber \\"notes\\" \\/ \\ud840\\udc00","\\u0061pp":"Text Editor","id":"'
               + app_token + b'"}]\n')

    def window_query(self, accept, target, response):
        with accept() as query, query.makefile('rb') as lines:
            self.assertEqual(lines.readline(), f'TAILNET APPS1 desk:2 {target}\n'.encode())
            query.sendall(response)
            query.unwrap()
            self.assertEqual(lines.read(1), b'')

    @contextlib.contextmanager
    def window_stream(self, accept, target, mask):
        with accept() as video, video.makefile('rb') as data:
            self.assertEqual(data.readline(), f'TAILNET APPS1 desk:2 {target} '.encode() +
                             self.app_token + f' {mask}\n'.encode())
            # No OK, proof or separate display lease before the DCS6 greeting.
            self.assertEqual(data.read(5), b'\x06\x05\x00\x03\x00')
            yield video
            self.assertEqual(data.read(1), b'')

    def test_apps_lookup_refresh_and_selected_window_input_masks(self):
        for target in ('windows', 'macos'):
            with self.subTest(target=target), self.client(f'apps:{target}:empty:open') as accept:
                self.window_query(accept, target, b'[]\n')
                self.window_query(accept, target, self.windows)
                for mask in range(4):
                    with self.window_stream(accept, target, mask) as video:
                        video.sendall(b'DCS6')

    def test_apps_reject_ambiguous_truncated_and_oversize_lists(self):
        def listing(rows):
            return (json.dumps(rows, ensure_ascii=False, separators=(',', ':')) + '\n').encode()

        entries = [dict(id=f'{i:032x}', app='A', title='') for i in range(128)]
        row = listing(entries[:1])
        invalid = [b'DENIED\n', b'ERROR unsupported\n', b'', b'{}\n', b'[]', b'[]\r\n', b'[ ]\n',
                   b'[]\n[]\n', b'[[{}]]\n', b'[null]\n', row[:-2], row[:-2] + b',]\n',
                   row.replace(b'{"id"', b'{"\\u0069d":"x","id"'), row.replace(b'"title"', b'"app"'),
                   row.replace(b'"A"', b'"\xff"'), row.replace(b'"A"', b'"\\ud800"'),
                   row.replace(b'"A"', b'"\\udc00"'), row.replace(b'"A"', b'"\\u0xx0"'),
                   row.replace(b'"A"', b'"\\x41"'), listing([entries[0]] * 2),
                   listing(entries + [dict(entries[0], id='a' * 32)])]
        for change in [dict(id='A' * 32), dict(id='f' * 31), dict(id='0' * 32 + '\n'), dict(id=1),
                       dict(app=''), dict(app='A' * 161), dict(app='a\u009fb'), dict(title='a\x7fb'),
                       dict(title='a\nb'), dict(title=None), dict(title='文' * 513), dict(extra='x')]:
            invalid.append(listing([dict(entries[0], **change)]))

        # Count code points for text fields but bytes (including LF) for the entire reply.
        entries[0].update(app='文' * 160, title='\U00020000' * 512)
        remaining = 65536 - len(listing(entries))
        for entry in entries[1:]:
            entry['title'] = 'x' * min(512, remaining)
            remaining -= len(entry['title'])
        exact = listing(entries)
        self.assertEqual(len(exact), 65536)
        entries[-1]['app'] += 'A'
        invalid.append(listing(entries))
        with self.client('apps:macos:bounds' + ':invalid' * len(invalid)) as accept:
            self.window_query(accept, 'macos', exact)
            for response in invalid:
                with self.subTest(response=response[:90]):
                    self.window_query(accept, 'macos', response)

    def test_apps_wildcard_gets_no_lookup(self):
        with self.client('apps:macos:wildcard') as accept, accept() as query:
            self.assertEqual(query.recv(1), b'')

    def test_apps_stale_window_never_falls_back_to_desktop(self):
        for target in ('windows', 'macos'):
            with self.subTest(target=target), self.client(f'apps:{target}:denied') as accept:
                self.window_query(accept, target, self.windows)
                with self.window_stream(accept, target, 0) as video:
                    video.sendall(b'DENIED\n')

    def test_apps_cancellation_closes_lookup_and_stream(self):
        with self.client('apps:macos:cancel', interactive=True) as (accept, commands):
            with accept() as query, query.makefile('rb') as lines:
                self.assertEqual(lines.readline(), b'TAILNET APPS1 desk:2 macos\n')
                query.sendall(b'[{')
                commands.write(b'stop\n')
                commands.flush()
                self.assertEqual(lines.read(1), b'')
        with self.client('apps:windows:stop', interactive=True) as (accept, commands):
            self.window_query(accept, 'windows', self.windows)
            with self.window_stream(accept, 'windows', 3):
                commands.write(b'stop\n')
                commands.flush()

    first = b'SCREEN aaaaaaaaaaaaaaaa bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb '
    second = b'SCREEN 0123456789abcdef fedcba98765432100123456789abcdef '
    beat = b'\xff' + bytes(6)

    def screen_query(self, accept, target, role, response):
        with accept() as query, query.makefile('rb') as lines:
            suffix = ' mouse' if role == 'mouse' else ''
            self.assertEqual(lines.readline(), f'TAILNET SCREENS1 desk {target}{suffix}\n'.encode())
            query.sendall(response)
            self.assertEqual(lines.read(1), b'')

    @contextlib.contextmanager
    def control_screen(self, accept, target, role, reply):
        head0, head1 = (b'0', b'1') if target == 'windows' else (b'-', b'-')
        self.screen_query(accept, target, role, self.first + head0 + b'\n' + self.second + head1 + b'\nEND\n')
        with accept() as channel, channel.makefile('rb') as data:
            mode = f'KEYBOARD1 desk {target}' if role == 'keyboard' else f'POINTER1 desk {target} mouse'
            self.assertEqual(data.readline(), f'TAILNET {mode} 0123456789abcdef fedcba98765432100123456789abcdef\n'.encode())
            channel.sendall(reply + b'\n')
            yield channel, data

    def test_screen_search_rejects_ambiguous_or_malformed_attachments(self):
        row = self.first + b'-\n'
        invalid = [b'DENIED\n', b'ERROR unsupported\n', row + row, row + self.second.replace(b'0123456789abcdef ',
                   b'aaaaaaaaaaaaaaaa ') + b'-\n', row + self.first.replace(b'a', b'1') + b'-\n',
                   row.replace(b'a', b'A'), row.replace(b'bb', b'b'), self.first + b'0\n', row + b'OK linux\n']
        with self.client('controller:linux:keyboard:empty' + ':invalid' * len(invalid)) as accept:
            self.screen_query(accept, 'linux', 'keyboard', b'END\n')
            for response in invalid:
                with self.subTest(response=response):
                    self.screen_query(accept, 'linux', 'keyboard', response + b'END\n')
        with self.client('controller:windows:mouse:invalid:invalid:invalid') as accept:
            for response in [row, self.first + b'2\n', self.first + b'1\n' + self.second + b'1\n']:
                self.screen_query(accept, 'windows', 'mouse', response + b'END\n')

    def test_foreground_input_pins_each_role_and_releases_on_stop(self):
        records = {'keyboard': [(17, 0, 0, 224), (17, 0, 0, 4), (18, 0, 0, 4)],
                   'mouse': [(1, 42, 7, 0), (0, 32, 26, 0), (10, 32, 26, -16)]}
        for target in ('linux', 'windows'):
            for role, events in records.items():
                with self.subTest(target=target, role=role), self.client(
                        f'controller:{target}:{role}:stop', interactive=True) as (accept, commands):
                    with self.control_screen(accept, target, role, f'OK {target}'.encode()) as (channel, data):
                        self.assertEqual(data.read(7), self.beat)
                        channel.sendall(b'\x06')
                        for event in events:
                            self.assertEqual(data.read(7), struct.pack('!BHHh', *event))
                        self.assertEqual(data.read(7), self.beat)
                        channel.sendall(b'\x06')
                        commands.write(b'stop\n')
                        commands.flush()
                        self.assertEqual(data.read(1), b'')  # No client-side arm, release mask or retry.

    def test_suspended_controller_does_not_send_input_on_the_old_grant(self):
        for role in ('keyboard', 'mouse'):
            with self.subTest(role=role), self.client(f'controller:windows:{role}:slept') as accept:
                with self.control_screen(accept, 'windows', role, b'OK windows') as (_, data):
                    # A heartbeat can win the race with suspend, never a press.
                    self.assertIn(data.read(), (b'', self.beat))

    def test_stale_attachment_and_wrong_grant_never_start_input(self):
        with self.client('controller:windows:mouse:denied:denied:denied') as accept:
            for reply in (b'DENIED', b'OK linux', b'OK windows mouse'):
                with self.subTest(reply=reply), self.control_screen(accept, 'windows', 'mouse', reply) as (_, data):
                    self.assertEqual(data.read(1), b'')

    def test_input_revocation_bad_ack_and_silent_peer_stop_the_lease(self):
        with self.client('controller:linux:keyboard:eof:unexpected:stall') as accept:
            for case in ('eof', 'unexpected', 'stall'):
                with self.subTest(case=case), self.control_screen(accept, 'linux', 'keyboard', b'OK linux') as (channel, data):
                    self.assertEqual(data.read(7), self.beat)
                    if case == 'unexpected':
                        channel.sendall(b'\x07')
                        self.assertEqual(data.read(1), b'')
                    elif case == 'stall':
                        started = time.monotonic()
                        self.assertEqual(data.read(14), self.beat * 2)
                        self.assertEqual(data.read(1), b'')
                        self.assertTrue(2.4 < time.monotonic() - started < 4.5)

    def test_windows_audio_discovery_only_accepts_live_directions(self):
        cases = [('ROLES ' + roles, roles) for roles in ('-', 'mic', 'speaker', 'camera', 'mic,speaker',
                  'mic,camera', 'speaker,camera', 'mic,speaker,camera')]
        cases += [(reply, 'denied') for reply in ('DENIED', 'ERROR unsupported', 'GRANTED 3', 'ROLES ',
                  'ROLES camera,mic', 'ROLES camera,camera', 'ROLES speaker,mic', 'ROLES mic,mic', 'ROLES mic ')]
        self.check_roles('windows', cases)

    def test_linux_media_discovery_requires_one_canonical_reply(self):
        cases = [('ROLES ' + roles, roles) for roles in ('-', 'mic', 'speaker', 'camera', 'mic,speaker',
                  'mic,camera', 'speaker,camera', 'mic,speaker,camera')]
        cases += [(reply, 'denied') for reply in ('DENIED', 'ERROR unsupported', 'GRANTED 3', 'ROLES ',
                  'ROLES camera,mic', 'ROLES camera,camera', 'ROLES mic,', 'ROLES display', 'ROLES mic\r',
                  'ROLES mic\nROLES speaker', 'ROLES -\nx')]
        self.check_roles('linux', cases)

    def check_roles(self, target, cases):
        with self.client('roles:' + target + ':' + ':'.join(expected for _, expected in cases)) as accept:
            for reply, _ in cases:
                with self.subTest(reply=reply), accept() as query, query.makefile('rb') as lines:
                    self.assertEqual(lines.readline(), f'TAILNET MEDIA1 desk {target}\n'.encode())
                    query.sendall((reply + '\n').encode())
                    query.unwrap()
                    self.assertEqual(lines.read(1), b'')

    def test_windows_audio_discovery_rejects_wildcard(self):
        with self.client('roles:windows:wildcard') as accept, accept() as query:
            self.assertEqual(query.recv(1), b'')

    def test_windows_stale_selection_does_not_retry_linux(self):
        with self.client('media:windows:denied') as accept:
            with accept() as query, query.makefile('rb') as lines:
                self.assertEqual(lines.readline(), b'TAILNET MEDIA1 desk windows\n')
                query.sendall(b'ROLES mic\n')
                query.unwrap()
                self.assertEqual(lines.read(1), b'')
            with accept() as control, control.makefile('rb') as lines:
                self.assertEqual(lines.readline(), b'TAILNET MEDIA1 desk windows mic\n')
                control.sendall(b'DENIED\n')
                self.assertEqual(lines.read(1), b'')

    def test_camera_real_service_demand_and_codec(self):
        from tests.test_fleet_tailnet import loopback_camera

        async def run(mode):
            pin, output = loopback_camera(self)
            changes = iter((False, True, False, True))
            pin.update(width=640, height=360, fps=24, demand_check=lambda: next(changes, False))
            config = Config(dict(address='100.80.0.7', workspace='desk', admission='tailnet',
                                 windows=dict(host='unused', domain='guest'), camera=pin), self.work)
            service = Service(config)
            service._identity = ('host', 'demo.lab.ts.net')
            frames = []
            consume = service.media._aux.consume

            async def record(binding, stamp, payload):
                frames.append((binding, stamp))
                await consume(binding, stamp, payload)

            service.media._aux.consume = record
            with (patch('fleet_tailnet.identify', return_value='a' * 16),
                  self.client('camera:' + mode, asynchronous=True) as (sock, ctx, proc)):
                try:
                    async with await asyncio.start_server(service.incoming, sock=sock, ssl=ctx):
                        self.assertEqual(await asyncio.to_thread(proc.wait, 6), 0)
                finally:
                    await service.close()
            self.assertEqual([stamp for _, stamp in frames], [30000002, 60000006])
            for binding, _ in frames:
                self.assertTrue(binding.negotiate)
                self.assertEqual(binding.offer_hevc, mode == 'hevc')
            self.assertEqual(sum(args[0][0] == bytes(range(12)) for args in output.return_value.write.call_args_list), 2)

        for mode in ('hevc', 'h264'):
            with self.subTest(mode=mode):
                asyncio.run(run(mode))

    def test_camera_without_demand_and_invalid_negotiation(self):
        for mode, reply in [('always', b'cam=640x360@24'), ('always', b'cam=640x360@24\nDEMAND 1'),
                            ('invalid', b'hevc cam=640x360@24'), ('invalid', b'cam=641x360@24'),
                            ('invalid', b'cam=1920x1920@24'), ('invalid', b'cam=640x360@61'),
                            ('invalid', b'cam=640x360@24\nDEMAND 2')]:
            with self.subTest(reply=reply), self.client('camera:' + mode) as accept, accept() as control:
                self.assertEqual(control.makefile('rb').readline(), b'TAILNET MEDIA1 desk windows camera\n')
                control.sendall(b'GRANTED 17\n')
                with accept() as lane:
                    self.assertEqual(lane.makefile('rb').readline(), b'TAILNET AUX1 desk windows 17 camera cam\n')
                    lane.sendall(b'AUX1 OK ' + reply + b'\n')
                    self.assertEqual(lane.recv(1), b'')

    @unittest.skipUnless(fleet_opus.available(), 'libopus required')
    def test_opus_real_aux_channels_and_pcm_fallback(self):
        async def run(mode):
            received, requests = [], []
            sent = False
            complete = asyncio.Event()

            async def consume(binding, stamp, pcm):
                received.append((stamp, pcm))
                if len(received) == 2:
                    complete.set()

            async def produce(binding):
                nonlocal sent
                if sent:
                    await asyncio.Future()
                sent = True
                return 20000, bytes(1920)

            aux = aux_channels.AuxChannels(None, lambda _: time.monotonic() + 5, consume, produce, lambda _: None)

            async def serve(reader, writer):
                line = await reader.readline()
                requests.append(line)
                if line.startswith(b'TAILNET MEDIA1 '):
                    writer.write(b'GRANTED 17\n')
                    await complete.wait()
                    writer.write(b'X')
                    await reader.read()
                    writer.close()
                else:
                    parts = line.decode('ascii').split()
                    binding = aux_channels.Binding.from_lane(parts[2], 'phone', int(parts[4]), *parts[5:])
                    await aux.serve_verified(reader, writer, binding)

            with (patch('fleet_opus.available', return_value=mode == 'accepted'),
                  self.client('opus:' + mode, asynchronous=True) as (sock, ctx, proc)):
                async with await asyncio.start_server(serve, sock=sock, ssl=ctx):
                    self.assertEqual(await asyncio.to_thread(proc.wait, 6), 0)
            self.assertEqual(requests, [b'TAILNET MEDIA1 desk linux mic,speaker\n',
                                        b'TAILNET AUX1 desk linux 17 mic opus\n',
                                        b'TAILNET AUX1 desk linux 17 speaker opus\n'])
            self.assertEqual([us for us, _ in received], [20000, 40000])
            self.assertEqual(len(received[0][1]), 1920)
            self.assertNotEqual(received[0][1], bytes(1920))
            if mode == 'fallback':
                self.assertEqual(received[0][1], b'Z' * 1920)
                self.assertEqual(received[1][1], bytes(1920))

        for mode in ('accepted', 'fallback'):
            with self.subTest(mode=mode):
                asyncio.run(run(mode))

    def test_media_standalone_each_selection_and_mute(self):
        audio = ('mic', 'speaker', 'mic,speaker')
        linux = audio + ('camera', 'mic,camera', 'speaker,camera', 'mic,speaker,camera')
        for target, roles in [('linux', r) for r in linux] + [('windows', r) for r in audio]:
            mode = 'media:' + target + ':' + roles
            with self.subTest(mode=mode), self.client(mode) as accept, contextlib.ExitStack() as stack:
                control = stack.enter_context(accept())
                lines = stack.enter_context(control.makefile('rb'))
                self.assertEqual(lines.readline(), f'TAILNET MEDIA1 desk {target} {roles}\n'.encode())
                control.sendall(b'GRANTED 4294967297\n')
                lanes = {}
                for role in ('mic', 'camera', 'speaker'):
                    if role not in roles:
                        continue
                    channel = stack.enter_context(accept())
                    stream = stack.enter_context(channel.makefile('rb'))
                    lane = 'camera cam' if role == 'camera' else role
                    self.assertEqual(stream.readline(), f'TAILNET AUX1 desk {target} 4294967297 {lane}\n'.encode())
                    channel.sendall(b'AUX1 OK\n')
                    lanes[role] = stream
                    if role == 'speaker':
                        for stamp, sample in ((100000, 0x33), (120000, 0x44), (200000, 0x55),
                                              (220000, 0x66), (220000, 0x77)):
                            channel.sendall(struct.pack('!QI', stamp, 1920) + bytes([sample]) * 1920)
                if len(lanes) == (2 if target == 'windows' else 3):
                    self.exercise_display(accept, target, 'display')
                if 'mic' in lanes:
                    for stamp, sample in ((240000, b'Z'), (300000, b'\0'), (380000, b'\0'), (400000, b'k')):
                        self.assertEqual(lanes['mic'].read(12), struct.pack('!QI', stamp, 1920))
                        self.assertEqual(lanes['mic'].read(1920), sample * 1920)
                if 'camera' in lanes:
                    pictures = [(780000, 0x65), (1090000, 0x65), (1180000, 0x41)]
                    if roles == 'camera':
                        pictures.append((1200000, 0x41))  # Deadline elapsed inside this write.
                    for stamp, nal in pictures:
                        self.assertEqual(lanes['camera'].read(18),
                                         struct.pack('!QI', stamp, 6) + b'\0\0\0\1' + bytes([nal, 0x80]))
                control.sendall(b'X')
                self.assertEqual(lines.read(1), b'')
                for role in ('mic', 'camera'):
                    if role in lanes:
                        self.assertEqual(lanes[role].read(1), b'')

    def test_sleep_during_grant_startup_and_active_media(self):
        for mode in ('mic:late-grant', 'mic:late-ready', 'mic,speaker,camera:wake'):
            roles = mode.split(':')[0]
            with self.subTest(mode=mode), self.client('media:' + mode) as accept, contextlib.ExitStack() as stack:
                control = stack.enter_context(accept())
                lines = stack.enter_context(control.makefile('rb'))
                self.assertEqual(lines.readline(), f'TAILNET MEDIA1 desk linux {roles}\n'.encode())
                control.sendall(b'GRANTED 3\n')
                outgoing = []
                if mode != 'mic:late-grant':
                    for role in ('mic', 'camera', 'speaker'):
                        if role not in roles:
                            continue
                        lane = stack.enter_context(accept())
                        stream = stack.enter_context(lane.makefile('rb'))
                        option = ' cam' if role == 'camera' else ''
                        self.assertEqual(stream.readline(), f'TAILNET AUX1 desk linux 3 {role}{option}\n'.encode())
                        if role == 'speaker':
                            lane.sendall(b'AUX1 OK\n' + struct.pack('!QI', 100000, 1920) + b'Z' * 1920)
                        else:
                            lane.sendall(b'AUX1 OK\n')
                            outgoing.append(stream)
                self.assertEqual(lines.read(1), b'')
                for stream in outgoing:
                    self.assertEqual(stream.read(1), b'')

    def test_mic_expiry_before_first_frame_after_progress_and_during_write(self):
        for mode, stamp in (('startup', None), ('stale', 300000), ('blocked', 280000)):
            with self.subTest(mode=mode), self.client('media:mic:' + mode) as accept, accept() as control:
                with control.makefile('rb') as lines:
                    self.assertEqual(lines.readline(), b'TAILNET MEDIA1 desk linux mic\n')
                    control.sendall(b'GRANTED 3\n')
                    with accept() as mic, mic.makefile('rb') as stream:
                        self.assertEqual(stream.readline(), b'TAILNET AUX1 desk linux 3 mic\n')
                        mic.sendall(b'AUX1 OK\n')
                        control.sendall(b'X')
                        if stamp is not None:
                            self.assertEqual(stream.read(1932), struct.pack('!QI', stamp, 1920) + b'Z' * 1920)
                        self.assertEqual(stream.read(1), b'')

    def test_speaker_progress_requires_playable_audio_and_a_pinned_route(self):
        # The Java sink supplies a monotonic clock. Keep the TLS lane fed even
        # when every frame is late or the nonblocking write makes no progress.
        for mode, count, step in (('startup', 31, 20000), ('stale', 32, 20000),
                                  ('blocked', 11, 70000), ('removed', 2, 20000)):
            with self.subTest(mode=mode), self.client('media:speaker:' + mode) as accept, accept() as control:
                with control.makefile('rb') as lines:
                    self.assertEqual(lines.readline(), b'TAILNET MEDIA1 desk linux speaker\n')
                    control.sendall(b'GRANTED 3\n')
                    with accept() as speaker, speaker.makefile('rb') as stream:
                        self.assertEqual(stream.readline(), b'TAILNET AUX1 desk linux 3 speaker\n')
                        speaker.sendall(b'AUX1 OK\n')
                        for i in range(count):
                            speaker.sendall(struct.pack('!QI', 100000 + i * step, 1920) + b'\x33' * 1920)
                        control.sendall(b'X')
                        self.assertEqual(lines.read(1), b'')

    def test_partial_media_grant_sends_no_samples(self):
        with self.client('media:denied') as accept, contextlib.ExitStack() as stack:
            with accept() as query, query.makefile('rb') as preview:
                self.assertEqual(preview.readline(), b'TAILNET MEDIA1 desk linux\n')
                query.sendall(b'ROLES mic,speaker,camera\n')
            control = stack.enter_context(accept())
            lines = stack.enter_context(control.makefile('rb'))
            self.assertEqual(lines.readline(), b'TAILNET MEDIA1 desk linux mic,camera\n')
            control.sendall(b'GRANTED 3\n')
            with accept() as mic, mic.makefile('rb') as capture:
                self.assertEqual(capture.readline(), b'TAILNET AUX1 desk linux 3 mic\n')
                mic.sendall(b'AUX1 OK\n')
                with accept() as camera, camera.makefile('rb') as stream:
                    self.assertEqual(stream.readline(), b'TAILNET AUX1 desk linux 3 camera cam\n')
                    camera.sendall(b'DENIED\n')
                    self.assertEqual(capture.read(1), b'')
                    self.assertEqual(lines.read(1), b'')

    def test_declined_control_never_requests_display(self):
        for mode, roles in [('denied', 'display'), ('resume:denied', 'display,resume')]:
            with self.subTest(mode=mode), self.client(mode) as accept, accept() as control, control.makefile('rb') as lines:
                self.assertEqual(lines.readline(), f'TAILNET CONTROL desk linux {roles}\n'.encode())
                control.sendall(b'DENIED\n')
                self.assertEqual(lines.read(1), b'')

    def test_trusted_wildcard_gets_no_workspace_request(self):
        with self.client('wildcard') as accept, accept() as control:
            self.assertEqual(control.recv(1), b'')
