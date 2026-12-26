"""One named-output capture shared by independent local subscribers."""

import argparse
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import queue
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from devices import digest, is_app_output
from delivery import Fanout

ROOT = Path(__file__).resolve().parents[1]
NALS = re.compile(b"\x00\x00(?:\x00)?\x01")
TILED_SIZE = (5120, 1440)
FLAT_VAAPI = 32  # SHM screencopy, composited cursor, one VAAPI encoder
SPATIAL_VAAPI = 29 | 32  # GPU + sparse Aquamarine atlas with epochs, encoded via VAAPI
MAX_PACKET = 8 * 1024 * 1024


def tile_devices(nodes):
    """Map the leased video nodes to persistent names for the two V4L2 opens."""
    result = {}
    for path in sorted(Path("/dev/v4l/by-path").glob("*-video-index0")):
        node = path.resolve().name
        if node in nodes:
            result[node] = path
    return result


def read_pairs(pipe, tiled, cursor=None, spatial=False):
    header_size = 12 if spatial else 8
    while True:
        header = pipe.read(header_size)
        if len(header) != header_size:
            raise RuntimeError("Native capture stopped")
        left, right = struct.unpack_from(">II", header)
        epoch = struct.unpack_from(">I", header, 8)[0] if spatial else 0
        if epoch > 65535:
            raise RuntimeError("Invalid spatial epoch")
        if left == right == 0 and cursor and not spatial:
            length = pipe.read(4)
            if len(length) != 4 or not 1 <= (size := int.from_bytes(length, "big")) <= 256*256*4 + 9:
                raise RuntimeError("Invalid cursor length")
            payload = pipe.read(size)
            if len(payload) != size:
                raise RuntimeError("Incomplete cursor")
            cursor(payload)
            continue
        if (left + right + 4 > MAX_PACKET or not (left or right) or
                (not tiled and right) or (tiled and not (cursor or spatial) and not (left and right))):
            raise RuntimeError("Invalid tile lengths")
        a, b = pipe.read(left), pipe.read(right)
        if len(a) != left or len(b) != right:
            raise RuntimeError("Incomplete tile pair")
        yield a, b, epoch


def access_unit(packet, params):
    units = NALS.split(packet)[1:]
    for nal in units:
        if nal and nal[0] & 31 in (7, 8):
            params[nal[0] & 31] = nal
    sync = len(params) == 2 and any(n and n[0] & 31 == 5 for n in units)
    if sync:
        packet = b"".join(b"\0\0\0\1" + params[t] for t in (7, 8)) + packet
    return packet, sync


