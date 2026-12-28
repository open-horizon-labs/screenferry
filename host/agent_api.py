"""ACCESS1: native window controls and optional views of live DATA attachments."""
import asyncio
import json
from pathlib import Path
import struct

import fleet_workspace
import receiver


SIZE = struct.Struct('!I')
MAX_REQUEST = 32768
MAX_REPLY = 8 * 1024 * 1024
MAX_IMAGE = 32 * 1024 * 1024
_FILTERS = {'role', 'name', 'enabled', 'value'}
_FIELDS = {
    'list_windows': set(), 'inspect_window': {'window_id', 'limit'},
    'press': {'element_id'}, 'set_value': {'element_id', 'value'},
    'control_status': set(),
    'screenshot': {'window_id'}, 'find': {'window_id', *_FILTERS},
    'click': {'window_id', 'screenshot_id', 'x', 'y'},
    'wait_for': {'window_id', 'timeout_ms', 'present', *_FILTERS},
}


def _validate(request, roles):
    if not isinstance(request, dict) or not isinstance(request.get('op'), str):
        raise ValueError('Expected a tool request')
    op = request['op']
    if op not in _FIELDS or request.keys() - {'op'} - _FIELDS[op]:
        raise ValueError('Unknown operation or argument')
    if 'accessibility' not in roles or (op in ('screenshot', 'click') and 'screenshot' not in roles):
        raise PermissionError('Role not granted')
    if op == 'click' and not {'x', 'y'} <= request.keys():
        raise ValueError('Expected screenshot pixel coordinates')
    for field in ('element_id', 'window_id', 'screenshot_id'):
        if field in _FIELDS[op] and not request.get(field):
            raise ValueError(f'Expected {field}')
    if op in ('find', 'wait_for') and not request.keys() & _FILTERS:
        raise ValueError('Specify a role, name, enabled state or value')
    if op == 'set_value' and 'value' not in request:
        raise ValueError('Expected value')
    for key, value in request.items():
        if key in ('enabled', 'present'):
            if type(value) is not bool:
                raise ValueError('Expected boolean')
        elif key in ('x', 'y'):
            if type(value) is not int or not 0 <= value < 32768:
                raise ValueError('Invalid screenshot coordinate')
        elif key in ('timeout_ms', 'limit'):
            maximum = 30000 if key == 'timeout_ms' else 1000
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f'{key} must be between 1 and {maximum}')
        elif (not isinstance(value, str) or '\0' in value or len(value) > (4096 if op == 'set_value' and key == 'value' else 512)):
            raise ValueError('Invalid or oversized text argument')
        else:
            value.encode('utf-8')  # Reject unpaired surrogates before invoking the native provider.
    if op == 'inspect_window':
        request.setdefault('limit', 250)


async def execute(request, roles, native):
    try:
        _validate(request, roles)
    except (ValueError, PermissionError) as exc:
        return {'error': str(exc)}
    if request['op'] not in ('find', 'wait_for'):
        return await native(request)
    # Keep unrelated text on the host. A partial scan can prove presence but not absence.
    query = {k: request[k] for k in _FILTERS if k in request}
    scan = dict(op='inspect_window', window_id=request['window_id'], limit=1000)
    clock = asyncio.get_running_loop().time
    deadline = clock() + request.get('timeout_ms', 5000) / 1000
    while True:
        result = await native(scan)
        if 'error' in result:
            return result
        matches = [e for e in result['elements'] if all(e.get(k) == v for k, v in query.items())]
        if request['op'] == 'find':
            return {'elements': matches, 'truncated': result['truncated']}
        present = request.get('present', True)
        if matches and present:
            return {'element': matches[0], 'present': True}
        if not matches and not present:
            if result['truncated']:
                return {'error': 'Cannot prove absence in a truncated tree'}
            return {'present': False}
        remaining = deadline - clock()
        if remaining <= 0:
            return {'error': 'Timed out waiting for matching control'}
        await asyncio.sleep(min(.25, remaining))
        if clock() >= deadline:
            return {'error': 'Timed out waiting for matching control'}


