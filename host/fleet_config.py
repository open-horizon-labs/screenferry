"""Private fleet profiles. Discovery is not authority to join a workspace."""
import argparse
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tomllib
import uuid

import ipad_wifi
import receiver
from fleet_roles import AGENT, INPUT, MEDIA, valid_agent_roles

DEVICE = re.compile('[0-9a-f]{16}')
ROLES = INPUT | MEDIA | AGENT | {'display'}
TARGETS = ('linux', 'windows', 'macos')
NETWORKS = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10')))


@dataclass(frozen=True)
class Grant:
    device: str
    target: str
    roles: frozenset[str]
    token: str = field(repr=False)


class Config:
    def __init__(self, settings, directory):
        self.settings = settings
        self.workspace = settings['workspace']
        if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', self.workspace):
            raise ValueError('Expected a stable workspace identifier')
        self.address = settings['address']
        admission = settings.get('admission', 'profile')
        if admission not in ('profile', 'tailnet'):
            raise ValueError('Expected admission = "profile" or "tailnet"')
        self.tailnet = admission == 'tailnet'
        if self.tailnet:
            from fleet_tailnet import address
            address(self.address)
            if 'cert_file' in settings or 'key_file' in settings:
                if not all(isinstance(settings.get(k), str) and Path(settings[k]).is_absolute()
                           for k in ('cert_file', 'key_file')):
                    raise ValueError('Specify absolute cert_file and key_file paths together')
        elif not any(ipaddress.IPv4Address(self.address) in net for net in NETWORKS):
            raise ValueError('Bind to a private IPv4 or tailnet address, not a public interface')
        agents = settings.get('accessibility', {})
        if not isinstance(agents, dict) or not agents.keys() <= set(TARGETS):
            raise ValueError('Expected [accessibility] with Linux, Windows or macOS targets')
        self.agents = {}
        for target, route in agents.items():
            if target == 'linux':
                from fleet_workspace import HeadlessSession
                if route is not True or not isinstance(settings.get('linux'), dict):
                    raise ValueError('Linux accessibility requires linux=true and a pinned [linux] session')
                try:
                    HeadlessSession(self.workspace, 'seatless', **settings['linux'])
                except (TypeError, RuntimeError) as exc:
                    raise ValueError('Expected a pinned seatless [linux] session') from exc
            else:
                receiver.ssh(route)
            self.agents[target] = route
        self.remote = {}
        self.windows_mirrors = {}
        self.windows_audio = None
        # A camera on a mixed listener belongs to Linux, not the guest.
        dedicated = self.tailnet and 'windows' in settings and not {'linux', 'macos', 'android'} & settings.keys()
        self.windows_camera = dedicated and 'camera' in settings
        if 'windows' in settings:
            target = settings['windows']
            if (not isinstance(target, dict)
                    or not {'host', 'domain'} <= target.keys() <= {
                        'host', 'domain', 'head', 'heads', 'audio_uuid', 'local_primary_mirror'}
                    or {'head', 'heads'} <= target.keys()):
                raise ValueError('Expected [windows] host, domain and at most one of head or heads.')
            if 'audio_uuid' in target:
                guest = target['audio_uuid']
                if not dedicated or not isinstance(guest, str) or str(uuid.UUID(guest)) != guest:
                    raise ValueError('Guest audio requires a dedicated Windows tailnet workspace and canonical audio_uuid')
                self.windows_audio = guest
            if 'heads' in target:
                heads = target['heads']
                if not isinstance(heads, list) or len(heads) != 2 or heads[0] == heads[1]:
                    raise ValueError('Expected [windows] heads = [0, 1] or [1, 0].')
            else:
                heads = (target.get('head', 0),)
            # vm_command validates each head as a strict integer. Preserve host order.
            self.remote['windows'] = {
                head: receiver.vm_command(target['host'], target['domain'], head) for head in heads
            }
            mirrors = target.get('local_primary_mirror', [])
            if not isinstance(mirrors, list) or not all(isinstance(key, str) and DEVICE.fullmatch(key)
                                                        for key in mirrors):
                raise ValueError('local_primary_mirror must list Screen IDs')
            # Route only the selected observers, never every client of an
            # auxiliary workspace. No new credentials or remote SSH authority.
            command = [str(Path(__file__).with_name('serve-vm')), target['domain'], 'mirror-0']
            self.windows_mirrors = dict.fromkeys(mirrors, command)
        if 'macos' in settings:
            target = settings['macos']
            if not isinstance(target, dict) or target.keys() != {'host', 'display'}:
                raise ValueError('Expected [macos] host and display.')
            self.remote['macos'] = {None: receiver.commands(target['host'], target['display'], False)[0]}
        applications = settings.get('applications', {})
        if (not isinstance(applications, dict) or not applications.keys() <= self.remote.keys()
                or (applications and not self.tailnet)):
            raise ValueError('Expected [applications] guest aliases for configured Windows or macOS tailnet targets')
        self.applications = {}
        for target, alias in applications.items():
            receiver.ssh(alias)
            if 'windows' in settings:
                hypervisor = settings['windows']['host']
                if alias.split('@')[-1].lower().rstrip('.') == hypervisor.split('@')[-1].lower().rstrip('.'):
                    raise ValueError('Use the signed-in guest SSH alias, not the Windows VM host')
            self.applications[target] = alias
        if self.tailnet:
            # The signed-in guest, never the QEMU host, owns the UI tree.
            if 'linux' in settings:
                self.agents.setdefault('linux', True)
            if 'macos' in settings:
                self.agents.setdefault('macos', settings['macos']['host'])
            if 'windows' in self.applications:
                self.agents.setdefault('windows', self.applications['windows'])
            if 'windows' in self.agents and 'windows' in settings:
                guest = self.agents['windows'].split('@')[-1].lower().rstrip('.')
                if guest == settings['windows']['host'].split('@')[-1].lower().rstrip('.'):
                    raise ValueError('Use the signed-in guest SSH alias, not the Windows VM host')
        self.directory = directory / self.workspace
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError('Expected a private fleet state directory')
        if not self.tailnet:
            with self.lock('identity'):
                self.pin = ipad_wifi.prepare(self.directory)
        self.targets = ('windows',) if self.windows_audio or self.windows_camera else ('linux', *self.remote)

    @contextmanager
    def lock(self, name):
        with (self.directory / (name + '.lock')).open('a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _allowed(self, target, roles):
        if roles & AGENT:
            return valid_agent_roles(roles) and target in self.agents
        if self.agents and target == 'linux' and 'display' in roles and 'linux' not in self.settings:
            return False
        return target in self.targets and roles and roles <= ROLES

    def enroll(self, destination, target, roles):
        if self.tailnet:
            raise ValueError('Tailnet listeners do not enroll devices')
        roles = frozenset(roles)
        if not self._allowed(target, roles):
            raise ValueError('Unsupported target or role selection')
        key = secrets.token_hex(8)
        profile = dict(host=self.settings.get('name', self.workspace), address=self.address,
                       key=key, pin=self.pin, token=secrets.token_hex(32), workspace=self.workspace,
                       roles=sorted(roles), target=target)
        # Export first: a failed export must not leave a grant on the host.
        data = json.dumps(profile).encode()
        for path in (destination, self.directory / key):
            with open(path, 'xb', opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                f.write(data)
        return key

    def grant(self, key):
        if self.tailnet or not DEVICE.fullmatch(key):
            return None
        try:
            with open(self.directory / key, 'rb', opener=lambda p, flags: os.open(
                    p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    return None
                entry = json.load(source)
            roles = frozenset(entry['roles'])
            if (entry['workspace'] == self.workspace and entry['pin'] == self.pin
                    and entry['key'] == key and self._allowed(entry['target'], roles)
                    and re.fullmatch('[a-f0-9]{64}', entry['token'])):
                return Grant(key, entry['target'], roles, entry['token'])
        except (OSError, KeyError, ValueError, TypeError, RecursionError):
            return None  # Removed, malformed or being written: no authority.

    def grants(self):
        if self.tailnet:
            return {}
        return {grant.device: grant for path in self.directory.iterdir()
                if (grant := self.grant(path.name)) is not None}


def main():
    parser = argparse.ArgumentParser(description='Screenferry private workspace')
    parser.add_argument('--config', type=Path, required=True, help='Host-only TOML configuration')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('serve')
    enroll = commands.add_parser('enroll')
    enroll.add_argument('--target', choices=TARGETS, default='linux')
    enroll.add_argument('--out', type=Path, required=True, help='Private one-device JSON file')
    enroll.add_argument('roles', nargs='+', choices=sorted(ROLES))
    commands.add_parser('list')
    commands.add_parser('revoke').add_argument('device')
    args = parser.parse_args()
    try:
        root = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
        config = Config(tomllib.loads(args.config.read_text()), root / 'screenferry/fleet')
        if config.tailnet and args.command != 'serve':
            parser.error('Manage tailnet membership and ACLs with Tailscale, not profiles')
        if args.command == 'serve':
            from fleet_service import serve
            with config.lock('service'):
                asyncio.run(serve(config))
        elif args.command == 'enroll':
            print(config.enroll(args.out, args.target, args.roles))
        elif args.command == 'revoke':
            if not DEVICE.fullmatch(args.device):
                parser.error('Invalid device ID')
            (config.directory / args.device).unlink()
        else:
            for device, grant in config.grants().items():
                print(device, grant.target, *sorted(grant.roles))
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        sys.exit(f'Screenferry: {exc}')
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
