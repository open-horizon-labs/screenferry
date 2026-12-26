"""AUX1: one unidirectional media role per existing paired TLS connection.

Dispatch the raw first line before splitting CONTROL/DATA. No display session,
selection, or approval participates. All callbacks and revoke run on this loop.
"""
import asyncio
from dataclasses import dataclass
import hmac
import math
import re
import socket
import struct
import time


_REQUEST = re.compile(
    rb'AUX1 ([0-9a-f]{16}) ([0-9a-f]{64}) ([A-Za-z0-9_.:-]{1,128}) '
    rb'([A-Za-z0-9_.:-]{1,128}) (0|[1-9][0-9]{0,19}) (mic|speaker|camera)\n')
_HEADER = struct.Struct('!QI')  # sender monotonic microseconds, payload bytes
PCM_BYTES = 1920  # mono S16LE, 48 kHz, 20 ms
MAX_CAMERA = 2 * 1024 * 1024
IO_TIMEOUT = 3.0


@dataclass(frozen=True)
class Binding:
    workspace_id: str
    device_id: str
    generation: int
    role: str


def _check_size(role, size):
    if not (4 <= size <= MAX_CAMERA if role == 'camera' else size == PCM_BYTES):
        raise ValueError('bad AUX1 payload length')


async def read_frame(reader, role):
    timestamp, size = _HEADER.unpack(await reader.readexactly(_HEADER.size))
    _check_size(role, size)
    payload = await reader.readexactly(size)
    if role == 'camera' and not (payload.startswith(b'\0\0\1') or
                                 (size >= 5 and payload.startswith(b'\0\0\0\1'))):
        raise ValueError('expected Annex B')
    return timestamp, payload


