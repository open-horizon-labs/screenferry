"""Private local PCM handoff. Only the controller that spawned this endpoint can arm it."""
import asyncio
import os
import socket
import struct
import time

from aux_channels import PCM_BYTES
from fleet_audio import FRAME_MS, MAX_AGE_MS


_TAG = {'mic': b'M', 'speaker': b'S'}
_START = struct.Struct('!Q')
_LIFETIME_US = 1800 * 1_000_000


def _now_us():
    # Same suspend-aware clock as the endpoint's capture and playback timestamps.
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000


def request(control, roles):
    """Give the endpoint only the writer; no previous request can fill this reader."""
    reader, writer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    try:
        with writer:
            writer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 * PCM_BYTES)
            writer.setblocking(False)
            packet = _START.pack(_now_us()) + b''.join(_TAG[role] for role in roles)
            socket.send_fds(control, [packet], [writer.fileno()])
        return reader
    except OSError:
        reader.close()
        raise


class CaptionTap:
    """Own one optional subscriber on the audio loop, never a media task or queue."""

    def __init__(self, fd, selection):
        self.control = socket.socket(fileno=fd)
        self.control.set_inheritable(False)
        self.control.setblocking(False)
        self.allowed = b''.join(tag for role, tag in _TAG.items() if role in selection)
        self.loop = asyncio.get_running_loop()
        self.writer = None
        self.loop.add_reader(self.control, self._receive)

    def _disarm(self):
        if self.writer is not None:
            self.timer.cancel()
            self.loop.remove_reader(self.writer)
            self.writer.close()
            self.writer = None

    def close(self):
        self._disarm()
        if self.control.fileno() >= 0:
            self.loop.remove_reader(self.control)
            self.control.close()

    def _receive(self):
        try:
            packet, fds, flags, _ = socket.recv_fds(self.control, _START.size + 2, 1, socket.MSG_CMSG_CLOEXEC)
        except BlockingIOError:
            return
        except OSError:
            self.close()
            return
        self._disarm()
        tags = packet[_START.size:]
        if (len(fds) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                or not tags or not set(tags).issubset(self.allowed)):
            for fd in fds:
                os.close(fd)
            self.close()  # Includes EOF on loss of the parent.
            return
        self.start, = _START.unpack_from(packet)
        now = _now_us()
        self.expires = self.start + _LIFETIME_US
        if not self.start <= now < self.expires:
            os.close(fds[0])
            return
        self.tags = tags
        self.writer = socket.socket(fileno=fds[0])
        self.writer.set_inheritable(False)
        # Any input (including EOF) revokes the one-way channel, even in silence.
        self.loop.add_reader(self.writer, self._disarm)
        self.timer = self.loop.call_later((self.expires - now) / 1_000_000, self._disarm)

    def send(self, role, captured, pcm):
        if self.writer is None:
            return
        now = _now_us()
        # Loop timers can pause across suspend. Check the hard deadline on every frame.
        if now >= self.expires:
            self._disarm()
            return
        tag = _TAG[role]
        if (tag not in self.tags or captured < self.start + FRAME_MS * 1000
                or not 0 <= now - captured <= MAX_AGE_MS * 1000):
            return
        try:
            self.writer.sendmsg((tag, pcm), (), socket.MSG_DONTWAIT)
        except OSError:
            # Includes a full socket. Never block the shared route or retry stale audio.
            self._disarm()
