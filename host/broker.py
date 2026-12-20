"""One named-output capture shared by independent local subscribers."""

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from devices import digest
from delivery import Fanout

ROOT = Path(__file__).resolve().parents[1]
NALS = re.compile(b"\x00\x00(?:\x00)?\x01")
TILED_SIZE = (5120, 1440)
MAX_PACKET = 8 * 1024 * 1024


def tile_devices(nodes):
    """Map the leased video nodes to persistent names for the two V4L2 opens."""
    result = {}
    for path in sorted(Path("/dev/v4l/by-path").glob("*-video-index0")):
        node = path.resolve().name
        if node in nodes:
            result[node] = path
    return result


def read_pairs(pipe, tiled, cursor=None):
    while True:
        header = pipe.read(8)
        if len(header) != 8:
            raise RuntimeError("Native capture stopped")
        left, right = struct.unpack(">II", header)
        if left == right == 0 and cursor:
            length = pipe.read(4)
            if len(length) != 4 or not 1 <= (size := int.from_bytes(length, "big")) <= 256*256*4 + 9:
                raise RuntimeError("Invalid cursor length")
            payload = pipe.read(size)
            if len(payload) != size:
                raise RuntimeError("Incomplete cursor")
            cursor(payload)
            continue
        if (left + right + 4 > MAX_PACKET or not (left or right) or
                (not tiled and right) or (tiled and not cursor and not (left and right))):
            raise RuntimeError("Invalid tile lengths")
        a, b = pipe.read(left), pipe.read(right)
        if len(a) != left or len(b) != right:
            raise RuntimeError("Incomplete tile pair")
        yield a, b


def access_unit(packet, params):
    units = NALS.split(packet)[1:]
    for nal in units:
        if nal and nal[0] & 31 in (7, 8):
            params[nal[0] & 31] = nal
    sync = len(params) == 2 and any(n and n[0] & 31 == 5 for n in units)
    if sync:
        packet = b"".join(b"\0\0\0\1" + params[t] for t in (7, 8)) + packet
    return packet, sync


