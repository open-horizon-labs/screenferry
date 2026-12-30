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
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
from typing import NamedTuple

import fleet_opus
from aux_channels import _HEADER, _check_size, MAX_CAMERA, PCM_BYTES
from fleet_audio import FRAME_MS, LEASE_MS, MAX_AGE_MS, SILENCE, pcm_options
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
        cameras = []
        for key, (kind, info) in graph.objects.items():
            props = info.get('props', {})
            if kind == 'Node':
                name = props.get('node.name')
                if isinstance(name, str):
                    self.named[name] = None if name in self.named else key
                    if props.get('media.class') == 'Video/Source':
                        cameras.append((name, key))
            elif kind == 'Port':
                address = props.get('node.id'), props.get('port.direction')
                self.ports.setdefault(address, []).append((key, props.get('audio.channel')))
            elif kind == 'Link':
                self.occupied.update((info['output-node-id'], info['input-node-id']))
            elif kind == 'Client' and props.get('wireplumber.daemon') is True:
                self.wireplumber = True

        # A multi-sensor camera may publish several nodes with the same
        # node.name. Index the exact pins before excluding occupied sources.
        self.cameras = {}
        for name, key in cameras:
            ports = self.ports.get((key, 'out'), ())
            if len(ports) != 1:
                continue
            try:
                pin = name, graph.identity(key, [ports[0][0]])
            except BrokenPipeError:
                continue
            self.cameras[pin] = None if pin in self.cameras else key

    def devices(self):
        for name, key in self.named.items():
            if key is not None and self.graph.objects[key][1]['props'].get('media.class') != 'Video/Source':
                yield name, key, None
        for (name, identity), key in self.cameras.items():
            if key is not None:
                yield name, key, identity

    def resolve(self, name, role, *, stream=False, expected=None):
        if stream and name not in self.named:
            return None
        if role == 'camera' and not stream and expected is not None:
            node = self.cameras.get((name, expected))
            if node is None:
                raise PermissionError('Selected PipeWire device changed')
        else:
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
        if role == 'camera' and not stream and self.graph.unplugged(props, role):
            raise PermissionError('Selected PipeWire camera is unavailable')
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
        self.retiring_links = {}
        self.defaults = {}
        self.unavailable = set()
        self.device_serials = {}
        self.camera_modes = {}
        self.changed = asyncio.Event()

    def unplugged(self, props, role):
        try:
            return (int(props.get('device.id')), role, int(props.get('card.profile.device'))) in self.unavailable
        except (TypeError, ValueError):
            return False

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
        """Release this stream before its child exits and PipeWire removes its links."""
        self.nodes.discard(node)
        self.pinned.pop(node, None)
        for port in ports:
            self.pinned.pop(port, None)
        for pair in pairs:
            self.links.discard(pair)
            self.activating.discard(pair)
        for key, (kind, info) in self.objects.items():
            if kind != 'Link':
                continue
            pair = info['output-port-id'], info['input-port-id']
            if pair in pairs and key in self.pinned:
                self.retiring_links[key] = self.pinned.pop(key), pair

    def apply(self, rows):
        snapshot = False
        for row in rows:
            key, info = row['id'], row.get('info')
            if info is None:
                if key in self.pinned:
                    raise BrokenPipeError('Selected PipeWire node, port or link disappeared')
                self.objects.pop(key, None)
                self.device_serials.pop(key, None)
                self.camera_modes.pop(key, None)
                self.retiring_links.pop(key, None)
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
                dserial = (info.get('props') or {}).get('device.serial')
                if isinstance(dserial, str) and dserial.strip():
                    self.device_serials[key] = dserial.strip()
                else:
                    self.device_serials.pop(key, None)
                routes = (info.get('params') or {}).get('EnumRoute') or ()
                by_dev = {}
                for route in routes:
                    direction = route.get('direction')
                    if direction not in ('Output', 'Input'):
                        continue
                    avail = route.get('available')
                    for dev_idx in route.get('devices') or ():
                        by_dev.setdefault((direction, dev_idx), set()).add(avail)
                self.unavailable = {item for item in self.unavailable if item[0] != key}
                for (direction, dev_idx), states in by_dev.items():
                    if states == {'no'}:
                        roles = ('speaker',) if direction == 'Output' else ('mic', 'camera')
                        for role in roles:
                            self.unavailable.add((key, role, dev_idx))
            elif row['type'] in ('PipeWire:Interface:Node', 'PipeWire:Interface:Port', 'PipeWire:Interface:Link',
                                 'PipeWire:Interface:Client'):
                kind = row['type'].rsplit(':', 1)[1]
                self.objects[key] = kind, info
                if kind == 'Node' and (info.get('props') or {}).get('media.class') == 'Video/Source':
                    modes = {}
                    for fmt in (info.get('params') or {}).get('EnumFormat') or ():
                        sz = fmt.get('size')
                        if isinstance(sz, dict) and isinstance(sz.get('width'), int) and isinstance(sz.get('height'), int):
                            pair = sz['width'], sz['height']
                            if pair[0] > 0 and pair[1] > 0:
                                # A camera may advertise both raw and compressed video at the same size.
                                pixel = fmt.get('format')
                                color = (fmt.get('mediaSubtype', 'raw') == 'raw' and isinstance(pixel, str)
                                         and not pixel.startswith('GRAY'))
                                modes[pair] = color or modes.get(pair, False)
                    if modes:
                        self.camera_modes[key] = modes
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
                # Demand ended before the registry removal arrived. A new link
                # on the same ports must never inherit this exemption.
                if self.retiring_links.get(key) != (info.get('props', {}).get('object.serial'), pair):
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


