"""Read-only Linux USB/IP preflight and single-owner, in-memory lease planner.

The host supplies authenticated approvals and complete inventory snapshots, not
client claims. Serialize calls on the host event loop. Plans are not commands:
the executor must revalidate ownership and attachment before each operation.
"""

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import sys


@dataclass(frozen=True)
class Capabilities:
    platform: str
    export: bool
    attach: bool


def detect(*, platform=sys.platform, sysfs=Path('/sys'), which=shutil.which):
    """Run locally at each endpoint. Presence only, not privilege or connectivity."""
    if platform != 'linux' or not which('usbip'):
        return Capabilities(platform, False, False)
    driver = sysfs / 'bus/usb/drivers/usbip-host'
    export = bool(which('usbipd')) and all(
        (driver / name).is_file() for name in ('match_busid', 'bind', 'unbind'))
    attach = any(all((controller / name).is_file()
                     for name in ('status', 'attach', 'detach'))
                 for controller in (sysfs / 'devices/platform').glob('vhci_hcd.*'))
    return Capabilities(platform, export, attach)


@dataclass(frozen=True)
class Peripheral:
    # device_id is fleet identity; attachment_id changes on every re-enumeration.
    device_id: str
    attachment_id: str
    busid: str
    vid: int
    pid: int
    serial: str
    device_class: int
    configurations: int
    # All interface descriptors, including alternate settings (class/subclass/protocol).
    interfaces: tuple[tuple[int, int, int], ...]


@dataclass(frozen=True)
class Lease:
    workspace_id: str
    device_id: str
    generation: int
    role: str
    peripheral: Peripheral
    connection_id: str


@dataclass(frozen=True)
class Connection:
    # Host policy must bind this unique connection to both authenticated peers,
    # the exact user selection and an isolated USB/IP service, not merely an IP.
    approved_selection: Lease | None
    private: bool
    lan_listener: bool
    exporter: Capabilities
    importer: Capabilities


@dataclass(frozen=True)
class Plan:
    lease: Lease
    operations: tuple[str, ...]


def _identifier(value):
    return isinstance(value, str) and value.isprintable() and value.strip() not in ('', '*')


def _eligible(p):
    # Positive list: USB printer, unidirectional or bidirectional. Neither
    # vendor-specific interfaces nor unknown composite functions are safe by default.
    return (_identifier(p.attachment_id) and _identifier(p.serial)
            and isinstance(p.busid, str)
            and re.fullmatch(r'[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*){0,6}', p.busid)
            and type(p.vid) is int and 0 < p.vid < 65536
            and type(p.pid) is int and 0 <= p.pid < 65536
            and p.device_class in (0, 7) and p.configurations == 1
            and p.interfaces in (((7, 1, 1),), ((7, 1, 2),)))


def _conflicts(p, item):
    return (item.device_id == p.device_id or item.busid == p.busid
            or item.attachment_id == p.attachment_id
            or (item.vid, item.pid, item.serial) == (p.vid, p.pid, p.serial))


def _present(p, inventory):
    found = False
    for item in inventory:
        if _conflicts(p, item):
            if found or item != p:
                return False
            found = True
    return found


def _approved(lease, connection):
    return (connection is not None and connection.approved_selection == lease
            and connection.private is True and connection.lan_listener is False
            and connection.exporter.platform == connection.importer.platform == 'linux'
            and connection.exporter.export is True and connection.importer.attach is True)


class UsbPlanner:
    """One per exporter. Generations increase per device across workspaces.

    Drain each teardown before acting on a new plan. Never resolve a detach by
    busid alone: use the import handle recorded for this exact lease.
    """

    def __init__(self):
        self._active = {}
        self._last = {}

    def select(self, lease: Lease, connection: Connection, inventory) -> Plan:
        p = lease.peripheral
        if (lease.role != 'usb' or not all(map(_identifier, (
                lease.workspace_id, lease.device_id, lease.connection_id)))
                or lease.device_id != p.device_id or type(lease.generation) is not int
                or lease.generation <= self._last.get(lease.device_id, -1)
                or not _approved(lease, connection)):
            raise PermissionError('fresh explicit USB approval on a private Linux link required')
        if not _eligible(p) or not _present(p, inventory):
            raise PermissionError('unsupported, absent or ambiguous USB peripheral')
        if any(_conflicts(p, other.peripheral) for other in self._active.values()):
            raise PermissionError('USB peripheral already leased')
        self._active[lease.device_id] = lease
        self._last[lease.device_id] = lease.generation
        return Plan(lease, ('bind-selected', 'expose-private-only', 'attach-selected'))

    def revoke(self, lease: Lease, inventory) -> Plan | None:
        if type(lease.generation) is not int or self._active.get(lease.device_id) != lease:
            return None
        del self._active[lease.device_id]
        steps = ('withdraw-private-access', 'detach-owned-import')
        if _present(lease.peripheral, inventory):
            steps += ('unbind-owned-export',)
        return Plan(lease, steps)

    def reconcile(self, inventory, connections: dict[str, Connection]) -> list[Plan]:
        """On hotplug or policy/link change, only withdraw; never auto-attach."""
        inventory = tuple(inventory)
        plans = []
        for lease in tuple(self._active.values()):
            if (not _approved(lease, connections.get(lease.connection_id))
                    or not _present(lease.peripheral, inventory)):
                plans.append(self.revoke(lease, inventory))
        return plans
