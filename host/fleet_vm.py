"""Attach one proven private iPad route to an existing Screenferry VM console."""

import asyncio
from collections import Counter
from contextlib import suppress
import os
import re
import socket
import struct

import broker
from adaptive import Feedback, Pacer
from hevc import mode as hevc_mode, size as _size
from ipad_input import BITS, KEY_CODES, OFFER


_PACKET = struct.Struct('>IQ')
_IDR = re.compile(rb'\x00\x00\x01[\x25\x45\x65]')
_RECORD = struct.Struct('>BHHH')
_REPORT = struct.Struct('>BIH')
_FEEDBACK_OFFER = _PACKET.pack(0, 0x5346460100)
_AVC_FALLBACK = _PACKET.pack(0, 0x5346430100)
_LIVE_STATE = 0x5346435400  # APPS2: watching, controlling, interrupted, busy
_BATON_STATE = 0x5346430300000000  # APPS3: 30-bit attachment epoch + two state bits
_STALL = 8
_FRAME_TIMEOUT = 10
_RELEASE = _RECORD.pack(4, 0, 0, 0)
# Gateway to Windows broker only; older brokers ignore the 'FAST' tag.
_FAST = _RECORD.pack(5, 0x4641, 0x5354, 3)
_CLICK_OFFER = _RECORD.pack(6, 0x5346, 0x434b, 3)
_CLICK_PROBE = _RECORD.pack(5, 0x5346, 0x434b, 3)
_CLICK_REPLY = 0x5346430400000000


def _check(valid):
    if not valid():
        raise PermissionError('VM display grant expired')


def _mode(frame, *, allow_444=False, wide=False):
    """Read the progressive AVC SPS before forwarding a changed picture.
    VideoToolbox and x264 use different, equally valid NAL reference priorities."""
    start = 4 if frame.startswith(b'\0\0\0\1') else 3
    if not frame.startswith(b'\0\0\1', start - 3) or len(frame) <= start:
        raise ValueError('Expected an Annex B access unit')
    if frame[start] & 0x9f == 1:
        return None
    end = frame.find(b'\0\0\1', start + 1, start + 128)
    profile = frame[start + 1] if end >= start + 5 else 0
    full = profile == 244 and allow_444  # High 4:4:4 Predictive
    if (frame[start] not in (0x27, 0x47, 0x67) or end < start + 5 or
            (not full and profile not in (0x42, 0x4d, 0x64)) or
            end + 3 >= len(frame) or frame[end + 3] not in (0x28, 0x48, 0x68) or
            not _IDR.search(frame, end + 4)):
        raise ValueError('Expected a baseline/main/high SPS/PPS and keyframe')
    rbsp = frame[start + 4:end].replace(b'\0\0\3', b'\0\0')
    bits = (b >> i & 1 for b in rbsp for i in range(7, -1, -1))

    def ue():  # unsigned Exp-Golomb
        zeros = 0
        while not next(bits):
            zeros += 1
            if zeros > 16:
                raise ValueError('Invalid SPS field')
        n = 1
        for _ in range(zeros):
            n = n * 2 + next(bits)
        return n - 1

    def se():  # signed Exp-Golomb
        v = ue()
        return (v + 1) // 2 if v & 1 else -(v // 2)

    try:
        ue()  # parameter set id
        if profile == 0x64 or full:
            if ue() != (3 if full else 1) or (full and next(bits)):  # no separate colour planes
                raise ValueError('Unsupported VM chroma format')
            if ue() or ue():  # bit_depth_luma_minus8, bit_depth_chroma_minus8
                raise ValueError('Expected 8-bit VM video')
            next(bits)  # qpprime_y_zero_transform_bypass_flag
            if next(bits):  # seq_scaling_matrix_present_flag
                for idx in range(12 if full else 8):
                    if next(bits):  # seq_scaling_list_present_flag[idx]
                        last_scale = next_scale = 8
                        for _ in range(16 if idx < 6 else 64):
                            if next_scale != 0:
                                next_scale = (last_scale + se() + 256) % 256
                            last_scale = last_scale if next_scale == 0 else next_scale
        ue()  # log2_max_frame_num_minus4
        order = ue()
        if order == 0:
            ue()  # log2_max_pic_order_cnt_lsb_minus4
        elif order != 2:
            raise ValueError('Unsupported VM picture order')
        ue()  # max_num_ref_frames
        next(bits)  # gaps_in_frame_num_value_allowed_flag
        w, h = _size(16 * (1 + ue()), 16 * (1 + ue()), wide=wide)
        if not next(bits):
            raise ValueError('Interlaced VM display')
        next(bits)  # direct_8x8_inference_flag
        if next(bits):  # progressive crop offsets are in chroma sample units
            step = 1 if full else 2
            w -= step * (ue() + ue())
            h -= step * (ue() + ue())
        return _size(w, h, wide=wide)
    except StopIteration:
        raise ValueError('Truncated VM SPS') from None


