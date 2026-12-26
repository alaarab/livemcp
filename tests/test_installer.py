import ctypes
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from livemcp import installer, max_bridge_device


class InstallerTests(unittest.TestCase):
    def test_legacy_script_keeps_previous_install_on_copy_failure(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "install.py"
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, PROGRAMDATA=directory),
            mock.patch("platform.system", return_value="Windows"),
            mock.patch("shutil.copytree", side_effect=OSError("disk full")),
            mock.patch.object(sys, "path", sys.path.copy()),
        ):
            target = Path(directory) / "Ableton/Live 12 Suite/Resources/MIDI Remote Scripts"
            previous = target / "LiveMCP" / "__init__.py"
            previous.parent.mkdir(parents=True)
            previous.write_text("working")
            with self.assertRaisesRegex(OSError, "disk full"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(previous.read_text(), "working")
            self.assertEqual(list(target.iterdir()), [previous.parent])

    def test_probe_uses_windows_documents_library(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, LIVEMCP_USER_LIBRARY=""),
            mock.patch("platform.system", return_value="Windows"),
            mock.patch.object(Path, "home", return_value=Path(directory)),
            mock.patch.object(ctypes, "windll", create=True) as windows,
        ):
            home = Path(directory)

            def resolve_documents(_owner, folder, _token, _flags, buffer):
                self.assertEqual(folder, 5)
                buffer.value = str(documents)
                return 0

            windows.shell32.SHGetFolderPathW.side_effect = resolve_documents
            for documents in (home / "Documents", home / "Cloud/Documents"):
                library = documents / "Ableton/User Library"
                library.mkdir(parents=True)
                device = Path(installer.install_max_bridge()["device_path"])
                self.assertTrue(device.is_file())
                self.assertTrue(device.is_relative_to(library))

    def test_wsl_discovers_one_windows_library_or_requires_override(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, LIVEMCP_USER_LIBRARY=""),
            mock.patch("platform.system", return_value="Linux"),
            mock.patch.object(max_bridge_device, "_is_wsl", return_value=True),
            mock.patch.object(max_bridge_device, "_WSL_DRIVES", (Path(directory) / "mnt/c",)),
        ):
            users = Path(directory) / "mnt/c/Users"
            with self.assertRaisesRegex(RuntimeError, "LIVEMCP_USER_LIBRARY"):
                max_bridge_device.get_user_library_root()
            library = users / "Sample/Documents/Ableton/User Library"
            library.mkdir(parents=True)
            device = Path(installer.install_max_bridge()["device_path"])
            self.assertTrue(device.is_file())
            self.assertTrue(device.is_relative_to(library))
            (users / "Other/Documents/Ableton/User Library").mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, "LIVEMCP_USER_LIBRARY"):
                max_bridge_device.get_user_library_root()
            with mock.patch.dict(os.environ, LIVEMCP_USER_LIBRARY=str(library)):
                self.assertEqual(max_bridge_device.get_user_library_root(), library)

    def test_wsl_requires_override_across_music_and_profile_libraries(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, LIVEMCP_USER_LIBRARY=""),
            mock.patch("platform.system", return_value="Linux"),
            mock.patch.object(max_bridge_device, "_is_wsl", return_value=True),
        ):
            d, c, e = (Path(directory) / drive for drive in ("d", "c", "e"))
            old = d / "Music/Ableton/User Library"
            active = c / "Users/Sample/Documents/Ableton/User Library"
            redirected = e / "Users/Sample/OneDrive/Documents/Ableton/User Library"
            with mock.patch.object(max_bridge_device, "_WSL_DRIVES", (d, c, e)):
                redirected.mkdir(parents=True)
                self.assertEqual(max_bridge_device.get_user_library_root(), redirected)
                active.mkdir(parents=True)
                old.mkdir(parents=True)
                with self.assertRaisesRegex(RuntimeError, "LIVEMCP_USER_LIBRARY"):
                    installer.install_max_bridge()
                self.assertFalse((old / "Presets").exists())
                with mock.patch.dict(os.environ, LIVEMCP_USER_LIBRARY=str(active)):
                    self.assertEqual(max_bridge_device.get_user_library_root(), active)

    @mock.patch("livemcp.installer.platform.system", return_value="Darwin")
    def test_find_all_ableton_discovers_and_sorts_available_apps(self, _platform_system):
        with tempfile.TemporaryDirectory() as temp_dir:
            applications_dir = Path(temp_dir)
            suite = applications_dir / "Ableton Live 12 Suite.app" / "Contents" / "App-Resources"
            intro = applications_dir / "Ableton Live 12 Intro.app" / "Contents" / "App-Resources"
            lite = applications_dir / "Ableton Live 11 Lite.app" / "Contents" / "App-Resources"
            for path in (suite, intro, lite):
                (path / "MIDI Remote Scripts").mkdir(parents=True)

            real_glob = Path.glob

            def fake_glob(path_obj, pattern):
                if path_obj == Path("/Applications") and pattern == "Ableton Live*.app":
                    return real_glob(applications_dir, pattern)
                return real_glob(path_obj, pattern)

            with mock.patch("livemcp.installer.Path.glob", autospec=True, side_effect=fake_glob):
                results = installer._find_all_ableton()

        self.assertEqual(
            [path.parents[2].stem for path in results],
            ["Ableton Live 12 Suite", "Ableton Live 12 Intro", "Ableton Live 11 Lite"],
        )

    @mock.patch("livemcp.installer._remove_old")
    @mock.patch("livemcp.installer._copy_remote_script")
    @mock.patch("livemcp.installer.os.symlink")
    @mock.patch("livemcp.installer._find_ableton")
    @mock.patch("livemcp.installer._get_remote_script_source")
    def test_install_copies_on_macos_by_default(
        self,
        get_remote_script_source,
        find_ableton,
        symlink,
        copy_remote_script,
        _remove_old,
    ):
        get_remote_script_source.return_value = Path("/tmp/LiveMCP")
        find_ableton.return_value = Path("/tmp/MIDI Remote Scripts"), "macos"

        with mock.patch.dict(os.environ, {}, clear=False):
            installer.install()

        copy_remote_script.assert_called_once_with(
            Path("/tmp/LiveMCP"),
            Path("/tmp/MIDI Remote Scripts/LiveMCP"),
        )
        symlink.assert_not_called()

    @mock.patch("livemcp.installer._remove_old")
    @mock.patch("livemcp.installer.shutil.copytree")
    @mock.patch("livemcp.installer.os.symlink")
    @mock.patch("livemcp.installer._find_ableton")
    @mock.patch("livemcp.installer._get_remote_script_source")
    def test_install_uses_symlink_when_requested_on_macos(
        self,
        get_remote_script_source,
        find_ableton,
        symlink,
        copytree,
        _remove_old,
    ):
        get_remote_script_source.return_value = Path("/tmp/LiveMCP")
        find_ableton.return_value = Path("/tmp/MIDI Remote Scripts"), "macos"

        installer.install(use_symlink=True)

        symlink.assert_called_once_with(Path("/tmp/LiveMCP"), Path("/tmp/MIDI Remote Scripts/LiveMCP"))
        copytree.assert_not_called()

    @mock.patch("livemcp.installer._remove_old")
    @mock.patch("livemcp.installer._find_ableton")
    @mock.patch("livemcp.installer._get_remote_script_source")
    def test_install_rejects_symlink_request_before_removing_existing_install(
        self,
        get_remote_script_source,
        find_ableton,
        remove_old,
    ):
        get_remote_script_source.return_value = Path("/tmp/LiveMCP")
        find_ableton.return_value = Path("/tmp/MIDI Remote Scripts"), "windows"

        with self.assertRaises(SystemExit):
            installer.install(use_symlink=True)

        remove_old.assert_not_called()

    @mock.patch("livemcp.installer._find_ableton")
    @mock.patch("livemcp.installer._get_remote_script_source")
    def test_get_install_status_reports_out_of_sync_copy(self, get_remote_script_source, find_ableton):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            source = temp_path / "source"
            target = temp_path / "target"
            dest = target / "LiveMCP"
            source.mkdir(parents=True)
            dest.mkdir(parents=True)
            (source / "__init__.py").write_text("a = 1\n", encoding="utf-8")
            (dest / "__init__.py").write_text("a = 2\n", encoding="utf-8")
            get_remote_script_source.return_value = source
            find_ableton.return_value = target, "macos"

            status = installer.get_install_status()

        self.assertTrue(status["installed"])
        self.assertEqual(status["install_mode"], "copy")
        self.assertFalse(status["in_sync"])
        self.assertTrue(status["needs_install"])

    @mock.patch("livemcp.installer._remove_old")
    @mock.patch("livemcp.installer._find_ableton")
    @mock.patch("livemcp.installer._get_remote_script_source")
    def test_install_copy_ignores_pycache(self, get_remote_script_source, find_ableton, _remove_old):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            source = temp_path / "source"
            target = temp_path / "target"
            source.mkdir(parents=True)
            (source / "__init__.py").write_text("a = 1\n", encoding="utf-8")
            (source / "__pycache__").mkdir()
            (source / "__pycache__" / "module.cpython-311.pyc").write_bytes(b"compiled")
            get_remote_script_source.return_value = source
            find_ableton.return_value = target, "macos"

            installer.install(use_symlink=False)

            self.assertTrue((target / "LiveMCP" / "__init__.py").exists())
            self.assertFalse((target / "LiveMCP" / "__pycache__").exists())

    def test_update_keeps_working_install_on_copy_verification_or_swap_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            source = target / "source"
            dest = target / "LiveMCP"
            for path, data in ((source, "new"), (dest, "working")):
                path.mkdir()
                (path / "__init__.py").write_text(data)
            rename = Path.rename

            def fail_publish(path, new_path):
                if new_path == dest and path.parent.name.startswith(".livemcp-new-"):
                    raise OSError("swap failed")
                return rename(path, new_path)

            with (mock.patch.object(installer, "_find_ableton", return_value=(target, "macos")),
                  mock.patch.object(installer, "_get_remote_script_source", return_value=source)):
                for fault, error in (
                    (mock.patch.object(installer, "_copy_remote_script", side_effect=OSError), OSError),
                    (mock.patch.object(installer, "_copy_remote_script"), RuntimeError),
                    (mock.patch.object(Path, "rename", fail_publish), OSError),
                ):
                    with fault, self.assertRaises(error):
                        installer.install(use_symlink=False)
                    self.assertEqual((dest / "__init__.py").read_text(), "working")
                    self.assertEqual(set(target.iterdir()), {source, dest})
                installer.install(use_symlink=False)
                self.assertEqual((dest / "__init__.py").read_text(), "new")

    def test_install_max_bridge_writes_probe_device_and_assets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            result = installer.install_max_bridge(root=root)

            self.assertTrue(Path(result["device_path"]).exists())
            self.assertTrue(result["device_path"].endswith(".amxd"))
            self.assertEqual(Path(result["device_path"]).parts[-3:-1], ("Max Audio Effect", "_Debug"))
            for asset_path in result["asset_paths"]:
                self.assertTrue(Path(asset_path).exists())
                self.assertEqual(Path(asset_path).parts[-3:-1], ("Max Audio Effect", "_Debug"))

    def test_probe_reinstall_keeps_edits_and_explicit_replacement_backs_them_up(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            device = Path(installer.install_max_bridge(root)["device_path"])
            device.write_bytes(b"saved changes")
            installer.install_max_bridge(root)
            self.assertEqual(device.read_bytes(), b"saved changes")
            result = installer.install_max_bridge(root, replace_device=True)
            self.assertEqual(Path(result["backup_path"]).read_bytes(), b"saved changes")
            self.assertTrue(device.read_bytes().startswith(b"ampf"))

    def test_failed_probe_update_restores_all_installed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = installer.install_max_bridge(root)
            paths = [Path(name) for name in [result["device_path"], *result["asset_paths"]]]
            for path in paths:
                path.write_bytes(b"old")
            rename = Path.rename

            def fail_second_asset(path, dest):
                if dest == paths[2] and path.parent.name.startswith(".livemcp-new-"):
                    raise OSError("disk full")
                return rename(path, dest)

            with mock.patch.object(Path, "rename", fail_second_asset):
                with self.assertRaisesRegex(OSError, "disk full"):
                    installer.install_max_bridge(root, replace_device=True)
            self.assertEqual(set(paths[0].parent.iterdir()), set(paths))
            for path in paths:
                self.assertEqual(path.read_bytes(), b"old")

    def test_get_max_bridge_status_reports_probe_install(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            before = installer.get_max_bridge_status(root=root)
            self.assertFalse(before["probe_device_installed"])

            installer.install_max_bridge(root=root)
            after = installer.get_max_bridge_status(root=root)

            self.assertTrue(after["probe_device_installed"])
            self.assertTrue(after["probe_assets_installed"])


if __name__ == "__main__":
    unittest.main()
