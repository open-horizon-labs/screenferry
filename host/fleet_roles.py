"""In-process role authority. Keep one WorkspaceRoles per Linux host workspace.

Only trusted host code calls connect/select/revoke. Bind the returned Session to
its authenticated transport; never reconstruct it from peer data. Retain the
Lease with queued work and check permits at dispatch, once per role/payload.
No route means mute/drop, never use the system default.
"""

from dataclasses import dataclass
from threading import Lock


INPUT = frozenset({'keyboard', 'mouse', 'trackpad'})
MEDIA = frozenset({'mic', 'speaker', 'camera'})
AGENT = frozenset({'accessibility', 'screenshot'})
ROLES = INPUT | MEDIA | AGENT | {'display', 'spatial', 'usb'}


def valid_spatial_roles(roles):
    return {'display', 'spatial'} <= roles <= {'display', 'spatial', 'trackpad'}


def valid_agent_roles(roles):
    return 'accessibility' in roles and roles <= AGENT


def _identifier(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError('Expected a non-empty canonical identifier')
    return value


def _roles(values):
    if isinstance(values, str):
        raise ValueError('Supply a collection of roles')
    roles = frozenset(values)
    if not roles <= ROLES:
        raise ValueError('Unknown role')
    return roles


@dataclass(frozen=True, eq=False)
class Session:
    workspace_id: str
    device_id: str
    session_id: str
    generation: int
    channel: str = 'default'


@dataclass(frozen=True, eq=False)
class Lease:
    session: Session
    role: str
    output: str | None = None


class WorkspaceRoles:
    def __init__(self, workspace_id):
        self._workspace_id = _identifier(workspace_id)
        self._generation = 0
        self._lock = Lock()
        self._sessions = {}
        self._grants = {}
        self._routes = {}
        self._fences = {}

    def connect(self, device_id, session_id, *, allowed_roles=(), channel='default'):
        """Register a fresh authentication, not a peer-supplied reconnect event.

        Reconnect fences only the same channel. A device's display, independent
        pointers and media can each disconnect while the others stay live.
        """
        _identifier(device_id)
        _identifier(session_id)
        grants = _roles(allowed_roles)
        if grants & AGENT and not valid_agent_roles(grants):
            raise ValueError('Accessibility requires a dedicated grant')
        if 'spatial' in grants and not valid_spatial_roles(grants):
            raise ValueError('Spatial control requires a dedicated display grant')
        key = device_id, _identifier(channel)
        with self._lock:
            previous = self._sessions.get(key)
            if previous is not None:
                self._disconnect(previous)
            self._generation += 1
            session = Session(self._workspace_id, device_id, session_id, self._generation, channel)
            self._sessions[key] = session
            self._grants[session] = grants
            return session

    def select(self, session, *roles, output=None, fence=None):
        """Atomically select granted roles; return leases keyed by role.

        The canonical extended output name is the display slot. Each device
        gets at most one slot. Occupied slots cannot be stolen. Input streams
        coexist; each media role has one selected owner, never a fallback.
        """
        requested = _roles(roles)
        if requested & AGENT and not valid_agent_roles(requested):
            raise ValueError('Select screenshot only with accessibility')
        if 'spatial' in requested and not valid_spatial_roles(requested):
            raise ValueError('Select spatial control only with its display')
        if not requested or len(requested) != len(roles) or ('display' in requested) != (output is not None):
            raise ValueError('Select roles and specify an output only for display')
        if output is not None:
            _identifier(output)
        with self._lock:
            if session not in self._grants or not requested <= self._grants[session]:
                raise PermissionError('Inactive session or role not granted')
            if output is not None:
                owner = self._routes.get(('display', output))
                if owner is not None and owner.session is not session:
                    raise ValueError('Display output already selected')
                self._release(session, {'display', 'spatial'})
            if 'accessibility' in requested:
                self._release(session, AGENT)
            selected = {}
            for role in roles:
                slot = session.device_id if role in INPUT or role in AGENT else None
                if role in ('display', 'spatial'):
                    slot = output
                if (role, slot) in self._routes:
                    self._remove((role, slot))
                lease = Lease(session, role, slot)
                self._routes[role, slot] = selected[role] = lease
                if fence is not None:
                    # A shared transport can lose any one of its grants. Its
                    # idempotent close fences queued child-process work too.
                    self._fences[lease] = fence
            return selected

    def snapshot(self):
        """Consistent copy keyed by (role, output or None); absent means off."""
        with self._lock:
            return self._routes.copy()

    def selected(self, role, slot):
        """Get one current lease, without copying unrelated device selections."""
        with self._lock:
            return self._routes.get((role, slot))

    def permits(self, session, role, lease):
        """Both handles must be originals, not just equal IDs or generations."""
        with self._lock:
            return (isinstance(lease, Lease) and lease.session is session
                    and lease.role == role and self._routes.get((role, lease.output)) is lease)

    def _remove(self, key):
        lease = self._routes.pop(key)
        fence = self._fences.pop(lease, None)
        if fence is not None:
            fence()

    def _release(self, session, roles):
        for key, lease in tuple(self._routes.items()):
            if lease.session is session and lease.role in roles:
                self._remove(key)

    def deselect(self, session, lease):
        """Drop only this selection, retaining its grant for a later choice."""
        with self._lock:
            if not isinstance(lease, Lease) or lease.session is not session:
                return False
            key = lease.role, lease.output
            if self._routes.get(key) is not lease:
                return False
            self._remove(key)
            if lease.role == 'display':
                self._release(session, {'spatial'})
            if lease.role == 'accessibility':
                self._release(session, {'screenshot'})
            return True

    def revoke(self, session, *roles):
        """Withdraw grants and routes together. No roles means revoke all."""
        revoked = _roles(roles) if roles else ROLES
        if 'accessibility' in revoked:
            revoked |= AGENT
        if 'display' in revoked:
            revoked |= {'spatial'}
        with self._lock:
            if session not in self._grants:
                return False
            self._grants[session] -= revoked
            self._release(session, revoked)
            return True

    def _disconnect(self, session):
        self._release(session, ROLES)
        del self._grants[session]
        del self._sessions[session.device_id, session.channel]

    def disconnect(self, session):
        """Ignore late teardown from an older connection, including after loss."""
        with self._lock:
            if session not in self._grants:
                return False
            self._disconnect(session)
            return True
