import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("uv"), "uv is required to build release artifacts")
    def test_wheel_includes_bundled_remote_script(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            subprocess.run(
                ["uv", "build", "--wheel", "--out-dir", temp_dir],
                check=True,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=120,
            )
            wheel_path = next(Path(temp_dir).glob("livemcp-*.whl"))

            with zipfile.ZipFile(wheel_path) as wheel:
                wheel_files = set(wheel.namelist())
                metadata_path = next(name for name in wheel_files if name.endswith(".dist-info/METADATA"))
                requirement = next(
                    line for line in wheel.read(metadata_path).decode().splitlines()
                    if line.startswith("Requires-Dist: mcp[cli]")
                )
                self.assertIn("<3", requirement)
                self.assertIn(">=2.3.0", requirement)

            self.assertIn("livemcp/remote_script/__init__.py", wheel_files)
            self.assertIn("livemcp/remote_script/server.py", wheel_files)
            self.assertIn("livemcp/remote_script/handlers/session.py", wheel_files)
            self.assertIn("livemcp/max_bridge/README.md", wheel_files)
            self.assertIn("livemcp/max_bridge/device_bridge.js", wheel_files)
            self.assertIn("livemcp/max_bridge/device_server.js", wheel_files)
            self.assertIn("livemcp/max_bridge/schema.json", wheel_files)
            self.assertIn("livemcp/docs/__init__.py", wheel_files)
            self.assertIn("livemcp/docs/sync.py", wheel_files)
            self.assertIn("livemcp/tools/docs.py", wheel_files)


if __name__ == "__main__":
    unittest.main()
