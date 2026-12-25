import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class MaxRuntimeTests(unittest.TestCase):
    def test_device_bridge_runtime(self):
        result = subprocess.run(
            ["node", str(Path(__file__).with_suffix(".js"))], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
