"""Compile the viewer and exercise its display failure reports without a device."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.getenv('ANDROID_JAR') and shutil.which('java') and shutil.which('javac'),
                     'JDK and ANDROID_JAR required')
class AndroidDisplayTests(unittest.TestCase):
    def test_tailnet_display_reports(self):
        sdk = os.environ['ANDROID_JAR']
        with tempfile.TemporaryDirectory() as classes:
            subprocess.run(['javac', '--release', '8', '-cp', sdk, '-d', classes,
                            *(ROOT / 'android').glob('*.java'), ROOT / 'tests/AndroidDisplayHarness.java'], check=True)
            subprocess.run(['java', '-ea', '-cp', os.pathsep.join((classes, sdk)),
                            'dev.daylight.display.AndroidDisplayHarness'], check=True, timeout=5)