def _sensor_formats(info):
    return sorted({fmt['format'] for fmt in (info.get('params') or {}).get('EnumFormat') or ()
                   if isinstance(fmt.get('format'), str)})


def _sensor_label(info):
    # Use advertised formats and paths for display only, never for routing.
    formats = set(_sensor_formats(info))
    prefix = ''
    if formats & {'NV12', 'YUY2', 'I420', 'UYVY', 'RGB', 'BGR'}:
        prefix = 'Color · '
    elif formats and all(fmt.startswith('GRAY') for fmt in formats):
        prefix = 'Grayscale · '
    props = info['props']
    path = props.get('api.v4l2.path')
    if not isinstance(path, str) or not re.fullmatch(r'/dev/video[0-9]+', path):
        path = f"Node {props['object.serial']}"
    return prefix + path


def _camera_stable_id(graph, info):
    """Hardware sensor identifier for preference restore across replugs/reboots (never for routing)."""
    formats = _sensor_formats(info)
    if not formats:
        return None
    props = info.get('props') or {}
    try:
        dev_id = int(props.get('device.id'))
    except (TypeError, ValueError):
        dev_id = None
    dserial = graph.device_serials.get(dev_id) if dev_id is not None else None
    fmt_tag = ','.join(formats)
    if dserial:
        return f'v4l2-serial:{dserial}:{fmt_tag}'
    bus = props.get('api.v4l2.cap.bus_info')
    card = props.get('api.v4l2.cap.card')
    if isinstance(bus, str) and bus.strip() and isinstance(card, str) and card.strip():
        return f'v4l2-bus:{bus.strip()}:{card.strip()}:{fmt_tag}'
    return None


def _inventory(remote):
    graph = _Graph()
    snapshot = subprocess.check_output(['pw-dump', '-N'], env=_environment(remote), timeout=2)
    if not graph.apply(json.loads(snapshot)):
        raise BrokenPipeError('Missing PipeWire daemon identity')
    choices = {role: [] for role in _CLASSES}
    nodes = _Nodes(graph)
    devices = list(nodes.devices())
    camera_labels = {}
    for name, key, _ in devices:
        props = graph.objects[key][1]['props']
        if _ROLES.get(props.get('media.class')) == 'camera':
            label = props.get('node.description')
            display = (label.strip() if isinstance(label, str) else '') or name
            camera_labels[display] = camera_labels.get(display, 0) + 1
    for name, key, pin in devices:
        info = graph.objects[key][1]
        props = info['props']
        role = _ROLES.get(props.get('media.class'))
        if role is None:
            continue
        try:
            target = nodes.resolve(_name(name), role, expected=pin)
            identity = pin or graph.identity(*target)
        except (ValueError, PermissionError, BrokenPipeError):
            continue
        label = props.get('node.description')
        label = label.strip() if isinstance(label, str) else ''
        unplugged = role != 'camera' and graph.unplugged(props, role)
        display = label or name
        if role == 'camera' and (nodes.named[name] is None or camera_labels.get(display, 0) > 1):
            display += ' — ' + _sensor_label(info)
        if unplugged:
            display += ' (unplugged)'
        entry = dict(name=name, label=display, identity=identity,
                     _order=(unplugged, name != graph.defaults.get(role), display.lower(), name))
        if role == 'camera':
            stable = _camera_stable_id(graph, info)
            if stable:
                entry['stable_id'] = stable
        choices[role].append(entry)
    for role in ('mic', 'speaker'):
        choices[role].sort(key=lambda item: item.pop('_order'))
    for item in choices['camera']:
        item.pop('_order', None)
    return graph, choices


