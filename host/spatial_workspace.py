"""Per-extension window ownership. Only the broker talks to Hyprland."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import lru_cache
import base64
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
import sys
import time

import spatial_monitors


_Size = tuple[int, int]
_Rects = dict[int, tuple[int, int, int, int]]
_DEFAULT = (1440, 900)
_MAX_APPS = 8
_SYSTEM = re.compile(
    r"polkit|policykit|pinentry|askpass|xdg-desktop-portal|hyprland-share-picker|"
    r"(?:^|[.\-])(?:hyprlock|swaylock|quickshell|omarchy-shell|plasmashell|gnome-shell|"
    r"waybar|walker|wofi|rofi|swaync|mako|xwaylandvideobridge|screenferry)(?:$|[.\-])", re.I)


def _label(text):
    return ' '.join(text.split())[:160]


def _applications():
    try:
        from gi.repository import Gio, GioUnix
    except ImportError:
        # Picking running windows does not require the optional launcher.
        return {}
    result = {}
    for app in Gio.AppInfo.get_all():
        key = app.get_id()
        if (key and len(key) <= 256 and key.endswith('.desktop') and '/' not in key
                and key.isprintable() and not _SYSTEM.search(key) and app.should_show()
                and isinstance(app, GioUnix.DesktopAppInfo)):
            result[key] = app
    return result


@lru_cache(maxsize=1)
def _icon_theme():
    try:
        import gi
        gi.require_version('Gtk', '4.0')
        from gi.repository import Gio, Gtk
    except (ImportError, ValueError):
        return None
    theme = Gtk.IconTheme.new()
    schemas = Gio.SettingsSchemaSource.get_default()
    if schemas and schemas.lookup('org.gnome.desktop.interface', True):
        theme.set_theme_name(Gio.Settings.new('org.gnome.desktop.interface').get_string('icon-theme'))
    return theme


@lru_cache(maxsize=128)
def _app_icon(icon):
    # Only resolve GIcons from installed desktop entries. Never treat an
    # untrusted window class, title or receiver value as a filename.
    theme = _icon_theme()
    if not theme or not icon:
        return None
    from gi.repository import GdkPixbuf, Gio, GLib, Gtk
    if not isinstance(icon, (Gio.ThemedIcon, Gio.FileIcon)) or not theme.has_gicon(icon):
        return None
    image = theme.lookup_by_gicon(icon, 64, 1, Gtk.TextDirection.NONE, Gtk.IconLookupFlags.NONE)
    file = image.get_file() if image else None
    path = file.get_path() if file else None
    if not path:
        return None
    try:
        pixels = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 64, 64, True)
        ok, png = pixels.save_to_bufferv('png', [], [])
    except GLib.Error:
        return None
    if ok and len(png) <= 12 * 1024:
        return base64.b64encode(png).decode('ascii')
    return None


def _launch_detached(key):
    # The capture service's cgroup is torn down on disconnect. Start GIO in
    # a separate user scope so its children survive, with this Wayland session.
    result = subprocess.run(['systemd-run', '--user', '--scope', '--quiet', '--collect',
                             sys.executable, str(Path(__file__).resolve()), key], timeout=5)
    if result.returncode:
        raise RuntimeError('Linux could not start that application.')


def _launch(app):
    from gi.repository import GLib
    # Use the desktop's own action (including D-Bus activation), never Exec text
    # or an argument supplied by the receiver. Chrome and Firefox share a PID
    # across windows; activation success is not evidence a window was mapped.
    try:
        for action in app.list_actions():
            if action.lower().replace('-', '').replace('_', '') in ('newwindow', 'newemptywindow'):
                app.launch_action(action, None)
                return
        if not app.launch([], None):
            raise RuntimeError('Linux could not start that application.')
    except GLib.Error as e:
        raise RuntimeError('Linux could not start that application.') from e


@dataclass(frozen=True)
class _Window:
    key: str                       # Hyprland stableId, not address, PID or app class
    address: str
    pid: int
    output: str
    workspace: str
    name: str
    title: str
    main: bool
    parent: str | None
    modal: bool
    rank: int
    floating: bool
    at: tuple[int, int] | None
    size: tuple[int, int]
    fullscreen: int
    client: int


@dataclass
class _App:
    output: str
    home: _Window
    title: str
    opener: int | None
    compact: bool = False
    size: tuple[int, int] = _DEFAULT
    raster: tuple[int, int] = _DEFAULT


def _quote(value):
    # Monitor and workspace names are local but user-defined. Quote arbitrary
    # UTF-8 bytes as Lua string data, including backslashes and control bytes.
    return '"' + re.sub(rb'[^a-zA-Z0-9_.:-]', lambda m: b'\\%03d' % m[0][0], value.encode()).decode('ascii') + '"'


class CompositorBusy(RuntimeError):
    """No request was delivered: the compositor's IPC listen queue was full."""


# Linux AF_UNIX returns EAGAIN immediately on a full listen queue when
# Python's settimeout puts the socket in nonblocking mode. Let the kernel
# wait for a slot for up to 100 ms, then use the normal I/O timeout.
_CONNECT_WAIT = struct.pack('@ll', 0, 100_000)


def connect_hyprland(sock, path, timeout):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, _CONNECT_WAIT)
    try:
        sock.connect(path)
    except BlockingIOError as exc:
        raise CompositorBusy('Hyprland is busy.') from exc
    sock.settimeout(timeout)
    if os.environ.get('SCREENFERRY_FLEET_SPATIAL') or 'SCREENFERRY_FLEET_RESUME' in os.environ:
        peer = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if peer[:2] != (int(os.environ['SCREENFERRY_FLEET_PID']), os.getuid()):
            raise RuntimeError('The pinned fleet compositor changed.')


