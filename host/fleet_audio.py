"""Workspace audio, owned by one serialized media loop (not a display viewer).

Start once per workspace. Pin call streams to mic_node and speaker_node with
fallback/reconnect disabled. Node names are addresses, not access controls;
use an isolated session graph. Only the authenticated control plane may grant.
Translate capture timestamps to host monotonic milliseconds before submit.
Call tick every 20 ms even in silence; send its result only on that exact
live grant, without queuing. Refresh each role from authenticated liveness
at least every 250 ms; revoke on disconnect. Close at workspace teardown.

Microphone PCM passes through unchanged unless the host explicitly selects
peak limiting or Call Memory's local voice leveler. Neither enables recording.
"""

import asyncio
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
import fcntl
import logging
import os
import subprocess
import sys
import termios
import time

from fleet_pipewire import remote_name, supports


FRAME_MS = 20
FRAME_BYTES = 960 * 2  # 48 kHz, mono, signed little-endian 16-bit
SILENCE = bytes(FRAME_BYTES)
MAX_AGE_MS = 60
LEASE_MS = 750

# A quadratic knee joins unity gain with slope 1 and reaches the ceiling
# with slope 0 at full scale. No lookahead, gain history or noise gate.
_MIC_CEILING = 23170  # -3.01 dBFS
_MIC_KNEE = 2 * _MIC_CEILING - 32768
_KNEE_WIDTH = 32768 - _MIC_KNEE


def _limit_mic(payload):
    output = None
    for i, sample in enumerate(memoryview(payload).cast('h')):
        excess = abs(sample) - _MIC_KNEE
        if excess <= 0:
            continue
        if output is None:
            output = memoryview(bytearray(payload)).cast('h')
        reduction = (excess * excess + _KNEE_WIDTH) // (2 * _KNEE_WIDTH)
        output[i] = sample - reduction if sample > 0 else sample + reduction
    return payload if output is None else bytes(output)


@dataclass(frozen=True)
class Grant:
    workspace_id: str
    device_id: str
    generation: int
    role: str

    def __post_init__(self):
        if (self.role not in ('mic', 'speaker') or type(self.role) is not str
                or type(self.generation) is not int or self.generation < 0
                or not all(type(s) is str and s.strip() for s in
                           (self.workspace_id, self.device_id))):
            raise ValueError('invalid audio grant')


@dataclass(frozen=True)
class Frame:
    grant: Grant
    timestamp_ms: int
    payload: bytes


def _now():
    return time.monotonic_ns() // 1_000_000


def pcm_options():
    # Older pw-cat always treats "-" as raw PCM and rejects --raw. Newer
    # releases need it to prevent libsndfile from reading/writing a header.
    raw = ('--raw',) if supports('pw-cat', '--raw') else ()
    return (*raw, '--target', '0', '--rate', '48000', '--channels', '1',
            '--format', 's16', '--latency', '20ms')


def _command(name, mic):
    # pw-cat publishes the device itself. Neither process targets a hardware
    # device, a monitor, or an automatically selected stream.
    kind = 'Source' if mic else 'Sink'
    props = (f'{{ media.class = "Audio/{kind}" node.name = "{name}" '
             f'node.description = "{name}" node.virtual = true '
             'priority.session = 0 node.autoconnect = false node.dont-reconnect = true '
             'node.dont-fallback = true node.always-process = true '
             'adapter.auto-port-config = { mode = dsp monitor = false position = preserve } }')
    # With no session manager, adapters must publish their own ports. Disable
    # stdio buffering too: block-sized flushes would drop entire 20 ms quanta.
    return ['stdbuf', '-i0', '-o0', 'pw-cat', '--playback' if mic else '--record',
            '--remote', name.rpartition('.')[0], *pcm_options(), '--properties', props, '-']


def _stop(process):
    if process.poll() is None:
        process.kill()
    process.wait()


