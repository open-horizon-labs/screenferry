"""Loopback TLS, fixture tailscaled and synthetic subprocesses; no genuine SSH."""
import asyncio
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
from test_fleet_vm import HEADER, HELLO, SMALL, packet, record
from fleet_apps import guest_command, parse_windows
from fleet_config import Config


A, B = 'a' * 32, 'b' * 32
ENTRY = dict(id=A, app='Text Editor', title='Über "docs"')
WIN = 'screenferry-accessibility.exe'
MAC = '.local/bin/screenferry-serve'
PREFIX = 'TAILNET APPS1 desk '


def listing(items):
    return (json.dumps(items, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


class WindowListTests(unittest.TestCase):
    def test_direct_commands_reject_wrong_target_and_untrusted_arguments(self):
        for target, alias, args in [('linux', 'host', []), ('windows', '-Jproxy', []),
                                    ('macos', 'guest', [A, 1]), ('windows', 'guest', [A, '1; whoami']),
                                    ('windows', 'guest', ['document title', '2'])]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                guest_command(target, alias, args)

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
_STREAM = f'''import sys
out = sys.stdout.buffer
frame = {SMALL!r} + sys.argv[-1].encode()
out.write({HEADER!r} + len(frame).to_bytes(4, 'big') + (1234).to_bytes(8, 'big') + frame)
out.flush()
while data := sys.stdin.buffer.read(7):
    out.write({packet(bytes.fromhex('00000141') + bytes(7))[:-7]!r} + data)
    out.flush()
'''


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
                code = ('import os, sys\n'
                        'assert sys.stdin.buffer.read(4) == b"SFNB"\n'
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

    async def handshake(self, reader, writer, alias, command, mask, *, desktop=False):
        writer.write(HELLO)
        await self.expect(reader, b'DCS6' + struct.pack('>HHB', 320, 240, 100))
        writer.write(b'Y')
        await self.expect(reader, packet(SMALL + command.encode()))
        writer.write(b'R')
        if mask:
            await self.expect(reader, packet(b'', 0x5346490200 | mask))
        if desktop:
            await self.expect(reader, packet(b'', 0x5346460100))
        return self.children[alias, command]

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
