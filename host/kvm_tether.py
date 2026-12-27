"""KVMferry display hints. Only local Tailscale records can name an SSH target."""

from concurrent.futures import ThreadPoolExecutor
import os
import re
import signal
import subprocess
import time

import fleet_tailnet
import fleet_tether


_PREFIX = 'kvmferry:'
_STOCK = re.compile(r'(?:kvm-[0-9a-f]{4}|nanokvm-[a-z0-9-]+)', re.ASCII | re.IGNORECASE)
_VERSION = '/usr/local/bin/kvmferry --version'
# Missing or ambiguous gadget state is view-only. Never open a vendor session.
_WITH_USB = _VERSION + (' && if [ "$(cat /sys/class/udc/*/state 2>/dev/null)" = configured ]; '
                        'then echo configured; else echo unavailable; fi')
_POLL = 10
_RECHECK = 300
_RETRY = 60


def _hints():
    snapshot = fleet_tether.discover(include_local=True)
    if snapshot is None:
        return set()
    return {item['device_id'][len(_PREFIX):].lower()
            for offer in snapshot['offers'] for item in offer['endpoints']
            if item['device_id'].startswith(_PREFIX) and 'display' in item['roles']}


def _peers(hints=()):
    """Online, SSH-enabled NanoKVMs in our own MagicDNS zone, keyed by FQDN."""
    try:
        status = fleet_tailnet._localapi('status')
    except PermissionError:
        return None
    if not isinstance(status, dict) or status.get('BackendState') != 'Running':
        return None
    suffix, peers = status.get('MagicDNSSuffix'), status.get('Peer')
    if not isinstance(suffix, str) or not suffix or not isinstance(peers, dict):
        return None
    suffix = suffix.lower().removesuffix('.')
    result = {}
    for key, node in peers.items():
        if not isinstance(node, dict) or node.get('Online') is not True or node.get('Expired'):
            continue
        dns, keys = node.get('DNSName'), node.get('sshHostKeys')
        if (node.get('OS') not in ('linux', 'Linux') or not isinstance(keys, list) or not keys
                or not isinstance(dns, str) or not dns.isascii()):
            continue
        try:
            name = fleet_tailnet.hostname(dns.lower().removesuffix('.'))
        except ValueError:
            continue
        label, _, zone = name.partition('.')
        if zone != suffix or len(_PREFIX) + len(name) > 128:
            continue
        # A renamed MagicDNS entry needs both a hint and independent evidence
        # of a stock device name. A publisher cannot nominate an arbitrary PC.
        if not _STOCK.fullmatch(label):
            original = node.get('HostName')
            if name not in hints or not isinstance(original, str) or not _STOCK.fullmatch(original):
                continue
        result[name] = key, node.get('ID'), keys
    return result


def _check(name, usb):
    command = ['tailscale', 'ssh', 'root@' + name, _WITH_USB if usb else _VERSION]
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True,
                              env=dict(os.environ, SSH_ASKPASS_REQUIRE='never')) as child:
            # The entire reply fits in a pipe. Don't buffer unlimited SSH output
            # or wait on an inherited descriptor after the client exits.
            try:
                if child.wait(timeout=4) != 0:
                    return None
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                return None
            os.set_blocking(child.stdout.fileno(), False)
            reply = child.stdout.read(128)
    except OSError:
        return None
    if not reply or len(reply) == 128:
        return None
    version, newline, state = reply.partition(b'\n')
    if not newline or not re.fullmatch(rb'kvmferry [0-9]+\.[0-9]+\.[0-9]+', version):
        return None
    if not usb:
        return True if not state else None
    if state in (b'configured\n', b'unavailable\n'):
        return state == b'configured\n'
    return None


def usb_ready(name):
    """Check an explicitly requested KVM without opening its video or HID session."""
    ready = _check(name, usb=True)
    if ready is None:
        raise RuntimeError('Cannot check KVMferry USB status. Check Tailscale SSH or use --view-only.')
    return ready


def _checks(names, *, usb, quitting=None):
    if not names:
        return {}

    def check(name):
        if quitting is None or not quitting.is_set():
            return _check(name, usb)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(names, pool.map(check, names)))


def offers():
    """Blocking picker scan: sorted (FQDN, USB configured) or None without Tailscale."""
    peers = _peers(_hints())
    if peers is None:
        return None
    checked = _checks(peers, usb=True)
    return sorted((name, usb) for name, usb in checked.items() if usb is not None)


def observe(quitting):
    """Renew display presence independently of installation checks and USB state."""
    cache = {}
    published = {}
    publisher = fleet_tether.announce(endpoints={})
    try:
        while not quitting.is_set():
            peers = _peers() or {}
            now = time.clock_gettime(time.CLOCK_BOOTTIME)
            cache = {name: entry for name, entry in cache.items()
                     if peers.get(name) == entry[0] and now < entry[1]}
            pending = peers.keys() - cache.keys()
            for name, installed in _checks(pending, usb=False, quitting=quitting).items():
                cache[name] = peers[name], now + (_RECHECK if installed else _RETRY), installed
            endpoints = {_PREFIX + name: ['display'] for name, (_, _, ok) in cache.items() if ok}
            if endpoints != published and not quitting.is_set():
                publisher.update(endpoints)
                published = endpoints
            quitting.wait(_POLL)
    finally:
        publisher.close()