def video_frames(pipe, tiled, native=False, cursor=None):
    # Only a complete pair of IDRs is a join point. A slow viewer drops both
    # halves together and cannot accidentally run one decoder a frame ahead.
    left, right = {}, {}
    if tiled:
        for a, b in read_pairs(pipe, True, cursor):
            a, sync_a = access_unit(a, left) if a else (b"", False)
            b, sync_b = access_unit(b, right) if b else (b"", False)
            size = len(a) + len(b) + 4
            if size > MAX_PACKET:
                raise RuntimeError("Tile pair exceeds the receiver limit")
            yield b"".join((struct.pack(">IQI", size, time.monotonic_ns() // 1000, len(a)), a, b)), sync_a and sync_b
    else:
        packets = (a for a, _ in read_pairs(pipe, False, cursor)) if native else read_packets(pipe)
        for packet in packets:
            packet, sync = access_unit(packet, left)
            yield struct.pack(">IQ", len(packet), time.monotonic_ns() // 1000) + packet, sync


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


AVE_FALLBACK = 180e6  # pixels per second assumed of an Apple encoder that could not be timed
HEADROOM = 0.9  # the share of an encoder's timed speed a capture may ask for


def encoders():
    """This machine's Apple encoders, first engine first.

    /dev/videoN numbers change between boots; an engine's address does not.
    """
    found = []
    for name in Path("/sys/class/video4linux").glob("*/name"):
        if name.read_text().strip() == "apple-ave":
            device = os.path.realpath(name.parent / "device")
            found.append((len(device), device, name.parent.name))
    return [node for _, _, node in sorted(found)]


def hardware_usable():
    """Whether a hardware H.264 encoder can be opened on this computer."""
    try:
        return not subprocess.run(
            ["ffmpeg", "-loglevel", "quiet", "-f", "lavfi", "-i", "color=s=640x480", "-pix_fmt", "nv12",
             "-frames:v", "1", "-c:v", "h264_v4l2m2m", "-f", "null", "-"],
            stdin=subprocess.DEVNULL, timeout=10,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell, so let the capture try


def encoder_speed(width, height):
    """Pixels per second the Apple encoder turns out at this size once it is running, or None."""
    try:
        probe = subprocess.Popen(
            ["ffmpeg", "-loglevel", "quiet", "-progress", "pipe:1", "-stats_period", "0.2",
             "-f", "rawvideo", "-pix_fmt", "nv12", "-s", f"{width}x{height}", "-i", "/dev/zero",
             "-c:v", "h264_v4l2m2m", "-f", "null", "-"],
            stdout=subprocess.PIPE, text=True,
        )
    except OSError:
        return None
    marks = []  # (time, frames encoded so far)
    guard = threading.Timer(10, probe.kill)
    guard.start()
    try:
        with probe:
            for line in probe.stdout:
                if line.startswith("frame="):
                    marks.append((time.monotonic(), int(line[6:])))
                    # Starting up is not part of the speed, so the count runs from the first report.
                    if marks[-1][0] - marks[0][0] >= 1.2:
                        break
            probe.terminate()
    except ValueError:
        return None
    finally:
        guard.cancel()
    if len(marks) < 2 or marks[-1][1] == marks[0][1]:
        return None
    return (marks[-1][1] - marks[0][1]) * width * height / (marks[-1][0] - marks[0][0])


def ave_budget(width, height):
    """Pixels per second this machine's Apple encoder sustains at this size, with headroom.

    That depends on the machine, its kernel and the picture, so the encoder is
    timed at each size, once per boot. Whether two encoders at once keep the
    speed of one depends on the machine too, so it is timed again for a capture
    that starts while the other encoder is busy.
    """
    leases = 0
    for lock in runtime().glob("video*.lock"):
        with lock.open("a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                leases += 1
    shared = leases > 1
    cache = runtime() / f"encoder-budget-{width}x{height}{'-shared' if shared else ''}"
    try:
        return float(cache.read_text())
    except (OSError, ValueError):
        speed = encoder_speed(width, height)
        print(f"Apple encoder at {width}x{height}{' beside the other encoder' if shared else ''}: "
              + (f"{speed / 1e6:.0f} Mpx/s" if speed else "could not be timed"), flush=True)
        if not speed:
            return AVE_FALLBACK
        cache.write_text(str(HEADROOM * speed))
        return HEADROOM * speed


def ave_rate(width, height, fps, budget):
    """The highest refresh rate up to fps at which the encoder keeps up with this size."""
    return next((rate for rate in (60, 45, 30) if rate <= fps and width * height * rate <= budget), min(fps, 30))


def capture_filters(source, target, fps, apple_ave, extend, budget=AVE_FALLBACK):
    # Select before scaling. Duplicating late frames to fill a constant
    # frame rate can leave the desktop visibly behind the keyboard.
    w, h = target
    scaled = source != target
    if apple_ave and fps == 60 and w * h * fps > budget:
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


def native_command(args, width, height, devices, flags):
    return [str(ROOT / "build/screenferry-capture"), args.output, str(width), str(height),
            str(args.fps), str(args.mbps * 1000000), str(flags), *devices]


def capture_stats(proc, fan, errors):
    with proc.stderr:
        for line in proc.stderr:
            if line.startswith(b"SF "):
                fan.metrics = json.loads(line[3:])
            else:
                print(line.decode(errors="replace"), file=sys.stderr, end="")
                if b"cursor" in line.lower():
                    errors.add("cursor")


def fallback(flags, cursor_error):
    # Neither the GPU import path nor the cursor protocol is guaranteed. Never
    # loop on a bad driver, and never silently keep the cursor hidden.
    if cursor_error and flags & 2:
        return flags & ~2
    if flags & 1:
        return flags & ~1
    if flags & 2:
        return flags & ~2
    return None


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
    p.add_argument("--tiles", nargs=2, metavar=("LEFT", "RIGHT"))
    p.add_argument("--ave", help="Persistent path to a single Apple encoder")
    p.add_argument("--interactive", action="store_true")
    a = p.parse_args()
    apple_ave = a.encoder == "hardware" and bool(encoders())
    stream_size = None
    if a.tiles:
        if not (apple_ave and a.extend and (a.width, a.height) == TILED_SIZE and
                a.resolution_percent == 100 and not a.legacy and a.tiles[0] != a.tiles[1]):
            p.error("Tiling requires a native 5120×1440 extension and two Apple encoders")
        stream_size = TILED_SIZE
    elif a.extend and not a.legacy and a.output.startswith("SCREENFERRY-IPAD-"):
        # Configure the desktop at the requested streaming resolution to avoid an extra scale.
        a.width, a.height = even_size(a.width * a.resolution_percent / 100,
                                      a.height * a.resolution_percent / 100)
        if apple_ave:
            a.width, a.height = ave_size(a.width, a.height)
            # Refresh the desktop only as fast as the encoder keeps up, so every frame it draws is sent.
            a.fps = ave_rate(a.width, a.height, a.fps, ave_budget(a.width, a.height))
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
        devices = a.tiles or ([a.ave] if a.ave and apple_ave and (sw, sh) == (w, h) else [])
        native = bool(devices)
        # GPU capture, separate cursor and partial pairs. v7 needs two complete
        # halves and the cursor in the picture, even on the new recorder.
        flags = 7 if a.interactive else 1
        if not a.tiles:
            cmd += ["-F", capture_filters((sw, sh), (w, h), a.fps, apple_ave, a.extend,
                                          ave_budget(w, h) if apple_ave else AVE_FALLBACK)]
        sockpath = path_for(a.output, a.legacy)
        listener = clean.enter_context(socket.socket(socket.AF_UNIX))
        sockpath.unlink(missing_ok=True)
        listener.bind(str(sockpath))
        clean.callback(sockpath.unlink, missing_ok=True)
        listener.listen()
        listener.settimeout(0.4)
        header = struct.pack(">HHff", w, h, -fx if native and a.interactive else fx, fy)
        fan = Fanout(header, a.fps, a.mbps * 1000000, runtime())
        failures = queue.SimpleQueue()
        errors = set()
        stats = None

        def finish():
            if proc.stdout.closed:
                return
            with fan.lock:
                fan.recorder = None
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            if stats:
                stats.join()
                proc.stdin.close()
            if native:
                # On some kernels AVE0 returns EAGAIN if reopened while both
                # engines are still autosuspending. Keep their leases until idle.
                deadline = time.monotonic() + 3
                states = [Path("/sys/class/video4linux") / Path(node).resolve().name /
                          "device/power/runtime_status" for node in devices]
                with contextlib.suppress(OSError):
                    while time.monotonic() < deadline and any(p.read_text().strip() == "active" for p in states):
                        time.sleep(0.1)

        def capture(proc):
            try:
                cursor = fan.position if a.interactive else None
                for packet, sync in video_frames(proc.stdout, a.tiles, native, cursor):
                    fan.recorder = proc
                    fan.publish(packet, sync)
            except Exception as e:
                failures.put(e)

        def start_capture():
            nonlocal stats
            errors.clear()
            stats = None
            if native:
                scale = (find(a.output) or {}).get("scale", a.scale)
                process = subprocess.Popen(native_command(a, w, h, devices, flags), stdout=subprocess.PIPE,
                                           stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                           env=dict(os.environ, SCREENFERRY_CURSOR_SCALE=str(scale)))
                stats = threading.Thread(target=capture_stats, args=(process, fan, errors), daemon=True)
                stats.start()
            else:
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
                if time.monotonic() - last_restart >= 3 and restore_mode(a):
                    last_restart = time.monotonic()
                elif native:
                    changed = fallback(flags, "cursor" in errors)
                    if changed is not None:
                        flags = changed
                    elif not a.tiles:
                        native = False
                    else:
                        raise error
                    print(f"Retrying capture: {flags if native else 'wf-recorder'}", flush=True)
                else:
                    raise error
                fan.reset()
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