def supports_camera_mode(modes, width, height):
    """True when a camera natively offers >= (width, height) at the exact aspect ratio."""
    return any(w >= width and h >= height and w * height == h * width for w, h in modes)


def _camera_options(graph, node, fmt, *, target, pinned):
    """Constrain the sensor before scaling. Only a pinned fixed GRAY8 sensor may be padded."""
    modes = graph.camera_modes.get(node)
    if not modes:
        return ()
    # PipeWire may otherwise negotiate the first mode (e.g. 640x480) and
    # fail the sender's ingress check even though the camera supports 720p.
    native = min((size for size, color in modes.items()
                  if color and supports_camera_mode((size,), fmt.width, fmt.height)), default=None)
    if native:
        return '--native', *native
    if supports_camera_mode(modes, fmt.width, fmt.height):
        return ()
    if target == 'windows' and pinned and len(modes) == 1:
        width, height = next(iter(modes))
        info = graph.objects[node][1]
        formats = (info.get('params') or {}).get('EnumFormat')
        if (width <= fmt.width and height <= fmt.height and formats
                and all(mode.get('format') == 'GRAY8' and mode.get('mediaSubtype', 'raw') == 'raw'
                        and mode.get('size') == {'width': width, 'height': height} for mode in formats)):
            return width, height
    raise ValueError(f'Camera resolution unsupported for host {fmt.width}x{fmt.height}')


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
    # Registration is name-based. Never promote a namesake when the
    # verified loopback itself is busy or missing from selectable devices.
    if sum(kind == 'Node' and info.get('props', {}).get('node.name') == name
           for kind, info in graph.objects.values()) != 1:
        return False, 'The BlurCam PipeWire name is ambiguous.'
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


