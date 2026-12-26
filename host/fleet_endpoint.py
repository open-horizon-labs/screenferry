"""Join a fleet workspace with dedicated PipeWire nodes, without a display.

python3 host/fleet_endpoint.py HOST.ts.net WORKSPACE --remote REMOTE \
    --mic SOURCE_NAME --speaker SINK_NAME [--camera VIDEO_SOURCE_NAME]

Use exact node.name values (see pw-dump -r REMOTE), not defaults or descriptions.
For a dedicated Windows workspace use --target windows with the configured roles.
Select any subset. Use a trusted graph; an occupied node, changed link, lost
channel or device ends the selection. Rejoin explicitly. Ctrl-C releases it.
"""
import argparse
import asyncio
from contextlib import ExitStack, suppress
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time

import fleet_opus
from aux_channels import _HEADER, _check_size, MAX_CAMERA, PCM_BYTES
from fleet_audio import FRAME_MS, LEASE_MS, MAX_AGE_MS, pcm_options
from fleet_camera import MAX_AGE_NS, _restart
from fleet_client import Tailnet
from fleet_media import AUDIO, _CaptureClock, STARTUP
from fleet_pipewire import link_option


_CLASSES = {'mic': 'Audio/Source', 'speaker': 'Audio/Sink', 'camera': 'Video/Source'}
_ROLES = {kind: role for role, kind in _CLASSES.items()}
_AUD = b'\x00\x00\x00\x01\x09'


def _name(value):
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:-]{0,254}', value)
            or value.lower() in ('default', 'auto') or value.isdecimal()):
        raise ValueError('Select an explicit PipeWire name, not a default or numeric ID')
    return value


def _environment(remote):
    env = dict(PATH=os.defpath, PIPEWIRE_REMOTE=_name(remote))
    for key in ('XDG_RUNTIME_DIR', 'PIPEWIRE_RUNTIME_DIR'):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


class _Nodes:
    """Read-only index for one registry snapshot. Never select a node by label."""
    def __init__(self, graph):
        self.graph = graph
        self.named = {}
        self.ports = {}
        self.occupied = set()
        self.wireplumber = False
        for key, (kind, info) in graph.objects.items():
            props = info.get('props', {})
            if kind == 'Node':
                name = props.get('node.name')
                if isinstance(name, str):
                    self.named[name] = None if name in self.named else key
            elif kind == 'Port':
                address = props.get('node.id'), props.get('port.direction')
                self.ports.setdefault(address, []).append((key, props.get('audio.channel')))
            elif kind == 'Link':
                self.occupied.update((info['output-node-id'], info['input-node-id']))
            elif kind == 'Client' and props.get('wireplumber.daemon') is True:
                self.wireplumber = True

    def resolve(self, name, role, *, stream=False):
        if stream and name not in self.named:
            return None
        node = self.named.get(name)
        if node is None:
            raise ValueError(f'Expected exactly one {role} node named {name}')
        props = self.graph.objects[node][1]['props']
        output = (role != 'speaker') != stream
        kind = _CLASSES[role]
        if stream:
            kind = 'Stream/' + ('Output/' if output else 'Input/') + kind.split('/')[0]
            if (str(props.get('node.autoconnect')).lower() != 'false' or
                    any(str(props.get(flag)).lower() != 'true' for flag in
                        ('node.dont-fallback', 'node.dont-move', 'node.dont-reconnect'))):
                raise PermissionError('PipeWire stream is not pinned')
        if props.get('media.class') != kind:
            raise ValueError(f'{name} is not a {kind}')
        shared = not stream and role != 'camera' and self.wireplumber
        if node in self.occupied and not shared:
            raise PermissionError('Occupied or unexpected PipeWire route')
        ports = self.ports.get((node, 'out' if output else 'in'), ())
        if not ports and stream:
            return None
        if role != 'camera' and not stream and len(ports) == 2 and {ch for _, ch in ports} == {'FL', 'FR'}:
            if role == 'mic':  # Take one channel, never sum two inputs.
                ports = [(key, ch) for key, ch in ports if ch == 'FL']
        elif (role == 'mic' and not stream and len(ports) > 1
              and all(isinstance(ch, str) and ch.startswith('AUX') for _, ch in ports)):
            # Multichannel built-in microphone arrays (e.g. Apple Silicon J414):
            # pick the lowest AUX channel deterministically, never sum inputs.
            ports = [min(ports, key=lambda item: (
                int(item[1][3:]) if item[1][3:].isdigit() else 999, item[1], item[0]))]
        elif len(ports) != 1:
            raise ValueError(f'Expected a dedicated mono/stereo or video node: {name}')
        return node, [key for key, _ in ports]


