"""Spatial Workspace control for a single trusted Aquamarine extension.

The broker owns the monitor and all its app outputs. Transport changes replace
only the control client. Neither the desktop nor a child needs another encoder.
"""
import contextlib
import json
import os
from pathlib import Path
import queue
import socket
import struct
import subprocess
import threading
import time

from spatial_workspace import CompositorBusy, connect_hyprland

ROOT = Path(__file__).resolve().parents[1]
MAX_APPS = 8
MAX_STATE = 512 * 1024


def _workspace_payload(state, known):
    # An empty value reuses artwork already sent on this link. A queued
    # snapshot may be coalesced away, so never depend on its artwork.
    icons = state.get('icons', {})
    wire = state.copy()
    if icons and known:
        wire['icons'] = {name: '' if known.get(name) == png else png for name, png in icons.items()}
    payload = json.dumps(wire, separators=(',', ':'), ensure_ascii=False).encode()
    if len(payload) > MAX_STATE and wire.get('launcherIcons'):
        del wire['launcherIcons']
        payload = json.dumps(wire, separators=(',', ':'), ensure_ascii=False).encode()
    if len(payload) > MAX_STATE and icons:
        del wire['icons']
        icons = {}
        payload = json.dumps(wire, separators=(',', ':'), ensure_ascii=False).encode()
    if len(payload) > MAX_STATE:
        wire.pop('catalog', None)
        wire.pop('windows', None)
        wire['error'] = 'The application list is too large.'
        payload = json.dumps(wire).encode()
    return payload, icons


def _fit(w, h, width, height):
    # Prefer a pixel-for-pixel copy. Even a slight upscale switches the
    # compositor from a direct blit to filtering all the glyph edges.
    if w <= width and h <= height:
        return w, h
    if width * h <= height * w:
        return width, h * width // (2 * w) * 2
    return w * height // (2 * h) * 2, height


def _app_row(width, height, fitted, source):
    """Use the largest remaining gap for the desktop."""
    # Shortest first: at each right edge the whole strip below is empty.
    rects = {}
    x = 0
    desktop = (0, 0, 0, 0)
    for i, (w, h) in sorted(fitted.items(), key=lambda item: item[1][1]):
        if not w or not h:
            return None
        rects[i] = (x, 0, w, h)
        x += w
        dw, dh = _fit(*source, x, height - h)
        if dw > desktop[2]:
            desktop = (0, h, dw, dh)
    dw, dh = _fit(*source, width - x, height)
    if dw > desktop[2]:
        desktop = (x, 0, dw, dh)
    # Never turn the interactive desktop into a sliver to fit one more app.
    if desktop[2] * 4 < source[0] or desktop[3] * 4 < source[1]:
        return None
    rects[0] = desktop
    return rects