class AuxChannels:
    """pair(key) -> (canonical device_id, current hex token) or None.

    authorize(binding) -> finite time.monotonic() expiry or None, from live
    host policy (never from the peer). Both lookups must be fast, synchronous
    and side-effect free. Invalidate policy first, then revoke on removal or
    token rotation. consume(binding, timestamp_us, bytes) and produce(binding)
    -> (timestamp_us, bytes) are cancellable coroutines, one frame at a time.
    closed(binding) synchronously mutes/flushes just that route, never reroutes.
    """
    def __init__(self, pair, authorize, consume, produce, closed, *, startup_timeout=None,
                 camera_demand=None):
        self.startup_timeout = startup_timeout
        self.pair = pair
        self.authorize = authorize
        self.consume = consume
        self.produce = produce
        self.closed = closed
        self.camera_demand = camera_demand
        self._active = {}

    def input_ended(self, binding):
        """Re-check the originating lane before publishing slow camera work."""
        active = self._active.get((binding.workspace_id, binding.device_id, binding.role))
        if not active or active[0] is not binding:
            return True
        _, task, reader, writer = active
        # StreamReader.at_eof() stays false while it holds queued pictures,
        # even after the TLS connection has closed.
        return bool(task.cancelling() or writer.is_closing() or reader.at_eof() or reader.exception())

    def revoke(self, device_id, *, workspace_id=None, role=None):
        for binding, task, _, _ in list(self._active.values()):
            if (binding.device_id == device_id and
                    (workspace_id is None or binding.workspace_id == workspace_id) and
                    (role is None or binding.role == role)):
                task.cancel()

    def _remaining(self, binding, credentials):
        if credentials is not None:
            key, token = credentials
            pair = self.pair(key)
            if not pair or pair[0] != binding.device_id or not hmac.compare_digest(pair[1], token):
                raise PermissionError
        expiry = self.authorize(binding)
        if type(expiry) not in (float, int) or not math.isfinite(expiry) or expiry <= time.monotonic():
            raise PermissionError
        return expiry - time.monotonic()

    async def serve(self, line, reader, writer):
        """Own and terminate an AUX connection; rejection is silent EOF."""
        match = _REQUEST.fullmatch(line)
        if not match:
            writer.transport.abort()
            return
        key, token, workspace, device, generation, role = (v.decode('ascii') for v in match.groups())
        binding = Binding(workspace, device, int(generation), role)
        await self._serve(reader, writer, binding, (key, token))

    async def serve_verified(self, reader, writer, binding):
        """The listener derived binding.device_id from this socket's tailscaled identity."""
        await self._serve(reader, writer, binding, None)

    async def _serve(self, reader, writer, binding, credentials):
        try:
            if writer.get_extra_info('ssl_object') is None:
                return
            slot = binding.workspace_id, binding.device_id, binding.role
            if binding.generation >= 1 << 64 or slot in self._active:
                return

            def remaining():
                active = self._active.get(slot)
                if active and active[1].cancelling():
                    raise PermissionError
                return self._remaining(binding, credentials)

            remaining()
            pump = asyncio.create_task(self._pump(binding, reader, writer, remaining))
            self._active[slot] = binding, pump, reader, writer
            try:
                try:
                    await pump
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
            finally:
                del self._active[slot]
                self.closed(binding)
        except (OSError, asyncio.IncompleteReadError, ValueError, TimeoutError):
            pass
        finally:
            # Never flush queued speaker data after revocation.
            writer.transport.abort()

    async def _pump(self, binding, reader, writer, remaining):
        if binding.role == 'speaker':
            # Don't let a stalled reader leave seconds of audio in the default
            # TCP and asyncio queues before drain applies backpressure.
            sock = writer.get_extra_info('socket')
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 * PCM_BYTES)
                writer.transport.set_write_buffer_limits(high=2 * PCM_BYTES)
        demanded = None
        standby = None
        async with asyncio.timeout(min(IO_TIMEOUT, remaining())):
            writer.write(b'AUX1 OK\n')
            if binding.role == 'camera' and self.camera_demand is not None:
                demanded = self.camera_demand(binding)
                if demanded is not None:
                    standby = [not demanded]
                    writer.write(b'DEMAND 1\n' if demanded else b'DEMAND 0\n')
            await writer.drain()
        tasks = {asyncio.create_task(self._media(binding, reader, writer, remaining, standby))}
        if binding.role == 'speaker':
            # EOF or any upstream byte terminates this output-only stream,
            # even while no local speaker packet is available.
            tasks.add(asyncio.create_task(reader.read(1)))
        try:
            while True:
                done, _ = await asyncio.wait(tasks, timeout=min(0.25, remaining()),
                                             return_when=asyncio.FIRST_COMPLETED)
                if done:
                    for task in done:
                        task.result()
                    return
                if binding.role == 'camera' and self.camera_demand is not None:
                    current = self.camera_demand(binding)
                    if current is not None and current != demanded:
                        demanded = current
                        if standby is not None:
                            standby[0] = not current
                        async with asyncio.timeout(min(IO_TIMEOUT, remaining())):
                            writer.write(b'DEMAND 1\n' if current else b'DEMAND 0\n')
                            await writer.drain()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _media(self, binding, reader, writer, remaining, standby=None):
        previous = -1
        while True:
            if binding.role == 'camera' and standby is not None:
                read_task = asyncio.create_task(read_frame(reader, binding.role))
                try:
                    deadline = None if standby[0] else (
                        time.monotonic() + (self.startup_timeout if previous < 0 and self.startup_timeout else IO_TIMEOUT))
                    while True:
                        rem = remaining()
                        if standby[0]:
                            deadline = None
                            wait = min(0.25, rem)
                        else:
                            if deadline is None:
                                deadline = time.monotonic() + (self.startup_timeout or IO_TIMEOUT)
                            wait = min(deadline - time.monotonic(), rem)
                            if wait <= 0:
                                raise TimeoutError
                        done, _ = await asyncio.wait({read_task}, timeout=wait)
                        if done:
                            timestamp, payload = read_task.result()
                            break
                except BaseException:
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                    raise
                if type(timestamp) is not int or not previous < timestamp < 1 << 64:
                    raise ValueError('invalid timestamp')
                previous = timestamp
                async with asyncio.timeout(min(IO_TIMEOUT, remaining())):
                    await self.consume(binding, timestamp, payload)
                await asyncio.sleep(0)
                continue
            timeout = self.startup_timeout if previous < 0 and self.startup_timeout else IO_TIMEOUT
            async with asyncio.timeout(min(timeout, remaining())):
                if binding.role == 'speaker':
                    timestamp, payload = await self.produce(binding)
                    _check_size(binding.role, len(payload))
                else:
                    timestamp, payload = await read_frame(reader, binding.role)
                if type(timestamp) is not int or not previous < timestamp < 1 << 64:
                    raise ValueError('invalid timestamp')
                previous = timestamp
                remaining()
                if binding.role == 'speaker':
                    # Send one TLS record, not a separate 12-byte TCP segment.
                    writer.write(_HEADER.pack(timestamp, len(payload)) + payload)
                    await writer.drain()
                else:
                    await self.consume(binding, timestamp, payload)
            # Buffered reads/drains and local producers can all finish inline.
            await asyncio.sleep(0)