def _command(target, destination):
    if target == 'linux' and isinstance(destination, fleet_workspace.HeadlessSession):
        return ['/usr/bin/python3', '-I', str(Path(__file__).with_name('agent_linux.py').resolve())]
    if target == 'macos':
        return receiver.ssh(destination, receiver.SERVE, '--accessibility')
    if target == 'windows':
        return receiver.ssh(destination, 'screenferry-accessibility')
    raise PermissionError('No agent backend configured')


def encode(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()


class Viewer:
    """Only the paired DATA receiver may provide pixels or consume its own clicks."""

    def __init__(self, device, attachment, reader, writer, valid):
        self.window_id = f'viewer:{device}:{attachment}'
        self.reader, self.writer, self.valid = reader, writer, valid
        self.busy = False

    def close(self):
        self.writer.close()

    async def block(self, limit):
        length, = SIZE.unpack(await self.reader.readexactly(4))
        if not 0 < length <= limit:
            raise ValueError('Invalid viewer frame')
        return await self.reader.readexactly(length)

    async def call(self, request):
        if self.busy or not self.valid():
            return {'error': 'Receiver busy or disconnected'}
        self.busy = True
        try:
            data = encode({k: v for k, v in request.items() if k != 'window_id'})
            async with asyncio.timeout(10):
                self.writer.write(SIZE.pack(len(data)) + data)
                await self.writer.drain()
                reply = json.loads(await self.block(4096))
                if not self.valid() or not isinstance(reply, dict):
                    raise ValueError
                if isinstance(reply.get('error'), str):
                    return {'error': reply['error']}
                if request['op'] == 'click':
                    if reply.get('ok') is not True:
                        raise ValueError
                    return {'ok': True}
                token = reply.get('screenshot_id')
                if (not isinstance(token, str) or not 1 <= len(token) <= 128
                        or type(reply.get('clickable')) is not bool):
                    raise ValueError
                png = await self.block(MAX_IMAGE)
                if (not self.valid() or not png.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR')
                        or len(png) < 24 or struct.unpack_from('!II', png, 16) !=
                        (reply.get('width'), reply.get('height'))):
                    raise ValueError
                return {'screenshot_id': token, 'clickable': reply['clickable'], 'image': png}
        except (ValueError, OSError, TimeoutError, asyncio.IncompleteReadError, RecursionError):
            self.close()
            return {'error': 'Receiver link lost; last action may have completed'}
        except asyncio.CancelledError:
            self.close()
            raise
        finally:
            self.busy = False


async def serve_agent(reader, writer, target, destination, roles, valid, *, viewers=None, live=None):
    if 'accessibility' not in roles or not valid():
        raise PermissionError
    proc = env = last_view = None
    unavailable = destination is None

    async def native(request):
        nonlocal proc, env
        if proc is None:
            command = _command(target, destination)
            if target == 'linux':
                env = await asyncio.to_thread(fleet_workspace.discover, destination)
            if not valid():
                raise PermissionError
            proc = await asyncio.create_subprocess_exec(
                *command, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=MAX_REPLY)
        elif env is not None and await asyncio.to_thread(fleet_workspace.discover, destination) != env:
            raise PermissionError
        if not valid() or reader.at_eof():
            raise PermissionError
        proc.stdin.write(encode(request) + b'\n')
        async with asyncio.timeout(15):
            await proc.stdin.drain()
            line = await proc.stdout.readline()
        if not line or len(line) > MAX_REPLY or not line.endswith(b'\n'):
            raise ConnectionError('Native provider unavailable')
        result = json.loads(line)
        if not isinstance(result, dict):
            raise ConnectionError('Invalid native response')
        return result

    async def route(request):
        nonlocal unavailable, last_view
        op = request['op']
        window = request.get('window_id', '')
        if window.startswith('viewer:'):
            viewer = viewers().get(window) if viewers else None
            if not viewer:
                return {'error': 'Receiver disconnected; list windows again'}
            if op not in ('screenshot', 'click'):
                return {'error': 'Receiver has no accessibility tree'}
            if op == 'click' and last_view != (window, request['screenshot_id']):
                return {'error': 'Capture this receiver again before clicking'}
            last_view = None
            reply = await viewer.call(request)
            if reply.get('clickable'):
                last_view = (window, reply['screenshot_id'])
            return reply
        if not unavailable:
            try:
                result = await native(request)
            except (OSError, RuntimeError, ValueError, asyncio.IncompleteReadError):
                if not viewers or not valid():
                    raise
                # Never retry any native action or reuse its IDs in a new process.
                unavailable = True
        if unavailable:
            result = {'error': 'Native accessibility unavailable; list receiver views. '
                               'The last action may have completed.'}
        if viewers and op == 'list_windows':
            surfaces = [{'window_id': key, 'name': 'Receiver display', 'role': 'receiver'}
                        for key in viewers()]
            if surfaces:
                if 'error' in result:
                    result = {'windows': [], 'native_error': result['error']}
                result['receivers'] = surfaces
        return result

    generation = 0
    capture = elements = None

    async def dispatch(request):
        nonlocal generation, capture, elements, last_view
        op = request['op']
        if op == 'control_status':
            return live.status() if live else {'error': 'Live app sharing unavailable for this target'}
        if not live:
            return await route(request)
        if live.owner:
            return {'error': 'Human has control. Wait for Continue, then inspect again.'}
        if live.legacy_apps or live.controller:
            return {'error': 'An app viewer has input. Inspect again after control is released.'}
        if generation != live.generation:
            # Invalidate handles on *every* agent connection, including ones
            # that were idle throughout takeover and did not observe the pause.
            generation = live.generation
            capture = elements = last_view = None
        writing = op in ('press', 'set_value', 'click')
        if writing:
            if live.writing:
                return {'error': 'Another agent action is in progress; inspect again'}
            if generation:
                if op == 'click':
                    if capture != (request['window_id'], request['screenshot_id']):
                        return {'error': 'Capture the window again after handback'}
                elif not elements or request['element_id'] not in elements:
                    return {'error': 'Inspect the controls again after handback'}
            capture = None
            live.writing = True
        try:
            result = await route(request)
        finally:
            if writing:
                live.finish_write()
        if generation != live.generation:
            return {'error': 'Control changed while reading. Wait for Continue, then inspect again.'}
        if generation and op == 'screenshot':
            capture = (request['window_id'], result.get('screenshot_id'))
        elif generation and op == 'inspect_window':
            elements = {item['element_id'] for item in result.get('elements', ()) if 'element_id' in item}
        return result

    try:
        if not valid():
            raise PermissionError
        writer.write(f'OK {target}\n'.encode('ascii'))
        await writer.drain()
        while valid():
            length, = SIZE.unpack(await reader.readexactly(SIZE.size))
            if not 0 < length <= MAX_REQUEST:
                return
            raw = await asyncio.wait_for(reader.readexactly(length), 5)
            if not valid():
                return
            result = await execute(json.loads(raw.decode()), roles, dispatch)
            if not valid():
                return
            # Forward receiver PNGs without inflating them into a second JSON
            # string. Only the viewer branch can supply an actual bytes object.
            image = result.pop('image', None)
            if isinstance(image, bytes):
                result['image_bytes'] = len(image)
            elif 'image_bytes' in result:
                return
            data = encode(result)
            if len(data) > MAX_REPLY:
                return
            writer.write(SIZE.pack(len(data)))
            writer.write(data)
            if isinstance(image, bytes):
                writer.write(image)
            await asyncio.wait_for(writer.drain(), 10)
    except (TimeoutError, ConnectionError, ValueError, KeyError, RecursionError, asyncio.IncompleteReadError):
        # Never replay an action after an ambiguous failure or log native UI text.
        return
    finally:
        if proc is not None:
            proc.stdin.close()
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()