def _app_target(output):
    # Match the private monitor, not a reusable workspace number or app
    # class. Hyprland drops the effect automatically when a window leaves.
    return f'''
local target=assert(hl.get_monitor({_quote(output)}))
hl.window_rule({{name="screenferry-app-"..target.id,
    match={{workspace="m["..target.name.."]"}},border_size=0}})
'''


class _Hyprland:
    fleet = False

    def __init__(self, primary):
        self.primary = primary
        self.path = str(Path(os.environ['XDG_RUNTIME_DIR']) / 'hypr' / os.environ['HYPRLAND_INSTANCE_SIGNATURE'] / '.socket.sock')

    def _request(self, command):
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                connect_hyprland(sock, self.path, 1)
                sock.sendall(command.encode())
                with sock.makefile('rb') as reply:
                    return reply.read()
        except OSError as e:
            raise RuntimeError('Hyprland is unavailable.') from e

    def _json(self, command):
        try:
            return json.loads(self._request(command))
        except ValueError as e:
            raise RuntimeError('Could not read the Hyprland workspace.') from e

    def _eval(self, code):
        if self._request('/eval ' + code).strip() != b'ok':
            raise RuntimeError('Hyprland could not apply the workspace change.')

    def windows(self, *, relations=True, owned=None, placement=False):
        self.monitors = self._json('j/monitors')
        monitors = {m['id']: m for m in self.monitors}
        clients = self._json('j/clients')
        # Lua and `clients` omit xdg_toplevel.parent and WM_TRANSIENT_FOR.
        # Missing entries can occur on close between the two requests. Never
        # infer relations from a shared PID or treat a missing entry as a root.
        # Before hotplug and after unplug there is no plugin session to
        # query. Those snapshots are for placement only, never app picking.
        links = self._json('/screenferry:relations1 ' + self.primary) if relations else None
        keys = {c['address']: c['stableId'] for c in clients}
        # Inventory precedes every eligibility check. Moving a fullscreen
        # window can uncover a sibling without creating a single new client.
        self.client_ids = frozenset(keys.values())
        windows = {}
        for c in clients:
            address = c['address']
            screen = monitors.get(c['monitor'])
            ws = c['workspace']['address']
            if not (screen and ws and c['mapped']) or (links is not None and address not in links):
                continue
            # On unplug, Hyprland reassigns even the parked workspaces to
            # a surviving monitor. They are not part of its spatial session.
            if self.fleet and ws != screen['activeWorkspace']['address']:
                continue
            monitor = screen['name']
            parent, modal, transient, override = links[address] if links is not None else ('', False, False, False)
            name = c['class'] or c['initialClass']
            # A shortcut can hand fullscreen to a new sibling. The covered
            # root stays mapped but no longer accepts input until we split them.
            # A return map also needs covered siblings that the picker can't offer.
            covered = placement or (owned is not None and owned.get(c['stableId']) == monitor)
            if (override or c['hidden'] or (not c['acceptsInput'] and not covered) or c['pinned'] or c['grouped']
                    or ws.startswith('special:') or _SYSTEM.search(name) or _SYSTEM.search(c['initialClass'])):
                continue
            title = _label(c['title']) or _label(name)
            main = bool(name and not (parent or modal or transient))
            rank = c['focusHistoryID']
            windows[c['stableId']] = _Window(
                c['stableId'], address, c['pid'], monitor, ws, _label(name), title, main, keys.get(parent), modal,
                rank if rank >= 0 else len(clients), c['floating'], tuple(c['at']), tuple(c['size']),
                c['fullscreen'], c['fullscreenClient'])
        return windows

    def mode(self, output, size, rollback=None):
        # Measure logical edges, including transformed/scaled physical monitors.
        # Keep the current position on resize unless growth would collide.
        monitors = {m['name']: m for m in self._json('j/monitors')}
        if output not in monitors or self.primary not in monitors:
            raise RuntimeError('A spatial display is missing.')
        m = monitors[output]
        x, y = m['x'], m['y']
        scale = m['scale'] if output == self.primary else 1
        width, height = (math.ceil(n / scale) for n in size)
        if m['transform'] % 2:
            width, height = height, width
        right = x
        overlaps = False
        for other in monitors.values():
            if other is m:
                continue
            w, h = other['width'], other['height']
            if other['transform'] % 2:
                w, h = h, w
            edge = other['x'] + math.ceil(w / other['scale'])
            bottom = other['y'] + math.ceil(h / other['scale'])
            right = max(right, edge)
            if x < edge and x + width > other['x'] and y < bottom and y + height > other['y']:
                overlaps = True
        if overlaps:
            x = right
            y = monitors[self.primary]['y']
        fps = round(monitors[self.primary]['refreshRate'])
        if rollback is not None:
            rollback.callback(self._set_mode, output, (m['width'], m['height']), m['x'], m['y'],
                              m['scale'], round(m['refreshRate']))
        self._set_mode(output, size, x, y, scale, fps)

    def _set_mode(self, output, size, x, y, scale, fps):
        width, height = size
        self._eval(f'hl.monitor({{output="{output}",mode="{width}x{height}@{fps}",position="{x}x{y}",scale={scale}}})')
        # The monitor rule takes effect on a subsequent event-loop iteration.
        until = time.monotonic() + .25
        while True:
            actual = next((o for o in self._json('j/monitors') if o['name'] == output), None)
            if (actual and (actual['width'], actual['height']) == size and actual['scale'] == scale
                    and (actual['x'], actual['y']) == (x, y)):
                return
            if not actual or time.monotonic() >= until:
                raise RuntimeError('Hyprland rejected the requested window size.')
            time.sleep(.01)

    def _window(self, w, code):
        # Check identity and scope in the same compositor invocation as the
        # dispatch. Addresses are recyclable; a missing selector must never
        # fall through to a dispatcher operating on the focused window.
        self._eval(f'''
local w=hl.get_window({_quote('address:' + w.address)})
assert(w and w.mapped and w.stable_id=={_quote(w.key)} and w.monitor and w.monitor.name=={_quote(w.output)})
{'assert(w.workspace and w.workspace==w.monitor.active_workspace)' if self.fleet else ''}
local d=hl.dsp.window
{code}''')

    def focus(self, w=None, *, if_active=False):
        # A floating prompt shares its opener's monitor. Use its live bounds,
        # and leave a pointer already over the intended surface exactly alone.
        move = '''
local x,y=target.x,target.y
local width,height=target.width/target.scale,target.height/target.scale
if w and w.floating then
    x,y=w.at.x,w.at.y
    width,height=w.size.x,w.size.y
end
local p=hl.get_cursor_pos()
if p and (p.x<x or p.x>=x+width or p.y<y or p.y>=y+height) then
    hl.dispatch(hl.dsp.cursor.move({x=x+math.floor(width/2),y=y+math.floor(height/2)}))
end'''
        if self.fleet:
            move = ''
        if w is None:
            self._eval(f'''
local w=nil
local target=assert(hl.get_monitor("{self.primary}"))
hl.dispatch(hl.dsp.focus({{monitor=target.name}}))''' + move)
        else:
            # A prompt found by polling must not take focus back if the
            # user switched away between the snapshot and the dispatch.
            select = ('if not w.active then return end' if if_active else
                      'if not w.active then hl.dispatch(hl.dsp.focus({window=w})) end')
            self._window(w, 'local target=w.monitor\n' + select + '\n' + move)

    def host(self, w, output, child=False):
        # The new monitor owns its own active workspace. Never calculate a
        # workspace number or steal one assigned to an existing monitor.
        after = ('if w.floating then hl.dispatch(d.center({window=w})) end' if child else
                 'hl.dispatch(d.fullscreen_state({window=w,internal=2,client=w.fullscreen_client,layout_aware=false}))')
        target = _app_target(output)
        if w.output == output:
            self._window(w, target + after)
            return
        self._window(w, target + f'''
assert(target.active_workspace)
hl.dispatch(d.move({{window=w,monitor=target.name,follow=false}}))
assert(w.monitor and w.monitor.name==target.name)
{after}''')

    def restore(self, w, home, child=False):
        # An empty workspace may have vanished or been renumbered on hotplug.
        # Recreate it on its home monitor, never move someone else's workspace.
        location = f'''
local target=hl.get_monitor({_quote(home.output)}) or assert(hl.get_monitor("{self.primary}"))
local address={_quote(home.workspace)}
local ws=address~="" and hl.get_workspace(address)
if target.name~={_quote(home.output)} or address=="" or (ws and ws.monitor.name~=target.name) then
    address=target.active_workspace.addressable_name
elseif not ws then
    hl.dispatch(hl.dsp.focus({{monitor=target.name}}))
end
hl.dispatch(d.move({{window=w,workspace=address,follow=false}}))
assert(w.monitor and w.monitor.name==target.name)'''
        if child:
            self._window(w, location + '\nif w.floating then hl.dispatch(d.center({window=w})) end')
            return
        floating = 'on' if home.floating else 'off'
        placement = ''
        if home.floating and home.at is not None and not home.fullscreen:
            placement = f'''
if target.name=={_quote(home.output)} then
    hl.dispatch(d.resize({{window=w,x={home.size[0]},y={home.size[1]}}}))
    hl.dispatch(d.move({{window=w,x={home.at[0]},y={home.at[1]}}}))
else hl.dispatch(d.center({{window=w}})) end'''
        self._window(w, f'''
hl.dispatch(d.fullscreen_state({{window=w,internal=0,client=0,layout_aware=false}}))
{location}
hl.dispatch(d.float({{window=w,action="{floating}"}}))
{placement}
hl.dispatch(d.fullscreen_state({{window=w,internal={home.fullscreen},client={home.client},layout_aware=false}}))
hl.dispatch(d.set_prop({{window=w,prop="sync_fullscreen",value="unset"}}))''')


