"""A private listener for one persistent workspace. No desktop or media defaults."""
import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
import hmac
import logging
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess

import fleet_tailnet
from aux_channels import Binding
from broker import runtime
from devices import fleet_output
from fleet_apps import LiveControl, WindowBaton
from fleet_config import Grant, DEVICE
from fleet_media import AUDIO, FleetMedia
from fleet_pipewire import remote_name
from fleet_roles import WorkspaceRoles, AGENT, MEDIA, INPUT, valid_spatial_roles
from fleet_workspace import HeadlessSession, Workspace
from ipad_wifi import _Route


class DisplayRoute(_Route):
    """Reuse the paired iPad DATA challenge without granting LAN authority."""

    drain_timeout = 8

    def __init__(self, grant, writer, valid):
        super().__init__(grant.device, None, writer, True)
        self.target = grant.target
        self._valid = valid
        self.retired = asyncio.Event()
        self.requested = False
        self.resume = False
        self.spatial = None
        self.attachment = None
        self.viewer = None

    def allowed(self):
        return not self.writer.is_closing() and self._valid()

    async def drain(self, writer):
        if not writer.transport.get_write_buffer_size():
            await writer.drain()
            return
        try:
            async with asyncio.timeout(self.drain_timeout):
                await writer.drain()
        except TimeoutError:
            # The relay may time out before the VM sender does. In that case
            # it sees EOF, not TimeoutError, so retire the stale CONTROL here.
            if self.target == 'windows':
                self.writer.transport.abort()
            raise

    async def request(self, command):
        result = await super().request(command)
        if command == 'START':
            # Public instance ID, not a grant or the private DATA ticket.
            # Even the same CONTROL can attach a new DATA connection.
            self.attachment = secrets.token_hex(16)
        return result

    def release_data(self):
        if self.viewer:
            self.viewer.close()
            self.viewer = None
        self.attachment = None
        # TLS close() would keep flushing stale video to a stalled peer.
        self.data.transport.abort()
        super().release_data()

    async def local(self, reader, writer):
        if not self.requested:
            writer.close()
            return
        guard = self.spatial
        if guard and (self.local_task or guard.fileno() < 0):
            writer.close()
            return
        try:
            await super().local(reader, writer)
        finally:
            writer.transport.abort()
            if guard:
                guard.close()


@dataclass
class Screen:
    output: str
    target: str
    queue: asyncio.Queue | None
    owner: asyncio.Task
    spatial: bool = False
    head: int | None = None
    ready: bool = False
    keyboard: bool = False
    mirror: bool = False

    def presented(self):
        self.ready = True


