"""KVMferry media on a disposable PipeWire graph, never personal devices."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_endpoint_trial as trial
import fleet_endpoint as endpoint
from fleet_audio import FleetAudio
import fleet_pipewire
import kvm_media

HOST = 'kvm-abcd.example.ts.net'


class Availability(unittest.TestCase):
    def test_unbound_or_unplugged_gadget_never_offers_capture(self):
        client = kvm_media.Client(HOST)
        status = dict(enabled=True, ready=True, state='configured')
        with patch.object(subprocess, 'run') as run:
            run.return_value.returncode = 0
            for change in ({'enabled': False}, {'ready': False}, {'state': 'not attached'}, {'state': 'suspended'}):
                run.return_value.stdout = json.dumps(status | change).encode()
                with self.assertRaises(kvm_media.Unavailable):
                    client.media_roles()
            run.return_value.stdout = json.dumps(status).encode()
            self.assertEqual(set(client.media_roles()), {'camera', 'speaker', 'mic'})
            run.return_value.stdout = b'sensitive error'
            with self.assertRaisesRegex(kvm_media.Unavailable, '^Unexpected USB status'):
                client.media_roles()

    def test_invalid_host_is_rejected_before_ssh(self):
        with self.assertRaises(ValueError):
            kvm_media.Client('root@other.example.ts.net')


# Replace only the SSH appliance end. A socket transports mic samples to the
# other process acting as the attached computer's audio output. Keep the first
# complete webcam frame so a real decoder can check the UVC profile.
PEER = r'''
from pathlib import Path
import socket, sys
role, root = sys.argv[1:]
src, dst = sys.stdin.buffer, sys.stdout.buffer
if role == 'speaker':
    link = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    link.bind(root + '/audio')
if role == 'mic':
    link = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
dst.write(b'READY\n'); dst.flush()
while True:
    if role == 'camera':
        n = int.from_bytes(src.read(4), 'big')
        assert 0 < n <= 524288
        frame = src.read(n)
        assert len(frame) == n
        dest = Path(root, 'frame.jpg')
        if not dest.exists():
            tmp = dest.with_suffix('.tmp')
            tmp.write_bytes(frame); tmp.rename(dest)
    elif role == 'mic':
        frame = src.read(1920)
        if not frame: break
        link.sendto(frame, root + '/audio')
    else:
        dst.write(link.recv(1920)); dst.flush()
'''


@unittest.skipUnless(all(shutil.which(p) for p in ('pipewire', 'pw-cat', 'pw-link', 'pw-dump', 'ffmpeg',
                                                   'gst-launch-1.0')), 'Requires PipeWire and GStreamer')
class PeripheralStreams(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=self.home, PIPEWIRE_RUNTIME_DIR=self.home,
                                     XDG_RUNTIME_DIR=self.home))
        self.remote = await self.enterAsyncContext(trial.graph('synthetic'))
        self.client = kvm_media.Client(HOST)

    async def test_changing_a_peer_or_device_aborts_before_capture(self):
        with FleetAudio('synthetic') as bridge:
            await trial.ready(bridge)
            with patch.object(kvm_media, '_command') as command:
                with self.assertRaises(PermissionError):
                    await endpoint.join(self.client, self.remote, mic=bridge.mic_node, expected={'mic': 'replaced'})
                command.assert_not_called()
            with patch.object(kvm_media, '_command', return_value=[sys.executable, '-c', 'print("offline")']):
                with self.assertRaises(kvm_media.Unavailable):
                    await endpoint.join(self.client, self.remote, mic=bridge.mic_node)
            self.assertEqual(subprocess.check_output(['pw-link', '-r', self.remote, '-l']), b'')

    async def test_three_channels_carry_mjpeg_and_duplex_audio_then_release(self):
        camera = await asyncio.to_thread(fleet_pipewire.VideoSource, 'synthetic', 640, 360)
        self.addCleanup(camera.close)
        pixels = bytes([128]) * (640 * 360 * 3 // 2)
        image = Path(self.home, 'frame.jpg')
        started = asyncio.Event()

        def cmd(host, op):
            self.assertEqual(host, HOST)
            return [sys.executable, '-c', PEER, op.split()[1], self.home]

        async def feed():
            while not image.exists():
                await asyncio.to_thread(camera.write, pixels)
                await asyncio.sleep(.04)

        with FleetAudio('synthetic') as bridge, patch.object(kvm_media, '_command', side_effect=cmd):
            await trial.ready(bridge)
            session = asyncio.create_task(endpoint.join(self.client, self.remote, ready=started.set,
                                          camera=camera.name, mic=bridge.mic_node, speaker=bridge.speaker_node))
            video = asyncio.create_task(feed())
            audio = asyncio.create_task(trial.markers(bridge, 12, exact=True))
            try:
                async with asyncio.timeout(8):
                    while not (video.done() and audio.done() and started.is_set()):
                        if session.done():
                            session.result()
                        await asyncio.sleep(.02)
                    video.result()
                    self.assertGreaterEqual(audio.result()[0], 4)
                    decoded = await asyncio.to_thread(subprocess.check_output, ['ffmpeg', '-v', 'error', '-xerror',
                        '-i', str(image), '-pix_fmt', 'gray', '-f', 'rawvideo', '-'], timeout=2)
                    self.assertEqual(len(decoded), 640 * 480)
                    self.assertLess(decoded[10 * 640 + 320], 20)  # 16:9 source, not stretched to 4:3
                    self.assertGreater(decoded[240 * 640 + 320], 100)
            finally:
                for task in (session, audio, video):
                    task.cancel()
                await asyncio.gather(session, audio, video, return_exceptions=True)
            self.assertEqual(subprocess.check_output(['pw-link', '-r', self.remote, '-l']), b'')