class _Graph:
    """Keep one registry subscription from selection through teardown.

    Global IDs are reusable. Watch for removal of the original objects even
    between pw-link and verification, before allowing a single packet through.
    """
    def __init__(self, reader=None):
        self.reader = reader
        self.cookie = None
        self.objects = {}
        self.pinned = {}
        self.nodes = set()
        self.shared_nodes = set()
        self.links = set()
        self.activating = set()
        self.defaults = {}
        self.unavailable = set()
        self.changed = asyncio.Event()

    def serial(self, key):
        info = self.objects[key][1]
        serial = info.get('props', {}).get('object.serial')
        if type(serial) is not int or serial < 0 or info.get('state') == 'error':
            raise BrokenPipeError('Invalid PipeWire object')
        return serial

    def identity(self, node, ports):
        # Serials are unique only within one daemon lifetime.
        port_ids = ':'.join(str(self.serial(port)) for port in sorted(ports))
        return f'{self.cookie}:{self.serial(node)}:{port_ids}'

    def pin(self, key):
        serial = self.serial(key)
        if self.pinned.setdefault(key, serial) != serial:
            raise BrokenPipeError('PipeWire object was replaced')

    def select(self, node, ports, *, shared=False):
        (self.shared_nodes if shared else self.nodes).add(node)
        self.pin(node)
        for key in ports:
            self.pin(key)
        return ports

    def release_stream(self, node, ports, pairs):
        """Remove a standby camera stream cleanly before terminating its child."""
        self.nodes.discard(node)
        self.pinned.pop(node, None)
        for port in ports:
            self.pinned.pop(port, None)
        for pair in pairs:
            self.links.discard(pair)
            self.activating.discard(pair)
        for key, (kind, info) in list(self.objects.items()):
            if kind == 'Link' and (info['output-port-id'], info['input-port-id']) in pairs:
                self.pinned.pop(key, None)

    def apply(self, rows):
        snapshot = False
        for row in rows:
            key, info = row['id'], row.get('info')
            if info is None:
                if key in self.pinned:
                    raise BrokenPipeError('Selected PipeWire node, port or link disappeared')
                self.objects.pop(key, None)
            elif row['type'] == 'PipeWire:Interface:Core' and key == 0:
                cookie = info.get('cookie')
                if (type(cookie) is not int or not 0 <= cookie < 1 << 32
                        or self.cookie is not None and self.cookie != cookie):
                    raise BrokenPipeError('Invalid or changed PipeWire daemon')
                self.cookie = cookie
                snapshot = True
            elif row['type'] == 'PipeWire:Interface:Metadata':
                if (row.get('props') or {}).get('metadata.name') == 'default':
                    for entry in row.get('metadata') or ():
                        mkey, value = entry.get('key'), entry.get('value')
                        if mkey == 'default.audio.sink' and isinstance(value, dict) and isinstance(value.get('name'), str):
                            self.defaults['speaker'] = value['name']
                        elif mkey == 'default.audio.source' and isinstance(value, dict) and isinstance(value.get('name'), str):
                            self.defaults['mic'] = value['name']
            elif row['type'] == 'PipeWire:Interface:Device':
                routes = (info.get('params') or {}).get('EnumRoute') or ()
                by_dev = {}
                for route in routes:
                    direction = route.get('direction')
                    if direction not in ('Output', 'Input'):
                        continue
                    role = 'speaker' if direction == 'Output' else 'mic'
                    avail = route.get('available')
                    for dev_idx in route.get('devices') or ():
                        by_dev.setdefault((role, dev_idx), set()).add(avail)
                self.unavailable = {item for item in self.unavailable if item[0] != key}
                for (role, dev_idx), states in by_dev.items():
                    if states == {'no'}:
                        self.unavailable.add((key, role, dev_idx))
            elif row['type'] in ('PipeWire:Interface:Node', 'PipeWire:Interface:Port', 'PipeWire:Interface:Link',
                                 'PipeWire:Interface:Client'):
                self.objects[key] = row['type'].rsplit(':', 1)[1], info
                if key in self.pinned:
                    self.pin(key)
        return snapshot

    async def update(self):
        # pw-dump -m prints a sequence of pretty-printed top-level arrays.
        try:
            batch = await self.reader.readuntil(b'\n]\n')
        except asyncio.IncompleteReadError as error:
            raise BrokenPipeError('PipeWire monitor disconnected') from error
        result = self.apply(json.loads(batch))
        self.changed.set()
        return result

    async def initial(self):
        # Clients exiting during the first registry sync can emit tombstone
        # batches before the snapshot. Never treat those as an empty graph.
        while not await self.update():
            pass

    def linked(self, *, starting=False):
        active = set()
        for key, (kind, info) in self.objects.items():
            if kind != 'Link':
                continue
            pair = info['output-port-id'], info['input-port-id']
            touches_exclusive = info['output-node-id'] in self.nodes or info['input-node-id'] in self.nodes
            if pair in self.links:
                if pair in active or info.get('state') == 'error':
                    raise PermissionError('Occupied or unexpected PipeWire route')
                # A just-negotiated video link can pause and resume before the
                # first frame. Only the very same pinned link may do that.
                if info['state'] == 'active' or (not starting and key in self.pinned):
                    active.add(pair)
                    self.pin(key)
            elif pair in self.activating:
                if info.get('state') == 'error':
                    raise PermissionError('Occupied or unexpected PipeWire route')
            elif touches_exclusive:
                raise PermissionError('Occupied or unexpected PipeWire route')
        return active == self.links

    async def watch(self):
        while True:
            await self.update()
            if not self.linked():
                raise BrokenPipeError('Selected PipeWire link stopped')


