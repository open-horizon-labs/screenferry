"""Bonjour host and authenticated TLS channels for USB-paired iPads."""
import asyncio
import hashlib
import hmac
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

from broker import runtime
from devices import digest
from ipad import connect

STATE = Path(os.environ.get("XDG_STATE_HOME", Path.home()/".local/state")) / "daylight-display/ipad-wifi"
SERVICE = "_sfr-ipad._tcp"


def wireless_rows():
    return {"ipad:wifi:"+p.stem[5:]: (label(p.stem[5:]), "Wi-Fi")
            for p in runtime().glob("wifi-*.sock") if p.is_socket()}


def label(key):
    try:
        return json.loads((STATE/key).read_text())["name"]
    except (OSError, ValueError, KeyError):
        return "iPad"


def approval_file(key):
    return STATE / (key + ".approval")


def approve_request(tray, key, record, connection, backend):
    # Only called after CONTROL authentication. A display name, USB serial
    # or old pairing must never be enough to authorize a new session.
    path = approval_file(key)
    grant = backend + ":" + hashlib.sha256(record["token"].encode()).hexdigest()
    try:
        if path.read_text() == grant:
            return True
    except (OSError, UnicodeError):
        pass
    return tray.ask(record["name"], "Wi-Fi", False, connection,
                    remember=lambda: path.write_text(grant), private=backend == "aquamarine")


def prepare():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert, key = STATE/"host.pem", STATE/"host.key"
    if not cert.exists() or not key.exists():
        with tempfile.TemporaryDirectory(dir=STATE) as tmp:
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


async def relay(reader, writer):
    while data := await reader.read(128*1024):
        writer.write(data)
        await writer.drain()


async def serve(host, tray, stop, start_command):
    pin = await asyncio.to_thread(prepare)
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(STATE/"host.pem",STATE/"host.key")
    controls, pending = {}, {}
    for p in runtime().glob("wifi-*.sock"):
        p.unlink(missing_ok=True)

    async def local(key, reader, writer):
        ticket = secrets.token_hex(16)
        future = asyncio.get_running_loop().create_future()
        try:
            if key in pending or key not in controls:
                return
            pending[key]=(ticket,future)
            controls[key].write(f"START {ticket}\n".encode())
            await controls[key].drain()
            remote, out, finished = await asyncio.wait_for(future,12)
            tasks=[asyncio.create_task(relay(remote,writer)),asyncio.create_task(relay(reader,out))]
            try:
                await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks: task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)
                out.close()
                finished.set()
        finally:
            if pending.get(key,(None,))[0]==ticket: pending.pop(key)
            writer.close()

    async def incoming(reader,writer):
        registered=False
        try:
            fields=(await asyncio.wait_for(reader.readline(),5)).decode().strip().split()
            if len(fields) not in (3,4): return
            mode,key,token,*extra=fields
            if not re.fullmatch("[0-9a-f]{16}",key): return
            record=json.loads((STATE/key).read_text())
            if not hmac.compare_digest(record["token"],token): return
            if mode=="DATA" and extra and key in pending:
                expected,future=pending[key]
                if not hmac.compare_digest(extra[0],expected) or future.done(): return
                done=asyncio.Event(); future.set_result((reader,writer,done)); await done.wait(); return
            if mode!="CONTROL" or extra or key in controls: return
            path=runtime()/f"wifi-{key}.sock"
            server=await asyncio.start_unix_server(lambda r,w:local(key,r,w),path=str(path))
            controls[key]=writer; registered=True
            writer.write(b"READY\n"); await writer.drain()
            async with server:
                while (line:=await reader.readline())==b"REQUEST\n":
                    serial="ipad:wifi:"+key
                    # Launch with the same permissions the user approved, even
                    # if they change the tray setting while the dialog is open.
                    backend = "aquamarine" if tray.trusted_display(key) else "screencopy"
                    if await asyncio.to_thread(approve_request, tray, key, record, writer.get_extra_info("socket"), backend):
                        command = start_command("daylight-tablet-"+key, serial, backend=backend)
                        result=await asyncio.to_thread(subprocess.run, command)
                        if not result.returncode: continue
                    writer.write(b"DECLINED\n"); await writer.drain()
        except (OSError,ValueError,KeyError,TimeoutError):
            pass
        finally:
            if registered:
                controls.pop(key,None); path.unlink(missing_ok=True)
            writer.close()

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
