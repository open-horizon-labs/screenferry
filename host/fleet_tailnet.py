"""Linux kernel Tailscale connections only. Use the daemon on this host, never a proxy."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess

from devices import digest


# Optional TLS advertisement, not a new admission path. An older fleet host
# ignores ALPN, so viewers never have to risk a v7 greeting on a DCS6 lease.
DISPLAY_ALPN = 'screenferry-dcs7'
LOW_DISPLAY_ALPN = 'screenferry-dcs7-low1'
# The newest greeting also understands the older bandwidth and codec offers.
TEXT_DISPLAY_ALPN = 'screenferry-dcs7-text1'
_INTERFACE = b'tailscale0'
_SOCKET = '/var/run/tailscale/tailscaled.sock'
_NETWORK = ipaddress.IPv4Network('100.64.0.0/10')
_RECHECK = 2
_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'


class PreviewDenied(PermissionError):
    """The listener explicitly declined this lookup, including unsupported requests."""


class NoReply(ConnectionError):
    """The listener closed a lookup without returning a single byte."""


def hostname(name):
    if not isinstance(name, str) or not re.fullmatch(rf'{_LABEL}\.{_LABEL}\.ts\.net', name):
        raise ValueError('Expected the full Tailscale HTTPS hostname (machine.tailnet.ts.net)')
    return name


def address(ip):
    if not isinstance(ip, str) or ipaddress.IPv4Address(ip) not in _NETWORK:
        raise ValueError('Expected an exact Tailscale IPv4 address')
    return ip


def _localapi(path):
    api = http.client.HTTPConnection('local-tailscaled.sock', timeout=2)
    try:
        api.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        api.sock.settimeout(api.timeout)
        api.sock.connect(_SOCKET)
        api.request('GET', '/localapi/v0/' + path)
        with api.getresponse() as response:
            if response.status != 200:
                raise PermissionError('Local tailscaled lookup denied')
            data = response.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError('Oversized tailscaled response')
            return json.loads(data)
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
        raise PermissionError('Cannot verify identity with local tailscaled') from exc
    finally:
        api.close()


def local_identity(ip):
    status = _localapi('status?peers=false')
    try:
        local = status['Self']
        stable = local['ID']
        ips = status['TailscaleIPs']
        if (status['BackendState'] != 'Running' or not isinstance(ips, list) or address(ip) not in ips
                or not isinstance(stable, str) or not stable or local.get('Expired')):
            raise PermissionError('Not the current Tailscale listener address')
        return stable, hostname(local['DNSName'].removesuffix('.'))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PermissionError('No usable Tailscale host identity') from exc


def display_names():
    """Optional local MagicDNS labels. Never use a label to authorize or route."""
    try:
        status = _localapi('status')
    except PermissionError:
        return {}
    peers = status.get('Peer') if isinstance(status, dict) else None
    if not isinstance(peers, dict):
        return {}
    names = {}
    for node in peers.values():
        if not isinstance(node, dict):
            continue
        stable, dns = node.get('ID'), node.get('DNSName')
        if isinstance(stable, str) and isinstance(dns, str):
            label = dns.partition('.')[0]
            if re.fullmatch(_LABEL, label):
                names[digest('tailscale:' + stable)] = label
    return names


def _peer(local_ip, identity, peer_ip, port):
    if local_identity(local_ip) != identity:
        raise PermissionError('Tailscale host changed; restart the listener')
    local_id, _ = identity
    node_info = _localapi(f'whois?addr={address(peer_ip)}:{port}')
    try:
        node = node_info['Node']
        stable = node['StableID']
        ips = node['Addresses']
        # WhoIs can return the owner of a subnet route. Only a node's own
        # single-host address on this transport can identify the caller.
        if (not isinstance(ips, list) or peer_ip + '/32' not in ips
                or not isinstance(stable, str) or not re.fullmatch('[A-Za-z0-9_-]{1,128}', stable)
                or stable == local_id or node.get('Expired') or node.get('UnsignedPeerAPIOnly')):
            raise PermissionError('Not a direct Tailscale peer')
        if node.get('KeyExpiry'):
            expires = datetime.fromisoformat(node['KeyExpiry'])
            if expires.year != 1 and expires <= datetime.now(timezone.utc):
                raise PermissionError('Tailscale peer expired')
        return digest('tailscale:' + stable)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PermissionError('Invalid Tailscale peer identity') from exc


def _socket():
    # An address bind alone also accepts packets arriving on other NICs.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, _INTERFACE + b'\0')
        # asyncio skips TCP_NODELAY for our pre-bound protocol-0 listener.
        # A keystroke or 20 ms voice packet must not wait for a prior ACK.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 3)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 20000)
        return sock
    except BaseException:
        sock.close()
        raise


def listener(ip, port):
    sock = _socket()
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((address(ip), port))
        return sock
    except BaseException:
        sock.close()
        raise


@contextmanager
def connect(host, port):
    """Verify the selected fleet host before sending any request or payload."""
    name = hostname(host)
    context = ssl.create_default_context()
    if ssl.HAS_ALPN:
        context.set_alpn_protocols([TEXT_DISPLAY_ALPN, LOW_DISPLAY_ALPN, DISPLAY_ALPN])
    with _socket() as sock:
        sock.settimeout(8)
        sock.connect((address(socket.gethostbyname(name)), port))
        with context.wrap_socket(sock, server_hostname=name) as peer:
            yield peer


async def identify(writer, local_ip, identity):
    sock = writer.get_extra_info('socket')
    if (not sock or sock.getsockname()[0] != local_ip or
            sock.getsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, 16).rstrip(b'\0') != _INTERFACE):
        raise PermissionError('Expected a direct Tailscale connection')
    ip, port = sock.getpeername()
    return await asyncio.to_thread(_peer, local_ip, identity, ip, port)


async def watch(writer, local_ip, identity, device, owner):
    """Re-check even idle channels. Never transfer one to a reassigned IP."""
    while True:
        await asyncio.sleep(_RECHECK)
        try:
            if device == await identify(writer, local_ip, identity):
                continue
        except (OSError, ValueError):
            pass
        writer.transport.abort()
        owner.cancel()
        return


def certificate(config, identity):
    """Prepare TLS without a pairing leaf or a long-lived key in fleet state."""
    _, name = identity
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    if ssl.HAS_ALPN:
        protocols = [TEXT_DISPLAY_ALPN]
        if os.getenv('SCREENFERRY_ENCODER') or os.getenv('SCREENFERRY_HEVC_VM'):
            protocols.extend((LOW_DISPLAY_ALPN, DISPLAY_ALPN))
        ctx.set_alpn_protocols(protocols)
    if 'cert_file' in config.settings:
        ctx.load_cert_chain(config.settings['cert_file'], config.settings['key_file'])
    else:
        # tailscaled supports narrow certificate access via TS_PERMIT_CERT_UID.
        # The combined PEM stays in an anonymous descriptor, never stdout/logs.
        with os.fdopen(os.memfd_create('fleet-tls'), 'wb') as pem:
            try:
                subprocess.run(['tailscale', '--socket=' + _SOCKET, 'cert', '--cert-file=-', '--key-file=-', name],
                               stdout=pem, check=True, timeout=60)
            except subprocess.SubprocessError as exc:
                raise RuntimeError('Cannot get Tailscale HTTPS certificate; check certificate permission') from exc
            ctx.load_cert_chain(f'/proc/self/fd/{pem.fileno()}')
    return ctx