class FleetAudio:
    def __init__(self, workspace_id):
        if type(workspace_id) is not str or not workspace_id.strip():
            raise ValueError('missing workspace')
        processing = os.environ.get('SCREENFERRY_FLEET_MIC_PROCESSING', 'off')
        if processing not in ('off', 'peak-limit', 'voice-boost'):
            raise ValueError('SCREENFERRY_FLEET_MIC_PROCESSING must be off, peak-limit or voice-boost')
        self._limit_peaks = processing == 'peak-limit'
        self._voice = None
        self._voice_timestamp = None
        self.mic_available = True
        if processing == 'voice-boost':
            try:
                from call_memory.live.fleet_voice import VoiceBoost
                self._voice = VoiceBoost()
            except (ImportError, RuntimeError) as exc:
                self.mic_available = False
                logging.warning('Microphone disabled; Voice Boost unavailable: %s', exc)
        self.workspace_id = workspace_id
        prefix = remote_name(workspace_id)
        self.mic_node = prefix + '.mic'
        self.speaker_node = prefix + '.speaker'
        self._active = {}
        self._highest = {}
        self._pending = deque(maxlen=2)
        self._last_timestamp = -1
        self._last_tick = None
        self.last_sink_ms = None
        self._edge = None
        self._sink_head = b''
        self._half_cycle = False
        self._prime_mic = True
        self._partial = b''
        self._partial_since = 0
        self._discard = 0
        self._resources = ExitStack()
        self._children = []
        self._closed = False

    def __enter__(self):
        if self._closed or self._children:
            raise RuntimeError('audio bridge cannot be reused')
        if sys.byteorder != 'little':
            raise RuntimeError('pw-cat s16 requires a little-endian host')
        # Keep host PipeWire overrides (remote, node properties, config and
        # module paths) out of the two clients, just as on the private server.
        env = {'PATH': os.defpath}
        for key in ('XDG_RUNTIME_DIR', 'PIPEWIRE_RUNTIME_DIR'):
            if key in os.environ:
                env[key] = os.environ[key]
        with ExitStack() as stack:
            # Keep a separate nonblocking reader to purge queued mic samples
            # without changing pw-cat's blocking file description on Linux.
            reader, self._input = os.pipe()
            stack.callback(os.close, self._input)
            with os.fdopen(reader, 'rb', buffering=0):
                self._purge = os.open(f'/proc/self/fd/{reader}', os.O_RDONLY | os.O_NONBLOCK)
                stack.callback(os.close, self._purge)
                os.set_blocking(self._input, False)
                self._mic_capacity = fcntl.fcntl(self._input, fcntl.F_SETPIPE_SZ, 4096)
                mic = subprocess.Popen(_command(self.mic_node, True), stdin=reader,
                                       stdout=subprocess.DEVNULL, env=env)
                stack.callback(_stop, mic)
            speaker = subprocess.Popen(_command(self.speaker_node, False), bufsize=0,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=env)
            stack.callback(speaker.stdout.close)
            stack.callback(_stop, speaker)
            self._output = speaker.stdout.fileno()
            os.set_blocking(self._output, False)
            self._capacity = fcntl.fcntl(self._output, fcntl.F_SETPIPE_SZ, 4096)
            self._children = [mic, speaker]
            self._resources = stack.pop_all()
        self._check()
        return self

    def close(self):
        self._closed = True
        self._wake_graph()
        self._active.clear()
        self._pending.clear()
        self._sink_head = self._partial = b''
        if self._voice:
            self._voice.close()
        self._resources.close()

    def __exit__(self, *exc):
        self.close()

    def endpoint_pids(self):
        """Only these two children publish the workspace's virtual audio devices."""
        return {role: child.pid for role, child in zip(('mic', 'speaker'), self._children)
                if child.poll() is None}

    def _check(self):
        if self._closed or not self._children:
            raise RuntimeError('audio bridge not running')
        if any(child.poll() is not None for child in self._children):
            self.close()
            raise BrokenPipeError('workspace audio node exited')
        now = _now()
        for role in ('mic', 'speaker'):
            current = self._active.get(role)
            if current and now >= current[1]:
                self._drop(role)
        return now

    def _drop(self, role):
        self._active.pop(role, None)
        if role == 'mic':
            self._pending.clear()
            self._last_timestamp = -1
            self._prime_mic = True
            self._reset_voice()
            self._flush_mic()
        else:
            self._sink_head = self._partial = b''

    def _reset_voice(self):
        if self._voice_timestamp is not None:
            self._voice.reset()
            self._voice_timestamp = None

    def _flush_mic(self):
        try:
            if os.read(self._purge, self._mic_capacity):
                self._prime_mic = True
        except BlockingIOError:
            pass

    def grant(self, grant):
        """Require a strictly increasing generation per workspace and role."""
        now = self._check()
        if (not isinstance(grant, Grant) or grant.workspace_id != self.workspace_id
                or (grant.role == 'mic' and not self.mic_available)
                or grant.generation <= self._highest.get(grant.role, -1)):
            return False
        self._drop(grant.role)
        if grant.role == 'speaker':
            self._read_sink(now)
            # Draining the pipe cannot reach the previous grant's samples in
            # the graph or in pw-cat. Retire both in-flight 20 ms quanta even
            # if the next owner connects immediately or the graph stalls.
            self._discard = 2 * FRAME_BYTES
        self._highest[grant.role] = grant.generation
        self._active[grant.role] = (grant, now + LEASE_MS)
        return True

    def _matches(self, grant):
        return isinstance(grant, Grant) and self._active.get(grant.role, (None,))[0] == grant

    def refresh(self, grant):
        now = self._check()
        if not self._matches(grant):
            return False
        self._active[grant.role] = (grant, now + LEASE_MS)
        return True

    def revoke(self, grant):
        self._check()
        if not self._matches(grant):
            return False
        self._drop(grant.role)
        return True

    def submit(self, frame):
        """Keep at most two adjacent quanta when network jitter bunches arrivals."""
        now = self._check()
        if (not isinstance(frame, Frame) or not self._matches(frame.grant)
                or frame.grant.role != 'mic' or type(frame.payload) is not bytes
                or len(frame.payload) != FRAME_BYTES or type(frame.timestamp_ms) is not int
                or not 0 <= now - frame.timestamp_ms <= MAX_AGE_MS
                or frame.timestamp_ms <= self._last_timestamp):
            return False
        self._last_timestamp = frame.timestamp_ms
        self._pending.append(frame)
        return True

    def _read_sink(self, now):
        try:
            data = os.read(self._output, self._capacity)
        except BlockingIOError:
            return b''
        if not data:
            self.close()
            raise BrokenPipeError('workspace sink closed')
        self.last_sink_ms = now
        return data

    def _wake_graph(self):
        edge, self._edge = self._edge, None
        if edge is not None:
            edge.get_loop().remove_reader(self._output)
            if not edge.done():
                edge.set_result(None)

    async def wait_for_graph(self):
        """Pace the next tick from the private sink, even when it is muted."""
        if self._closed:
            raise RuntimeError('audio bridge not running')
        loop = asyncio.get_running_loop()
        # Once the speaker is flowing, a slightly late graph edge should
        # not insert a silence packet followed by a compressed catch-up.
        # Wait at most until the next quantum or either grant's expiry.
        # Keep the shorter watchdog for startup, muted and stalled graphs.
        wait_ms = FRAME_MS + 5
        if ('speaker' in self._active and not self._discard and self.last_sink_ms is not None
                and self.last_sink_ms == self._last_tick):
            deadline = self.last_sink_ms + 2 * FRAME_MS
            for _, expiry in self._active.values():
                deadline = min(deadline, expiry)
            wait_ms = deadline - _now()
        # QEMU needs 10 ms graph cycles, but each tick consumes and supplies
        # 20 ms on both network lanes. Drain the first half to re-arm the fd;
        # never burn a second mic packet or synthesize a missing speaker half.
        try:
            async with asyncio.timeout(wait_ms / 1000):
                while not self._closed:
                    loop.add_reader(self._output, self._wake_graph)
                    self._edge = loop.create_future()
                    await self._edge
                    if self._closed:
                        return
                    ready = fcntl.ioctl(self._output, termios.FIONREAD, bytes(4))
                    available = int.from_bytes(ready, 'little')
                    if not available or len(self._sink_head) + available >= FRAME_BYTES:
                        break
                    self._sink_head += self._read_sink(_now())
                    if len(self._sink_head) == FRAME_BYTES // 2:
                        self._half_cycle = True
                    if len(self._sink_head) >= FRAME_BYTES:
                        break
        except TimeoutError:
            pass
        finally:
            self._wake_graph()
        # A late wakeup can leave another quantum immediately readable.
        # Bound catch-up so a buffered sink cannot drive a burst of mic
        # writes or timestamps. Normal graph edges need no extra sleep.
        if self._last_tick is not None and not self._closed:
            remaining = FRAME_MS // 2 - (_now() - self._last_tick)
            if remaining > 0:
                await asyncio.sleep(remaining / 1000)

    def awaiting_mic(self):
        return 'mic' in self._active and not self._pending

    def tick(self, *, observe=None):
        """Pump once, returning a speaker Frame or None. Never catch up in bursts.

        A private, nonblocking duplex tap sees exactly the two routed payloads
        (including silence on underrun), not every submitted or buffered frame.
        """
        now = self._check()
        gap = 0 if self._last_tick is None else now - self._last_tick
        self._last_tick = now
        # An early arrival may share a tick with a late one. Keep the early
        # one for the next edge, but never build up a catch-up backlog.
        if len(self._pending) == 2 and now - self._pending[0].timestamp_ms >= MAX_AGE_MS - FRAME_MS:
            self._pending.popleft()
        frame = self._pending.popleft() if self._pending else None
        fresh = frame is not None and now - frame.timestamp_ms <= MAX_AGE_MS
        payload = frame.payload if fresh else SILENCE
        muted = payload == SILENCE
        if self._voice:
            # Five ms of the preceding mic packet live inside the leveler.
            # Never emit that tail with a new timestamp after loss or a mute.
            if muted or (self._voice_timestamp is not None and now - self._voice_timestamp > MAX_AGE_MS):
                self._reset_voice()
            if not muted:
                payload = self._voice.process(payload)
                self._voice_timestamp = frame.timestamp_ms
        elif not muted and self._limit_peaks:
            payload = _limit_mic(payload)
        # F_SETPIPE_SZ rounds up to a page, which can be 16 or 64 KiB.
        if (muted or gap > MAX_AGE_MS or int.from_bytes(
                fcntl.ioctl(self._purge, termios.FIONREAD, bytes(4)), 'little') > FRAME_BYTES):
            self._flush_mic()
        # pw-cat consumes the first half immediately. After a purge it needs
        # one silent cycle of lead, otherwise every second 10 ms can underrun.
        # Prime only on real audio: the standby silence itself can be purged.
        if self._half_cycle and self._prime_mic and not muted:
            self._prime_mic = False
            block = SILENCE[:FRAME_BYTES // 2] + payload
        else:
            block = payload
        try:
            os.write(self._input, block)  # <= PIPE_BUF: atomic or EAGAIN
        except BlockingIOError:
            self._flush_mic()
            os.write(self._input, block)

        speaker = self._speaker(now, gap)
        if observe is not None and 'mic' in self._active and 'speaker' in self._active:
            observe(now, payload, speaker.payload if speaker else SILENCE)
        return speaker

    def _speaker(self, now, gap):
        previous = self.last_sink_ms
        data = self._read_sink(now)
        if self._sink_head:
            data = self._sink_head + data
            self._sink_head = b''
        if data and previous is not None:
            gap = max(gap, now - previous)
        current = self._active.get('speaker')
        if not current:
            return None
        if gap > MAX_AGE_MS:
            self._partial = b''
            self._discard = 2 * FRAME_BYTES
            return None
        if self._discard:
            self._discard = max(0, self._discard - len(data))
            return None
        if not self._partial or now - self._partial_since > MAX_AGE_MS:
            self._partial = b''
            self._partial_since = now
        data = self._partial + data
        if len(data) < FRAME_BYTES:
            self._partial = data
            return None
        # PipeWire quanta need not coincide with network frame boundaries.
        end = len(data) - len(data) % FRAME_BYTES
        self._partial = data[end:]
        self._partial_since = now
        return Frame(current[0], now, data[end - FRAME_BYTES:end])
