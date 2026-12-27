import io
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from adaptive import Feedback, Pacer
from broker import fallback, video_frames
from delivery import Fanout, Viewer
from ipad_metrics import reports
from vision import Vision


def picture(left, right):
    return struct.pack('>II', len(left), len(right)) + left + right


def recv(sock):
    n, pts = struct.unpack('>IQ', sock.recv(12, socket.MSG_WAITALL))
    return pts, sock.recv(n, socket.MSG_WAITALL)


class ControlTests(unittest.TestCase):
    def test_idr_and_many_small_frames_leave_audio_room_without_idle_credit(self):
        # FIFO last mile: 1.2 Mbps, 1 Mbps video and one 20 ms audio packet
        # every quantum. One unpaced IDR would block the next 16 packets.
        now = free = audio = 0.
        delays = []

        def enqueue_audio():
            nonlocal free, audio
            while audio <= now:
                delays.append(max(0., free - audio))
                free = max(free, audio) + 200 * 8 / 1_200_000
                audio += .020

        pace = Pacer()
        for n, data in enumerate([bytes(50000)] + [bytes(250)] * 50):
            if n == 1:
                now += 2.  # idle cannot buy a second burst
            sent = 0
            for delay, part in pace.chunks(data, 1_000_000, lambda: now):
                now += delay
                enqueue_audio()
                free = max(free, now) + len(part) * 8 / 1_200_000
                sent += len(part)
                if n == 0 and sent == 25000:
                    now += .3  # blocked writer, then writable again
            self.assertEqual(sent, len(data))
        self.assertLess(max(delays), .010)
        self.assertLess(now, 2.82)  # no over-throttling or double charging
        self.assertGreater(now, 2.78)

    def test_render_loss_capacity_collapse_and_recovery_on_the_same_attachment(self):
        # Reproduce end-to-end ACK times after a 5 -> 1.2 -> 5 Mbps
        # transition. A lost ACK is covered by the next displayed picture.
        f = Feedback(15, 4_000_000, 0.)
        token, = struct.unpack_from('>I', f.ping(0.), 12)
        f.receive(12, token, 0, .040)
        flight, rates = [], []
        free = 0.
        for tick in range(1, 15 * 14 + 1):
            now = tick / 15
            while flight and flight[0][0] <= now:
                at, pts = flight.pop(0)
                if pts % 5:  # 20% render ACK loss
                    f.receive(13, pts, 2000, at)
            if not f.blocked(now):
                capacity = 1_200_000 if 2 <= now < 6 else 5_000_000
                size = f.rate // (8 * 15)
                free = max(now, free) + size * 8 / capacity
                f.sent(tick, now, ready=now, size=size)
                flight.append((free + .040, tick))
            if tick % 15 == 0:
                rates.append(f.sample(now, 0)['target_bps'])
            self.assertLessEqual(len(f.outstanding), 6)
        self.assertEqual(rates[0], f.maximum)
        self.assertLessEqual(min(rates[2:4]), 1_200_000, rates)
        self.assertGreaterEqual(min(rates), 500_000)
        self.assertEqual(rates[-1], f.maximum, rates)

    def test_render_stall_is_not_a_static_desktop_and_unrelated_input_cannot_ack(self):
        f = Feedback(60, 40_000_000, 0.)
        for i in range(4):
            f.sent(i, i / 60, ready=i / 60, size=50000)
        for i in range(1, 31):
            now = i / 10
            f.receive(13, 0xdeadbeef, 1, now)
            if not f.blocked(now):
                f.sent(100 + i, now, ready=now, size=50000)
            f.sample(now, 0)
        self.assertLessEqual(len(f.outstanding), 10)
        self.assertLessEqual(f.rate, 5_000_000)
        f.receive(13, f.outstanding[-1][0], 2000, 3.1)
        self.assertFalse(f.blocked(3.11))
        f.sample(4., 0)
        f.sent(250, 4.1, ready=4.1, size=1000)  # lost final presentation
        prior = f.rate
        for i in range(6, 15):
            token, = struct.unpack_from('>I', f.ping(i), 12)
            f.receive(12, token, 0, i + (.4 if i > 6 else .01))
            f.sample(i + .5, 0)
        self.assertEqual(f.rate, prior)
        self.assertFalse(f.blocked(16.))

    def test_quiet_desktop_replaces_even_one_stale_delta_with_a_fresh_join_point(self):
        hub = Fanout(b'', 60, 8_000_000)
        q = Viewer()
        hub.viewers[q] = True
        q.flow = Feedback(60, hub.maximum, 1.)
        q.flow.last_ping = 1.
        now = 1_000_000
        stale = struct.pack('>IQ', 1, now - 300000) + b'p'
        fresh = struct.pack('>IQ', 1, now) + b'i'
        hub.publish(stale, False)
        hub.recorder = SimpleNamespace(stdin=io.BytesIO(), send_signal=lambda _: hub.publish(fresh, True))
        written = []
        def send(data):
            written.append(data)
            q.closed = True
        with patch('delivery.time.monotonic', return_value=1.):
            hub.send(SimpleNamespace(sendall=send), q)
        self.assertEqual(written, [fresh])

    def test_ipad_resize_is_bounded_coalesced_and_ignored_for_mirrors(self):
        records = b'window 720 1280\nwindow 1080 1920\nwindow 0 50\nwindow 65535 400\n'
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_RUNTIME_DIR=root):
            hub = Fanout(b'hello')
            server, client = socket.socketpair()
            with client:
                worker = threading.Thread(target=hub.serve, args=(server,), daemon=True)
                worker.start()
                client.settimeout(2)
                self.assertEqual(client.recv(5), b'hello')
                client.sendall(b'H')
                reports(io.BytesIO(records), 'test', None, None, None)
                self.assertIsNone(hub.take_window())
                reports(io.BytesIO(records), 'test', None, None, None, window=client)
                with hub.lock:
                    self.assertTrue(hub.lock.wait_for(
                        lambda: any(q.window == (1080, 1920) for q in hub.viewers), timeout=1))
                self.assertEqual(hub.take_window(), (1080, 1920))
                client.shutdown(socket.SHUT_RDWR)
                worker.join(1)
                self.assertFalse(worker.is_alive())

    def test_receiver_is_paced_only_after_it_opts_in(self):
        ack = struct.pack('>BIH', 13, 0x0a0a0a0a, 3000)  # newline bytes in the body
        opt_in = struct.pack('>BIH', 12, 0, 0)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_RUNTIME_DIR=root):
            hub = Fanout(b'hello', 60, 8_000_000, Path(root))
            server, sender = socket.socketpair()
            with sender:
                sender.settimeout(2)
                worker = threading.Thread(target=hub.serve, args=(server,), daemon=True)
                worker.start()
                self.assertEqual(sender.recv(5), b'hello')
                sender.sendall(b'H')

                def relay(data, **channel):
                    reports(io.BytesIO(data), '0123456789abcdef', None, lambda: None, None, **channel)

                relay(b'feedback\n' + ack, viewer=sender)
                # An older receiver never acknowledges, so nothing may hold its frames back.
                for n in range(1, 8):
                    hub.publish(struct.pack('>IQ', 1, 100 + n) + b'x', n == 1)
                    self.assertEqual(recv(sender), (100 + n, b'x'))
                relay(b'feedback\n' + ack + b'feedback\n' + opt_in, viewer=sender)
                tag, token = recv(sender)
                self.assertEqual((tag, len(token)), (4, 4))
                # Window requests keep working on a paced connection.
                relay(b'window 720 1280\n', window=sender)
                with hub.lock:
                    self.assertTrue(hub.lock.wait_for(
                        lambda: any(q.window == (720, 1280) for q in hub.viewers), timeout=1))
                sender.shutdown(socket.SHUT_RDWR)
                worker.join(1)
                self.assertFalse(worker.is_alive())

    def test_skipped_presentations_are_cumulative_across_clock_wrap(self):
        f = Feedback(60, 8_000_000, 4294.)
        for i in range(-2, 2):
            f.sent(2**32 + i, 4294.97)
        self.assertTrue(f.blocked(4294.98))
        self.assertFalse(f.blocked(4295.19))  # permit a probe after a dropped ACK
        f.receive(13, 77, 0, 4294.99)
        self.assertEqual(len(f.outstanding), 4)
        f.receive(13, 0, 3141, 4294.99)
        self.assertEqual(len(f.outstanding), 1)
        sample = f.sample(4295.1, 2)
        self.assertAlmostEqual(sample['age_ms'], 22.704)
        self.assertEqual(sample['decode_ms'], 3.141)

    def test_remote_clock_is_only_a_tag_and_duplicate_pongs_do_not_extend_a_lease(self):
        f = Feedback(60, 40_000_000, 9000.)
        token, = struct.unpack_from('>I', f.ping(9000.), 12)
        f.receive(12, token, 0, 9000.01)
        f.receive(12, token, 0, 9000.9)
        self.assertEqual(f.last_pong, 9000.01)
        f.sent(0x7fff12345678, 9000.5, ready=9000.5)
        f.receive(13, 0x12345678, 1000, 9000.52)
        self.assertAlmostEqual(f.sample(9001., 0)['age_ms'], 20.)

    def test_pressure_reduces_bitrate_then_recovers_without_exceeding_requested(self):
        f = Feedback(60, 8_000_000, 0.)
        # Leave enough healthy intervals to recover in 10% steps every three seconds.
        for n in range(1, 31):
            pts = n * 1_000_000
            f.sent(pts, n)
            f.receive(13, pts, 24000 if n <= 8 else 5000, n + 0.02)
            sample = f.sample(n+0.125, 0)
            if n == 1:
                self.assertEqual(sample['target_bps'], f.maximum)  # one spike is not a trend
            if n == 8:
                self.assertLess(sample['target_bps'], 5_000_000)
        self.assertEqual(f.rate, f.maximum)

    def test_isolated_slow_resize_does_not_ratchet_down_the_rate(self):
        f = Feedback(60, 12_000_000, 0.)
        for n in range(1, 6):
            for i in range(10):
                pts = n * 1_000_000 + i * 50_000
                f.sent(pts, pts / 1e6)
                f.receive(13, pts, 3000, pts / 1e6 + (.100 if i == 9 else .025))
            report = f.sample(n + .75, 1)
            self.assertAlmostEqual(report['age_ms'], 100)
            self.assertEqual(f.rate, f.maximum)

    def test_sustained_late_presentations_and_drops_still_reduce_quality(self):
        f = Feedback(60, 12_000_000, 0.)
        for n in (1, 2):
            for i in range(10):
                pts = n * 1_000_000 + i * 50_000
                f.sent(pts, pts / 1e6)
                f.receive(13, pts, 3000, pts / 1e6 + .080)
            f.sample(n + .75, 1)
        self.assertLess(f.rate, f.maximum)
        before = f.rate
        f.drops = 1
        f.sample(4., 0)
        self.assertLess(f.rate, before)

    def test_long_fast_path_is_not_mistaken_for_congestion(self):
        f = Feedback(60, 12_000_000, 0.)
        token = struct.unpack_from('>I', f.ping(0.), 12)[0]
        f.receive(12, token, 0, .3)
        flight = []
        for n in range(18, 318):
            now = n / 60
            while flight and flight[0] + .3 <= now + 1e-9:
                f.receive(13, int(flight.pop(0) * 1e6), 3000, now)
            self.assertFalse(f.blocked(now), now)
            f.sent(int(now * 1e6), now)
            flight.append(int(now * 1e6) / 1e6)
            f.sample(now, 0)
        self.assertEqual(f.rate, f.maximum)

    def test_recovered_link_does_not_keep_losing_bitrate_to_old_probes(self):
        f = Feedback(60, 12_000_000, 0.)

        def interval(n, delay):
            for offset in (0, .5):
                now = n + offset
                token = struct.unpack_from('>I', f.ping(now), 12)[0]
                f.receive(12, token, 0, now + delay)
            pts = n * 1_000_000 + 800_000
            f.sent(pts, n + .8)
            f.receive(13, pts, 3000, n + .81)
            return f.sample(n + 1, 0)['target_bps']

        initial = interval(0, .005)
        interval(1, .300)
        reduced = interval(2, .300)
        self.assertLess(reduced, initial)
        self.assertEqual(interval(3, .005), reduced)
        self.assertEqual(interval(4, .005), reduced)
        self.assertGreater(interval(5, .005), reduced)
    def test_idle_ping_jitter_does_not_degrade_next_picture(self):
        f = Feedback(60, 12_000_000, 0.)
        for n, delay in enumerate((.005, .250, .250, .250), 1):
            token = struct.unpack_from('>I', f.ping(n), 12)[0]
            f.receive(12, token, 0, n + delay)
            f.sample(n + .5, 0)
        self.assertEqual(f.rate, f.maximum)

    def test_jitter_and_window_use_matched_probes_not_receiver_clock(self):
        f = Feedback(60, 8_000_000, 0.)
        for now, delay in [(1, .02), (2, .05)]:
            token = struct.unpack_from('>I', f.ping(now), 12)[0]
            f.receive(12, token, 0, now+delay)
            f.receive(12, token, 0, now+.2)
        self.assertAlmostEqual(f.jitter, 7.5)
        self.assertAlmostEqual(f.rtt, 27.5)
        f.sent(3_000_000, 3)
        f.receive(13, 3_000_000, 4000, 3.025)
        self.assertEqual(f.sample(3.03, 0)['window'], 4)

    def test_stale_receiver_cannot_prevent_resync(self):
        with tempfile.TemporaryDirectory() as d:
            hub = Fanout(b'hello', 60, 8_000_000, Path(d))
            source, viewer = socket.socketpair()
            with viewer:
                viewer.settimeout(2)
                worker = threading.Thread(target=hub.serve, args=(source,), daemon=True)
                worker.start()
                self.assertEqual(viewer.recv(5), b'hello')
                # No feedback before the first frame, despite a queued cursor.
                hub.position(b'\1abcd')
                self.assertEqual(recv(viewer), (3, b'\1abcd'))
                viewer.sendall(b'V1234')
                viewer.sendall(b'567890abcdef')
                tag, token = recv(viewer)
                self.assertEqual(tag, 4)
                viewer.sendall(b'\x0c'+token+b'\0\0')
                with hub.lock:
                    for i in range(6):
                        hub.publish(struct.pack('>IQ', 1, 33+i)+b'x', i==0)
                    hub.publish(struct.pack('>IQ', 1, 80)+b'y', True)
                self.assertEqual(recv(viewer), (80, b'y'))
            worker.join(1)
            self.assertFalse(worker.is_alive())

    def test_feedback_may_contain_newlines_and_clipboard_opcodes(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, XDG_RUNTIME_DIR=d):
            writer, reader = socket.socketpair()
            record = b'\r\n\0\x0babc'
            with writer, reader:
                reader.settimeout(1)
                v = Vision('a'*16, writer)
                self.addCleanup(v.close)
                reports(io.BytesIO(b'feedback\n'+record), 'test', None, None, None, v)
                self.assertEqual(reader.recv(7), record)

    def test_sparse_idr_is_not_a_join_point_and_cursor_is_not_video(self):
        key = b'\0\0\1\x67a\0\0\1\x68b\0\0\1\x65c'
        data = picture(key, key) + bytes(8) + struct.pack('>I', 1) + b'\0' + picture(key, b'') + picture(b'', key)
        cursors = []
        full = video_frames(io.BytesIO(data), True, True, cursors.append)
        self.assertTrue(next(full)[1])
        left, right = next(full), next(full)
        self.assertEqual(cursors, [b'\0'])
        self.assertFalse(left[1] or right[1])
        self.assertEqual(struct.unpack_from('>I', left[0], 12)[0], len(left[0])-16)
        self.assertEqual(struct.unpack_from('>I', right[0], 12)[0], 0)

    def test_gpu_and_cursor_can_fail_independently(self):
        self.assertEqual(fallback(7, True), 5)
        self.assertEqual(fallback(7, False), 6)
        self.assertEqual(fallback(5, False), 4)
        self.assertEqual(fallback(6, True), 4)
        self.assertIsNone(fallback(4, False))
