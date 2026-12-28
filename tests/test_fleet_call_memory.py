"""Synthetic local taps only: no devices, models or live HTTP requests."""
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
import socket
import struct
import sys
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

HOST = Path(__file__).resolve().parents[1] / 'host'
sys.path.insert(0, str(HOST))

import fleet_call_memory as captions


class _ImmediateSpeech:
    def feed(self, pcm):
        return [('audio', pcm), ('end', 0.02)]


class Captions(unittest.TestCase):
    def setUp(self):
        self.peer, self.source = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.peer.settimeout(2)
        self.addCleanup(self.peer.close)
        self.text = Queue()
        self.ends = Queue()
        self.session = captions.CaptionSession(self.source, lambda *row: self.text.put(row), self.ends.put, 'homelab')
        runtime = patch.object(captions, '_runtime', return_value=(Path('/unused'), sys.executable))
        runtime.start()
        self.addCleanup(runtime.stop)
        self.addCleanup(self.session.stop)

    def start_synthetic(self):
        endpoints = patch.object(captions, '_endpoints', return_value={'mic': _ImmediateSpeech()})
        endpoints.start()
        self.addCleanup(endpoints.stop)
        self.session.start()

    def test_duplex_voice_and_silence_are_separate_and_bounded(self):
        try:
            from call_memory.live.audio import Endpointer
        except ImportError:
            self.skipTest('Optional Call Memory endpointer unavailable')
        # Real endpointing, but never instantiate Whisper or run a command.
        def recognize(pcm):
            return f'{len(pcm)} bytes: {struct.unpack_from("<h", pcm, len(pcm) - 2)[0]}'

        self.session._transcribe = recognize
        self.session.start()
        for _ in range(160):
            self.peer.send(b'M' + bytes(1920))
        for _ in range(150):
            self.peer.send(b'M' + struct.pack('<hhh', 900, 1800, -300) * 320)
            self.peer.send(b'S' + struct.pack('<h', -1200) * 960)
        self.assertEqual(self.text.get(timeout=2), ('mic', '96000 bytes: 800'))
        self.assertEqual(self.text.get(timeout=2), ('speaker', '96000 bytes: -1200'))

    def test_stop_after_failed_start(self):
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError('private detail')):
            with self.assertRaisesRegex(RuntimeError, 'Could not start'):
                self.session.start()
        self.session.stop()
        self.assertEqual(self.peer.recv(1), b'')
        self.assertTrue(self.ends.empty())

    def test_stop_before_start_never_opens_a_model(self):
        self.session.stop()
        self.assertEqual(self.source.fileno(), -1)
        with patch.object(captions, '_endpoints') as load:
            self.session.start()
            self.session._reader.join(timeout=2)
            load.assert_not_called()

    def test_stop_during_inference_closes_immediately_and_discards_text(self):
        release = threading.Event()
        started = Queue()

        def recognize(pcm):
            started.put((threading.current_thread(), bytes(pcm)))
            release.wait(timeout=2)
            return 'stale'

        self.session._transcribe = recognize
        self.addCleanup(release.set)
        self.start_synthetic()
        self.peer.send(b'M' + struct.pack('<hhh', -1, -2, -6) * 320)
        worker, samples = started.get(timeout=2)
        self.assertEqual(samples, struct.pack('<h', -3) * 320)
        self.peer.send(b'M' + bytes(1920))
        self.session.stop()
        self.assertEqual(self.source.fileno(), -1)
        release.set()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(started.empty())
        self.assertTrue(self.text.empty())
        self.assertTrue(self.ends.empty())

    def test_tap_loss_does_not_flush_or_reopen(self):
        self.start_synthetic()
        self.peer.close()
        self.assertIn('stopped', self.ends.get(timeout=2))
        self.assertEqual(self.source.fileno(), -1)
        self.assertTrue(self.text.empty())

    def test_oversize_packet_cannot_become_a_valid_frame(self):
        self.session._transcribe = Mock(return_value='not approved')
        self.start_synthetic()
        self.peer.send(b'M' + bytes(1921))
        self.assertIn('stopped', self.ends.get(timeout=2))
        self.session._transcribe.assert_not_called()

    def test_expired_before_first_frame(self):
        with patch.object(captions, '_clock', return_value=self.session._deadline):
            self.start_synthetic()
            self.peer.send(b'M' + bytes(1920))
            self.assertIn('expired', self.ends.get(timeout=2))
        self.assertEqual(self.source.fileno(), -1)

    def test_missing_package_is_safe_and_releases_tap(self):
        with patch.dict(sys.modules, {'call_memory.live.audio': None}):
            self.session.start()
            self.assertIn('Call Memory', self.ends.get(timeout=2))
        self.assertEqual(self.peer.recv(1), b'')

    def test_nonvolatile_scratch_refused_before_launch(self):
        with patch.object(captions, '_private_tmpfs', return_value=False), \
                patch.object(captions.subprocess, 'Popen') as launch:
            with self.assertRaises(OSError):
                self.session._transcribe(bytes(6400))
            launch.assert_not_called()

    @unittest.skipUnless(Path('/dev/shm').is_dir(), 'Linux tmpfs required')
    def test_failed_recognizer_leaves_no_scratch_recording(self):
        directories = []

        @contextmanager
        def launch(command, **kwargs):
            scratch = Path(command[-1])
            directories.append(scratch)
            self.assertEqual(scratch.stat().st_mode & 0o077, 0)
            (scratch / 'utterance.wav').write_bytes(b'synthetic')
            yield Mock(returncode=1, communicate=Mock(return_value=(b'', None)))

        with patch.object(captions.subprocess, 'Popen', launch):
            with self.assertRaises(OSError):
                self.session._transcribe(bytes(6400))
        self.assertEqual(len(directories), 1)
        self.assertFalse(directories[0].exists())


