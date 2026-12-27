"""Kernel loopback, ephemeral HTTPS, and a deterministic Unix LocalAPI fixture.

Never contact real tailscaled, a desktop, an input device or a system graph.
"""
import asyncio
import base64
import importlib.util
from functools import partial
import io
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import aux_channels
import fleet_client
import fleet_opus
import fleet_pipewire
import fleet_tailnet
import receiver
import vm_pointer
from devices import digest
from fleet_client import Tailnet
from fleet_config import Config
from fleet_service import Service


NAME = 'desk.example.ts.net'
IP = '127.0.0.1'
PAD, PHONE, TABLET = '127.0.0.2', '127.0.0.3', '127.0.0.4'


def loopback_camera(case):
    """Exercise FleetCamera with no device file, decoder process or physical camera."""
    pin = dict(path='/dev/video42', rdev=os.makedev(81, 42), width=4, height=2)
    case.enterContext(patch('fleet_camera.FleetCamera.decoder_available', return_value=True))
    devices = case.enterContext(patch('fleet_camera.os', wraps=os))
    devices.stat.return_value = os.stat_result((0o020600,) + (0,) * 9, {'st_rdev': pin['rdev']})
    devices.access.return_value = True
    case.enterContext(patch('fleet_media.os', wraps=os)).open.return_value = 99
    case.enterContext(patch('fleet_camera._Decoder')).return_value.decode.return_value = bytes(range(12))
    output = case.enterContext(patch('fleet_camera._Loopback'))
    return pin, output


class TailnetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = dict(ID='host', DNSName=NAME + '.')
        self.status = dict(BackendState='Running', Self=self.host, TailscaleIPs=[IP])
        self.nodes = {ip: dict(StableID=node, Addresses=[ip + '/32'])
                      for ip, node in [(IP, 'client'), (PAD, 'pad'), (PHONE, 'phone'), (TABLET, 'tablet')]}
        self.requests = []
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), PATH=os.defpath,
                                     XDG_RUNTIME_DIR=str(self.root), PIPEWIRE_RUNTIME_DIR=str(self.root),
                                     clear=True))
        daemon = str(self.root / 'tailscaled.sock')
        self.api = await self.enterAsyncContext(await asyncio.start_unix_server(self.localapi, daemon))
        self.enterContext(patch.multiple(fleet_tailnet, _SOCKET=daemon, _INTERFACE=b'lo',
                                         _NETWORK=ipaddress.IPv4Network('127.0.0.0/8'), _RECHECK=.15))
        cert, key = str(self.root / 'test.crt'), str(self.root / 'test.key')
        await asyncio.to_thread(subprocess.run, ['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                                'ec_paramgen_curve:prime256v1', '-nodes', '-subj', '/CN=' + NAME,
                                '-addext', 'subjectAltName=DNS:' + NAME, '-days', '1',
                                '-keyout', key, '-out', cert], stderr=subprocess.DEVNULL, check=True)
        self.settings = dict(address=IP, workspace='desk', admission='tailnet', cert_file=cert,
                             key_file=key, windows=dict(host='unused', domain='guest'))
        self.config = Config(self.settings, self.root)
        self.service = Service(self.config)
        self.server = await self.enterAsyncContext(await self.service.listen(0))
        self.port = self.server.sockets[0].getsockname()[1]
        self.ctx = ssl.create_default_context(cafile=cert)

    async def asyncTearDown(self):
        await self.service.close()

    @unittest.skipUnless(os.getuid() and receiver.VIEWER.is_file() and all(shutil.which(c) for c in
                         ('sway', 'swaymsg', 'cc', 'pkg-config', 'wayland-scanner', 'ffmpeg')),
                         'Needs built viewer and private Sway input tools')
    async def test_native_windows_click_and_shift_survive_reattach_and_reopen(self):
        root = self.root
        self.enterContext(patch.dict(os.environ, XDG_SESSION_TYPE='wayland', WLR_BACKENDS='headless',
                                     WLR_RENDERER='pixman', SDL_VIDEODRIVER='wayland', SDL_RENDER_DRIVER='software',
                                     DBUS_SESSION_BUS_ADDRESS=f'unix:path={root}/no-login-bus',
                                     DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={root}/no-system-bus'))
        domain = str(uuid.uuid4())
        onscreen = asyncio.Queue()
        loop = asyncio.get_running_loop()

        async def stop(process):
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 3)

        async def command(*args):
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                         stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), 5)
            self.assertEqual(proc.returncode, 0, err.decode(errors='replace'))
            return out

        sway = await asyncio.create_subprocess_exec('sway', '-d', '-c', '/dev/null',
                                                    stderr=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(stop, sway)
        async with asyncio.timeout(4):
            while True:
                status = await sway.stderr.readline()
                self.assertTrue(status, 'Private Sway exited before publishing its sockets')
                wayland = next((p for p in root.glob('wayland-*') if p.is_socket()), None)
                ipc = next((p for p in root.glob('sway-ipc*') if p.is_socket()), None)
                if wayland and ipc:
                    break
        self.enterContext(patch.dict(os.environ, WAYLAND_DISPLAY=wayland.name, SWAYSOCK=str(ipc)))
        self.assertEqual(wayland.parent, root)
        self.assertEqual(ipc.parent, root)
        fixtures = Path(__file__).parent
        protocol = fixtures / 'fleet_input_seat.xml'
        header, implementation = root / 'fleet_input_seat.h', root / 'seat-protocol.c'
        await command('wayland-scanner', 'client-header', protocol, header)
        await command('wayland-scanner', 'private-code', protocol, implementation)
        flags = (await command('pkg-config', '--cflags', '--libs', 'wayland-client', 'xkbcommon')).decode().split()
        input_client = root / 'seat-input'
        await command('cc', '-I', root, fixtures / 'fleet_input_seat.c', implementation, *flags, '-o', input_client)
        gestures = await asyncio.create_subprocess_exec(input_client, stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(stop, gestures)
        self.assertEqual(await asyncio.wait_for(gestures.stdout.readline(), 3), b'PRIVATE SEAT READY\n')

        frame = root / 'blue.h264'
        frame.write_bytes(await command('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=320x240',
                                        '-frames:v', '1', '-c:v', 'libx264', '-threads', '1',
                                        '-preset', 'ultrafast', '-profile:v', 'baseline',
                                        '-tune', 'zerolatency', '-f', 'h264', '-'))
        native, pointer = [self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)) for _ in range(2)]
        for channel, name in ((native, 'native-events.sock'), (pointer, 'pointer-events.sock')):
            channel.bind(str(root / name))
            channel.setblocking(False)
        target = fixtures / 'fleet_input_target.py'
        relay = await asyncio.create_subprocess_exec(sys.executable, target, 'link', root, domain,
                                                      stderr=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(stop, relay)
        self.assertEqual(await asyncio.wait_for(relay.stderr.readline(), 3), b'VM pointer relay ready\n')
        self.config.remote['windows'] = {1: (sys.executable, str(target), 'bridge', str(root), domain, str(frame))}
        with_mcp = importlib.util.find_spec('mcp') is not None
        if with_mcp:
            from agent_mcp import Desktop, server
            from mcp.shared.memory import create_connected_server_and_client_session
        self.enterContext(patch.object(fleet_client, 'Tailnet', partial(Tailnet, port=self.port)))
        self.enterContext(patch.object(socket, 'gethostbyname', return_value=IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        seat = digest('tailscale:client')

        async def find_viewer():
            tree = json.loads(await command('swaymsg', '-t', 'get_tree'))

            def walk(node):
                if node.get('app_id') == 'screenferry-view':
                    yield node
                for child in node['nodes'] + node['floating_nodes']:
                    yield from walk(child)

            windows = list(walk(tree))
            self.assertEqual(len(windows), 1)
            return windows[0]

        async def verify_click_and_shift():
            window = await find_viewer()
            results = json.loads(await command('swaymsg', f'[con_id={window["id"]}]', 'focus'))
            self.assertTrue(all(r['success'] for r in results), results)
            gestures.stdin.write(b'click-shift\n')
            await gestures.stdin.drain()
            async with asyncio.timeout(4):
                down = struct.unpack('>BHHh', await loop.sock_recv(pointer, 7))
                up = struct.unpack('>BHHh', await loop.sock_recv(pointer, 7))
                keys = []
                while len(keys) < 2:
                    code, value, unused_x, unused_y = struct.unpack('>BHHh', await loop.sock_recv(native, 7))
                    self.assertNotIn(code, vm_pointer.POINTER, 'Mouse escaped to native QEMU input')
                    if code in (17, 18):
                        keys.append((code, value))
            self.assertEqual([down[0], up[0]], [1, 2])
            self.assertTrue(all(28000 < v < 37500 for v in (*down[1:3], *up[1:3])), (down, up))
            self.assertEqual(keys, [(17, 42), (18, 42)])  # evdev LEFTSHIFT
            return window['id']

        def viewer():
            cancel = threading.Event()
            ready = lambda: loop.call_soon_threadsafe(onscreen.put_nowait, True)
            task = asyncio.create_task(asyncio.to_thread(receiver.connect_fleet, NAME, 'desk', True, True,
                                                           cancel, ready, target='windows', reconnect=True))

            async def stop_viewer():
                cancel.set()
                await asyncio.gather(task, return_exceptions=True)

            self.addAsyncCleanup(stop_viewer)
            return task

        first = viewer()
        await asyncio.wait_for(onscreen.get(), 5)
        grant = self.service.controls[seat]
        first_window = await verify_click_and_shift()

        if with_mcp:
            agent = Desktop(Tailnet(NAME, 'desk', 'windows', self.port))
            self.enterContext(agent.connection)
            async with asyncio.timeout(6), create_connected_server_and_client_session(server(agent)) as client:
                while not self.service.viewers('windows'):
                    await asyncio.sleep(.01)
                shot = await client.call_tool('list_windows', {})
                self.assertFalse(shot.isError, shot.content[0].type)
                meta = shot.structuredContent['screenshot']
                self.assertEqual((meta['width'], meta['height'], meta['clickable']), (320, 240, True))
                self.assertEqual([part.type for part in shot.content], ['text'])
                click = dict(window_id=meta['window_id'], screenshot_id=meta['screenshot_id'], x=80, y=180)
                self.assertFalse((await client.call_tool('click', click)).isError)
                events = [struct.unpack('>BHHh', await loop.sock_recv(pointer, 7)) for _ in range(2)]
                self.assertEqual([event[0] for event in events], [1, 2])
                for _, x, y, _ in events:
                    self.assertAlmostEqual(x / 65535, .25, delta=.01)
                    self.assertAlmostEqual(y / 65535, .75, delta=.01)

        # The child dies; actual fleet_vm and receiver code retire only DATA.
        _, interrupt = await asyncio.open_unix_connection(root / 'drop-data.sock')
        interrupt.close()
        await interrupt.wait_closed()
        await asyncio.wait_for(onscreen.get(), 5)
        self.assertIs(self.service.controls[seat], grant)
        second_window = await verify_click_and_shift()
        self.assertNotEqual(first_window, second_window)
        if with_mcp:
            old = await agent.request('screenshot', window_id=meta['window_id'])
            self.assertIn('error', old)

        # A regular window close terminates the receiver; a normal reopen
        # gets a new CONTROL grant and the same scoped aux mouse route.
        await command('swaymsg', f'[con_id={second_window}]', 'kill')
        await asyncio.wait_for(first, 4)
        await asyncio.wait_for(grant.retired.wait(), 4)
        second = viewer()
        await asyncio.wait_for(onscreen.get(), 5)
        self.assertIsNot(self.service.controls[seat], grant)
        third_window = await verify_click_and_shift()
        self.assertNotEqual(second_window, third_window)
        await command('swaymsg', f'[con_id={third_window}]', 'kill')
        await asyncio.wait_for(second, 4)

    async def localapi(self, reader, writer):
        try:
            header = await reader.readuntil(b'\r\n\r\n')
            path = header.split(b' ')[1].decode('ascii')
            self.requests.append(path)
            if path == '/localapi/v0/status?peers=false':
                response = self.status
            elif path == '/localapi/v0/status':
                response = self.status | {'Peer': {'key': {'ID': 'pad', 'DNSName': 'tablet.example.ts.net.'}}}
            elif path.startswith('/localapi/v0/cert/' + NAME + '?'):
                response = (self.root / 'test.key').read_bytes() + (self.root / 'test.crt').read_bytes()
            else:
                addr = path.removeprefix('/localapi/v0/whois?addr=')
                ip, _, port = addr.partition(':')
                node = self.nodes.get(ip) if port.isdecimal() else None
                response = {'Node': node} if node else None
            status = '200 OK' if response else '404 Not Found'
            body = response if isinstance(response, bytes) else json.dumps(response).encode()
            writer.write(f'HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)
            await writer.drain()
        finally:
            writer.close()

    async def send(self, line, ip=PAD):
        reader, writer = await asyncio.open_connection(IP, self.port, ssl=self.ctx, server_hostname=NAME,
                                                       local_addr=(ip, 0))
        self.addCleanup(writer.close)
        writer.write((line + '\n').encode('ascii'))
        return reader, writer

    async def denied(self, line, ip=PAD):
        reader, _ = await self.send(line, ip)
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'DENIED\n')

    def test_modes_are_disjoint(self):
        self.assertFalse((self.config.directory / 'host.key').exists())
        with self.assertRaises(ValueError):
            self.config.enroll(self.root / 'private', 'linux', ['mic'])
        for options in [dict(admission='auto'), dict(address='0.0.0.0'), dict(address='10.0.0.1'),
                        dict(accessibility={'windows': 'user@unused'}), dict(cert_file='relative.pem')]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                Config(self.settings | options, self.root)
        for name in ['127.0.0.1', 'desk', 'example.com', 'desk.bad.ts.net.example', '*.example.ts.net']:
            with self.subTest(name=name), self.assertRaises(ValueError):
                Tailnet(name, 'desk')

    async def test_tailnet_agent_no_profile_no_video_and_peer_loss(self):
        import agent_api
        config = Config(self.settings | {'applications': {'windows': 'guest'}}, self.root)
        self.assertEqual(config.agents['windows'], 'guest')
        self.assertEqual(Config(self.settings | {'accessibility': {'windows': 'guest'}},
                                self.root).agents['windows'], 'guest')
        self.service.config = config
        provider = '''
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    print(json.dumps({'op':req['op']}),flush=True)
'''
        with patch.object(agent_api, '_command', return_value=[sys.executable, '-c', provider]) as launch:
            for bad in ['TAILNET ACCESS1 desk windows token', 'TAILNET ACCESS1 other windows',
                        'TAILNET ACCESS1 desk macos']:
                await self.denied(bad)
            with patch.dict(self.nodes[PAD], Expired=True):
                await self.denied('TAILNET ACCESS1 desk windows')
            reader, writer = await self.send('TAILNET ACCESS1 desk windows')
            self.assertEqual(await reader.readline(), b'OK windows\n')
            for req in [dict(op='list_windows'), dict(op='screenshot', window_id='w'),
                        dict(op='click', window_id='w', screenshot_id='s', x=1, y=0)]:
                data = agent_api.encode(req)
                writer.write(agent_api.SIZE.pack(len(data)) + data)
                size, = agent_api.SIZE.unpack(await reader.readexactly(4))
                self.assertEqual(json.loads(await reader.readexactly(size)), {'op': req['op']})
            launch.assert_called_once_with('windows', 'guest')
            self.assertFalse(self.service.screens)
            self.assertFalse(config.grants())
            self.nodes[PAD]['Expired'] = True
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'Needs MCP SDK')
    async def test_mcp_receiver_only_fallback_pins_data_and_rejects_replay(self):
        from agent_mcp import Desktop, server
        from mcp.shared.memory import create_connected_server_and_client_session

        control, writer = await self.ready(PAD, 'display,mouse')
        key = digest('tailscale:pad')
        self.service.linux = Mock()
        self.service.linux.poll.return_value = None
        writer.write(b'REQUEST\n')
        async with asyncio.timeout(2):
            while key not in self.service.screens:
                await asyncio.sleep(.01)
        local, sender = await asyncio.open_unix_connection(self.root / 'daylight-display' / f'wifi-{key}.sock')
        self.addCleanup(sender.close)
        command, ticket = (await control.readline()).decode().split()
        self.assertEqual(command, 'START')
        data, stream = await self.send('TAILNET DATA desk linux ' + ticket)
        self.assertEqual(await data.readline(), b'OK\n')
        register = 'TAILNET VIEWER1 desk linux ' + ticket
        await self.denied(register, PHONE)
        await self.denied(register + '0')
        await self.denied(register.replace('linux', 'windows'))
        incoming, outgoing = await self.send(register)
        self.assertEqual(await incoming.readline(), b'OK\n')
        await self.denied(register)

        async def request():
            size = int.from_bytes(await incoming.readexactly(4), 'big')
            return json.loads(await incoming.readexactly(size))

        def respond(data):
            outgoing.write(len(data).to_bytes(4, 'big') + data)

        self.enterContext(patch('socket.gethostbyname', return_value=IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        desktop = Desktop(Tailnet(NAME, 'desk', port=self.port))
        self.enterContext(desktop.connection)
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
        async with asyncio.timeout(6), create_connected_server_and_client_session(server(desktop)) as client:
            listing = asyncio.create_task(client.call_tool('list_windows', {}))
            self.assertEqual(await request(), {'op': 'screenshot'})
            respond(b'{"screenshot_id":"one","width":1,"height":1,"clickable":true}')
            respond(png)
            shot = await listing
            self.assertEqual([part.type for part in shot.content], ['text'])
            info = shot.structuredContent['screenshot']
            window = info['window_id']
            self.assertTrue(window.startswith('viewer:' + key + ':'))
            self.assertNotIn(ticket, window)
            click = dict(window_id=window, screenshot_id='one', x=0, y=0)
            pending = asyncio.create_task(client.call_tool('click', click))
            self.assertEqual(await request(), dict(op='click', screenshot_id='one', x=0, y=0))
            respond(b'{"ok":true}')
            self.assertTrue((await pending).structuredContent['ok'])
            self.assertTrue((await client.call_tool('click', click)).isError)

            if shutil.which('tesseract') and importlib.util.find_spec('PIL'):
                from PIL import Image, ImageDraw, ImageFont
                canvas = Image.new('RGB', (600, 180), 'white')
                draw = ImageDraw.Draw(canvas)
                font = ImageFont.load_default(size=44)
                draw.text((10, 55), 'Continue', fill='black', font=font)
                draw.text((345, 55), 'Continue', fill='black', font=font)
                buf = io.BytesIO()
                canvas.save(buf, format='PNG')

                async def observe(tool, token, clickable=True, **args):
                    pending = asyncio.create_task(client.call_tool(tool, dict(window_id=window, **args)))
                    self.assertEqual(await request(), {'op': 'screenshot'})
                    respond(json.dumps(dict(screenshot_id=token, width=600, height=180,
                                            clickable=clickable)).encode())
                    respond(buf.getvalue())
                    result = await pending
                    self.assertFalse(result.isError, result.content)
                    return result

                read = await observe('inspect_window', 'two')
                self.assertEqual([part.type for part in read.content], ['text'])
                lines = read.structuredContent['ocr']['lines']
                self.assertEqual(' '.join(line['text'] for line in lines).count('Continue'), 2)
                label = dict(window_id=window, screenshot_id='two', text='Continue')
                self.assertTrue((await client.call_tool('click_text', label)).isError)
                region = dict(x=300, y=30, width=300, height=110)
                await observe('read_text', 'three', region=region)
                self.assertTrue((await client.call_tool('click_text', label)).isError)
                label['screenshot_id'] = 'three'
                wrong = dict(label, window_id='different')
                self.assertTrue((await client.call_tool('click_text', wrong)).isError)
                pending = asyncio.create_task(client.call_tool('click_text', label))
                pressed = await request()
                self.assertEqual((pressed['op'], pressed['screenshot_id']), ('click', 'three'))
                self.assertTrue(345 <= pressed['x'] < 550 and 55 <= pressed['y'] < 110)
                respond(b'{"ok":true}')
                self.assertTrue((await pending).structuredContent['ok'])
                self.assertTrue((await client.call_tool('click_text', label)).isError)
                await observe('read_text', 'four', clickable=False, region=region)
                self.assertTrue((await client.call_tool('click_text', dict(label, screenshot_id='four'))).isError)
                await observe('read_text', 'five', region=region)
                shot = await observe('screenshot', 'six')
                self.assertEqual(base64.b64decode(shot.content[0].data), buf.getvalue())
                self.assertTrue((await client.call_tool('click_text', dict(label, screenshot_id='five'))).isError)
            stream.close()
            self.assertEqual(await incoming.read(), b'')
            self.assertTrue((await client.call_tool('screenshot', {'window_id': window})).isError)
            await self.denied(register)

    def graph_listener(self):
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(str(self.root / fleet_pipewire.remote_name('desk')))
        listener.listen(32)
        return listener

    async def status_cli(self, exit_code):
        with (patch('sys.argv', ['fleet_client.py', NAME, 'desk', 'status']),
              patch('sys.stdout', io.StringIO()) as out, patch('sys.stderr', io.StringIO()) as err,
              patch('fleet_client.Tailnet', partial(Tailnet, port=self.port)),
              patch('socket.gethostbyname', return_value=IP),
              patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file'])):
            if exit_code:
                with self.assertRaises(SystemExit) as stopped:
                    await asyncio.to_thread(fleet_client.main)
                self.assertEqual(stopped.exception.code, exit_code)
            else:
                await asyncio.to_thread(fleet_client.main)
        if exit_code == 1:
            self.assertEqual(out.getvalue(), '')
            return err.getvalue()
        self.assertEqual(err.getvalue(), '')
        return json.loads(out.getvalue())

    async def test_camera_options_retry_only_after_legacy_eof_and_preserve_demand(self):
        client = Tailnet(NAME, 'desk', port=self.port)
        commands = []
        offer = b'TAILNET AUX1 desk linux 17 camera hevc blurred\n'
        legacy = b'TAILNET AUX1 desk linux 17 camera\n'

        async def server(line, reader, writer):
            commands.append(line)
            if line == offer and not reply:
                return
            writer.write((reply if line == offer else b'AUX1 OK\n') + b'DEMAND 0\n')
            await writer.drain()

        def receive():
            with client.camera('17', hevc=True, blurred=True) as (peer, fmt):
                self.assertEqual(tuple(fmt), expected)
                with peer.makefile('rb') as stream:
                    self.assertEqual(stream.readline(), b'DEMAND 0\n')
                raise BrokenPipeError('after handshake')

        with (patch.object(self.service, '_tailnet', server),
              patch('socket.gethostbyname', return_value=IP),
              patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file'])):
            for reply, expected in ((b'', ('h264', 640, 360, 15, False)),
                                    (b'AUX1 OK hevc blurred cam=1280x720@30\n', ('hevc', 1280, 720, 30, True)),
                                    (b'AUX1 OK cam=640x360@15\n', ('h264', 640, 360, 15, False))):
                commands.clear()
                with self.subTest(reply=reply), self.assertRaisesRegex(BrokenPipeError, 'after handshake'):
                    await asyncio.to_thread(receive)
                self.assertEqual(commands, [offer] if reply else [offer, legacy])
            for reply in (b'AUX1 OK hevc cam=9999x9999@30\n', b'AUX1 OK blurred cam=640x360@0\n',
                          b'AUX1 OK opus\n'):
                commands.clear()
                with self.assertRaises(ValueError):
                    await asyncio.to_thread(receive)
                self.assertEqual(commands, [offer])

    async def test_aux_opus_fallback_only_reconnects_after_handshake_failure(self):
        client = Tailnet(NAME, 'desk', port=self.port)
        raw = struct.pack('!QI', 42, 1920) + bytes(range(240)) * 8
        offer = b'TAILNET AUX1 desk linux 17 speaker opus\n'
        legacy = b'TAILNET AUX1 desk linux 17 speaker\n'
        commands = []

        async def old_server(line, reader, writer):
            commands.append(line)
            if line == offer and reject:
                return  # EOF before the acknowledgement
            writer.write(b'AUX1 OK\n' + raw)
            await writer.drain()

        def receive():
            with client.aux('17', 'speaker') as (peer, opus):
                self.assertFalse(opus)
                with peer.makefile('rb') as stream:
                    self.assertEqual(stream.read(len(raw)), raw)
                raise BrokenPipeError('after handshake')

        with (patch.object(self.service, '_tailnet', old_server),
              patch('socket.gethostbyname', return_value=IP),
              patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']),
              patch.object(fleet_opus, 'available', return_value=True)):
            for reject in (False, True):
                commands.clear()
                with self.subTest(reject=reject), self.assertRaisesRegex(BrokenPipeError, 'after handshake'):
                    await asyncio.to_thread(receive)
                self.assertEqual(commands, [offer, legacy] if reject else [offer])

    async def test_status_cli_handles_older_and_invalid_replies_without_reserving(self):
        commands = []
        replies = {
            b'TAILNET ID desk linux\n': b'ID 0123456789abcdef\n',
            b'TAILNET MEDIA1 desk linux\n': b'DENIED\n',
            b'TAILNET SCREENS1 desk linux\n': b'SCREEN 0123456789abcdef ' + b'a' * 32 + b' -\nEND\n',
            b'TAILNET SCREENS1 desk linux mouse\n': b'private server text\n',
            b'TAILNET SCREENS1 desk linux trackpad\n': b'END\n',
        }

        async def older_peer(line, reader, writer):
            commands.append(line)
            writer.write(replies.get(line, b'DENIED\n'))

        with patch.object(self.service, '_tailnet', older_peer):
            status = await self.status_cli(2)
        self.assertCountEqual(commands, replies.keys())
        self.assertEqual(status, {
            'host': NAME, 'workspace': 'desk', 'target': 'linux', 'listener': 'verified',
            'media': None, 'inputScreens': {'keyboard': 1, 'mouse': None, 'trackpad': 0},
            'checkErrors': {'media': 'denied', 'mouse': 'invalid_reply'},
        })

    async def test_status_cli_redacts_transport_and_identity_errors(self):
        checks = [fleet_tailnet.connect(NAME, self.port), TimeoutError('private'),
                  ssl.SSLCertVerificationError('private'), ConnectionResetError('private'), EOFError('private')]
        with patch('fleet_tailnet.connect', side_effect=checks):
            status = await self.status_cli(2)
        self.assertIsNone(status['media'])
        self.assertEqual(status['inputScreens'], {'keyboard': None, 'mouse': None, 'trackpad': None})
        self.assertEqual(status['checkErrors'], {'media': 'timeout', 'keyboard': 'tls_error',
                                                 'mouse': 'connection_error', 'trackpad': 'connection_error'})
        self.assertNotIn('private', json.dumps(status))
        for exc in (EOFError('private'), ConnectionResetError('private')):
            with patch('fleet_tailnet.connect', side_effect=exc):
                error = await self.status_cli(1)
            self.assertEqual(error, 'fleet_client.py: Fleet listener not verified: connection_error\n')

    async def test_status_distinguishes_missing_graph_stale_socket_and_unbound_guest(self):
        with patch('socket.gethostbyname', return_value=IP), patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']):
            client = Tailnet(NAME, 'desk', port=self.port)
            empty = await self.status_cli(0)
            self.assertNotIn('checkErrors', empty)
            self.assertEqual(empty['media'], [])
            self.assertEqual(empty['inputScreens'], {'keyboard': 0, 'mouse': 0, 'trackpad': 0})
            listener = self.graph_listener()
            self.assertEqual((await asyncio.to_thread(client.status))['media'], ['mic', 'speaker'])
            with patch('fleet_media.shutil.which', return_value=None):
                self.assertEqual(await asyncio.to_thread(client.media_roles), set())
            listener.close()
            self.assertEqual(await asyncio.to_thread(client.media_roles), set())
            guest = Tailnet(NAME, 'desk', 'windows', port=self.port)
            guest_status = await asyncio.to_thread(guest.status)
            self.assertEqual(guest_status['media'], [])
            self.assertEqual(guest_status['inputScreens'], {'keyboard': 0, 'mouse': 0, 'trackpad': 0})
            self.assertNotIn('checkErrors', guest_status)
            with self.assertRaises(PermissionError):
                await asyncio.to_thread(Tailnet(NAME, 'other', port=self.port).status)
            self.assertFalse(self.service.controls)
            self.assertFalse(self.service.roles.snapshot())
            self.assertFalse(self.service.media.endpoint_pids())

    async def test_linux_preview_without_devices_sessions_or_permission(self):
        async def preview(expected):
            reader, _ = await self.send('TAILNET MEDIA1 desk linux')
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'ROLES ' + expected + b'\n')
            self.assertFalse(self.service.roles.snapshot())
            self.assertFalse(self.service.media.endpoint_pids())
            self.assertFalse(self.service.screens)

        with patch('subprocess.Popen', side_effect=AssertionError('preview started a process')), \
                patch('fleet_camera.FleetCamera.select', side_effect=AssertionError('preview opened a camera')):
            listener = self.graph_listener()
            await preview(b'mic,speaker')
            self.service.media._camera = dict(width=640, height=360, pipewire=True)
            await preview(b'mic,speaker')  # no mandatory processor configured
            self.service.media._camera = dict(path='/dev/video42', rdev=42, width=640, height=360)
            await preview(b'mic,speaker')  # a pathname is not a pinned video output
            with patch('fleet_camera.os', wraps=os) as devices:
                devices.stat.return_value = os.stat_result((0o020600,) + (0,) * 9, {'st_rdev': os.makedev(81, 42)})
                devices.access.return_value = True
                await preview(b'mic,speaker')
                self.service.media._camera['rdev'] = os.makedev(81, 42)
                await preview(b'mic,speaker,camera')
                listener.close()
                await preview(b'camera')  # independent pinned loopback output
                devices.access.return_value = False
                await preview(b'-')
                devices.open.assert_not_called()
            for command in ('TAILNET MEDIA1 other linux', 'TAILNET MEDIA1 desk linux ',
                            'TAILNET MEDIA1 desk linux -', 'TAILNET MEDIA1 desk linux mic,mic'):
                await self.denied(command)
            del self.nodes[PAD]
            await self.denied('TAILNET MEDIA1 desk linux')

    async def test_preview_tracks_offline_camera_installation_without_starting_it(self):
        script = self.root / 'blurcam-nv12.py'
        python = self.root / 'venv/bin/python'
        model = self.root / '.cache/blurcam/onnx/model.onnx'
        self.service.media._camera = dict(pipewire=True, width=640, height=360, blurcam=str(script))

        async def preview(expected):
            reader, _ = await self.send('TAILNET MEDIA1 desk linux')
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'ROLES ' + expected + b'\n')
            self.assertFalse(self.service.roles.snapshot())
            self.assertFalse(self.service.media.endpoint_pids())

        with patch('subprocess.Popen', side_effect=AssertionError('preview launched a processor')):
            listener = self.graph_listener()
            await preview(b'mic,speaker')
            script.write_text('raise AssertionError("not a preview command")')
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            await preview(b'mic,speaker')
            model.parent.mkdir(parents=True)
            model.touch()
            await preview(b'mic,speaker')
            model.write_bytes(b'local model')
            await preview(b'mic,speaker')  # Same name, physical camera only.
            script.write_text('mode = "--screenferry-nv12"\nraise AssertionError("preview ran adapter")')
            await preview(b'mic,speaker,camera')
            python.unlink()
            await preview(b'mic,speaker')
            python.symlink_to(sys.executable)
            await preview(b'mic,speaker,camera')
            listener.close()
            await preview(b'-')
            (self.root / fleet_pipewire.remote_name('desk')).unlink()
            self.graph_listener()
            script.unlink()
            await preview(b'mic,speaker')
        # The role disappeared between discovery and Join. A missing adapter
        # or model must not start a decoder or leave a partial audio lease.
        with patch('fleet_camera._Decoder', side_effect=AssertionError('started decoder')) as decoder:
            for missing in ('adapter', 'model'):
                if missing == 'model':
                    script.write_text('mode = "--screenferry-nv12"')
                    model.unlink()
                with self.subTest(missing=missing):
                    await self.denied('TAILNET MEDIA1 desk linux mic,camera')
                    decoder.assert_not_called()
                    self.assertFalse(self.service.roles.snapshot())
                    self.assertFalse(self.service.media.endpoint_pids())

    async def test_preview_missing_mic_processor_never_offers_unprocessed_audio(self):
        self.graph_listener()
        with patch.dict(os.environ, SCREENFERRY_FLEET_MIC_PROCESSING='voice-boost'), \
                patch.dict(sys.modules, {'call_memory.live.fleet_voice': None}), self.assertLogs(level='WARNING'):
            reader, _ = await self.send('TAILNET MEDIA1 desk linux')
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'ROLES speaker\n')
        await self.denied('TAILNET MEDIA1 desk linux mic')
        self.assertFalse(self.service.media.endpoint_pids())
        self.assertFalse(self.service.roles.snapshot())

    async def test_windows_audio_requires_a_dedicated_bound_guest(self):
        with patch.object(self.service.media, 'linux_roles', side_effect=AssertionError('wrong target')):
            reader, _ = await self.send('TAILNET MEDIA1 desk windows')
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'ROLES -\n')
        await self.denied('TAILNET MEDIA1 other windows')
        await self.denied('TAILNET MEDIA1 desk windows', '127.0.0.99')
        await self.denied('TAILNET MEDIA1 desk windows mic')
        await self.denied('TAILNET MEDIA1 desk windows speaker')
        await self.denied('TAILNET MEDIA1 desk windows mic,speaker')
        await self.denied('TAILNET MEDIA1 desk windows camera')
        await self.denied('TAILNET MEDIA1 desk windows mic,camera')
        await self.denied('TAILNET AUX1 desk windows 1 camera')
        self.assertFalse(self.service.roles.snapshot())
        self.assertFalse(self.service.media.endpoint_pids())
        await self.denied('TAILNET AUX1 desk windows 1 speaker')
        windows = self.settings['windows'] | {'audio_uuid': 'cc382cb7-fa36-4824-a2e3-9e806ce00d21'}
        settings = self.settings | {'windows': windows}
        for incompatible in [{'admission': 'profile'}, {'linux': {}}, {'macos': {}}, {'android': {}},
                             {'windows': windows | {'audio_uuid': 'guest'}}]:
            with self.assertRaises(ValueError):
                Config(settings | incompatible, self.root)
        config = Config(settings, self.root)
        self.assertEqual(config.targets, ('windows',))
        service = Service(config)
        self.addAsyncCleanup(service.close)
        async with await service.listen(0) as server:
            self.port = server.sockets[0].getsockname()[1]
            with patch('socket.gethostbyname', return_value=IP), patch.dict(os.environ, SSL_CERT_FILE=settings['cert_file']):
                client = Tailnet(NAME, 'desk', 'windows', port=self.port)
                self.assertEqual(await asyncio.to_thread(client.media_roles), frozenset())
                await asyncio.to_thread(client.probe)
            for line in ('MEDIA1 desk linux', 'MEDIA1 desk linux mic', 'MEDIA1 desk windows speaker', 'MEDIA1 desk windows camera',
                         'MEDIA1 desk windows mic,mic', 'AUX1 desk windows 1 camera', 'AUX1 desk linux 1 mic'):
                await self.denied('TAILNET ' + line)
            self.assertFalse(service.roles.snapshot())

    async def test_windows_camera_without_audio_publishes_only_the_granted_lane(self):
        pin, output = loopback_camera(self)
        config = Config(self.settings | {'camera': pin}, self.root)
        self.assertEqual(config.targets, ('windows',))
        service = Service(config)
        self.addAsyncCleanup(service.close)
        server = await self.enterAsyncContext(await service.listen(0))
        self.port = server.sockets[0].getsockname()[1]
        with patch('fleet_pipewire.listening', side_effect=AssertionError('queried Linux graph')):
            reader, _ = await self.send('TAILNET MEDIA1 desk windows')
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'ROLES camera\n')
        for line in ('MEDIA1 desk linux camera', 'MEDIA1 desk windows mic,camera',
                     'MEDIA1 desk windows camera,camera', 'AUX1 desk windows 1 mic'):
            await self.denied('TAILNET ' + line)
        output.assert_not_called()
        self.assertFalse(service.roles.snapshot())

        reader, control = await self.send('TAILNET MEDIA1 desk windows camera')
        reply = await asyncio.wait_for(reader.readline(), 1)
        self.assertRegex(reply, rb'^GRANTED [1-9][0-9]*\n$')
        lease = int(reply.split()[1])
        output.assert_called_once_with(99, pin['rdev'], 4, 2)
        busy, _ = await self.send('TAILNET MEDIA1 desk windows', PHONE)
        self.assertEqual(await asyncio.wait_for(busy.read(), 1), b'ROLES -\n')
        await self.denied('TAILNET MEDIA1 desk windows camera', PHONE)
        delivered = threading.Event()
        output.return_value.write.side_effect = lambda frame: delivered.set()
        lane, peer = await self.send(f'TAILNET AUX1 desk windows {lease} camera')
        self.assertEqual(await asyncio.wait_for(lane.readline(), 1), b'AUX1 OK\n')
        keyframe = b'\0\0\1\x67\x42\0\0\1\x68\x80\0\0\1\x65\x80'
        peer.write(struct.pack('!QI', 1, len(keyframe)) + keyframe)
        self.assertTrue(await asyncio.to_thread(delivered.wait, 1))
        output.return_value.write.assert_any_call(bytes(range(12)))
        control.close()
        self.assertEqual(await asyncio.wait_for(lane.read(), 1), b'')
        self.assertFalse(service.roles.snapshot())
        self.assertFalse(service.media.endpoint_pids())

    async def test_public_client_checks_tls_then_both_legs_without_a_display(self):
        with patch('socket.gethostbyname', return_value=IP), patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']):
            client = Tailnet(NAME, 'desk', port=self.port)
            self.assertEqual(await asyncio.to_thread(client.identity), digest('tailscale:client'))
            await asyncio.to_thread(client.probe)
            self.assertFalse(self.service.screens)
            self.assertFalse(self.service.roles.snapshot())
            impostor = Tailnet('other.example.ts.net', 'desk', port=self.port)
            # Rejecting the hostname also sends an alert to the server.
            with self.assertLogs('asyncio', level='ERROR') as logs:
                with self.assertRaises(ssl.SSLCertVerificationError):
                    await asyncio.to_thread(impostor.identity)
                await asyncio.sleep(0)
            self.assertIsInstance(logs.records[0].exc_info[1], ssl.SSLError)

    @unittest.skipUnless(shutil.which('tailscale'), 'requires the Tailscale CLI')
    async def test_tailscale_cert_from_the_same_daemon_without_profile_material(self):
        service = Service(Config(dict(address=IP, workspace='desk', admission='tailnet'), self.root))
        async with await service.listen(0) as server:
            self.port = server.sockets[0].getsockname()[1]
            reader, _ = await self.send('TAILNET ID desk linux')
            self.assertEqual(await reader.readline(), f'ID {digest("tailscale:pad")}\n'.encode())
        await service.close()
        self.assertTrue(any(path.startswith('/localapi/v0/cert/' + NAME + '?') for path in self.requests))
        self.assertFalse((self.config.directory / 'host.key').exists())

    async def test_lookup_is_by_socket_only_and_rejects_routes_or_expired_nodes(self):
        reader, writer = await self.send('TAILNET ID desk linux')
        self.assertEqual(await reader.readline(), f'ID {digest("tailscale:pad")}\n'.encode())
        port = writer.get_extra_info('sockname')[1]
        self.assertIn(f'/localapi/v0/whois?addr={PAD}:{port}', self.requests)
        for change in [dict(Addresses=[PHONE + '/32'], AllowedIPs=[PAD + '/32']),
                       dict(StableID='host'), dict(StableID=None), dict(Expired=True),
                       dict(KeyExpiry='2001-01-01T00:00:00Z'), dict(Addresses='127.0.0.2/32')]:
            with self.subTest(change=change), patch.dict(self.nodes[PAD], change):
                await self.denied('TAILNET ID desk linux')
        for change in [dict(BackendState='Stopped'), dict(TailscaleIPs=[PHONE]), dict(Self={}),
                       dict(Self=dict(self.host, ID='different-local-node'))]:
            with self.subTest(change=change), patch.dict(self.status, change):
                await self.denied('TAILNET ID desk linux')
        with patch.object(fleet_tailnet, '_INTERFACE', b'tailscale0'):
            await self.denied('TAILNET ID desk linux')
        await self.denied('TAILNET ID desk linux', '127.0.0.7')
        self.api.close()
        await self.denied('TAILNET ID desk linux')

    async def test_no_claimed_identity_or_implicit_roles(self):
        for line in ['PROXY TCP4 127.0.0.3 127.0.0.1 1212 47834', 'X-Forwarded-For: 127.0.0.3',
                     'CONTROL ' + 'a' * 16 + ' ' + 'b' * 64 + ' PRIVATE desk linux',
                     'AUX1 ' + 'a' * 16 + ' ' + 'b' * 64 + ' desk phone 1 mic',
                     'TAILNET ID desk linux phone', 'TAILNET CONTROL other linux display',
                     'TAILNET CONTROL desk linux display,display', 'TAILNET CONTROL desk linux keyboard',
                     'TAILNET CONTROL desk linux display,accessibility', 'TAILNET CONTROL desk linux display,mic',
                     'TAILNET CONTROL desk windows display cmd', 'TAILNET CONTROL desk macos display',
                     'TAILNET ACCESS1 desk linux', 'TAILNET MEDIA1 desk linux mic,recording',
                     'TAILNET MEDIA1 desk windows mic', 'TAILNET AUX1 desk linux phone 2 mic',
                     'TAILNET AUX1 desk linux 2 camera opus', 'TAILNET AUX1 desk linux 2 mic unknown',
                     'TAILNET AUX1 desk linux 2 speaker opus opus',
                     'TAILNET AUX1 desk linux 2 usb', 'TAILNET POINTER1 desk linux keyboard self']:
            with self.subTest(line=line):
                await self.denied(line)
        self.assertFalse(self.service.controls)
        self.assertFalse(self.service.roles.snapshot())

    async def ready(self, ip, roles='display', target='linux'):
        reader, writer = await self.send(f'TAILNET CONTROL desk {target} {roles}', ip)
        challenge = await asyncio.wait_for(reader.readline(), 1)
        self.assertRegex(challenge, rb'^PROBE [a-f0-9]{32}\n$')
        ticket = challenge.decode().split()[1]
        line = f'TAILNET DATA desk {target} {ticket}'
        await self.denied(line, PHONE)
        other = 'windows' if target == 'linux' else 'linux'
        await self.denied(f'TAILNET DATA desk {other} {ticket}', ip)
        data, _ = await self.send(line, ip)
        proof = await asyncio.wait_for(data.readline(), 1)
        self.assertRegex(proof, rb'^PROOF [a-f0-9]{32}\n$')
        writer.write(proof)
        self.assertEqual(await asyncio.wait_for(reader.readline(), 1), b'READY\n')
        stale, _ = await self.send(line, ip)
        self.assertEqual(await asyncio.wait_for(stale.read(), 1), b'')
        return reader, writer

    async def test_rejoin_waits_for_detach_without_displacing_a_live_screen(self):
        loop = asyncio.get_running_loop()
        detaching = asyncio.Event()
        release = threading.Event()

        def stop(*args):
            loop.call_soon_threadsafe(detaching.set)
            release.wait(3)

        self.service.linux = Mock()
        self.service.linux.poll.return_value = None
        self.service.linux.detach.side_effect = stop
        _, old = await self.ready(PAD)
        old.write(b'REQUEST\n')
        key = digest('tailscale:pad')
        async with asyncio.timeout(1):
            while key not in self.service.screens:
                await asyncio.sleep(.01)
        request = 'TAILNET CONTROL desk linux display'
        await self.denied(request)
        self.assertIn(key, self.service.screens)
        old.close()
        try:
            await asyncio.wait_for(detaching.wait(), 1)
            first, _ = await self.send(request, PAD)
            second, _ = await self.send(request, PAD)
            # Neither challenger may start a DATA exchange before teardown.
            reads = [asyncio.create_task(r.readline()) for r in (first, second)]
            done, _ = await asyncio.wait(reads, timeout=.05, return_when=asyncio.FIRST_COMPLETED)
            self.assertFalse(done)
        finally:
            release.set()
        denied, winner = sorted(await asyncio.wait_for(asyncio.gather(*reads), 1))
        self.assertEqual(denied, b'DENIED\n')
        self.assertRegex(winner, rb'^PROBE [a-f0-9]{32}\n$')
        self.assertNotIn(key, self.service.screens)
        self.assertFalse(self.service.roles.snapshot())

    async def test_display_role_selection_data_relay_and_reassigned_ip(self):
        control, writer = await self.ready(PAD, 'display,keyboard,trackpad')
        self.assertFalse(self.service.roles.snapshot())
        key = digest('tailscale:pad')
        self.service.linux = Mock()
        self.service.linux.poll.return_value = None
        writer.write(b'REQUEST\n')
        async with asyncio.timeout(1):
            while key not in self.service.screens:
                await asyncio.sleep(.01)
        self.assertEqual(self.service.linux.attach.call_args.kwargs['input_roles'], {'keyboard', 'trackpad'})
        self.assertEqual({role for role, slot in self.service.roles.snapshot()}, {'display', 'keyboard', 'trackpad'})
        local, sender = await asyncio.open_unix_connection(self.root / 'daylight-display' / f'wifi-{key}.sock')
        self.addCleanup(sender.close)
        command, ticket = (await asyncio.wait_for(control.readline(), 1)).decode().split()
        self.assertEqual(command, 'START')
        data, stream = await self.send('TAILNET DATA desk linux ' + ticket)
        self.assertEqual(await asyncio.wait_for(data.readline(), 1), b'OK\n')
        sender.write(b'fixture-frame')
        stream.write(b'fixture-input')
        self.assertEqual(await asyncio.wait_for(data.readexactly(13), 1), b'fixture-frame')
        self.assertEqual(await asyncio.wait_for(local.readexactly(13), 1), b'fixture-input')
        self.nodes[PAD]['StableID'] = 'replacement'
        self.assertEqual(await asyncio.wait_for(control.read(), 1), b'')
        self.assertEqual(await asyncio.wait_for(data.read(), 1), b'')
        self.assertEqual(await asyncio.wait_for(local.read(), 1), b'')
        async with asyncio.timeout(1):
            while self.service.roles.snapshot():
                await asyncio.sleep(.01)
        self.service.linux.detach.assert_called_once_with(*self.service.linux.attach.call_args.args)
        await self.denied('TAILNET DATA desk linux ' + ticket)

    async def test_resume_is_one_flat_display_request_not_a_grant(self):
        await self.denied('TAILNET CONTROL desk linux display,resume')
        self.service.linux = Mock()
        for route in ['CONTROL desk windows display,resume', 'CONTROL desk linux resume',
                      'CONTROL desk linux display,resume,spatial', 'CONTROL desk linux display,resume,resume',
                      'CONTROL desk linux display,keyboard,resume', 'CONTROL desk linux display,resume,mic',
                      'MEDIA1 desk linux display,resume']:
            await self.denied('TAILNET ' + route)
        device = digest('tailscale:pad')
        self.service.linux.poll.return_value = None
        _, writer = await self.ready(PAD, 'display,resume,mouse')
        self.assertFalse(self.service.roles.snapshot())
        for requested in (True, False):
            writer.write(b'REQUEST\n')
            async with asyncio.timeout(2):
                while device not in self.service.screens:
                    await asyncio.sleep(.01)
            args = self.service.linux.attach.call_args.kwargs
            self.assertIs(args['resume'], requested)
            self.assertEqual(args['input_roles'], {'mouse'})
            self.assertEqual({role for role, slot in self.service.roles.snapshot()}, {'display', 'mouse'})
            self.service.linux.poll.return_value = 0
            async with asyncio.timeout(2):
                while device in self.service.screens:
                    await asyncio.sleep(.01)
            self.service.linux.poll.return_value = None

    async def test_spatial_needs_pinned_linux_and_a_current_lease_for_both_legs(self):
        await self.denied('TAILNET CONTROL desk linux display,spatial')
        self.service.linux = Mock()
        self.service.linux.poll.return_value = None
        for grant in ['windows display,spatial', 'linux spatial', 'linux display,spatial,mouse',
                      'linux display,spatial,keyboard', 'linux display,spatial,spatial']:
            await self.denied('TAILNET CONTROL desk ' + grant)
        device = digest('tailscale:pad')
        for roles in ('display,spatial,trackpad', 'display,spatial'):
            reader, writer = await self.ready(PAD, roles)
            self.assertFalse(self.service.roles.snapshot())
            writer.write(b'REQUEST\n')
            async with asyncio.timeout(1):
                while device not in self.service.screens:
                    await asyncio.sleep(.01)
            args = self.service.linux.attach.call_args
            self.assertEqual(args.kwargs['input_roles'], {'trackpad'} if roles.endswith('trackpad') else set())
            self.assertEqual({role for role, slot in self.service.roles.snapshot()}, set(roles.split(',')))
            await self.denied('TAILNET POINTER1 desk linux mouse ' + device, TABLET)
            screens, _ = await self.send('TAILNET SCREENS1 desk linux mouse', TABLET)
            self.assertEqual(await asyncio.wait_for(screens.readline(), 1), b'END\n')
            lease = self.service.roles.snapshot()['spatial', 'SCREENFERRY-IPAD-' + device]
            self.assertEqual(lease.session.generation, args.args[2])
            local, sender = await asyncio.open_unix_connection(self.root / 'daylight-display' / f'wifi-{device}.sock')
            self.addCleanup(sender.close)
            command, ticket = (await asyncio.wait_for(reader.readline(), 1)).decode().split()
            self.assertEqual(command, 'START')
            data, stream = await self.send('TAILNET DATA desk linux ' + ticket)
            self.assertEqual(await asyncio.wait_for(data.readline(), 1), b'OK\n')
            stream.write(b'\x09')
            self.assertEqual(await asyncio.wait_for(local.readexactly(1), 1), b'\x09')
            fence = os.dup(args.kwargs['spatial_fd'])
            try:
                os.set_blocking(fence, False)
                with self.assertRaises(BlockingIOError):
                    os.read(fence, 1)
                if roles.endswith('trackpad'):
                    self.service.roles.revoke(lease.session, 'trackpad')
                else:
                    stream.close()
                    self.assertEqual(await asyncio.wait_for(local.read(), 1), b'')
                self.assertEqual(os.read(fence, 1), b'')
            finally:
                os.close(fence)
            writer.close()
            async with asyncio.timeout(2):
                while device in self.service.controls:
                    await asyncio.sleep(.01)
            self.assertFalse(self.service.roles.snapshot())
            self.service.linux.detach.assert_called_with(*args.args)

    async def input_fixture(self, role, target='linux', ip=PAD):
        self.enterContext(patch('socket.gethostbyname', return_value=IP))
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=self.settings['cert_file']))
        client = Tailnet(NAME, 'desk', target, port=self.port)
        key = digest('tailscale:' + self.nodes[ip]['StableID'])
        if target == 'linux':
            self.service.linux = Mock()
            self.service.linux.pin.workspace_id = 'desk'
            self.service.linux.poll.return_value = None
        else:
            async def present(*args, presented, **kwargs):
                presented()
                await asyncio.Future()

            self.enterContext(patch('fleet_vm.serve_vm', present))
        control, writer = await self.ready(ip, 'display,keyboard' if role == 'mouse' else 'display', target)
        writer.write(b'REQUEST\n')
        async with asyncio.timeout(1):
            while key not in self.service.screens:
                await asyncio.sleep(.01)
        self.assertEqual(await asyncio.to_thread(client.screens, role), [])

        async def attach(discover_as=role):
            _, sender = await asyncio.open_unix_connection(self.root / 'daylight-display' / f'wifi-{key}.sock')
            self.addCleanup(sender.close)
            command, ticket = (await asyncio.wait_for(control.readline(), 1)).decode().split()
            self.assertEqual(command, 'START')
            data, stream = await self.send(f'TAILNET DATA desk {target} {ticket}', ip)
            self.assertEqual(await asyncio.wait_for(data.readline(), 1), b'OK\n')
            screen, = await asyncio.to_thread(client.screens, discover_as)
            self.assertEqual(screen.device, key)
            if target == 'linux':
                self.assertEqual((screen.name, screen.head), ('tablet', None))
            else:
                self.assertEqual(screen.head, self.service.screens[key].head)
            self.assertNotEqual(screen.session, ticket)
            return screen, stream

        return client, key, attach

    async def hold_pointer(self, listener, mask):
        channel, seat = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(channel.close)
        self.addCleanup(seat.close)
        seat.settimeout(1)
        with patch('fleet_pointer._linux_channel', return_value=channel):
            peer = await asyncio.to_thread(listener.__enter__)
            self.addCleanup(listener.__exit__, None, None, None)
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), struct.pack('!BHHH', 19, 0, 0, mask))
        press = struct.pack('!BHHh', 1, 20, 30, 0)
        await asyncio.to_thread(peer.sendall, press)
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), press)
        return seat

    async def test_mouse_pins_data_despite_occupied_keyboard_and_releases_on_loss(self):
        client, key, attach = await self.input_fixture('mouse')
        screen, stream = await attach()
        self.assertEqual(await asyncio.to_thread(client.screens), [])
        self.assertEqual(await asyncio.to_thread(client.screens, 'trackpad'), [screen])
        with self.assertRaises(ValueError):
            await asyncio.to_thread(client.screens, 'mic')
        with self.assertRaises(ValueError):
            await asyncio.to_thread(client.pointer('keyboard', key).__enter__)
        await self.denied('TAILNET SCREENS1 desk linux mic', TABLET)
        await self.denied(f'TAILNET POINTER1 desk linux keyboard {key} {screen.session}', TABLET)
        await self.denied(f'TAILNET POINTER1 desk windows mouse {key} {screen.session}', TABLET)

        release = struct.pack('!BHHH', 19, 0, 0, 0)
        seat = await self.hold_pointer(client.point_at(screen), 2)
        self.assertEqual(await asyncio.to_thread(client.screens, 'mouse'), [])
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(client.point_at(screen).__enter__)
        self.assertIsNotNone(self.service.roles.selected('keyboard', key))
        stream.close()
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), release)
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), b'')
        async with asyncio.timeout(1):
            while self.service.controls[key].local_task or self.service.roles.selected('mouse', digest('tailscale:client')):
                await asyncio.sleep(.01)
        replacement, _ = await attach()
        self.assertNotEqual(screen.session, replacement.session)
        with self.assertRaises(PermissionError):
            await asyncio.to_thread(client.point_at(screen).__enter__)
        seat = await self.hold_pointer(client.point_at(replacement), 2)
        lease = self.service.roles.selected('display', self.service.screens[key].output)
        self.service.roles.revoke(lease.session, 'display')
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), release)
        self.assertEqual(await asyncio.to_thread(client.screens, 'mouse'), [])
        await self.denied(f'TAILNET POINTER1 desk linux mouse {key} {replacement.session}', TABLET)

    async def test_direct_trackpad_does_not_follow_replacement_linux_data(self):
        client, key, attach = await self.input_fixture('trackpad')
        screen, stream = await attach()
        with patch('fleet_pointer._linux_channel', side_effect=AssertionError('unbound input')):
            await self.denied(f'TAILNET POINTER1 desk linux trackpad {key}', TABLET)
            await self.denied('TAILNET POINTER1 desk linux mouse self', PAD)
        seat = await self.hold_pointer(client.pointer('trackpad', key), 4)
        source = digest('tailscale:client')
        self.assertIn(('trackpad', source), self.service.roles.snapshot())
        self.assertEqual(await asyncio.to_thread(client.screens, 'trackpad'), [])
        self.assertEqual(await asyncio.to_thread(client.screens, 'mouse'), [screen])
        stream.close()
        async with asyncio.timeout(1):
            while self.service.controls[key].local_task:
                await asyncio.sleep(.01)
        # Reattach without waiting for the old input lease to expire.
        replacement, _ = await attach('mouse')
        self.assertNotEqual(screen.session, replacement.session)
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), struct.pack('!BHHH', 19, 0, 0, 0))
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), b'')
        async with asyncio.timeout(1):
            while self.service.roles.selected('trackpad', source):
                await asyncio.sleep(.01)
        await self.denied(f'TAILNET POINTER1 desk linux trackpad {key} {screen.session}', TABLET)
        await self.denied(f'TAILNET POINTER1 desk windows trackpad {key} {replacement.session}', TABLET)
        seat = await self.hold_pointer(client.pointer('trackpad', key), 4)
        self.service.screens.pop(key)
        self.assertEqual(await asyncio.to_thread(seat.recv, 7), struct.pack('!BHHH', 19, 0, 0, 0))

    async def test_focused_keyboard_pins_data_attachment_and_releases_on_display_revocation(self):
        client, key, attach = await self.input_fixture('keyboard')
        screen, stream = await attach()
        status = await asyncio.to_thread(client.status)
        self.assertEqual(status['inputScreens']['keyboard'], 1)
        self.assertNotIn(key, json.dumps(status))
        self.assertNotIn(screen.session, json.dumps(status))
        channel, seat = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(channel.close)
        self.addCleanup(seat.close)
        seat.settimeout(1)
        press = struct.pack('!BHHH', 17, 0, 0, 4)
        with patch('fleet_pointer._linux_channel', return_value=channel):
            listener = client.keyboard(screen)
            peer = await asyncio.to_thread(listener.__enter__)
            self.addCleanup(listener.__exit__, None, None, None)
            self.assertEqual(await asyncio.to_thread(seat.recv, 7), struct.pack('!BHHH', 19, 0, 0, 1))
            await asyncio.to_thread(peer.sendall, press)
            self.assertEqual(await asyncio.to_thread(seat.recv, 7), press)
            self.assertEqual(await asyncio.to_thread(client.screens), [])
            self.assertEqual((await asyncio.to_thread(client.status))['inputScreens']['keyboard'], 0)
            await self.denied(f'TAILNET KEYBOARD1 desk linux {key} {screen.session}', TABLET)
            stream.close()
            self.assertEqual(await asyncio.to_thread(seat.recv, 7), struct.pack('!BHHH', 19, 0, 0, 0))
            self.assertEqual(await asyncio.to_thread(seat.recv, 7), b'')
        async with asyncio.timeout(1):
            while self.service.controls[key].local_task or self.service.screens[key].keyboard:
                await asyncio.sleep(.01)
        replacement, _ = await attach()
        self.assertNotEqual(replacement.session, screen.session)
        await self.denied(f'TAILNET KEYBOARD1 desk linux {key} {screen.session}', TABLET)
        await self.denied(f'TAILNET KEYBOARD1 desk windows {key} {replacement.session}', TABLET)
        await self.denied(f'TAILNET POINTER1 desk linux keyboard {key}', TABLET)
        channel, seat = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(seat.close)
        with patch('fleet_pointer._linux_channel', return_value=channel):
            reader, _ = await self.send(f'TAILNET KEYBOARD1 desk linux {key} {replacement.session}', TABLET)
            self.assertEqual(await asyncio.wait_for(reader.readline(), 1), b'OK linux\n')
            lease = self.service.roles.selected('display', self.service.screens[key].output)
            self.service.roles.revoke(lease.session, 'display')
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
            self.assertEqual(await asyncio.to_thread(client.screens), [])

    async def test_independent_pointer_loses_authority_when_identity_disappears(self):
        client, key, attach = await self.input_fixture('trackpad', 'windows', IP)
        screen, _ = await attach()
        queue = self.service.screens[key].queue
        display = self.service.roles.snapshot()
        await self.denied('TAILNET POINTER1 desk windows trackpad self', IP)
        await self.denied(f'TAILNET POINTER1 desk windows mouse {key}', TABLET)
        await self.denied(f'TAILNET POINTER1 desk linux trackpad {key} {screen.session}', TABLET)
        event = struct.pack('!BHHh', 1, 2, 3, 0)
        listener = client.pointer('trackpad', 'self')
        own = await asyncio.to_thread(listener.__enter__)
        try:
            self.assertIn(('trackpad', key), self.service.roles.snapshot())
            await asyncio.to_thread(own.sendall, event)
            generation, record = await asyncio.wait_for(queue.get(), 1)
            self.assertEqual(record, event)
        finally:
            await asyncio.to_thread(listener.__exit__, None, None, None)
        self.assertEqual(await asyncio.wait_for(queue.get(), 1), (generation, None))

        for role in ('mouse', 'trackpad'):
            reader, writer = await self.send(f'TAILNET POINTER1 desk windows {role} {key} {screen.session}', TABLET)
            self.assertEqual(await asyncio.wait_for(reader.readline(), 1), b'OK windows\n')
            writer.write(event)
            generation, record = await asyncio.wait_for(queue.get(), 1)
            self.assertEqual(record, event)
            self.assertIn((role, digest('tailscale:tablet')), self.service.roles.snapshot())
            with patch.dict(self.nodes):
                del self.nodes[TABLET]
                self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
                self.assertEqual(await asyncio.wait_for(queue.get(), 1), (generation, None))
        async with asyncio.timeout(1):
            while self.service.roles.snapshot() != display:
                await asyncio.sleep(.01)
        self.assertEqual(await asyncio.to_thread(client.screens, 'trackpad'), [screen])

    @unittest.skipUnless(all(shutil.which(cmd) for cmd in ('pipewire', 'pw-cat', 'pw-link', 'stdbuf')),
                         'requires private PipeWire tools')
    async def test_real_duplex_over_tls_display_churn_and_peer_loss(self):
        remote = fleet_pipewire.remote_name('desk')
        graph = self.enterContext(subprocess.Popen([sys.executable, fleet_pipewire.__file__, 'desk']))
        self.addCleanup(graph.terminate)
        async with asyncio.timeout(2):
            while not (self.root / remote).is_socket():
                self.assertIsNone(graph.poll())
                await asyncio.sleep(.01)
        control, _ = await self.send('TAILNET MEDIA1 desk linux mic,speaker', PHONE)
        reply = await asyncio.wait_for(control.readline(), 3)
        self.assertRegex(reply, rb'^GRANTED [1-9][0-9]*\n$')
        generation = int(reply.split()[1])
        prefix = f'TAILNET AUX1 desk linux {generation} '
        for line, ip in [(prefix + 'mic', PAD), (prefix + 'camera', PHONE),
                         (f'TAILNET AUX1 desk linux {generation + 1} mic', PHONE)]:
            bad, _ = await self.send(line, ip)
            self.assertEqual(await asyncio.wait_for(bad.read(), 1), b'')
        mic, tx = await self.send(prefix + 'mic', PHONE)
        speaker, _ = await self.send(prefix + 'speaker', PHONE)
        for lane in (mic, speaker):
            self.assertEqual(await asyncio.wait_for(lane.readline(), 1), b'AUX1 OK\n')
        await asyncio.to_thread(subprocess.run, ['pw-link', '-r', remote, fleet_pipewire.link_option(), remote + '.mic:capture_MONO',
                                                remote + '.speaker:playback_MONO'], check=True, timeout=2)

        async def exchange(marker):
            payload = marker * aux_channels.PCM_BYTES
            async with asyncio.timeout(1):
                while True:
                    tx.write(struct.pack('!QI', time.monotonic_ns() // 1000, len(payload)) + payload)
                    if (await aux_channels.read_frame(speaker, 'speaker'))[1] == payload:
                        break

        await exchange(b'a')
        self.service.linux = Mock()
        self.service.linux.poll.return_value = None
        displays = []
        for ip in (PAD, TABLET):
            _, writer = await self.ready(ip)
            displays.append(writer)
            writer.write(b'REQUEST\n')
        async with asyncio.timeout(1):
            while len(self.service.screens) != 2:
                await asyncio.sleep(.01)
        await exchange(b'b')
        for index, writer in enumerate(displays):
            writer.close()
            async with asyncio.timeout(1):
                while len(self.service.screens) != 1 - index:
                    await exchange(b'c')
            await exchange(b'd' if index == 0 else b'e')
        self.assertEqual(set(self.service.roles.snapshot()), {('mic', None), ('speaker', None)})
        del self.nodes[PHONE]
        self.assertEqual(await asyncio.wait_for(control.read(), 1), b'')
        await asyncio.wait_for(speaker.read(), 1)
        self.assertEqual(await asyncio.wait_for(mic.read(), 1), b'')
        self.assertFalse(self.service.roles.snapshot())
        await self.denied('TAILNET MEDIA1 desk linux mic,speaker', PHONE)