class Service:
    def __init__(self, config):
        self.config = config
        self.workspace = config.workspace
        self._identity = None
        settings = config.settings
        self.linux = None
        if 'linux' in settings:
            self.linux = Workspace(HeadlessSession(self.workspace, 'seatless', **settings['linux']))
        self.roles = WorkspaceRoles(self.workspace)
        self.grants = config.grants()
        self.controls = {}
        self.live = {target: LiveControl() for target in ('windows', 'macos')}
        self.screens = {}
        self.clients = set()
        self.publisher = None
        recording = None
        if settings.get('recording'):
            from call_memory.live.fleet_routes import Recording
            recording = Recording(self.workspace, **settings['recording'])
        self.recording = recording
        camera = dict(settings['camera'], windows=config.windows_camera) if settings.get('camera') else None
        self.media = FleetMedia(self.roles, self.pair, camera=camera, recording=recording)
        self.windows_media = set(AUDIO) if config.windows_audio else set()
        if config.windows_camera:
            self.windows_media.add('camera')

    def pair(self, key):
        grant = self.grants.get(key)
        return (key, grant.token) if grant and grant.roles & MEDIA else None

    def connect(self, grant, channel, permissions):
        return self.roles.connect(grant.device, secrets.token_hex(16), channel=channel,
                                  allowed_roles=permissions)

    async def listen(self, port=47834):
        config = self.config
        if self.config.tailnet:
            self._identity = await asyncio.to_thread(fleet_tailnet.local_identity, config.address)
            self._certificate = ctx = await asyncio.to_thread(fleet_tailnet.certificate, config, self._identity)
            # A renewal applies to new handshakes only, never to active streams.
            def select_certificate(peer, name, initial):
                peer.context = self._certificate

            ctx.sni_callback = select_certificate
            binding = dict(sock=fleet_tailnet.listener(config.address, port))
        else:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(config.directory / 'host.pem', config.directory / 'host.key')
            binding = dict(host=config.address, port=port)
        if config.windows_audio:
            try:
                self.media.start_audio(self.workspace)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                logging.warning('Guest audio unavailable; keeping displays independent: %s', exc)
        return await asyncio.start_server(self.incoming, ssl=ctx, ssl_handshake_timeout=6,
                                          limit=4096, **binding)

    async def renew(self):
        while True:
            await asyncio.sleep(12 * 3600)
            try:
                self._certificate = await asyncio.to_thread(fleet_tailnet.certificate, self.config, self._identity)
            except (OSError, RuntimeError) as exc:
                logging.warning('Could not renew Tailscale certificate: %s', exc)

    async def refresh(self):
        last = None
        while True:
            if not self.config.tailnet:
                self.grants = await asyncio.to_thread(self.config.grants)
            if self.publisher:
                devices = {}
                for (role, _), lease in self.roles.snapshot().items():
                    devices.setdefault(lease.session.device_id, set()).add(role)
                if devices != last:
                    self.publisher.update(devices)
                    last = devices
            await asyncio.sleep(.25)

    async def incoming(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            if writer.get_extra_info('ssl_object') is None:
                return
            line = await asyncio.wait_for(reader.readline(), 6)
            if self.config.tailnet:
                await self._tailnet(line, reader, writer)
                return
            if line.startswith(b'AUX1 '):
                await self.media.serve(line, reader, writer)
                return
            if not line.endswith(b'\n'):
                return
            fields = line[:-1].decode('ascii').split(' ')
            if len(fields) < 4:
                return
            mode, key, token, *args = fields
            grant = self.grants.get(key)
            if grant is None or not hmac.compare_digest(token, grant.token):
                raise PermissionError

            def valid():
                return self.grants.get(key) == grant

            if (mode == 'ACCESS1' and args == [self.workspace, grant.target]
                    and 'accessibility' in grant.roles and grant.target in self.config.agents):
                await self.agent(reader, writer, grant, valid)
            elif mode == 'MEDIA1' and len(args) == 2 and args[0] == self.workspace:
                roles = frozenset(args[1].split(','))
                if not roles <= (grant.roles & MEDIA) or len(roles) != args[1].count(',') + 1:
                    raise PermissionError
                await self.media.session(reader, writer, key, roles, valid)
            elif mode == 'POINTER1' and len(args) == 3 and args[0] == self.workspace:
                await self.input_channel(reader, writer, grant, args[1], args[2], valid)
            elif mode == 'DATA' and len(args) == 2 and args[1] == 'PRIVATE':
                route = self.controls.get(key)
                if route and route.allowed():
                    await route.accept(reader, writer, args[0])
            elif (mode == 'CONTROL' and args == ['PRIVATE', self.workspace, grant.target]
                  and 'display' in grant.roles):
                await self.control(reader, writer, grant, valid)
            else:
                raise PermissionError
        except PermissionError:
            writer.write(b'DENIED\n')
        except (ValueError, TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logging.warning('Fleet connection ended: %s', exc)
        finally:
            self.clients.discard(task)
            writer.close()

    async def _tailnet(self, line, reader, writer):
        if self._identity is None or not line.startswith(b'TAILNET ') or not line.endswith(b'\n'):
            raise PermissionError
        fields = line[:-1].decode('ascii').split(' ')
        if len(fields) < 4 or fields[2] != self.workspace:
            raise PermissionError
        _, mode, _, target, *args = fields
        if target not in self.config.targets and not (mode == 'ACCESS1' and target in self.config.agents):
            raise PermissionError
        device = await fleet_tailnet.identify(writer, self.config.address, self._identity)
        owner = asyncio.current_task()

        def valid():
            return (not owner.cancelling() and not writer.is_closing()
                    and not reader.at_eof() and not reader.exception())

        if not valid():
            raise PermissionError
        watcher = asyncio.create_task(fleet_tailnet.watch(writer, self.config.address, self._identity, device, owner))
        try:
            if mode == 'ID' and not args:
                writer.write(f'ID {device}\n'.encode('ascii'))
                await writer.drain()
            elif mode == 'ACCESS1' and not args:
                if target not in self.config.agents and not self.viewers(target):
                    raise PermissionError
                await self.agent(reader, writer, Grant(device, target, AGENT, ''), valid)
            elif mode == 'VIEWER1' and len(args) == 1:
                from agent_api import Viewer
                route = self.controls.get(device)
                if (not route or route.target != target or not route.allowed()
                        or not route.attachment or route.viewer or not route.data_ticket
                        or not hmac.compare_digest(route.data_ticket, args[0])):
                    raise PermissionError
                # Bind the reverse channel to this verified node's exact DATA
                # connection. Its START ticket is never sent to an agent.
                viewer = route.viewer = Viewer(device, route.attachment, reader, writer, valid)
                try:
                    writer.write(b'OK\n')
                    await writer.drain()
                    await route.done.wait()
                finally:
                    if route.viewer is viewer:
                        route.viewer = None
                    viewer.close()
            elif (mode == 'LAUNCH1' and target == 'windows' and target in self.config.applications
                  and len(args) <= 1):
                from fleet_apps import serve_launch
                await serve_launch(writer, self.config.applications[target], valid, self.live[target], device, *args)
            elif mode in ('APPS1', 'APPS2', 'APPS3') and target in self.config.applications:
                from fleet_apps import serve
                seat = self.live[target]
                alias = self.config.applications[target]
                if mode == 'APPS3':
                    if target != 'windows' or len(args) != 2 or args[1] not in ('1', '2', '3'):
                        raise PermissionError
                    await serve(reader, writer, target, alias, args, valid, baton=WindowBaton(seat, device))
                elif mode == 'APPS2' and len(args) == 2 and args[1] == 'continue':
                    seat.continue_interrupted(device, args[0])
                    writer.write(b'OK\n')
                    await writer.drain()
                elif mode == 'APPS2':
                    if len(args) != 1:
                        raise PermissionError
                    with seat.attach(device, args[0]) as live:
                        await serve(reader, writer, target, alias, [args[0], '3'], valid, live=live)
                else:
                    if args and seat.owner and args[0] == seat.owner[1]:
                        raise PermissionError
                    node = device if target == 'windows' else None
                    with seat.legacy_input(node, app=True) if len(args) == 2 and args[1] != '0' else nullcontext():
                        await serve(reader, writer, target, alias, args, valid,
                                    inventory=seat.inventory if target == 'windows' and not args else None)
            elif (mode == 'DEMAND1' and len(args) == 1 and re.fullmatch('[1-9][0-9]{0,19}', args[0])
                  and (target == 'linux' or (target == 'windows' and self.config.windows_audio
                                             and target in self.config.applications))):
                await self.media.serve_demand(reader, writer, device, int(args[0]), valid,
                                              windows=target == 'windows')
            elif mode == 'MEDIA1' and not args and target == 'linux':
                roles = self.media.linux_roles(self.workspace, device)
                writer.write(('ROLES ' + (','.join(roles) or '-') + '\n').encode('ascii'))
                await writer.drain()
            elif mode == 'MEDIA1' and target == 'windows' and len(args) <= 1:
                roles = frozenset(args[0].split(',')) if args else frozenset()
                if args and (not roles <= self.windows_media or len(roles) != args[0].count(',') + 1):
                    raise PermissionError
                demand = None
                if target in self.config.applications and (
                        roles & AUDIO or ('camera' in roles and self.config.settings.get('camera', {}).get('demand'))):
                    from fleet_windows_demand import WindowsDemand
                    demand = WindowsDemand(self.config.applications[target])
                if not roles or roles & AUDIO:
                    from fleet_endpoint import guest_audio
                    await guest_audio(self.media, self.workspace, self.config.windows_audio,
                                      reader, writer, device, roles, valid, camera=self.config.windows_camera,
                                      guest_demand=demand)
                else:
                    await self.media.session(reader, writer, device, roles, valid, guest_demand=demand)
            elif mode in ('CONTROL', 'MEDIA1') and len(args) == 1:
                roles = frozenset(args[0].split(','))
                if len(roles) != args[0].count(',') + 1:
                    raise PermissionError
                # A one-shot display preference, never a role that could
                # authorize input, spatial control or another connection.
                resume = 'resume' in roles
                if resume:
                    if (mode != 'CONTROL' or target != 'linux' or not self.linux
                            or args[0].split(',')[:2] != ['display', 'resume']
                            or not roles <= INPUT | {'display', 'resume'}):
                        raise PermissionError
                    roles = roles - {'resume'}
                if mode == 'MEDIA1' and target == 'linux' and roles <= MEDIA:
                    await self.media.session(reader, writer, device, roles, valid, linux=True)
                elif (mode == 'CONTROL' and 'display' in roles
                      and (roles <= INPUT | {'display'} or
                           (target == 'linux' and self.linux and valid_spatial_roles(roles)))):
                    await self.control(reader, writer, Grant(device, target, roles, ''), valid, resume=resume)
                else:
                    raise PermissionError
            elif mode == 'DATA' and len(args) == 1:
                route = self.controls.get(device)
                if not route or route.target != target or not route.allowed():
                    raise PermissionError
                await route.accept(reader, writer, args[0])
            elif (mode == 'AUX1' and 2 <= len(args) <= 5
                  and ((target == 'linux' and args[1] in MEDIA)
                       or (target == 'windows' and args[1] in self.windows_media))
                  and re.fullmatch('[1-9][0-9]{0,19}', args[0])):
                try:
                    binding = Binding.from_lane(self.workspace, device, int(args[0]), *args[1:])
                except ValueError as exc:
                    raise PermissionError from exc
                await self.media.serve_verified(reader, writer, binding)
            elif (mode == 'POINTER1' and target == 'macos' and len(args) == 2
                  and args[0] in ('mouse', 'trackpad')):
                role, display = args
                grant = Grant(device, target, frozenset({role}), '')
                await self.input_channel(reader, writer, grant, role, device if display == 'self' else display, valid)
            elif (mode == 'POINTER1' and len(args) == 3 and args[0] in ('mouse', 'trackpad')
                  and target in ('linux', 'windows')):
                role, display, attachment = args
                grant = Grant(device, target, frozenset({role}), '')
                await self.input_channel(reader, writer, grant, role, display, valid, attachment=attachment)
            elif (mode == 'SCREENS1' and (not args or (len(args) == 1 and args[0] in ('mouse', 'trackpad')))
                  and target in ('linux', 'windows')):
                if not self.roles.selected(args[0] if args else 'keyboard', device):
                    for key, screen in self.screens.items():
                        route = self.input_route(key, screen, target, keyboard=not args)
                        if route:
                            head = '-' if screen.head is None else screen.head
                            writer.write(f'SCREEN {key} {route.attachment} {head}\n'.encode('ascii'))
                writer.write(b'END\n')
                await writer.drain()
            elif mode == 'KEYBOARD1' and len(args) == 2 and target in ('linux', 'windows'):
                grant = Grant(device, target, frozenset({'keyboard'}), '')
                await self.input_channel(reader, writer, grant, 'keyboard', args[0], valid, attachment=args[1])
            else:
                raise PermissionError
        finally:
            watcher.cancel()

    def viewers(self, target):
        return {r.viewer.window_id: r.viewer for r in self.controls.values()
                if r.target == target and r.allowed() and r.viewer and r.viewer.valid()}

    async def agent(self, reader, writer, grant, valid):
        from agent_api import serve_agent

        # A revoke unlinks the profile. Never let the periodic grant snapshot
        # authorize a reconnect, native action or reply after that point.
        def authorized():
            return valid() and (self.config.tailnet or self.config.grant(grant.device) == grant)

        if not authorized():
            raise PermissionError
        route = self.config.agents.get(grant.target)
        if grant.target == 'linux' and route:
            route = self.linux.pin
        session = self.connect(grant, 'accessibility', grant.roles)
        owner = asyncio.current_task()
        leases = self.roles.select(session, *grant.roles)

        def current():
            return (authorized() and not writer.is_closing() and not reader.at_eof() and not reader.exception()
                    and all(self.roles.permits(session, role, lease) for role, lease in leases.items()))

        async def watch():
            while current():
                await asyncio.sleep(.05)
            owner.cancel()

        watcher = asyncio.create_task(watch())
        try:
            options = {'viewers': lambda: self.viewers(grant.target)} if self.config.tailnet else {}
            if grant.target in self.config.applications:
                options['live'] = self.live[grant.target]
            await serve_agent(reader, writer, grant.target, route, grant.roles, current, **options)
        finally:
            watcher.cancel()
            self.roles.disconnect(session)

    async def control(self, reader, writer, grant, valid, *, resume=False):
        key = grant.device
        previous = self.controls.get(key)
        if previous is not None:
            # EOF invalidates authority before the sender and socket finish
            # detaching. Never evict a live CONTROL to make room.
            if previous.allowed():
                raise PermissionError
            async with asyncio.timeout(3):
                await previous.retired.wait()
            # Another waiter may already have claimed the new generation.
            if key in self.controls or not valid() or reader.at_eof() or writer.is_closing():
                raise PermissionError
        route = self.controls[key] = DisplayRoute(grant, writer, lambda: valid() and not reader.at_eof())
        route.resume = resume
        watcher = asyncio.create_task(route.watch(asyncio.current_task()))
        server = None
        try:
            if not await route.probe(reader):
                return
            # asyncio's path= form unlinks an existing socket. Bind explicitly
            # so that a second host can never take over another route.
            path = runtime() / f'wifi-{key}.sock'
            local = socket.socket(socket.AF_UNIX)
            try:
                local.bind(str(path))
                server = await asyncio.start_unix_server(route.local, sock=local)
            except BaseException:
                local.close()
                raise
            writer.write(b'READY\n')
            await route.drain(writer)
            while route.allowed():
                command = await reader.readline()
                if not command:
                    return
                if command != b'REQUEST\n' or not valid():
                    raise PermissionError
                try:
                    route.requested = True
                    seat = self.live.get(grant.target)
                    node = grant.device if grant.target == 'windows' else None
                    with seat.legacy_input(node) if seat and grant.roles & INPUT else nullcontext():
                        await self.display(grant, 'ipad:wifi:' + key, route.allowed)
                except (RuntimeError, OSError, ValueError, asyncio.IncompleteReadError,
                        subprocess.SubprocessError) as exc:
                    logging.warning('Display unavailable for %s (%s): %s', key, grant.target,
                                    str(exc) or type(exc).__name__)
                    # A silent VM stream can leave a half-open CONTROL that
                    # prevents the same device from establishing a fresh route.
                    if writer.is_closing() or (grant.target == 'windows' and isinstance(exc, TimeoutError)):
                        return
                    if 'spatial' in grant.roles:
                        writer.write(b'ERROR Spatial display unavailable. Check DCS9, the fleet Aquamarine plugin and native Apple AVE or VAAPI encoding.\n')
                    else:
                        writer.write(b'ERROR Display unavailable. Check the fleet host.\n')
                    await route.drain(writer)
                finally:
                    route.requested = False
                    # The sender may exit while START is pending or video is
                    # backpressured. Retire this relay before the next REQUEST.
                    task = route.local_task
                    if task:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
        finally:
            watcher.cancel()
            if server:
                server.close()
                path.unlink(missing_ok=True)
            if route.local_task:
                route.local_task.cancel()
            if route.data:
                route.release_data()
            self.controls.pop(key, None)
            route.retired.set()
            if server:
                await server.wait_closed()

    def _windows_head(self):
        # A role can expire before its stream finishes detaching. Reserve by
        # live screen, not lease, and register before the first await in display.
        for head in self.config.remote['windows']:
            if all(screen.head != head for screen in self.screens.values()):
                return head
        raise RuntimeError('All configured Windows display heads are in use')

    async def display(self, grant, serial, valid):
        key = grant.device
        if key in self.screens or not valid():
            raise PermissionError
        output = fleet_output(key, serial)
        inputs = grant.roles & INPUT
        if any(self.roles.selected(role, key) for role in inputs):
            raise PermissionError
        spatial = 'spatial' in grant.roles
        if spatial and not (self.config.tailnet and grant.target == 'linux' and self.linux
                            and valid_spatial_roles(grant.roles) and key in self.controls):
            raise PermissionError
        mirror = self.config.windows_mirrors.get(key) if grant.target == 'windows' and not inputs else None
        head = self._windows_head() if grant.target == 'windows' and not mirror else None
        screen = None
        selected = {'display', *inputs}
        if spatial:
            selected.add('spatial')
        session = self.connect(grant, 'display', selected)
        guard = child_guard = None
        try:
            if spatial:
                guard, child_guard = socket.socketpair()
                self.controls[key].spatial = guard
            self.roles.select(session, *selected, output=output, fence=guard.close if guard else None)
            if grant.target != 'linux':
                from fleet_vm import serve_vm
                remote = mirror or self.config.remote[grant.target][head]
                queue = None if mirror else asyncio.Queue(maxsize=64)
                self.screens[key] = screen = Screen(output, grant.target, queue, asyncio.current_task(),
                                                    head=head, mirror=bool(mirror))
                await serve_vm(serial, remote, valid, target=grant.target, input_roles=inputs,
                               extra_input=queue.get if queue else None, presented=screen.presented)
            else:
                if not self.linux:
                    raise RuntimeError('No provisioned Linux session')
                args = self.workspace, key, session.generation, 'display'
                # A cancelled to_thread(attach) may still spawn the child. Join
                # the launch before detaching the exact generation we started.
                options = {'spatial_fd': child_guard.fileno()} if spatial else {}
                if not spatial and self.config.tailnet and key in self.controls:
                    route = self.controls[key]
                    options['resume'], route.resume = route.resume, False
                start = asyncio.create_task(asyncio.to_thread(
                    self.linux.attach, *args, serial=serial, input_roles=inputs, **options))
                try:
                    await asyncio.shield(start)
                    self.screens[key] = screen = Screen(output, 'linux', None, asyncio.current_task(), spatial,
                                                        ready=True, keyboard='keyboard' in inputs)
                    while valid() and (not spatial or guard.fileno() >= 0):
                        result = await asyncio.to_thread(self.linux.poll, *args)
                        if result is not None:
                            if result:
                                raise RuntimeError(f'Sender exited with status {result}')
                            return
                        await asyncio.sleep(.2)
                finally:
                    if guard:
                        guard.close()
                    await start
                    await asyncio.to_thread(self.linux.detach, *args)
        finally:
            if guard:
                guard.close()
                child_guard.close()
                self.controls[key].spatial = None
            if screen is not None and self.screens.get(key) is screen:
                del self.screens[key]
            self.roles.disconnect(session)

    def input_route(self, key, screen, target, *, keyboard):
        route = self.controls.get(key)
        if (screen.ready and not screen.spatial and not screen.mirror
                and not (keyboard and screen.keyboard) and screen.target == target
                and route and route.attachment and route.allowed()
                and self.roles.selected('display', screen.output)):
            return route

    async def input_channel(self, reader, writer, grant, role, display, valid, *, attachment=None):
        from fleet_pointer import serve_keyboard, serve_pointer
        screen = self.screens.get(display)
        if role not in grant.roles or not screen or screen.spatial or screen.mirror or screen.target != grant.target:
            raise PermissionError
        keyboard = role == 'keyboard'
        if not keyboard and role not in ('mouse', 'trackpad'):
            raise PermissionError
        if keyboard or attachment is not None:
            route = self.input_route(display, screen, grant.target, keyboard=keyboard)
            if not route or route.attachment != attachment:
                raise PermissionError
            display_lease = self.roles.selected('display', screen.output)
        # Never evict a still-held role from a display or another channel
        # when the same device lends a second input.
        if self.roles.selected(role, grant.device):
            raise PermissionError
        if keyboard:
            # Linux has a single modifier state per focused surface. A second
            # keyboard must not release the first one's modifiers. QEMU
            # aggregates independent holds per key on the guest seat.
            if screen.target == 'linux':
                screen.keyboard = True
        session = self.connect(grant, role, [role])
        try:
            lease = self.roles.select(session, role)[role]

            def current():
                return (valid() and self.screens.get(display) is screen and
                        (attachment is None or
                         (self.controls.get(display) is route and route.attachment == attachment
                          and route.allowed() and self.roles.permits(display_lease.session, 'display', display_lease))) and
                        self.roles.permits(session, role, lease))

            async def inject(record):
                if self.screens.get(display) is screen and (record is None or current()):
                    try:
                        source = ('keyboard', session.generation) if keyboard else session.generation
                        await asyncio.wait_for(screen.queue.put((source, record)), 1)
                    except TimeoutError:
                        # Losing a release would leave a guest key or button held.
                        screen.owner.cancel()
                        raise

            options = {'vm': inject, 'target': screen.target} if screen.queue is not None else {'pin': self.linux.pin}
            seat = self.live.get(grant.target)
            node = grant.device if grant.target == 'windows' else None
            with seat.legacy_input(node) if seat else nullcontext():
                if keyboard:
                    await serve_keyboard(reader, writer, session, screen.output, current, **options)
                else:
                    await serve_pointer(reader, writer, session, role, screen.output, current, **options)
        finally:
            if keyboard and screen.target == 'linux':
                screen.keyboard = False
            self.roles.disconnect(session)

    async def android(self, key, serial):
        if not DEVICE.fullmatch(key) or serial.startswith('ipad:'):
            raise ValueError('Expected a pinned Android device ID and ADB transport')
        grant = Grant(key, 'linux', frozenset({'display'}), '')
        while True:
            try:
                await self.display(grant, serial, lambda: True)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                logging.warning('Android %s detached: %s', key, exc)
            await asyncio.sleep(5)

    async def close(self):
        self.grants = {}
        tasks = tuple(self.clients)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.media.close()
        if self.recording and not await asyncio.to_thread(self.recording.shutdown):
            logging.warning('Call Memory did not finish processing before shutdown')
        if self.publisher:
            await asyncio.to_thread(self.publisher.close)


async def serve(config):
    # Even external clients (notably Call Memory's graph inspector) must
    # fail if the private graph is absent, never use the desktop default.
    os.environ['PIPEWIRE_REMOTE'] = remote_name(config.workspace)
    service = Service(config)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        async with await service.listen():
            if config.settings.get('tether', False):
                import fleet_tether
                address = service._identity[1] if config.tailnet else config.address
                service.publisher = fleet_tether.announce(config.workspace, address + ':47834',
                                                          targets=config.targets,
                                                          accessibility=tuple(config.agents))
            async with asyncio.TaskGroup() as group:
                jobs = []
                if config.tailnet:
                    jobs.append(group.create_task(service.renew()))
                if service.publisher or not config.tailnet:
                    jobs.append(group.create_task(service.refresh()))
                for key, serial in config.settings.get('android', {}).items():
                    jobs.append(group.create_task(service.android(key, serial)))
                await stop.wait()
                for job in jobs:
                    job.cancel()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        await service.close()