def _sender_blurred(graph, remote, node):
    props = graph.objects[node][1]['props']
    if remote != 'pipewire-0' or props.get('api.v4l2.cap.card') != 'BlurCam':
        return False
    registered, _ = _blurcam(graph, [{'name': props['node.name']}], False)
    return registered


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
        self.pending = ()
        self.next_stamp = 0
        self.partial = b''
        self.skip = 0
        self.last_read = self.partial_since = _now_us()

    def data_received(self, data):
        now = _now_us()
        gap = now - self.last_read
        self.last_read = now
        if gap > MAX_AGE_MS * 1000:
            # No capture timestamps in the raw pipe. After a scheduler stall
            # discard this read and one possibly blocked pw-cat write, keeping
            # our byte position even if the read split a sample.
            self.skip = PCM_BYTES + (self.skip - len(self.partial) - len(data)) % PCM_BYTES
            self.partial = b''
            self.pending = ()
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
            since = self.partial_since if end == PCM_BYTES else now
            latest = (now, since, data[end - PCM_BYTES:end])
            # A 1024-sample read can finish two 960-sample packets. Preserve
            # that pair, never a queue across reads or a backlog behind a
            # blocked write. A mute supersedes speech even in the same read.
            if end == 2 * PCM_BYTES and not self.ready.is_set() and latest[2] != SILENCE \
                    and now >= self.next_stamp + 1000:
                # The receiver compares whole milliseconds. Fit the earlier
                # packet before this read without dating either in the future.
                stamp = max(self.next_stamp, now - FRAME_MS * 1000)
                earlier = (stamp, min(stamp, self.partial_since), data[:PCM_BYTES])
                self.pending = (earlier, latest)
            else:
                self.pending = (latest,)
            self.ready.set()
            self.partial_since = now

    def connection_lost(self, exc):
        self.pending = ()
        self.closed.set()
        self.ready.set()

    async def prime(self):
        # Active PipeWire links can precede actual samples. Never announce
        # sharing on a pre-link fragment or during the stale-pipe drain.
        self.pending = ()
        if self.partial:
            self.skip = PCM_BYTES - len(self.partial)
            self.partial = b''
        while not self.closed.is_set():
            self.ready.clear()
            await self.ready.wait()
            if self.pending and _now_us() - self.pending[-1][1] <= MAX_AGE_MS * 1000:
                return
        raise BrokenPipeError('Microphone disconnected')

    async def watch(self):
        await self.closed.wait()
        raise BrokenPipeError('Microphone disconnected')

    def _write(self, peer, batch, frame, payload):
        # The executor itself can be busy. Don't send a superseded or expired
        # frame, and don't change its timestamp when the socket unblocks.
        stamp, since, _ = frame
        if batch is self.pending and _now_us() - since <= MAX_AGE_MS * 1000:
            peer.sendall(_HEADER.pack(stamp, len(payload)) + payload)
            return True
        return False

    async def send(self, peer, encoder=None, captions=None, *, lane=None):
        while True:
            await self.ready.wait()
            if lane is not None and lane.stream is not self:
                return
            batch = self.pending
            for frame in batch:
                if batch is not self.pending:
                    break
                stamp, since, _ = frame
                if stamp < self.next_stamp or _now_us() - since > MAX_AGE_MS * 1000:
                    continue
                self.next_stamp = stamp + 1000
                # Keep codec access on the loop: cancellation can't destroy
                # native state while a socket worker is still using it.
                pcm = frame[2]
                payload = encoder.encode(pcm) if encoder is not None else pcm
                sent = await asyncio.to_thread(self._write, peer, batch, frame, payload)
                if sent and captions is not None and (lane is None or lane.stream is self):
                    captions.send('mic', since, pcm)
            # Leave ready set throughout a write so a new read during a
            # stall replaces this batch with just its newest packet.
            if batch is self.pending:
                self.ready.clear()


class _CameraSource(NamedTuple):
    reader: asyncio.StreamReader
    control: object
    codec: str


def _offer_hevc(env):
    return bool(shutil.which('gst-inspect-1.0', path=env['PATH']) and subprocess.run(
        ['gst-inspect-1.0', '--exists', 'v4l2h265enc'], env=env, timeout=2,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL).returncode == 0)


async def _camera_stream(stack, env, name, fmt, options=()):
    child = _child(stack, env, [
        '/usr/bin/python3', '-B', str(Path(__file__).with_name('fleet_camera_sender.py')),
        name, fmt.codec, str(fmt.width), str(fmt.height), str(fmt.fps), *map(str, options)], stdin=subprocess.PIPE)
    return _CameraSource(await _reader(stack, child.stdout, 65536), child.stdin, fmt.codec)


async def _stream(stack, env, name, role, *, wireplumber=False):
    # No policy-based routing, even on a graph running WirePlumber. Only our
    # explicit links may connect these streams, and we never recreate a link.
    flags = [f'node.name={name}', 'node.autoconnect=false', 'node.dont-fallback=true',
             'node.dont-reconnect=true', 'node.dont-move=true']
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


