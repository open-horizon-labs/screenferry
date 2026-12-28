"""Media-only control and AUX1 for one private workspace, on one asyncio loop.

The caller authenticates control and checks the exact requested role set.
Only AUX1 owns its writer. Control EOF, an unexpected control byte or loss of
any requested lane ends that selection, never a display or another device.
"""
import asyncio
from contextlib import suppress
import os
import re
import secrets
import shutil
import subprocess
import time

from aux_channels import AuxChannels
from fleet_audio import FRAME_MS, LEASE_MS, MAX_AGE_MS, SILENCE, FleetAudio, Frame, Grant
from fleet_camera import FleetCamera, loopback_demanded
import fleet_pipewire


STARTUP = 8.0
AUDIO = frozenset(('mic', 'speaker'))
MEDIA = AUDIO | {'camera'}
_FAILURES = (OSError, ValueError, RuntimeError, EOFError, subprocess.SubprocessError, ImportError)


class _CaptureClock:
    """Map one lane's sender clock to host time using its least delayed arrival."""

    def __init__(self, *, first_by_us=None):
        self.first_by_us = first_by_us
        self.offset_us = None
        self.arrival_us = None

    def capture_us(self, us, now_us):
        offset = now_us - us
        if self.offset_us is not None:
            # Allow 1000 ppm of clock drift on long calls, not network stalls.
            offset = min(offset, self.offset_us + (now_us - self.arrival_us) // 1000)
        elif self.first_by_us is not None:
            offset = min(offset, self.first_by_us - us)
        self.arrival_us = now_us
        self.offset_us = offset
        return us + offset


class _Route:
    def __init__(self, session, leases, valid):
        self.session = session
        self.leases = leases
        self.valid = valid
        self.ready = asyncio.Event()
        self.done = asyncio.Event()
        self.finished = asyncio.Event()
        self.deadlines = {}
        self.grants = {}
        self.linux_audio = False
        self.guest_demand = None
        self.audio_demand = None  # Legacy shares never open DEMAND1.
        self.waiter = None
        self.clocks = {role: _CaptureClock() for role in leases if role in ('mic', 'camera')}
        self.camera = None
        self.camera_binding = None
        self.camera_demanded = None
        self.picture = asyncio.Event() if 'camera' in leases else None
        self.scope = session.workspace_id, session.device_id, session.generation, 'camera'

    def matches(self, binding):
        return (binding.workspace_id == self.session.workspace_id and
                binding.device_id == self.session.device_id and
                binding.generation == self.session.generation and binding.role in self.deadlines)


class _Recording:
    """Optional, separately consented tap. The adapter verifies exact live links.

    All methods must be nonblocking. open(mic_session, speaker_session,
    mic_node, speaker_node) returns None until explicitly consented; retire
    cancels pending approval. sink.write(role, monotonic_ns, pcm) returns
    False on withdrawal. sink.close ends active consent. A new endpoint
    (including a reconnect of the same device) requires new authorization.
    """
    def __init__(self, adapter):
        self.adapter = adapter
        self.pair = None
        self.sink = None
        self.retry = 0

    def _close(self):
        if self.sink is not None:
            sink, self.sink = self.sink, None
            with suppress(*_FAILURES):
                sink.close()

    def retire(self):
        self._close()
        if self.pair:
            with suppress(*_FAILURES):
                self.adapter.retire(*self.pair)
            self.pair = None
            self.retry = 0

    def offer(self, owners, audio, now, mic, speaker):
        if now < self.retry:
            return
        try:
            if self.sink is None:
                # A pending preview isn't a failure. Check approval on the
                # next duplex tick so we don't clip the first spoken words.
                # Losing either session retires this pair before reuse.
                if self.pair is None:
                    self.pair = owners['mic'].session, owners['speaker'].session
                self.sink = self.adapter.open(self.pair[0], self.pair[1], audio.mic_node, audio.speaker_node)
                if self.sink is not None:
                    self.pair = None  # approval is now owned by the active sink
                    # Drain any pre-consent mic slot and partial speaker quantum.
                    self.retry = time.monotonic_ns() // 1_000_000 + MAX_AGE_MS + 1
                return
            ns = now * 1_000_000
            if (self.sink.write('mic', ns, mic) is False or
                    self.sink.write('speaker', ns, speaker) is False):
                self._close()
                self.retry = now + 1000
        except _FAILURES:
            self._close()
            self.retry = now + 1000


class FleetMedia:
    def __init__(self, roles, pair, *, camera=None, recording=None):
        self.roles = roles
        # Keep native decoder startup off the live audio loop during discovery.
        self._camera = camera if camera and FleetCamera.decoder_available() else None
        self._hevc = bool(self._camera and FleetCamera.decoder_available('hevc'))
        self._recording = _Recording(recording) if recording is not None else None
        self._routes = {}
        self._owners = {}
        self._audio = None
        self._standby = None
        self._startup_deadline = None
        self._ticker = None
        self._closed = False
        self._aux = AuxChannels(pair, self._authorize, self._consume, self._produce,
                                self._lost, startup_timeout=STARTUP,
                                camera_demand=self._camera_demand, camera_start=self._camera_start)

    async def _camera_start(self, binding):
        route = self._owners['camera']
        route.camera_binding = binding
        settings = self._camera
        # HEVC encoders require at least one 16x16 coding tree unit.
        hevc = binding.offer_hevc and self._hevc and min(settings['width'], settings['height']) >= 16
        blurred = binding.blurred and settings.get('trust_sender_blur') is True
        await asyncio.to_thread(route.camera.select, *route.scope,
                                codec='hevc' if hevc else 'h264', skip_blur=blurred)
        if not (binding.negotiate or binding.offer_hevc or binding.blurred):
            return b'AUX1 OK\n'
        options = (' hevc' if hevc else '') + (' blurred' if blurred else '')
        fps = settings.get('fps', 30 if settings.get('pipewire') else 15)
        return f"AUX1 OK{options} cam={settings['width']}x{settings['height']}@{fps}\n".encode('ascii')

    async def _camera_demand(self, binding):
        if binding.role != 'camera' or not self._camera or self._camera.get('pipewire'):
            return None
        probe = self._camera.get('demand_check')
        if not callable(probe) and self._camera.get('demand') is not True:
            return None
        route = self._owners.get('camera')
        if not route or not route.matches(binding):
            return None
        # Procfs can be slow on a busy VM host. Never stall the audio loop
        # or interpret an unavailable probe as permission to start/keep filming.
        demanded = (route.guest_demand is None or route.guest_demand.camera) and (
            probe() if callable(probe) else await asyncio.to_thread(
                loopback_demanded, self._camera.get('path'), windows=self._camera.get('windows', False)))
        if self._owners.get('camera') is not route:
            return None
        previous = route.camera_demanded
        route.camera_demanded = demanded is True
        if not route.camera_demanded:
            route.deadlines['camera'] = time.monotonic() + STARTUP
            if previous is True and route.camera is not None:
                route.camera.blank(*route.scope)
        elif previous is False:
            route.clocks['camera'] = _CaptureClock()
            route.deadlines['camera'] = max(route.deadlines.get('camera', 0), time.monotonic() + STARTUP)
        return route.camera_demanded

    async def serve(self, line, reader, writer):
        # Codec worker failure and a dead PipeWire child close just like EOF.
        with suppress(EOFError, subprocess.SubprocessError, RuntimeError):
            await self._aux.serve(line, reader, writer)

    async def serve_verified(self, reader, writer, binding):
        """The listener derives the binding from verified tailnet membership."""
        with suppress(EOFError, subprocess.SubprocessError, RuntimeError):
            await self._aux.serve_verified(reader, writer, binding)

    async def serve_demand(self, reader, writer, device_id, generation, valid, *, windows=False):
        """One read-only demand subscription per granted audio generation."""
        route = self._routes.get(device_id)
        if (not route or not route.deadlines or route.session.generation != generation
                or route.audio_demand is not None or not valid() or not self._live(route)
                or (route.guest_demand is None if windows else not route.linux_audio)):
            raise PermissionError
        selected = (1 if 'mic' in route.leases else 0) | (2 if 'speaker' in route.leases else 0)
        if not selected:
            raise PermissionError

        route.audio_demand = 0
        announced = False

        async def publish(mask):
            nonlocal announced
            if (not valid() or self._routes.get(device_id) is not route or not self._live(route)
                    or self.endpoint_pids() != pids):
                raise BrokenPipeError('Audio demand authorization ended')
            if type(mask) is not int or not 0 <= mask <= 3:
                raise ValueError('Invalid audio demand mask')
            mask &= selected
            if announced and mask == route.audio_demand:
                return
            route.audio_demand = mask
            writer.write(bytes((ord('0') + mask,)))
            announced = True
            async with asyncio.timeout(1):
                await writer.drain()

        try:
            pids = self.endpoint_pids()
            if windows:
                await route.guest_demand.serve(reader, route.done, publish)
            else:
                from fleet_audio_demand import serve
                await serve(reader, route.done, route.session.workspace_id, AUDIO.intersection(route.leases),
                            pids, publish)
        except PermissionError as exc:
            # DENIED means unsupported to a legacy-compatible sender. Never
            # send it for a failure after admitting this subscription.
            raise BrokenPipeError('Audio demand monitor denied') from exc
        finally:
            self._stop(route)
            if not announced and not writer.is_closing():
                writer.write(b'!')

    def _live(self, route):
        return (not route.done.is_set() and route.valid() and
                (not route.deadlines or time.monotonic() < min(route.deadlines.values())) and
                all(self.roles.permits(route.session, role, lease)
                    for role, lease in route.leases.items()))

    def _authorize(self, binding):
        route = self._owners.get(binding.role)
        if route and route.matches(binding) and self._live(route):
            return route.deadlines[binding.role]
        return None

    def _lost(self, binding):
        route = self._owners.get(binding.role)
        if route and route.matches(binding):
            self._stop(route)

    def _stop(self, route):
        if route.done.is_set():
            return
        route.done.set()
        route.ready.set()
        if route.picture is not None:
            route.picture.set()
        self.roles.disconnect(route.session)
        self._aux.revoke(route.session.device_id, workspace_id=route.session.workspace_id)
        if self._recording and route.grants:
            self._recording.retire()
        if self._audio:
            for grant in route.grants.values():
                with suppress(OSError, RuntimeError):
                    self._audio.revoke(grant)

    def _audio_grant(self, route, role):
        grant = route.grants.get(role)
        if grant is None:
            s = route.session
            grant = Grant(s.workspace_id, s.device_id, s.generation, role)
            if not self._audio.grant(grant):
                raise PermissionError('audio route unavailable')
            route.grants[role] = grant
        elif not self._audio.refresh(grant):
            raise PermissionError('audio lease expired')
        return grant

    async def _consume(self, binding, us, payload):
        route = self._owners[binding.role]
        capture_us = route.clocks[binding.role].capture_us(us, time.monotonic_ns() // 1000)
        if binding.role == 'camera':
            if route.camera_demanded is False:
                return
            if await asyncio.to_thread(route.camera.push, *route.scope, us * 1000, payload,
                                       capture_ns=capture_us * 1000):
                route.deadlines['camera'] = time.monotonic() + 1.5
            # A newer picture can be pending its pacing slot without having
            # been published. Re-evaluate the wakeup, not the live lease.
            route.picture.set()
            return
        grant = self._audio_grant(route, 'mic')
        # Idle quanta renew the lane, but Opus history must not feed the mic
        # or keep the voice leveler live across a mute.
        if route.audio_demand is not None and not route.audio_demand & 1:
            payload = SILENCE
        if self._audio.submit(Frame(grant, capture_us // 1000, payload)):
            route.deadlines['mic'] = time.monotonic() + LEASE_MS / 1000

    async def _produce(self, binding):
        route = self._owners['speaker']
        self._audio_grant(route, 'speaker')
        route.deadlines['speaker'] = time.monotonic() + LEASE_MS / 1000
        route.waiter = asyncio.get_running_loop().create_future()
        return await route.waiter

    def _observe(self, now, mic, speaker):
        self._recording.offer(self._owners, self._audio, now, mic, speaker)

    def _tick(self):
        route = self._owners.get('speaker')
        waiter = route.waiter if route and not route.done.is_set() else None
        sending = waiter is not None and not waiter.done()
        frame = self._audio.tick(observe=self._observe if sending and self._recording else None)
        if self._audio.last_sink_ms is not None:
            if time.monotonic_ns() // 1_000_000 - self._audio.last_sink_ms >= LEASE_MS:
                raise BrokenPipeError('private PipeWire graph stalled')
            if self._startup_deadline is not None:
                self._startup_deadline = None
                for owner in self._routes.values():
                    owner.ready.set()
        elif time.monotonic() >= self._startup_deadline:
            raise TimeoutError('private PipeWire graph did not start')
        if sending:
            if frame and frame.grant != route.grants['speaker']:
                raise PermissionError('stale speaker frame')
            demanded = route.audio_demand is None or route.audio_demand & 2
            waiter.set_result((time.monotonic_ns() // 1000, frame.payload if frame and demanded else SILENCE))

    async def _pump(self):
        # Keep the isolated pair alive and muted even while unselected. Removing
        # the nodes on phone loss would invite a call app to switch to defaults.
        while self._routes or self._audio:
            if not self._audio:
                await asyncio.sleep(FRAME_MS / 1000)
                self._expire_routes()
                continue
            try:
                # A free-running timer can straddle a PipeWire edge, reading
                # zero packets then two. Follow the actual graph clock instead.
                await self._audio.wait_for_graph()
                if self._audio.awaiting_mic():
                    # Let a simultaneous network arrival reach the mic slot.
                    # No extra queue, no delay for an already present frame.
                    await asyncio.sleep(.005)
                self._expire_routes()
                self._tick()
            except (OSError, RuntimeError):
                audio, self._audio = self._audio, None
                audio.close()
                for route in self._routes.values():
                    if AUDIO.intersection(route.leases):
                        self._stop(route)

    def _expire_routes(self):
        for route in self._routes.values():
            if not self._live(route):
                self._stop(route)

    def start_audio(self, workspace):
        # A dedicated guest needs silent virtual ports before it boots. This
        # starts no hardware, grants no role and creates no PipeWire links.
        if self._audio is None:
            bridge, self._standby = self._standby or FleetAudio(workspace), None
            self._audio = bridge.__enter__()
            self._startup_deadline = time.monotonic() + STARTUP
        self._start_pump()

    def _start_pump(self):
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.create_task(self._pump())

    def endpoint_pids(self):
        return self._audio.endpoint_pids() if self._audio else {}

    def _camera_output(self, workspace, route=None):
        # Construction validates the configured destination. Only select()
        # opens it, starts the processor and publishes a source.
        settings = self._camera
        if not isinstance(settings, dict) or not {'width', 'height'} <= settings.keys():
            raise ValueError('missing camera pin')
        pipewire = settings.get('pipewire', False)
        fps = settings.get('fps', 30 if pipewire else 15)
        acquire = None
        if pipewire is True:
            if 'path' in settings or 'rdev' in settings:
                raise ValueError('select one camera output')
        else:
            path = settings.get('path')
            if not isinstance(path, str) or not re.fullmatch(r'/dev/video[0-9]+', path):
                raise ValueError('invalid camera pin')

            def acquire():
                return os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)

        def authorized(*scope):
            return (route is not None and scope == route.scope and self._live(route) and
                    (route.camera_binding is None or not self._aux.input_ended(route.camera_binding)))

        return FleetCamera(workspace, authorize=authorized, acquire_fd=acquire,
                           rdev=settings.get('rdev'), pipewire=pipewire,
                           width=settings['width'], height=settings['height'], fps=fps,
                           blurcam=settings.get('blurcam'),
                           trust_sender_blur=settings.get('trust_sender_blur', False))

    def linux_roles(self, workspace, device):
        """Configured, free directions only. Never open a device or reserve a role."""
        if self._closed or device in self._routes:
            return []
        graph = fleet_pipewire.listening(workspace)
        roles = []
        if graph and (self._audio or all(shutil.which(tool, path=os.defpath) for tool in ('stdbuf', 'pw-cat'))):
            # Prepare the selected DSP only once, without starting PipeWire.
            if not self._audio and not self._standby:
                self._standby = FleetAudio(workspace)
            roles.extend(role for role in ('mic', 'speaker') if self.available(device, role))
        if self.camera_available(workspace, device, graph):
            roles.append('camera')
        return roles

    def camera_available(self, workspace, device, graph=None):
        """Check the pinned camera without starting or probing any audio routes."""
        if not self._camera or not self.available(device, 'camera'):
            return False
        try:
            output = self._camera_output(workspace)
            if self._camera.get('pipewire') and not (fleet_pipewire.listening(workspace) if graph is None else graph):
                return False
            output.check_installation(self._camera.get('path'))
        except (ValueError, OSError, ImportError):
            return False
        return True

    async def _prepare(self, route):
        if 'camera' in route.leases:
            route.camera = self._camera_output(route.session.workspace_id, route)
            await asyncio.to_thread(route.camera.prepare, *route.scope)
        needs_audio = not AUDIO.isdisjoint(route.leases)
        if needs_audio:
            self.start_audio(route.session.workspace_id)
            if 'mic' in route.leases and not self._audio.mic_available:
                raise PermissionError('microphone processing unavailable')
        else:
            self._start_pump()
        if needs_audio and self._startup_deadline is not None:
            # Unlinked sinks on the private dummy driver produce silence. No
            # bytes means pw-cat or the graph is not ready: never grant early.
            await route.ready.wait()
        if not self._live(route):
            raise PermissionError('media authorization lost')

    def available(self, device_id, role):
        # Each device gets one media session, even if a second request would
        # use disjoint roles. Keep directions busy until teardown completes.
        audio = self._audio or self._standby
        return (not self._closed and device_id not in self._routes and
                (role != 'mic' or audio is None or audio.mic_available) and
                role not in self._owners and self.roles.selected(role, None) is None)

    def _select(self, device_id, requested, valid):
        if (not requested or not requested <= MEDIA or not valid() or
                not all(self.available(device_id, role) for role in requested)):
            raise PermissionError('media route unavailable')
        session = self.roles.connect(device_id, secrets.token_hex(16), allowed_roles=requested,
                                     channel='media')
        try:
            leases = self.roles.select(session, *requested)
        except (PermissionError, ValueError):
            self.roles.disconnect(session)
            raise
        route = _Route(session, leases, valid)
        self._routes[device_id] = route
        for role in requested:
            self._owners[role] = route
        return route

    async def _watch_camera(self, route):
        # A quiet lane sends no late packet to black out the previous frame.
        # Keep this separate from the audio clock and the longer camera lease.
        while not route.done.is_set():
            route.picture.clear()
            until = route.camera.next_action_ns
            if until is None:
                await route.picture.wait()
                continue
            delay = until - time.monotonic_ns()
            if delay <= 0:
                if await asyncio.to_thread(route.camera.expire_picture, *route.scope):
                    route.deadlines['camera'] = time.monotonic() + 1.5
                continue
            # Only cancel the waiter, never the owner of the active MEDIA1 lease.
            waiter = asyncio.create_task(route.picture.wait())
            try:
                await asyncio.wait((waiter,), timeout=delay / 1e9)
            finally:
                if not waiter.done():
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)

    async def session(self, reader, writer, device_id, requested, valid, *, linux=False, guest_demand=None):
        route = eof = monitor = None
        try:
            try:
                route = self._select(device_id, requested, valid)
                route.guest_demand = guest_demand
                eof = asyncio.create_task(reader.read(1))
                eof.add_done_callback(lambda _: self._stop(route))
                async with asyncio.timeout(STARTUP):
                    await self._prepare(route)
                    if guest_demand is not None:
                        monitor = asyncio.create_task(guest_demand.monitor())
                        monitor.add_done_callback(lambda task: self._stop(route)
                                                  if not task.cancelled() and task.exception() else None)
            except _FAILURES:
                if route:
                    self._stop(route)
                writer.write(b'DENIED\n')
                async with asyncio.timeout(STARTUP):
                    await writer.drain()
                return
            route.deadlines = dict.fromkeys(requested, time.monotonic() + STARTUP)
            route.linux_audio = linux and not AUDIO.isdisjoint(requested)
            writer.write(f'GRANTED {route.session.generation}\n'.encode('ascii'))
            async with asyncio.timeout(STARTUP):
                await writer.drain()
            if route.camera:
                await self._watch_camera(route)
            else:
                await route.done.wait()
        finally:
            if route:
                self._stop(route)
                try:
                    eof.cancel()
                    await asyncio.gather(eof, return_exceptions=True)
                    if monitor:
                        monitor.cancel()
                        await asyncio.gather(monitor, return_exceptions=True)
                    if route.camera:
                        await asyncio.to_thread(route.camera.disconnect, *route.scope)
                finally:
                    for role in route.leases:
                        del self._owners[role]
                    del self._routes[device_id]
                    route.finished.set()

    async def close(self):
        self._closed = True
        routes = tuple(self._routes.values())
        for route in routes:
            self._stop(route)
        await asyncio.gather(*(route.finished.wait() for route in routes))
        if self._ticker:
            self._ticker.cancel()
            await asyncio.gather(self._ticker, return_exceptions=True)
        if self._audio:
            self._audio.close()
            self._audio = None
        if self._standby:
            self._standby.close()
            self._standby = None
