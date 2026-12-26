"""Meeting-app binding with synthetic audio on a private graph. No devices, no network."""
from array import array
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

HOST = Path(__file__).resolve().parents[1] / 'host'
sys.path.insert(0, str(HOST))

from fleet_audio import FleetAudio, Frame, Grant
from fleet_meeting import _CAMERA, _pin_graph, plan
from fleet_pipewire import remote_name


REMOTE = 'fleet.test'


def node(identifier, name, media_class, **props):
    return {'id': identifier, 'type': 'PipeWire:Interface:Node', 'info': {'props': {
        'node.name': name, 'media.class': media_class, 'object.serial': 100 + identifier, **props}}}


def stream(identifier, media_class, token='run', fallback='false'):
    return node(identifier, f'app{identifier}', media_class, **{
        'screenferry.meeting': token, 'node.dont-fallback': fallback != 'true', 'node.dont-reconnect': True})


def port(identifier, owner, name):
    return {'id': identifier, 'type': 'PipeWire:Interface:Port', 'info': {'props': {
        'node.id': owner, 'port.name': name,
        'port.direction': 'out' if name.startswith(('output', 'capture')) else 'in'}}}


def link(source, sink):
    return {'id': 900 + source, 'type': 'PipeWire:Interface:Link',
            'info': {'output-node-id': source, 'input-node-id': sink}}


ENDPOINTS = [node(1, REMOTE + '.mic', 'Audio/Source'), node(2, REMOTE + '.speaker', 'Audio/Sink'),
             port(11, 1, 'capture_MONO'), port(12, 2, 'playback_MONO')]


class PlanTests(unittest.TestCase):
    def test_one_tagged_isolated_stream_per_direction(self):
        graph = ENDPOINTS + [
            stream(3, 'Stream/Output/Audio', token='other'), port(13, 3, 'output_MONO'),
            stream(4, 'Stream/Output/Audio', fallback='true'), port(14, 4, 'output_MONO'),
            stream(5, 'Stream/Output/Audio'), port(15, 5, 'output_MONO'),
            stream(6, 'Stream/Output/Audio'), port(16, 6, 'output_MONO'),
            stream(7, 'Stream/Input/Audio'), port(17, 7, 'input_MONO')]
        self.assertEqual(plan(graph, REMOTE, 'run')[1], [['pw-link', '11', '17'], ['pw-link', '15', '12']])

    def test_stereo_is_downmixed_before_it_can_be_linked(self):
        graph = ENDPOINTS + [stream(3, 'Stream/Output/Audio'), port(13, 3, 'output_FL'), port(14, 3, 'output_FR')]
        commands = plan(graph, REMOTE, 'run')[1]
        self.assertEqual([c[:4] for c in commands], [['pw-cli', 'set-param', '3', 'PortConfig']])

    def test_held_portal_connections_get_only_the_camera_or_nothing(self):
        client = lambda i, access: {'id': i, 'type': 'PipeWire:Interface:Client',
                                    'info': {'props': {'pipewire.access': access, 'object.serial': 100 + i}}}
        base = ENDPOINTS + [client(9, 'restricted'), client(10, 'unrestricted'),
                            {'id': 6, 'type': 'PipeWire:Interface:Factory',
                             'info': {'props': {'factory.name': 'client-node'}}}]
        source = [node(8, REMOTE + '.camera', 'Video/Source'), port(18, 8, 'capture_1')]
        graph = base + source + [stream(3, 'Stream/Input/Video'), port(13, 3, 'input_1'),
                                 stream(4, 'Stream/Input/Video', token='other'), port(14, 4, 'input_1'),
                                 stream(5, 'Stream/Input/Video'), port(15, 5, 'input_1'), link(8, 3)]
        linked, commands = plan(graph, REMOTE, 'run', (_CAMERA,))
        self.assertEqual((linked, commands[0][1:], commands[1:]),
                         ({'camera': 3}, ['9', '109', '6', '8', '108'], [['pw-link', '18', '15']]))
        # Camera lost: the connection is still released, seeing no camera.
        self.assertEqual(plan(base, REMOTE, 'run', (_CAMERA,))[1][0][1:], ['9', '109', '6', '0', '0'])
        self.assertEqual(plan(graph, REMOTE, 'run')[1], [])

    def test_existing_link_is_never_replaced_or_joined(self):
        graph = ENDPOINTS + [node(3, 'guest', 'Stream/Output/Audio'), link(3, 2),
                             stream(5, 'Stream/Output/Audio'), port(15, 5, 'output_MONO')]
        self.assertEqual(plan(graph, REMOTE, 'run'), ({}, []))