class _AudioLane:
    """A persistent AUX1 lane, with a fresh pinned pw-cat for each active interval."""

    def __init__(self, graph, env, role, pin, wireplumber):
        self.graph, self.env, self.role = graph, env, role
        self.target, self.identity = pin
        self.wireplumber = wireplumber
        self.wanted = asyncio.Event()
        self.settled = asyncio.Event()
        self.burst = None
        self.stream = None
        self.opened_us = None

    def demand(self, active):
        if active:
            if not self.wanted.is_set():
                self.settled.clear()
                self.wanted.set()
            return
        self.revoke()
        self.settled.set()

    def revoke(self):
        self.wanted.clear()
        self.settled.clear()
        stream, self.stream = self.stream, None
        if self.role == 'mic' and stream is not None:
            # Invalidate even a write queued in the executor. Wake the single
            # socket writer so it can return to silence without concurrent sends.
            stream.pending = ()
            stream.ready.set()
        if self.burst is not None:
            self.burst.cancel()

    async def follow(self):
        while True:
            await self.wanted.wait()
            self.burst = asyncio.create_task(self._open())
            try:
                await self.burst
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            finally:
                self.burst = None
                self.stream = None

    async def _open(self):
        graph, role = self.graph, self.role
        if graph.identity(*self.target) != self.identity:
            raise PermissionError('Selected PipeWire device changed')
        name = f'fleet.{secrets.token_hex(12)}.{role}'
        with ExitStack() as stack:
            async with asyncio.timeout(STARTUP):
                stream = await _stream(stack, self.env, name, role, wireplumber=self.wireplumber)
                # graph.watch() is the only registry reader after admission.
                while not (own := _Nodes(graph).resolve(name, role, stream=True)):
                    graph.changed.clear()
                    await graph.changed.wait()
                port, = graph.select(*own)
                pairs = {(port, p) if role == 'speaker' else (p, port) for p in self.target[1]}
                graph.activating.update(pairs)
                stack.callback(graph.release_stream, *own, pairs)
                for out, inp in pairs:
                    cmd = ['pw-link', link_option(), str(out), str(inp)]
                    proc = _child(stack, self.env, cmd, stdout=subprocess.DEVNULL)
                    if code := await asyncio.to_thread(proc.wait, 1):
                        raise subprocess.CalledProcessError(code, cmd)
                while True:
                    active = {(info['output-port-id'], info['input-port-id'])
                              for kind, info in graph.objects.values()
                              if kind == 'Link' and info.get('state') == 'active'}
                    if pairs <= active:
                        break
                    graph.changed.clear()
                    await graph.changed.wait()
                graph.activating.difference_update(pairs)
                graph.links.update(pairs)
                if not graph.linked():
                    raise BrokenPipeError('Selected PipeWire link stopped')
                if role == 'mic':
                    await stream.prime()
            self.opened_us = _now_us()
            self.stream = stream
            self.settled.set()
            if role == 'mic':
                await stream.watch()
            else:
                await asyncio.Future()  # graph.watch owns link and process loss.

    async def send_mic(self, peer, encoder, captions):
        next_stamp = 0
        while True:
            source = self.stream
            if source is not None:
                source.next_stamp = max(source.next_stamp, next_stamp)
                # Do not carry Opus lookahead across standby or into an idle packet.
                with ExitStack() as stack:
                    active = stack.enter_context(fleet_opus.OpusEncoder()) if encoder else None
                    await source.send(peer, active, captions, lane=self)
                next_stamp = source.next_stamp
                continue
            stamp = _now_us()
            if stamp >= next_stamp:
                payload = encoder.encode(SILENCE) if encoder else SILENCE
                await asyncio.to_thread(self._heartbeat, peer, stamp, payload)
                next_stamp = stamp + 1000
            await asyncio.sleep(max(0, (stamp + FRAME_MS * 1000 - _now_us()) / 1_000_000))

    @staticmethod
    def _heartbeat(peer, stamp, payload):
        if _now_us() - stamp <= MAX_AGE_MS * 1000:
            peer.sendall(_HEADER.pack(stamp, len(payload)) + payload)


def _set_audio_demand(lanes, mask):
    if (mask & 1 and 'mic' not in lanes) or (mask & 2 and 'speaker' not in lanes):
        raise PermissionError('Audio demand for an unselected role')
    for role, lane in lanes.items():
        lane.demand(mask & (1 if role == 'mic' else 2))


async def _watch_audio_demand(peer, lanes):
    try:
        while data := await asyncio.to_thread(peer.recv, 64):
            for value in data:
                if not ord('0') <= value <= ord('3'):
                    raise ValueError('Invalid audio demand signal')
                _set_audio_demand(lanes, value - ord('0'))
        raise BrokenPipeError('Audio demand channel closed')
    finally:
        for lane in lanes.values():
            lane.revoke()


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
    if check_demand:
        change = _poll_demand(peer)
        if change is False:
            return 'standby'
        if change is True:
            # A rapid 0 → 1 may already be queued. Restart the reference chain.
            return False
    # A queued executor job can outlive the frame, including an initial IDR
    # for which the remote receiver has no clock reference yet.
    if _now_us() - stamp >= MAX_AGE_NS // 1000:
        return False
    peer.sendall(_HEADER.pack(stamp, len(unit)) + unit)
    return True


