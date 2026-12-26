"""System service hooks for the private graph belonging to the published seat."""
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fleet_pipewire
from fleet_seat import _remove_stale_socket


def main(action):
    config = Path(os.environ['XDG_RUNTIME_DIR']) / 'screenferry-seat/host.toml'
    workspace = tomllib.loads(config.read_text())['workspace']
    remote = fleet_pipewire.remote_name(workspace)
    portal = remote + '-portal'
    runtime = fleet_pipewire._runtime(portal)
    endpoints = (runtime / remote, runtime / portal)
    if action == 'prepare':
        # ExecStartPost must never mistake an old inode for the new daemon.
        for endpoint in endpoints:
            if os.path.lexists(endpoint):
                _remove_stale_socket(endpoint)
        return
    if action == 'start':
        os.execv(sys.executable, [sys.executable, '-B', fleet_pipewire.__file__, workspace])
    if action != 'ready':
        raise ValueError('Expected prepare, start or ready')

    # A filename alone is not readiness. Complete a native protocol round trip
    # against only this named graph before releasing the listener's ordering job.
    deadline = time.monotonic() + 5
    while not all(endpoint.is_socket() for endpoint in endpoints):
        if time.monotonic() >= deadline:
            raise TimeoutError('No private PipeWire socket')
        time.sleep(.05)
    subprocess.run(['pw-dump', '-r', remote], stdout=subprocess.DEVNULL, check=True, timeout=3)


if __name__ == '__main__':
    main(sys.argv[1])
