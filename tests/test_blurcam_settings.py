"""The local BlurCam worker's config contract, without a display or camera."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))


@unittest.skipUnless(importlib.util.find_spec('gi'), 'Needs system Python with GTK3 bindings')
class BlurCamSettingsTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        self.folder = Path(home) / '.config/blurcam'
        self.config = self.folder / 'config.json'
        self.source = self.folder / 'source'
        import blurcam_settings
        self.settings = blurcam_settings

    def test_absent_settings_do_not_enable_a_source_or_write_on_read(self):
        self.assertEqual(self.settings.load_settings(), ('off', True))
        self.assertFalse(self.folder.exists())
        self.settings.save_settings('BRIO 4K', False)
        self.assertEqual(self.source.read_text(), 'BRIO 4K\n')
        self.assertEqual(json.loads(self.config.read_text()), {'blur': 1})
        self.assertEqual(self.settings.load_settings(), ('BRIO 4K', False))

    def test_preserves_unknown_keys_and_reads_worker_blur_levels(self):
        self.folder.mkdir(parents=True)
        self.config.write_text('{"blur": 35, "model": {"version": 2}}')
        self.assertEqual(self.settings.load_settings(), ('off', True))
        self.settings.save_settings('off', True)
        self.assertEqual(json.loads(self.config.read_text()), {'blur': 151, 'model': {'version': 2}})
        self.assertEqual(self.source.read_text(), 'off\n')

    def test_unreadable_settings_or_failed_replace_do_not_change_the_source(self):
        self.settings.save_settings('off', True)
        with patch.object(os, 'replace', side_effect=PermissionError), self.assertRaises(PermissionError):
            self.settings.save_settings('BRIO', False)
        self.assertEqual(self.settings.load_settings(), ('off', True))
        self.assertEqual(set(self.folder.iterdir()), {self.source, self.config})
        for malformed in ('{', '[]', '{"blur": null}'):
            self.config.write_text(malformed)
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                self.settings.save_settings('BRIO', True)
            self.assertEqual(self.config.read_text(), malformed)
            self.assertEqual(self.source.read_text(), 'off\n')
