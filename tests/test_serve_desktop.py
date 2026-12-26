import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("serve_desktop", str(ROOT / "host/serve-desktop"))
server = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(server)


class SelectionTests(unittest.TestCase):
    def test_service_session_and_inherited_pair_must_match_exact_instance(self):
        instances = json.dumps([dict(instance="other", wl_socket="wayland-1"),
                                dict(instance="selected", wl_socket="wayland-2")])
        with patch.dict(os.environ, {}, clear=True), patch.object(
            server, "query", side_effect=["selected\0wayland-2\0", instances, instances]
        ):
            server.session()
            self.assertEqual(os.environ["WAYLAND_DISPLAY"], "wayland-2")
            os.environ["WAYLAND_DISPLAY"] = "wayland-1"
            with self.assertRaisesRegex(RuntimeError, "do not match"):
                server.session()

    def test_never_complete_a_partial_session_from_another_desktop(self):
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-1"}, clear=True), patch.object(
            server, "query", return_value="other\0wayland-2\0"
        ), self.assertRaisesRegex(RuntimeError, "No matching"):
            server.session()

    def test_list_and_selection_exclude_private_disabled_and_unsafe_outputs(self):
        monitors = [dict(name="DP-1"), dict(name="eDP-1", disabled=True),
                    dict(name="DP-2", dpmsStatus=False), dict(name="DP-3", private=True),
                    dict(name="DP-4", locked=True), dict(name="SCREENFERRY-APP-abcdef12-1"),
                    dict(name="SCREENFERRY-IPAD-APPS-0123456789abcdef"), dict(name="FALLBACK"),
                    dict(name="DP-1;rm"), dict(name="-o")]
        state = f"User={os.getuid()}\nType=wayland\nLockedHint=no\nActive=yes\n"
        with patch.object(server, "graphical_session", return_value="3"), patch.object(
            server, "query", side_effect=[state, json.dumps(monitors)] * 3
        ):
            self.assertEqual(list(server.outputs()), ["DP-1"])
            for name in ("DP-42", monitors[6]["name"]):
                with self.assertRaisesRegex(RuntimeError, "unavailable"):
                    server.selected(name)

    def test_locked_or_missing_lock_state_fails_closed(self):
        state = f"User={os.getuid()}\nType=wayland\nActive=yes\n"
        for status in (state + "LockedHint=yes", state, state.replace("yes", "no") + "LockedHint=no",
                       "User=999999\nType=wayland\nActive=yes\nLockedHint=no"):
            with patch.object(server, "graphical_session", return_value="3"), patch.object(
                server, "query", return_value=status
            ), self.assertRaisesRegex(RuntimeError, "Unlock"):
                server.selected("DP-1")


# Exercise the executable's descriptor redirection and real child lifetime in an
# isolated process. Substitute only desktop discovery, capture and Wayland input.
BOOTSTRAP = '''
import os, runpy, socket, sys
from pathlib import Path
script, root, broker = sys.argv[1:]
sys.argv = [script, "DP-1"]
ns = runpy.run_path(script)
src = socket.socket(fileno=int(broker))
def subscribe(args, name, size, legacy):
    assert args.mirror == name == "DP-1" and size == (1080, 1920) and not legacy
    print("Encoder fallback", flush=True)
    return src

def selected(name):
    if (Path(root) / "locked").exists():
        raise RuntimeError("locked")
    return dict(width=1920, height=1080, transform=1)

sender = runpy.run_path(str(ns["ROOT"] / "daylight-display"))
sender["subscribe"] = subscribe
runpy.run_path = lambda path: sender
ns["main"].__globals__.update(session=lambda: None, selected=selected, TOUCH=Path(root) / "touch")
ns["main"]()
'''


class StreamTests(unittest.TestCase):
    def start(self, fx=0.75, fail_input=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        helper = root / "touch"
        helper.write_text('''#!/usr/bin/python3
from pathlib import Path
import sys
assert sys.argv[1:] == ["DP-1", "0.75", "1.0", "receiver"]
print("not video", flush=True)
Path(__file__).with_name("input").write_bytes(sys.stdin.buffer.read())
''')
        if fail_input:
            helper.write_text("#!/usr/bin/python3\nraise SystemExit(1)\n")
        helper.chmod(0o755)
        src, child = socket.socketpair()
        self.enterContext(src)
        with child:
            proc = subprocess.Popen([sys.executable, "-c", BOOTSTRAP, loader.path, str(root), str(child.fileno())],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    pass_fds=(child.fileno(),))
        self.addCleanup(self.stop, proc)
        header = struct.pack(">HHff", 1080, 1920, fx, 1)
        frame = struct.pack(">IQ", 4, 32) + b"data"
        src.sendall(header + frame)
        if fx > 0 and not fail_input:
            self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
            self.assertEqual(proc.stdout.read(len(header + frame)), header + frame)
        return root, proc, src

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()

    def test_input_and_disconnect_release_child_with_idle_broker(self):
        root, proc, src = self.start()
        events = struct.pack(">BHHh", 17, 42, 0, 0) + struct.pack(">BHHh", 4, 0, 0, 0)
        out, err = proc.communicate(events, timeout=3)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out, b"")
        self.assertIn(b"Encoder fallback", err)
        self.assertEqual((root / "input").read_bytes(), events)
        self.assertEqual(src.recv(1), b"")

    def test_capture_failure_closes_helper_even_with_ssh_input_open(self):
        root, proc, src = self.start()
        src.close()
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertIn(b"capture stopped", proc.stderr.read())
        self.assertEqual((root / "input").read_bytes(), b"")

    def test_broker_disconnect_while_ssh_output_is_backed_up(self):
        root, proc, src = self.start()
        src.setblocking(False)
        with self.assertRaises(BlockingIOError):
            block = bytes(65536)
            while True:
                src.send(block)
        src.close()
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertIn(b"capture stopped", proc.stderr.read())
        self.assertEqual((root / "input").read_bytes(), b"")

    def test_input_failure_stops_idle_capture(self):
        _, proc, _ = self.start(fail_input=True)
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertIn(b"input stopped", proc.stderr.read())

    def test_lock_stops_an_idle_session(self):
        root, proc, _ = self.start()
        (root / "locked").touch()
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertIn(b"locked", proc.stderr.read())
        self.assertEqual((root / "input").read_bytes(), b"")

    def test_interactive_header_never_starts_input_or_writes_video(self):
        root, proc, _ = self.start(-1)
        self.assertNotEqual(proc.wait(timeout=3), 0)
        self.assertIn(b"not a flat desktop", proc.stderr.read())
        self.assertEqual(proc.stdout.read(), b"")
        self.assertFalse((root / "input").exists())