async def _send_camera_frames(peer, source, *, check_demand=False):
    # Capture children stamp CLOCK_BOOTTIME at ingress. Raw framed readers
    # use wall-clock PTS; translate that epoch once, never rebase a backlog.
    if isinstance(source, _CameraSource):
        source, control, codec = source
        epoch_us = 0
    else:
        control, codec = None, 'h264'
        epoch_us = time.time_ns() // 1000 - _now_us()
    waiting = control is not None
    while True:
        if check_demand:
            read_task = asyncio.create_task(source.readuntil(b'\n'))
            try:
                while True:
                    done, _ = await asyncio.wait({read_task}, timeout=0.25)
                    if done:
                        line = read_task.result()
                        break
                    change = await asyncio.to_thread(_poll_demand, peer, 0.0)
                    if change is False:
                        read_task.cancel()
                        await asyncio.gather(read_task, return_exceptions=True)
                        return False
                    if change is True:
                        waiting = True
                        control.write(b'I')
            except BaseException:
                read_task.cancel()
                await asyncio.gather(read_task, return_exceptions=True)
                raise
        else:
            line = await source.readuntil(b'\n')
        if not re.fullmatch(rb'[0-9]{1,19} [0-9]{1,7}\n', line):
            raise ValueError('Invalid camera packet header')
        pts, size = map(int, line.split())
        if not 4 < size <= MAX_CAMERA:
            raise ValueError('Invalid camera packet size')
        unit = await source.readexactly(size)
        if not unit.startswith((b'\0\0\1', b'\0\0\0\1')):
            raise ValueError('Expected Annex B camera packet')
        stamp = pts - epoch_us
        age = _now_us() - stamp
        if stamp < 0 or age < 0:
            raise ValueError('Invalid camera clock')
        if age >= MAX_AGE_NS // 1000:
            # Even the first packet can be stale before the host learns our
            # clock. Never send deltas referencing a picture we discarded.
            result = False
        else:
            if control is not None or waiting:
                restart = _restart(unit, codec)
                if waiting and not restart:
                    continue
            if check_demand:
                result = await asyncio.to_thread(_write_camera, peer, stamp, unit, check_demand=True)
                if result == 'standby':
                    return False
            else:
                result = await asyncio.to_thread(_write_camera, peer, stamp, unit)
        waiting = not result
        if waiting and control is not None:
            control.write(b'I')


async def _send_camera_on_demand(peer, graph, env, cam_target, cam_identity, initial_demand, fmt, options):
    """Own the pinned capture child only while the host reports DEMAND 1."""
    # Other AUX lanes may have taken time to join since the first reply.
    changed = await asyncio.to_thread(_poll_demand, peer)
    demanded = initial_demand if changed is None else changed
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
            source = await _camera_stream(burst, env, name, fmt, options)
            deadline = asyncio.get_running_loop().time() + STARTUP
            try:
                async with asyncio.timeout_at(deadline):
                    while not (stream := _Nodes(graph).resolve(name, 'camera', stream=True)):
                        graph.changed.clear()
                        await graph.changed.wait()
                    own_node, own_ports = stream
                    own, = graph.select(own_node, own_ports)
                    # Demand can be withdrawn during encoder startup. Check
                    # again before linking the selected physical sensor.
                    if await asyncio.to_thread(_poll_demand, peer) is False:
                        graph.release_stream(own_node, own_ports, ())
                        demanded = False
                        continue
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


async def _send(peer, source, role, encoder=None, captions=None):
    if role == 'mic':
        return await _race(source.watch(), source.send(peer, encoder, captions))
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


class _SpeakerBoost:
    """Local playback only. One leveler per share, owned by the audio event loop."""

    def __init__(self):
        self.leveler = None
        self.last = None

    def enable(self, enabled):
        if enabled == (self.leveler is not None):
            return True
        if enabled:
            try:
                from call_memory.live.fleet_voice import VoiceBoost
                self.leveler = VoiceBoost()
            except (ImportError, OSError, RuntimeError):
                return False
        else:
            self.leveler.close()
            self.leveler = None
        self.last = None
        return True

    def reset(self):
        if self.last is not None:
            self.leveler.reset()
            self.last = None

    def process(self, stamp, pcm):
        if self.leveler is None:
            return pcm
        # Never play buffered speech across a mute or a dropped playback packet.
        silent = pcm == SILENCE
        if self.last is not None and (silent or stamp - self.last > FRAME_MS * 1500):
            self.reset()
        if silent:
            return pcm
        self.last = stamp
        return self.leveler.process(pcm)