async def _drain(writer, destination):
    try:
        async with asyncio.timeout(_STALL):
            await writer.drain()
    except TimeoutError as exc:
        raise TimeoutError(f'VM {destination} stopped accepting data') from exc


async def _greeting(peer, target, *, eligible):
    """Text clarity and HEVC are offers; a requested bandwidth limit is mandatory."""
    async with asyncio.timeout(15):
        version, w, h = struct.unpack('>BHH', await peer.readexactly(5))
    if ((version != 6 and not (target == 'windows' and version in (7, 0x46, 0x86, 0x87)))
            or not (320 <= w <= 16384 and 240 <= h <= 16384)):
        raise ValueError('Invalid display greeting')
    if version == 0x46:
        return ['--text-clarity']
    flags = []
    if version in (7, 0x87) and eligible and os.getenv('SCREENFERRY_ENCODER'):
        flags.append('--hevc')
    if version & 0x80:
        if not eligible:
            raise ValueError('Low bandwidth is unavailable for this Windows stream')
        flags.append('--low-bandwidth')
    return flags


async def _supports(command, expected):
    """Check one fixed capability before using a guest extension."""
    # A guest may print a login banner or reject this command. Bound both the
    # response and the time; never buffer an arbitrary SSH stream as a probe.
    local, child = socket.socketpair()
    with local, child:
        try:
            proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=child, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            return False
        child.close()
        try:
            async with asyncio.timeout(5):
                local.setblocking(False)
                loop = asyncio.get_running_loop()
                response = b''
                limit = len(expected) + 2
                while len(response) <= limit:
                    part = await loop.sock_recv(local, limit + 1 - len(response))
                    if not part:
                        return response in (expected + b'\n', expected + b'\r\n') and await proc.wait() == 0
                    response += part
                return False
        except (OSError, TimeoutError):
            return False
        finally:
            if proc.returncode is None:
                await _stop(proc)


