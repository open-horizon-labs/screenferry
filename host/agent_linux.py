#!/usr/bin/python3
"""One authenticated agent's AT-SPI session. Only protocol replies go to stdout."""

import base64
from collections import Counter, OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import sys

import gi

gi.require_version('Atspi', '2.0')
from gi.repository import Atspi, GLib


class Unavailable(Exception):
    """Safe to report to the caller, unlike native errors with app data."""


def check_session():
    session = os.environ.get('XDG_SESSION_ID', '')
    if (not os.getuid() or not session.isalnum() or not os.environ.get('WAYLAND_DISPLAY')
            or not os.environ.get('DBUS_SESSION_BUS_ADDRESS')):
        raise Unavailable('No graphical user session')
    status = subprocess.check_output(
        ['loginctl', 'show-session', session, '-p', 'Active', '-p', 'LockedHint', '-p', 'User'],
        text=True, timeout=2, stderr=subprocess.DEVNULL)
    if set(status.splitlines()) != {'Active=yes', 'LockedHint=no', f'User={os.getuid()}'}:
        raise Unavailable('Session locked or unavailable')


@dataclass(frozen=True)
class Client:
    pid: int
    name: str
    app: str
    identity: str
    rect: tuple
    focused: bool


def hypr_query(signature, command):
    path = Path(os.environ['XDG_RUNTIME_DIR']) / 'hypr' / signature / '.socket.sock'
    with socket.socket(socket.AF_UNIX) as ipc:
        ipc.settimeout(2)
        ipc.connect(str(path))
        ipc.sendall(command)
        with ipc.makefile('rb') as reply:
            return json.load(reply)


def clients(obstacles):
    # The accessibility bus can span several desktops for the same uid. Never
    # discover another compositor if the provisioner's selected one is missing.
    signature = os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')
    if signature:
        active = hypr_query(signature, b'j/activewindow').get('address') if obstacles is not None else None
        for row in hypr_query(signature, b'j/clients'):
            if row['mapped'] and not row['hidden']:
                rect = (*row['at'], *row['size'])
                identity = row.get('stableId') or row['address']
                if obstacles is not None:
                    obstacles.append((identity, rect))
                if not row['xwayland']:
                    yield Client(row['pid'], row['title'], row['class'], identity, rect,
                                 row['address'] == active)
    elif os.environ.get('SWAYSOCK'):
        tree = json.loads(subprocess.check_output(
            ['swaymsg', '-s', os.environ['SWAYSOCK'], '-rt', 'get_tree'],
            timeout=2, stderr=subprocess.DEVNULL))
        pending = [tree]
        while pending:
            node = pending.pop()
            pending.extend(node['nodes'])
            pending.extend(node['floating_nodes'])
            if node.get('pid'):
                frame, surface = node['rect'], node['window_rect']
                identity = node.get('foreign_toplevel_identifier')
                if obstacles is not None and node.get('visible'):
                    obstacles.append((identity, tuple(frame[k] for k in ('x', 'y', 'width', 'height'))))
                if node.get('app_id') and identity:
                    rect = (frame['x'] + surface['x'], frame['y'] + surface['y'],
                            surface['width'], surface['height'])
                    yield Client(node['pid'], node['name'], node['app_id'], identity, rect,
                                 node['focused'] and node.get('visible', False))
    else:
        raise Unavailable('No selected compositor')


def foreign_toplevels():
    """Read ext-foreign-toplevel-list-v1, without binding any capture globals.

    Hyprland IPC's window addresses aren't the stable identifiers grim needs.
    Use two Wayland round trips: discover the list, then collect complete handles.
    """
    path = Path(os.environ['XDG_RUNTIME_DIR']) / os.environ['WAYLAND_DISPLAY']
    interface = b'ext_foreign_toplevel_list_v1\0'
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(str(path))
        stream = sock.makefile('rb')

        def send(target, opcode, args):
            sock.sendall(struct.pack('=II', target, ((8 + len(args)) << 16) | opcode) + args)

        def roundtrip(callback):
            send(1, 0, struct.pack('=I', callback))  # wl_display.sync
            while True:
                target, word = struct.unpack('=II', stream.read(8))
                size, opcode = word >> 16, word & 65535
                if size < 8 or size % 4 or (target == 1 and opcode == 0):
                    raise Unavailable('Compositor refused to list windows')
                data = stream.read(size - 8)
                if target == callback:
                    return
                yield target, opcode, data

        with stream:
            send(1, 1, struct.pack('=I', 2))  # wl_display.get_registry
            for target, opcode, data in roundtrip(3):
                if target == 2 and opcode == 0 and data[8:8 + len(interface)] == interface:
                    # wl_registry.bind copies the advertised name and interface string.
                    send(2, 0, data[:-4] + struct.pack('=II', 1, 4))
            handles = {}
            for target, opcode, data in roundtrip(5):
                if target == 4 and opcode == 0:
                    handles[struct.unpack('=I', data)[0]] = {}
                elif target in handles:
                    if opcode == 0:  # closed
                        del handles[target]
                    elif opcode == 1:  # done
                        handles[target]['done'] = True
                    elif opcode in (2, 3, 4):  # title, app_id, identifier
                        length, = struct.unpack_from('=I', data)
                        handles[target][opcode] = data[4:3 + length].decode()
                        handles[target]['done'] = False
    return [(h[2], h[3], h[4]) for h in handles.values() if h.get('done') and h.get(4)]