def frame_stamp(epoch):
    # Keep the low 32-bit feedback token intact. 48 bits suffice for >8 years
    # of monotonic microseconds; only spatial readers receive nonzero tags.
    return (epoch << 48) | (time.monotonic_ns() // 1000 & ((1 << 48) - 1))


def video_frames(pipe, tiled, native=False, cursor=None, spatial=False):
    # Only a complete pair of IDRs is a join point. A slow viewer drops both
    # halves together and cannot accidentally run one decoder a frame ahead.
    left, right = {}, {}
    if tiled:
        for a, b, epoch in read_pairs(pipe, True, cursor, spatial):
            a, sync_a = access_unit(a, left) if a else (b"", False)
            b, sync_b = access_unit(b, right) if b else (b"", False)
            size = len(a) + len(b) + 4
            if size > MAX_PACKET:
                raise RuntimeError("Tile pair exceeds the receiver limit")
            yield b"".join((struct.pack(">IQI", size, frame_stamp(epoch), len(a)), a, b)), sync_a and sync_b
    else:
        packets = read_pairs(pipe, False, cursor, spatial) if native else ((a, b"", 0) for a in read_packets(pipe))
        for packet, _, epoch in packets:
            packet, sync = access_unit(packet, left)
            yield struct.pack(">IQ", len(packet), frame_stamp(epoch)) + packet, sync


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


def aquamarine_version():
    plugins = json.loads(subprocess.check_output(["hyprctl", "-j", "plugin", "list"], text=True, timeout=3))
    return next((int(p["version"]) for p in plugins if p["name"] == "screenferry" and p["version"] in ("1", "2")), 0)


def path_for(name, legacy=False, aquamarine=False):
    # A mirror must never join a private display's unredacted video feed.
    prefix = "aq-" if aquamarine else ""
    return runtime() / (
        prefix + digest(os.environ["HYPRLAND_INSTANCE_SIGNATURE"] + name + str(legacy)) + ".sock"
    )


class FleetSpatial:
    """One inherited, revocable lease; not a named or rejoinable display."""

    def __init__(self, output):
        device = os.environ["SCREENFERRY_FLEET_DEVICE"]
        roles = os.environ["SCREENFERRY_FLEET_INPUT"]
        self.fd = int(os.environ["SCREENFERRY_FLEET_SPATIAL"])
        self.pid = int(os.environ["SCREENFERRY_FLEET_PID"])
        self.generation = int(os.environ["SCREENFERRY_FLEET_GENERATION"])
        if (os.environ.get("SCREENFERRY_FLEET") != "1" or not re.fullmatch(r"[0-9a-f]{16}", device)
                or output != "SCREENFERRY-IPAD-" + device or roles not in ("", "trackpad")
                or self.fd < 3 or self.pid <= 1 or not 0 < self.generation < 2**64):
            raise RuntimeError("Invalid spatial display lease")
        self.device = device
        self.trackpad = bool(roles)
        self.lock = threading.Lock()
        self.poll = select.poll()
        self.poll.register(self.fd, select.POLLIN | select.POLLRDHUP)
        if not self.current():
            raise RuntimeError("Spatial display lease ended")

    def current(self):
        # The feedback and workspace threads can reach a dispatch boundary
        # together. Python poll objects do not support concurrent poll calls.
        with self.lock:
            return not self.poll.poll(0)


@contextlib.contextmanager
def display_link(args, stream_size):
    """Request one new monitor. Its lifetime is bound to the broker socket."""
    fleet = getattr(args, "fleet", None)
    if not fleet and not re.fullmatch(r"SCREENFERRY-IPAD-[0-9a-f]{8}", args.output):
        raise RuntimeError("Aquamarine needs a new Screenferry iPad or Vision Pro display.")
    ipc = Path(os.environ["XDG_RUNTIME_DIR"]) / "hypr" / os.environ["HYPRLAND_INSTANCE_SIGNATURE"] / ".socket.sock"
    width, height = stream_size
    request = f"/screenferry:extend1 {args.output} {args.width} {args.height} {width} {height}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, socket.socket(socket.AF_UNIX) as control:
        server.bind(f"\0screenferry.aq1.{os.getpid()}")
        server.listen(1)
        server.settimeout(2)
        control.settimeout(5)
        control.connect(str(ipc))
        compositor = control.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if fleet:
            if struct.unpack("3i", compositor)[:2] != (fleet.pid, os.getuid()) or not fleet.current():
                raise RuntimeError("Spatial compositor or lease changed")
            request += f" {fleet.generation} {4 if fleet.trackpad else 0}"
        control.sendall(request.encode())
        reply = control.recv(1024).decode(errors="replace").strip()
        if reply != "ok":
            raise RuntimeError(f"Aquamarine display unavailable: {reply}. Load the matching Screenferry plugin or use screencopy.")
        link, _ = server.accept()
    with link:
        if link.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12) != compositor:
            raise RuntimeError("Aquamarine connection did not come from this compositor.")
        yield link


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


def _render_nodes():
    # A headless seat may have only a render node, without any primary card.
    for path in sorted(Path("/dev/dri").glob("renderD[0-9]*")):
        try:
            info = path.lstat()
        except OSError:
            continue
        minor = os.minor(info.st_rdev)
        if (stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) == 226 and
                minor >= 128 and path.name == f"renderD{minor}" and os.access(path, os.R_OK | os.W_OK)):
            yield str(path)