class SessionHomes:
    """One return map per capture, not per viewer, socket or Bring Here."""

    def __init__(self, output):
        self.hypr = _Hyprland(output)
        self.homes = self.hypr.windows(relations=False, placement=True)
        self.screens = self._physical()
        self.departing = None

    def _physical(self):
        # Hyprland creates FALLBACK while the last output is gone. Its
        # workspaces are temporary, even when it's the only focused monitor.
        return {m['name']: m for m in self.hypr.monitors
                if m['name'] != 'FALLBACK' and not m['name'].startswith(('SCREENFERRY-', 'DAYLIGHT-', 'HEADLESS-'))}

    def collect(self):
        # Put Away and Only Screen can both leave windows on the extension.
        # Don't reclaim windows the user moved to a real or unrelated screen.
        primary = self.hypr.primary
        prefix = f'SCREENFERRY-APP-{primary[-8:]}-'
        self.departing = {k: w for k, w in self.hypr.windows(placement=True).items()
                          if w.output == primary or w.output.startswith(prefix)}

    def restore(self):
        if self.departing is None or not self.screens:
            return
        # The display socket closes asynchronously. Wait for Hyprland to
        # migrate the workspaces and for Only Screen to wake a real monitor.
        deadline = time.monotonic() + 3
        while True:
            current = self.hypr.windows(relations=False, placement=True)
            screens = self._physical()
            if screens and all(m['name'] not in (self.hypr.primary, 'FALLBACK') for m in self.hypr.monitors):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('The laptop display did not return after disconnect.')
            time.sleep(.05)

        landing = next((m for m in self.screens.values() if m['focused'] and m['name'] in screens), None)
        if not landing:
            landing = next((m for m in self.screens.values() if m['name'] in screens), next(iter(screens.values())))
        failure = None
        for key, previous in self.departing.items():
            w = current.get(key)
            if not w or w.output not in screens:
                continue
            home = self.homes.get(key) or self.homes.get(previous.parent)
            if home and home.output in self.screens and home.output in screens:
                if home.key != key:
                    home = replace(w, output=home.output, workspace=home.workspace, at=None)
                elif home.floating:
                    old, new = self.screens[home.output], screens[home.output]
                    home = replace(home, at=tuple(p + new[axis] - old[axis] for p, axis in zip(home.at, 'xy')))
            else:
                home = replace(w, output=landing['name'], workspace=landing['activeWorkspace']['address'], at=None)
            if (w.output, w.workspace) == (home.output, home.workspace) and not home.floating:
                continue
            try:
                self.hypr.restore(w, home, child=not previous.main)
            except RuntimeError as e:
                # Closing one window during teardown must not strand its peers.
                failure = e
        self.departing = None
        # Hotplug can leave an empty, newly allocated workspace visible
        # even when every window made it home. Don't steal a live workspace.
        returned = self.hypr.windows(relations=False)
        visible = next((m for m in self.hypr.monitors if m['focused']), None)
        if visible and visible['name'] == landing['name']:
            active = visible['activeWorkspace']['address']
            local = [w for w in returned.values() if w.output == landing['name']]
            if not any(w.workspace == active for w in local):
                candidates = [w for w in local if w.workspace == landing['activeWorkspace']['address']]
                if candidates:
                    self.hypr.focus(min(candidates, key=lambda w: self.homes.get(w.key, w).rank))
        if failure:
            raise failure


