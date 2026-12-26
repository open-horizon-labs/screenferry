"""Screenferry presence via the local wm³ Tether. Hints only, never grants.

    python3 host/fleet_tether.py list
    python3 host/fleet_tether.py observe machine.tailnet.ts.net desk
    python3 host/fleet_tether.py advertise --endpoint pad display trackpad \
        --endpoint phone mic speaker camera

Use only public workspace/device identifiers. Never send pairing material, session
handles or commands. A discovered address still needs direct verification.
"""

import argparse
import http.client
import ipaddress
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

from fleet_roles import AGENT, ROLES, valid_agent_roles
_TARGETS = {'linux', 'windows', 'macos'}
_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}')
_PEER = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}')
_LABEL = re.compile(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?')
_TTL = 30
_RENEW = _TTL / 3


def _tether():
    ip = os.environ.get('WMMM_BIND')
    if not ip:
        ip = subprocess.check_output(
            [os.environ.get('WMMM_TAILSCALE') or 'tailscale', 'ip', '-4'],
            stderr=subprocess.DEVNULL, timeout=2, text=True).strip()
    if ip != '127.0.0.1' and ipaddress.IPv4Address(ip) not in ipaddress.IPv4Network('100.64.0.0/10'):
        raise ValueError('Expected a local Tailscale IPv4 address')
    port = int(os.environ.get('WMMM_PORT') or '8733')
    if not 1 <= port <= 65535:
        raise ValueError('Invalid Tether port')
    return ip, port


def _request(path, data=None):
    # Bind to the destination IP as well: never send presence to a remote
    # WMMM_TETHER, an HTTP proxy, or a redirect. Only Tether contacts peers.
    try:
        ip, port = _tether()
        conn = http.client.HTTPConnection(ip, port, timeout=4, source_address=(ip, 0))
        try:
            conn.request('POST' if data else 'GET', path, data, {'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                return None
            limit = 16 * 1024 * 1024
            body = response.read(limit + 1)
            if len(body) <= limit:
                result = json.loads(body)
                if isinstance(result, dict):
                    return result
        finally:
            conn.close()
    except (OSError, subprocess.SubprocessError, http.client.HTTPException, ValueError, RecursionError):
        # Local discovery is optional. Do not log response bodies or payloads.
        return None


def _identifier(value, pattern=_ID):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError('Expected a public fleet identifier')
    return value


def _choices(values, allowed):
    if isinstance(values, (str, dict)):
        raise ValueError('Expected a collection of capabilities')
    choices = set()
    for value in values:
        if not isinstance(value, str) or value not in allowed or value in choices:
            raise ValueError('Expected distinct capabilities from: ' + ', '.join(sorted(allowed)))
        choices.add(value)
    if not choices:
        raise ValueError('At least one capability is required')
    return sorted(choices)


def _server(workspace, address, targets, accessibility=()):
    if not isinstance(address, str):
        raise ValueError('Expected host:port')
    host, _, port = address.rpartition(':')
    if not re.fullmatch(r'[1-9][0-9]{0,4}', port) or int(port) > 65535:
        raise ValueError('Expected a port in 1..65535')
    if re.fullmatch(r'\[[0-9a-fA-F:.]+\]', host):
        ipaddress.IPv6Address(host[1:-1])
    elif re.fullmatch(r'[0-9.]+', host):
        ipaddress.IPv4Address(host)
    elif len(host) > 253 or not all(_LABEL.fullmatch(label) for label in host.split('.')):
        raise ValueError('Expected a hostname or IP, without credentials or URL components')
    server = {'workspace': _identifier(workspace), 'address': address,
              'targets': _choices(targets, _TARGETS)}
    if accessibility:
        server['accessibility'] = _choices(accessibility, _TARGETS)
    return server


def _endpoint(device_id, roles):
    roles = _choices(roles, ROLES)
    if AGENT.intersection(roles) and not valid_agent_roles(set(roles)):
        raise ValueError('Accessibility requires a dedicated endpoint')
    return {'device_id': _identifier(device_id), 'roles': roles}


def _offer(row):
    peer = _identifier(row['peer'], _PEER)
    ttl = row['ttl']
    if type(ttl) is not int or not 0 < ttl <= _TTL:
        raise ValueError('Expired offer')
    if not isinstance(row['endpoints'], list):
        raise ValueError('Invalid endpoint list')
    # A publisher identifies one renewal loop, not a host or a peripheral.
    # Preserve separate offers; never merge roles from different sessions.
    endpoints = []
    offer = {'peer': peer, 'ttl': ttl, 'endpoints': endpoints}
    if 'server' in row:
        s = row['server']
        if 'accessibility' in s and (not isinstance(s['accessibility'], list) or not s['accessibility']):
            raise ValueError('Invalid accessibility targets')
        server = _server(s['workspace'], s['address'], s['targets'], s.get('accessibility'))
        offer['server'] = dict(server, id=f"{peer}/host/{server['workspace']}")
    seen = set()
    for item in row['endpoints']:
        endpoint = _endpoint(item['device_id'], item['roles'])
        device = endpoint['device_id']
        if device in seen:
            raise ValueError('Duplicate endpoint')
        seen.add(device)
        endpoints.append(dict(endpoint, id=f'{peer}/device/{device}'))
    if endpoints or 'server' in offer:
        return offer


def _snapshot(*, include_local):
    """Validated offers with TTL relative to the start of the request."""
    result = _request('/fleet')
    if not result or not isinstance(result.get('offers'), list):
        return None
    try:
        local = _identifier(result.get('peer'), _PEER)
    except ValueError:
        return None
    offers = []
    for row in result['offers']:
        try:
            offer = _offer(row)
        except (KeyError, TypeError, ValueError):
            continue
        if offer and (include_local or offer['peer'] != local):
            offers.append(offer)
    return {'peer': local, 'offers': offers}


def discover(*, include_local=False):
    """Return whole remaining seconds, or None if Tether is unavailable."""
    start = time.clock_gettime(time.CLOCK_BOOTTIME)
    snapshot = _snapshot(include_local=include_local)
    if snapshot is None:
        return None
    elapsed = math.ceil(time.clock_gettime(time.CLOCK_BOOTTIME) - start)
    offers = snapshot['offers']
    for offer in offers:
        offer['ttl'] -= elapsed
    snapshot['offers'] = [offer for offer in offers if offer['ttl'] > 0]
    return snapshot


def fleet_offers(target='linux'):
    """Return (host, workspace, boot-time deadline) hints, or None on discovery failure."""
    from fleet_client import Tailnet

    # Count suspend and request latency against the validated remaining TTL.
    start = time.clock_gettime(time.CLOCK_BOOTTIME)
    snapshot = _snapshot(include_local=True)
    if snapshot is None:
        return None
    destinations = {}
    for offer in snapshot['offers']:
        ttl = offer.get('ttl')
        if type(ttl) is not int or not 0 < ttl <= _TTL:
            continue
        server = offer.get('server')
        if server and target in _TARGETS and target in server['targets']:
            host, _, port = server['address'].rpartition(':')
            if port == '47834':
                try:
                    client = Tailnet(host, server['workspace'], target)
                except ValueError:
                    continue
                # Independent publishers can still back the same exact route.
                key = client.host, client.workspace
                destinations[key] = max(destinations.get(key, 0), start + ttl)
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    return sorted((host, workspace, end) for (host, workspace), end in destinations.items() if end > now)


class _Publisher:
    def __init__(self, server, endpoints):
        self._identity = {'publisher': uuid.uuid4().hex}
        self._server = server
        self._changed = threading.Event()
        self._closed = False
        self._data = None
        self.update(endpoints)

    def update(self, endpoints, *, address=None, targets=None):
        """Replace {public_device_id: roles} and optionally refresh the server."""
        server = self._server
        if address is not None or targets is not None:
            if server is None:
                raise ValueError('Endpoint-only publisher has no workspace')
            server = _server(server['workspace'], server['address'] if address is None else address,
                             server['targets'] if targets is None else targets, server.get('accessibility'))
        rows = [_endpoint(device, roles) for device, roles in endpoints.items()]
        payload = dict(self._identity, ttl=_TTL, endpoints=rows)
        if server:
            payload['server'] = server
        data = json.dumps(payload, separators=(',', ':')).encode() if server or rows else None
        if data and len(data) > 1024 * 1024:
            raise ValueError('Tether publication exceeds 1 MiB')
        if data != self._data:
            self._server = server
            self._data = data
            self._changed.set()

    def run(self, *, report=False, observe=None):
        # Serialize all writes, including withdrawal, so a delayed renewal can
        # never overwrite a newer snapshot or remove a replacement publisher.
        withdrawal = json.dumps(self._identity).encode()
        advertised = False
        last = None
        try:
            while True:
                self._changed.clear()
                if self._closed:
                    break
                data = self._data
                if observe:
                    # Check the remote listener, not its display slot: probing
                    # CONTROL would compete with this computer's active viewer.
                    try:
                        observe.identity()
                    except (OSError, ValueError):
                        data = None
                if data is None:
                    if advertised:
                        _request('/fleet/unpublish', withdrawal)
                        advertised = False
                    self._changed.wait(_RENEW if observe else None)
                    continue
                advertised = True  # A timeout doesn't mean Tether didn't accept it.
                reply = _request('/fleet/publish', data)
                if report:
                    ok = bool(reply and reply.get('ok') is True)
                    if ok != last:
                        print('Advertising via Tether' if ok else 'Tether unavailable; retrying',
                              file=sys.stderr, flush=True)
                        last = ok
                self._changed.wait(_RENEW)
        finally:
            if advertised:
                _request('/fleet/unpublish', withdrawal)

    def start(self):
        self._thread = threading.Thread(target=self.run, name='fleet-tether', daemon=True)
        self._thread.start()

    def close(self):
        """Withdraw promptly. A missing or stalled Tether falls back to expiry."""
        self._closed = True
        self._changed.set()
        self._thread.join(timeout=1)


def announce(workspace=None, address=None, targets=('linux',), *, endpoints=None, accessibility=()):
    """Start optional background presence. Omit workspace and address for devices only.

    Use update({device_id: roles, ...}) on attach, role changes and detach;
    call close() at shutdown. No network operations run on the caller's thread.
    """
    server = None if workspace is None and address is None else _server(workspace, address, targets, accessibility)
    publisher = _Publisher(server, endpoints or {})
    publisher.start()
    return publisher


def main(argv=None):
    parser = argparse.ArgumentParser(description='Screenferry presence, not pairing or authorization')
    commands = parser.add_subparsers(dest='command', required=True)
    listing = commands.add_parser('list', help='List current remote hosts and devices as JSON')
    listing.add_argument('--include-local', action='store_true')
    watch = commands.add_parser('observe', help='Offer a named tailnet workspace through this Tether '
                                'only while its listener verifies, without admitting a new swarm member')
    watch.add_argument('host', help='Full machine.tailnet.ts.net name')
    watch.add_argument('workspace')
    watch.add_argument('--target', choices=sorted(_TARGETS), default='linux')
    ads = commands.add_parser('advertise', help='Offer endpoint capabilities until interrupted')
    ads.add_argument('--endpoint', action='append', nargs='+', required=True,
                     metavar='ID_OR_ROLE', help='Public device ID followed by one or more roles: '
                     + ', '.join(sorted(ROLES)) + '. Repeat for each device.')
    args = parser.parse_args(argv)
    if args.command == 'list':
        result = discover(include_local=args.include_local)
        if result is None:
            print('Local Tether fleet discovery unavailable', file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0
    observer = None
    try:
        if args.command == 'observe':
            from fleet_client import Tailnet
            observer = Tailnet(args.host, args.workspace, args.target)
            server = _server(args.workspace, f'{observer.host}:{observer.port}', [args.target])
            publisher = _Publisher(server, {})
        else:
            endpoints = {device: roles for device, *roles in args.endpoint}
            if len(endpoints) != len(args.endpoint):
                parser.error('Specify each endpoint once with all its roles')
            publisher = _Publisher(None, endpoints)
    except ValueError as error:
        parser.error(str(error))
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        publisher.run(report=True, observe=observer)
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
