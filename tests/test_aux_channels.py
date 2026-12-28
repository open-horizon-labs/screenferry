import asyncio
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import aux_channels as aux
from fleet_media import FleetMedia

KEY = 'a' * 16
TOKEN = 'b' * 64
PCM = bytes(range(240)) * 8
MIC = aux.Binding('desk', 'phone', 7, 'mic')
SPEAKER = aux.Binding('desk', 'phone', 7, 'speaker')
CAMERA = aux.Binding('desk', 'phone', 7, 'camera')


def request(role='mic', key=KEY, token=TOKEN, device='phone', workspace='desk', generation=7):
    return f'AUX1 {key} {token} {workspace} {device} {generation} {role}\n'.encode()


def frame(us, data=PCM):
    return struct.pack('!QI', us, len(data)) + data


class PortableWire(unittest.TestCase):
    def test_client_and_host_vectors(self):
        source = r'''
#include "AuxChannels.h"
#include <assert.h>
int main(void) {
    char request[384];
    const char *key = "aaaaaaaaaaaaaaaa";
    const char *token = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    size_t n = SFAuxRequest(request, sizeof request, key, token, "desk", "phone", 7, SFAuxMic);
    fwrite(request, 1, n, stdout);
    assert(!SFAuxRequest(request, 8, key, token, "desk", "phone", 7, SFAuxMic));
    assert(!SFAuxRequest(request, sizeof request, key, token, "desk\n", "phone", 7, SFAuxMic));
    assert(!SFAuxRequest(request, sizeof request, key, token, "desk", "phone", 7, 0));
    uint8_t header[12];
    SFAuxHeader(header, UINT64_C(0x1020304050607080), SFAuxPCMBytes);
    fwrite(header, 1, sizeof header, stdout);
    uint64_t us;
    assert(fread(header, 1, 12, stdin) == 12);
    assert(SFAuxSpeakerHeader(header, 12, &us, false) == 1920 && us == 123456789);
    assert(!SFAuxSpeakerHeader(header, 11, &us, false));
    header[8] = 1;
    assert(!SFAuxSpeakerHeader(header, 12, &us, false));
    uint8_t pcm[1920] = {0};
    assert(SFAuxPayload(SFAuxMic, pcm, sizeof pcm, false));
    assert(!SFAuxPayload(SFAuxMic, pcm, sizeof pcm - 1, false));
    uint8_t nal[] = {0, 0, 0, 1, 0x65};
    assert(SFAuxPayload(SFAuxCamera, nal, 5, false));
    assert(!SFAuxPayload(SFAuxCamera, nal, 4, false));
    assert(!SFAuxPayload(SFAuxCamera, nal, SFAuxMaxCamera + 1, false));
}
'''
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / 'wire'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', ROOT / 'ipados',
                            '-x', 'c', '-', '-o', exe], input=source.encode(), check=True)
            wire = subprocess.check_output([exe], input=frame(123456789)[:12])
            self.assertEqual(wire, request() + frame(0x1020304050607080)[:12])


