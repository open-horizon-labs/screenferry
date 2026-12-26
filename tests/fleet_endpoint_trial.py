"""Exercise a disposable endpoint against a fleet workspace's explicit mic→speaker test link.

Run only on a test workspace without a meeting or a recorder attached:
    python3 tests/fleet_endpoint_trial.py HOST.ts.net WORKSPACE
On the host, in the private workspace runtime, once the client joins:
    r=$(PYTHONPATH=host python3 -c 'import fleet_pipewire as p,sys; print(p.remote_name(sys.argv[1]))' WORKSPACE)
    pw-link -r "$r" -w "$r.mic:capture_MONO" "$r.speaker:playback_MONO"
Remove that test link afterwards (pw-link -r "$r" -d with the same ports).
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
import math
import operator
import os
from pathlib import Path
import statistics
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_endpoint
import fleet_pipewire
from fleet_audio import FleetAudio, Frame, Grant, FRAME_BYTES
from fleet_client import Tailnet


@asynccontextmanager
async def graph(workspace):
    remote = fleet_pipewire.remote_name(workspace)
    runtime = Path(os.environ['PIPEWIRE_RUNTIME_DIR'])
    with subprocess.Popen([sys.executable, fleet_pipewire.__file__, workspace]) as server:
        try:
            async with asyncio.timeout(2):
                while not (runtime / remote).is_socket():
                    if server.poll() is not None:
                        raise OSError('Private graph failed to start')
                    await asyncio.sleep(.01)
            yield remote
        finally:
            server.terminate()


async def ready(bridge):
    async with asyncio.timeout(2):
        while bridge.last_sink_ms is None:
            bridge.tick()
            await asyncio.sleep(.02)


def _tones():
    # Each 10 ms window contains an integer number of cycles. Match both
    # phases since a lossy round trip shifts each marker by codec lookahead.
    for frequency in range(400, 3600, 100):
        step = math.tau * frequency / 48000
        pcm = struct.pack('<960h', *(round(12000 * math.sin(step * i)) for i in range(960)))
        yield (pcm, [math.sin(step * i) for i in range(0, 480, 4)],
               [math.cos(step * i) for i in range(0, 480, 4)])


def _detect(tones, sequence, data):
    # After two 6.5 ms lookaheads the first half is the preceding marker.
    samples = memoryview(data).cast('h')[:480:4]
    energy = sum(map(operator.mul, samples, samples))
    if energy < len(samples) * 500 ** 2:
        return 0
    power, symbol = max((sum(map(operator.mul, samples, sine)) ** 2 +
                         sum(map(operator.mul, samples, cosine)) ** 2, i)
                        for i, (_, sine, cosine) in enumerate(tones))
    if power < .6 * energy * len(samples) / 2:
        return 0
    return sequence - (sequence - symbol) % len(tones)


async def markers(bridge, packets, *, exact=False):
    tones = None if exact else list(_tones())
    mic, speaker = [Grant(bridge.workspace_id, 'test-peer', 1, role) for role in ('mic', 'speaker')]
    if not (bridge.grant(mic) and bridge.grant(speaker)):
        raise RuntimeError('Fixture grant failed')
    sent, samples = {}, []
    last = first = 0
    for sequence in range(1, 1501):
        # Use the synthetic graph as the test device clock. A separate timer
        # can lose markers locally before they ever enter the transport.
        await bridge.wait_for_graph()
        if not (bridge.refresh(mic) and bridge.refresh(speaker)):
            raise RuntimeError('Fixture grant expired')
        now = time.monotonic_ns() // 1_000_000
        sent[sequence] = now
        payload = (sequence.to_bytes(2, 'little') + bytes(FRAME_BYTES - 2) if exact
                   else tones[sequence % len(tones)][0])
        if not bridge.submit(Frame(mic, now, payload)):
            raise RuntimeError('Fixture input stalled')
        received = bridge.tick()
        if received is not None:
            data = received.payload
            index = int.from_bytes(data[:2], 'little') if exact else _detect(tones, sequence, data)
            if exact and index and (index not in sent or index <= last or data[2:] != bytes(FRAME_BYTES - 2)):
                raise ValueError('Corrupt, replayed or foreign marker')
            if index > last:
                first = first or index
                last = index
                samples.append(now - sent[index])
                if last - first + 1 >= packets:
                    return len(samples), last - first + 1, statistics.median(samples)
    raise TimeoutError('No complete marker run; check the host mic to speaker test link')


async def trial(client):
    async with graph('synthetic') as remote:
        with FleetAudio('synthetic') as bridge:
            await ready(bridge)
            endpoint = asyncio.create_task(fleet_endpoint.join(client, remote, mic=bridge.mic_node,
                                                               speaker=bridge.speaker_node))
            probe = asyncio.create_task(markers(bridge, 100))
            try:
                done, _ = await asyncio.wait((endpoint, probe), return_when=asyncio.FIRST_COMPLETED)
                if endpoint in done:
                    endpoint.result()
                count, span, median = probe.result()
                print(f'{count}/{span} distinct markers returned, median round trip {median} ms')
                if count < span * .9:
                    raise RuntimeError('Over 10% packet loss')
            finally:
                endpoint.cancel()
                probe.cancel()
                await asyncio.gather(endpoint, probe, return_exceptions=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('host')
    parser.add_argument('workspace')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(HOME=home, PIPEWIRE_RUNTIME_DIR=home, XDG_RUNTIME_DIR=home)
        asyncio.run(trial(Tailnet(args.host, args.workspace)))