def capture_id(client, mapped):
    # The foreign list has no pid. Require a unique join on *both* sides,
    # including clients that didn't register with the accessibility bus.
    if (client.app and client.name and
            sum(c.name == client.name and c.app == client.app for c in mapped) == 1):
        ids = [i for title, app, i in foreign_toplevels() if (title, app) == (client.name, client.app)]
        if len(ids) == 1 and (os.environ.get('HYPRLAND_INSTANCE_SIGNATURE') or ids[0] == client.identity):
            return ids[0]
    raise Unavailable('Cannot uniquely identify window for capture')


def capture(identifier):
    # No geometry fallback: overlapping windows must never enter the image.
    with os.fdopen(os.memfd_create('window'), 'w+b') as image:
        subprocess.run(['grim', '-T', identifier, '-'], stdout=image, check=True,
                       timeout=4, stderr=subprocess.DEVNULL)
        if image.tell() > 4 * 1024 * 1024:
            raise Unavailable('Window image exceeds 4 MiB')
        image.seek(0)
        data = image.read()
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise Unavailable('Window capture unavailable')
    return data


Role = Atspi.Role
State = Atspi.StateType
WINDOW_ROLES = {Role.FRAME, Role.WINDOW, Role.DIALOG, Role.ALERT}
ROLES = {Role.PUSH_BUTTON: 'button', Role.TOGGLE_BUTTON: 'button', Role.ENTRY: 'textbox',
         Role.TEXT: 'textbox', Role.CHECK_BOX: 'checkbox', Role.RADIO_BUTTON: 'radio',
         Role.COMBO_BOX: 'combobox', Role.PASSWORD_TEXT: 'password'}
STALE = 'Window or element no longer available'


def children(node):
    for i in range(node.get_child_count()):
        child = node.get_child_at_index(i)
        if child is not None:
            yield child


def live_states(node):
    node.clear_cache_single()
    states = node.get_state_set()
    if states.contains(State.DEFUNCT) or states.contains(State.STALE):
        raise Unavailable(STALE)
    return states


def windows(desktop, mapped):
    # Check pid before reading any accessible names on the user-wide bus.
    pids = {c.pid for c in mapped}
    candidates = {}
    for app in children(desktop):
        try:
            pid = app.get_process_id()
            if pid not in pids:
                continue
            app.clear_cache_single()
            for node in children(app):
                if (node.app == app.app and live_states(node).contains(State.VISIBLE)
                        and node.get_parent() == app and node.get_role() in WINDOW_ROLES):
                    candidates.setdefault((pid, node.get_name()), []).append(node)
        except (GLib.Error, Unavailable):
            continue  # An application may exit during enumeration.
    counts = Counter((c.pid, c.name) for c in mapped)
    for c in mapped:
        key = c.pid, c.name
        matches = candidates.get(key, ())
        if c.identity and counts[key] == len(matches) == 1:
            yield matches[0], c


def is_protected(node, role):
    attrs = node.get_attributes()
    return (role == Role.PASSWORD_TEXT or attrs.get('text-input-type') == 'password'
            or attrs.get('protected') == 'true' or attrs.get('password') == 'true')


