"""Exercise native DCS9 encoding on a render node, without a display or input seat."""
import argparse
import io
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import broker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device')
    parser.add_argument('--tiles', action='store_true', help='require both halves of 5120x1440')
    parser.add_argument('--fps', type=int, default=60)
    parser.add_argument('--mbps', type=int, default=12)
    args = parser.parse_args()
    if args.device not in broker._render_nodes():
        parser.error('expected an accessible DRM render node')
    size = broker.TILED_SIZE if args.tiles else (2240, 1260)
    devices = [args.device] * (2 if args.tiles else 1)
    cmd = broker.native_command(args, *size, devices, broker.SPATIAL_VAAPI, probe=True)
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True, timeout=6)
    stream = io.BytesIO(result.stdout)
    pairs = broker.read_pairs(stream, args.tiles, spatial=True)
    tiles = [bytearray() for _ in devices]
    params = [{} for _ in devices]
    for i in range(13):
        left, right, epoch = next(pairs)
        if epoch != (1 if i < 6 else 2):
            sys.exit(f'wrong layout epoch on picture {i}')
        for j, tile in enumerate(tiles):
            packet = (left, right)[j]
            _, sync = broker.access_unit(packet, params[j])
            if not packet or (i in (0, 6, 12) and not sync):
                sys.exit(f'missing picture or IDR on tile {j}, picture {i}')
            tile.extend(packet)
    if stream.read(1):
        sys.exit('unexpected extra pictures')
    for j, tile in enumerate(tiles):
        # The two halves swap dark/light on every picture except the final rate-change IDR.
        decoded = subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-f', 'h264', '-i', 'pipe:0',
                                  '-vf', 'scale=2:1:flags=area', '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1'],
                                 input=tile, stdout=subprocess.PIPE, check=True, timeout=5).stdout
        actual = [level > 128 for level in decoded]
        expected = [bool(min(i, 11) % 2 ^ (j if args.tiles else side)) for i in range(13) for side in (0, 1)]
        if actual != expected:
            sys.exit(f'wrong pixels, frame count or order on tile {j}: {list(decoded)}')
    print(f'{size[0]}x{size[1]}: decoded 13 pictures per tile across 2 epochs and a bitrate change')


if __name__ == '__main__':
    main()