class Providers(unittest.TestCase):
    def setUp(self):
        self.config = Mock()
        provider = patch.dict(sys.modules, {'call_memory.live.config': self.config})
        provider.start()
        self.addCleanup(provider.stop)
        self.root = Path('/unused')
        self.env = {'CALL_MEMORY_ASR_URL': 'wss://test.invalid'}
        self.cfg = {'provider': 'mercury', 'fallback_provider': 'chatgpt'}
        self.live = {'asr': {'provider': 'remote', 'local_fallback': True},
                     'translate_incoming': True, 'language': 'es', 'llm': self.cfg}
        self.engine = self.config.build_asr.return_value
        self.engine.primary = SimpleNamespace(name='homelab')
        self.engine.fallback = SimpleNamespace(name='local whisper base')
        self.client = Mock()
        self.config.build_notes_client.return_value = self.client, 'unused'

    def test_provider_disclosure_does_not_send_content_or_open_mic(self):
        with patch.object(captions, '_runtime', return_value=(self.root, sys.executable)), \
             patch.object(captions, '_settings', return_value=(self.live, self.env)):
            self.assertEqual(captions.provider_labels(), ('homelab → local whisper base', 'Mercury → ChatGPT'))
            self.engine.replay.assert_not_called()
            self.config.build_notes_client.assert_not_called()
            self.config.build_asr.side_effect = ValueError('offline')
            self.assertEqual(captions.provider_labels(), ('', 'Mercury → ChatGPT'))

    def test_transcribe_with_configured_asr_not_translation_override(self):
        self.engine.replay.return_value = ' Speech in the meeting. ', 'local whisper base'
        text = captions._recognize(b'synthetic', 'homelab → local whisper base', self.root, self.live, self.env)
        self.assertEqual(text, 'Speech in the meeting.')
        self.config.build_asr.assert_called_once_with(dict(self.live, translate_incoming=False),
                                                     env=self.env, root=self.root)
        self.assertTrue(self.live['translate_incoming'])
        self.engine.replay.assert_called_once_with(b'synthetic')
        self.engine.close.assert_called_once()

    def test_changed_fallback_cannot_receive_speech_or_text(self):
        with self.assertRaises(RuntimeError):
            captions._recognize(b'selected', 'homelab', self.root, self.live, self.env)
        self.engine.replay.assert_not_called()
        self.engine.close.assert_called_once()
        with self.assertRaises(RuntimeError):
            captions._draft('selected', 'Mercury', self.root, self.cfg)
        self.config.build_notes_client.assert_not_called()

    def test_explicit_draft_uses_configured_notes_and_fallback(self):
        self.client.complete.return_value = {'content': '{"notes": "Review on Tuesday."}'}
        result = captions._draft('We will review on Tuesday.', 'Mercury → ChatGPT', self.root, self.cfg)
        self.assertEqual(result, 'Review on Tuesday.')
        self.config.build_notes_client.assert_called_once_with(self.cfg, self.root)
        self.assertEqual(self.client.complete.call_args.args[0][-1]['content'], 'We will review on Tuesday.')

    def test_notes_off_or_empty_does_not_launch(self):
        self.assertEqual(captions._notes_label({'provider': 'off', 'fallback_provider': 'mercury'}), '')
        with patch.object(captions.subprocess, 'run') as run:
            for text, label in [(' ', 'Mercury'), ('confidential', '')]:
                with self.assertRaises(RuntimeError):
                    captions.draft_notes(text, label)
            run.assert_not_called()

    def test_provider_failure_does_not_leak_details_or_return_placeholder(self):
        with patch.object(captions, '_runtime', return_value=(self.root, sys.executable)), \
             patch.object(captions.subprocess, 'run', side_effect=OSError('confidential provider detail')):
            with self.assertRaisesRegex(RuntimeError, 'Call Memory') as error:
                captions.draft_notes('secret', 'Mercury')
            self.assertNotIn('confidential', str(error.exception))
        for content in ('not JSON', '{"notes": ""}', '{"notes": []}'):
            self.client.complete.return_value = {'content': content}
            with self.assertRaisesRegex(RuntimeError, 'no usable notes'):
                captions._draft('Hello', 'Mercury → ChatGPT', self.root, self.cfg)
