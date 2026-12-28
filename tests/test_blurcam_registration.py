import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import fleet_endpoint as endpoint


class BlurCamRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root)))
        self.rows = [{'id': 0, 'type': 'PipeWire:Interface:Core', 'info': {'cookie': 82}}]
        self.add_camera(1, 'webcam')
        self.blur = self.add_camera(3, 'loopback', True)
        self.dump = self.enterContext(patch.object(endpoint.subprocess, 'check_output',
                                                   side_effect=lambda *a, **kw: json.dumps(self.rows)))
        self.local = self.enterContext(patch.object(endpoint, '_local_blurcam', return_value=True))

    def add_camera(self, key, name, loopback=False):
        props = {'media.class': 'Video/Source', 'node.name': name, 'object.serial': key,
                 'node.description': 'BlurCam (V4L2)'}  # Labels alone prove nothing.
        if loopback:
            props.update({'api.v4l2.cap.card': 'BlurCam', 'api.v4l2.cap.driver': 'v4l2 loopback',
                          'api.v4l2.path': '/dev/video42', 'device.api': 'v4l2'})
        port = {'node.id': key, 'port.direction': 'out', 'object.serial': key + 1}
        self.rows.extend([{'id': key, 'type': 'PipeWire:Interface:Node', 'info': {'props': props}},
                          {'id': key + 1, 'type': 'PipeWire:Interface:Port', 'info': {'props': port}}])
        return props

    def test_only_explicit_registration_promotes_exact_camera_and_keeps_live_identity(self):
        self.assertFalse(endpoint.blurcam_registration()[0])
        before = endpoint.inventory('pipewire-0')['camera']
        self.assertEqual([c['name'] for c in before], ['webcam', 'loopback'])
        self.assertFalse(list(self.root.iterdir()))
        self.assertTrue(endpoint.blurcam_registration(register=True)[0])
        self.assertTrue(endpoint.blurcam_registration()[0])
        self.assertEqual(endpoint.inventory('private')['camera'], before)
        self.rows[0]['info']['cookie'] = 93
        camera, other = endpoint.inventory('pipewire-0')['camera']
        self.assertEqual(camera['name'], 'loopback')
        self.assertIn('registered', camera['label'])
        self.assertEqual(camera['identity'], '93:3:4')
        self.assertEqual(other['name'], 'webcam')

    def test_blur_offer_requires_the_selected_registered_local_device(self):
        graph = endpoint._Graph()
        graph.apply(self.rows)
        self.assertFalse(endpoint._sender_blurred(graph, 'pipewire-0', 3))
        self.assertTrue(endpoint.blurcam_registration(register=True)[0])
        self.assertTrue(endpoint._sender_blurred(graph, 'pipewire-0', 3))
        self.assertFalse(endpoint._sender_blurred(graph, 'private', 3))
        self.assertFalse(endpoint._sender_blurred(graph, 'pipewire-0', 1))
        self.local.return_value = False
        self.assertFalse(endpoint._sender_blurred(graph, 'pipewire-0', 3))

    def test_linked_provider_stays_registered_but_cannot_be_selected_again(self):
        self.assertTrue(endpoint.blurcam_registration(True)[0])
        self.rows.append({'id': 5, 'type': 'PipeWire:Interface:Link',
                          'info': {'output-node-id': 3, 'input-node-id': 8}})
        registered, message = endpoint.blurcam_registration()
        self.assertTrue(registered)
        self.assertIn('in use', message)
        self.assertFalse(endpoint.blurcam_registration(True)[0])
        self.assertEqual([row['name'] for row in endpoint.inventory('pipewire-0')['camera']], ['webcam'])
        self.rows.pop()
        self.assertEqual(endpoint.inventory('pipewire-0')['camera'][0]['name'], 'loopback')

    def test_busy_registered_loopback_never_promotes_a_same_named_camera(self):
        self.assertTrue(endpoint.blurcam_registration(True)[0])
        self.add_camera(5, 'loopback')
        self.rows.append({'id': 7, 'type': 'PipeWire:Interface:Link',
                          'info': {'output-node-id': 3, 'input-node-id': 8}})
        self.assertFalse(endpoint.blurcam_registration(True)[0])
        choices = endpoint.inventory('pipewire-0')['camera']
        self.assertIn('82:5:6', [item['identity'] for item in choices])
        self.assertFalse(any('registered' in item['label'] for item in choices))

    def test_stale_pin_never_moves_to_another_device_or_name(self):
        self.assertTrue(endpoint.blurcam_registration(True)[0])
        for key, value in [('api.v4l2.path', '/dev/video43'), ('node.name', 'another')]:
            with patch.dict(self.blur, {key: value}):
                self.assertFalse(endpoint.blurcam_registration()[0])
                self.assertEqual(endpoint.inventory('pipewire-0')['camera'][0]['name'], 'webcam')
        self.assertTrue(endpoint.blurcam_registration()[0])

    def test_missing_unverified_or_ambiguous_source_cannot_be_registered(self):
        with patch.dict(self.blur, {'api.v4l2.cap.card': 'Other'}):
            self.assertFalse(endpoint.blurcam_registration(True)[0])
        self.local.return_value = False
        self.assertFalse(endpoint.blurcam_registration(True)[0])
        self.local.return_value = True
        self.add_camera(5, 'second', True)
        self.rows.pop()  # Even a second source without a usable port makes it ambiguous.
        self.assertFalse(endpoint.blurcam_registration(True)[0])
        self.dump.side_effect = FileNotFoundError()
        self.assertFalse(endpoint.blurcam_registration(True)[0])
        self.assertFalse(list(self.root.iterdir()))