def inventory(remote):
    """Read local device choices without opening streams or requesting a grant."""
    graph, choices = _inventory(remote)
    if remote == 'pipewire-0' and choices['camera']:
        _blurcam(graph, choices['camera'], False)
    return choices


def _inventory(remote):
    graph = _Graph()
    snapshot = subprocess.check_output(['pw-dump', '-N'], env=_environment(remote), timeout=2)
    if not graph.apply(json.loads(snapshot)):
        raise BrokenPipeError('Missing PipeWire daemon identity')
    choices = {role: [] for role in _CLASSES}
    nodes = _Nodes(graph)
    for name, key in nodes.named.items():
        if key is None:
            continue
        props = graph.objects[key][1]['props']
        role = _ROLES.get(props.get('media.class'))
        if role is None:
            continue
        try:
            identity = graph.identity(*nodes.resolve(_name(name), role))
        except (ValueError, PermissionError, BrokenPipeError):
            continue
        label = props.get('node.description')
        label = label.strip() if isinstance(label, str) else ''
        dev_id, cpd = props.get('device.id'), props.get('card.profile.device')
        try:
            unplugged = (int(dev_id), role, int(cpd)) in graph.unavailable
        except (TypeError, ValueError):
            unplugged = False
        display = label or name
        if unplugged:
            display += ' (unplugged)'
        choices[role].append(dict(name=name, label=display, identity=identity,
                                  _order=(unplugged, name != graph.defaults.get(role), display.lower(), name)))
    for role in ('mic', 'speaker'):
        choices[role].sort(key=lambda item: item.pop('_order'))
    for item in choices['camera']:
        item.pop('_order', None)
    return graph, choices


def _local_blurcam(path):
    if not isinstance(path, str) or not re.fullmatch(r'/dev/video[0-9]+', path):
        return False
    device = Path(path)
    sysfs = Path('/sys/devices/virtual/video4linux') / device.name
    try:
        number = device.stat().st_rdev
        return (device.is_char_device() and (sysfs / 'name').read_text().strip() == 'BlurCam'
                and (sysfs / 'dev').read_text().strip() == f'{os.major(number)}:{os.minor(number)}')
    except (OSError, UnicodeError):
        return False


def _blurcam(graph, cameras, register):
    # Count even busy sources: availability must never break a tie.
    sources = [info['props'] for kind, info in graph.objects.values()
               if kind == 'Node' and info.get('props', {}).get('media.class') == 'Video/Source'
               and info['props'].get('api.v4l2.cap.card') == 'BlurCam']
    if not sources:
        return False, 'BlurCam not found. Start BlurCam and try again.'
    if len(sources) != 1:
        return False, 'Multiple BlurCam sources found. Leave only one active.'
    props = sources[0]
    path = props.get('api.v4l2.path')
    if (props.get('device.api') != 'v4l2' or props.get('api.v4l2.cap.driver') != 'v4l2 loopback'
            or not _local_blurcam(path)):
        return False, 'Could not verify the local BlurCam device.'
    name = props.get('node.name')
    camera = next((item for item in cameras if item['name'] == name), None)

    # The live lease removes a node from inventory, not from registration.
    pin = dict(name=name, path=path)
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    file = config / 'screenferry/blurcam.json'
    if register:
        if camera is None:
            return False, 'BlurCam is busy or unavailable. Try again when it is free.'
        try:
            file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile('w', dir=file.parent, delete=False) as temp:
                try:
                    json.dump(pin, temp)
                    temp.flush()
                    os.replace(temp.name, file)
                except OSError:
                    Path(temp.name).unlink(missing_ok=True)
                    raise
        except OSError:
            return False, 'Could not save BlurCam. Check your configuration folder permissions.'
    else:
        try:
            saved = json.loads(file.read_text())
        except FileNotFoundError:
            return False, 'List BlurCam first in camera choices.'
        except (OSError, ValueError):
            return False, 'Cannot read the BlurCam registration. Register it again.'
        if saved != pin:
            return False, 'BlurCam device changed. Verify it before registering again.'
        if camera is None:
            return True, 'Registered. Currently in use or unavailable.'
        cameras.remove(camera)
        camera['label'] = 'BlurCam (registered)'
        cameras.insert(0, camera)
    return True, 'BlurCam registered. Select it in camera choices to share.'


def blurcam_registration(register=False):
    """Blocking local discovery for a worker thread; only an explicit request writes."""
    try:
        graph, choices = _inventory('pipewire-0')
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False, 'Cannot check BlurCam. Make sure PipeWire and pw-dump are available.'
    return _blurcam(graph, choices['camera'], register)


def _child(stack, env, args, *, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE):
    proc = stack.enter_context(subprocess.Popen(args, env=env, stdin=stdin, stdout=stdout, bufsize=0))
    stack.callback(proc.kill)  # do not drain stale media on revoke
    return proc