async def _frame(source, tablet, valid, mode, hevc, first=False, *, send=None, allow_444=False, wide=False,
                 clicks=None):
    while True:
        try:
            async with asyncio.timeout(2):
                header = await source.read(_PACKET.size)
                if not header:
                    raise asyncio.IncompleteReadError(header, _PACKET.size)
            break
        except TimeoutError:
            # A static guest sends no frames. DCS6 expects a heartbeat.
            _check(valid)
            tablet.write(_PACKET.pack(0, 0))
            await _drain(tablet, 'display receiver')
    # Only silence is idle. From the first header byte, the whole record
    # must arrive within one deadline, even when viewer feedback continues.
    try:
        async with asyncio.timeout(_FRAME_TIMEOUT):
            if len(header) < _PACKET.size:
                header += await source.readexactly(_PACKET.size - len(header))
            # Don't forward a switch until the replacement IDR is validated.
            # The sender may only downgrade once and cannot inject a control
            # record or carry HEVC references over into the AVC decoder.
            downgrade = hevc and not first and header == _AVC_FALLBACK
            if downgrade:
                hevc = False
                header = await source.readexactly(_PACKET.size)
            size, pts = _PACKET.unpack(header)
            if (not size and not first and not downgrade and clicks is not None
                    and pts & ~0xffff == _CLICK_REPLY):
                _check(valid)
                if clicks.reply(pts & 0xffff):
                    tablet.write(header)
                return None
            if not 0 < size <= 8 * 1024 * 1024 or pts <= 10 or pts >> 48:
                raise ValueError('Invalid VM video record')
            frame = await source.readexactly(size)
    except TimeoutError as exc:
        raise TimeoutError('VM console stalled partway through a video frame') from exc
    if hevc:
        current = hevc_mode(frame, wide=wide)
    else:
        current = _mode(frame, allow_444=allow_444, wide=wide)
    if downgrade and not current:
        raise ValueError('Expected AVC keyframe on codec fallback')
    if first and current != mode:
        raise ValueError('VM header does not match first keyframe')
    _check(valid)
    if current and current != mode:
        mode = current
        header = struct.pack('>IHHHH', 0, *mode, *mode) + header
    if downgrade:
        header = _AVC_FALLBACK + header
    if send:
        await send(header, frame)
    else:
        tablet.write(header)
        tablet.write(frame)
    return mode, pts, hevc, len(frame)


class _Clicks:
    """One APPS3 stream. Keep only the last forwarded press of this grant."""

    def __init__(self):
        self.probed = False
        self.ready = False
        self.pending = None

    def reply(self, payload):
        if not self.probed or payload == 1:
            raise ValueError('Invalid application click reply')
        if not payload:
            if self.ready:
                return False
            self.ready = True
            return True
        if payload >> 1 != self.pending:
            return False  # Late, unsolicited, or already consumed.
        self.pending = None
        return True


class _Input:
    """Merge the iPad (None), pointer generations and tagged keyboard grants.
    Only the last owner of a guest button or key can release it."""

    def __init__(self, sink, allowed, clicks=None):
        self.sink = sink
        self.clicks = clicks
        self.allowed = allowed
        self.selected = 0
        self.held = {}
        self.key_counts = Counter()
        self.buttons = {1: set(), 8: set()}

    def _key_up(self, usage):
        code = KEY_CODES[usage]
        self.key_counts[code] -= 1
        if not self.key_counts[code]:
            self.sink.write(_RECORD.pack(18, code, 0, 0))

    def _release_keys(self, source):
        for usage in self.held.pop(source, ()):
            self._key_up(usage)

    def _key(self, source, action, usage):
        # Deduplicate at the USB position, but count owners at the guest
        # evdev code: two positions can alias even on the same keyboard.
        held = self.held.get(source)
        if action == 17:
            if held is None:
                held = self.held[source] = set()
            if usage in held:
                return
            held.add(usage)
            code = KEY_CODES[usage]
            self.key_counts[code] += 1
            if self.key_counts[code] == 1:
                self.sink.write(_RECORD.pack(17, code, 0, 0))
        elif held and usage in held:
            held.remove(usage)
            self._key_up(usage)

    def external(self, source, record):
        if type(source) is int:
            return self.pointer(record, source)
        if not (isinstance(source, tuple) and len(source) == 2 and source[0] == 'keyboard'
                and type(source[1]) is int and source[1] > 0):
            raise ValueError('Invalid VM input source')
        if record is None:
            return self._release_keys(source)
        if len(record) != _RECORD.size:
            raise ValueError('Invalid keyboard record')
        action, x, y, usage = _RECORD.unpack(record)
        if action not in (17, 18) or x or y or usage not in KEY_CODES:
            raise ValueError('Invalid keyboard input')
        self._key(source, action, usage)

    def release(self, source):
        for button, owners in self.buttons.items():
            if source in owners:
                owners.remove(source)
                if not owners:
                    self.sink.write(_RECORD.pack(button + 1, *self.position, 0))

    def pointer(self, record, source):
        if record is None:
            return self.release(source)
        if len(record) != _RECORD.size:
            raise ValueError('Invalid pointer record')
        action, x, y, steps = _RECORD.unpack(record)
        if action == 4:
            return self.release(source)
        if action in (1, 8):
            owners = self.buttons[action]
            already_down = bool(owners)
            owners.add(source)
            if already_down:
                return
        elif action in (2, 9):
            owners = self.buttons[action - 1]
            if source not in owners:
                return
            owners.remove(source)
            if owners:
                return
        elif action not in (0, 3, 10):
            raise ValueError('Invalid pointer action')
        if action in (1, 8) and self.clicks and self.clicks.ready and 0 < steps <= 0x7fff:
            self.clicks.pending = steps
        elif steps and action not in (3, 10):
            # Steps are otherwise reserved. Don't pass a tag to a legacy
            # broker, a VM, or a broker still waiting to signal readiness.
            record = _RECORD.pack(action, x, y, 0)
        self.position = x, y
        self.sink.write(record)

    def ipad(self, record):
        action, x, y, value = _RECORD.unpack(record)
        if action == 19:  # SFI2 opt-in or focus loss, never QEMU middle button
            if x or y or value & ~self.allowed or value & 6 == 6:
                raise PermissionError('Invalid iPad input selection')
            self.release(None)
            self._release_keys(None)
            self.selected = value
            if self.clicks:
                self.clicks.pending = None
        elif action in (17, 18):
            if self.selected & BITS['keyboard'] and not x and not y and value in KEY_CODES:
                self._key(None, action, value)
        elif action == 5:
            if value == 0:
                return False  # Leave, not a guest shutdown.
            if value not in (2, 3):  # window size and app probe have no VM effect
                raise ValueError('Unsupported VM display request')
        elif action in (0, 1, 2, 3, 4, 8, 9, 10):
            if self.selected & 6:
                self.pointer(record, None)
        elif action not in (6, 7):  # statistics and hover hints
            raise ValueError('Unsupported iPad input record')
        return True