class _ActivationWatch:
    """Distinguish a picker activating an existing window from ordinary close focus."""

    def __init__(self, path):
        self.stream = socket.socket(socket.AF_UNIX)
        self.stream.setblocking(False)
        try:
            self.stream.connect(str(Path(path).with_name('.socket2.sock')))
        except OSError:
            self.stream.close()
            raise
        self.partial = b''
        self.source = self.requested = self.selected = None
        self.until = 0

    def poll(self, apps, windows, live_ids, primary):
        now = time.monotonic()
        if now >= self.until:
            self.source = self.requested = self.selected = None
        while True:
            try:
                data = self.stream.recv(16384)
            except BlockingIOError:
                break
            if not data:
                raise ConnectionError('Hyprland event socket closed.')
            lines = (self.partial + data).split(b'\n')
            self.partial = lines.pop()
            for line in lines:
                event, _, address = line.partition(b'>>')
                if event == b'closewindow':
                    self.source = next((a.home for a in apps if a.home.address[2:].encode() == address), None)
                    self.requested = self.selected = None
                    self.until = now + .6
                elif self.source and event == b'urgent':
                    self.requested = address
                elif self.source and event == b'activewindowv2' and address:
                    # Canceling the picker can also focus a browser, but it
                    # doesn't request activation of that window first.
                    if address == self.requested:
                        self.selected = address
                    elif self.selected and address != self.selected:
                        # Removing a picker output can park the seat on a
                        # surviving spatial app before the next broker poll.
                        if not any(a.home.address[2:].encode() == address for a in apps):
                            self.selected = None
                    self.requested = None
        if not self.selected or self.source.key in live_ids:
            return None
        source, address = self.source, self.selected
        self.source = self.requested = self.selected = None
        # The address identifies the event, not the window to move. Require
        # an existing toplevel in the same process on our hidden Desktop.
        return next((w for w in windows.values() if w.output == primary and w.main
                     and w.address[2:].encode() == address and w.pid > 0 and w.pid == source.pid), None)