async def _reader(stack, pipe, limit):
    reader = asyncio.StreamReader(limit=limit)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), pipe)
    stack.callback(transport.close)
    return reader


def _now_us():
    # Linux CLOCK_MONOTONIC stops in suspend. Pipe and TLS queues survive it.
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000


class _Mic(asyncio.Protocol):
    """Drain pw-cat independently of the network, even before links are ready."""

    def __init__(self):
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()
        self.latest = None
        self.partial = b''
        self.skip = 0
        self.last_read = self.partial_since = _now_us()

    def data_received(self, data):
        # One transport read can cover the entire pipe (one Linux page).
        # Keep the last complete quantum and only the tail of the next one.
        now = _now_us()
        gap = now - self.last_read
        self.last_read = now
        if gap > MAX_AGE_MS * 1000:
            # No capture timestamps in the raw pipe. After a scheduler stall
            # discard this read and one possibly blocked pw-cat write, keeping
            # our byte position even if the read split a sample.
            self.skip = PCM_BYTES + (self.skip - len(self.partial) - len(data)) % PCM_BYTES
            self.partial = b''
            self.latest = None
            self.ready.clear()
            return
        if self.skip:
            skipped = min(self.skip, len(data))
            self.skip -= skipped
            data = data[skipped:]
            if not data:
                return
        if self.partial:
            data = self.partial + data
        else:
            self.partial_since = now
        end = len(data) - len(data) % PCM_BYTES
        self.partial = data[end:]
        if end:
            # Timestamp the completed quantum but expire it from the first
            # fragment, including time spent waiting for the sender.
            since = self.partial_since if end == PCM_BYTES else now
            self.latest = (now, since, data[end - PCM_BYTES:end])
            self.ready.set()
            self.partial_since = now

    def connection_lost(self, exc):
        self.latest = None
        self.closed.set()
        self.ready.set()

    async def prime(self):
        # Active PipeWire links can precede actual samples. Never announce
        # sharing on a pre-link fragment or during the stale-pipe drain.
        linked = _now_us()
        while True:
            await self.ready.wait()
            if self.closed.is_set():
                raise BrokenPipeError('Microphone disconnected')
            if self.latest is not None:
                since = self.latest[1]
                if since >= linked and _now_us() - since <= MAX_AGE_MS * 1000:
                    return
            self.ready.clear()

    async def watch(self):
        await self.closed.wait()
        raise BrokenPipeError('Microphone disconnected')

    def _write(self, peer, frame, payload):
        # The executor itself can be busy. Don't send a superseded or expired
        # frame, and don't change its timestamp when the socket unblocks.
        stamp, since, _ = frame
        if frame is self.latest and _now_us() - since <= MAX_AGE_MS * 1000:
            peer.sendall(_HEADER.pack(stamp, len(payload)) + payload)

    async def send(self, peer, encoder=None):
        while True:
            await self.ready.wait()
            self.ready.clear()
            frame = self.latest
            if frame is not None:
                # Keep codec access on the loop: cancellation can't destroy
                # native state while a socket worker is still using it.
                payload = encoder.encode(frame[2]) if encoder is not None else frame[2]
                await asyncio.to_thread(self._write, peer, frame, payload)


