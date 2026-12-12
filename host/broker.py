"""One named-output capture shared by independent local subscribers."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import queue
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from devices import digest

ROOT = Path(__file__).resolve().parents[1]
NALS = re.compile(b"\x00\x00(?:\x00)?\x01")


def read_packets(pipe):
    # Streaming AVI supplies a length for every compressed access unit, including
    # the last frame before the desktop goes idle. No NAL look-ahead is needed.
    header = bytearray()
    while not header.endswith(b"movi"):
        byte = pipe.read(1)
        if not byte or len(header) > 65536:
            raise RuntimeError("Capture did not produce an AVI stream")
        header.extend(byte)
    while True:
        chunk = pipe.read(8)
        if len(chunk) != 8:
            raise RuntimeError("Capture stopped")
        tag, size = struct.unpack("<4sI", chunk)
        if tag != b"00dc" or size > 8 * 1024 * 1024:
            raise RuntimeError(f"Invalid capture chunk {tag!r}, {size} bytes")
        payload = pipe.read(size)
        if len(payload) != size:
            raise RuntimeError("Incomplete capture frame")
        if size % 2:
            pipe.read(1)
        if payload:
            yield payload


def runtime():
    directory = Path(os.environ["XDG_RUNTIME_DIR"]) / "daylight-display"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def monitors():
    return json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], text=True))


def find(name):
    return next((m for m in monitors() if m["name"] == name), None)


def path_for(name, legacy=False):
    return runtime() / (
        digest(os.environ["HYPRLAND_INSTANCE_SIGNATURE"] + name + str(legacy)) + ".sock"
    )


def even_size(w, h):
    factor = min(1, 4096 / w, 2304 / h)
    return max(2, round(w * factor / 2) * 2), max(2, round(h * factor / 2) * 2)


def ave_size(width, height):
    # Align the encoder width while keeping the height proportional.
    aligned = max(16, width // 16 * 16)
    return aligned, max(2, round(height * aligned / width / 2) * 2)


def capture_filters(source, target, fps, apple_ave, extend):
    # Select before scaling. Duplicating late frames to fill a constant
    # frame rate can leave the desktop visibly behind the keyboard.
    w, h = target
    scaled = source != target
    if apple_ave and fps == 60 and w * h * fps > 180_000_000:
        fps = 30
        print(f"Pacing Apple AVE capture at {fps} fps", flush=True)
        limit = True
    else:
        limit = not extend
    filters = []
    if limit:
        filters.append(f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{0.95 / fps})'")
    if scaled:
        filters.append(
            f"scale={w}:{h}:flags=fast_bilinear:force_original_aspect_ratio=decrease:"
            f"force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        )
    return ",".join(filters) or "null"


def set_mode(args, m):
    w, h = args.width, args.height
    rule = f'hl.monitor({{output="{args.output}",mode="{w}x{h}@{args.fps}",position="{m["x"]}x{m["y"]}",scale={args.scale}}})'
    subprocess.run(["hyprctl", "eval", rule], check=True)
    for _ in range(30):
        m = find(args.output)
        if m and (m["width"], m["height"]) == (w, h):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError(
            "Compositor rejected the requested output dimensions"
        )
    return m


def restore_mode(args):
    if not args.extend:
        return False
    m = find(args.output)
    if not m or (m["width"], m["height"]) == (args.width, args.height):
        return False
    set_mode(args, m)
    print(f"Restored {args.output} to {args.width}x{args.height}, restarting capture", flush=True)
    return True


def configure(args, cleanup):
    m = find(args.output)
    if args.extend:
        if m:
            raise RuntimeError(
                f"Output already exists outside this capture: {args.output}"
            )
        subprocess.run(
            ["hyprctl", "output", "create", "headless", args.output], check=True
        )
        cleanup.callback(subprocess.run, ["hyprctl", "output", "remove", args.output])
        time.sleep(2)
        m = find(args.output)
        w, h = args.width, args.height
        if m and (
            m["width"],
            m["height"],
            round(m["scale"], 4),
            round(m["refreshRate"]),
        ) != (
            w,
            h,
            round(args.scale, 4),
            args.fps,
        ):
            m = set_mode(args, m)
    if not m:
        raise RuntimeError("Output disappeared: " + args.output)
    sw, sh = m["width"], m["height"]
    if m["transform"] % 2:
        sw, sh = sh, sw
    w, h = (1600, 1200) if args.legacy else even_size(sw, sh)
    if not args.extend and not args.legacy:
        factor = min(1, args.width / w, args.height / h)
        w, h = even_size(w * factor, h * factor)
    ratio = (sw / sh) / (w / h)
    return sw, sh, w, h, min(1, ratio), min(1, 1 / ratio)


HEARTBEAT = struct.pack(">IQ", 0, 0)
IDLE_INTERVAL = 3


class Fanout:
    def __init__(self, header):
        self.header = header
        self.lock = threading.Lock()
        self.viewers = {}
        self.last_active = time.monotonic()
        self.started = False

    def serve(self, conn):
        pending = queue.Queue(maxsize=12)
        with self.lock:
            self.viewers[pending] = False
            self.started = True
        try:
            with conn:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 128 * 1024)
                conn.settimeout(2)
                conn.sendall(self.header)
                heartbeat = False
                while True:
                    try:
                        frame = pending.get(timeout=IDLE_INTERVAL)
                    except queue.Empty:
                        if select.select([conn], [], [], 0)[0]:
                            if conn.recv(1) != b"H":
                                return
                            heartbeat = True
                        if heartbeat:
                            # Write only between complete access units.
                            conn.sendall(HEARTBEAT)
                        continue
                    conn.sendall(frame)
        except OSError:
            pass
        finally:
            with self.lock:
                self.viewers.pop(pending, None)
                self.last_active = time.monotonic()

    def publish(self, frame, random_access):
        with self.lock:
            for q, synced in self.viewers.items():
                if q.full():
                    while True:
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
                    synced = False
                self.viewers[q] = synced or random_access
                if self.viewers[q]:
                    q.put_nowait(frame)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("output")
    p.add_argument("width", type=int)
    p.add_argument("height", type=int)
    p.add_argument("scale", type=float)
    p.add_argument("mbps", type=int)
    p.add_argument("encoder", choices=["hardware", "software"])
    p.add_argument("--fps", type=int, choices=(15, 30, 60), default=60)
    p.add_argument("--resolution-percent", type=int, choices=(50, 75, 100), default=100)
    p.add_argument("--extend", action="store_true")
    p.add_argument("--legacy", action="store_true")
    a = p.parse_args()
    apple_ave = a.encoder == "hardware" and any(
        node.read_text().strip() == "apple-ave"
        for node in Path("/sys/class/video4linux").glob("*/name")
    )
    stream_size = None
    if a.extend and not a.legacy and a.output.startswith("SCREENFERRY-IPAD-"):
        # Configure the desktop at the requested streaming resolution to avoid an extra scale.
        a.width, a.height = even_size(a.width * a.resolution_percent / 100,
                                      a.height * a.resolution_percent / 100)
        if apple_ave:
            a.width, a.height = ave_size(a.width, a.height)
        stream_size = (a.width, a.height)
        geometry = runtime() / (a.output.removeprefix("SCREENFERRY-IPAD-") + ".desktop")
        if geometry.exists():
            a.width, a.height, a.scale = json.loads(geometry.read_text())
        a.resolution_percent = 100
    with contextlib.ExitStack() as clean:
        sw, sh, w, h, fx, fy = configure(a, clean)
        if stream_size:
            w, h = stream_size
        if a.resolution_percent != 100:
            w, h = even_size(
                w * a.resolution_percent / 100, h * a.resolution_percent / 100
            )
        if apple_ave:
            w, h = ave_size(w, h)
            ratio = (sw / sh) / (w / h)
            fx, fy = min(1, ratio), min(1, 1 / ratio)
        cmd = [
            str(ROOT / "build/capture/wf-recorder"),
            "-y",
            "--no-dmabuf",
            "-D",
            "-o",
            a.output,
            "-B",
            str(a.fps),
            "-c",
            "h264_v4l2m2m" if a.encoder == "hardware" else "libx264",
            "-x",
            "nv12",
            "-b",
            "0",
            "-p",
            "g=30",
            "-p",
            f"b={a.mbps * 1000000}",
            "-m",
            "avi",
            "-f",
            "pipe:1",
        ]
        if a.encoder == "hardware":
            # Bound pending raw frames in the V4L2 encoder (default 16).
            cmd += ["-p", "num_output_buffers=2"]
        if a.encoder == "software":
            cmd += [
                "-p",
                "preset=ultrafast",
                "-p",
                "tune=zerolatency",
                "-p",
                "x264-params=repeat-headers=1:keyint=30:scenecut=0",
            ]
        cmd += ["-F", capture_filters((sw, sh), (w, h), a.fps, apple_ave, a.extend)]
        sockpath = path_for(a.output, a.legacy)
        listener = clean.enter_context(socket.socket(socket.AF_UNIX))
        sockpath.unlink(missing_ok=True)
        listener.bind(str(sockpath))
        clean.callback(sockpath.unlink, missing_ok=True)
        listener.listen()
        listener.settimeout(0.4)
        header = struct.pack(">HHff", w, h, fx, fy)
        fan = Fanout(header)
        failures = queue.SimpleQueue()

        def finish():
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()

        def capture(proc):
            params = {}
            try:
                for packet in read_packets(proc.stdout):
                    units = NALS.split(packet)[1:]
                    for nal in units:
                        if nal and nal[0] & 31 in (7, 8):
                            params[nal[0] & 31] = nal
                    idr = any(n and n[0] & 31 == 5 for n in units)
                    if idr and len(params) == 2:
                        packet = (
                            b"".join(b"\0\0\0\1" + params[t] for t in (7, 8)) + packet
                        )
                    fan.publish(
                        struct.pack(">IQ", len(packet), time.monotonic_ns() // 1000)
                        + packet,
                        idr and len(params) == 2,
                    )
            except Exception as e:
                failures.put(e)

        def start_capture():
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE)
            threading.Thread(target=capture, args=(process,), daemon=True).start()
            return process

        proc = start_capture()
        clean.callback(finish)
        last_restart = -float("inf")
        while True:
            if not failures.empty():
                error = failures.get()
                finish()
                if time.monotonic() - last_restart < 3 or not restore_mode(a):
                    raise error
                last_restart = time.monotonic()
                with fan.lock:
                    for subscriber in fan.viewers:
                        fan.viewers[subscriber] = False
                proc = start_capture()
            with fan.lock:
                if not fan.viewers and time.monotonic() - fan.last_active > (
                    3 if fan.started else 12
                ):
                    return
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            threading.Thread(target=fan.serve, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    main()