# Runs inside the sandbox: a PulseAudio client that records, plays and reports what it can reach.
APP = r'''
import json, os, socket, subprocess, sys, threading, time
from array import array
out, runtime = sys.argv[1], os.environ['XDG_RUNTIME_DIR']
def reachable(path):
    with socket.socket(socket.AF_UNIX) as probe:
        try: probe.connect(path)
        except OSError: return False
    return True
def names(kind):
    rows = subprocess.check_output(['pactl', 'list', 'short', kind], text=True).splitlines()
    return [row.split('\t')[1].rpartition('.')[2] for row in rows]
def connects(host):
    try: socket.create_connection((host, int(sys.argv[3])), 2).close()
    except OSError: return False
    return True
info = {'sound_hardware': os.path.exists('/dev/snd'), 'bus': os.environ.get('DBUS_SESSION_BUS_ADDRESS'),
        'video': [n for n in os.listdir('/dev') if n.startswith('video')],
        'x11': [os.environ.get('DISPLAY'), reachable('\0' + sys.argv[2])],
        'ports': [connects(host) for host in sys.argv[4:]],
        'wayland': reachable(os.environ['WAYLAND_DISPLAY']),
        'desktop_audio': [reachable(runtime + name) for name in ('/pipewire-0', '/pulse/native')],
        'sources': names('sources'), 'sinks': names('sinks'), 'mic_peak': 0}
def publish():
    with open(out + '.partial', 'w') as f: json.dump(info, f)
    os.replace(out + '.partial', out)
options = ['--raw', '--rate', '48000', '--format', 's16le', '--latency-msec', '40']
play = subprocess.Popen(['pacat', *options, '--channels', '2'], stdin=subprocess.PIPE, bufsize=0)
record = subprocess.Popen(['parec', *options, '--channels', '1'], stdout=subprocess.PIPE, bufsize=0)
def speak():
    block = array('h', [2000, 2000] * 960).tobytes()
    while True: play.stdin.write(block)
threading.Thread(target=speak, daemon=True).start()
while chunk := record.stdout.read(960):
    info['mic_peak'] = max(info['mic_peak'], max(array('h', chunk[:len(chunk) // 2 * 2]), default=0))
    publish()
time.sleep(60)  # like a browser, outlive the lost audio
'''


class GraphLifetimeTests(unittest.TestCase):
    def test_only_camera_meetings_depend_on_the_original_portal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        graph, portal = root / 'fleet', root / 'fleet-portal'

        def bind(path):
            listener = self.enterContext(socket.socket(socket.AF_UNIX))
            listener.bind(str(path))
            listener.listen()

        bind(graph)
        bind(portal)
        stack = self.enterContext(ExitStack())
        audio = _pin_graph(stack, [graph])
        video = _pin_graph(stack, [graph, portal])
        portal.unlink()
        bind(portal)
        with self.assertRaisesRegex(RuntimeError, 'graph was lost: fleet-portal'):
            video()
        audio()
        portal.unlink()
        portal.symlink_to(graph)
        with self.assertRaisesRegex(ValueError, 'private PipeWire socket'):
            _pin_graph(stack, [graph, portal])
        graph.unlink()
        bind(graph)
        with self.assertRaisesRegex(RuntimeError, 'graph was lost: fleet'):
            audio()


def until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        if time.monotonic() > deadline:
            raise TimeoutError
        time.sleep(.05)
    return value


@unittest.skipUnless(all(map(shutil.which, ('bwrap', 'pipewire', 'pw-cat', 'pw-dump', 'pw-cli', 'pw-link',
                                             'pactl', 'pacat', 'parec', 'pasta', 'ip')))
                     and os.path.exists('/dev/net/tun')
                     and subprocess.run(['bwrap', '--unshare-net', '--dev-bind', '/', '/', 'true'],
                                        capture_output=True).returncode == 0,
                     'needs PipeWire, the PulseAudio tools, pasta and unprivileged bubblewrap')