async def _stream(stack, env, name, role, *, wireplumber=False):
    # No policy-based routing, even on a graph running WirePlumber. Only our
    # explicit links may connect these streams, and we never recreate a link.
    flags = [f'node.name={name}', 'node.autoconnect=false', 'node.dont-fallback=true',
             'node.dont-reconnect=true', 'node.dont-move=true']
    if role == 'camera':
        raw = _child(stack, env, [
            'gst-launch-1.0', '-q', 'pipewiresrc', 'autoconnect=false', 'on-disconnect=error',
            'stream-properties=props,' + ','.join(flags), '!', 'video/x-raw', '!', 'videoconvertscale',
            '!', 'video/x-raw,format=I420,width=640,height=360,pixel-aspect-ratio=1/1',
            '!', 'fdsink', 'fd=1', 'sync=false'])
        encoder = _child(stack, env, [
            'ffmpeg', '-nostdin', '-loglevel', 'error', '-copyts', '-f', 'rawvideo', '-pixel_format', 'yuv420p',
            '-video_size', '640x360', '-framerate', '30', '-i', 'pipe:0', '-an',
            # Raw PipeWire bytes have no capture timestamps. Stamp at encoder
            # ingress, not on a nominal 30 fps clock or after a blocked send.
            '-vf', 'settb=1/1000000,setpts=time(0)*1000000', '-fps_mode', 'passthrough',
            '-enc_time_base', '1:1000000', '-c:v', 'libx264',
            '-preset', 'ultrafast', '-tune', 'zerolatency', '-threads', '2', '-g', '30', '-bf', '0',
            # Write a size and timestamp immediately before each local packet.
            # Waiting for the next AUD holds the final picture across a freeze.
            '-x264-params', 'aud=1:repeat-headers=1', '-stats_mux_pre', 'pipe:1',
            '-stats_mux_pre_fmt', '{pts} {size}', '-flush_packets', '1', '-f', 'h264', 'pipe:1'], stdin=raw.stdout)
        raw.stdout.close()
        return await _reader(stack, encoder.stdout, 65536)
    # WirePlumber sets PortConfig even on unlinked audio streams. Let it
    # create the first port: configuring one here too would publish a
    # temporary port, which it destroys and replaces under the same ID.
    if not wireplumber:
        flags.append('adapter.auto-port-config = { mode = dsp monitor = false position = preserve }')
    props = '{ ' + ' '.join(flags) + ' }'
    args = ['stdbuf', '-i0', '-o0', 'pw-cat', *pcm_options(), '--properties', props]
    if role == 'speaker':
        proc = _child(stack, env, [*args, '--playback', '-'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        os.set_blocking(proc.stdin.fileno(), False)
        return proc.stdin.fileno()
    proc = _child(stack, env, [*args, '--record', '-'])
    fcntl.fcntl(proc.stdout, fcntl.F_SETPIPE_SZ, 4096)
    transport, mic = await asyncio.get_running_loop().connect_read_pipe(_Mic, proc.stdout)
    stack.callback(transport.close)
    return mic


def _poll_demand(peer, wait=0.0):
    """Read any pending host DEMAND 0/1 control line on the AUX1 camera lane.

    Always call serialized with _write_camera on the same socket.
    Returns True/False on DEMAND 1/0, or None when nothing is waiting.
    """
    state = None
    first = wait
    while True:
        pending = getattr(peer, 'pending', None)
        readable = (callable(pending) and pending() > 0)
        if not readable:
            readable = bool(select.select([peer], [], [], first)[0])
        if not readable:
            return state
        first = 0.0
        line = bytearray()
        while len(line) < 32:
            chunk = peer.recv(1)
            if not chunk:
                raise BrokenPipeError('Camera channel closed')
            line.extend(chunk)
            if chunk == b'\n':
                break
        if line == b'DEMAND 0\n':
            state = False
        elif line == b'DEMAND 1\n':
            state = True
        else:
            raise ValueError('Invalid camera demand signal')


def _write_camera(peer, stamp, unit, *, check_demand=False):
    # Check for standby before writing so a DEMAND 0 immediately stops sends.
    if check_demand and _poll_demand(peer, 0.0) is False:
        return 'standby'
    # A queued executor job can outlive the frame, including an initial IDR
    # for which the remote receiver has no clock reference yet.
    if _now_us() - stamp >= MAX_AGE_NS // 1000:
        return False
    peer.sendall(_HEADER.pack(stamp, len(unit)) + unit)
    return True


async def _send_camera_frames(peer, source, *, check_demand=False):
    # Translate FFmpeg's epoch once. Do not rebase a backlog on every read.
    epoch_us = time.time_ns() // 1000 - _now_us()
    waiting = False
    while True:
        if check_demand:
            read_task = asyncio.create_task(source.readuntil(b'\n'))
            try:
                while True:
                    done, _ = await asyncio.wait({read_task}, timeout=0.25)
                    if done:
                        line = read_task.result()
                        break
                    if await asyncio.to_thread(_poll_demand, peer, 0.0) is False:
                        read_task.cancel()
                        await asyncio.gather(read_task, return_exceptions=True)
                        return False
            except BaseException:
                read_task.cancel()
                await asyncio.gather(read_task, return_exceptions=True)
                raise
        else:
            line = await source.readuntil(b'\n')
        if not re.fullmatch(rb'[0-9]{1,19} [0-9]{1,7}\n', line):
            raise ValueError('Invalid camera packet header')
        pts, size = map(int, line.split())
        if not len(_AUD) < size <= MAX_CAMERA:
            raise ValueError('Invalid camera packet size')
        unit = await source.readexactly(size)
        if not unit.startswith(_AUD):
            raise ValueError('Missing camera access unit delimiter')
        stamp = pts - epoch_us
        age = _now_us() - stamp
        if stamp < 0 or age < 0:
            raise ValueError('Invalid camera clock')
        if age >= MAX_AGE_NS // 1000:
            # Even the first packet can be stale before the host learns our
            # clock. Never send deltas referencing a picture we discarded.
            waiting = True
            continue
        if waiting and not _restart(unit):
            continue
        if check_demand:
            result = await asyncio.to_thread(_write_camera, peer, stamp, unit, check_demand=True)
            if result == 'standby':
                return False
            waiting = not result
        else:
            waiting = not await asyncio.to_thread(_write_camera, peer, stamp, unit)


async def _send_camera_on_demand(peer, graph, env, cam_target, cam_identity, initial_demand):
    """Run gst-launch + ffmpeg only while the remote host reports DEMAND 1."""
    demanded = initial_demand
    while True:
        while demanded is False:
            changed = await asyncio.to_thread(_poll_demand, peer, 0.25)
            if changed is not None:
                demanded = changed
        cam_node, cam_ports = cam_target
        if graph.identity(cam_node, cam_ports) != cam_identity:
            raise PermissionError('Selected PipeWire device changed')
        name = f'fleet.{secrets.token_hex(12)}.camera'
        own_node = own_ports = pairs = None
        with ExitStack() as burst:
            source = await _stream(burst, env, name, 'camera', wireplumber=False)
            deadline = asyncio.get_running_loop().time() + STARTUP
            try:
                async with asyncio.timeout_at(deadline):
                    while not (stream := _Nodes(graph).resolve(name, 'camera', stream=True)):
                        graph.changed.clear()
                        await graph.changed.wait()
                    own_node, own_ports = stream
                    own, = graph.select(own_node, own_ports)
                    pairs = [(target, own) for target in cam_ports]
                    for pair in pairs:
                        graph.activating.add(pair)
                        subprocess.run(['pw-link', link_option(), str(pair[0]), str(pair[1])],
                                       env=env, timeout=1, stdout=subprocess.DEVNULL, check=True)
                    while True:
                        ready_links = [
                            key for key, (kind, info) in graph.objects.items()
                            if kind == 'Link' and (info['output-port-id'], info['input-port-id']) in pairs
                            and info.get('state') == 'active'
                        ]
                        if len(ready_links) == len(pairs):
                            for key in ready_links:
                                graph.pin(key)
                            for pair in pairs:
                                graph.activating.discard(pair)
                                graph.links.add(pair)
                            break
                        graph.changed.clear()
                        await graph.changed.wait()
            except BaseException:
                if own_node is not None:
                    graph.release_stream(own_node, own_ports, pairs or ())
                raise
            try:
                demanded = await _send_camera_frames(peer, source, check_demand=True)
            finally:
                graph.release_stream(own_node, own_ports, pairs or ())


async def _send(peer, source, role, encoder=None):
    if role == 'mic':
        return await _race(source.watch(), source.send(peer, encoder))
    return await _send_camera_frames(peer, source)


def _speaker_packet(stream, opus=False):
    header = stream.read(_HEADER.size)
    if len(header) != _HEADER.size:
        raise BrokenPipeError('Speaker disconnected')
    stamp, size = _HEADER.unpack(header)
    _check_size('speaker', size, opus=opus)
    payload = stream.read(size)
    if len(payload) != size:
        raise BrokenPipeError('Truncated speaker packet')
    return stamp, payload


async def _play(stream, fd, opened_us, decoder=None):
    previous = -1
    quantum = FRAME_MS * 1000
    # The source starts at AUX1 OK, not when local links finally activate.
    # Do not learn the two clocks' offset from a queue of old audio.
    clock = _CaptureClock(first_by_us=opened_us + quantum)
    deadline = opened_us + LEASE_MS * 1000
    due = -quantum
    while True:
        remaining = deadline - _now_us()
        if remaining <= 0:
            raise TimeoutError('Speaker stalled')
        async with asyncio.timeout(remaining / 1_000_000):
            stamp, payload = await asyncio.to_thread(_speaker_packet, stream, decoder is not None)
        if stamp <= previous:
            raise ValueError('Replayed speaker timestamp')
        previous = stamp
        if decoder is not None:
            payload = decoder.decode(payload)
        last = clock.arrival_us
        captured = clock.capture_us(stamp, _now_us())
        # Pace bunched packets by at most one frame. During startup several
        # packets can already be waiting in TLS. Drain those until we have
        # a clock reference; pacing that backlog would preserve it forever.
        now = clock.arrival_us
        if captured == now and last is not None and now - last < quantum // 4:
            due = now
        else:
            due = min(captured + quantum, max(now, due + quantum))
        if due - now > quantum // 8:
            await asyncio.sleep((due - now) / 1_000_000)
        else:
            # Small clock variations are normal. Don't ratchet a quiet
            # connection toward an extra full frame of latency.
            due = now
        now = _now_us()
        if now >= deadline:
            raise TimeoutError('Speaker stalled')
        if now - captured > MAX_AGE_MS * 1000:
            continue
        # Linux pipes round up to a page (sometimes 64 KiB). Limit by actual
        # bytes queued instead, and never retry a full playback pipe.
        if int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), 'little') <= PCM_BYTES:
            with suppress(BlockingIOError):
                os.write(fd, payload)
                deadline = now + LEASE_MS * 1000