async def _play(stream, fd, opened_us, decoder=None, captions=None, boost=None):
    lane = fd if isinstance(fd, _AudioLane) else None
    playing_since = None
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
            if boost:
                boost.reset()
            continue
        if lane is not None:
            fd = lane.stream
            if fd is None or captured < lane.opened_us + quantum:
                # Drain the authenticated lane and keep its clock, never queue
                # idle audio or play a packet spanning the activation boundary.
                deadline = now + LEASE_MS * 1000
                continue
            if playing_since != lane.opened_us:
                if boost:
                    boost.reset()
                playing_since = lane.opened_us
        # Linux pipes round up to a page (sometimes 64 KiB). Limit by actual
        # bytes queued instead, and never retry a full playback pipe.
        if int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), 'little') <= PCM_BYTES:
            with suppress(BlockingIOError):
                # Apply the effect after decode and admission, only to the local
                # speaker. Captions use the current packet, not delayed history.
                os.write(fd, boost.process(stamp, payload) if boost else payload)
                deadline = now + LEASE_MS * 1000
                if captions is not None:
                    captions.send('speaker', captured, payload)
                continue
        # A full queue or EAGAIN skipped a packet. Bunched sender timestamps
        # can hide that gap from the leveler's timestamp check.
        if boost:
            boost.reset()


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


async def guest_audio(media, workspace, guest, reader, writer, device, roles, valid, *, camera, guest_demand=None):
    """Observe the same graph from admission to disconnect. Never wire a guest here."""
    from fleet_pipewire import listening, remote_name
    remote = remote_name(workspace)
    pids = media.endpoint_pids() if guest else {}
    with ExitStack() as stack:
        if pids and listening(workspace):
            monitor = _child(stack, _environment(remote), ['pw-dump', '-m', '-N'])
            graph = _Graph(await _reader(stack, monitor.stdout, 16 << 20))
            await asyncio.wait_for(graph.initial(), 2)
            links = _guest_links(graph, remote, guest, pids)
        else:
            links = {}
        if links and pids != media.endpoint_pids():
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
        await _race(graph.watch(), media.session(reader, writer, device, roles, valid, guest_demand=guest_demand))


async def _run(graph, peers, streams, workspace, generation, ready, speaker_opened, voice_control=None, captions=None,
               demand=None):
    timeout = STARTUP
    if speaker_opened is not None:
        timeout = (speaker_opened + LEASE_MS * 1000 - _now_us()) / 1_000_000
        if timeout <= 0:
            raise TimeoutError('Speaker stalled')
    deadline = asyncio.get_running_loop().time() + timeout
    async with asyncio.timeout_at(deadline):
        while not graph.linked(starting=True):
            await graph.update()

    def joined():
        if ready is None:
            print(f"Joined {workspace}: {','.join(streams)} (generation {generation}). Ctrl-C to leave.",
                  file=sys.stderr, flush=True)
        else:
            ready()

    async def announce(lanes):
        # Idle is ready immediately. Already-demanded inputs must still prove
        # a whole post-link quantum while both AUX1 lanes keep their clocks.
        while not all(lane.settled.is_set() for lane in lanes.values()):
            for lane in lanes.values():
                await lane.settled.wait()
        joined()
        await asyncio.Future()

    async def forward():
        if demand is None and 'mic' in streams:
            async with asyncio.timeout_at(deadline):
                await streams['mic'].prime()
        if speaker_opened is not None and _now_us() >= speaker_opened + LEASE_MS * 1000:
            raise TimeoutError('Speaker stalled')
        tasks = []
        if demand is not None:
            lanes = {role: streams[role] for role in AUDIO.intersection(streams)}
            tasks.append(_watch_audio_demand(demand, lanes))
            tasks.extend(lane.follow() for lane in lanes.values())
            tasks.append(announce(lanes))
        else:
            joined()
        boost = _SpeakerBoost() if voice_control is not None and 'speaker' in streams else None
        if boost:
            tasks.append(voice_control(boost.enable))
        for role, (peer, codec) in peers.items():
            if role == 'speaker':
                tasks.append(_play(peer, streams[role], speaker_opened, codec, captions, boost))
            elif role == 'mic' and demand is not None:
                tasks.append(streams[role].send_mic(peer, codec, captions))
            elif role == 'camera' and callable(streams[role]):
                tasks.append(streams[role](peer))
            else:
                tasks.append(_send(peer, streams[role], role, codec, captions))
        try:
            await _race(*tasks)
        finally:
            if boost:
                boost.enable(False)

    await _race(graph.watch(), forward())


