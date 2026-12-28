"""Read role bits from the signed-in guest, never camera frames or audio."""
import asyncio

from remote_shell import ssh


class WindowsDemand:
    def __init__(self, alias):
        self.alias = alias
        self.camera = False
        self.audio = 0
        self.changed = asyncio.Event()
        self._audio_known = self._camera_known = False

    def update(self, status):
        # Unknown on an older or unsupported endpoint preserves the explicitly
        # selected route. Losing evidence after support was proven means idle.
        if ord('0') <= status <= ord('7'):
            bits = status - ord('0')
            audio, camera = bits & 3, bool(bits & 4)
        elif ord('A') <= status <= ord('D'):
            audio, camera = status - ord('A'), None
        elif status in b'ae':
            audio, camera = None, status == ord('e')
        elif status == ord('?'):
            audio = camera = None
        else:
            raise ValueError('Invalid Windows demand status')
        self._audio_known |= audio is not None
        self._camera_known |= camera is not None
        self.camera = camera if camera is not None else not self._camera_known
        self.audio = audio if audio is not None else (0 if self._audio_known else 3)
        self.changed.set()

    async def monitor(self):
        from fleet_vm import _stop
        proc = await asyncio.create_subprocess_exec(
            *ssh(self.alias, 'screenferry-accessibility.exe', '--media-demand'),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            # Old CLIs reject this option with usage (exit 2). An SSH failure,
            # a malformed status or a missed heartbeat is not a legacy guest.
            first = True
            while True:
                async with asyncio.timeout(7 if first else 3):
                    status = await proc.stdout.read(1)
                    if not status:
                        if first and await proc.wait() == 2:
                            self.update(ord('?'))
                            return
                        raise BrokenPipeError('Windows demand monitor disconnected')
                self.update(status[0])
                first = False
        finally:
            proc.stdin.close()
            await _stop(proc)

    async def serve(self, reader, done, publish):
        eof = asyncio.create_task(reader.read(1))
        closed = asyncio.create_task(done.wait())
        eof.add_done_callback(lambda _: self.changed.set())
        closed.add_done_callback(lambda _: self.changed.set())
        try:
            while True:
                await self.changed.wait()
                self.changed.clear()
                if eof.done() or done.is_set():
                    return
                await publish(self.audio)
        finally:
            eof.cancel()
            closed.cancel()
            await asyncio.gather(eof, closed, return_exceptions=True)
