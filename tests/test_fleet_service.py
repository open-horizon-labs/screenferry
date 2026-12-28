"""Test the public protocol over real TLS. Never open a user session or device."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from fleet_config import Config
from fleet_service import Service, Screen


class FleetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)))
        self.config = Config(dict(address='100.80.0.7', workspace='desk',
                                  windows=dict(host='unused', domain='guest')), self.root)
        self.pad = self.enroll('pad', 'linux', ['display', 'trackpad'])
        self.mouse = self.enroll('mouse', 'windows', ['mouse'])
        self.phone = self.enroll('phone', 'linux', ['speaker', 'mic'])
        await self.start_service()

    async def start_service(self):
        self.service = Service(self.config)
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        directory = self.config.directory
        server.load_cert_chain(directory / 'host.pem', directory / 'host.key')
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.check_hostname = False
        self.ctx.load_verify_locations(cafile=directory / 'host.pem')
        self.server = await asyncio.start_server(self.service.incoming, '127.0.0.1', 0, ssl=server)
        await self.enterAsyncContext(self.server)
        self.addAsyncCleanup(self.service.close)

    def enroll(self, name, target, roles):
        path = self.root / (name + '.json')
        self.config.enroll(path, target, roles)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        return json.loads(path.read_text())

    async def send(self, profile, command, args):
        pair = await asyncio.open_connection(*self.server.sockets[0].getsockname(), ssl=self.ctx)
        reader, writer = pair
        self.addCleanup(writer.close)
        cert = writer.get_extra_info('ssl_object').getpeercert(binary_form=True)
        self.assertEqual(hashlib.sha256(cert).hexdigest(), profile['pin'])
        writer.write(f"{command} {profile['key']} {profile['token']} {args}\n".encode())
        return pair

    async def test_wrong_workspace_target_token_or_role_never_opens_a_channel(self):
        for profile, command, args in [
            (self.pad, 'CONTROL', 'PRIVATE desk windows'),
            (self.pad, 'CONTROL', 'PRIVATE desk macos'),
            (self.pad, 'CONTROL', 'PRIVATE other linux'),
            (dict(self.pad, token='0' * 64), 'CONTROL', 'PRIVATE desk linux'),
            (self.phone, 'CONTROL', 'PRIVATE desk linux'),
            (self.pad, 'MEDIA1', 'desk mic'),
            (self.phone, 'MEDIA1', 'desk mic,camera'),
            (self.phone, 'MEDIA1', 'desk speaker,speaker'),
            (self.mouse, 'POINTER1', 'desk trackpad ' + self.pad['key']),
        ]:
            reader, _ = await self.send(profile, command, args)
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'DENIED\n')
        self.assertFalse(self.service.controls)
        self.assertFalse(self.service.roles.snapshot())

    def test_accessibility_requires_explicit_routes_and_dedicated_grants(self):
        with self.assertRaises(ValueError):
            self.enroll('agent', 'windows', ['accessibility'])
        for routes in [True, {'linux': True}, {'macos': True}, {'windows': '-oProxyCommand=x'},
                       {'macos': 'host command'}, {'unknown': 'alias'}]:
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                Config(dict(self.config.settings, accessibility=routes), self.root)
        disabled = self.config
        self.config = Config(dict(address='100.80.0.7', workspace='desk',
                                  accessibility={'macos': 'guest'}), self.root)
        for target, roles in [('macos', ['screenshot']), ('macos', ['accessibility', 'mic']),
                              ('macos', ['accessibility', 'display']), ('macos', ['display']),
                              ('linux', ['display']), ('windows', ['accessibility'])]:
            with self.subTest(target=target, roles=roles), self.assertRaises(ValueError):
                self.enroll('invalid', target, roles)
        profile = self.enroll('agent', 'macos', ['accessibility'])
        self.assertNotIn('guest', json.dumps(profile))
        key = profile['key']
        self.assertIn(key, self.config.grants())
        self.assertNotIn(key, disabled.grants())
        profile['roles'].append('keyboard')
        (self.config.directory / key).write_text(json.dumps(profile))
        self.assertNotIn(key, self.config.grants())

    async def test_accessibility_revoke_and_disconnect_cancel_inflight_actions(self):
        self.config = Config(dict(self.config.settings, accessibility={'linux': True, 'windows': 'user@guest'},
                                  linux=dict(session_id='42', signature='build_1_2', pid=123, start_ticks=456)),
                             self.root)
        guest = self.enroll('guest', 'windows', ['accessibility', 'screenshot'])
        local = self.enroll('local', 'linux', ['accessibility'])
        await self.start_service()
        cancelled = asyncio.Queue()
        routes = {}

        async def blocked(reader, writer, target, route, roles, valid):
            routes[target] = route, roles, valid
            writer.write(b'OK\n')
            try:
                await asyncio.Future()
            finally:
                cancelled.put_nowait(target)

        with patch('agent_api.serve_agent', blocked):
            for profile, mode, args in [(self.pad, 'ACCESS1', 'desk linux'),
                                        (guest, 'CONTROL', 'PRIVATE desk windows'),
                                        (guest, 'ACCESS1', 'desk linux'),
                                        (guest, 'ACCESS1', 'other windows')]:
                reader, _ = await self.send(profile, mode, args)
                self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'DENIED\n')
            remote, _ = await self.send(guest, 'ACCESS1', 'desk windows')
            client, writer = await self.send(local, 'ACCESS1', 'desk linux')
            for reader in (remote, client):
                self.assertEqual(await asyncio.wait_for(reader.readline(), 1), b'OK\n')
            self.assertIs(routes['linux'][0], self.service.linux.pin)
            self.assertEqual(routes['linux'][1], {'accessibility'})
            self.assertEqual(routes['windows'][:2], ('user@guest', {'accessibility', 'screenshot'}))
            (self.config.directory / guest['key']).unlink()
            # Deliberately leave the cached grant intact. Both the live
            # session and a fresh TLS handshake must fail before refresh.
            self.assertFalse(routes['windows'][2]())
            self.assertEqual(await asyncio.wait_for(cancelled.get(), 2), 'windows')
            denied, _ = await self.send(guest, 'ACCESS1', 'desk windows')
            self.assertEqual(await asyncio.wait_for(denied.readline(), 1), b'DENIED\n')
            refresh = asyncio.create_task(self.service.refresh())
            try:
                self.assertEqual(await asyncio.wait_for(remote.read(), 1), b'')
                self.assertFalse(routes['windows'][2]())
                self.assertTrue(routes['linux'][2]())
                writer.close()
                self.assertEqual(await asyncio.wait_for(cancelled.get(), 1), 'linux')
                self.assertFalse(self.service.roles.snapshot())
            finally:
                refresh.cancel()
                await asyncio.gather(refresh, return_exceptions=True)

    async def ready(self, profile, *, wrong_device=None):
        control, writer = await self.send(profile, 'CONTROL', 'PRIVATE desk ' + profile['target'])
        command, ticket = (await asyncio.wait_for(control.readline(), 1)).decode().split()
        self.assertEqual(command, 'PROBE')
        if wrong_device:
            bad, _ = await self.send(wrong_device, 'DATA', ticket + ' PRIVATE')
            self.assertEqual(await asyncio.wait_for(bad.read(), 1), b'')
        data, _ = await self.send(profile, 'DATA', ticket + ' PRIVATE')
        proof = await asyncio.wait_for(data.readline(), 1)
        self.assertRegex(proof, rb'^PROOF [a-f0-9]{32}\n$')
        writer.write(proof)
        self.assertEqual(await asyncio.wait_for(control.readline(), 1), b'READY\n')
        return control, writer

    async def test_revoked_profile_cannot_rejoin_while_old_display_detaches(self):
        key = self.pad['key']
        _, old = await self.ready(self.pad)
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def display(grant, serial, valid):
            try:
                await asyncio.Future()
            finally:
                stopping.set()
                await release.wait()

        with patch.object(self.service, 'display', display):
            old.write(b'REQUEST\n')
            async with asyncio.timeout(1):
                while not self.service.controls[key].requested:
                    await asyncio.sleep(.01)
            old.close()
            try:
                await asyncio.wait_for(stopping.wait(), 2)
                reply, _ = await self.send(self.pad, 'CONTROL', 'PRIVATE desk linux')
                pending = asyncio.create_task(reply.readline())
                self.assertFalse((await asyncio.wait([pending], timeout=.05))[0])
                (self.config.directory / key).unlink()
                self.service.grants = self.config.grants()
            finally:
                release.set()
            self.assertEqual(await asyncio.wait_for(pending, 1), b'DENIED\n')
            self.assertNotIn(key, self.service.controls)

    async def test_private_data_challenge_and_hot_revoke(self):
        key = self.pad['key']
        control, writer = await self.ready(self.pad, wrong_device=self.phone)
        path = self.root / 'daylight-display' / f'wifi-{key}.sock'
        self.assertTrue(path.is_socket())
        self.assertFalse(self.service.screens)  # Ready is not permission to start.
        with patch('fleet_vm.serve_vm', side_effect=AssertionError('unexpected VM')):
            writer.write(b'REQUEST\n')
            self.assertTrue((await asyncio.wait_for(control.readline(), 1)).startswith(b'ERROR '))
        self.assertFalse(self.service.roles.snapshot())
        (self.config.directory / key).unlink()
        self.service.grants = self.config.grants()
        self.assertEqual(await asyncio.wait_for(control.read(), 2), b'')
        self.assertFalse(path.exists())

    async def local_sender(self, profile):
        control, writer = await self.ready(profile)
        path = self.root / 'daylight-display' / f"wifi-{profile['key']}.sock"
        launches = asyncio.Queue()

        async def display(grant, serial, valid):
            reader, sender = await asyncio.open_unix_connection(path)
            end = asyncio.Event()
            launches.put_nowait((reader, sender, end))
            try:
                await end.wait()
            finally:
                sender.transport.abort()

        self.enterContext(patch.object(self.service, 'display', display))

        async def start():
            writer.write(b'REQUEST\n')
            command, ticket = (await control.readline()).decode().split()
            self.assertEqual(command, 'START')
            return ticket, await launches.get()

        return start, self.service.controls[profile['key']]

    async def stall_video(self, sender, tablet, out):
        tablet.transport.pause_reading()
        self.addCleanup(tablet.transport.abort)
        tablet.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
        out.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        # Wait for backpressure to reach the Unix sender, not just a
        # transiently full TLS buffer on the way to the TCP receive window.
        chunk = bytes(65536)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(.05):
                for _ in range(64):
                    sender.write(chunk)
                    await sender.drain()
        _, high = out.transport.get_write_buffer_limits()
        self.assertGreater(out.transport.get_write_buffer_size(), high)

    async def test_stalled_video_releases_data_despite_reverse_statistics(self):
        async with asyncio.timeout(3):
            start, route = await self.local_sender(self.pad)
            route.drain_timeout = .2
            ticket, (reader, sender, end) = await start()
            data, tablet = await self.send(self.pad, 'DATA', ticket + ' PRIVATE')
            self.assertEqual(await data.readline(), b'OK\n')
            await asyncio.sleep(.3)  # A quiet display must not expire.
            out = route.data
            await self.stall_video(sender, tablet, out)
            stats = struct.pack('>BHHH', 6, 30, 0, 0)
            tablet.write(stats)
            self.assertEqual(await reader.readexactly(len(stats)), stats)
            while route.data:
                tablet.write(stats)
                await asyncio.sleep(.02)
            await out.wait_closed()
            self.assertIsNone(route.local_task)
            end.set()

            ticket, (_, sender, end) = await start()
            data, _ = await self.send(self.pad, 'DATA', ticket + ' PRIVATE')
            sender.write(b'new video\n')
            self.assertEqual(await data.readline(), b'OK\n')
            self.assertEqual(await data.readline(), b'new video\n')
            end.set()

    async def test_sender_exit_retires_pending_and_active_data_before_retry(self):
        async with asyncio.timeout(2):
            start, route = await self.local_sender(self.pad)
            stale, (_, _, end) = await start()
            end.set()
            ticket, (_, sender, end) = await start()
            old, _ = await self.send(self.pad, 'DATA', stale + ' PRIVATE')
            self.assertEqual(await old.read(), b'')
            data, tablet = await self.send(self.pad, 'DATA', ticket + ' PRIVATE')
            self.assertEqual(await data.readline(), b'OK\n')
            out = route.data
            await self.stall_video(sender, tablet, out)
            end.set()
            ticket, (_, _, end) = await start()
            await out.wait_closed()
            data, _ = await self.send(self.pad, 'DATA', ticket + ' PRIVATE')
            self.assertEqual(await data.readline(), b'OK\n')
            end.set()

    async def test_windows_relay_timeout_allows_fresh_control_after_sender_eof(self):
        profile = self.enroll('vm', 'windows', ['display'])
        self.service.grants = self.config.grants()
        async with asyncio.timeout(2):
            start, route = await self.local_sender(profile)
            route.drain_timeout = .2
            ticket, (_, sender, end) = await start()
            data, tablet = await self.send(profile, 'DATA', ticket + ' PRIVATE')
            self.assertEqual(await data.readline(), b'OK\n')
            out = route.data
            await self.stall_video(sender, tablet, out)
            await out.wait_closed()
            end.set()
            await route.writer.wait_closed()
            await self.ready(profile)

    async def test_windows_timeout_releases_control_but_other_errors_allow_retry(self):
        profile = self.enroll('vm', 'windows', ['display'])
        self.service.grants = self.config.grants()
        control, writer = await self.ready(profile)
        with patch('fleet_vm.serve_vm', side_effect=[ConnectionError(), TimeoutError()]):
            writer.write(b'REQUEST\n')
            self.assertTrue((await asyncio.wait_for(control.readline(), 1)).startswith(b'ERROR '))
            writer.write(b'REQUEST\n')
            self.assertEqual(await asyncio.wait_for(control.read(), 1), b'')
        self.assertNotIn(profile['key'], self.service.screens)
        await self.ready(profile)

    async def assert_remote_display(self, service, key, expected):
        grant = service.grants[key]

        async def greet(reader, writer):
            writer.write(struct.pack('>BHH', 6, 2048, 1536))
            await reader.read()
            writer.close()

        path = self.root / f'wifi-{key}.sock'
        server = await asyncio.start_unix_server(greet, path)
        async with server:
            with patch('broker.runtime', return_value=self.root), \
                    patch('asyncio.create_subprocess_exec', side_effect=OSError('stop before SSH')) as spawn:
                with self.assertRaisesRegex(OSError, 'stop before SSH'):
                    await service.display(grant, 'ipad:wifi:' + key, lambda: True)
                spawn.assert_awaited_once()
                self.assertEqual(spawn.await_args.args[-2:], expected)
                self.assertFalse(service.screens)
                self.assertFalse(service.roles.snapshot())
        path.unlink(missing_ok=True)

    async def test_macos_requires_explicit_profile_and_uses_guest_display(self):
        with self.assertRaises(ValueError):
            self.enroll('mac', 'macos', ['display'])
        self.config = Config(dict(self.config.settings, macos=dict(host='user@tart', display='Mac-1')), self.root)
        pad = self.enroll('mac', 'macos', ['display', 'keyboard'])
        self.assertEqual(pad['target'], 'macos')
        service = Service(self.config)
        grant = service.grants[pad['key']]
        self.assertEqual(grant.target, 'macos')
        self.assertEqual(grant.roles, {'display', 'keyboard'})
        self.assertEqual(service.grants[self.pad['key']].target, 'linux')
        await self.assert_remote_display(service, pad['key'], ('user@tart', '.local/bin/screenferry-serve Mac-1'))

    def test_reject_malformed_guest_config(self):
        for target in (dict(host='tart'), dict(host='-oPort=1', display='Mac-1'),
                       dict(host='tart', display='Mac-1', head=0), dict(host='tart', domain='vm'),
                       dict(host='tart', display='../Mac-1'), dict(host='tart', display='Mac-1; id')):
            with self.subTest(target=target), self.assertRaises(ValueError):
                Config(dict(self.config.settings, macos=target), self.root)

    async def test_only_host_config_selects_the_windows_head(self):
        pad = self.enroll('windows', 'windows', ['display', 'keyboard'])
        for options, head in (({}, 0), ({'head': 1}, 1), ({'heads': [0, 1]}, 0), ({'heads': [1, 0]}, 1)):
            settings = dict(self.config.settings, windows=dict(host='fleet', domain='guest', **options))
            service = Service(Config(settings, self.root))
            with self.subTest(options=options):
                await self.assert_remote_display(service, pad['key'], ('fleet', f'.local/bin/screenferry-serve-vm guest {head}'))
        self.service.grants = self.config.grants()
        reader, _ = await self.send(pad, 'CONTROL', 'PRIVATE desk windows 1')
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'DENIED\n')

    async def test_primary_mirror_does_not_consume_a_head_or_accept_lent_input(self):
        viewer = self.enroll('observer', 'windows', ['display'])
        owner = self.enroll('operator', 'windows', ['display', 'keyboard'])
        other = self.enroll('other', 'windows', ['display'])
        settings = dict(self.config.settings, windows=dict(host='fleet', domain='guest', head=1,
                                                          local_primary_mirror=[viewer['key'], owner['key']]))
        self.config = Config(settings, self.root)
        await self.start_service()
        started = asyncio.Queue()

        async def stream(serial, remote, valid, **options):
            options['presented']()
            started.put_nowait((remote, options['extra_input']))
            await asyncio.Future()

        with patch('fleet_vm.serve_vm', stream):
            _, control = await self.ready(owner)
            control.write(b'REQUEST\n')
            remote, inject = await asyncio.wait_for(started.get(), 1)
            self.assertEqual(remote[-1], '.local/bin/screenferry-serve-vm guest 1')
            self.assertIsNotNone(inject)
            _, observe = await self.ready(viewer)
            observe.write(b'REQUEST\n')
            remote, inject = await asyncio.wait_for(started.get(), 1)
            self.assertEqual([Path(remote[0]).name, *remote[1:]], ['serve-vm', 'guest', 'mirror-0'])
            self.assertIsNone(inject)
            key = viewer['key']
            screen = self.service.screens[key]
            self.assertIsNone(screen.head)
            for keyboard in (True, False):
                self.assertIsNone(self.service.input_route(key, screen, 'windows', keyboard=keyboard))
            reader, _ = await self.send(self.mouse, 'POINTER1', 'desk mouse ' + key)
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'DENIED\n')
            self.assertTrue(self.service.screens[owner['key']].ready)
            with self.assertRaisesRegex(RuntimeError, 'in use'):
                await self.service.display(self.service.grants[other['key']], 'unused', lambda: True)

    def test_malformed_windows_config_cannot_silently_select_the_primary_display(self):
        for options in ({'head': True}, {'head': False}, {'head': 1.0}, {'head': '1'},
                        {'head': -1}, {'head': 2}, {'head': None}, {'heads': 1},
                        {'heads': []}, {'heads': [1]}, {'heads': [1, 1]}, {'heads': [0, 1, 0]},
                        {'heads': [False, 1]}, {'heads': [0, True]}, {'heads': [1.0, 0]},
                        {'heads': [1, '0']}, {'heads': [-1, 0]}, {'heads': [0, 2]},
                        {'head': 0, 'heads': [0, 1]},
                        {'local_primary_mirror': 1}, {'local_primary_mirror': 'false'},
                        {'local_primary_mirror': True}, {'local_primary_mirror': ['*']},
                        {'local_primary_mirror': [0]}, {'local_primary_mirror': ['0' * 17]},
                        {'host': '-oPort=1'}, {'domain': '../vm'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                Config(dict(self.config.settings, windows=dict(host='fleet', domain='guest') | options), self.root)

    async def test_windows_heads_stay_reserved_until_their_own_display_detaches(self):
        settings = dict(self.config.settings, windows=dict(host='fleet', domain='guest', heads=[1, 0]))
        self.config = Config(settings, self.root)
        # The independent head may watch while the first controller is
        # connected. A second legacy keyboard cannot preempt the first.
        first = self.enroll('first', 'windows', ['display', 'keyboard'])
        second = self.enroll('second', 'windows', ['display'])
        third = self.enroll('third', 'windows', ['display', 'keyboard'])
        await self.start_service()
        _, one = await self.ready(first)
        _, two = await self.ready(second)
        reply, three = await self.ready(third)
        started = asyncio.Queue()

        async def stream(serial, remote, valid, **options):
            done = asyncio.Event()
            started.put_nowait((serial, remote[-1], done))
            await done.wait()

        async def joined(profile, head):
            serial, command, done = await asyncio.wait_for(started.get(), 1)
            self.assertEqual(serial, 'ipad:wifi:' + profile['key'])
            self.assertEqual(command, f'.local/bin/screenferry-serve-vm guest {head}')
            return done

        with patch('fleet_vm.serve_vm', stream):
            one.write(b'REQUEST\n')
            end_one = await joined(first, 1)
            two.write(b'REQUEST\n')
            await joined(second, 0)
            screens = self.service.screens
            survivor = screens[second['key']]
            # Losing a lease alone is not a detach. Decline without stealing
            # the live head or starting another broker.
            leases = self.service.roles.snapshot()
            session = leases['display', screens[first['key']].output].session
            self.service.roles.disconnect(session)
            remaining = self.service.roles.snapshot()
            three.write(b'REQUEST\n')
            self.assertTrue((await asyncio.wait_for(reply.readline(), 1)).startswith(b'ERROR '))
            self.assertEqual(self.service.roles.snapshot(), remaining)
            self.assertNotIn(third['key'], screens)
            self.assertTrue(started.empty())

            end_one.set()
            one.close()
            await asyncio.wait_for(screens[first['key']].owner, 1)
            three.write(b'REQUEST\n')
            await joined(third, 1)
            self.assertIs(screens[second['key']], survivor)
            survivor.owner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await survivor.owner
            self.assertNotIn(second['key'], screens)
            _, again = await self.ready(second)
            again.write(b'REQUEST\n')
            await joined(second, 0)

            # A lost CONTROL must cancel even a stalled launch, without
            # interrupting the newly rejoined display.
            owner = screens[third['key']].owner
            three.close()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(owner), 2)
            self.assertEqual(set(screens), {second['key']})

    async def test_single_windows_head_never_falls_back_to_the_other(self):
        first, second = [self.enroll(name, 'windows', ['display']) for name in ('first', 'second')]
        self.service.grants = self.config.grants()
        started = asyncio.Event()

        async def stream(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with patch('fleet_vm.serve_vm', stream):
            _, one = await self.ready(first)
            reply, two = await self.ready(second)
            one.write(b'REQUEST\n')
            await asyncio.wait_for(started.wait(), 1)
            two.write(b'REQUEST\n')
            self.assertTrue((await asyncio.wait_for(reply.readline(), 1)).startswith(b'ERROR '))
            self.assertEqual(set(self.service.screens), {first['key']})

    async def test_vm_pointer_clients_require_release_and_separate_grants(self):
        trackpad = self.enroll('trackpad', 'windows', ['trackpad'])
        self.service.grants = self.config.grants()
        target = '1' * 16
        queue = asyncio.Queue(8)
        self.service.screens[target] = Screen('virtio', 'windows', queue, asyncio.current_task())
        wrong, _ = await self.send(self.pad, 'POINTER1', 'desk trackpad ' + target)
        self.assertEqual(await asyncio.wait_for(wrong.read(), 1), b'DENIED\n')
        sources = []
        for profile, role in [(self.mouse, 'mouse'), (trackpad, 'trackpad')]:
            reader, writer = await self.send(profile, 'POINTER1', 'desk ' + role + ' ' + target)
            self.assertEqual(await asyncio.wait_for(reader.readline(), 1), b'OK windows\n')
            down = struct.pack('!BHHh', 1, 100, 45, 0)
            writer.write(down)
            generation, event = await asyncio.wait_for(queue.get(), 1)
            self.assertEqual(event, down)
            sources.append((generation, writer))
            if profile is self.mouse:
                denied, _ = await self.send(trackpad, 'POINTER1', 'desk trackpad ' + target)
                self.assertEqual(await asyncio.wait_for(denied.read(), 1), b'DENIED\n')
                writer.close()
                self.assertEqual(await asyncio.wait_for(queue.get(), 1), (generation, None))
        self.assertNotEqual(sources[0][0], sources[1][0])
        move = struct.pack('!BHHh', 0, 9, 8, 0)
        sources[1][1].write(move)
        self.assertEqual(await asyncio.wait_for(queue.get(), 1), (sources[1][0], move))
        del self.service.screens[target]
        sources[1][1].write(move)
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
        self.assertTrue(queue.empty())

    def test_no_implicit_windows_and_no_public_bind(self):
        config = Config(dict(workspace='only', address='10.0.0.1'), self.root)
        with self.assertRaises(ValueError):
            config.enroll(self.root / 'bad', 'windows', ['display'])
        for address in ('0.0.0.0', '127.0.0.1', '100.128.0.1', '8.8.8.8'):
            with self.assertRaises(ValueError):
                Config(dict(address=address, workspace='desk'), self.root)
