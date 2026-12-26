"""Collect receiver reports from the active iPad's display connection."""
import json
import os
from pathlib import Path
import struct
import subprocess
import time

from broker import path_for, runtime

# The receiver's answer to the host's "SFF" offer: action 12, token 0.
OPT_IN = bytes((12, 0, 0, 0, 0, 0, 0))


def reports(pipe, key, sent, seen, left, vision=None, window=None, viewer=None, spatial=None):
    frames = elapsed = cpu = 0
    measured = False
    pid = os.getpid()
    stream = time.monotonic_ns()
    path = runtime() / (key + ".perf")
    tmp = path.with_suffix(f".{pid}.tmp")
    with pipe:
        for row in pipe:
            fields = row.split()
            if spatial is not None and fields[0] in (b"feedback", b"workspace"):
                size = 7 if fields[0] == b"feedback" else int(fields[1])
                if not 7 <= size <= 4103 or len(record := pipe.read(size)) != size:
                    break
                try:
                    spatial.sendall(record)
                except OSError:
                    break
            elif fields[0] == b"pointer" and vision:
                vision.pointer(int(fields[1]))
            elif fields[0] == b"feedback" and not vision:
                # Binary follows: consume it even when nothing wants it.
                record = pipe.read(7)
                if len(record) != 7:
                    break
                if viewer is None:
                    continue
                if not measured:
                    if record != OPT_IN:
                        continue
                    # The broker starts pacing this viewer only now.
                    measured, record = True, b"V" + key.encode("ascii")
                try:
                    viewer.sendall(record)
                except OSError:
                    break
            elif fields[0] in (b"feedback", b"workspace") and vision:
                size = 7 if fields[0] == b"feedback" else int(fields[1])
                if not 7 <= size <= 4103:
                    break
                record = pipe.read(size)
                if len(record) != size:
                    break
                vision.feedback(record)
            elif fields[0] == b"clipboard" and vision:
                op, size = map(int, fields[1:])
                text = pipe.read(size)
                if len(text) != size:
                    break
                vision.clipboard(op, text)
            elif fields[0] == b"apps" and window is not None:
                size = int(fields[1])
                if not 7 <= size <= 4103:
                    break
                record = pipe.read(size)
                if len(record) != size:
                    break
                try:
                    window.sendall(record)
                except OSError:
                    break
            elif fields[0] == b"window" and window is not None:
                width, height = map(int, fields[1:])
                if 320 <= width <= 16384 and 240 <= height <= 16384:
                    try:
                        window.sendall(struct.pack(">BHHH", 5, width, height, 2))
                    except OSError:
                        break
            elif fields[0] == b"resolution":
                percent = int(fields[1])
                if not percent:
                    # A request for no picture is the receiver saying goodbye.
                    left()
                elif spatial is None and percent in (1, 50, 75, 100):
                    # 1 asks for the picture size the receiver will announce when it is next connected to.
                    subprocess.run(["systemd-run", "--user", "--quiet", "--collect",
                                    "--unit=screenferry-resize-" + key,
                                    "/usr/bin/python3", str(Path(__file__).with_name("reconfigure.py")),
                                    key, str(pid), "reshape" if percent == 1 else str(percent)], check=False)
            elif fields[0] == b"metrics":
                seen()
                n, milliseconds, cpu_ms = map(int, fields[1:])
                frames += n
                elapsed += milliseconds
                cpu += cpu_ms
                tmp.write_text(json.dumps(dict(pid=pid, stream=stream, frames=frames,
                                               elapsed=elapsed, cpu=cpu, sent=sent(),
                                               timestamp=time.monotonic())))
                tmp.replace(path)


def sample(serial, seconds):
    from devices import tablet
    from discovery import display_status
    key, _ = tablet([], serial, "")
    state = display_status(key)
    if state.get("serial") != serial or state.get("phase") != "displaying":
        raise RuntimeError("Start displaying on the iPad before sampling.")
    path = runtime() / (key + ".perf")
    capture = path_for(state["output"], aquamarine=state.get("backend") == "aquamarine")
    units = ["daylight-tablet-" + key, "daylight-capture-" + capture.stem]

    def snapshot():
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
        if data.get("pid") != state["pid"] or time.monotonic()-data.get("timestamp",0)>3:
            raise RuntimeError("Waiting for iPad measurements. Open the updated Screenferry receiver and retry.")
        values = subprocess.check_output(["systemctl","--user","show","-p","CPUUsageNSec",
                                          "--value",*units],text=True).split()
        return data, sum(map(int, values)), time.monotonic()

    start, host, t = snapshot()
    time.sleep(seconds)
    end, host_end, t_end = snapshot()
    ms = end["elapsed"] - start["elapsed"]
    if start["stream"] != end["stream"] or ms <= 0:
        raise RuntimeError("The stream changed during measurement. Try again.")
    dt = end["timestamp"] - start["timestamp"]
    print(f"iPad presented {(end['frames']-start['frames'])*1000/ms:.1f} fps · target {state['fps']} fps")
    print(f"Video payload {(end['sent']-start['sent'])*8/dt/1e6:.2f} Mb/s")
    print(f"iPad app CPU {(end['cpu']-start['cpu'])/ms:.1%} · sender + shared capture CPU {(host_end-host)/1e9/(t_end-t):.1%}")
