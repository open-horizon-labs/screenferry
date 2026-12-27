"""Bonjour host and authenticated TLS channels for USB-paired iPads."""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading

from broker import monitors, runtime
from devices import digest
from ipad import connect

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home()/".local/state")) / "daylight-display/ipad-wifi"
SERVICE = "_sfr-ipad._tcp"
_APPROVAL_SUFFIX = {"extend": ".approval", "apps": ".apps.approval", "mirror": ".mirror.approval"}
_APPROVAL_SUFFIX.update({"private-" + scope: ".private" + suffix
                         for scope, suffix in _APPROVAL_SUFFIX.items()})
_APPROVAL_SUFFIX["route"] = ".route.approval"
_REQUESTS = {b"REQUEST\n": "extend", b"REQUEST APPS\n": "apps", b"REQUEST MIRROR\n": "mirror"}
_CHOICE_TIMEOUT = 60


def wireless_rows():
    return {"ipad:wifi:"+p.stem[5:]: (label(p.stem[5:]), "Wi-Fi")
            for p in runtime().glob("wifi-*.sock") if p.is_socket()}


def label(key):
    try:
        return json.loads((STATE/key).read_text())["name"]
    except (OSError, ValueError, KeyError):
        return "iPad"


def approval_file(key, scope="extend"):
    return STATE / (key + _APPROVAL_SUFFIX[scope])


def approved_devices():
    return {p.name.split(".", 1)[0] for p in STATE.glob("*.approval")}


def forget_approvals(key):
    for scope in _APPROVAL_SUFFIX:
        approval_file(key, scope).unlink(missing_ok=True)


def _route_path(device_id):
    if not re.fullmatch("[0-9a-f]{16}", device_id):
        raise ValueError("Invalid pairing ID")
    return approval_file(device_id, "route")


def set_private_route(device_id, enabled):
    """Settings: grant transport only, or revoke transport and its display grants."""
    path = _route_path(device_id)
    if enabled is True:
        token = json.loads((STATE/device_id).read_text())["token"]
        path.write_text(hashlib.sha256(token.encode()).hexdigest() + ":" + secrets.token_hex(16))
    elif enabled is False:
        path.unlink(missing_ok=True)
        for scope in _REQUESTS.values():
            approval_file(device_id, "private-" + scope).unlink(missing_ok=True)
    else:
        raise ValueError("Expected a boolean")


def _route_generation(device_id, token=None):
    path = _route_path(device_id)
    try:
        current = json.loads((STATE/device_id).read_text())["token"]
        digest, generation = path.read_text().split(":")
        if ((token is None or token == current) and digest == hashlib.sha256(current.encode()).hexdigest()
                and re.fullmatch("[0-9a-f]{32}", generation)):
            return generation
    except (OSError, ValueError, KeyError):
        pass
    return None


def private_route_enabled(device_id):
    return _route_generation(device_id) is not None


