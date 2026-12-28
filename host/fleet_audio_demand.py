"""Observe Linux app use of the existing private audio bridge. Never create links."""
import asyncio
from contextlib import ExitStack
import re

from fleet_endpoint import _Graph, _child, _environment, _race, _reader
from fleet_pipewire import remote_name


# Bit, virtual device, device port, application stream, application port direction.
_ROLES = {
    'mic': (1, 'Audio/Source', 'capture_MONO', 'Stream/Input/Audio', 'in'),
    'speaker': (2, 'Audio/Sink', 'playback_MONO', 'Stream/Output/Audio', 'out'),
}
_NON_APP = re.compile(r'(?<![a-z0-9])(?:qemu|monitor|probe|loopback|peak detect)(?![a-z0-9])', re.I)


def _props(graph, key, kind):
    actual, info = graph.objects.get(key, (None, None))
    return info['props'] if actual == kind else {}


def _pin(graph, remote, role, pid):
    """The name alone is reusable. Pin the child, virtual node and mono port."""
    _, device, name, _, _ = _ROLES[role]
    address = remote + '.' + role
    nodes = [key for key, (kind, info) in graph.objects.items()
             if kind == 'Node' and info['props'].get('node.name') == address]
    if len(nodes) != 1:
        raise BrokenPipeError('Missing or ambiguous private audio endpoint')
    node = nodes[0]
    props = _props(graph, node, 'Node')
    client = props.get('client.id')
    if (not pid or props.get('node.virtual') is not True or props.get('media.class') != device
            or _props(graph, client, 'Client').get('application.process.id') != pid):
        raise BrokenPipeError('Unowned private audio endpoint')
    ports = [key for key, (kind, info) in graph.objects.items()
             if kind == 'Port' and info['props'].get('node.id') == node
             and info['props'].get('port.name') == name]
    if len(ports) != 1:
        raise BrokenPipeError('Missing or ambiguous private audio port')
    graph.pin(client)
    graph.select(node, ports)
    return node, ports[0]


def _application(graph, node, port, stream, direction):
    kind, info = graph.objects.get(node, (None, None))
    if kind != 'Node' or info.get('state') != 'running':
        return False
    props = info['props']
    if props.get('media.class') != stream:
        return False
    peer = _props(graph, port, 'Port')
    if (peer.get('node.id') != node or peer.get('port.direction') != direction
            or peer.get('port.monitor') or props.get('stream.capture.sink')
            or props.get('stream.monitor') or props.get('resample.peaks')):
        return False
    # A Windows codec can run indefinitely on this graph. Meter/probe and
    # loopback streams can also look just like ordinary recording clients.
    if '.windows.' in props.get('node.name', ''):
        return False
    client = _props(graph, props.get('client.id'), 'Client')
    return not any(_NON_APP.search(str(source.get(key, '')))
                   for source, keys in ((props, ('node.name', 'media.name', 'media.role', 'media.category',
                                                 'application.name', 'application.process.binary')),
                                        (client, ('application.process.binary', 'application.name')))
                   for key in keys)


def _mask(graph, endpoints):
    mask = 0
    for kind, info in graph.objects.values():
        if kind != 'Link' or info.get('state') != 'active' or (info.get('props') or {}).get('link.passive'):
            continue
        source = info['output-node-id'], info['output-port-id']
        sink = info['input-node-id'], info['input-port-id']
        for role, endpoint in endpoints.items():
            bit, _, _, stream, direction = _ROLES[role]
            device, peer = (source, sink) if role == 'mic' else (sink, source)
            if device == endpoint and not mask & bit and _application(graph, *peer, stream, direction):
                mask |= bit
    return mask


async def _monitor(workspace, roles, pids, publish):
    remote = remote_name(workspace)
    with ExitStack() as stack:
        child = _child(stack, _environment(remote), ['pw-dump', '-m', '-N'])
        graph = _Graph(await _reader(stack, child.stdout, 16 << 20))
        async with asyncio.timeout(2):
            await graph.initial()
        endpoints = {role: _pin(graph, remote, role, pids.get(role)) for role in roles}
        previous = None
        while True:
            mask = _mask(graph, endpoints)
            if mask != previous:
                await publish(mask)
                previous = mask
            await graph.update()


async def serve(reader, done, workspace, roles, pids, publish):
    # One registry subscription and two cancellation signals for the whole
    # generation. Neither a quiet graph nor a quiet peer needs polling.
    await _race(reader.read(1), done.wait(), _monitor(workspace, roles, pids, publish))