class Channels(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pairs = {KEY: ('phone', TOKEN), 'c' * 16: ('ipad', 'd' * 64), 'e' * 16: ('android', 'f' * 64)}
        self.grants = {binding: time.monotonic() + 30 for binding in (MIC, SPEAKER)}
        self.received = asyncio.Queue()
        self.output = asyncio.Queue()
        self.closed = []

        async def consume(binding, us, data):
            await self.received.put((binding, us, data))

        async def produce(binding):
            self.assertEqual(binding, SPEAKER)
            return await self.output.get()

        self.host = aux.AuxChannels(self.pairs.get, self.grants.get, consume, produce, self.closed.append)

    async def connect(self, line, tls=True):
        # Local byte streams only. Stand in for the outer listener's TLS marker,
        # not the pin verification or TLS handshake itself.
        a, b = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=a)
        peer, client = await asyncio.open_connection(sock=b)
        if tls:
            writer.get_extra_info = lambda name: object() if name == 'ssl_object' else None
        task = asyncio.create_task(self.host.serve(line, reader, writer))

        async def cleanup():
            client.close()
            await asyncio.wait_for(task, 1)
            await client.wait_closed()
        self.addAsyncCleanup(cleanup)
        return peer, client, task

    async def accepted(self, role):
        peer, client, task = await self.connect(request(role))
        self.assertEqual(await asyncio.wait_for(peer.readline(), 1), b'AUX1 OK\n')
        return peer, client, task

    async def denied(self, line, tls=True):
        peer, _, task = await self.connect(line, tls)
        await asyncio.wait_for(task, 1)
        self.assertEqual(await peer.read(), b'')

    async def test_apple_camera_negotiation_and_reverse_demand(self):
        # Exercise the actual formatter and demand probe, not a hard-coded OK line.
        media = FleetMedia(None, self.pairs.get)
        demanded = False
        media._camera = dict(width=1280, height=720, fps=15, demand_check=lambda: demanded)
        route = SimpleNamespace(camera=Mock(), scope=('desk', 'phone', 7, 'camera'),
                                matches=CAMERA.__eq__, camera_demanded=None, guest_demand=None, deadlines={}, clocks={})
        media._owners['camera'] = route
        self.host.camera_start = media._camera_start
        self.host.camera_demand = media._camera_demand
        self.grants[CAMERA] = time.monotonic() + 10
        source = r'''
#include "AuxChannels.h"
#include <assert.h>
int main(int argc, char **argv) {
    char buf[384];
    if (argc == 1) {
        size_t n = SFAuxRequest(buf, sizeof buf, "aaaaaaaaaaaaaaaa",
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "desk", "phone", 7, SFAuxCamera);
        assert(n);
        fwrite(buf, 1, n, stdout);
        return 0;
    }
    SFAuxFormat f;
    assert(fgets(buf, sizeof buf, stdin));
    assert(SFAuxReply(SFAuxCamera, false, (uint8_t *)buf, strlen(buf), &f));
    assert(f.negotiated && f.camera.hevc == !strcmp(argv[1], "hevc") &&
           f.camera.width == 1280 && f.camera.height == 720 && f.camera.fps == 15);
    for (int i = 0; i < 3; ++i) {
        assert(fgets(buf, sizeof buf, stdin));
        assert(SFAuxDemand((uint8_t *)buf, strlen(buf)) == (i == 1));
    }
}
'''
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / 'camera'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', ROOT / 'ipados',
                            '-x', 'c', '-', '-o', exe], input=source.encode(), check=True)
            line = subprocess.check_output([exe])
            self.assertEqual(line, request('camera cam hevc'))
            for codec in ('hevc', 'h264'):
                media._hevc = codec == 'hevc'
                peer, client, task = await self.connect(line)
                reply = await asyncio.wait_for(peer.readline(), 1)
                route.camera.select.assert_called_with(*route.scope, codec=codec, skip_blur=False)
                # A lost probe must send standby rather than leave capture on.
                for demanded in (False, True, None):
                    reply += await asyncio.wait_for(peer.readline(), 1)
                    if demanded:
                        nal = b'\0\0\0\1\x26\x01\x80' if media._hevc else b'\0\0\1\x65\x80'
                        client.write(frame(100, nal))
                        self.assertEqual(await asyncio.wait_for(self.received.get(), 1), (CAMERA, 100, nal))
                subprocess.run([exe, codec], input=reply, check=True)
                client.close()
                await asyncio.wait_for(task, 1)

    async def test_audio_opus_offer_pcm_fallback(self):
        with patch.object(aux.fleet_opus, 'available', return_value=False):
            peer, client, _ = await self.connect(request('mic opus'))
            self.assertEqual(await asyncio.wait_for(peer.readline(), 1), b'AUX1 OK\n')
            client.write(frame(1))
            self.assertEqual(await asyncio.wait_for(self.received.get(), 1), (MIC, 1, PCM))
            speaker, _, _ = await self.connect(request('speaker opus'))
            self.assertEqual(await asyncio.wait_for(speaker.readline(), 1), b'AUX1 OK\n')
            await self.output.put((2, PCM))
            self.assertEqual(await asyncio.wait_for(speaker.readexactly(12 + len(PCM)), 1), frame(2))

    @unittest.skipUnless(aux.fleet_opus.available(), 'requires system libopus')
    async def test_audio_raw_opus_roundtrip(self):
        speaker, _, _ = await self.connect(request('speaker opus'))
        mic, client, _ = await self.connect(request('mic opus'))
        for peer in (speaker, mic):
            self.assertEqual(await asyncio.wait_for(peer.readline(), 1), b'AUX1 OK opus\n')
        await self.output.put((321, PCM))
        header = await asyncio.wait_for(speaker.readexactly(12), 1)
        us, size = struct.unpack('!QI', header)
        self.assertEqual(us, 321)
        self.assertTrue(1 <= size <= 4000)
        client.write(header + await asyncio.wait_for(speaker.readexactly(size), 1))
        binding, timestamp, pcm = await asyncio.wait_for(self.received.get(), 1)
        self.assertEqual((binding, timestamp, len(pcm)), (MIC, 321, 1920))
        self.assertTrue(any(pcm))

    async def test_phone_first_duplex_display_churn_and_removal(self):
        _, mic, mt = await self.accepted('mic')
        speaker, _, st = await self.accepted('speaker')
        displays = [aux.Binding('desk', tablet, 1, 'display') for tablet in ('ipad', 'android')]
        for i, display in enumerate(displays + displays):
            if i < 2:
                self.grants[display] = time.monotonic() + 30
            else:
                del self.grants[display]
                self.host.revoke(display.device_id, role='display')
            packet = frame(i)
            for chunk in (packet[:3], packet[3:17], packet[17:]):
                mic.write(chunk)
                await asyncio.sleep(0)
            await self.output.put((i, PCM))
            self.assertEqual(await asyncio.wait_for(speaker.readexactly(len(packet)), 1), packet)
            self.assertEqual(await asyncio.wait_for(self.received.get(), 1), (MIC, i, PCM))
        self.grants.clear()
        self.host.revoke('phone')
        await asyncio.wait_for(asyncio.gather(mt, st), 1)
        self.assertCountEqual(self.closed, [MIC, SPEAKER])
        self.assertEqual(await speaker.read(), b'')
        await self.denied(request('speaker'))
        await self.denied(request('mic', 'c' * 16, 'd' * 64, 'ipad'))

    async def test_denials_and_duplicate(self):
        await self.denied(request(), tls=False)
        for line in (request('camera'), request('display'), request('usb'), request('unknown'),
                     request(token='f' * 64), request(key='0' * 16), request(device='ipad'),
                     request(workspace='other'), request(generation=6), request(generation=2**64),
                     request('mic extra'), request().replace(b'AUX1', b'AUX0'),
                     request('mic', 'c' * 16, 'd' * 64), request('speaker', 'e' * 16, 'f' * 64, 'android')):
            await self.denied(line)
        for expiry in (time.monotonic() - 1, True, float('nan'), float('inf')):
            self.grants[MIC] = expiry
            await self.denied(request())
        self.grants[MIC] = time.monotonic() + 10
        await self.accepted('mic')
        await self.denied(request())
        self.assertFalse(self.closed)

    async def test_rotation_mid_frame_and_expiry_without_media(self):
        _, mic, task = await self.accepted('mic')
        mic.write(frame(1)[:27])
        await asyncio.sleep(0)
        self.pairs[KEY] = ('phone', '0' * 64)
        mic.write(frame(1)[27:])
        await asyncio.wait_for(task, 1)
        self.assertTrue(self.received.empty())
        self.pairs[KEY] = ('phone', TOKEN)
        self.grants[SPEAKER] = time.monotonic() + 0.1
        _, _, task = await self.accepted('speaker')
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.closed, [MIC, SPEAKER])

    async def test_direction_disconnect_and_independent_revocation(self):
        _, _, mt = await self.accepted('mic')
        _, client, st = await self.accepted('speaker')
        del self.grants[MIC]
        self.host.revoke('phone', role='mic')
        await asyncio.wait_for(mt, 1)
        self.assertEqual(self.closed, [MIC])
        client.write(b'x')
        await asyncio.wait_for(st, 1)
        _, client, st = await self.accepted('speaker')
        client.close()
        await asyncio.wait_for(st, 1)
        self.assertEqual(self.closed, [MIC, SPEAKER, SPEAKER])

    async def test_bad_lengths_truncation_replay_and_camera(self):
        self.grants[CAMERA] = time.monotonic() + 10
        for role, packet in [('mic', frame(1, b'x')), ('mic', frame(2)[:-1]),
                             ('camera', struct.pack('!QI', 1, aux.MAX_CAMERA + 1)),
                             ('camera', frame(1, b'not annex b')), ('camera', frame(1, b'\0\0\0\1'))]:
            _, client, task = await self.accepted(role)
            client.write(packet)
            client.write_eof()
            await asyncio.wait_for(task, 1)
            self.assertTrue(self.received.empty())
        _, client, task = await self.accepted('camera')
        nal = b'\0\0\1\x65'
        client.write(frame(7, nal) * 2)
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.received.get_nowait(), (CAMERA, 7, nal))
        self.assertTrue(self.received.empty())

    async def test_blocked_consumer_and_stalled_writer(self):
        entered = []

        async def block(binding, us, data):
            entered.append(us)
            await asyncio.Event().wait()

        self.host.consume = block
        with patch.object(aux, 'IO_TIMEOUT', 0.15):
            _, mic, task = await self.accepted('mic')
            mic.write(frame(1) + frame(2))
            await asyncio.wait_for(task, 1)
            self.assertEqual(entered, [1])
            produced = 0

            async def produce(binding):
                nonlocal produced
                produced += 1
                return produced, PCM

            self.host.produce = produce
            peer, _, task = await self.accepted('speaker')
            peer._transport.pause_reading()
            await asyncio.wait_for(task, 2)
            self.assertGreater(produced, 0)
            self.assertLess(produced, 5000)
            self.assertEqual(self.closed, [MIC, SPEAKER])
