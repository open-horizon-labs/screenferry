"""Per-viewer delivery control. All timestamps originate on the host."""
from collections import deque
import math
import struct


class Feedback:
    # A rendered ACK covers any older pictures the display link superseded.
    # It measures time to Metal completion and back, not photon latency.
    def __init__(self, fps, maximum, now):
        self.fps = fps
        self.maximum = self.rate = maximum
        self.window = 4
        self.outstanding = deque(maxlen=128)
        self.pings = {}
        self.rtt = self.jitter = self.floor = self.probe_min = None
        self.ages = []
        self.decodes = []
        self.peak = self.drops = 0
        self.last_ping = now - 1
        self.last_pong = now
        self.start = now
        self.last_send = now
        self.bad = self.good = 0

    def ping(self, now):
        if now - self.last_ping < 0.5:
            return None
        self.last_ping = now
        token = int(now * 1e6) & 0xffffffff
        self.pings = {k: t for k, t in self.pings.items() if now - t < 5}
        self.pings[token] = now
        return struct.pack('>IQI', 4, 4, token)

    def budget(self):
        # Bound outstanding work by propagation delay, not by congestion delay.
        # Otherwise queue growth would reward itself with a larger window.
        # Cover up to 500 ms: a fixed frame count would starve a long, fast
        # path and report that as congestion, which less bitrate cannot fix.
        return 2 + math.ceil(min(self.floor or 0, 500) * self.fps / 1000)

    def sent(self, pts, now, *, ready=None):
        # A remote encoder's clock is unrelated to the relay's. In that case
        # use the local arrival time for age and keep the PTS only as a tag.
        self.outstanding.append((pts & 0xffffffff, pts / 1e6 if ready is None else ready))
        self.last_send = now

    def blocked(self, now):
        # Allow a probe even after a decoder drop or a lost acknowledgement.
        return len(self.outstanding) >= self.window and now - self.last_send < 0.20

    def receive(self, op, token, decode, now):
        if op == 12:
            sent = self.pings.pop(token, None)
            if sent is None:
                return
            self.last_pong = now
            rtt = (now - sent) * 1000
            self.probe_min = rtt if self.probe_min is None else min(self.probe_min, rtt)
            if self.rtt is None:
                self.rtt = self.floor = rtt
                self.jitter = 0
                # Don't count the pre-measurement window as congestion.
                self.window = max(self.window, self.budget())
            else:
                self.jitter += (abs(rtt - self.rtt) - self.jitter) / 4
                self.rtt += (rtt - self.rtt) / 4
                self.floor = min(self.floor, rtt)
        elif op == 13:
            for index, (frame, ready) in enumerate(self.outstanding):
                if frame == token:
                    self.ages.append((now - ready) * 1000)
                    self.decodes.append(decode / 1000)
                    for _ in range(index + 1):
                        self.outstanding.popleft()
                    break

    def sample(self, now, depth):
        self.peak = max(self.peak, depth)
        if now - self.start < 1:
            return None
        self.start = now
        # Keep the smoothed RTT for diagnostics. Only back off for delays
        # that persisted through this interval, not last interval's backlog.
        rtt = self.probe_min or 0
        self.probe_min = None
        base = self.floor or 0
        interval = 1000 / self.fps
        budget = self.budget()
        self.ages.sort()
        age = self.ages[int(0.95 * len(self.ages))] if self.ages else None
        decode = sum(self.decodes) / len(self.decodes) if self.decodes else None
        # Keep p95 for diagnostics. A single slow resize IDR (or an idle
        # heartbeat) isn't a backlog. Back off when late frames persist.
        late = (len(self.ages) >= 4 and
                self.ages[3 * (len(self.ages) - 1) // 4] > base + 3 * interval)
        busy = bool(self.ages or self.peak or self.outstanding)
        pressure = (self.drops or late or (busy and rtt > base + max(20, interval * 1.5)) or
                    (decode is not None and decode > interval))
        if pressure:
            self.good = 0
            self.bad += 1
            self.window = max(2, budget - 1)
            if self.bad >= 2 or self.drops:
                self.rate = max(self.maximum // 4, int(self.rate * 0.8))
                self.bad = 0
        elif self.ages:
            self.bad = 0
            self.window = budget
            self.good += 1
            if self.good >= 3:
                self.rate = min(self.maximum, self.rate + self.maximum // 10)
                self.good = 0
        result = dict(rtt_ms=self.rtt, jitter_ms=self.jitter, age_ms=age, decode_ms=decode,
                      queue=self.peak, inflight=len(self.outstanding), window=self.window,
                      drops=self.drops, target_bps=self.rate)
        self.ages.clear()
        self.decodes.clear()
        self.peak = self.drops = 0
        return result
