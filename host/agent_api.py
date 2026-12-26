"""ACCESS1: one paired session, one native handle namespace, no display attachment."""
import asyncio
import json
from pathlib import Path
import struct

import fleet_workspace
import receiver


SIZE = struct.Struct('!I')
MAX_REQUEST = 32768
MAX_REPLY = 8 * 1024 * 1024
_FILTERS = {'role', 'name', 'enabled', 'value'}
_FIELDS = {
    'list_windows': set(), 'inspect_window': {'window_id', 'limit'},
    'press': {'element_id'}, 'set_value': {'element_id', 'value'},
    'screenshot': {'window_id'}, 'find': {'window_id', *_FILTERS},
    'wait_for': {'window_id', 'timeout_ms', 'present', *_FILTERS},
}


def _validate(request, roles):
    if not isinstance(request, dict) or not isinstance(request.get('op'), str):
        raise ValueError('Expected a tool request')
    op = request['op']
    if op not in _FIELDS or request.keys() - {'op'} - _FIELDS[op]:
        raise ValueError('Unknown operation or argument')
    if 'accessibility' not in roles or (op == 'screenshot' and 'screenshot' not in roles):
        raise PermissionError('Role not granted')
    for field in ('element_id', 'window_id'):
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


async def serve_agent(reader, writer, target, destination, roles, valid):
    if 'accessibility' not in roles or not valid():
        raise PermissionError
    command = _command(target, destination)
    env = await asyncio.to_thread(fleet_workspace.discover, destination) if target == 'linux' else None
    if not valid():
        raise PermissionError
    proc = await asyncio.create_subprocess_exec(
        *command, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=MAX_REPLY)

    async def native(request):
        if env is not None and await asyncio.to_thread(fleet_workspace.discover, destination) != env:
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
            result = await execute(json.loads(raw.decode()), roles, native)
            if not valid():
                return
            data = encode(result)
            if len(data) > MAX_REPLY:
                return
            writer.write(SIZE.pack(len(data)))
            writer.write(data)
            await asyncio.wait_for(writer.drain(), 10)
    except (TimeoutError, ConnectionError, ValueError, KeyError, RecursionError, asyncio.IncompleteReadError):
        # Never replay an action after an ambiguous failure or log native UI text.
        return
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
