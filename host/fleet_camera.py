"""One Linux camera route. Control calls are host-only, never peer commands.

Use a dedicated camera lane (push is synchronous). Bind identity to the
authenticated transport, not to packet claims. Each payload is one complete
low-delay H.264 or HEVC access unit, with in-band parameter sets on restart.
"""

from contextlib import ExitStack
import fcntl
import mmap
import os
import socket
import stat
import struct
import subprocess
import sys
import threading
import time


MAX_AU = 2 * 1024 * 1024
MAX_AGE_NS = 250_000_000  # network backlog + decode + processing
_START = b'\x00\x00\x01'


def _restart(payload, codec='h264'):
    """Check Annex B framing and distinguish a self-contained restart from a delta."""
    if codec not in ('h264', 'hevc'):
        raise ValueError('invalid camera codec')
    hevc = codec == 'hevc'
    if type(payload) is not bytes or not 0 < len(payload) <= MAX_AU:
        raise ValueError('invalid camera payload size or type')
    pos = payload.find(_START)
    if pos < 0 or payload.count(0, 0, pos) != pos:
        raise ValueError('expected Annex B')
    vps = sps = pps = False
    picture = None
    for _ in range(256):
        header = pos + 3
        pos = payload.find(_START, header)
        end = len(payload) if pos < 0 else pos
        body = header + (2 if hevc else 1)
        if (end <= body or payload[header] & 0x80
                or (hevc and not payload[header + 1] & 7)
                or payload.count(0, body, end) == end - body):
            raise ValueError('invalid NAL')
        kind = (payload[header] >> 1) & 63 if hevc else payload[header] & 31
        if kind in ((0, 1, 19, 20, 21) if hevc else (1, 5)):
            # HEVC first_slice_segment_in_pic_flag or H.264 first_mb_in_slice == 0.
            first = bool(payload[body] & 128)
            if first != (picture is None) or picture not in (None, kind):
                raise ValueError('expected one complete picture')
            picture = kind
        elif hevc and kind == 40 and picture is not None:
            pass  # suffix SEI
        elif picture is not None or kind not in ((32, 33, 34, 35, 39) if hevc else (6, 7, 8, 9, 12)):
            raise ValueError('unsupported or misplaced NAL')
        elif hevc and kind == 32:
            vps = True
        elif kind == (33 if hevc else 7):
            sps = vps or not hevc
        elif kind == (34 if hevc else 8) and sps:
            pps = True
        if pos < 0:
            if picture is None:
                raise ValueError('missing picture')
            return pps and picture in ((19, 20, 21) if hevc else (5,))
    raise ValueError('too many NALs')


def _receive(sock, size, deadline=None):
    data = bytearray(size)
    view = memoryview(data)
    while view:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('camera worker timed out')
            sock.settimeout(remaining)
        count = sock.recv_into(view)
        if not count:
            raise EOFError('camera worker closed')
        view = view[count:]
    return data


def _open_decoder(codec='h264'):
    if codec not in ('h264', 'hevc'):
        raise ValueError('invalid camera codec')
    # Do not inherit the output FD. Bound native allocations, including reference
    # frames, independently of any dimensions advertised by the sender.
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    import av
    codec = av.CodecContext.create(codec, 'r')
    codec.thread_count = 1
    codec.options = {'max_pixels': '2228224', 'err_detect': 'explode'}
    codec.open()
    return codec, av.Packet