def _shutdown(peer):
    with suppress(OSError):
        peer.shutdown(socket.SHUT_RDWR)


async def _race(*coroutines):
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        raise BrokenPipeError('Media authorization ended')
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _guest_links(graph, remote, guest, pids):
    """Index only the two exact links created by fleet-windows bind-audio."""
    result = {}
    nodes = {key: info['props'] for key, (kind, info) in graph.objects.items() if kind == 'Node'}
    occupied = set()
    shared = set()
    for key, (kind, info) in graph.objects.items():
        if kind != 'Link':
            continue
        source, sink = info['output-node-id'], info['input-node-id']
        for node in (source, sink):
            if node in occupied:
                shared.add(node)
            occupied.add(node)
        if info.get('state') == 'error':
            continue
        out, into = info['output-port-id'], info['input-port-id']
        for role, local, vm, stream, names in (
                ('mic', source, sink, 'Stream/Input/Audio', ('capture_MONO', 'input_MONO')),
                ('speaker', sink, source, 'Stream/Output/Audio', ('output_MONO', 'playback_MONO'))):
            node, peer = nodes.get(local, {}), nodes.get(vm, {})
            if (node.get('node.name') != remote + '.' + role or not node.get('node.virtual')
                    or peer.get('node.name') != remote + '.windows.' + guest
                    or peer.get('media.class') != stream or peer.get('node.autoconnect') is not False
                    or peer.get('target.object') not in (None, remote + '.' + role)
                    or any(peer.get(flag) is not True for flag in
                           ('node.dont-fallback', 'node.dont-reconnect', 'node.dont-move'))):
                continue
            client = graph.objects.get(node.get('client.id'), (None, {}))[1].get('props', {})
            ports = tuple(graph.objects.get(p, (None, {}))[1].get('props', {}).get('port.name') for p in (out, into))
            if role in pids and client.get('application.process.id') == pids[role] and ports == names:
                result[role] = (key, source, sink, out, into)
    return {role: link for role, link in result.items() if shared.isdisjoint(link[1:3])}


