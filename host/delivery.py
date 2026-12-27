"""Fan out reference-dependent pictures, replaceable cursor state and feedback."""
import contextlib
import json
import os
import queue
import re
import signal
import socket
import struct
import threading
import time

from adaptive import Feedback, Pacer

HEARTBEAT = bytes(12)
IDLE_INTERVAL = 3


class Viewer(queue.Queue):
    def __init__(self):
        super().__init__(maxsize=12)
        self.heartbeat = False
        self.closed = False
        self.resync = False  # overflowed; owes an IDR request once it can send
        self.flow = None
        self.path = None
        self.cursor = {}
        self.workspace_state = None
        self.awaiting_state = False
        self.window = None
        self.app_notice = None
        self.app_reply = None


class Fanout:
    def __init__(self, header, fps=60, bitrate=0, directory=None):
        self.header = header
        self.fps = fps
        self.maximum = self.requested = bitrate
        self.directory = directory
        self.lock = threading.Condition()
        self.viewers = {}
        self.last_active = time.monotonic()
        self.started = False
        self.recorder = None
        self.metrics = {}
        self.cursor = {}
        self.workspace = None
        self.owner = None
        self.tablet = None
        self.paused = False

    def workspace_state(self, owner, packet):
        with self.lock:
            if owner is self.owner and not owner.closed:
                owner.workspace_state = packet
                owner.awaiting_state = False
                self.lock.notify_all()

    def take_window(self):
        # Never resize a shared capture. Requests belong to the connection
        # that made them, not the next receiver after a link handoff.
        with self.lock:
            if len(self.viewers) == 1:
                viewer = next(iter(self.viewers))
                if not viewer.closed and viewer.window:
                    size, viewer.window = viewer.window, None
                    return size
        return None

    def request_keyframe(self):
        # Never signal an encoder before it has installed its handlers.
        if self.recorder:
            self.recorder.send_signal(signal.SIGUSR1)

    def set_rate(self):
        # One struggling mirror must not reduce another viewer's picture quality.
        target = max((q.flow.rate if q.flow else self.maximum for q in self.viewers),
                     default=self.maximum)
        if self.recorder and self.recorder.stdin and target != self.requested:
            with contextlib.suppress(OSError):
                self.recorder.stdin.write(f'B {target}\n'.encode())
                self.recorder.stdin.flush()
                self.requested = target

    def feedback(self, conn, q):
        # No control data is required from pre-v6 clients. Do not consume
        # upstream input here: the sender relays just the feedback records.
        data = bytearray()
        try:
            while not q.closed:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                data.extend(chunk)
                with self.lock:
                    if not q.heartbeat:
                        if data[0] in (ord('V'), ord('W')):
                            if len(data) < 17:
                                continue
                            key = bytes(data[1:17])
                            if not re.fullmatch(b'[a-f0-9]{16}', key):
                                return
                            if data[0] == ord('W'):
                                if not self.workspace:
                                    return
                                fleet = getattr(self.workspace, 'fleet', None)
                                if fleet:
                                    if key != fleet.device.encode('ascii') or self.owner or not fleet.current():
                                        return
                                    q.awaiting_state = True
                                if self.owner:
                                    self.owner.closed = True
                                self.owner = q
                            elif self.workspace:
                                return
                            self.measure(q, key)
                            if q is self.owner:
                                self.workspace.post(q, None)
                            del data[:17]
                        elif data[0] == ord('A') and self.tablet:
                            self.tablet.attach(q)
                            del data[:1]
                        elif data[0] == ord('H'):
                            del data[:1]
                        else:
                            return
                        q.heartbeat = True
                    while len(data) >= 7:
                        if data[0] == ord('V') and not q.flow and not self.workspace:
                            # A receiver that opted into acknowledgements after joining.
                            if len(data) < 17:
                                break
                            key = bytes(data[1:17])
                            if not re.fullmatch(b'[a-f0-9]{16}', key):
                                return
                            self.measure(q, key)
                            del data[:17]
                            continue
                        if data[0] == 5:
                            _, w, h, op = struct.unpack_from(">BHHH", data)
                            if op == 2 and 320 <= w <= 16384 and 240 <= h <= 16384:
                                q.window = w, h
                            elif op == 3 and self.tablet:
                                self.tablet.probe(q)
                            del data[:7]
                            continue
                        if self.tablet and data[0] == 16:
                            n = int.from_bytes(data[5:7], 'big')
                            if not 0 < n <= 4096:
                                return
                            if len(data) < 7 + n:
                                break
                            self.tablet.post(q, bytes(data[7:7+n]))
                            del data[:7+n]
                            continue
                        if q is self.owner and data[0] in (14, 15):
                            n = int.from_bytes(data[5:7], 'big')
                            if not 0 < n <= 4096 or (data[0] == 15 and n != 7):
                                return
                            if len(data) < 7 + n:
                                break
                            self.workspace.post(q, bytes(data[:7+n]))
                            del data[:7+n]
                            continue
                        if not q.flow or data[0] not in (12, 13):
                            return
                        q.flow.receive(*struct.unpack_from('>BIH', data), time.monotonic())
                        del data[:7]
                    self.lock.notify_all()
        except (OSError, queue.Full):
            pass
        finally:
            with self.lock:
                q.closed = True
                if self.owner is q:
                    self.owner = None
                self.lock.notify_all()

    def measure(self, q, key):
        q.flow = Feedback(self.fps, self.maximum, time.monotonic())
        q.path = self.directory / (key.decode() + '.flow')

    def serve(self, conn):
        pending = Viewer()
        with self.lock:
            self.viewers[pending] = False
            pending.cursor.update(self.cursor)
            self.started = True
        try:
            self.request_keyframe()
            with conn:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 128 * 1024)
                conn.settimeout(2)
                conn.sendall(self.header)
                threading.Thread(target=self.feedback, args=(conn, pending), daemon=True).start()
                self.send(conn, pending)
        except OSError:
            pass
        finally:
            with self.lock:
                pending.closed = True
                self.viewers.pop(pending, None)
                self.last_active = time.monotonic()
                self.set_rate()

    def send(self, conn, q):
        last = time.monotonic()
        pacer = Pacer()
        while True:
            with self.lock:
                if q.closed:
                    return
                now = time.monotonic()
                flow = q.flow
                report = flow.sample(now, q.qsize()) if flow else None
                if report:
                    self.set_rate()
                    report.update(timestamp=now, capture=self.metrics, adaptive=bool(self.recorder and self.recorder.stdin))
                ping = flow.ping(now) if flow else None
                cursor = tuple(q.cursor.values())
                q.cursor.clear()
                state = q.workspace_state
                q.workspace_state = None
                notice, reply = q.app_notice, q.app_reply
                q.app_notice = q.app_reply = None
                frame = None
                resync = False
                ready = (not self.workspace or (self.owner is q and not q.awaiting_state)) and not (flow and flow.blocked(now))
                if ready and not q.empty():
                    frame = q.get_nowait()
                    if flow:
                        pts = struct.unpack_from('>Q', frame, 4)[0] & ((1 << 48) - 1)
                        if self.recorder and self.recorder.stdin and now - pts / 1e6 > .2:
                            # A single stale delta can survive the count limit
                            # on a quiet desktop. Replace its whole chain.
                            flow.drops += 1 + q.qsize()
                            self.discard(q)
                            q.resync = True
                            frame = None
                        else:
                            flow.sent(pts, now, size=len(frame))
                elif q.heartbeat and now - last >= IDLE_INTERVAL:
                    frame = HEARTBEAT
                if ready and q.resync:
                    # An IDR is shared by every viewer and costs them all. Ask only
                    # when this one can take it, at the pace it actually drains.
                    resync, q.resync = True, False
                if not (cursor or frame or ping or report or state or notice or reply or resync):
                    wait = 0.05 if flow else IDLE_INTERVAL
                    self.lock.wait(wait)
                    continue
            if resync:
                self.request_keyframe()
            if report:
                tmp = q.path.with_suffix(f'.{os.getpid()}.{id(q)}.tmp')
                tmp.write_text(json.dumps(report))
                tmp.replace(q.path)
            if state:
                conn.sendall(state)
            if notice:
                conn.sendall(notice)
            if reply:
                conn.sendall(reply)
            if ping:
                conn.sendall(ping)
            for packet in cursor:
                conn.sendall(packet)
            if frame:
                rate = flow.rate if flow else self.maximum
                if rate and frame is not HEARTBEAT:
                    for delay, part in pacer.chunks(frame, rate, time.monotonic):
                        if delay:
                            time.sleep(delay)
                        if q.closed:
                            return
                        conn.sendall(part)
                else:
                    conn.sendall(frame)
                last = time.monotonic()

    def position(self, payload):
        # Shape before position, even after coalescing or joining an idle desktop.
        kind = 'shape' if payload[0] == 2 else 'position'
        packet = struct.pack('>IQ', len(payload), 3) + payload
        with self.lock:
            self.cursor[kind] = packet
            for q in self.viewers:
                q.cursor[kind] = packet
            self.lock.notify_all()

    def reset(self):
        with self.lock:
            self.metrics = {}
            self.requested = self.maximum
            if self.cursor:
                self.position(b'\0')
                self.cursor.clear()
            for q in self.viewers:
                self.discard(q)

    def discard(self, q):
        while not q.empty():
            q.get_nowait()
        self.viewers[q] = False
        q.resync = False

    def publish(self, frame, random_access):
        with self.lock:
            if self.paused:
                return
            for q in self.viewers:
                flow = getattr(q, 'flow', None)
                if q.full() or (flow and q.qsize() >= flow.window):
                    if flow:
                        flow.drops += q.qsize()
                    self.discard(q)
                    q.resync = not random_access
                if random_access:
                    self.viewers[q] = True
                    q.resync = False
                if self.viewers[q]:
                    q.put_nowait(frame)
                elif flow:
                    flow.drops += 1
            self.lock.notify_all()