async def bind_streams(graph, targets, names, deadline):
    """Pin each newly created stream before making any PipeWire links."""
    nodes = _Nodes(graph)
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
        raise TimeoutError(f'PipeWire {role} stream did not start') from error


async def link_streams(graph, env, deadline):
    async with asyncio.timeout_at(deadline):
        for out, inp in graph.links:
            subprocess.run(['pw-link', link_option(), str(out), str(inp)], env=env, timeout=1,
                           stdout=subprocess.DEVNULL, check=True)


async def join(client, remote, *, expected=None, ready=None, voice_control=None, captions=None, **selection):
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
        audio_pins = {}
        cam_pin = None
        target = getattr(client, 'target', None)
        kvm = target == 'kvm'
        blurred = hevc = False
        for role, name in selection.items():
            node, ports = nodes.resolve(name, role, expected=expected[role] if expected is not None else None)
            ident = graph.identity(node, ports)
            if expected is not None and expected[role] != ident:
                raise PermissionError('Selected PipeWire device changed')
            shared = role != 'camera' and nodes.wireplumber
            targets[role] = graph.select(node, ports, shared=shared)
            if role in AUDIO:
                audio_pins[role] = (node, ports), ident
            if role == 'camera' and not kvm:
                cam_pin = (node, list(ports)), ident
                # Resolve registration against this same live registry and the
                # selected node, never a description or an unrelated BlurCam.
                blurred = _sender_blurred(graph, remote, node)
                hevc = await asyncio.to_thread(_offer_hevc, env)
        if kvm:
            return await client.forward(stack, env, graph, targets, nodes.wireplumber, ready)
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
        demand = None
        negotiate = getattr(client, 'audio_demand', None)
        if audio_pins and target in ('linux', 'windows') and negotiate is not None:
            demand = stack.enter_context(negotiate(generation))
        if demand is not None:
            demand, mask = demand
            stack.callback(_shutdown, demand)
            streams = {role: _AudioLane(graph, env, role, pin, nodes.wireplumber)
                       for role, pin in audio_pins.items()}
            _set_audio_demand(streams, mask)
        else:
            names = {role: f'fleet.{secrets.token_hex(12)}.{role}' for role in audio_pins}
            streams = {r: await _stream(stack, env, names[r], r, wireplumber=nodes.wireplumber)
                       for r in audio_pins}
        deadline = asyncio.get_running_loop().time() + STARTUP
        if demand is None:
            await bind_streams(graph, targets, names, deadline)
        async with asyncio.timeout_at(deadline):
            peers = {}
            speaker_opened = None
            camera_demand = None
            for role in sorted(selection, key=('camera', 'mic', 'speaker').index):
                if role == 'camera':
                    peer, fmt = stack.enter_context(client.camera(generation, hevc=hevc, blurred=blurred))
                    camera_options = _camera_options(graph, cam_pin[0][0], fmt, target=target, pinned=expected is not None)
                    camera_demand = await asyncio.to_thread(_poll_demand, peer, 0.15)
                    opus = False
                else:
                    peer, opus = stack.enter_context(client.aux(generation, role))
                    if role == 'speaker':
                        speaker_opened = _now_us()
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
                    peer, graph, env, cam_target, cam_identity, camera_demand, fmt, camera_options)
            else:
                cam_name = f'fleet.{secrets.token_hex(12)}.camera'
                streams['camera'] = await _camera_stream(stack, env, cam_name, fmt, camera_options)
                await bind_streams(graph, targets, {'camera': cam_name}, deadline)
        await link_streams(graph, env, deadline)
        await _race(asyncio.to_thread(control.recv, 1),
                    _run(graph, peers, streams, client.workspace, generation, ready, speaker_opened,
                         voice_control, captions, demand))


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
