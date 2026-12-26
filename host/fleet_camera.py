"""One Linux camera route. Control calls are host-only, never peer commands.

Use a dedicated camera lane (push is synchronous). Bind identity to the
authenticated transport, not to packet claims. Each payload is one complete
low-delay H.264 access unit, with in-band SPS/PPS on restart. No B frames.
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


def _restart(payload):
    """Check Annex B framing and distinguish a self-contained restart from a delta."""
    if type(payload) is not bytes or not 0 < len(payload) <= MAX_AU:
        raise ValueError('invalid camera payload size or type')
    pos = payload.find(_START)
    if pos < 0 or payload.count(0, 0, pos) != pos:
        raise ValueError('expected Annex B')
    sps = pps = False
    picture = None
    for _ in range(256):
        header = pos + 3
        pos = payload.find(_START, header)
        end = len(payload) if pos < 0 else pos
        if (end <= header + 1 or payload[header] & 0x80
                or payload.count(0, header + 1, end) == end - header - 1):
            raise ValueError('invalid NAL')
        kind = payload[header] & 31
        if kind in (1, 5):
            # first_mb_in_slice is unsigned Exp-Golomb; zero starts with a one.
            first = bool(payload[header + 1] & 128)
            if first != (picture is None) or picture not in (None, kind):
                raise ValueError('expected one complete picture')
            picture = kind
        elif picture is not None or kind not in (6, 7, 8, 9, 12):
            raise ValueError('unsupported or misplaced NAL')
        elif kind == 7:
            sps = True
        elif kind == 8 and sps:
            pps = True
        if pos < 0:
            if picture is None:
                raise ValueError('missing picture')
            return picture == 5 and pps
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


def _open_decoder():
    # Do not inherit the output FD. Bound native allocations, including reference
    # frames, independently of any dimensions advertised by the sender.
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    import av
    codec = av.CodecContext.create('h264', 'r')
    codec.thread_count = 1
    codec.options = {'max_pixels': '2228224', 'err_detect': 'explode'}
    codec.open()
    return codec, av.Packet


def _worker(width, height):
    codec, packet = _open_decoder()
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
            if frame.is_corrupt or frame.width * frame.height > 1920 * 1080:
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

    def __init__(self, width, height):
        self.size = width * height * 3 // 2
        self.sock, child = socket.socketpair()
        self.proc = None
        try:
            with child:
                self.proc = subprocess.Popen(
                    [sys.executable, '-I', __file__, str(width), str(height)],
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


def loopback_demanded(path):
    """Return True/False when a QEMU guest owns the loopback; None otherwise.

    QEMU's V4L2 usb-video backend keeps the loopback open from VM boot, and
    mmaps its buffers only between VIDIOC_STREAMON and VIDIOC_STREAMOFF.
    """
    if not isinstance(path, str) or not path:
        return None
    own = str(os.getpid())
    qemu_found = False
    try:
        entries = os.listdir('/proc')
    except OSError:
        return None
    for pid in entries:
        if not pid.isdecimal() or pid == own:
            continue
        try:
            with os.scandir(f'/proc/{pid}/fd') as descriptors:
                opened = False
                for entry in descriptors:
                    try:
                        if os.readlink(entry.path) == path:
                            opened = True
                            break
                    except OSError:
                        continue
            if not opened:
                continue
            with open(f'/proc/{pid}/comm', encoding='utf-8', errors='replace') as fh:
                comm = fh.read().strip()
        except OSError:
            continue
        if comm.startswith('qemu-system-'):
            qemu_found = True
            try:
                with open(f'/proc/{pid}/maps', encoding='utf-8', errors='replace') as fh:
                    if any(line.rstrip().endswith(' ' + path) for line in fh):
                        return True
            except OSError:
                return True
        else:
            return True
    return False if qemu_found else None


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
            self.write(self.black)
        except BaseException:
            os.close(fd)
            raise

    def write(self, frame):
        if len(frame) != self.size or os.write(self.fd, frame) != self.size:
            raise OSError('incomplete NV12 frame')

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

    def __init__(self, workspace_id, *, authorize, width, height, acquire_fd=None, rdev=None,
                 blurcam=None, pipewire=False):
        if any(type(n) is not int or n <= 0 or n % 2 or n > 1920 for n in (width, height)) \
                or width * height > 1920 * 1080:
            raise ValueError('invalid NV12 dimensions')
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
        self._blurcam = blurcam
        self._active = None
        self._latest = {}
        self._lock = threading.Lock()
        # Expire the previous picture even if a new one is still in inference.
        self._publication = threading.Lock()
        self.visible_until_ns = None

    @staticmethod
    def decoder_available():
        # The listener's imports can include PYTHONPATH and user packages
        # unavailable to the isolated worker. Probe before accepting clients.
        try:
            subprocess.run([sys.executable, '-I', '-B', __file__, '--check-decoder'],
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

    def select(self, workspace_id, device_id, generation, role):
        """Host control only. Disconnect the previous selection before switching."""
        scope = _scope(workspace_id, device_id, generation, role)
        with self._lock:
            if (workspace_id != self._workspace or self._active is not None
                    or generation <= self._latest.get(device_id, -1)
                    or self._authorize(*scope) is not True):
                raise PermissionError('camera selection denied')
            if self._blurcam is not None:
                # A preview is not a reservation. If the mandatory processor
                # disappeared, do not even start a decoder for this join.
                from fleet_blurcam import BlurCam
                BlurCam.check_installation(self._blurcam)
            with ExitStack() as stack:
                self._decoder = _Decoder(*self._dimensions)
                stack.callback(self._decoder.close)
                self._blur = None
                if self._blurcam is not None:
                    self._blur = BlurCam(self._blurcam, *self._dimensions)
                    stack.callback(self._blur.close)
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during startup')
                if self._pipewire:
                    from fleet_pipewire import VideoSource
                    self._output = VideoSource(self._workspace, *self._dimensions)
                else:
                    self._output = _Loopback(self._acquire(), self._rdev, *self._dimensions)
                stack.callback(self._output.close)
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during publication setup')
                self._resources = stack.pop_all()
            self._active = scope
            self._latest[device_id] = generation
            self._timestamp = -1
            self._waiting = True

    def _stop(self):
        with self._publication:
            self._active = None
            self.visible_until_ns = None
        self._resources.close()

    def disconnect(self, workspace_id, device_id, generation, role):
        """Also call on consent withdrawal, stream loss, pause and shutdown."""
        scope = _scope(workspace_id, device_id, generation, role)
        with self._lock:
            if scope != self._active:
                return False
            self._stop()
            return True

    def _blank(self):
        if self.visible_until_ns is not None:
            self._output.write(self._output.black)
            self.visible_until_ns = None

    def expire_picture(self, *scope):
        """A wake-up can race a newer frame or a later selection."""
        with self._publication:
            if (self._active == scope and self.visible_until_ns is not None
                    and time.monotonic_ns() >= self.visible_until_ns):
                self._blank()

    def blank(self, *scope):
        """Blank the active loopback immediately when no consumer is streaming."""
        with self._lock:
            with self._publication:
                if self._active == scope:
                    self._blank()

    def push(self, workspace_id, device_id, generation, role, timestamp_ns, payload, *,
             capture_ns=None):
        """Return False while waiting for an IDR or dropping a late picture.
        capture_ns is the host's estimate, never a peer clock reading. Errors on
        active media revoke the route; wrong-scope packets cannot disturb it.
        """
        deadline = (time.monotonic_ns() if capture_ns is None else capture_ns) + MAX_AGE_NS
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
                if not _restart(payload) and self._waiting:
                    return False
                # Decode even late deltas to preserve the reference chain, but
                # do not spend a blur pass on them or renew the live lease.
                frame = self._decoder.decode(payload)
                self._waiting = False
                if self._authorize(*scope) is not True:
                    raise PermissionError('camera consent expired during decode')
                if self._blur is not None:
                    if time.monotonic_ns() >= deadline:
                        with self._publication:
                            self._blank()
                        return False
                    frame = self._blur.process(frame)
                with self._publication:
                    if self._authorize(*scope) is not True:
                        raise PermissionError('camera consent expired during processing')
                    if time.monotonic_ns() >= deadline:
                        self._blank()
                        return False
                    if self._pipewire:
                        self._output.write(frame, deadline_ns=deadline)
                    else:
                        self._output.write(frame)
                    self.visible_until_ns = deadline
                    return True
            except BaseException:
                self._stop()
                raise


if __name__ == '__main__':
    if sys.argv[1:] == ['--check-decoder']:
        _open_decoder()
    else:
        _worker(int(sys.argv[1]), int(sys.argv[2]))
