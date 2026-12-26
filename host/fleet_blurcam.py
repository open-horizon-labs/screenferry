"""One offline BlurCam processor per authorized camera generation."""

import os
from pathlib import Path
import socket
import struct
import subprocess
import time

from fleet_camera import _receive

_MODE = '--screenferry-nv12'


class BlurCam:
    """Use only the host-configured recipe adapter and its adjacent venv.

    The private stream carries one fixed-size NV12 frame at a time. The child
    never receives an output descriptor, a device name or a capture command.
    """

    @staticmethod
    def _adapter(path):
        script = Path(path)
        if not script.is_absolute() or script.name != 'blurcam-nv12.py':
            raise ValueError('expected absolute path to installed blurcam-nv12.py')
        # Older physical-camera recipes use the same filename and model.
        # Never start one as a filter. The BC12 handshake still establishes
        # actual support after selection, not this read-only compatibility check.
        if not script.is_file() or _MODE.encode() not in script.read_bytes():
            raise OSError('BlurCam needs the offline --screenferry-nv12 adapter')
        return script.parent / 'venv/bin/python', script

    @classmethod
    def check_installation(cls, path):
        # Mirror the recipe's offline --screenferry-nv12 mode. No child,
        # download, camera or model load before the user chooses this role.
        python, _ = cls._adapter(path)
        cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
        model = cache / 'blurcam/onnx/model.onnx'
        for item, mode in ((python, os.X_OK), (model, os.R_OK)):
            if not item.is_file() or not item.stat().st_size or not os.access(item, mode):
                raise OSError('incomplete offline BlurCam installation')

    def __init__(self, path, width, height):
        python, script = self._adapter(path)
        ready = struct.pack('!4sHH', b'BC12', width, height)
        self.size = width * height * 3 // 2
        self.sock, child = socket.socketpair()
        self.proc = None
        try:
            with child:
                self.proc = subprocess.Popen(
                    [python, '-I', '-B', script, _MODE, str(width), str(height)],
                    stdin=child, stdout=subprocess.DEVNULL, close_fds=True)
            if _receive(self.sock, len(ready), time.monotonic() + 3) != ready:
                raise OSError('BlurCam failed NV12 negotiation')
        except BaseException:
            self.close()
            raise

    def process(self, nv12):
        try:
            if len(nv12) != self.size:
                raise ValueError('expected one packed NV12 frame')
            deadline = time.monotonic() + 0.5
            self.sock.settimeout(0.5)
            self.sock.sendall(nv12)
            filtered = _receive(self.sock, self.size, deadline)
            if filtered == nv12:
                # A covered camera can legitimately produce the same privacy
                # black as the loopback. Never pass through a content echo.
                pixels = self.size * 2 // 3
                if (filtered.count(16, 0, pixels) != pixels
                        or filtered.count(128, pixels) != pixels // 2):
                    raise OSError('BlurCam returned an unchanged frame')
            return filtered
        except BaseException:
            # A partial or delayed reply must never become the next picture.
            self.close()
            raise

    def close(self):
        self.sock.close()
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(timeout=1)
            self.proc = None