def describe(node, states, role):
    enabled = states.contains(State.SENSITIVE) and states.contains(State.SHOWING)
    protected = is_protected(node, role)
    value = None
    if not protected and role in (Role.ENTRY, Role.TEXT) and node.get_text_iface():
        value = Atspi.Text.get_text(node, 0, min(512, node.get_character_count()))
        # GTK 4 can expose a masked GtkEntry as plain TEXT, unlike PasswordEntry.
        protected = bool(value and not value.strip('●•*'))
    elif not protected and role in (Role.CHECK_BOX, Role.RADIO_BUTTON, Role.TOGGLE_BUTTON):
        value = 'true' if states.contains(State.CHECKED) else 'false'
    if protected:
        return {'role': 'password', 'name': '', 'enabled': False, 'actions': []}, None

    name = ROLES.get(role) or node.get_role_name().lower().replace(' ', '_')
    row = {'role': name, 'name': (node.get_name() or '')[:512], 'enabled': enabled, 'actions': []}
    if value is not None:
        row['value'] = value[:512]
    press = None
    if enabled and node.get_action_iface():
        for i in range(min(node.get_n_actions(), 32)):
            try:
                action = node.get_action_name(i)
            except GLib.Error:
                # GTK can report action slots that have no action at that index.
                continue
            if action and action.lower() in ('press', 'click', 'activate', 'toggle', 'jump'):
                press = i
                row['actions'].append('press')
                break
    if (enabled and role in (Role.TEXT, Role.ENTRY) and value is not None
            and states.contains(State.EDITABLE) and not states.contains(State.READ_ONLY)
            and node.get_editable_text_iface()):
        row['actions'].append('set_value')
    return row, press


NO_CLICK = 'No safe primary action here; use a receiver screenshot and click instead'


def hit_test(root, x, y, width, height):
    # Wayland has no safe global mouse synthesis scoped to a toplevel. Walk
    # the application's own hit-test path in logical window coordinates.
    coords = Atspi.CoordType.WINDOW
    bounds = root.get_extents(coords)
    if (bounds.x, bounds.y, bounds.width, bounds.height) != (0, 0, width, height):
        raise Unavailable(NO_CLICK)
    node = root
    for _ in range(64):
        child = node.get_accessible_at_point(x, y, coords)
        if child is None or child == node:
            break
        if (child.app != root.app or child.get_parent() != node
                or not child.get_component_iface() or not child.contains(x, y, coords)):
            raise Unavailable(NO_CLICK)
        node = child
    else:
        raise Unavailable(NO_CLICK)
    if node == root:
        raise Unavailable(NO_CLICK)
    return node