def _on_lan(peer, local):
    # Neither a client-supplied mode nor an RFC1918 address proves LAN adjacency.
    # Require a directly connected broadcast subnet on the receiving address.
    try:
        route, = json.loads(subprocess.check_output(
            ["ip", "-j", "-4", "route", "get", peer, "from", local], timeout=2))
        if "gateway" in route or "via" in route:
            return False
        rows = json.loads(subprocess.check_output(
            ["ip", "-j", "-4", "address", "show", "up"], timeout=2))
        return any(row["ifname"] == route["dev"] and "BROADCAST" in row["flags"]
                   and "POINTOPOINT" not in row["flags"]
                   and addr["local"] == local
                   and ipaddress.IPv4Address(peer) in ipaddress.IPv4Network(
                       (local, addr["prefixlen"]), strict=False)
                   for row in rows for addr in row["addr_info"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


def approve_request(tray, key, record, connection, backend, *, scope="extend", generation=None):
    # Only called after CONTROL authentication. A display name, USB serial
    # or old pairing must never be enough to authorize a new session.
    # Keep the original path and grant verbatim for an ordinary REQUEST.
    path = approval_file(key, "private-" + scope if generation else scope)
    access = backend if scope == "extend" else scope
    grant = access + ":" + hashlib.sha256(record["token"].encode()).hexdigest()
    if generation:
        grant += ":" + generation
    try:
        if path.read_text() == grant:
            return True
    except (OSError, UnicodeError):
        pass
    return tray.ask(record["name"], "Private network" if generation else "Wi-Fi", False, connection, scope=scope,
                    remember=lambda: path.write_text(grant), private=backend == "aquamarine")


def _mirror_displays():
    # Only physical DRM connectors, never a tablet, app, headless or fallback output.
    # A connector can be reused after unplugging, so bind the choice to its occupant.
    displays = {}
    for m in monitors():
        name = m["name"]
        if (not re.fullmatch(r"(?:eDP|DP|HDMI-[AB]|LVDS|DSI|DPI|VGA|DVI-[ADI]|USB)(?:-[0-9]+)+", name)
                or m.get("disabled") or not m.get("dpmsStatus", True)
                or m.get("mirrorOf") not in (None, "", "none")):
            continue
        identity = (name, m["id"], m.get("make"), m.get("model"), m.get("serial"), m.get("description"))
        label = " ".join(filter(None, (m.get("make"), m.get("model"))))
        if not label:
            label = "Built-in display" if name.startswith(("eDP-", "LVDS-", "DSI-")) else "Display"
        displays[identity] = f"{label} ({name})"
    return displays


async def _control(reader, writer, tray, key, record, start_command, *, generation=None):
    """One authenticated connection. A display offer authorizes one selection here only."""
    writer.write(b"READY\nMODES\n")
    choices = {}
    while True:
        await writer.drain()
        try:
            line = await asyncio.wait_for(reader.readline(), _CHOICE_TIMEOUT if choices else None)
        except TimeoutError:
            choices.clear()
            continue
        if not line:
            return
        offered, choices = choices, {}
        scope = _REQUESTS.get(line)
        if scope:
            # Freeze the approved backend even if the tray preference changes mid-prompt.
            private = scope == "extend" and tray.trusted_display(key)
            backend = "aquamarine" if private else "screencopy"
            if not await asyncio.to_thread(approve_request, tray, key, record,
                                           writer.get_extra_info("socket"), backend, scope=scope, generation=generation):
                writer.write(b"DECLINED\n")
                continue
            if scope == "extend":
                options = {"backend": backend}
            elif scope == "apps":
                options = {"pick_apps": True}
        elif line.startswith(b"MIRROR "):
            match = re.fullmatch(rb"MIRROR ([0-9a-f]{32})\n", line)
            selected = offered.get(match[1].decode()) if match else None
            if not selected:
                writer.write(b"ERROR Choose Mirror again to refresh the display list.\n")
                continue
        else:
            writer.write(b"ERROR Choose a display mode and try again.\n")
            continue

        if scope in ("mirror", None):
            try:
                displays = await asyncio.to_thread(_mirror_displays)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                writer.write(b"ERROR Could not read the computer's displays. Try again.\n")
                continue
            if scope == "mirror":
                if not displays:
                    writer.write(b"ERROR No active physical display is available to mirror.\n")
                    continue
                choices = {secrets.token_hex(16): identity for identity in displays}
                rows = [{"id": token, "name": displays[identity]} for token, identity in choices.items()]
                reply = b"DISPLAYS " + json.dumps(rows, separators=(",", ":")).encode() + b"\n"
                if len(reply) >= 16 * 1024:
                    choices.clear()
                    writer.write(b"ERROR The display list is too large. Choose another mode.\n")
                else:
                    writer.write(reply)
                continue
            if selected not in displays:
                writer.write(b"ERROR That display changed or disconnected. Choose Mirror again.\n")
                continue
            options = {"mirror": selected[0]}

        try:
            if generation and _route_generation(key, record["token"]) != generation:
                return
            command = start_command("daylight-tablet-" + key, "ipad:wifi:" + key, **options)
            result = await asyncio.to_thread(subprocess.run, command)
            if not result.returncode:
                continue
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        writer.write(b"DECLINED\n" if scope == "extend" else
                     b"ERROR Could not start sharing. Check Screenferry on the computer.\n")


def prepare(directory=None):
    directory = STATE if directory is None else directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert, key = directory/"host.pem", directory/"host.key"
    if not cert.exists() or not key.exists():
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            cp, kp = Path(tmp)/"cert", Path(tmp)/"key"
            subprocess.run(["openssl","req","-x509","-newkey","ec","-pkeyopt","ec_paramgen_curve:P-256",
                            "-nodes","-days","3650","-subj","/CN=Screenferry","-out",cp,"-keyout",kp],
                           check=True, stderr=subprocess.DEVNULL)
            kp.replace(key); cp.replace(cert)
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()


def provision(serial, name, host, pin):
    key = digest(serial)
    path = STATE/key
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        record = {"token":secrets.token_hex(32),"name":name}
        with tempfile.NamedTemporaryFile(mode="w",dir=STATE,delete=False) as f:
            json.dump(record,f)
        os.replace(f.name,path)
    data = dict(host=host, pin=pin, key=key, token=record["token"])
    with connect(serial,47833) as peer:
        peer.sendall(json.dumps(data).encode()+b"\n")
        return peer.recv(3).strip()==b"OK"


class _Route:
    """One CONTROL lifetime. DATA tickets never survive a reconnect."""

    def __init__(self, key, record, writer, generation):
        self.key, self.record, self.writer, self.generation = key, record, writer, generation
        self.peer = writer.get_extra_info("peername")[0]
        self.pending = None
        self.data = None
        self.data_ticket = None
        self.local_task = None

    def allowed(self):
        return not self.generation or _route_generation(self.key, self.record["token"]) == self.generation

    async def watch(self, owner):
        while self.allowed():
            await asyncio.sleep(1)
        owner.cancel()

    async def drain(self, writer):
        await writer.drain()

    async def _relay(self, reader, writer):
        while data := await reader.read(128*1024):
            writer.write(data)
            await self.drain(writer)

    async def request(self, command):
        ticket = secrets.token_hex(16)
        future = asyncio.get_running_loop().create_future()
        self.pending = (ticket, future)
        try:
            self.writer.write(f"{command} {ticket}\n".encode())
            await self.drain(self.writer)
            async with asyncio.timeout(12):
                return await future
        finally:
            self.pending = None

    async def accept(self, reader, writer, ticket):
        if not self.pending or self.data or writer.get_extra_info("peername")[0] != self.peer:
            return
        expected, future = self.pending
        if future.done() or not hmac.compare_digest(ticket, expected):
            return
        self.data = writer
        self.data_ticket = ticket
        done = self.done = asyncio.Event()
        future.set_result((reader, writer, done))
        await done.wait()

    async def probe(self, control):
        # Only DATA receives the nonce. A working CONTROL alone cannot publish a socket.
        _, out, done = await self.request("PROBE")
        try:
            proof = secrets.token_hex(16)
            out.write(f"PROOF {proof}\n".encode())
            await self.drain(out)
            reply = await asyncio.wait_for(control.readline(), 5)
            return reply == f"PROOF {proof}\n".encode() and self.allowed()
        finally:
            self.data = self.data_ticket = None
            done.set()

    def release_data(self):
        self.data = self.data_ticket = None
        self.done.set()

    async def local(self, reader, writer):
        try:
            if self.pending or self.data or self.writer.is_closing() or not self.allowed():
                return
            self.local_task = asyncio.current_task()
            remote, out, _ = await self.request("START")
            if self.generation:
                if not self.allowed():
                    return
                out.write(b"OK\n")
                await self.drain(out)
            tasks = [asyncio.create_task(self._relay(remote, writer)),
                     asyncio.create_task(self._relay(reader, out))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, TimeoutError):
            pass
        finally:
            if self.local_task is asyncio.current_task():
                self.local_task = None
                # DATA can arrive just before cancellation wakes request().
                if self.data:
                    self.release_data()
            writer.close()


async def _incoming(reader, writer, controls, tray, start_command):
    route = watcher = server = None
    try:
        fields = (await asyncio.wait_for(reader.readline(), 5)).decode("ascii").split()
        routed = fields[-1:] == ["PRIVATE"]
        if routed:
            fields.pop()
        if len(fields) not in (3, 4):
            return
        mode, key, token, *extra = fields
        if not re.fullmatch("[0-9a-f]{16}", key):
            return
        record = json.loads((STATE/key).read_text())
        if not hmac.compare_digest(record["token"], token):
            return
        generation = None
        if routed:
            generation = _route_generation(key, token)
            if not generation:
                writer.write(b"DENIED\n")
                await writer.drain()
                return
        elif not await asyncio.to_thread(_on_lan, writer.get_extra_info("peername")[0],
                                         writer.get_extra_info("sockname")[0]):
            return
        if mode == "DATA" and extra:
            current = controls.get(key)
            if current and current.generation == generation and current.record["token"] == token:
                await current.accept(reader, writer, extra[0])
            return
        if mode != "CONTROL" or extra or key in controls:
            return
        route = controls[key] = _Route(key, record, writer, generation)
        if routed:
            watcher = asyncio.create_task(route.watch(asyncio.current_task()))
            if not await route.probe(reader):
                return
        path = runtime()/f"wifi-{key}.sock"
        server = await asyncio.start_unix_server(route.local, path=str(path))
        await _control(reader, writer, tray, key, record, start_command, generation=generation)
    except (OSError, ValueError, KeyError, TimeoutError):
        pass
    finally:
        if route:
            controls.pop(key, None)
            if watcher:
                watcher.cancel()
            # Server.wait_closed waits for local clients. Stop the relay first,
            # including when both ends are idle and no further bytes arrive.
            if server:
                server.close()
                path.unlink(missing_ok=True)
            if route.local_task:
                route.local_task.cancel()
            if route.data:
                route.data.close()
                route.done.set()
        writer.close()
        if server:
            await server.wait_closed()


async def serve(host, tray, stop, start_command):
    pin = await asyncio.to_thread(prepare)
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(STATE/"host.pem",STATE/"host.key")
    controls = {}
    for p in runtime().glob("wifi-*.sock"):
        p.unlink(missing_ok=True)

    async def incoming(reader, writer):
        await _incoming(reader, writer, controls, tray, start_command)

    async with await asyncio.start_server(incoming,"0.0.0.0",47834,ssl=ctx,ssl_handshake_timeout=6,limit=4096) as server:
        pub=subprocess.Popen(["avahi-publish-service",host,SERVICE,str(server.sockets[0].getsockname()[1])])
        paired=set()
        try:
            from ipad import attached
            while not stop.is_set():
                rows=await asyncio.to_thread(attached)
                paired.intersection_update(rows)
                for serial,(name,_) in rows.items():
                    if serial in paired: continue
                    try:
                        if await asyncio.to_thread(provision,serial,name,host,pin): paired.add(serial)
                    except OSError: pass
                await asyncio.sleep(3)
        finally:
            pub.terminate(); pub.wait()


def launch(host,tray,stop,start_command):
    threading.Thread(target=lambda: asyncio.run(serve(host,tray,stop,start_command)),daemon=True).start()