async def guest_audio(media, workspace, guest, reader, writer, device, roles, valid, *, camera):
    """Observe the same graph from admission to disconnect. Never wire a guest here."""
    from fleet_pipewire import remote_name
    remote = remote_name(workspace)
    pids = media.endpoint_pids() if guest else {}
    with ExitStack() as stack:
        if pids:
            monitor = _child(stack, _environment(remote), ['pw-dump', '-m', '-N'])
            graph = _Graph(await _reader(stack, monitor.stdout, 16 << 20))
            await asyncio.wait_for(graph.initial(), 2)
            links = _guest_links(graph, remote, guest, pids)
        else:
            links = {}
        if guest and pids != media.endpoint_pids():
            raise PermissionError
        if not roles:
            available = sorted(r for r in links if media.available(device, r))
            if camera and media.camera_available(workspace, device):
                available.append('camera')
            writer.write(('ROLES ' + (','.join(available) or '-') + '\n').encode('ascii'))
            await writer.drain()
            return
        audio = roles & AUDIO
        if not audio or not audio <= links.keys():
            raise PermissionError
        for role in audio:
            key, source, sink, out, into = links[role]
            graph.select(source, [out])
            graph.select(sink, [into])
            # A wired guest may not have started its call yet. Pin even a
            # suspended stream, but never accept a different link on resume.
            graph.pin(key)
            graph.links.add((out, into))
        if not graph.linked():
            raise PermissionError
        await _race(graph.watch(), media.session(reader, writer, device, roles, valid))


async def _run(graph, peers, streams, workspace, generation, ready, speaker_opened):
    timeout = STARTUP
    if speaker_opened is not None:
        timeout = (speaker_opened + LEASE_MS * 1000 - _now_us()) / 1_000_000
        if timeout <= 0:
            raise TimeoutError('Speaker stalled')
    deadline = asyncio.get_running_loop().time() + timeout
    async with asyncio.timeout_at(deadline):
        while not graph.linked(starting=True):
            await graph.update()

    async def forward():
        if 'mic' in streams:
            async with asyncio.timeout_at(deadline):
                await streams['mic'].prime()
        if speaker_opened is not None and _now_us() >= speaker_opened + LEASE_MS * 1000:
            raise TimeoutError('Speaker stalled')
        if ready is None:
            print(f"Joined {workspace}: {','.join(streams)} (generation {generation}). Ctrl-C to leave.",
                  file=sys.stderr, flush=True)
        else:
            ready()
        tasks = []
        for role, (peer, codec) in peers.items():
            if role == 'speaker':
                tasks.append(_play(peer, streams[role], speaker_opened, codec))
            elif role == 'camera' and callable(streams[role]):
                tasks.append(streams[role](peer))
            else:
                tasks.append(_send(peer, streams[role], role, codec))
        await _race(*tasks)

    await _race(graph.watch(), forward())


