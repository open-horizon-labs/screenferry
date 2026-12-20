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

ROOT = Path(__file__).resolve().parents[1]
MAX_APPS = 8
MAX_STATE = 512 * 1024


def pack(width, height, sizes):
    """Choose a grid by usable pixels, keeping an even NV12 crop per surface."""
    if len(sizes) > MAX_APPS:
        raise ValueError('Put a window away before opening another.')
    if not sizes:
        return {0: (0, 0, width, height)}
    sources = {0: (width, height), **sizes}
    best, score = None, -1
    for cols in range(1, len(sources) + 1):
        rows = (len(sources) + cols - 1) // cols
        cw, ch = width // (2 * cols) * 2, height // (2 * rows) * 2
        rects = {}
        for i, (identifier, (w, h)) in enumerate(sources.items()):
            scale = min(cw / w, ch / h)
            x, y = i % cols * cw, i // cols * ch
            rw, rh = int(w * scale / 2) * 2, int(h * scale / 2) * 2
            if not rw or not rh:
                break
            rects[identifier] = (x + (cw - rw) // 4 * 2, y + (ch - rh) // 4 * 2, rw, rh)
        if len(rects) != len(sources):
            continue
        areas = [r[2] * r[3] for r in rects.values()]
        quality = sum(areas) + min(areas) * len(areas)
        if quality > score:
            best, score = rects, quality
    if not best:
        raise ValueError('This stream is too small for the selected windows.')
    return best


def compositor(request):
    # Use the same process that created the display; the plugin checks SO_PEERCRED.
    ipc = Path(os.environ['XDG_RUNTIME_DIR']) / 'hypr' / os.environ['HYPRLAND_INSTANCE_SIGNATURE'] / '.socket.sock'
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(3)
        control.connect(str(ipc))
        control.sendall(('/' + request).encode('ascii'))
        return control.recv(1024).decode(errors='replace').strip()


class Atlas:
    def __init__(self, output, width, height):
        self.output = output
        self.width, self.height = width, height
        self.epoch = 0
        self.rects = pack(width, height, {})

    def layout(self, sizes):
        rects = pack(self.width, self.height, sizes)
        if self.epoch == 65535:
            raise RuntimeError('Reconnect to start a new spatial session.')
        epoch = self.epoch + 1
        fields = ['screenferry:layout1', self.output, epoch, *rects[0]]
        for identifier in sizes:
            fields.extend((identifier, *rects[identifier]))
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
    def __init__(self, atlas):
        self.atlas = atlas
        self.target = None
        self.process = None

    def close(self):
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
        if self.target != identifier:
            if message[7] in (2, 4, 9):
                return
            self.close()
            workspace.focus(identifier)
            output = f'SCREENFERRY-APP-{self.atlas.output[-8:]}-{identifier}'
            self.process = subprocess.Popen([str(ROOT / 'build/daylight-touch'), output, '1', '1', 'vision'],
                                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, bufsize=0)
            self.target = identifier
        elif message[7] in (1, 8):
            workspace.focus(identifier)
        try:
            self.process.stdin.write(message[7:])
        except OSError:
            self.close()
            raise


class WorkspaceService:
    """Serialize compositor state and launch requests off the video/feedback threads."""
    def __init__(self, output, width, height, publish):
        from spatial_workspace import SpatialWorkspace
        self.atlas = Atlas(output, width, height)
        self.pointer = AppPointer(self.atlas)
        self.workspace = SpatialWorkspace(output, self.layout)
        self.publish = publish
        self.inbox = queue.Queue(maxsize=128)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name='spatial-workspace', daemon=True)
        self.thread.start()

    def layout(self, sizes):
        self.pointer.close()
        return self.atlas.layout(sizes)

    def post(self, owner, record):
        # Never block capture on a client flooding requests. Drop the link rather
        # than lose a release, or execute an unbounded backlog of app launches.
        self.inbox.put_nowait((owner, record))

    def run(self):
        owner = previous = None
        catalog = False
        palette = 0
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
                if owner is not None and owner.closed:
                    self.pointer.close()
                    owner = previous = None
                    catalog = False
                try:
                    dirty = False
                    if client is not None and not client.closed:
                        if record is None:
                            self.pointer.close()
                            owner, previous, catalog = client, None, False
                            dirty = True
                        elif client is owner:
                            if record[0] == 15:
                                self.pointer.send(self.workspace, record)
                            else:
                                request = json.loads(record[7:].decode('utf-8'))
                                if not isinstance(request, dict) or not isinstance(request.get('op'), str):
                                    raise ValueError('Invalid workspace request.')
                                op = request['op']
                                if op in ('palette', 'refresh', 'hide'):
                                    catalog = op != 'hide'
                                else:
                                    self.workspace.command(request)
                                previous = None
                                dirty = True
                    if time.monotonic() >= next_tick:
                        next_tick = time.monotonic() + 0.2
                        if owner is not None:
                            count = compositor('screenferry:palette1 ' + self.atlas.output)
                            if count.isdecimal() and int(count) > palette:
                                palette = int(count)
                                catalog = True
                            self.workspace.tick()
                            dirty = True
                except (ValueError, KeyError, TypeError, RecursionError):
                    error = 'Invalid workspace request.'
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    error = str(exc)[:240]
                if owner is None or not (dirty or error):
                    continue
                try:
                    snapshot = self.workspace.snapshot(catalog)
                    state = self.atlas.state(snapshot, palette, error)
                    if state == previous:
                        continue
                    payload = json.dumps(state, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
                    if len(payload) > MAX_STATE:
                        state.pop('catalog', None)
                        state.pop('windows', None)
                        state['error'] = 'The application list is too large.'
                        payload = json.dumps(state).encode()
                    self.publish(owner, struct.pack('>IQ', len(payload), 5) + payload)
                    previous = state
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    # Losing the compositor must not leave a live, stale layout.
                    raise RuntimeError('Unable to publish the spatial layout') from exc
        finally:
            self.pointer.close()
            self.workspace.close()

    def close(self):
        self.stopping.set()
        self.thread.join()