def _window_fit(record):
    # Unmarked size notices are automatic viewer layout, never a mutation.
    _, x, y, value = _RECORD.unpack(record)
    # The optional oversize flag changes guest placement, not the size limits.
    width, height = x & 0x7fff, y & 0x7fff
    if value != 2 or not x & 0x8000 or width < 320 or height < 240:
        return False
    try:
        _size(width, height, wide=True)  # only Windows apps have a fit_probe
    except ValueError:
        return False
    return True


async def _race(*jobs):
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _session(peer, tablet, source, sink, valid, allowed, extra_input, adaptive, presented, *,
                   allow_hevc=False, low_bandwidth=False, allow_444=False, live=None, baton=None, wide=False,
                   fit_probe=None, desktop_hint=False, click_receipts=False):
    clock = asyncio.get_running_loop().time
    fps, maximum = (15, 4_000_000) if low_bandwidth else (60, 40_000_000)
    flow = None
    wire = asyncio.Lock()
    credit = asyncio.Event()
    pacer = Pacer()
    replies = asyncio.timeout(None)

    async def send(header, frame):
        # Never splice a ping, resize or control reply into a partial DCS
        # record. Upstream input has its own writer and doesn't take this lock.
        async with wire:
            _check(valid)
            tablet.write(header)
            rate = flow.rate if flow else maximum
            # A legal IDR can take longer than the stall lease at the
            # negotiated rate. Budget its serialization once, before the
            # first chunk. A trickle of writes cannot reset this deadline.
            paced = max(0., pacer.next - clock()) + len(frame) * 8 / rate
            async with asyncio.timeout(paced + _STALL):
                for delay, part in pacer.chunks(frame, rate, clock):
                    if delay:
                        await asyncio.sleep(delay)
                        _check(valid)
                    if tablet.transport.get_write_buffer_size():
                        await _drain(tablet, 'display receiver')
                        _check(valid)
                    tablet.write(part)

    transmit = send if low_bandwidth or adaptive else None
    async with asyncio.timeout(18):
        w, h, fx, fy = struct.unpack('>HHff', await source.readexactly(12))
        mode = _size(w, h, wide=wide)
        hevc = allow_hevc and fx == -1
        if (fx != 1 and not hevc) or fy != 1:
            raise ValueError('Expected the flat VM display')
        _check(valid)
        tablet.write(struct.pack('>4sHHB', b'DCS7' if hevc else b'DCS6', w, h, 100))
        await tablet.drain()
        if await peer.readexactly(1) != b'Y':
            raise ValueError('iPad cannot decode this VM display')
        await _frame(source, tablet, valid, mode, hevc, first=True, send=transmit,
                     allow_444=allow_444, wide=wide)
        await tablet.drain()
        if await peer.readexactly(1) != b'R':
            raise ValueError('iPad did not present the VM display')
        _check(valid)
        if presented is not None:
            presented()
        if live:
            tablet.write(_PACKET.pack(0, _LIVE_STATE | live.state()))
        if allowed and not baton:
            tablet.write(_PACKET.pack(0, OFFER | allowed))
        if adaptive:
            tablet.write(_FEEDBACK_OFFER)
        await tablet.drain()
    clicks = _Clicks() if click_receipts and baton and allowed & BITS['mouse'] else None
    inputs = _Input(sink, allowed, clicks)
    opted_in = asyncio.Event() if adaptive else None
    sequence = 1  # The initial keyframe has already been presented.

    async def video(size):
        nonlocal sequence, hevc
        while True:
            # Bound the relay too: an older bridge cannot coalesce by ACK,
            # and even a new bridge hasn't seen feedback at attachment time.
            while flow and (delay := flow.retry_in(clock())):
                credit.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(credit.wait(), delay)
                _check(valid)
            picture = await _frame(source, tablet, valid, size, hevc, send=transmit,
                                   allow_444=allow_444, wide=wide, clicks=clicks)
            if picture is None:  # Control packets are never pictures or presentation credits.
                await _drain(tablet, 'application receiver')
                continue
            size, pts, hevc, length = picture
            sequence = (sequence + 1) & 0xffffffff
            if flow:
                now = clock()
                flow.sent(pts, now, ready=now, size=length)
            await _drain(tablet, 'display receiver')

    async def tune():
        await opted_in.wait()
        try:
            async with replies:
                await probe()
        except TimeoutError as exc:
            if not replies.expired():
                raise
            raise TimeoutError('VM receiver stopped answering display probes') from exc

    async def probe():
        while True:
            async with wire:
                _check(valid)
                now = clock()
                ping = flow.ping(now)
                if ping:
                    tablet.write(ping)
                    # Start at the first unanswered probe, not the previous
                    # pong. While a picture owns the wire we cannot send a
                    # new probe, but an existing one must still time out.
                    if replies.when() is None:
                        replies.reschedule(now + _STALL)
            if ping:
                await _drain(tablet, 'display receiver')
            previous = flow.rate
            flow.sample(now, 0)
            if flow.rate != previous:
                # Only the relay may set the cap. Older brokers ignore opcode
                # 24. Never skip an encoded P picture to catch up.
                # Opcode 24 is normalized to the original 40 Mbps ceiling,
                # not the 15 Hz attachment's physical 4 Mbps ceiling.
                sink.write(_REPORT.pack(24, flow.rate * 40_000_000 // maximum, 0))
                await _drain(sink, 'console bridge')
            await asyncio.sleep(.5)

    def publish_baton():
        if baton.epoch >= 1 << 30:
            raise PermissionError('Reconnect to renew the application input channel')
        baton.changed.clear()
        tablet.write(_PACKET.pack(0, _BATON_STATE | baton.epoch << 2 | baton.state))

    async def changes():
        while True:
            await baton.changed.wait()
            async with wire:
                _check(valid)
                publish_baton()
            await _drain(tablet, 'application receiver')

    def can_fit():
        return baton.armed and inputs.selected & BITS['mouse'] and not any(inputs.buttons.values())

    async def controls():
        nonlocal flow
        fit_supported = None
        while True:
            try:
                async with asyncio.timeout(_STALL):  # DCS6 sends statistics every second
                    record = await peer.readexactly(_RECORD.size)
            except TimeoutError as exc:
                raise TimeoutError('VM receiver stopped sending control and feedback records') from exc
            _check(valid)
            if adaptive and record[0] in (12, 13):
                op, token, decode = _REPORT.unpack(record)
                if flow:
                    pending = len(flow.outstanding)
                    last_pong = flow.last_pong
                    flow.receive(op, token, decode, clock())
                    if flow.last_pong != last_pong and not replies.expired():
                        replies.reschedule(None)
                    # Only a matched, cumulative presentation advances the
                    # private QEMU window. Never forward receiver-supplied
                    # sequence numbers, input opcodes, or clock readings.
                    remaining = len(flow.outstanding)
                    if remaining < pending:
                        credit.set()
                        sink.write(_REPORT.pack(25, (sequence - remaining) & 0xffffffff, 0))
                        await _drain(sink, 'console bridge')
                elif op == 12 and not token and not decode:
                    flow = Feedback(fps, maximum, clock())
                    opted_in.set()
                continue
            if desktop_hint and record[0] == 5 and record[5:] == b'\x00\x03':
                # The top three bits of both axes distinguish an explicit Fit
                # Desktop hint from layout, app Fit and ACTV. Never grant a role.
                _, x, y, _ = _RECORD.unpack(record)
                if (x >= 0xe000 + 640 and y >= 0xe000 + 480 and inputs.selected & BITS['mouse']
                        and not any(inputs.buttons.values()) and not any(inputs.held.values())):
                    try:
                        width, height = _size(x & 0x1fff, y & 0x1fff, wide=True)
                        _size((width + 15) & ~15, (height + 15) & ~15, wide=True)
                    except ValueError:
                        continue
                    sink.write(record)
                    await _drain(sink, 'console bridge')
                continue
            if baton:
                if clicks and record == _CLICK_OFFER:
                    if not clicks.probed:
                        clicks.probed = True
                        sink.write(_CLICK_PROBE)
                    continue
                if record[0] == 26:
                    _, epoch, action = _REPORT.unpack(record)
                    if baton.command(epoch, action):
                        sink.write(_FAST)
                    continue
                if fit_probe and record[0] == 5 and _window_fit(record):
                    if not can_fit():
                        continue
                    if fit_supported is None:
                        # Another viewer can take the seat while SSH is running.
                        epoch = baton.epoch
                        fit_supported = await fit_probe()
                        _check(valid)
                        if epoch != baton.epoch or not can_fit():
                            continue
                    if fit_supported:
                        sink.write(record)
                        await _drain(sink, 'application')
                    continue
                # In particular, neither SFI2 selection, focus changes nor
                # activity from a waiting viewer can claim input.
                if not baton.armed and record[0] != 5:
                    continue
            if live:
                if record[0] == 26:
                    _, x, y, take = _RECORD.unpack(record)
                    if x or y or take > 1:
                        raise PermissionError('Invalid takeover request')
                    if not take and live.controlling:
                        # Release held input even if the receiver missed focus loss.
                        inputs.ipad(_RECORD.pack(19, 0, 0, 0))
                        await _drain(sink, 'application')
                        _check(valid)
                    async with wire:
                        _check(valid)
                        tablet.write(_PACKET.pack(0, _LIVE_STATE | live.change(take)))
                    await _drain(tablet, 'application receiver')
                    continue
                if record[0] == 19 and _RECORD.unpack(record)[3] not in (0, 3):
                    raise PermissionError('Expected keyboard and mouse for takeover')
                if not live.controlling and record[0] != 5:
                    # Discard even pre-selected SFI2 roles; the new owner must
                    # select input after the host has granted takeover.
                    continue
            if not inputs.ipad(record):
                return
            await _drain(sink, 'console bridge')

    async def external():
        while True:
            source, record = await extra_input()
            _check(valid)
            inputs.external(source, record)
            await _drain(sink, 'console bridge')

    if baton:
        def release():
            inputs.ipad(_RECORD.pack(19, 0, 0, 0))
            sink.write(_RELEASE)

        with baton.join(release):
            publish_baton()
            tablet.write(_PACKET.pack(0, OFFER | allowed))
            await _drain(tablet, 'application receiver')
            await _race(video(mode), controls(), changes())
        return

    jobs = [video(mode), controls()]
    if adaptive:
        jobs.append(tune())
    if extra_input is not None:
        jobs.append(external())
    await _race(*jobs)


async def _stop(proc):
    # EOF gives the bridge a chance to release keys. A wedged SSH child must
    # not hold the grant or survive disconnect, including during startup.
    for signal in (proc.terminate, proc.kill):
        try:
            await asyncio.wait_for(proc.wait(), 0.5)
            return
        except TimeoutError:
            with suppress(ProcessLookupError):
                signal()
    await proc.wait()


async def serve_vm(serial, remote, valid, *, target, input_roles=(), extra_input=None, presented=None):
    """Attach only. presented() marks the first validated frame presentation.
    extra_input() awaits (source, authorized SFI2 record or None on loss).
    Source is a pointer generation or ('keyboard', generation)."""
    match = re.fullmatch(r'ipad:wifi:([0-9a-f]{16})', serial)
    if not match:
        raise ValueError('VM display requires a private paired iPad route')
    allowed = 0
    for role in input_roles:
        if role not in BITS:
            raise ValueError('Invalid VM input role')
        allowed |= BITS[role]
    _check(valid)
    path = broker.runtime() / f'wifi-{match[1]}.sock'
    async with asyncio.timeout(12):
        peer, tablet = await asyncio.open_unix_connection(path)

    async def watch(proc):
        while not peer.at_eof():
            _check(valid)
            if proc.returncode is not None:
                raise ConnectionError('Remote VM console disconnected')
            await asyncio.sleep(0.25)

    try:
        # Legacy SSH dispatchers may reject any extension of the fixed command.
        ssh = remote[0] == 'ssh'
        eligible = os.getenv('SCREENFERRY_HEVC_VM') == remote[-2] if ssh else remote[-1] == 'mirror-0'
        desktop_hint = target == 'windows' and ssh and remote[-1].endswith(' 0')
        flags = await _greeting(peer, target, eligible=eligible)
        if '--text-clarity' in flags:
            # Older restricted dispatchers must never receive a novel attach
            # command. Probe the exact SSH principal, not the listener's CPU.
            probe = ([*remote[:-1], '.local/bin/screenferry-serve-vm --codecs --text-clarity']
                     if ssh else [remote[0], '--codecs', 'mirror-0', '--text-clarity'])
            if not await _supports(probe, b'AVC AVC444'):
                flags.clear()
        if flags:
            remote = [*remote[:-1], ' '.join([remote[-1], *flags])] if ssh else [*remote, *flags]
        _check(valid)
        # Use the Linux receiver's duplex socket arrangement. Unlike a paused
        # subprocess stdout pipe, it cannot deadlock wait() at high water.
        local, child = socket.socketpair()
        with child:
            source, sink = await asyncio.open_unix_connection(sock=local)
            try:
                proc = await asyncio.create_subprocess_exec(*remote, stdin=child, stdout=child,
                                                            stderr=asyncio.subprocess.DEVNULL)
            except BaseException:
                sink.close()
                raise
        try:
            # The Mac display server uses the same framing but does not
            # support QEMU rate controls on its input channel.
            await _race(watch(proc), _session(peer, tablet, source, sink, valid, allowed,
                                              extra_input, target == 'windows', presented,
                                              allow_hevc='--hevc' in flags, low_bandwidth='--low-bandwidth' in flags,
                                              allow_444='--text-clarity' in flags, wide=target == 'windows',
                                              desktop_hint=desktop_hint))
        finally:
            if not sink.is_closing():
                sink.write(_RELEASE)
            sink.close()
            await _stop(proc)
    finally:
        tablet.transport.abort()