async def join(client, remote, *, expected=None, ready=None, **selection):
    """Recheck any inventory pins before requesting MEDIA1; own all resources until cancellation."""
    if not selection or not selection.keys() <= _CLASSES.keys() or sys.byteorder != 'little':
        raise ValueError('Select mic, speaker or camera on little-endian Linux')
    if expected is not None and (not isinstance(expected, dict) or expected.keys() != selection.keys()):
        raise ValueError('Expected one identity per selected role')
    env = _environment(remote)
    for name in selection.values():
        _name(name)
    with ExitStack() as stack:
        monitor = _child(stack, env, ['pw-dump', '-m', '-N'])
        graph = _Graph(await _reader(stack, monitor.stdout, 16 << 20))
        await asyncio.wait_for(graph.initial(), 2)
        nodes = _Nodes(graph)
        targets = {}
        cam_pin = None
        for role, name in selection.items():
            node, ports = nodes.resolve(name, role)
            ident = graph.identity(node, ports)
            if expected is not None and expected[role] != ident:
                raise PermissionError('Selected PipeWire device changed')
            shared = role != 'camera' and nodes.wireplumber
            targets[role] = graph.select(node, ports, shared=shared)
            if role == 'camera':
                cam_pin = (node, list(ports)), ident
        # Bound sleep during admission separately from normal TLS latency.
        # Sample monotonic outside the two boottime reads so a scheduling
        # delay cannot be mistaken for suspend.
        start = time.monotonic_ns() // 1000
        boot = _now_us()
        control = stack.enter_context(client.channel('MEDIA1', ','.join(selection)))
        generation = client._reply(control, rb'GRANTED ([1-9][0-9]{0,19})')[1].decode('ascii')
        if int(generation) >= 1 << 64:
            raise ValueError('Invalid media generation')
        control.settimeout(None)
        stack.callback(_shutdown, control)
        audio_roles = [role for role in selection if role != 'camera']
        names = {role: f'fleet.{secrets.token_hex(12)}.{role}' for role in audio_roles}
        streams = {r: await _stream(stack, env, names[r], r, wireplumber=nodes.wireplumber)
                   for r in audio_roles}
        deadline = asyncio.get_running_loop().time() + STARTUP
        try:
            async with asyncio.timeout_at(deadline):
                for role, name in names.items():
                    while not (stream := nodes.resolve(name, role, stream=True)):
                        await graph.update()
                        nodes = _Nodes(graph)
                    own, = graph.select(*stream)
                    for target in targets[role]:
                        graph.links.add((own, target) if role == 'speaker' else (target, own))
        except TimeoutError as error:
            # A failed gst-launch or pw-cat may never register a node.
            raise TimeoutError(f'PipeWire {role} stream did not start') from error
        async with asyncio.timeout_at(deadline):
            peers = {}
            speaker_opened = None
            camera_demand = None
            for role in sorted(selection, key=lambda r: r == 'speaker'):
                peer, opus = stack.enter_context(client.aux(generation, role))
                if role == 'speaker':
                    speaker_opened = _now_us()
                elif role == 'camera':
                    camera_demand = await asyncio.to_thread(_poll_demand, peer, 0.15)
                peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536 if role == 'camera' else 4 * PCM_BYTES)
                # During a brief outage the mic keeps draining into a single
                # latest slot. The receiver enforces capture age separately;
                # don't tear down both directions on one delayed TCP ack.
                peer.settimeout(.25 if role == 'camera' else LEASE_MS / 1000)
                codec = None
                if opus:
                    codec = stack.enter_context(fleet_opus.OpusDecoder() if role == 'speaker'
                                                else fleet_opus.OpusEncoder())
                stream = stack.enter_context(peer.makefile('rb')) if role == 'speaker' else peer
                peers[role] = stream, codec
                stack.callback(_shutdown, peer)
            # A buffered GRANTED or AUX1 OK is not a new request after wake.
            slept = (_now_us() - boot) - (time.monotonic_ns() // 1000 - start)
            if slept >= MAX_AGE_MS * 1000:
                raise TimeoutError('Media setup interrupted by sleep; reconnect')
        if 'camera' in selection:
            if camera_demand is not None:
                cam_target, cam_identity = cam_pin
                streams['camera'] = lambda peer: _send_camera_on_demand(
                    peer, graph, env, cam_target, cam_identity, camera_demand)
            else:
                cam_name = f'fleet.{secrets.token_hex(12)}.camera'
                streams['camera'] = await _stream(stack, env, cam_name, 'camera', wireplumber=nodes.wireplumber)
                try:
                    async with asyncio.timeout_at(deadline):
                        while not (stream := nodes.resolve(cam_name, 'camera', stream=True)):
                            await graph.update()
                            nodes = _Nodes(graph)
                        own, = graph.select(*stream)
                        for target in targets['camera']:
                            graph.links.add((target, own))
                except TimeoutError as error:
                    raise TimeoutError('PipeWire camera stream did not start') from error
        async with asyncio.timeout_at(deadline):
            for out, inp in graph.links:
                subprocess.run(['pw-link', link_option(), str(out), str(inp)], env=env, timeout=1,
                               stdout=subprocess.DEVNULL, check=True)
        await _race(asyncio.to_thread(control.recv, 1),
                    _run(graph, peers, streams, client.workspace, generation, ready, speaker_opened))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('host', help='Exact MagicDNS hostname')
    parser.add_argument('workspace')
    parser.add_argument('--target', choices=('linux', 'windows'), default='linux')
    parser.add_argument('--remote', required=True, help='Explicit PipeWire graph name')
    for role, kind in _CLASSES.items():
        parser.add_argument('--' + role, help=kind + ' node.name')
    args = parser.parse_args()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP):
        signal.signal(sig, signal.default_int_handler)
    try:
        selection = {r: getattr(args, r) for r in _CLASSES if getattr(args, r) is not None}
        asyncio.run(join(Tailnet(args.host, args.workspace, args.target), args.remote, **selection))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'{parser.prog}: {exc or type(exc).__name__}\n')


if __name__ == '__main__':
    main()