class SpatialWorkspace:
    def __init__(self, output: str, plan: Callable[[dict[int, _Size], _Size | None], _Rects],
                 layout: Callable[[_Rects, _Size | None], int], desktop: _Size | None = None, *, fleet=False):
        digits = 16 if fleet else 8
        if not re.fullmatch(rf'SCREENFERRY-IPAD-[0-9a-f]{{{digits}}}', output):
            raise ValueError('Spatial Workspace needs a dedicated extension.')
        self._primary = output
        self._original = self._desktop = desktop
        self._hypr = _Hyprland(output)
        self._fleet = self._hypr.fleet = fleet
        self._plan = plan
        self._layout = layout
        self._active = False
        self._auto_open = not fleet
        self._apps: dict[int, _App] = {}
        self._next = 1
        self._known_ids: set[str] = set()
        self._picker = {}
        self._numbers = {}  # stableId -> (class, display number), independent of picker tokens
        self._catalog = {}
        self._icon_apps = {}
        self._launcher_icons = {}
        self._choices = []
        self._refresh = 0
        self._polled = None
        self._pending = []
        self._activations = None
        self._epoch = 0
        self._arrangement_error = ''

    def set_desktop_visible(self, visible):
        if visible and self._activations is not None:
            self._activations.stream.close()
            self._activations = None
        elif not visible and self._activations is None:
            # Losing the optional event stream must not stop capture or
            # substitute a guess based on focus history.
            try:
                self._activations = _ActivationWatch(self._hypr.path)
            except OSError:
                pass

    def _sizes(self):
        return {i: app.size for i, app in self._apps.items()}

    def _arrange(self, sizes, desktop=None):
        # The requested size describes the visionOS window. Rasterize at the
        # actual crop instead of throwing away glyph strokes in a GPU downscale.
        # Never feed these reduced sizes back into the next layout calculation.
        desktop = desktop or self._desktop
        rects = self._plan(sizes, desktop)
        modes = {}
        for i, size in sizes.items():
            w, h = rects[i][2:]
            if w < 640 or h < 360:
                # On crowded displays preserve a usable minimum viewport,
                # scaling both axes together to avoid stretching the app.
                scale = max(640 / size[0], 360 / size[1])
                w, h = (2 * math.ceil(n * scale / 2) for n in size)
            # A floating prompt won't reflow to a smaller atlas crop. Keep
            # its original mode and let the compositor scale the whole tile.
            app = self._apps.get(i)
            modes[i] = size if app and app.compact else (w, h)

        # Existing outputs must accept their new modes before the compositor
        # retires any IDs. On failure the original layout is still usable.
        with ExitStack() as rollback:
            if desktop != self._desktop:
                self._hypr.mode(self._primary, desktop, rollback)
            for i, mode in modes.items():
                app = self._apps.get(i)
                if app and app.raster != mode:
                    self._hypr.mode(app.output, mode, rollback)
            self._epoch = self._layout(rects, desktop)
            rollback.pop_all()
            self._desktop = desktop
            self._arrangement_error = ''
        for i, mode in modes.items():
            if i in self._apps:
                self._apps[i].raster = mode
        return modes

    def _app(self, i):
        if type(i) is not int or i not in self._apps:
            raise ValueError('That spatial window is no longer open.')
        return self._apps[i]

    def _windows(self):
        return self._hypr.windows(owned={a.home.key: a.output for a in self._apps.values()})

    def _local(self, w):
        return w.output == self._primary or any(app.output == w.output for app in self._apps.values())

    def _pickable(self, w):
        if not w.main or any(app.home.key == w.key for app in self._apps.values()):
            return False
        if self._fleet and not self._local(w):
            return False
        if w.output == self._primary or not w.output.startswith(('SCREENFERRY-', 'DAYLIGHT-')):
            return True
        # A floating toplevel may have no xdg parent (e.g. an approval
        # prompt). Hyprland already composites it above its originating app.
        # Leave it there, out of both auto-open and the Desktop picker.
        return self._local(w) and not w.floating

    def _children(self, root, windows):
        family = {root.key}
        while True:
            found = [w for w in windows.values() if w.parent in family and w.key not in family
                     and (w.output == root.output or self._local(w))]
            if not found:
                return
            for child in found:
                family.add(child.key)
                yield child

    def _place(self, app, root, windows):
        self._hypr.host(root, app.output, child=app.compact)
        for child in self._children(root, windows):
            if child.output != app.output:
                self._hypr.host(child, app.output, child=True)

    def _dialogs(self, root, windows):
        for child in self._children(root, windows):
            if child.output != root.output:
                self._hypr.host(child, root.output, child=True)
                child = replace(child, output=root.output)
                windows[child.key] = child
                if child.rank == 0:
                    self._hypr.focus(child)
            yield child

    def _focus(self, app, windows):
        root = windows.get(app.home.key)
        if not root or root.output != app.output:
            raise RuntimeError('That Linux window has moved or closed.')
        dialogs = list(self._dialogs(root, windows))
        # Preserve a user's switch back to the underlying app. An unparented
        # float isn't necessarily modal, so only keep it if it was on top.
        dialogs.extend(w for w in windows.values() if w.output == app.output and not w.parent
                       and (w.modal or (w.main and w.floating and w.rank < root.rank and w.workspace == root.workspace)))
        self._hypr.focus(min(dialogs, key=lambda w: (not w.modal, w.rank), default=root))

    def focus(self, id: int) -> None:
        if not self._fleet and type(id) is int and id == 0:
            self._hypr.focus()
        else:
            self._focus(self._app(id), self._windows())

    def _bring(self, w, windows, focus=False, launched=False):
        if len(self._apps) >= _MAX_APPS or self._next > 65535:
            raise RuntimeError('No spatial window slots are available.')
        i = self._next
        self._next += 1
        # A second top-level opened in a spatial app goes back to the desktop,
        # not to its sibling's temporary (possibly already retired) output.
        source = next((key for key, a in self._apps.items() if a.output == w.output), None)
        sibling = self._apps.get(source)
        home = replace(w, output=self._primary, workspace='', at=None) if sibling else w
        covered = windows.get(sibling.home.key) if sibling else None
        takeover = covered and covered.fullscreen != 2 and w.fullscreen == 2
        if takeover:
            home = replace(home, fullscreen=0, client=0)
        # Capture the launching surface before moving the new root. Zero
        # denotes the workspace panel; never guess the opener from a shared PID.
        opener = 0 if focus or (launched and source is None) else source
        app = _App(f'SCREENFERRY-APP-{self._primary[-8:]}-{i}', home, w.title, opener)
        # Standalone floating prompts can have no xdg parent and refuse
        # fullscreen. Fit their own output instead of exposing wallpaper.
        width, height = w.size
        if w.floating and not w.fullscreen and 0 < width < _DEFAULT[0] and 0 < height < _DEFAULT[1]:
            app.compact = True
            app.size = (max(640, width + width % 2), max(360, height + height % 2))
        raster = self._arrange({**self._sizes(), i: app.size})[i]
        app.raster = app.size if app.compact else raster
        self._apps[i] = app
        try:
            self._hypr.mode(app.output, app.raster)
            self._place(app, w, windows)
            if takeover:
                self._hypr.host(covered, sibling.output)
            if focus or w.rank == 0 or any(c.rank == 0 for c in self._children(w, windows)):
                self._focus(app, self._windows())
        except RuntimeError:
            self._release({i})
            raise
        # A manual Bring and Put can both complete between two polls.
        self._known_ids.add(w.key)
        self._picker.pop(w.key, None)

    def _returns(self, app, windows):
        root = windows.get(app.home.key)
        if root and root.output == app.output:
            yield root, app.home, False
        elif root and root.output == self._primary and root.fullscreen != app.home.fullscreen:
            # The user already moved it back. Undo our fullscreen state without
            # moving it out of the user's chosen workspace.
            yield root, replace(app.home, output=root.output, workspace=root.workspace, at=None), False
        # A dialog or new top-level can map between ticks. Never let unplug
        # scatter it onto an unrelated output.
        for w in windows.values():
            if w.output == app.output and w != root:
                target = replace(w, output=self._primary, workspace='', at=None) if w.main else app.home
                yield w, target, True

    def _release(self, ids, windows=None, closing=False):
        if not ids:
            return
        if windows is None:
            windows = self._windows()
        # Hyprland parks the seat on the primary monitor on unplug. That
        # monitor can be invisible in visionOS even with other apps open.
        retiring = {self._apps[i].output for i in ids}
        handoff = not closing and len(ids) < len(self._apps) and any(
            m['focused'] and m['name'] in retiring for m in self._hypr.monitors)
        moved = []
        failure = None
        try:
            for i in ids:
                app = self._apps[i]
                for w, target, child in self._returns(app, windows):
                    moved.append((w, target, child))
                    try:
                        self._hypr.restore(w, target, child)
                    except RuntimeError as e:
                        if not closing:
                            raise
                        # Teardown is final. Try every remaining window before
                        # the broker releases the extension.
                        failure = e
            self._arrange({i: a.size for i, a in self._apps.items() if i not in ids})
        except RuntimeError:
            if moved and not closing:
                current = self._windows()
                for w, target, child in moved:
                    now = current.get(w.key)
                    if now and now.output in (target.output, w.output, self._primary) and w.output != self._primary:
                        self._hypr.host(now, w.output, child)
            raise
        # Include a float that mapped between the last tick and Put Away.
        self._known_ids.update(w.key for w, _, _ in moved)
        for i in ids:
            del self._apps[i]
        if failure:
            raise failure
        if handoff:
            current = self._windows()
            # Respect an intervening switch to another app or physical monitor.
            if any(m['focused'] and m['name'] == self._primary for m in self._hypr.monitors):
                candidates = (a for a in self._apps.values() if a.home.key in current
                              and current[a.home.key].output == a.output)
                target = min(candidates, key=lambda a: windows[a.home.key].rank
                             if a.home.key in windows else current[a.home.key].rank, default=None)
                if target:
                    self._focus(target, current)

    def _resize(self, i, width, height):
        if any(type(n) is not int for n in (i, width, height)):
            raise ValueError('Invalid resize request.')
        size = width, height
        if i == 0 and self._original and size == (0, 0):
            size = self._original
        elif not 640 <= width <= 4096 or not 360 <= height <= 2304 or width % 2 or height % 2:
            raise ValueError('Choose an even size between 640×360 and 4096×2304.')
        if i == 0 and self._desktop:
            if size != self._desktop:
                self._arrange(self._sizes(), size)
            return
        app = self._app(i)
        if not app.compact and size != app.size:
            self._arrange({**self._sizes(), i: size})
            app.size = size

    def _outputs(self):
        return {0: self._primary, **{i: app.output for i, app in self._apps.items()}}

    def _position(self, epoch, centers):
        # The client supplies relative points, never monitor names or Linux
        # coordinates. A put, resize or new window invalidates the whole set.
        if type(epoch) is not int or not isinstance(centers, list) or not 2 <= len(centers) <= _MAX_APPS + 1:
            raise ValueError('Invalid spatial arrangement.')
        if epoch != self._epoch:
            return
        points = {}
        for point in centers:
            if (not isinstance(point, list) or len(point) != 3
                    or any(type(n) is not int or abs(n) > 65535 for n in point)
                    or point[0] in points):
                raise ValueError('Invalid window center.')
            points[point[0]] = (point[1], point[2])
        if points.keys() - {0} != self._apps.keys():
            raise ValueError('Invalid window set.')
        try:
            spatial_monitors.arrange(self._hypr, self._outputs(), points)
            self._arrangement_error = ''
        except RuntimeError as exc:
            # A blocked edge is not a workspace failure. Keep the existing
            # session and report the problem in Arrangement, not a new window.
            self._arrangement_error = str(exc)[:240]

    def command(self, request: dict) -> None:
        if not isinstance(request, dict):
            raise ValueError('Invalid workspace command.')
        op = request.get('op')
        fields = {'enter': (), 'desktop': (), 'focus': ('id',), 'put': ('id',),
                  'autoOpen': ('enabled',), 'putAll': (), 'launcherIcons': ('app',),
                  'arrange': ('epoch', 'centers'),
                  'bring': ('window',), 'launch': ('app',), 'resize': ('id', 'width', 'height')}
        if not isinstance(op, str) or op not in fields or request.keys() != {'op', *fields[op]}:
            raise ValueError('Invalid workspace command.')
        if self._fleet and (op not in {'enter', 'desktop', 'putAll', 'focus', 'put', 'bring', 'arrange', 'resize'}
                            or request.get('id') == 0):
            raise ValueError('Unavailable on a fleet spatial display.')
        if op == 'launcherIcons':
            key = request['app']
            if not isinstance(key, str):
                raise ValueError('Invalid launcher icon request.')
            # Keep the page in coalesced snapshots until the next request or
            # dismissal. An empty key acknowledges the last page.
            start = next((i for i, row in enumerate(self._choices) if row['id'] == key), len(self._choices))
            self._launcher_icons = {
                row['id']: _app_icon(self._catalog[row['id']].get_icon()) or ''
                for row in self._choices[start:start + 12]
            }
            return
        self._polled = None
        if op == 'arrange':
            self._position(request['epoch'], request['centers'])
        elif op in ('desktop', 'putAll'):
            self._release(set(self._apps))
            self._pending.clear()
            if op == 'desktop':
                self._active = False
                self._known_ids.clear()
        elif op == 'autoOpen':
            if type(request['enabled']) is not bool:
                raise ValueError('Invalid automatic opening preference.')
            # Start from the current inventory. Enabling automatic opening
            # must never sweep up windows that were left on Linux.
            self._windows()
            self._known_ids.update(self._hypr.client_ids)
            self._auto_open = request['enabled']
            self._active = True
        elif op == 'focus':
            self.focus(request['id'])
        elif op == 'put':
            self._app(request['id'])
            self._release({request['id']})
        elif op == 'resize':
            self._resize(request['id'], request['width'], request['height'])
        else:
            windows = self._windows()
            # Take the baseline before launch or focus can change the inventory.
            existing = self._hypr.client_ids
            if op == 'launch':
                key = request['app']
                if not isinstance(key, str) or key not in self._catalog:
                    raise ValueError('Choose an installed app under New Window.')
                now = time.monotonic()
                self._pending = [expiry for expiry in self._pending if expiry > now]
                if len(self._apps) + len(self._pending) >= _MAX_APPS or self._next + len(self._pending) > 65535:
                    raise RuntimeError('No spatial window slots are available.')
                self.focus(0)
                _launch_detached(key)
                self._pending.append(now + 10)
            elif op == 'bring':
                token = request['window']
                w = next((w for w in windows.values() if self._picker.get(w.key) == (token, w.output)), None)
                if not w or not self._pickable(w):
                    raise ValueError('Choose a window under Available Windows.')
                self._bring(w, windows, focus=True)
            if not self._active:
                self._known_ids.update(existing)
                self._active = True

    def tick(self) -> None:
        windows = self._windows() if self._active else None
        if self._desktop:
            # The plugin's mode flag compares against startup, not the last
            # accepted resize. Reconcile display-manager changes on this same
            # serialized command thread, including when no apps are mounted.
            monitors = self._hypr.monitors if self._active else self._hypr._json('j/monitors')
            current = next(((m['width'], m['height']) for m in monitors if m['name'] == self._primary), None)
            if current != self._desktop:
                self._hypr.mode(self._primary, self._desktop)
                if self._active:
                    windows = self._windows()
        choice = None
        if self._activations is not None:
            try:
                live = self._hypr.client_ids if self._active else ()
                choice = self._activations.poll(self._apps.values(), windows or {}, live, self._primary)
            except OSError:
                self.set_desktop_visible(True)
        if not self._active:
            return
        gone = {i for i, a in self._apps.items()
                if a.home.key not in windows or windows[a.home.key].output != a.output}
        if gone:
            self._release(gone, windows)
            windows = self._windows()
        if (choice and self._auto_open and choice.key in self._known_ids and len(self._apps) < _MAX_APPS
                and (target := windows.get(choice.key)) and target.output == self._primary and self._pickable(target)):
            self._bring(target, windows, focus=True)
            windows = self._windows()
        for app in self._apps.values():
            root = windows.get(app.home.key)
            if root and root.output == app.output:
                app.title = root.title
                for child in self._dialogs(root, windows):
                    if child.rank == 0:
                        app.title = child.title or root.title
        # Only a new Hyprland identity may trigger auto-open. Never forget a
        # handled ID because it lost input, was put away or missed a poll.
        new_ids = self._hypr.client_ids - self._known_ids
        self._known_ids.update(new_ids)
        self._polled = windows
        for w in windows.values():
            if w.key not in new_ids or not self._local(w):
                continue
            if self._pickable(w):
                # Explicit launches target the primary output. A shortcut in
                # another spatial window must not consume their reservation.
                now = time.monotonic()
                while self._pending and self._pending[0] <= now:
                    self._pending.pop(0)
                launched = w.output == self._primary and bool(self._pending)
                if launched:
                    self._pending.pop(0)
                if (launched or self._auto_open) and len(self._apps) < _MAX_APPS:
                    self._bring(w, windows, launched=launched)
                elif w.output != self._primary:
                    sibling = next(a for a in self._apps.values() if a.output == w.output)
                    root = windows.get(sibling.home.key)
                    takeover = root and root.fullscreen != 2 and w.fullscreen == 2
                    home = replace(w, output=self._primary, workspace='', at=None)
                    if takeover:
                        home = replace(home, fullscreen=0, client=0)
                    self._hypr.restore(w, home, child=not takeover)
                    if takeover:
                        self._hypr.host(root, sibling.output)
                    self._polled = None
            elif w.rank == 0 and w.floating:
                self._hypr.focus(w, if_active=True)

    def _label_windows(self, entries, polled):
        # A title can change or be shared by every window in a process.
        # Keep a sibling's number through focus changes, Put Away and Bring Here.
        used = {}
        for key, (name, number) in list(self._numbers.items()):
            if polled is not None and key not in self._hypr.client_ids:
                del self._numbers[key]
            else:
                used.setdefault(name, set()).add(number)
        for key, entry in entries:
            name = entry['name']
            numbers = used.setdefault(name, set())
            if key not in self._numbers:
                number = 1
                while number in numbers:
                    number += 1
                self._numbers[key] = name, number
                numbers.add(number)
        for key, entry in entries:
            name, number = self._numbers[key]
            app = self._catalog.get(name + '.desktop')
            label = _label(app.get_display_name()) if app else name
            if len(used[name]) > 1 or number > 1:
                label = f'{label} {number}'
            entry['label'] = label

    def snapshot(self, catalog: bool) -> dict:
        state = dict(active=self._active, autoOpen=self._auto_open, apps=[dict(id=i, title=a.title, name=a.home.name, opener=a.opener,
                                                   compact=a.compact, width=a.size[0], height=a.size[1])
                                                for i, a in self._apps.items()])
        if self._desktop:
            state['desktopSize'] = self._desktop
        polled, self._polled = self._polled, None
        # Reuse the monitor query from tick. Commands invalidate that poll;
        # publish actual monitor edges, never the encoder's packed crop rects.
        state['monitors'] = []
        if self._apps:
            try:
                monitors = self._hypr.monitors if polled is not None else self._hypr._json('j/monitors')
                outputs = self._outputs()
                # A dialog and its parent share a display. Follow compositor
                # focus, not a title, client history or the cursor position.
                focused = next((m['name'] for m in monitors if m.get('focused') and not m.get('disabled')), None)
                state['focusedOutput'] = next((i for i, name in outputs.items() if name == focused), -1)
                rects = spatial_monitors.read_layout(monitors, outputs)
                state['monitors'] = [dict(id=i, x=x, y=y, width=w, height=h)
                                     for i, (x, y, w, h) in rects.items()]
                if self._arrangement_error:
                    state['arrangementError'] = self._arrangement_error
            except CompositorBusy:
                raise
            except RuntimeError as exc:
                state['arrangementError'] = str(exc)[:240]
        entries = [(app.home.key, entry) for app, entry in zip(self._apps.values(), state['apps'])]
        if catalog:
            if polled is None:
                polled = self._windows()
            windows = sorted((w for w in polled.values() if self._pickable(w)), key=lambda w: w.rank)
            picker = {}
            for w in windows:
                old = self._picker.get(w.key)
                picker[w.key] = old if old and old[1] == w.output else (secrets.token_urlsafe(18), w.output)
            self._picker = picker
            state['windows'] = [dict(id=picker[w.key][0], title=w.title, name=w.name) for w in windows]
            now = time.monotonic()
            if not self._fleet and now >= self._refresh:
                self._catalog = _applications()
                self._icon_apps = {key.removesuffix('.desktop').casefold(): app
                                   for key, app in self._catalog.items()}
                for app in self._catalog.values():
                    startup = app.get_startup_wm_class()
                    if startup:
                        self._icon_apps.setdefault(startup.casefold(), app)
                self._choices = sorted((dict(id=key, name=_label(app.get_display_name()))
                                        for key, app in self._catalog.items()), key=lambda a: a['name'].casefold())
                self._refresh = now + 15
            state['catalog'] = self._choices
            state['launcherIcons'] = self._launcher_icons
            entries.extend((w.key, entry) for w, entry in zip(windows, state['windows']))
        else:
            self._launcher_icons = {}
        self._label_windows(entries, polled)
        # In-space windows come first. Never load the entire launcher theme.
        icons = {}
        for _, entry in entries:
            name = entry['name']
            if name in icons:
                continue
            app = self._icon_apps.get(name.casefold())
            if app and (png := _app_icon(app.get_icon())):
                icons[name] = png
                if len(icons) == 16:
                    break
        if icons:
            state['icons'] = icons
        return state

    def close(self) -> None:
        self.set_desktop_visible(True)
        self._release(set(self._apps), closing=True)
        self._active = False
        self._known_ids.clear()
        self._pending.clear()
        self._picker.clear()
        self._numbers.clear()
        self._catalog.clear()
        self._icon_apps.clear()
        self._launcher_icons = {}
        self._choices = []
        self._refresh = 0
        self._polled = None


if __name__ == '__main__':
    _launch(_applications()[sys.argv[1]])