def _beside_desktop(width, height, sizes, desktop):
    """Stack the apps in a column beside a reserved desktop."""
    dw, dh = desktop
    available = width - dw
    fitted = {i: _fit(w, h, available, height) for i, (w, h) in sizes.items()}
    total = sum(h for _, h in fitted.values())
    rects = {0: (0, 0, dw, dh)}
    y = 0
    for i, (w, h) in fitted.items():
        if total > height:
            w, h = _fit(*sizes[i], available, h * height // (2 * total) * 2)
        if not w or not h:
            return None
        rects[i] = (dw, y, w, h)
        y += h
    return rects


def pack(width, height, sizes, desktop=None):
    """Keep the desktop and apps legible in even, disjoint NV12 crops."""
    if len(sizes) > MAX_APPS:
        raise ValueError('Put a window away before opening another.')
    if not sizes:
        # The deployed plugin requires a full canvas for a single tile.
        # The receiver uses desktopSize to undo any aspect change.
        return {0: (0, 0, width, height)}
    desktop = desktop or (width, height)
    sources = {0: desktop, **sizes}
    requested = {i: w * h for i, (w, h) in sizes.items()}
    total_area = sum(requested.values())

    def quality(rects):
        # Compare pixel density, not raw area. Equal cells can discard nearly
        # every pixel of the window the user just enlarged.
        areas = {i: rects[i][2] * rects[i][3] for i in sizes}
        worst = min(area / requested[i] for i, area in areas.items())
        dw, dh = rects[0][2:]
        # Below half resolution a desktop glyph loses more than three of
        # every four pixels. Count that shortfall alongside app density.
        worst = min(worst, (2 * dw / desktop[0]) ** 2)
        # Reward exact fits without squeezing neighbors into tiny slivers.
        app_pixels = sum(areas.values())
        native = sum(area for i, area in areas.items() if area == requested[i]) / 2
        if (dw, dh) == desktop:
            native += min(dw * dh, 2 * app_pixels)
        return app_pixels + worst * total_area + dw * dh + native * min(1, 4 * worst)

    # Keep exact-size windows when the others can absorb the overrun.
    fitted = {i: _fit(w, h, width, height) for i, (w, h) in sizes.items()}
    total = sum(w for w, _ in fitted.values())
    if total > width:
        native = sum(w for i, (w, h) in fitted.items() if (w, h) == sizes[i])
        if native < width:
            for i, (w, h) in fitted.items():
                if (w, h) != sizes[i]:
                    available = w * (width - native) // (2 * (total - native)) * 2
                    fitted[i] = _fit(*sizes[i], available, height)
        else:
            fitted = {}
    best = _app_row(width, height, fitted, desktop) if fitted else None
    score = quality(best) if best else -1

    # Try proportional widths with either a gap under a short neighbor
    # or a dedicated desktop strip.
    total_width = sum(w for w, _ in sizes.values())
    for limit in (height, height * 3 // 8 * 2, height // 4 * 2):
        row = _app_row(width, height, {
            i: _fit(w, h, width * w // (2 * total_width) * 2, limit)
            for i, (w, h) in sizes.items()
        }, desktop)
        if row and (candidate := quality(row)) > score:
            best, score = row, candidate

    for reserve in (desktop, _fit(*desktop, width // 4 * 2, height // 4 * 2)):
        if 0 < reserve[0] < width and 0 < reserve[1] <= height:
            column = _beside_desktop(width, height, sizes, reserve)
            if column and (candidate := quality(column)) > score:
                best, score = column, candidate
            # With two apps, use the empty corner under the desktop for
            # one of them so the taller neighbor can use the full height.
            if len(sizes) == 2:
                dw, dh = reserve
                for i, j in (tuple(sizes), tuple(reversed(sizes))):
                    w, h = _fit(*sizes[i], dw, height - dh)
                    a, b = _fit(*sizes[j], width - dw, height)
                    if min(w, h, a, b) > 0:
                        split = {0: (0, 0, dw, dh), i: (0, dh, w, h), j: (dw, 0, a, b)}
                        if (candidate := quality(split)) > score:
                            best, score = split, candidate
    for cols in range(1, len(sources) + 1):
        rows = (len(sources) + cols - 1) // cols
        cw, ch = width // (2 * cols) * 2, height // (2 * rows) * 2
        rects = {}
        for i, (identifier, (w, h)) in enumerate(sources.items()):
            x, y = i % cols * cw, i // cols * ch
            rw, rh = _fit(w, h, cw, ch)
            if not rw or not rh:
                break
            rects[identifier] = (x + (cw - rw) // 4 * 2, y + (ch - rh) // 4 * 2, rw, rh)
        if len(rects) != len(sources):
            continue
        candidate = quality(rects)
        if candidate > score:
            best, score = rects, candidate
    if not best:
        raise ValueError('This stream is too small for the selected windows.')
    return best


def compositor(request):
    # Use the same process that created the display; the plugin checks SO_PEERCRED.
    ipc = Path(os.environ['XDG_RUNTIME_DIR']) / 'hypr' / os.environ['HYPRLAND_INSTANCE_SIGNATURE'] / '.socket.sock'
    try:
        with socket.socket(socket.AF_UNIX) as control:
            connect_hyprland(control, str(ipc), 3)
            control.sendall(('/' + request).encode('ascii'))
            return control.recv(1024).decode(errors='replace').strip()
    except OSError as exc:
        raise RuntimeError('Hyprland is unavailable.') from exc


class Atlas:
    def __init__(self, output, width, height, desktop=None):
        self.output = output
        self.desktop = desktop
        self.width, self.height = width, height
        self.epoch = 0
        self.rects = pack(width, height, {})

    def plan(self, sizes, desktop=None):
        return pack(self.width, self.height, sizes, desktop or self.desktop)

    def apply(self, rects):
        if self.epoch == 65535:
            raise RuntimeError('Reconnect to start a new spatial session.')
        epoch = self.epoch + 1
        fields = ['screenferry:layout1', self.output, epoch, *rects[0]]
        for identifier, rect in rects.items():
            if identifier:
                fields.extend((identifier, *rect))
        result = compositor(' '.join(map(str, fields)))
        if result != 'ok':
            raise RuntimeError(result or 'The compositor rejected this layout.')
        self.rects, self.epoch = rects, epoch
        return epoch

    def state(self, snapshot, palette, error):
        state = dict(snapshot, desktop=self.rects[0], epoch=self.epoch, palette=palette,
                     apps=[dict(app, rect=self.rects[app['id']]) for app in snapshot['apps']])
        if error:
            state['error'] = error
        return state


class AppPointer:
    """One physical seat. Switching outputs closes the old virtual pointer, releasing buttons."""
    def __init__(self, atlas, fleet=None):
        self.atlas = atlas
        self.fleet = fleet
        self.channel = None
        self.target = None
        self.process = None

    def close(self):
        if self.channel is not None:
            self.channel.close()
            self.target = self.channel = None
        if self.process:
            with contextlib.suppress(OSError):
                self.process.stdin.close()
            try:
                self.process.wait(0.3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.target = self.process = None

    def send(self, workspace, message):
        _, identifier, epoch, length = struct.unpack_from('>BHHH', message)
        if length != 7 or len(message) != 14 or message[7] not in (0, 1, 2, 3, 4, 8, 9, 10):
            raise ValueError('Invalid app input.')
        if epoch != self.atlas.epoch or not identifier or identifier not in self.atlas.rects:
            return  # A late pinch cannot cross a resize, put-away or reused slot.
        if self.fleet and (not self.fleet.trackpad or not self.fleet.current()):
            return
        if self.target != identifier:
            if message[7] in (2, 4, 9):
                return
            self.close()
            workspace.focus(identifier)
            output = f'SCREENFERRY-APP-{self.atlas.output[-8:]}-{identifier}'
            if self.fleet:
                from ipad_input import open_channel, BITS
                self.channel = open_channel(os.environ, output, self.fleet.device, self.fleet.generation,
                                            ['trackpad'], spatial_epoch=epoch)
                try:
                    self.channel.sendall(struct.pack('>BHHH', 19, 0, 0, BITS['trackpad']))
                except OSError:
                    self.close()
                    raise
            else:
                self.process = subprocess.Popen([str(ROOT / 'build/daylight-touch'), output, '1', '1', 'vision'],
                                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, bufsize=0)
            self.target = identifier
        elif message[7] in (1, 8):
            workspace.focus(identifier)
        try:
            if self.fleet:
                if not self.fleet.current():
                    self.close()
                    return
                self.channel.sendall(message[7:])
            else:
                self.process.stdin.write(message[7:])
        except OSError:
            self.close()
            raise


class WorkspaceService:
    """Serialize compositor state and launch requests off the video/feedback threads."""
    def __init__(self, output, width, height, publish, desktop=None, *, fleet=None):
        from spatial_workspace import SpatialWorkspace
        self.fleet = fleet
        self.atlas = Atlas(output, width, height, desktop)
        self.pointer = AppPointer(self.atlas, fleet)
        self.workspace = SpatialWorkspace(output, self.atlas.plan, self.layout, desktop, fleet=fleet is not None)
        self.publish = publish
        self.inbox = queue.Queue(maxsize=128)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name='spatial-workspace', daemon=True)
        self.thread.start()

    def layout(self, rects, desktop):
        if rects != self.atlas.rects or desktop != self.atlas.desktop:
            self.pointer.close()
            self.atlas.apply(rects)
            self.atlas.desktop = desktop
        return self.atlas.epoch

    def post(self, owner, record):
        # Never block capture on a client flooding requests. Drop the link rather
        # than lose a release, or execute an unbounded backlog of app launches.
        self.inbox.put_nowait((owner, record))

    def current(self):
        if not self.fleet:
            return True
        return (self.fleet.current() and
                compositor(f'screenferry:fleet1 {self.atlas.output} {self.fleet.generation} {self.atlas.epoch}') == 'ok')

    def run(self):
        if not self.fleet:
            from only import layout_changed
        owner = previous = None
        sent_icons = {}
        profile_epoch = 0
        position_requested = False
        # The panel can stay mounted while USB and Wi-Fi replace the socket. Its
        # subscription belongs to the viewer, not the current transport.
        catalog_viewer = None
        palette = 0
        palette_query = 'screenferry:palette1 ' + self.atlas.output
        query = palette_query
        desktop = -1  # Offer the shortcut, but never claim it for an older viewer.
        visibility = 'screenferry:desktop1 ' + self.atlas.output + ' '
        supports_visibility = False
        visibility_viewer = None
        pending_visibility = None
        edge_resistance = pending_edges = None
        next_tick = 0
        try:
            while not self.stopping.is_set():
                error = ''
                try:
                    client, record = self.inbox.get(timeout=max(0, next_tick - time.monotonic()))
                except queue.Empty:
                    client = record = None
                if self.stopping.is_set():
                    break
                try:
                    if self.fleet and ((owner is not None and owner.closed) or not self.current()):
                        return
                    dirty = False
                    if owner is not None and owner.closed:
                        self.pointer.close()
                        owner = previous = None
                        if query != palette_query:
                            query = palette_query
                            compositor(query)
                    if client is not None and not client.closed:
                        if record is None:
                            self.pointer.close()
                            owner, previous = client, None
                            sent_icons = {}
                            # A new viewer defaults to a reachable Desktop.
                            # Keep the boundary intact across USB/Wi-Fi handoff.
                            if visibility_viewer is None or client.path != visibility_viewer:
                                supports_visibility = False
                                pending_visibility = True
                                edge_resistance = None
                                pending_edges = None if self.fleet else False
                                visibility_viewer = client.path
                            if client.path != catalog_viewer:
                                catalog_viewer = None
                            desktop = -1
                            query = palette_query
                            next_tick = 0
                            dirty = True
                        elif client is owner:
                            if record[0] == 15:
                                self.pointer.send(self.workspace, record)
                            else:
                                request = json.loads(record[7:].decode('utf-8'))
                                if not isinstance(request, dict) or not isinstance(request.get('op'), str):
                                    raise ValueError('Invalid workspace request.')
                                op = request['op']
                                if self.fleet and (op in ('shortcuts', 'edgeResistance') or
                                                   (op in ('palette', 'refresh', 'hide') and request.keys() != {'op'})):
                                    raise ValueError('Unsupported fleet control.')
                                if op == 'shortcuts':
                                    from discovery import setting
                                    launcher = setting('desktop-shortcut', owner.path.stem)
                                    query = 'screenferry:shortcuts1 ' + self.atlas.output
                                    if launcher and launcher.isascii() and launcher.isprintable():
                                        query += ' ' + launcher
                                    desktop = 0
                                    next_tick = 0
                                elif op == 'desktopVisibility':
                                    if (not supports_visibility or request.keys() != {'op', 'visible'}
                                            or type(request['visible']) is not bool):
                                        raise ValueError('Invalid desktop visibility.')
                                    pending_visibility = request['visible']
                                    next_tick = 0
                                elif op == 'edgeResistance':
                                    if (edge_resistance is None or request.keys() != {'op', 'enabled'}
                                            or type(request['enabled']) is not bool):
                                        raise ValueError('Invalid edge resistance.')
                                    pending_edges = request['enabled']
                                    next_tick = 0
                                elif op in ('palette', 'refresh', 'hide'):
                                    catalog_viewer = None if op == 'hide' else owner.path
                                else:
                                    self.workspace.command(request)
                                    if op in ('bring', 'launch'):
                                        # A successful picker action must also
                                        # publish the updated desktop list.
                                        catalog_viewer = owner.path
                                    elif op == 'arrange':
                                        position_requested = True
                                previous = None
                                dirty = True
                    if time.monotonic() >= next_tick:
                        next_tick = time.monotonic() + 0.2
                        if owner is not None:
                            if pending_visibility is not None:
                                visible, pending_visibility = pending_visibility, None
                                try:
                                    result = compositor(visibility + str(int(visible)))
                                except CompositorBusy:
                                    # Only connect failed: no command reached Hyprland.
                                    pending_visibility = visible
                                    continue
                                if supports_visibility and result != 'ok':
                                    raise RuntimeError('Could not update Desktop pointer access.')
                                supports_visibility = result == 'ok'
                                if not self.fleet:
                                    self.workspace.set_desktop_visible(visible or not supports_visibility)
                            try:
                                if pending_edges is not None:
                                    result = compositor(f'screenferry:edges1 {self.atlas.output} {int(pending_edges)}')
                                    enabled, pending_edges = pending_edges, None
                                    if result == 'ok':
                                        edge_resistance = enabled
                                    elif edge_resistance is not None:
                                        raise RuntimeError('Could not change edge resistance.')
                                # Even the original palette query binds Super+P.
                                count = '0' if self.fleet else compositor(query)
                                if query != palette_query:
                                    parts = count.split()
                                    if len(parts) == 2 and all(n.isdecimal() for n in parts):
                                        count, desktop = parts[0], int(parts[1])
                                    else:
                                        # The original v2 plugin only supports Super+P.
                                        query = palette_query
                                        count = compositor(query)
                                if count.isdecimal() and int(count) > palette:
                                    palette = int(count)
                                    catalog_viewer = owner.path
                                self.workspace.tick()
                            except CompositorBusy:
                                # Only defer observations, never replay user actions.
                                continue
                            dirty = True
                except (ValueError, KeyError, TypeError, RecursionError):
                    error = 'Invalid workspace request.'
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    error = str(exc)[:240]
                if owner is None or not (dirty or error):
                    continue
                try:
                    snapshot = self.workspace.snapshot(catalog_viewer is not None)
                    state = self.atlas.state(snapshot, palette, error)
                    state['focusDesktop'] = 0 if self.fleet else desktop
                    if supports_visibility:
                        state['supportsDesktopVisibility'] = True
                    if edge_resistance is not None:
                        state['edgeResistance'] = edge_resistance
                    # The sender owns the temporary monitor profile. Notify
                    # after app creation, removal, resize or a settled move,
                    # never in response to an external display change.
                    if not self.fleet and (profile_epoch != self.atlas.epoch or position_requested):
                        layout_changed(self.atlas.output)
                        profile_epoch = self.atlas.epoch
                        position_requested = False
                    if state == previous and record is None:
                        continue
                    if not self.current():
                        return
                    payload, sent_icons = _workspace_payload(state, sent_icons if owner.workspace_state is None else {})
                    self.publish(owner, struct.pack('>IQ', len(payload), 5) + payload)
                    previous = state
                except CompositorBusy:
                    # Keep the last published epoch until the next complete poll.
                    continue
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    # Losing the compositor must not leave a live, stale layout.
                    raise RuntimeError('Unable to publish the spatial layout') from exc
        finally:
            self.pointer.close()
            self.workspace.close()

    def close(self):
        self.stopping.set()
        self.thread.join()