class Session:
    def __init__(self):
        self.windows = {}
        self.elements = {}
        self.handles = OrderedDict()
        self.shot = None

    def element_id(self, key, node, role, actions):
        # Repeated polling must not evict a live handle for the same control.
        identity = (key, node, role, tuple(actions))
        if identity in self.handles:
            self.handles.move_to_end(identity)
            return self.handles[identity]
        token = secrets.token_urlsafe(18)
        self.handles[identity] = token
        self.elements[token] = identity
        if len(self.handles) > 4096:
            _, expired = self.handles.popitem(last=False)
            del self.elements[expired]
        return token

    def refresh(self, visual=False):
        check_session()
        self.obstacles = [] if visual else None
        mapped = list(clients(self.obstacles))
        context = GLib.MainContext.default()
        while context.iteration(False):
            pass
        desktop = Atspi.get_desktop(0)
        if desktop is None:
            raise Unavailable('Accessibility unavailable')
        old = {(node, c.pid, c.identity): key for key, (node, c) in self.windows.items()}
        self.windows = {old.get((node, c.pid, c.identity)) or secrets.token_urlsafe(18): (node, c)
                        for node, c in windows(desktop, mapped)}
        return mapped

    def inspect(self, window_id, root, limit):
        rows = []
        pending = [(iter([root]), None)]
        truncated = False
        while pending:
            siblings, parent = pending[-1]
            node = next(siblings, None)
            if node is None:
                pending.pop()
                continue
            if len(rows) >= limit:
                truncated = True
                break
            if node.app != root.app:
                continue  # Never follow an embedded tree into another process.
            states = live_states(node)
            if parent is not None and node.get_parent() != parent:
                continue
            role = node.get_role()
            row, _ = describe(node, states, role)
            if parent is None:
                row['role'] = 'window'
            token = self.element_id(window_id, node, role, row['actions'])
            row.update(element_id=token, window_id=window_id, depth=len(pending) - 1)
            rows.append(row)
            if row['role'] != 'password':
                pending.append((children(node), node))
        return {'elements': rows, 'truncated': truncated}

    def act(self, request, root, node, role):
        op = request['op']
        # A live object can be reparented, hidden, disabled or made protected
        # between inspection and dispatch. Verify both sides of every link.
        child = node
        live_states(child)
        for _ in range(1000):
            if child == root:
                break
            parent = child.get_parent()
            if parent is None or parent.app != root.app:
                raise Unavailable(STALE)
            live_states(parent)
            index = child.get_index_in_parent()
            if (index < 0 or parent.get_child_at_index(index) != child
                    or is_protected(parent, parent.get_role())):
                raise Unavailable(STALE)
            child = parent
        else:
            raise Unavailable(STALE)
        states = live_states(node)
        if node.get_role() != role:
            raise Unavailable(STALE)
        row, press = describe(node, states, role)
        if op == 'click':
            if press is None or node.get_action_name(press).lower() not in ('press', 'click', 'toggle', 'jump'):
                raise Unavailable(NO_CLICK)
        elif op not in row['actions']:
            raise Unavailable('Action no longer supported')
        if op in ('press', 'click'):
            ok = node.do_action(press)
        else:
            ok = node.set_text_contents(request['value'])
        if not ok:
            raise Unavailable('Application declined the action')
        return {'ok': True}

    def click(self, request, shot, mapped, key, root, client):
        if not shot or (request['screenshot_id'], key, client) != shot[:3] or not client.focused:
            raise Unavailable('Stale screenshot or inactive window')
        _, _, _, identifier, width, height, digest = shot
        x, y = request['x'], request['y']
        if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
            raise Unavailable('Invalid screenshot coordinates')
        left, top, w, h = client.rect
        if w <= 0 or h <= 0 or abs(w * height - h * width) > max(width, height):
            raise Unavailable(NO_CLICK)
        x, y = x * w // width, y * h // height
        if capture_id(client, mapped) != identifier or hashlib.sha256(capture(identifier)).digest() != digest:
            raise Unavailable('Window changed; take a new screenshot')
        node = hit_test(root, x, y, w, h)
        role = node.get_role()
        after = self.refresh(visual=True)
        if self.windows.get(key) != (root, client) or capture_id(client, after) != identifier:
            raise Unavailable(STALE)
        for other, (ox, oy, ow, oh) in self.obstacles:
            if other != client.identity and ox <= left + x < ox + ow and oy <= top + y < oy + oh:
                raise Unavailable('Window may be occluded')
        if hit_test(root, x, y, w, h) != node:
            raise Unavailable(STALE)
        return self.act(request, root, node, role)

    def request(self, request):
        op = request['op']
        if op in ('screenshot', 'click', 'press', 'set_value'):
            shot, self.shot = self.shot, None
        mapped = self.refresh(visual=op in ('screenshot', 'click'))
        if op == 'list_windows':
            return {'windows': [{'window_id': key, 'name': c.name[:512], 'app': c.app[:512]}
                                for key, (_, c) in self.windows.items()]}
        if op in ('press', 'set_value'):
            window_id, node, role, actions = self.elements[request['element_id']]
            if op not in actions:
                raise Unavailable('Action not supported')
            return self.act(request, self.windows[window_id][0], node, role)
        key = request['window_id']
        root, client = self.windows[key]
        if op == 'inspect_window' and 1 <= request['limit'] <= 1000:
            return self.inspect(key, root, request['limit'])
        if op == 'click':
            try:
                return self.click(request, shot, mapped, key, root, client)
            except GLib.Error:
                raise Unavailable('Cannot confirm click; inspect a receiver screenshot before retrying') from None
        if op == 'screenshot':
            identifier = capture_id(client, mapped)
            png = capture(identifier)
            after = self.refresh(visual=True)
            if self.windows.get(key) != (root, client) or capture_id(client, after) != identifier:
                raise Unavailable(STALE)
            token = secrets.token_urlsafe(18)
            width, height = struct.unpack_from('>II', png, 16)
            self.shot = token, key, client, identifier, width, height, hashlib.sha256(png).digest()
            return {'png': base64.b64encode(png).decode('ascii'), 'screenshot_id': token}
        raise Unavailable('Invalid request')


def main():
    os.environ.pop('WAYLAND_SOCKET', None)
    Atspi.set_timeout(1000, 2000)
    session = Session()
    for line in sys.stdin.buffer:
        try:
            reply = session.request(json.loads(line))
        except Unavailable as exc:
            reply = {'error': str(exc)}
        except KeyError:
            reply = {'error': STALE}
        except (GLib.Error, OSError, subprocess.SubprocessError, struct.error, TypeError, ValueError):
            reply = {'error': 'Linux accessibility or capture unavailable'}
        print(json.dumps(reply, separators=(',', ':')), flush=True)


if __name__ == '__main__':
    main()