def _worker(width, height, codec='h264'):
    codec, packet = _open_decoder(codec)
    with socket.socket(fileno=0) as sock:
        sock.sendall(b'R')
        while True:
            try:
                size, = struct.unpack('!I', _receive(sock, 4))
            except EOFError:
                return
            if not 0 < size <= MAX_AU:
                raise ValueError('invalid packet length')
            frame, = codec.decode(packet(_receive(sock, size)))
            if (frame.is_corrupt or frame.width < width or frame.height < height
                    or frame.width * height != frame.height * width
                    or frame.width * frame.height > 1920 * 1080):
                raise ValueError('invalid camera frame')
            nv12 = frame.reformat(width=width, height=height, format='nv12')
            for plane, rows in zip(nv12.planes, (height, height // 2), strict=True):
                view = memoryview(plane)
                stride = plane.line_size
                if stride < width or len(view) < stride * rows:
                    raise ValueError('invalid plane layout')
                if stride == width:
                    sock.sendall(view[:width * rows])
                else:
                    packed = bytearray(width * rows)
                    for row in range(rows):
                        packed[row * width:(row + 1) * width] = view[row * stride:row * stride + width]
                    sock.sendall(packed)


class _Decoder:
    """One child per consent, one in-flight packet, no stale output queue."""

    def __init__(self, width, height, codec='h264'):
        self.size = width * height * 3 // 2
        self.sock, child = socket.socketpair()
        self.proc = None
        try:
            with child:
                self.proc = subprocess.Popen(
                    [sys.executable, '-I', __file__, str(width), str(height), codec],
                    stdin=child, close_fds=True)
            if _receive(self.sock, 1, time.monotonic() + 3) != b'R':
                raise OSError('camera decoder failed to initialize')
        except BaseException:
            self.close()
            raise

    def decode(self, payload):
        deadline = time.monotonic() + 0.5
        self.sock.settimeout(0.5)
        self.sock.sendall(struct.pack('!I', len(payload)))
        self.sock.settimeout(max(0, deadline - time.monotonic()))
        self.sock.sendall(payload)
        return _receive(self.sock, self.size, deadline)

    def close(self):
        self.sock.close()
        if self.proc is not None:
            self.proc.kill()  # never drain delayed pictures on revoke
            self.proc.wait(timeout=1)


# Linux LP64 single-planar V4L2 ABI. QUERYCAP.driver is kernel supplied;
# card (the user-visible label) is deliberately not consulted.
_QUERYCAP = 0x80685600
_S_FMT = 0xC0D05605
_OUTPUT = 2
_WRITE_CAPS = 0x01000000 | 0x00000002  # READWRITE | VIDEO_OUTPUT


def _matches_pin(info, rdev):
    return stat.S_ISCHR(info.st_mode) and info.st_rdev == rdev and os.major(rdev) == 81


def loopback_demanded(path, *, windows=False):
    """Require positive evidence on the pinned loopback, never just a VM boot.

    The usb-video backend maps capture buffers on stream-on and unmaps on
    stream-off. Native Linux read() clients need not map buffers, so there
    a readable open is the best evidence available from procfs.
    """
    if not isinstance(path, str) or not path:
        return False
    own = str(os.getpid())
    try:
        entries = os.listdir('/proc')
    except OSError:
        return False
    for pid in entries:
        if not pid.isdecimal() or pid == own:
            continue
        try:
            with open(f'/proc/{pid}/comm', encoding='utf-8', errors='replace') as fh:
                qemu = fh.read().startswith('qemu-system-')
            if qemu:
                with open(f'/proc/{pid}/maps', encoding='utf-8', errors='replace') as fh:
                    if any(line.rstrip().endswith(' ' + path) for line in fh):
                        return True
            elif not windows:
                with os.scandir(f'/proc/{pid}/fd') as descriptors:
                    for entry in descriptors:
                        try:
                            if os.readlink(entry.path) != path:
                                continue
                            with open(f'/proc/{pid}/fdinfo/{entry.name}', encoding='ascii') as fh:
                                for line in fh:
                                    if line.startswith('flags:'):
                                        flags = int(line.split(':', 1)[1], 8)
                                        if not flags & os.O_PATH and flags & os.O_ACCMODE != os.O_WRONLY:
                                            return True
                                        break
                        except (OSError, ValueError):
                            continue
        except OSError:
            continue
    return False


class _Loopback:
    def __init__(self, fd, rdev, width, height):
        self.fd = fd
        try:
            info = os.fstat(fd)
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            if (not _matches_pin(info, rdev) or not flags & os.O_NONBLOCK
                    or flags & os.O_ACCMODE == os.O_RDONLY):
                raise PermissionError('expected pinned nonblocking video output')
            caps = bytearray(104)
            fcntl.ioctl(fd, _QUERYCAP, caps)
            driver = caps[:16].split(b'\0', 1)[0]
            general, device = struct.unpack_from('=II', caps, 84)
            features = device if general & 0x80000000 else general
            if (driver not in (b'v4l2 loopback', b'v4l2loopback')
                    or features & _WRITE_CAPS != _WRITE_CAPS):
                raise PermissionError('not a writable v4l2loopback device')
            if struct.calcsize('P') != 8:
                raise OSError('requires Linux LP64')
            pixels = width * height
            self.size = pixels * 3 // 2
            fmt = bytearray(208)
            layout = (_OUTPUT, width, height, b'NV12', 1, width, self.size)
            struct.pack_into('=I4xII4sIII', fmt, 0, *layout)
            fcntl.ioctl(fd, _S_FMT, fmt)
            # v4l2loopback 0.12 reports its page-rounded buffer as sizeimage.
            # Frames written stay exactly packed NV12.
            got = struct.unpack_from('=I4xII4sIII', fmt)
            if got[:6] != layout[:6] or got[6] not in (
                    self.size, (self.size + mmap.PAGESIZE - 1) & -mmap.PAGESIZE):
                raise OSError('loopback rejected packed NV12')
            self.black = b'\x10' * pixels + b'\x80' * (pixels // 2)
            self._blanked = False
            self.write(self.black)
        except BaseException:
            os.close(fd)
            raise

    def write(self, frame):
        if self._blanked and frame is self.black:
            return
        # A failed or partial publication still needs a full blank on close.
        self._blanked = False
        if len(frame) != self.size or os.write(self.fd, frame) != self.size:
            raise OSError('incomplete NV12 frame')
        self._blanked = frame is self.black

    def close(self):
        try:
            self.write(self.black)
        finally:
            os.close(self.fd)


def _scope(workspace_id, device_id, generation, role):
    if (role != 'camera' or type(generation) is not int or generation < 0
            or not all(type(key) is str and key.strip() for key in (workspace_id, device_id))):
        raise PermissionError('invalid camera scope')
    return workspace_id, device_id, generation, role


class FleetCamera:
    """One pinned route for one workspace. No discovery, fallback or audio.

    authorize(workspace_id, device_id, generation, role) must consult current
    host selection AND device consent, return True, and not re-enter this object.
    acquire_fd() transfers ownership of a dedicated nonblocking loopback writer
    matching the provisioned st_rdev. Alternatively, explicitly select the
    workspace's private PipeWire graph with BlurCam. Never use a default.
    """

    def __init__(self, workspace_id, *, authorize, width, height, fps=15, acquire_fd=None, rdev=None,
                 blurcam=None, pipewire=False, trust_sender_blur=False):
        if any(type(n) is not int or n <= 0 or n % 2 or n > 1920 for n in (width, height)) \
                or width * height > 1920 * 1080:
            raise ValueError('invalid NV12 dimensions')
        if type(fps) is not int or not 1 <= fps <= 60:
            raise ValueError('invalid camera fps')
        if blurcam is not None and not isinstance(blurcam, str):
            raise ValueError('invalid BlurCam adapter path')
        if type(pipewire) is not bool or (pipewire and (not blurcam or acquire_fd is not None
                                                        or rdev is not None)):
            raise ValueError('private PipeWire camera requires BlurCam and no device')
        if not pipewire and (not callable(acquire_fd) or type(rdev) is not int):
            raise ValueError('missing camera loopback pin')
        self._pipewire = pipewire
        self._workspace = workspace_id
        self._authorize = authorize
        self._acquire = acquire_fd
        self._rdev = rdev
        self._dimensions = width, height
        self._period_ns = (1_000_000_000 + fps - 1) // fps
        self._blurcam = blurcam
        self._trust_sender_blur = trust_sender_blur is True
        self._prepared = None
        self._active = None
        self._latest = {}
        self._lock = threading.Lock()
        # Expire the previous picture even if a new one is still in inference.
        self._publication = threading.Lock()
        self.visible_until_ns = None
        self._pending = None

    @staticmethod
    def decoder_available(codec='h264'):
        # The listener's imports can include PYTHONPATH and user packages
        # unavailable to the isolated worker. Probe before accepting clients.
        try:
            subprocess.run([sys.executable, '-I', '-B', __file__, '--check-decoder', codec],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return False
        return True

    def check_installation(self, path):
        """Read-only preview. Recheck the actual descriptor and processor at select()."""
        if not self._pipewire:
            info = os.stat(path, follow_symlinks=False)
            if not _matches_pin(info, self._rdev) or not os.access(path, os.W_OK):
                raise PermissionError('unavailable video output')
        if self._blurcam is not None:
            from fleet_blurcam import BlurCam
            BlurCam.check_installation(self._blurcam)

    def _open_output(self):
        if self._pipewire:
            from fleet_pipewire import VideoSource
            return VideoSource(self._workspace, *self._dimensions)
        return _Loopback(self._acquire(), self._rdev, *self._dimensions)

    def prepare(self, *scope):
        """Fail MEDIA1 before granting a broken processor or baseline decoder.

        AUX1 is where we learn the codec and whether to start the processor.
        """
        with self._lock:
            if self._active or self._prepared or self._authorize(*scope) is not True:
                raise PermissionError('camera preparation denied')
            if self._blurcam is not None:
                from fleet_blurcam import BlurCam
                BlurCam.check_installation(self._blurcam)
            # Reserve the actual pinned output before GRANTED. Never let a
            # failed publication look like a working camera to older clients.
            with ExitStack() as stack:
                decoder = _Decoder(*self._dimensions)
                stack.callback(decoder.close)
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during startup')
                output = self._open_output()
                stack.callback(output.close)
                self._prepared = scope, decoder, output
                stack.pop_all()

    def select(self, workspace_id, device_id, generation, role, *, codec='h264', skip_blur=False):
        """Host control only. Disconnect the previous selection before switching."""
        scope = _scope(workspace_id, device_id, generation, role)
        with self._lock:
            if (workspace_id != self._workspace or self._active is not None
                    or generation <= self._latest.get(device_id, -1)
                    or self._authorize(*scope) is not True):
                raise PermissionError('camera selection denied')
            if codec not in ('h264', 'hevc') or (self._prepared and self._prepared[0] != scope):
                raise ValueError('invalid camera selection')
            blur = self._blurcam is not None and not (self._trust_sender_blur and skip_blur is True)
            if blur:
                from fleet_blurcam import BlurCam
                BlurCam.check_installation(self._blurcam)
            with ExitStack() as stack:
                decoder = output = None
                if self._prepared:
                    _, decoder, output = self._prepared
                    self._prepared = None
                    stack.callback(output.close)
                    if codec != 'h264':
                        decoder.close()
                        decoder = None
                self._decoder = decoder or _Decoder(*self._dimensions, codec)
                self._codec = codec
                stack.callback(self._decoder.close)
                self._blur = None
                if blur:
                    self._blur = BlurCam(self._blurcam, *self._dimensions)
                    stack.callback(self._blur.close)
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during startup')
                if output is None:
                    output = self._open_output()
                    stack.callback(output.close)
                self._output = output
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during publication setup')
                self._resources = stack.pop_all()
            self._latest[device_id] = generation
            self._timestamp = -1
            self._waiting = True
            self._paused_ns = None
            self._next_write_ns = 0
            self._active = scope

    def _stop(self):
        with self._publication:
            self._active = None
            self._pending = None
            self.visible_until_ns = None
        self._resources.close()

    def disconnect(self, workspace_id, device_id, generation, role):
        """Also call on consent withdrawal, stream loss, pause and shutdown."""
        scope = _scope(workspace_id, device_id, generation, role)
        with self._lock:
            if self._prepared and self._prepared[0] == scope:
                _, decoder, output = self._prepared
                self._prepared = None
                try:
                    output.close()
                finally:
                    decoder.close()
                return True
            if scope != self._active:
                return False
            self._stop()
            return True

    def _blank(self):
        self._pending = None
        if self.visible_until_ns is not None:
            self._output.write(self._output.black)
            self.visible_until_ns = None

    @property
    def next_action_ns(self):
        """Wake for a paced replacement or the visible picture's original expiry."""
        until = self.visible_until_ns
        if until is not None and self._pending is not None:
            return min(until, self._next_write_ns)
        return until

    def _advance(self, scope, frame=None, deadline=None):
        """Under _publication, write at most one picture, never a catch-up burst."""
        if frame is not None or self._pending is not None:
            if self._authorize(*scope) is not True:
                self._blank()
                raise PermissionError('camera consent expired before publication')
        now = time.monotonic_ns()
        if self.visible_until_ns is not None and now < self.visible_until_ns:
            if frame is not None and deadline < self.visible_until_ns:
                frame = None
            if not self._pipewire and now < self._next_write_ns:
                # QEMU can still be reading a mapped slot when several deltas
                # decode at once. Hold only the newest complete processed image.
                if frame is not None and (self._pending is None or deadline >= self._pending[1]):
                    self._pending = frame, deadline
                return False

        # Never stretch an expiring picture to the next tick. Replace it
        # directly if possible, rather than emitting black between two frames.
        if self._pending is not None:
            if frame is None or deadline < self._pending[1]:
                frame, deadline = self._pending
            self._pending = None
        if frame is not None and now < deadline:
            if self._pipewire:
                self._output.write(frame, deadline_ns=deadline)
            else:
                self._output.write(frame)
            self.visible_until_ns = deadline
            now = time.monotonic_ns()
            if not self._pipewire:
                self._next_write_ns = now + self._period_ns
            if now < deadline:
                return True
        if self.visible_until_ns is not None and now >= self.visible_until_ns:
            self._blank()
        return False

    def expire_picture(self, *scope):
        """Return True only for a fresh publication, not a blank or stale wake-up."""
        try:
            with self._publication:
                if self._active != scope:
                    return False
                return self._advance(scope)
        except BaseException:
            self.disconnect(*scope)
            raise

    def blank(self, *scope):
        """Stop publication even if a pre-standby picture is still in inference."""
        with self._publication:
            if self._active == scope:
                self._paused_ns = time.monotonic_ns()
                self._waiting = True
                self._blank()

    def push(self, workspace_id, device_id, generation, role, timestamp_ns, payload, *,
             capture_ns=None):
        """Return True only on publication. Re-arm next_action_ns even if deferred.
        capture_ns is the host's estimate, never a peer clock reading. Errors on
        active media revoke the route; wrong-scope packets cannot disturb it.
        """
        if capture_ns is None:
            capture_ns = time.monotonic_ns()
        deadline = capture_ns + MAX_AGE_NS
        scope = _scope(workspace_id, device_id, generation, role)
        with self._lock:
            if scope != self._active:
                raise PermissionError('unselected camera')
            try:
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired')
                if type(timestamp_ns) is not int or not self._timestamp < timestamp_ns < 2**64:
                    raise ValueError('invalid or replayed camera timestamp')
                self._timestamp = timestamp_ns
                restart = _restart(payload, self._codec)
                with self._publication:
                    if ((self._paused_ns is not None and capture_ns < self._paused_ns)
                            or (self._waiting and not restart)):
                        return False
                    self._waiting = False
                # Decode even late deltas to preserve the reference chain, but
                # do not spend a blur pass on them or renew the live lease.
                frame = self._decoder.decode(payload)
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during decode')
                if self._blur is not None:
                    if time.monotonic_ns() >= deadline:
                        with self._publication:
                            return self._advance(scope)
                    frame = self._blur.process(frame)
                with self._publication:
                    if self._waiting:  # Demand stopped during decode or processing.
                        return False
                    return self._advance(scope, frame, deadline)
            except BaseException:
                self._stop()
                raise


if __name__ == '__main__':
    if sys.argv[1:2] == ['--check-decoder']:
        _open_decoder(*sys.argv[2:])
    else:
        _worker(int(sys.argv[1]), int(sys.argv[2]), *sys.argv[3:])