def _hardware_encoder(width, height, fps, mbps):
    """Require an actual joinable H.264 picture, not just a listed codec or GPU."""
    deadline = time.monotonic() + 3
    for device in (*_render_nodes(), None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        codec = "h264_vaapi" if device else "h264_v4l2m2m"
        cmd = ["ffmpeg", "-loglevel", "quiet", "-nostdin"]
        if device:
            cmd += ["-vaapi_device", device]
        cmd += ["-f", "lavfi", "-i", f"color=s={width}x{height}:r={fps}", "-frames:v", "1",
                "-c:v", codec, "-bf", "0", "-g", "30", "-b:v", str(mbps * 1000000)]
        if device:
            cmd += ["-vf", "format=nv12,hwupload", "-async_depth", "1"]
        else:
            cmd += ["-pix_fmt", "nv12", "-num_output_buffers", "2"]
        try:
            result = subprocess.run(cmd + ["-f", "h264", "pipe:1"], stdout=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, timeout=min(1.5, remaining))
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0 and access_unit(result.stdout, {})[1]:
            return codec, device
    return None


def hardware_usable():
    """Small diagnostic probe; the broker checks the actual target before streaming."""
    return _hardware_encoder(640, 480, 60, 10) is not None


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


def ave_budget(width, height, fallback=AVE_FALLBACK):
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
            return fallback
        cache.write_text(str(HEADROOM * speed))
        return HEADROOM * speed


def ave_rate(width, height, fps, budget):
    """The highest refresh rate up to fps at which the encoder keeps up with this size."""
    return next((rate for rate in (60, 45, 30) if rate <= fps and width * height * rate <= budget), min(fps, 30))


def spatial_frame(width, height, fps, budget):
    """Buy room for apps without changing the Linux desktop or slowing it down."""
    # The receiver uses the frame aspect ratio even when showing only a crop.
    # Try at most twice the pixel area, in coarse steps so slightly different
    # encoder timings don't require a new probe on every connection.
    for percent in range(140, 100, -5):
        w = width * percent // 1600 * 16
        h = round(height * w / (2 * width)) * 2
        if w > 4096 or h > 2304 or w * h * fps > budget:
            continue
        # A measurement at the desktop size isn't proof at the larger size.
        # Try one alternate size only; the viewer is waiting for a first frame.
        if w * h * fps <= ave_budget(w, h, fallback=0):
            return w, h
        break
    return width, height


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


def _recorder_command(args, source, target, apple_ave, budget, codec, device):
    filters = capture_filters(source, target, args.fps, apple_ave, args.extend, budget)
    cmd = [
        str(ROOT / "build/capture/wf-recorder"), "-y", "--no-dmabuf", "-o", args.output,
        "-B", str(args.fps), "-c", codec, "-b", "0", "-p", "g=30", "-p", f"b={args.mbps * 1000000}",
        "-m", "avi", "-f", "pipe:1",
    ]
    if device:
        # Keep screencopy, pacing and scaling in system memory. The encoder
        # consumes VAAPI surfaces, not raw NV12. Give rate control a real
        # frame interval rather than the recorder's microsecond time base.
        filters += f",settb=1/{args.fps},format=nv12,hwupload"
        cmd += ["-d", device, "-x", "vaapi", "-p", "async_depth=1"]
    elif codec == "h264_v4l2m2m":
        cmd += ["-x", "nv12", "-p", "num_output_buffers=2"]
    else:
        cmd += ["-x", "nv12", "-p", "preset=ultrafast", "-p", "tune=zerolatency",
                "-p", "x264-params=repeat-headers=1:keyint=30:scenecut=0"]
    return cmd + ["-F", filters]


def tablet_mode(size, percent, apple_ave):
    # Keep portrait orientation. Bound the native window before applying the
    # user's stream percentage, just as for the initial receiver greeting.
    width, height = even_size(*size)
    width, height = even_size(width * percent / 100, height * percent / 100)
    # Hyprland picks a different scale if either logical edge is fractional.
    # Keep both edges on the same eight-pixel grid across window sizes.
    step = 16 if apple_ave else 8
    aligned = max(step, width // step * step)
    return aligned, max(8, round(height * aligned / width / 8) * 8)


def set_mode(args, m):
    w, h = args.width, args.height
    x, y = m["x"], m["y"]
    if getattr(args, "tablet_window", False) and not is_app_output(args.output):
        from spatial_monitors import _rect
        from spatial_topology import adjacent

        others = [_rect(other) for other in monitors() if other["name"] != args.output]
        target = _rect(dict(x=x, y=y, width=w, height=h, scale=args.scale, transform=0))
        x, y = adjacent(_rect(m), target[2:], others)
    rule = f'hl.monitor({{output="{args.output}",mode="{w}x{h}@{args.fps}",position="{x}x{y}",scale={args.scale}}})'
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
    # SF-MODE compares against the plugin's startup dimensions, not a live
    # spatial mode. Only WorkspaceService knows which resize has committed.
    if not args.extend or getattr(args, "spatial", False):
        return False
    m = find(args.output)
    if not m or (m["width"], m["height"]) == (args.width, args.height):
        return False
    set_mode(args, m)
    print(f"Restored {args.output} to {args.width}x{args.height}", flush=True)
    return True


def _wait_flat_release(output, lease):
    # On a flat → spatial switch the last DCS6 subscriber has gone, but
    # its broker keeps the output for three seconds to allow a reconnect.
    # Only observe its removal. Never subscribe to or remove that output.
    ipc = Path(os.environ["XDG_RUNTIME_DIR"]) / "hypr" / os.environ["HYPRLAND_INSTANCE_SIGNATURE"]
    with socket.socket(socket.AF_UNIX) as events:
        events.settimeout(1)
        events.connect(str(ipc / ".socket2.sock"))
        deadline = time.monotonic() + 5
        monitor = find(output)
        while monitor and lease.current():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return find(output)
            ready, _, _ = select.select([events, lease.fd], [], [], remaining)
            if events in ready:
                data = events.recv(16384)
                if not data:
                    raise ConnectionError("Compositor event stream closed")
                if b'monitorremoved' in data:
                    monitor = find(output)
        if not lease.current():
            raise RuntimeError("Spatial display lease ended")
        return monitor


def configure(args, cleanup, stream_size=None):
    m = find(args.output)
    if args.extend:
        if m and getattr(args, "fleet", None) and path_for(args.output).is_socket():
            m = _wait_flat_release(args.output, args.fleet)
        if m:
            raise RuntimeError(
                f"Output already exists outside this capture: {args.output}"
            )
        if getattr(args, "aquamarine", False):
            args.display = cleanup.enter_context(display_link(args, stream_size))
        else:
            subprocess.run(
                ["hyprctl", "output", "create", "headless", args.output], check=True
            )
            cleanup.callback(subprocess.run, ["hyprctl", "output", "remove", args.output])
        time.sleep(2)
        m = find(args.output)
        w, h = args.width, args.height
        if m:
            mode = m["width"], m["height"], round(m["scale"], 4), round(m["refreshRate"])
            if mode != (w, h, round(args.scale, 4), args.fps) or (
                getattr(args, "tablet_window", False) and not is_app_output(args.output)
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
    return sw, sh, w, h


def _stream_header(sw, sh, w, h, *, interactive, spatial):
    # A spatial viewer sends normalized points in the visible desktop crop.
    # The fixed atlas can have a different aspect, but adds no input padding.
    ratio = 1 if spatial else (sw / sh) / (w / h)
    fx, fy = min(1, ratio), min(1, 1 / ratio)
    return struct.pack(">HHff", w, h, -fx if interactive else fx, -fy if spatial else fy)


def native_command(args, width, height, devices, flags, *, probe=False):
    source = "--probe-vaapi" if probe else str(args.display.fileno()) if flags & 8 else args.output
    return [str(ROOT / "build/screenferry-capture"), source, str(width), str(height),
            str(args.fps), str(args.mbps * 1000000), str(flags), *devices]


def vaapi_candidate():
    return os.access(ROOT / "build/screenferry-capture", os.X_OK) and any(_render_nodes())


def _probe_atlas(args, size, devices, timeout):
    """Prove the real DMA-BUF path, paired layout IDRs and rate change before creating any output."""
    cmd = native_command(args, *size, devices, SPATIAL_VAAPI, probe=True)
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    speed = re.search(rb"^VAAPI probe fps=(\d+)$", result.stderr, re.MULTILINE)
    if result.returncode or not speed:
        raise RuntimeError(result.stderr[-512:].decode(errors="replace").strip() or "native probe failed")
    pipe = io.BytesIO(result.stdout)
    frames = read_pairs(pipe, len(devices) == 2, spatial=True)
    headers = [{} for _ in devices]
    for i in range(13):
        left, right, epoch = next(frames)
        if epoch != (1 if i < 6 else 2) or not left or bool(right) != (len(devices) == 2):
            raise RuntimeError("incomplete or mistagged test atlas")
        keys = [access_unit(packet, params)[1] for packet, params in zip((left, right), headers)]
        if (i in (0, 6, 12) and not all(keys)) or any(keys) != all(keys):
            raise RuntimeError("missing or unaligned H.264 IDR")
    if pipe.read(1):
        raise RuntimeError("delayed test pictures")
    return int(speed[1])


def _spatial_vaapi(args):
    # The plugin requires 16-pixel atlas widths. Only the 5K wire mode
    # carries two tiles; never offer it on the strength of a single encode.
    size = (args.width, args.height)
    scaled = even_size(*(n * args.resolution_percent / 100 for n in size))
    sizes = [ave_size(*scaled)]
    if size == TILED_SIZE and args.resolution_percent == 100:
        sizes.insert(0, size)
    nodes = list(_render_nodes())
    deadline = time.monotonic() + 4
    for size in sizes:
        for node in nodes:
            if args.fleet and not args.fleet.current():
                raise RuntimeError("Spatial display lease ended")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            devices = [node] * (2 if size == TILED_SIZE else 1)
            try:
                speed = _probe_atlas(args, size, devices, min(remaining, 2.5))
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"VAAPI atlas probe at {size} on {node}: {exc}", flush=True)
                continue
            rate = next((hz for hz in (60, 45, 30, 15) if hz <= min(args.fps, speed * HEADROOM)), None)
            # Keep a verified 5K pair at a sustainable refresh, but prefer a
            # smaller atlas to forcing normal interactive sessions down to 15 Hz.
            if not rate or (size == TILED_SIZE and rate < min(30, args.fps)):
                continue
            print(f"VAAPI spatial atlas {size} at {rate} fps on {node}, {len(devices)} tile(s)", flush=True)
            return size, rate, devices
    raise RuntimeError("No native VAAPI encoder passed the spatial DMA-BUF and H.264 probe")


def capture_stats(proc, fan, errors):
    with proc.stderr:
        for line in proc.stderr:
            if line.startswith(b"SF "):
                fan.metrics = json.loads(line[3:])
            elif line == b"SF-MODE\n":
                errors.add("mode")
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
    p.add_argument("--tablet-window", action="store_true")
    p.add_argument("--legacy", action="store_true")
    p.add_argument("--tiles", nargs=2, metavar=("LEFT", "RIGHT"))
    p.add_argument("--ave", help="Persistent path to a single Apple encoder")
    p.add_argument("--interactive", action="store_true")
    p.add_argument("--aquamarine", action="store_true")
    p.add_argument("--spatial", action="store_true")
    p.add_argument("--fleet-viewer", type=int)
    p.add_argument("--send-app", dest="apps", action="append")
    p.add_argument("--pick-apps", action="store_true")
    a = p.parse_args()
    if a.apps and not all(a.apps):
        p.error("Send apps requires a nonempty selection")
    if a.pick_apps and (a.apps or not a.tablet_window or a.ave):
        p.error("Choosing apps requires an unselected DCS6 tablet extension")
    send_apps = a.pick_apps or bool(a.apps)
    if send_apps != is_app_output(a.output) or (send_apps and (not a.extend or a.aquamarine)):
        p.error("Send apps requires a dedicated tablet output")
    apple_ave = a.encoder == "hardware" and bool(encoders())
    if a.tablet_window and (not a.extend or not a.output.startswith(("SCREENFERRY-", "DAYLIGHT-")) or
                            a.legacy or a.tiles or a.interactive or a.aquamarine):
        p.error("Window sizing requires a dedicated tablet output")
    percent, requested_fps = a.resolution_percent, a.fps
    stream_size = None
    a.fleet = None
    if a.fleet_viewer is not None:
        a.fleet = FleetSpatial(a.output)
        if not a.spatial or a.fleet_viewer < 3 or aquamarine_version() != 2:
            p.error("Fleet Spatial Workspace requires the matching Aquamarine plugin")
    if a.spatial and not a.aquamarine:
        p.error("Spatial Workspace requires a trusted Aquamarine extension")
    vaapi = a.spatial and a.encoder == "hardware" and not (apple_ave or a.tiles or a.ave)
    if a.aquamarine and not (a.extend and a.interactive and not a.legacy and
                             (vaapi or (apple_ave and (a.tiles or a.ave))) and
                             (a.fleet or re.fullmatch(r"SCREENFERRY-IPAD-[0-9a-f]{8}", a.output))):
        p.error("Aquamarine requires a trusted display and a native hardware encoder")
    vaapi_devices = []
    if a.tiles:
        if not (apple_ave and a.extend and (a.width, a.height) == TILED_SIZE and
                a.resolution_percent == 100 and not a.legacy and a.tiles[0] != a.tiles[1]):
            p.error("Tiling requires a native 5120×1440 extension and two Apple encoders")
        stream_size = TILED_SIZE
    elif a.extend and not a.legacy and (a.tablet_window or a.output.startswith("SCREENFERRY-IPAD-")):
        # Configure the desktop at the requested streaming resolution to avoid an extra scale.
        if vaapi:
            (a.width, a.height), a.fps, vaapi_devices = _spatial_vaapi(a)
        elif a.tablet_window:
            a.scale = 8 / round(8 / a.scale)
            a.width, a.height = tablet_mode((a.width, a.height), percent, apple_ave)
        else:
            a.width, a.height = even_size(a.width * percent / 100, a.height * percent / 100)
            if apple_ave:
                a.width, a.height = ave_size(a.width, a.height)
        if apple_ave:
            budget = ave_budget(a.width, a.height)
            a.fps = ave_rate(a.width, a.height, a.fps, budget)
        stream_size = (a.width, a.height)
        if apple_ave and a.spatial and a.resolution_percent == 100:
            stream_size = spatial_frame(a.width, a.height, a.fps, budget)
        geometry = runtime() / (a.output.removeprefix("SCREENFERRY-IPAD-") + ".desktop")
        if not a.fleet and not a.tablet_window and geometry.exists():
            a.width, a.height, a.scale = json.loads(geometry.read_text())
        a.resolution_percent = 100
    with contextlib.ExitStack() as clean:
        if a.spatial and not a.fleet:
            from spatial_workspace import SessionHomes
            homes = SessionHomes(a.output)
            clean.callback(homes.restore)
        sw, sh, w, h = configure(a, clean, stream_size)
        if send_apps:
            from tablet_apps import TabletApps
            # Establish ownership before exposing a socket or a single frame.
            # On teardown, stop capture, return windows, then remove the output.
            apps = TabletApps(a.output, a.apps or [])
            clean.callback(apps.close)
            try:
                apps.start(pick_apps=a.pick_apps)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                sys.exit(f"Send apps: {exc}")
        if a.spatial and not a.fleet:
            # LIFO: release app outputs, collect windows still on the
            # extension, disconnect it, then restore their physical homes.
            clean.callback(homes.collect)
        if stream_size:
            w, h = stream_size
        if a.resolution_percent != 100:
            w, h = even_size(
                w * a.resolution_percent / 100, h * a.resolution_percent / 100
            )
        if apple_ave:
            w, h = ave_size(w, h)
        source = sw, sh
        codec, device = "libx264", None
        if vaapi:
            codec = "h264_vaapi"
        elif apple_ave:
            codec = "h264_v4l2m2m"
        elif a.encoder == "hardware":
            choice = _hardware_encoder(w, h, a.fps, a.mbps)
            if choice:
                codec, device = choice
            else:
                print("No usable hardware encoder. Encoding in software.", flush=True)
        devices = vaapi_devices or a.tiles or (
            [a.ave] if a.ave and apple_ave and (a.aquamarine or (sw, sh) == (w, h)) else [])
        # GPU capture, separate cursor and partial pairs. v7 needs two complete
        # halves and the cursor in the picture, even on the new recorder.
        flags = SPATIAL_VAAPI if vaapi else 29 if a.spatial else 13 if a.aquamarine else 7 if a.interactive else 1
        # Flat fleet brokers run under systemd without the sender's environment.
        # Only the dedicated 16-digit outputs qualify. SHM has no scaler.
        if (device and a.extend and not (a.legacy or a.interactive) and source == (w, h)
                and re.fullmatch(r"SCREENFERRY-(?:IPAD|ANDROID)-[0-9a-f]{16}", a.output)
                and os.access(ROOT / "build/screenferry-capture", os.X_OK)):
            devices, flags = [device], FLAT_VAAPI
        native = bool(devices)
        if not a.tiles and not a.aquamarine:
            if not apple_ave:
                budget = AVE_FALLBACK
            elif not a.tablet_window:
                budget = ave_budget(w, h)
        if a.fleet:
            viewer = clean.enter_context(socket.socket(fileno=a.fleet_viewer))
            a.fleet.poll.register(viewer, select.POLLRDHUP)
            if not a.fleet.current():
                return
        else:
            sockpath = path_for(a.output, a.legacy, a.aquamarine)
            # Report fallback to subscribers without changing the stream header.
            software = sockpath.with_suffix(".software")
            software.unlink(missing_ok=True)
            clean.callback(software.unlink, missing_ok=True)
            if codec == "libx264":
                software.touch()
            listener = clean.enter_context(socket.socket(socket.AF_UNIX))
            sockpath.unlink(missing_ok=True)
            listener.bind(str(sockpath))
            clean.callback(sockpath.unlink, missing_ok=True)
            listener.listen()
            listener.settimeout(0.1 if a.tablet_window else 0.2 if send_apps else 0.4)
        header = _stream_header(sw, sh, w, h, interactive=native and a.interactive, spatial=a.spatial)
        fan = Fanout(header, a.fps, a.mbps * 1000000, runtime())
        if send_apps and a.tablet_window:
            from tablet_control import TabletControl
            fan.tablet = TabletControl(apps, fan, clean)
        failures = queue.SimpleQueue()
        errors = set()
        stats = None

        proc = None

        def finish():
            nonlocal proc
            if proc is None:
                return
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join()
            with fan.lock:
                fan.recorder = None
            # An intentional stop also ends the packet reader.
            if not failures.empty():
                failures.get()
            proc.stdout.close()
            if stats:
                stats.join()
                proc.stdin.close()
            proc = None
            if native and apple_ave:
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
                for packet, sync in video_frames(proc.stdout, len(devices) == 2, native, cursor, a.spatial):
                    if first_frame_deadline is None or sync:
                        fan.recorder = proc
                    fan.publish(packet, sync)
            except Exception as e:
                failures.put(e)

        reader = None
        first_frame_deadline = None

        def start_capture():
            nonlocal stats, reader, first_frame_deadline, native
            first_frame_deadline = None
            errors.clear()
            stats = None
            if native:
                scale = (find(a.output) or {}).get("scale", a.scale)
                try:
                    process = subprocess.Popen(native_command(a, w, h, devices, flags), stdout=subprocess.PIPE,
                                               stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                               pass_fds=(a.display.fileno(),) if a.aquamarine else (),
                                               env=dict(os.environ, SCREENFERRY_CURSOR_SCALE=str(scale)))
                except OSError as exc:
                    if flags != FLAT_VAAPI:
                        raise
                    print(f"Native VAAPI unavailable ({exc}). Using wf-recorder.", flush=True)
                    native = False
                else:
                    stats = threading.Thread(target=capture_stats, args=(process, fan, errors), daemon=True)
                    stats.start()
            if not native:
                cmd = _recorder_command(a, source, (w, h), apple_ave, budget, codec, device)
                print(f"Capturing {w}x{h} with {codec} {device or ''}", flush=True)
                process = subprocess.Popen(cmd, stdout=subprocess.PIPE)
            if not (apple_ave or a.aquamarine) and codec != "libx264":
                first_frame_deadline = time.monotonic() + 3
            reader = threading.Thread(target=capture, args=(process,), daemon=True)
            reader.start()
            return process

        def resize_window(size):
            nonlocal w, h, source
            target = tablet_mode(size, percent, apple_ave)
            if target == (w, h):
                return
            # Only restart the fixed-size encoder. Keep the output, input,
            # app homes, encoder lease and receiving socket throughout.
            previous = w, h, a.fps
            finish()
            a.width, a.height = target
            if apple_ave:
                # Don't run another benchmark on each stop of a live drag.
                a.fps = ave_rate(*target, requested_fps, budget)
            try:
                set_mode(a, find(a.output))
            except (RuntimeError, subprocess.CalledProcessError) as exc:
                print(f"Cannot resize tablet: {exc}; restoring {w}x{h}", flush=True)
                a.width, a.height, a.fps = previous
                restore_mode(a)
            w, h = a.width, a.height
            source = w, h
            fan.reset()
            with fan.lock:
                fan.header = _stream_header(w, h, w, h, interactive=False, spatial=False)
                # A zero-length packet with the window and actual encoded
                # dimensions precedes the new keyframe, never the old video.
                for viewer in fan.viewers:
                    viewer.workspace_state = struct.pack(">IHHHH", 0, *size, w, h)
                fan.lock.notify_all()

        if not fan.paused:
            proc = start_capture()
        clean.callback(finish)
        if a.spatial:
            from spatial import WorkspaceService
            fan.workspace = WorkspaceService(a.output, w, h, fan.workspace_state, (sw, sh), fleet=a.fleet)
            clean.callback(fan.workspace.close)
            if a.fleet:
                # The inherited socketpair is the only subscription; a
                # reconnect always creates a new atlas and a new generation.
                sender = threading.Thread(target=fan.serve, args=(viewer,), daemon=True)
                sender.start()
        last_restart = -float("inf")
        while True:
            if send_apps:
                apps.tick()
                if fan.tablet:
                    fan.tablet.poll()
                    if fan.paused:
                        finish()
            if a.tablet_window and (size := fan.take_window()):
                resize_window(size)
            if a.fleet:
                sender.join(.05)
                if not sender.is_alive() or not a.fleet.current():
                    return
            if a.spatial and not fan.workspace.thread.is_alive():
                raise RuntimeError("Spatial Workspace stopped")
            if "mode" in errors:
                errors.discard("mode")
                restore_mode(a)
            # An opened driver can still fail silently in the recorder. Only
            # a decodable IDR completes startup, including after a live resize.
            stalled = (proc is not None and first_frame_deadline is not None and
                       fan.recorder is None and time.monotonic() >= first_frame_deadline)
            if stalled or not failures.empty():
                error = RuntimeError("No hardware keyframe") if stalled else failures.get()
                finish()
                if a.aquamarine:
                    raise RuntimeError("Aquamarine display stopped. Check the plugin and GPU or select screencopy.") from error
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
                elif not apple_ave and codec != "libx264":
                    # Stay in software for this broker's lifetime. Preserve the
                    # listener, viewer state and resize protocol across the switch.
                    print(f"{codec} failed ({error}). Encoding in software.", flush=True)
                    codec, device = "libx264", None
                    software.touch()
                else:
                    raise error
                fan.reset()
            # Never encode a bare output, even across a resize. Resume with
            # a fresh encoder so no buffered pictures precede the selection.
            if proc is None and not fan.paused:
                proc = start_capture()
            if a.fleet:
                continue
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