class IsolatedMeetingTests(unittest.TestCase):
    def test_app_hears_only_the_workspace_and_stops_with_the_graph(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='sfm-test-', dir='/tmp')))
        runtime = work / 'run'
        runtime.mkdir(mode=0o700)
        (runtime / 'pulse').mkdir()
        env = {k: v for k, v in os.environ.items() if k != 'PIPEWIRE_REMOTE'}
        env.update(XDG_RUNTIME_DIR=str(runtime), PIPEWIRE_RUNTIME_DIR=str(runtime), XDG_STATE_HOME=str(work / 'state'),
                   DBUS_SESSION_BUS_ADDRESS=f'unix:path={runtime}/bus', WAYLAND_DISPLAY='wayland-test', DISPLAY=':77')
        self.enterContext(patch.dict(os.environ, env, clear=True))
        # Stand-ins for the desktop's default audio servers, its compositor and,
        # in the abstract namespace, an X server.
        abstract = f'screenferry-test-{uuid.uuid4().hex}'
        for address in (*(str(runtime / name) for name in ('pipewire-0', 'pulse/native', 'wayland-test')),
                        '\0' + abstract):
            decoy = self.enterContext(socket.socket(socket.AF_UNIX))
            decoy.bind(address)
            decoy.listen()
        # X or PulseAudio over TCP, on loopback and on this machine's own addresses.
        tcp = self.enterContext(socket.socket())
        tcp.bind(('0.0.0.0', 0))
        tcp.listen()
        own = ['127.0.0.1'] + [a['local'] for row in json.loads(subprocess.check_output(
            ['ip', '-j', '-4', 'address', 'show', 'scope', 'global'])) for a in row['addr_info']]

        workspace = 'meeting-' + uuid.uuid4().hex[:8]
        remote = remote_name(workspace)
        log = (work / 'log').open('w+')
        self.addCleanup(log.close)

        def spawn(*argv):
            process = subprocess.Popen(argv, stdout=log, stderr=log)
            self.addCleanup(process.wait)
            self.addCleanup(process.terminate)
            return process

        graph = spawn(sys.executable, str(HOST / 'fleet_pipewire.py'), workspace)
        until((runtime / remote).exists)
        report = work / 'report.json'
        meeting = spawn(sys.executable, str(HOST / 'fleet_meeting.py'), workspace, '--',
                        sys.executable, '-c', APP, str(report), abstract, str(tcp.getsockname()[1]), *own)
        # Nobody has joined audio yet: the app must not start without its devices.
        until(lambda: 'Waiting for a device' in (work / 'log').read_text())
        time.sleep(.3)
        self.assertFalse(report.exists())
        audio = self.enterContext(FleetAudio(workspace))
        grants = [Grant(workspace, 'phone', 1, role) for role in ('mic', 'speaker')]
        for grant in grants:
            self.assertTrue(audio.grant(grant))
        heard, muted, stop = [], threading.Event(), threading.Event()

        def pump():
            samples = array('h', [1000] * 960).tobytes()
            while not stop.wait(.02):
                for grant in grants:
                    audio.refresh(grant)
                if not muted.is_set():
                    audio.submit(Frame(grants[0], time.monotonic_ns() // 1_000_000, samples))
                frame = audio.tick()
                if frame:
                    heard.append(max(array('h', frame.payload)))

        thread = threading.Thread(target=pump)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)

        info = until(lambda: report.exists() and (value := json.loads(report.read_text()))['mic_peak'] == 1000 and value)
        until(lambda: 2000 in heard)
        self.assertEqual(
            (info['sound_hardware'], info['video'], info['bus'], info['desktop_audio'], info['sinks']),
            (False, [], None, [False, False], ['speaker']))
        self.assertEqual((info['x11'], info['wayland']), ([None, False], True))
        self.assertEqual(info['ports'], [False] * len(own))
        self.assertEqual(sorted(info['sources']), ['mic', 'monitor'])

        # Phone silence leaves the app on the same private microphone.
        muted.set()
        time.sleep(.3)
        self.assertIsNone(meeting.poll())

        stop.set()
        thread.join()
        graph.terminate()
        self.assertEqual(meeting.wait(10), 2)
        log.seek(0)
        # The private PulseAudio server can notice the loss first and exit.
        self.assertRegex(log.read(), 'graph was lost|server exited')


if __name__ == '__main__':
    unittest.main()
