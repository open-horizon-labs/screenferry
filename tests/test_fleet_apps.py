"""Loopback TLS, fixture tailscaled and synthetic subprocesses; no genuine SSH."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fleet_tailnet as tailnet
import test_hevc
from test_fleet_vm import HEADER, HELLO, SMALL, packet, record, x264_picture
from fleet_apps import guest_command, launch_command, parse_apps, parse_windows
from fleet_client import Tailnet
from fleet_config import Config


A, B = 'a' * 32, 'b' * 32
ENTRY = dict(id=A, app='Text Editor', title='Über "docs"')
APP = dict(id=B, name='Éditeur "文" & tools')
LAUNCH = 'TAILNET LAUNCH1 desk windows'
WIN = 'screenferry-accessibility.exe'
MAC = '.local/bin/screenferry-serve'
PREFIX = 'TAILNET APPS1 desk '
LIVE = 'TAILNET APPS2 desk windows '
BATON = 'TAILNET APPS3 desk windows '
TAKE = record(26, 0, 0, 1)
BACK = record(26, 0, 0, 0)
SELECT = record(19, 0, 0, 3)
FIT = record(5, 0x8000 | 1920, 1080, 2)
OVERSIZE = record(5, 0x8000 | 4096, 0x8000 | 2304, 2)
FAST = record(5, 0x4641, 0x5354, 3)
CLICK_OFFER = record(6, 0x5346, 0x434b, 3)
CLICK_PROBE = record(5, 0x5346, 0x434b, 3)
CLICK_READY = packet(b'', 0x5346430400000000)
RELEASE = record(4, 0, 0, 0)


def state(value):
    return packet(b'', 0x5346435400 | value)


def grant(epoch, state):
    return packet(b'', 0x5346430300000000 | epoch << 2 | state)


def baton(epoch, action):
    return struct.pack('>BIH', 26, epoch, action)


def echoed(event):
    return packet(b'\0\0\1\x41' + event)


def listing(items):
    return (json.dumps(items, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


class WindowListTests(unittest.TestCase):
    def test_direct_commands_reject_wrong_target_and_untrusted_arguments(self):
        for target, alias, args in [('linux', 'host', []), ('windows', '-Jproxy', []),
                                    ('macos', 'guest', [A, 1]), ('windows', 'guest', [A, '1; whoami']),
                                    ('windows', 'guest', ['document title', '2'])]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                guest_command(target, alias, args)

    def test_launch_command_never_interprets_a_label_mask_or_command(self):
        self.assertEqual(launch_command('user@guest')[-2:], ['user@guest', WIN + ' --list-apps'])
        self.assertEqual(launch_command('guest', B)[-2:], ['guest', f'{WIN} --launch-app {B}'])
        for token in ('', '--list-windows', APP['name'], B.upper(), B + ' 0', B + '\n', B + ';calc', 1):
            with self.subTest(token=token), self.assertRaises(ValueError):
                launch_command('guest', token)
        with self.assertRaises(ValueError):
            launch_command('-Jproxy', B)

    def test_catalog_is_bounded_compact_and_not_a_window_list(self):
        entries = [dict(id=f'{n:032x}', name='Editor') for n in range(2048)]
        entries[0]['name'] = '文' * 256
        self.assertEqual(parse_apps(listing(entries)), entries)
        self.assertEqual(parse_apps(b'[]\n'), [])
        raw = listing([APP])
        for bad in (b'', b'[]', b'[]\r\n', b'[ ]\n', b'[]\n[]\n', b'[null]\n',
                    raw.replace(b'{', b'{"name":"old",'), raw.replace(b'tools', b'\\ud800'),
                    raw.replace(b'tools', b'\xff'), listing([ENTRY]), listing([APP, APP]),
                    listing(entries + [APP]), listing([e | {'name': 'a' * 256} for e in entries])):
            with self.subTest(bad=bad[:50]), self.assertRaises(ValueError):
                parse_apps(bad)
        for change in ({'id': A.upper()}, {'id': A[:-1]}, {'id': None}, {'name': ''}, {'name': None},
                       {'name': 'a' * 257}, {'name': 'a\nb'}, {'name': '\u0080'}, {'path': 'cmd.exe'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_apps(listing([APP | change]))
        with self.assertRaises(ValueError):
            parse_windows(raw)

    def test_bounds_and_unicode(self):
        entries = [dict(id=f'{n:032x}', app='文' * 160, title='') for n in range(128)]
        self.assertEqual(parse_windows(listing(entries[:1])), entries[:1])
        self.assertGreater(len(listing(entries)), 65536)
        with self.assertRaises(ValueError):
            parse_windows(listing(entries))
        entries = [entry | {'app': 'A'} for entry in entries]
        entries[0]['title'] = '文' * 512
        self.assertEqual(parse_windows(listing(entries)), entries)
        with self.assertRaises(ValueError):
            parse_windows(listing(entries + [ENTRY]))
        self.assertEqual(parse_windows(b'[]\n'), [])
        self.assertEqual(parse_windows(listing([ENTRY])), [ENTRY])

    def test_reject_ambiguous_malformed_or_extra_output(self):
        raw = listing([ENTRY])
        for bad in (b'', b'{}\n', b'[null]\n', b'[]', b'[]\r\n', b'[ ]\n', b'[]\n[]\n',
                    b'[' * 2000 + b']' * 2000 + b'\n', raw.replace(b'Text', b'\xff'),
                    raw.replace(b'Text', b'\\ud800'), raw.replace(b'{', b'{"app":"x",'),
                    listing([ENTRY, ENTRY]), listing([{'app': 'missing title', 'id': A}])):
            with self.subTest(bad=bad[:50]), self.assertRaises(ValueError):
                parse_windows(bad)
        for change in ({'id': A.upper()}, {'id': B[:-1]}, {'id': 1}, {'app': ''}, {'app': 'x' * 161},
                       {'app': 'a\u009fb'}, {'title': 'x' * 513}, {'title': None}, {'title': 'a\nb'},
                       {'title': 'a\x7fb'}, {'diagnostics': 'unexpected'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_windows(listing([ENTRY | change]))


# Mark each stream with the actual guest command. Echo guest input as P pictures
# to detect any stray records, including cross-window or pre-opt-in input.
_FIRST_FRAME = f'''import sys
out = sys.stdout.buffer
frame = {SMALL!r} + sys.argv[-1].encode()
out.write({HEADER!r} + len(frame).to_bytes(4, 'big') + (1234).to_bytes(8, 'big') + frame)
out.flush()
'''
_STREAM = _FIRST_FRAME + f'''while data := sys.stdin.buffer.read(7):
    out.write({packet(bytes.fromhex('00000141') + bytes(7))[:-7]!r} + data)
    out.flush()
'''


# Deliberately accept stale handles in the guest. The service must reject
# them even if the accessibility backend would still accept the old action.
_AGENT = '''
import json, sys
if sys.argv[-1] == 'screenferry-accessibility':
    for line in sys.stdin:
        op = json.loads(line)['op']
        print(json.dumps({
            'inspect_window': {'elements':[{'element_id':'control'}], 'truncated':False},
            'screenshot': {'screenshot_id':'before'},
        }.get(op, {'ok':True})), flush=True)
    sys.exit()
''' + _STREAM


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    localapi = tailnet.TailnetTests.localapi
    send = tailnet.TailnetTests.send
    denied = tailnet.TailnetTests.denied
    ready = tailnet.TailnetTests.ready

    async def asyncSetUp(self):
        await tailnet.TailnetTests.asyncSetUp(self)
        self.service.config = Config(self.settings | dict(macos=dict(host='mac', display='Mac-1'),
            applications=dict(windows='windows-guest-ssh', macos='mac-guest')), self.root)
        self.code = _STREAM
        self.children = {}
        spawn = asyncio.create_subprocess_exec

        async def guest(*command, **options):
            if command[0] == Path(sys.executable):
                self.filter_args = command[1:]
                # Simulate the isolated encoder: only framed guest video is
                # forwarded, never the raw marker on the SSH side.
                magic = b'SFBG' if '--text-clarity' in self.filter_args else b'SFNB'
                code = ('import os, sys\n'
                        f'assert sys.stdin.buffer.read(4) == {magic!r}\n'
                        'while data := sys.stdin.buffer.read1(4096): os.write(1, data)')
                proc = await spawn(sys.executable, '-I', '-c', code, **options)
                self.children['encoder'] = proc
                return proc
            proc = await spawn(sys.executable, '-I', '-c', self.code, *command[-2:], **options)
            self.children[command[-2:]] = proc
            return proc

        self.enterContext(patch.object(asyncio, 'create_subprocess_exec', guest))

    async def asyncTearDown(self):
        await self.service.close()
        for proc in self.children.values():
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
                self.fail('Application guest survived service shutdown')

    async def expect(self, reader, data):
        self.assertEqual(await asyncio.wait_for(reader.readexactly(len(data)), 2), data)

    async def handshake(self, reader, writer, alias, command, mask, *, desktop=False, initial=None):
        writer.write(HELLO)
        await self.expect(reader, b'DCS6' + struct.pack('>HHB', 320, 240, 100))
        writer.write(b'Y')
        await self.expect(reader, packet(SMALL + command.encode()))
        writer.write(b'R')
        if initial is not None:
            await self.expect(reader, grant(1, initial))
        if mask:
            await self.expect(reader, packet(b'', 0x5346490200 | mask))
        if desktop:
            await self.expect(reader, packet(b'', 0x5346460100))
        return self.children[alias, command]

    async def app_window(self, token, ip, initial, mask=3):
        view, keys = await self.send(BATON + f'{token} {mask}', ip)
        await self.handshake(view, keys, 'windows-guest-ssh', f'{WIN} --window {token} {mask}',
                             mask, initial=initial)
        return view, keys

    async def take(self, view, keys, epoch=1):
        keys.write(baton(epoch, 1))
        await self.expect(view, grant(epoch + 1, 1))

    async def revoked(self, view, epoch, state, *held_releases):
        # The state packet can interleave with the guest echoes. The guest
        # must see each held input released before the final broker revoke.
        records = [echoed(event) for event in (*held_releases, RELEASE)]
        notice = grant(epoch, state)
        size = sum(map(len, records)) + len(notice)
        received = await asyncio.wait_for(view.readexactly(size), 2)
        self.assertIn(received, [b''.join(records[:i] + [notice] + records[i:])
                                 for i in range(len(records) + 1)])

    async def test_only_windows_app_frames_may_be_wider_than_4096(self):
        picture = packet(await asyncio.to_thread(x264_picture, 5120, 1080))
        path = self.root / 'wide'
        path.write_bytes(struct.pack('>HHff', 5120, 1080, 1, 1) + picture)
        self.code = (f'import sys\nsys.stdout.buffer.write(open({str(path)!r}, "rb").read())\n'
                     'sys.stdout.flush()\nsys.stdin.buffer.read()')

        view, keys = await self.send(PREFIX + f'windows {A} 0')
        keys.write(HELLO)
        await self.expect(view, b'DCS6' + struct.pack('>HHB', 5120, 1080, 100))
        keys.write(b'Y')
        await self.expect(view, picture)
        keys.close()

        view, keys = await self.send(PREFIX + f'macos {A} 0')
        keys.write(HELLO)
        self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')

    async def test_click_replies_require_probe_and_match_only_the_latest_forwarded_down(self):
        accepted = packet(b'', 0x5346430400000002)
        blocked = packet(b'', 0x534643040000ffff)
        fresh = packet(b'', 0x5346430400000006)
        # Delay the first reply until a later press, then repeat both replies.
        self.code = _FIRST_FRAME + f'''while data := sys.stdin.buffer.read(7):
    if data == {CLICK_PROBE!r}:
        out.write({CLICK_READY!r})
    elif data[0] == 8:
        out.write({(accepted + blocked) * 2!r})
    elif data[0] == 1 and data[-1] == 3:
        out.write({fresh!r})
    elif data == {RELEASE!r}:
        out.write({packet(b'', 0x5346430400000004)!r})
    out.write({echoed(bytes(7))[:-7]!r} + data)
    out.flush()
'''
        view, keys = await self.app_window(A, tailnet.PAD, 0)
        left = record(1, 12, 14, 1)
        right = record(8, 20, 16, 32767)
        up = record(2, 12, 14, 0)
        keys.write(CLICK_PROBE + CLICK_OFFER * 2 + SELECT + left)
        await self.expect(view, CLICK_READY + echoed(CLICK_PROBE))
        await self.take(view, keys)
        keys.write(left + baton(2, 2) + left + SELECT + left + left + up + right)
        await self.expect(view, echoed(FAST) + echoed(left) + echoed(up) + blocked + echoed(right))
        # A grant change must invalidate pending presses even on this channel.
        pending = record(1, 12, 14, 2)
        keys.write(pending + up)
        await self.expect(view, echoed(pending) + echoed(up))
        keys.write(baton(2, 0))
        await self.revoked(view, 3, 0, record(9, 12, 14, 0))
        await self.take(view, keys, 3)
        keys.write(baton(4, 2) + SELECT + record(1, 12, 14, 0x8000) + up)
        await self.expect(view, echoed(FAST) + echoed(record(1, 12, 14, 0)) + echoed(up))
        next_press = record(1, 12, 14, 3)
        keys.write(next_press + up)
        await self.expect(view, fresh + echoed(next_press) + echoed(up))

    async def test_click_offer_ignored_without_mouse_and_no_tags_before_ready(self):
        view, keys = await self.app_window(A, tailnet.PAD, 0, 1)
        keys.write(CLICK_OFFER)
        await self.take(view, keys)
        keys.write(baton(2, 2) + CLICK_OFFER + record(19, 0, 0, 1) + record(17, 0, 0, 4))
        await self.expect(view, echoed(FAST) + echoed(record(17, 30, 0, 0)))
        second, mouse = await self.app_window(B, tailnet.PAD, 3)
        mouse.write(CLICK_OFFER)
        await self.expect(second, echoed(CLICK_PROBE))
        await self.take(second, mouse)
        mouse.write(baton(2, 2) + SELECT + CLICK_PROBE + record(1, 1, 2, 42) + record(2, 1, 2, 42))
        await self.expect(second, echoed(FAST) + echoed(record(1, 1, 2, 0)) + echoed(record(2, 1, 2, 0)))

    async def test_only_receipt_capable_local_filter_allows_probe(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='sfenc0:10.1.1.2:1234',
                                     SCREENFERRY_NV12_GUEST='windows-guest-ssh'))
        self.enterContext(patch('fleet_apps._FILTER', Path(sys.executable)))
        self.code = 'import sys; sys.stdout.buffer.write(b"SFNB")\n' + _STREAM
        for supported, token in [(False, A), (True, B)]:
            with patch('fleet_vm._supports', return_value=supported) as probe:
                view, keys = await self.send(BATON + f'{token} 3')
                guest = await self.handshake(view, keys, 'windows-guest-ssh',
                                             f'{WIN} --window-nv12 {token} 3', 3, initial=0)
                probe.assert_awaited_once_with([Path(sys.executable), '--probe-click-receipts'], b'CLICKS')
                await self.take(view, keys)
                keys.write(baton(2, 2) + CLICK_OFFER + SELECT + record(1, 2, 3, 0))
                await self.expect(view, echoed(FAST) + (echoed(CLICK_PROBE) if supported else b'')
                                  + echoed(record(1, 2, 3, 0)))
                keys.close()
                await asyncio.wait_for(guest.wait(), 2)
                await asyncio.wait_for(self.children['encoder'].wait(), 2)

    async def test_window_fit_requires_explicit_valid_size_and_probes_once_per_attachment(self):
        probe = self.enterContext(patch('fleet_vm._supports', side_effect=[True, False]))
        view, keys = await self.app_window(A, tailnet.PAD, 0, 2)
        await self.take(view, keys)
        move = record(0, 120, 90, 0)
        keys.write(baton(2, 2) + record(19, 0, 0, 2) + record(5, 1920, 1080, 2)
                   + record(5, 1920, 0x8000 | 1080, 2) + record(5, 0x8000 | 1920, 1080, 3))
        for w, h in ((318, 240), (320, 238), (5122, 240), (4096, 2306), (321, 240), (320, 241),
                     (4098, 2304), (5120, 1844), (5120, 2160)):
            keys.write(record(5, 0x8000 | w, h, 2) + record(5, 0x8000 | w, 0x8000 | h, 2))
        keys.write(move)
        await self.expect(view, echoed(FAST) + echoed(move))
        probe.assert_not_awaited()

        minimum = record(5, 0x8000 | 320, 240, 2)
        maximum = record(5, 0x8000 | 4096, 2304, 2)
        wide = (record(5, 0x8000 | 5120, 1080, 2) + record(5, 0x8000 | 5120, 0x8000 | 1600, 2))
        keys.write(minimum + maximum + wide + OVERSIZE)
        await self.expect(view, echoed(minimum) + echoed(maximum)
                          + echoed(wide[:7]) + echoed(wide[7:]) + echoed(OVERSIZE))
        self.assertEqual(probe.await_count, 1)
        command, expected = probe.await_args.args
        self.assertEqual(command[-2:], ['windows-guest-ssh', WIN + ' --window-fit'])
        self.assertEqual(expected, b'FIT')

        # A negative reply is also cached, without disabling ordinary input.
        other, peer = await self.app_window(B, tailnet.PAD, 3)
        await self.take(other, peer)
        await self.revoked(view, 3, 3)
        peer.write(baton(2, 2) + SELECT + FIT + OVERSIZE + move)
        await self.expect(other, echoed(FAST) + echoed(move))
        self.assertEqual(probe.await_count, 2)
        await self.take(view, keys, 3)
        keys.write(baton(4, 2) + record(19, 0, 0, 2) + FIT)
        await self.expect(view, echoed(FAST) + echoed(FIT))
        self.assertEqual(probe.await_count, 2)

    async def test_window_fit_needs_current_ack_mouse_selection_and_no_drag_before_probe(self):
        probe = self.enterContext(patch('fleet_vm._supports', return_value=True))
        view, keys = await self.app_window(A, tailnet.PAD, 0)
        await self.take(view, keys)
        waiting, peer = await self.app_window(B, tailnet.PHONE, 3)
        peer.write(baton(1, 2) + SELECT + FIT + OVERSIZE + baton(1, 0))
        await self.expect(waiting, grant(2, 3))
        requests = FIT + OVERSIZE
        keys.write(SELECT + requests + baton(2, 2) + requests + record(19, 0, 0, 1) + requests + SELECT)
        await self.expect(view, echoed(FAST))
        for button in (1, 8):
            down = record(button, 120, 90, 0)
            up = record(button + 1, 120, 90, 0)
            keys.write(down + requests + up)
            await self.expect(view, echoed(down) + echoed(up))
        probe.assert_not_awaited()
        keys.write(FIT + record(19, 0, 0, 0) + requests + SELECT + down + requests + up)
        await self.expect(view, echoed(FIT) + echoed(down) + echoed(up))
        self.assertEqual(probe.await_count, 1)

    async def test_window_fit_cannot_cross_a_baton_handoff_during_probe(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def probe(command, expected):
            started.set()
            await resume.wait()
            return True

        self.enterContext(patch('fleet_vm._supports', side_effect=probe))
        view, keys = await self.app_window(A, tailnet.PAD, 0)
        await self.take(view, keys)
        other, peer = await self.app_window(B, tailnet.PHONE, 3)
        keys.write(baton(2, 2) + SELECT + OVERSIZE)
        await self.expect(view, echoed(FAST))
        await asyncio.wait_for(started.wait(), 2)
        await self.take(other, peer)
        await self.revoked(view, 3, 3)
        resume.set()
        await self.take(view, keys, 3)
        move = record(0, 63, 14, 0)
        keys.write(FIT + baton(4, 2) + FIT + SELECT + move + FIT)
        await self.expect(view, echoed(FAST) + echoed(move) + echoed(FIT))

    async def test_legacy_window_sessions_ignore_fit_even_while_controlling(self):
        probe = self.enterContext(patch('fleet_vm._supports', return_value=True))
        move = record(0, 120, 90, 0)
        view, keys = await self.send(PREFIX + f'windows {A} 3')
        await self.handshake(view, keys, 'windows-guest-ssh', f'{WIN} --window {A} 3', 3)
        keys.write(SELECT + FIT + OVERSIZE + FAST + CLICK_OFFER + CLICK_PROBE + move)
        await self.expect(view, echoed(move))
        keys.write(record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')
        view, keys = await self.show(B)
        keys.write(TAKE + SELECT + FIT + OVERSIZE + FAST + CLICK_OFFER + CLICK_PROBE + move)
        await self.expect(view, state(1) + echoed(move))
        probe.assert_not_awaited()

    async def test_baton_follows_one_explicit_connection_even_on_the_same_device(self):
        first, keys = await self.app_window(A, tailnet.PAD, 0)
        second, mouse = await self.app_window(B, tailnet.PAD, 0, 2)
        other, peer = await self.app_window('c' * 32, tailnet.PHONE, 0)
        down = record(17, 0, 0, 4)
        pressed, released = record(17, 30, 0, 0), record(18, 30, 0, 0)
        click, up = record(1, 120, 90, 0), record(2, 120, 90, 0)
        move = record(0, 100, 200, 0)
        pointer = record(19, 0, 0, 2)
        # Neither an ACK of Watching, activity nor a viewer-supplied FAST
        # selects this window. The first accepted ACK must precede all input.
        keys.write(baton(1, 2) + FAST + SELECT + down + click)
        await self.take(first, keys)
        await self.expect(second, grant(2, 3))
        await self.expect(other, grant(2, 3))
        keys.write(baton(1, 2) + SELECT + move + baton(2, 2) + move + SELECT
                   + FAST + baton(2, 2) + down + click)
        await self.expect(first, echoed(FAST) + echoed(pressed) + echoed(click))
        await self.denied(PREFIX + f'windows {A} 1', tailnet.PHONE)
        await self.denied(LAUNCH + ' ' + A, tailnet.PHONE)

        # Busy is not a grant, even on the same device. A sibling cannot
        # release this window, but a current Take can preempt it.
        mouse.write(baton(2, 2) + pointer + click + baton(2, 0))
        await self.expect(second, grant(3, 3))
        await self.take(second, mouse, 3)
        await self.revoked(first, 3, 3, up, released)
        await self.expect(other, grant(3, 3))
        mouse.write(baton(4, 2) + pointer + down + click)
        await self.expect(second, echoed(FAST) + echoed(click))

        # An old Take aimed at the first window cannot preempt its successor.
        peer.write(baton(2, 1) + SELECT + down + baton(3, 1))
        await self.expect(other, grant(4, 1))
        await self.revoked(second, 5, 3, up)
        await self.expect(first, grant(4, 3))
        # Losing local focus releases held input, not broker ownership.
        peer.write(baton(4, 2) + SELECT + down + record(19, 0, 0, 0) + down + SELECT + click)
        await self.expect(other, echoed(FAST) + echoed(pressed) + echoed(released) + echoed(click))
        peer.write(baton(4, 0))
        await self.revoked(other, 5, 0, up)
        await self.expect(first, grant(5, 0))
        await self.expect(second, grant(6, 0))

        # A new grant on the original channel needs its own ACK and selection.
        await self.take(first, keys, 5)
        keys.write(baton(2, 2) + SELECT + down + baton(6, 2) + down + SELECT + move)
        await self.expect(first, echoed(FAST) + echoed(move))

    async def test_disconnect_releases_held_input_and_sibling_stays_view_only(self):
        log = self.root / 'guest-input'
        self.code = _FIRST_FRAME + f'open({str(log)!r}, "wb").write(sys.stdin.buffer.read())'
        first, owner = await self.app_window(A, tailnet.PAD, 0)
        await self.take(first, owner)
        self.code = _STREAM
        other, peer = await self.app_window(B, tailnet.PAD, 3)
        owner.write(baton(2, 2) + SELECT + record(17, 0, 0, 4) + record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(first.read(), 2), b'')
        self.assertEqual(log.read_bytes(), FAST + record(17, 30, 0, 0) + record(18, 30, 0, 0) + RELEASE)
        await self.expect(other, grant(2, 0))
        peer.write(baton(2, 2) + SELECT + record(1, 50, 40, 0))
        await self.take(other, peer, 2)

    async def test_revocation_does_not_promote_an_idle_peer_or_a_new_viewer(self):
        first, owner = await self.app_window(A, tailnet.PAD, 0)
        await self.take(first, owner)
        owner.write(baton(2, 2))
        await self.expect(first, echoed(FAST))
        other, peer = await self.app_window(B, tailnet.PHONE, 3)
        del self.nodes[tailnet.PAD]
        self.assertEqual(await asyncio.wait_for(first.read(), 2), b'')
        await self.expect(other, grant(2, 0))
        sibling, extra = await self.app_window('d' * 32, tailnet.PHONE, 0)
        click = record(1, 42, 39, 0)
        peer.write(SELECT + click + baton(2, 1))
        await self.expect(other, grant(3, 1))
        await self.expect(sibling, grant(2, 3))
        extra.write(baton(2, 2) + SELECT + click + baton(2, 0))
        await self.expect(sibling, grant(3, 3))

    async def test_only_free_input_attachment_can_restore_a_listed_minimized_window(self):
        seat = self.service.live['windows']
        seat.inventory(listing([ENTRY | {'title': '[Desktop 2] [Minimized] Work'},
                                dict(id=B, title='[Minimized] Notes', app='Notes')]))
        view, keys = await self.send(BATON + A + ' 3', tailnet.PAD)
        await self.handshake(view, keys, 'windows-guest-ssh', f'{WIN} --window {A} 3 --restore', 3, initial=0)
        await self.take(view, keys)
        # Seeing the same inventory isn't permission to restore while another
        # device owns the seat. Agent and passive requests remain non-mutating.
        await self.app_window(B, tailnet.PHONE, 3)
        passive, controls = await self.send(PREFIX + f'windows {B} 0', tailnet.PHONE)
        await self.handshake(passive, controls, 'windows-guest-ssh', f'{WIN} --window {B} 0', 0)
        await self.show(A, tailnet.PHONE, 3)

    async def test_agent_takeover_and_application_baton_are_mutually_exclusive(self):
        self.code = _AGENT
        agent = await self.agent(tailnet.TABLET)
        await agent('inspect_window', window_id='w')
        first, keys = await self.app_window(A, tailnet.PAD, 0)
        await self.take(first, keys)
        view, show = await self.show(B, tailnet.PHONE, 3)
        self.assertIn('error', await agent('press', element_id='control'))
        show.write(TAKE)
        await self.expect(view, state(3))
        keys.write(baton(2, 0))
        await self.revoked(first, 3, 0)
        self.assertIn('error', await agent('press', element_id='control'))
        show.write(TAKE)
        await self.expect(view, state(1))
        await self.expect(first, grant(4, 3))
        keys.write(baton(4, 1))
        await self.expect(first, grant(5, 3))
        show.write(BACK)
        await self.expect(view, state(0))
        await self.expect(first, grant(6, 0))

    async def test_windows_baton_cannot_bypass_older_input_or_claim_a_view_only_mask(self):
        for suffix in (A, A + ' 0', A + ' 4', A + ' 1 extra'):
            await self.denied(BATON + suffix)
        legacy, old = await self.send(PREFIX + f'windows {A} 3')
        await self.handshake(legacy, old, 'windows-guest-ssh', f'{WIN} --window {A} 3', 3)
        other, peer = await self.app_window(B, tailnet.PHONE, 3)
        peer.write(baton(1, 1))
        await self.expect(other, grant(2, 3))
        old.write(record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(legacy.read(), 2), b'')
        await self.expect(other, grant(3, 0))
        peer.write(baton(3, 1))
        await self.expect(other, grant(4, 1))

    async def show(self, token=A, ip=tailnet.PAD, initial=0):
        reader, writer = await self.send(LIVE + token, ip)
        await self.handshake(reader, writer, 'windows-guest-ssh', f'{WIN} --window {token} 3', 0)
        await self.expect(reader, state(initial) + packet(b'', 0x5346490203))
        return reader, writer

    async def agent(self, ip):
        reader, writer = await self.send('TAILNET ACCESS1 desk windows', ip)
        await self.expect(reader, b'OK windows\n')

        async def call(op, **kwargs):
            data = json.dumps(dict(op=op, **kwargs)).encode()
            writer.write(len(data).to_bytes(4, 'big') + data)
            async with asyncio.timeout(2):
                size = int.from_bytes(await reader.readexactly(4), 'big')
                return json.loads(await reader.readexactly(size))

        return call

    async def test_live_window_is_view_only_until_taken_then_requires_fresh_agent_input(self):
        self.code = _AGENT
        for bad in ('', A.upper(), A + ' 3', '--list-windows', A + ';echo'):
            await self.denied(LIVE + bad)
        for target, args in (('linux', [A]), ('windows', [A, '3']), ('macos', ['--list-windows'])):
            with self.assertRaises(ValueError), Tailnet(tailnet.NAME, 'desk', target).channel('APPS2', *args):
                self.fail('Invalid app arguments opened a channel')
        first = await self.agent(tailnet.PHONE)
        second = await self.agent(tailnet.TABLET)
        view, owner = await self.show()
        await self.denied(LIVE + A, tailnet.PHONE)
        self.assertEqual(await first('control_status'), {'state': 'agent', 'viewing': [A]})
        self.assertTrue((await first('press', element_id='control'))['ok'])
        await first('inspect_window', window_id='w')
        await second('screenshot', window_id='w')
        click = dict(window_id='w', screenshot_id='before', x=12, y=34)
        move = record(0, 42, 84, 0)
        owner.write(SELECT + move + TAKE)
        await self.expect(view, state(1))
        await self.denied(PREFIX + f'windows {B} 1', tailnet.PHONE)
        for op, args in [('press', dict(element_id='control')), ('set_value', dict(element_id='control', value='x')),
                         ('click', click), ('screenshot', dict(window_id='w'))]:
            self.assertIn('Continue', (await first(op, **args))['error'])
        self.assertIn('error', await first('continue'))
        self.assertEqual((await second('control_status'))['state'], 'human')
        owner.write(move + SELECT + record(17, 0, 0, 4))
        await self.expect(view, packet(b'\0\0\1\x41' + record(17, 30, 0, 0)))
        owner.write(BACK + SELECT + move)
        # The release must reach the guest; the packet and the acknowledgement
        # travel in independent directions.
        released = packet(b'\0\0\1\x41' + record(18, 30, 0, 0))
        both = await asyncio.wait_for(view.readexactly(len(released) + len(state(0))), 2)
        self.assertIn(both, [state(0) + released, released + state(0)])
        self.assertIn('error', await first('press', element_id='control'))
        self.assertIn('error', await second('click', **click))
        await first('inspect_window', window_id='w')
        self.assertTrue((await first('set_value', element_id='control', value='x'))['ok'])
        await second('screenshot', window_id='w')
        self.assertTrue((await second('click', **click))['ok'])
        self.assertIn('error', await second('click', **click))
        owner.write(TAKE)
        await self.expect(view, state(1))

    async def test_interrupted_takeover_survives_replacement_connections(self):
        self.code = _AGENT
        view, owner = await self.show()
        other, observer = await self.show(B, tailnet.PHONE)
        owner.write(TAKE)
        await self.expect(view, state(1))
        observer.write(TAKE + BACK)
        await self.expect(other, state(3) * 2)
        del self.nodes[tailnet.PAD]
        self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')
        self.nodes[tailnet.PAD] = dict(StableID='pad', Addresses=[tailnet.PAD + '/32'])
        agent = await self.agent(tailnet.TABLET)
        self.assertEqual(await agent('control_status'), {'state': 'paused', 'window_id': A, 'viewing': [B]})
        self.assertIn('error', await agent('press', element_id='control'))
        await self.denied(LIVE + A, tailnet.PHONE)
        observer.write(TAKE + BACK)
        await self.expect(other, state(3) * 2)
        view, owner = await self.show(initial=2)
        owner.write(SELECT + record(0, 1, 2, 0) + TAKE)
        await self.expect(view, state(1))
        owner.write(record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')
        view, owner = await self.show(initial=2)
        self.assertEqual((await agent('control_status'))['state'], 'paused')
        owner.write(BACK)
        await self.expect(view, state(0))
        self.assertEqual((await agent('control_status'))['state'], 'agent')
        observer.write(TAKE)
        await self.expect(other, state(1))

    async def test_closed_window_can_only_be_handed_back_from_original_node_after_loss(self):
        self.enterContext(patch('socket.gethostbyname', return_value=tailnet.IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        fleet = Tailnet(tailnet.NAME, 'desk', 'windows', self.port)
        agent = await self.agent(tailnet.PHONE)
        view, owner = await self.show(ip=tailnet.IP)
        owner.write(TAKE)
        await self.expect(view, state(1))
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(fleet.continue_show, A)
        owner.write(record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')
        await self.denied(LIVE + A + ' continue')
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(fleet.continue_show, B)
        self.assertEqual((await agent('control_status'))['state'], 'paused')
        await self.denied(LAUNCH + ' ' + B, tailnet.IP)
        await asyncio.to_thread(fleet.continue_show, A)
        self.assertEqual((await agent('control_status'))['state'], 'agent')
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(fleet.continue_show, A)

    async def test_takeover_refuses_inflight_reverse_click_and_legacy_input(self):
        started, release = asyncio.Event(), asyncio.Event()

        class Viewer:
            async def call(self, request):
                if request['op'] == 'screenshot':
                    return {'clickable': True, 'screenshot_id': 'shot'}
                started.set()
                await release.wait()
                return {'ok': True}

        self.enterContext(patch.object(self.service, 'viewers', return_value={'viewer:live': Viewer()}))
        agent = await self.agent(tailnet.TABLET)
        view, owner = await self.show()
        legacy, keys = await self.send(PREFIX + f'windows {B} 1')
        await self.handshake(legacy, keys, 'windows-guest-ssh', f'{WIN} --window {B} 1', 1)
        owner.write(TAKE)
        await self.expect(view, state(3))
        keys.write(record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(legacy.read(), 2), b'')
        await agent('screenshot', window_id='viewer:live')
        click = dict(window_id='viewer:live', screenshot_id='shot', x=1, y=2)
        pending = asyncio.create_task(agent('click', **click))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await self.denied(LAUNCH + ' ' + B)
            owner.write(TAKE)
            await self.expect(view, state(3))
        finally:
            release.set()
        self.assertTrue((await pending)['ok'])
        await agent('screenshot', window_id='viewer:live')
        owner.write(TAKE + BACK)
        await self.expect(view, state(1) + state(0))
        self.assertIn('error', await agent('click', **click))

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'Needs MCP SDK')
    async def test_mcp_show_only_the_exact_relisted_guest_window(self):
        from agent_mcp import Desktop, server
        from mcp.shared.memory import create_connected_server_and_client_session

        self.enterContext(patch('socket.gethostbyname', return_value=tailnet.IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        desktop = Desktop(Tailnet(tailnet.NAME, 'desk', 'windows', self.port))
        self.enterContext(desktop.connection)
        self.code = f'import sys; sys.stdout.buffer.write({listing([ENTRY])!r})'
        async with create_connected_server_and_client_session(server(desktop)) as client:
            available = await client.call_tool('list_app_windows', {})
            self.assertEqual(available.structuredContent, {'windows': [ENTRY]})
            shown = await client.call_tool('show_me', {'window_id': A})
            result = shown.structuredContent
            self.assertEqual(result['window'], ENTRY)
            self.assertTrue(result['view_only'])
            receiver = ['python3', 'host/receiver.py', '--fleet', tailnet.NAME, 'desk', '--target', 'windows']
            self.assertEqual(result['receiver_argv'], [*receiver, '--show', A])
            self.assertEqual(result['recovery_argv'], [*receiver, '--continue-show', A])
            self.code = f'import sys; sys.stdout.buffer.write({listing([dict(ENTRY, id=B)])!r})'
            self.assertTrue((await client.call_tool('show_me', {'window_id': A})).isError)
            self.assertFalse(self.service.controls)
            self.assertFalse(self.service.screens)

    async def test_only_explicit_guest_aliases_and_exact_wire_arguments(self):
        for aliases in (True, {'macos': 'unconfigured'}, {'windows': '-Jproxy'}, {'linux': 'default'},
                        {'windows': 'user@unused'}, {'windows': 'window title'}):
            with self.subTest(aliases=aliases), self.assertRaises(ValueError):
                Config(self.settings | dict(applications=aliases), self.root)
        with self.assertRaises(ValueError):
            Config(self.settings | dict(admission='profile', address='10.0.0.1',
                                        applications={'windows': 'guest'}), self.root)
        for suffix in ('linux', 'windows ', 'windows Title 1', f'windows {A}', f'windows {A} 01',
                       f'windows {A} 4', f'windows {A} 0 more', f'macos {A.upper()} 1'):
            await self.denied(PREFIX + suffix)
        for greeting in ((5, 320, 240), (6, 319, 240), (6, 320, 16385), (0xc6, 320, 240), (0x87, 319, 240)):
            reader, writer = await self.send(PREFIX + f'windows {A} 0')
            writer.write(struct.pack('>BHH', *greeting))
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
        self.service.config = self.config
        await self.denied(PREFIX + 'windows')
        await self.denied(PREFIX + f'windows {A} 3')
        self.assertFalse(self.children)

    def fleet(self):
        self.enterContext(patch('socket.gethostbyname', return_value=tailnet.IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        return Tailnet(tailnet.NAME, 'desk', 'windows', self.port)

    async def test_launch_route_only_accepts_one_selection_on_a_configured_windows_guest(self):
        for suffix in ('linux', 'macos', 'windows ', 'windows --list-windows', 'windows notepad.exe',
                       'windows ' + A.upper(), f'windows {A} 0', f'windows {A} continue', f'windows {A};calc'):
            await self.denied('TAILNET LAUNCH1 desk ' + suffix)
        await self.denied('TAILNET LAUNCH1 other windows')
        with patch.dict(self.nodes[tailnet.PAD], Expired=True):
            await self.denied(LAUNCH + ' ' + B)
        for target, args in (('linux', []), ('macos', [A]), ('windows', [A, '3']), ('windows', [None]),
                             ('windows', [A.upper()]), ('windows', ['notepad.exe'])):
            with self.assertRaises(ValueError), Tailnet(tailnet.NAME, 'desk', target).channel('LAUNCH1', *args):
                self.fail('Invalid launch request opened a channel')
        self.service.config = Config(self.settings | dict(accessibility={'windows': 'guest'}), self.root)
        fleet = self.fleet()
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(fleet.installed_apps)
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(fleet.launch_app, B)
        self.assertFalse(self.children)

    async def test_catalog_and_launch_return_only_guest_selections_without_attaching(self):
        fleet = self.fleet()
        catalog = [dict(id=f'{n:032x}', name='Editor') for n in range(1200)] + [APP]
        self.code = ('import json, sys\nassert sys.stdin.buffer.read() == b""\n'
                     'items = [dict(id=f"{n:032x}", name="Editor") for n in range(1200)]\n'
                     f'print(json.dumps(items + [{APP!r}], separators=(",", ":")))')
        self.assertEqual(await asyncio.to_thread(fleet.installed_apps), catalog)
        for result in ([], [ENTRY], [ENTRY, ENTRY | {'id': 'c' * 32}]):
            self.code = ('import sys\nassert sys.stdin.buffer.read() == b""\n'
                         f'sys.stdout.buffer.write({listing(result)!r})')
            self.assertEqual(await asyncio.to_thread(fleet.launch_app, B), result)
        self.assertEqual(set(self.children), {('windows-guest-ssh', WIN + ' --list-apps'),
                                              ('windows-guest-ssh', f'{WIN} --launch-app {B}')})
        self.assertFalse(self.service.roles.snapshot())
        self.assertFalse(self.service.controls)

    async def test_launch_never_falls_back_or_treats_failure_as_no_window(self):
        fleet = self.fleet()
        for self.code in ('pass', 'print("[]"); exit(1)', 'print("[]"); print("extra")',
                          f'import sys; sys.stdout.buffer.write({listing([APP])!r})',
                          'import os\nwhile True: os.write(1, b"x"*65536)'):
            with self.assertRaises(RuntimeError):
                await asyncio.to_thread(fleet.launch_app, B)
        self.code = f'import sys; sys.stdout.buffer.write({listing([ENTRY])!r})'
        with self.assertRaises(RuntimeError):
            await asyncio.to_thread(fleet.installed_apps)
        self.assertEqual(set(self.children), {('windows-guest-ssh', WIN + ' --list-apps'),
                                              ('windows-guest-ssh', f'{WIN} --launch-app {B}')})

    async def test_launch_invalidates_agent_handles_and_coexists_with_an_input_viewer(self):
        self.code = _AGENT
        agent = await self.agent(tailnet.PHONE)
        await agent('inspect_window', window_id='w')
        await agent('screenshot', window_id='w')
        self.code = 'print("[]")'
        launched, _ = await self.send(LAUNCH + ' ' + B)
        self.assertEqual(await asyncio.wait_for(launched.read(), 2), b'[]\n')
        self.assertIn('error', await agent('press', element_id='control'))
        self.assertIn('error', await agent('click', window_id='w', screenshot_id='before', x=1, y=2))
        await agent('inspect_window', window_id='w')
        self.assertTrue((await agent('press', element_id='control'))['ok'])
        self.code = _STREAM
        view, keys = await self.send(PREFIX + f'windows {A} 3')
        await self.handshake(view, keys, 'windows-guest-ssh', f'{WIN} --window {A} 3', 3)
        self.code = 'print("[]")'
        launched, _ = await self.send(LAUNCH + ' ' + B)
        self.assertEqual(await asyncio.wait_for(launched.read(), 2), b'[]\n')
        move = record(0, 42, 84, 0)
        keys.write(SELECT + move)
        await self.expect(view, packet(b'\0\0\1\x41' + move))

    async def test_pending_launch_blocks_writers_until_peer_revocation(self):
        self.code = _AGENT
        agent = await self.agent(tailnet.TABLET)
        # ACCESS1 opens its guest lazily. Establish it before stalling the launcher.
        await agent('inspect_window', window_id='w')
        view, owner = await self.show()
        self.code = 'import signal; signal.pause()'
        pending, _ = await self.send(LAUNCH + ' ' + B, tailnet.PHONE)
        command = ('windows-guest-ssh', f'{WIN} --launch-app {B}')
        async with asyncio.timeout(2):
            while command not in self.children:
                await asyncio.sleep(.01)
        await agent('inspect_window', window_id='w')
        self.assertIn('error', await agent('press', element_id='control'))
        await self.denied(LAUNCH + ' ' + A)
        owner.write(TAKE)
        await self.expect(view, state(3))
        del self.nodes[tailnet.PHONE]
        self.assertEqual(await asyncio.wait_for(pending.read(), 2), b'')
        await asyncio.wait_for(self.children[command].wait(), 2)
        async with asyncio.timeout(2):
            while self.service.live['windows'].writing:
                await asyncio.sleep(.01)
        self.assertIn('error', await agent('press', element_id='control'))
        owner.write(TAKE)
        await self.expect(view, state(1))
        await self.denied(LAUNCH + ' ' + B)

    async def test_listing_requires_one_complete_successful_response(self):
        raw = listing([ENTRY])
        self.code = f'import sys; sys.stderr.write("private"); sys.stdout.buffer.write({raw!r})'
        for target, alias, program in [('windows', 'windows-guest-ssh', WIN), ('macos', 'mac-guest', MAC)]:
            reader, _ = await self.send(PREFIX + target)
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), raw)
            self.assertIn((alias, program + ' --list-windows'), self.children)
        for self.code in ('print("diagnostic")', 'print("[]"); print("extra")', 'print("[]"); exit(1)',
                          'import os\nwhile True: os.write(1, b"x" * 65536)'):
            reader, _ = await self.send(PREFIX + 'windows')
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
            self.assertIsNotNone(self.children['windows-guest-ssh', WIN + ' --list-windows'].returncode)
        self.assertFalse(self.service.roles.snapshot())

    async def test_low_never_opens_unpinned_or_non_windows_guest(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='private', SCREENFERRY_NV12_GUEST='other'))
        self.enterContext(patch('fleet_apps._FILTER', Path(sys.executable)))
        for target in ('windows', 'macos'):
            for offer in (0x86, 0x87):
                view, peer = await self.send(PREFIX + f'{target} {A} 0')
                peer.write(bytes([offer]) + HELLO[1:])
                self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')
        self.assertFalse(self.children)

    async def test_text_clarity_requires_pinned_guest_and_both_probes_not_a_gpu(self):
        self.enterContext(patch('fleet_apps._FILTER', Path(sys.executable)))
        for alias, results, flag in [
                ('other', [], '--window'), ('windows-guest-ssh', [False], '--window'),
                ('windows-guest-ssh', [True, False, False], '--window'),
                ('windows-guest-ssh', [True, False, True], '--window-bgra'),
                ('windows-guest-ssh', [True, True, False, True], '--window-bgra'),
                ('windows-guest-ssh', [True, True, False, False], '--window'),
                ('windows-guest-ssh', [True, True, True], '--window-regions')]:
            chosen = flag != '--window'
            with self.subTest(alias=alias, probes=results), patch.dict(
                    os.environ, SCREENFERRY_NV12_GUEST=alias, SCREENFERRY_ENCODER=''), patch(
                    'fleet_vm._supports', side_effect=results) as probe:
                wire = (b'SFBG' if chosen else b'') + HEADER + packet(SMALL)
                self.code = f'import sys; sys.stdout.buffer.write({wire!r});sys.stdout.flush();sys.stdin.read()'
                view, peer = await self.send(PREFIX + f'windows {A} 0')
                peer.write(bytes([0x46]) + HELLO[1:])
                await self.expect(view, b'DCS6' + struct.pack('>HHB', 320, 240, 100))
                peer.write(b'Y')
                await self.expect(view, packet(SMALL))
                peer.write(b'R')
                self.assertEqual(probe.await_count, len(results))
                peer.close()
                await asyncio.wait_for(self.children['windows-guest-ssh', f'{WIN} {flag} {A} 0'].wait(), 2)
                if chosen:
                    self.assertEqual(self.filter_args, ('--text-clarity',))
                    await asyncio.wait_for(self.children['encoder'].wait(), 2)

    async def test_hevc_offer_uses_actual_filter_codec_and_respects_legacy_viewer(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='sfenc0:10.1.1.2:1234',
                                     SCREENFERRY_NV12_GUEST='windows-guest-ssh'))
        self.enterContext(patch('fleet_apps._FILTER', Path(sys.executable)))
        for offer, selected, flags in [
                (7, True, ('--hevc',)), (7, False, ('--hevc',)),
                (0x87, True, ('--hevc', '--low-bandwidth')), (0x87, False, ('--hevc', '--low-bandwidth')),
                (0x86, False, ('--low-bandwidth',)), (6, False, ())]:
            encoded = packet(test_hevc.SMALL if selected else SMALL)
            source = b'SFNB' + struct.pack('>HHff', 320, 240, -1 if selected else 1, 1) + encoded
            self.code = f'import sys;sys.stdout.buffer.write({source!r});sys.stdout.flush();sys.stdin.read()'
            view, peer = await self.send(PREFIX + f'windows {A} 0')
            peer.write(bytes([offer]) + HELLO[1:])
            await self.expect(view, (b'DCS7' if selected else b'DCS6') + struct.pack('>HHB', 320, 240, 100))
            self.assertEqual(self.filter_args, flags)
            peer.write(b'Y')
            await self.expect(view, encoded)
            peer.write(b'R')
            peer.close()
            await asyncio.wait_for(self.children['encoder'].wait(), 2)
            await asyncio.wait_for(self.children['windows-guest-ssh', f'{WIN} --window-nv12 {A} 0'].wait(), 2)

    async def test_only_pinned_local_windows_guest_uses_filter_and_releases_input_on_filter_exit(self):
        self.enterContext(patch.dict(os.environ, SCREENFERRY_ENCODER='sfenc0:10.1.1.2:1234',
                                     SCREENFERRY_NV12_GUEST='windows-guest-ssh'))
        self.enterContext(patch('fleet_apps._FILTER', Path(sys.executable)))
        view, viewer = await self.send(PREFIX + f'macos {A} 0')
        await self.handshake(view, viewer, 'mac-guest', f'{MAC} --window {A} 0', 0)
        self.assertNotIn('encoder', self.children)
        self.code = 'import sys; sys.stdout.buffer.write(b"SFNB")\n' + _STREAM
        stream, keys = await self.send(PREFIX + f'windows {B} 1')
        guest = await self.handshake(stream, keys, 'windows-guest-ssh', f'{WIN} --window-nv12 {B} 1', 1)
        keys.write(record(19, 0, 0, 1) + record(17, 0, 0, 4))
        await self.expect(stream, packet(b'\0\0\1\x41' + record(17, 30, 0, 0)))
        self.children['encoder'].terminate()
        self.assertEqual(await asyncio.wait_for(stream.read(), 2), b'')
        await asyncio.wait_for(guest.wait(), 2)
        viewer.close()

    async def test_concurrent_windows_preserve_full_head_and_scope_input(self):
        control, owner = await self.ready(tailnet.PAD, 'display,keyboard', 'windows')
        owner.write(b'REQUEST\n')
        verb, ticket = (await asyncio.wait_for(control.readline(), 2)).decode().split()
        self.assertEqual(verb, 'START')
        display, desktop = await self.send('TAILNET DATA desk windows ' + ticket)
        await self.expect(display, b'OK\n')
        await self.handshake(display, desktop, 'unused', '.local/bin/screenferry-serve-vm guest 0', 1,
                             desktop=True)
        roles = self.service.roles.snapshot()
        screens = self.service.screens.copy()
        first, keys = await self.send(PREFIX + f'windows {A} 1')
        proc = await self.handshake(first, keys, 'windows-guest-ssh', f'{WIN} --window {A} 1', 1)
        second, mouse = await self.send(PREFIX + f'windows {B} 2')
        await self.handshake(second, mouse, 'windows-guest-ssh', f'{WIN} --window {B} 2', 2)
        self.assertEqual(self.service.screens, screens)
        self.assertEqual(self.service.roles.snapshot(), roles)
        key = record(17, 0, 0, 4)
        move = record(0, 42, 84, 0)
        keys.write(key + record(19, 0, 0, 1) + move + key)
        mouse.write(move + record(19, 0, 0, 2) + key + move)
        await self.expect(first, packet(b'\0\0\1\x41' + record(17, 30, 0, 0)))
        await self.expect(second, packet(b'\0\0\1\x41' + move))
        keys.close()
        await asyncio.wait_for(proc.wait(), 2)
        mouse.write(move)
        await self.expect(second, packet(b'\0\0\1\x41' + move))
        mouse.write(record(5, 0, 0, 0))
        self.assertEqual(await asyncio.wait_for(second.read(), 2), b'')
        desktop.write(record(19, 0, 0, 1) + key)
        await self.expect(display, packet(b'\0\0\1\x41' + record(17, 30, 0, 0)))
        self.assertEqual(self.service.roles.snapshot(), roles)
        self.assertEqual(self.service.screens, screens)

    async def test_concurrent_windows_keep_interleaved_keys_and_clicks_on_their_own_streams(self):
        async def open_window(token):
            view, controls = await self.send(PREFIX + f'windows {token} 3')
            await self.handshake(view, controls, 'windows-guest-ssh', f'{WIN} --window {token} 3', 3)
            controls.write(SELECT)
            return view, controls

        async def relay(window, event, expected=None):
            view, controls = window
            controls.write(event)
            await self.expect(view, packet(b'\0\0\1\x41' + (expected or event)))

        first = await open_window(A)
        second = await open_window(B)
        await relay(first, record(17, 0, 0, 4), record(17, 30, 0, 0))
        await relay(second, record(1, 120, 90, 0))
        await relay(first, record(18, 0, 0, 4), record(18, 30, 0, 0))
        await relay(first, record(0, 42, 84, 0))
        await relay(first, record(1, 42, 84, 0))

        # A delayed focus loss must release only the second viewer's button
        # at its own position, even though the first is holding the same button.
        await relay(second, record(19, 0, 0, 0), record(2, 120, 90, 0))
        await relay(second, SELECT + record(17, 0, 0, 5), record(17, 48, 0, 0))
        await relay(first, record(2, 42, 84, 0))
        await relay(second, record(0, 100, 200, 0))
        await relay(first, record(10, 50, 900, 65535))
        await relay(second, record(18, 0, 0, 5), record(18, 48, 0, 0))

        for view, controls in (first, second):
            controls.write(record(5, 0, 0, 0))
            self.assertEqual(await asyncio.wait_for(view.read(), 2), b'')

    async def test_macos_view_only_and_revocation_do_not_affect_another_client(self):
        view, viewer = await self.send(PREFIX + f'macos {A} 0')
        await self.handshake(view, viewer, 'mac-guest', f'{MAC} --window {A} 0', 0)
        other, owner = await self.send(PREFIX + f'macos {B} 3', tailnet.PHONE)
        proc = await self.handshake(other, owner, 'mac-guest', f'{MAC} --window {B} 3', 3)
        move = record(0, 100, 200, 0)
        viewer.write(move + record(17, 0, 0, 4))
        owner.write(record(19, 0, 0, 3) + move)
        await self.expect(other, packet(b'\0\0\1\x41' + move))
        del self.nodes[tailnet.PHONE]
        self.assertEqual(await asyncio.wait_for(other.read(), 2), b'')
        await asyncio.wait_for(proc.wait(), 2)
        await self.denied(PREFIX + 'macos', tailnet.PHONE)
        viewer.write(record(19, 0, 0, 1))  # A forged SFI2 opt-in cannot expand mask 0.
        self.assertEqual(await asyncio.wait_for(view.read(), 2), b'DENIED\n')
        self.assertFalse(self.service.roles.snapshot())
        self.assertFalse(self.service.controls)
