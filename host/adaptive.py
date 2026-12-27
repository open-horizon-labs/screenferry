"""Per-viewer delivery control. All timestamps originate on the host."""
from collections import deque
import math
import struct


class Pacer:
    """One video byte clock per viewer, shared by successive DCS records.

    Leave the independent audio and input lanes room between writes, including
    inside an IDR. Idle time and blocked writes never earn burst credit.
    """
    def __init__(self):
        self.next = 0.

    def chunks(self, data, bps, clock):
        # About 5 ms of video, up to one TLS record. Don't copy large pictures.
        quantum = min(16384, max(512, bps // 1600))
        view = memoryview(data) if len(data) > quantum else data
        for offset in range(0, len(view), quantum):
            part = view[offset:offset + quantum]
            now = clock()
            yield max(0., self.next - now), part
            # Absorb sub-millisecond timer rounding, not a scheduler stall.
            self.next = max(self.next, now, clock() - .001) + len(part) * 8 / bps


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
        self.delivered = 0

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

    def sent(self, pts, now, *, ready=None, size=0):
        # A remote encoder's clock is unrelated to the relay's. In that case
        # use the local arrival time for age and keep the PTS only as a tag.
        self.outstanding.append((pts & 0xffffffff, pts / 1e6 if ready is None else ready, now, size))
        self.last_send = now

    def retry_in(self, now):
        # An occasional probe repairs a lost ACK. Back off if the receiver
        # keeps answering pings but doesn't present any new pictures.
        excess = len(self.outstanding) - self.window
        if excess < 0:
            return 0.
        return max(0., self.last_send + min(1., .2 * (excess + 1)) - now)

    def blocked(self, now):
        return self.retry_in(now) > 0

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
            for index, (frame, ready, _, _) in enumerate(self.outstanding):
                if frame == token:
                    self.ages.append((now - ready) * 1000)
                    self.decodes.append(decode / 1000)
                    for _ in range(index + 1):
                        self.delivered += self.outstanding.popleft()[3]
                    break

    def sample(self, now, depth):
        self.peak = max(self.peak, depth)
        elapsed = now - self.start
        if elapsed < 1:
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
                self.ages[3 * (len(self.ages) - 1) // 4] > base + max(50, 1.5 * interval))
        stalled = (len(self.outstanding) >= self.window and now - self.last_send < elapsed and
                   now - self.outstanding[0][2] > base / 1000 + .25)
        # A lost last ACK on an otherwise idle desktop isn't persistent
        # traffic. Don't keep reducing the rate for the same old picture.
        busy = bool(self.ages or self.peak or (self.outstanding and now - self.last_send < elapsed))
        pressure = (self.drops or late or stalled or (busy and rtt > base + max(20, interval * 1.5)) or
                    (decode is not None and decode > interval))
        if pressure:
            self.good = 0
            self.bad += 1
            self.window = max(2, budget - 1)
            # Count bytes covered by *matched cumulative* render ACKs. A
            # sudden bottleneck should not take many seconds of 20% steps
            # to find. Never infer capacity from an idle desktop alone.
            minimum = min(500_000, self.maximum // 4)
            if stalled or late or self.drops > 1:
                delivered = int(self.delivered * 8 / elapsed)
                target = max(self.rate // 8, delivered * 4 // 5) if delivered else self.rate // 2
                self.rate = max(minimum, min(self.rate * 3 // 4, target))
                self.bad = 0
            elif self.bad >= 2 or self.drops:
                self.rate = max(minimum, self.rate * 4 // 5)
                self.bad = 0
        elif self.ages:
            self.bad = 0
            self.window = budget
            self.good += 1
            if len(self.ages) >= 4 or self.good >= 3:
                # Probe every healthy, active interval. Avoid a multi-Mbps
                # jump on a phone link just because the host can do 40 Mbps.
                self.rate = min(self.maximum, self.rate + min(self.maximum // 5, self.rate // 2))
                self.good = 0
        result = dict(rtt_ms=self.rtt, jitter_ms=self.jitter, age_ms=age, decode_ms=decode,
                      queue=self.peak, inflight=len(self.outstanding), window=self.window,
                      drops=self.drops, target_bps=self.rate)
        self.ages.clear()
        self.decodes.clear()
        self.peak = self.drops = self.delivered = 0
        return result
