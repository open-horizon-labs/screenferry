"""One SSH channel per selected peripheral. No media server on the tailnet."""
import asyncio
from contextlib import suppress
import fcntl
import json
import os
import secrets
import signal
import socket
import struct
import subprocess
import termios

import fleet_endpoint as endpoint
from fleet_audio import FRAME_BYTES, LEASE_MS, MAX_AGE_MS
from fleet_tailnet import hostname


class Webcam:
    codec = 'mjpeg'
    width, height, fps = 640, 480, 15


class Unavailable(OSError):
    """Only local diagnostic text, never SSH output."""


def _command(host, op):
    return ['tailscale', 'ssh', 'root@' + host, '/usr/local/bin/' + op]


def _stop(child):
    # tailscale ssh can exec or spawn ssh. Do not leave an orphaned media pipe.
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()


async def _lane(stack, host, role):
    local, remote = socket.socketpair()
    stack.callback(local.close)
    with remote:
        child = subprocess.Popen(_command(host, 'kvmferry ' + role), stdin=remote, stdout=remote,
                                 stderr=subprocess.DEVNULL, start_new_session=True,
                                 env=dict(os.environ, SSH_ASKPASS_REQUIRE='never'))
        stack.callback(_stop, child)
    local.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536 if role == 'camera' else FRAME_BYTES * 2)
    reader, writer = await asyncio.open_connection(sock=local, limit=FRAME_BYTES * 2)
    stack.callback(writer.transport.abort)
    writer.transport.set_write_buffer_limits(high=0)
    if await reader.readline() != b'READY\n':
        raise Unavailable('The NanoKVM could not open the selected USB device.')
    return reader, writer


async def _microphone(source, writer):
    while True:
        await source.ready.wait()
        source.ready.clear()
        if source.closed.is_set():
            raise BrokenPipeError('Microphone disconnected')
        frame = source.latest
        if frame and endpoint._now_us() - frame[1] <= MAX_AGE_MS * 1000:
            writer.write(frame[2])
            await asyncio.wait_for(writer.drain(), LEASE_MS / 1000)


async def _camera(source, writer, first):
    while True:
        header = await source.reader.readline()
        if not header:
            raise BrokenPipeError('PipeWire camera stopped')
        stamp, size = map(int, header.split())
        if not 4 <= size <= 512 * 1024:
            raise ValueError('Invalid camera packet size')
        jpeg = await source.reader.readexactly(size)
        if not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
            raise ValueError('Invalid camera JPEG')
        if not 0 <= endpoint._now_us() - stamp < 250_000:
            continue
        writer.write(struct.pack('>I', size))
        writer.write(jpeg)
        await asyncio.wait_for(writer.drain(), 1)
        first.set()


async def _speaker(reader, fd):
    while True:
        # An idle USB host need not produce audio. Never let queued sound
        # accumulate behind a slow or suspended local playback device.
        frame = await reader.readexactly(FRAME_BYTES)
        if int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), 'little') <= FRAME_BYTES:
            with suppress(BlockingIOError):
                os.write(fd, frame)


class Client:
    target = 'kvm'
    workspace = 'USB'
    port = None

    def __init__(self, host):
        self.host = hostname(host)

    def media_roles(self):
        try:
            result = subprocess.run(_command(self.host, 'kvm-gadget status'), timeout=7,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=dict(os.environ, SSH_ASKPASS_REQUIRE='never'))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable('Check Tailscale SSH to the NanoKVM and scan again.') from exc
        if result.returncode:
            raise Unavailable('Install the KVMferry USB media adapter on this NanoKVM and scan again.')
        try:
            status = json.loads(result.stdout)
        except ValueError as exc:
            raise Unavailable('Unexpected USB status. Update the NanoKVM media adapter.') from exc
        if not isinstance(status, dict) or status.get('enabled') is not True:
            raise Unavailable('Enable the NanoKVM USB media gadget before sharing.')
        if status.get('state') != 'configured':
            raise Unavailable('Connect the NanoKVM USB data port to the computer, then scan again.')
        if status.get('ready') is not True:
            raise Unavailable('The NanoKVM USB media gadget is not ready. Check kvm-gadget status.')
        return ('mic', 'speaker', 'camera')

    async def forward(self, stack, env, graph, targets, wireplumber, ready):
        # An offer or earlier scan never opens devices. All selected SSH lanes
        # must verify the current USB state before any capture link is created.
        try:
            async with asyncio.timeout(12):
                async with asyncio.TaskGroup() as group:
                    lanes = {role: group.create_task(_lane(stack, self.host, role)) for role in targets}
        except ExceptionGroup as errors:
            raise Unavailable('The NanoKVM could not open the selected USB devices.') from errors
        deadline = asyncio.get_running_loop().time() + endpoint.STARTUP
        names = {r: f'kvmferry.{secrets.token_hex(12)}.{r}' for r in targets}
        streams = {}
        for role, name in names.items():
            if role == 'camera':
                streams[role] = await endpoint._camera_stream(stack, env, name, Webcam)
            else:
                streams[role] = await endpoint._stream(stack, env, name, role, wireplumber=wireplumber)
        await endpoint.bind_streams(graph, targets, names, deadline)
        await endpoint.link_streams(graph, env, deadline)
        async with asyncio.timeout_at(deadline):
            while not graph.linked(starting=True):
                await graph.update()

        first = asyncio.Event()

        async def forward():
            async with asyncio.timeout_at(deadline):
                if 'mic' in streams:
                    await streams['mic'].prime()
                if 'camera' in streams:
                    await first.wait()
            if ready:
                ready()
            if 'mic' in streams:
                await _microphone(streams['mic'], lanes['mic'].result()[1])
            else:
                await asyncio.Future()

        tasks = [graph.watch(), forward()]
        for role, channel in lanes.items():
            reader, writer = channel.result()
            source = streams[role]
            if role == 'speaker':
                tasks.append(_speaker(reader, source))
            else:
                tasks.append(reader.read(1))  # Remote hangup revokes all selected devices.
                if role == 'camera':
                    tasks.append(_camera(source, writer, first))
        await endpoint._race(*tasks)
