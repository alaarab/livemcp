import unittest
from pathlib import Path
import sys
import tempfile
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from livemcp import ableton


class ReadySocketTests(unittest.TestCase):
    def test_restart_rejects_another_live_instance_on_the_bridge_port(self):
        app = "Ableton Live 12 Suite"
        info = {"protocol_version": 3, "transport": "tcp-json-lines"}
        with (
            mock.patch.object(ableton, "find_ableton_app", return_value=app),
            mock.patch.object(ableton, "is_process_running", return_value=False),
            mock.patch.object(ableton, "_sync_install_if_needed"),
            mock.patch.object(ableton, "clear_remote_script_pycache"),
            mock.patch.object(ableton, "launch_ableton"),
            mock.patch.object(ableton, "_click_dialog_button", return_value=(False, "")),
            mock.patch.object(ableton, "_send_quick_command", return_value=info),
            mock.patch.object(ableton, "_live_pid", return_value=12),
            mock.patch.object(ableton.subprocess, "run") as listener,
        ):
            listener.return_value.stdout = "p11\n"
            with self.assertRaisesRegex(RuntimeError, "9877"):
                ableton.restart_ableton()
            listener.return_value.stdout = "p12\n"
            self.assertEqual(ableton.restart_ableton(), app)

    @mock.patch("livemcp.ableton.socket.socket")
    def test_tcp_listener_must_speak_livemcp(self, socket):
        sock = socket.return_value.__enter__.return_value
        sock.recv.side_effect = [
            b'{"status":"success","result":{"ok":true}}\n',
            b'{"id":1,"status":"success","result":{"protocol_version":3,'
            b'"transport":"tcp-json-lines"}}\n',
        ]
        self.assertTrue(ableton.wait_for_livemcp_socket(port=9876, timeout=1, poll_interval=0))
        self.assertEqual(sock.connect.call_count, 2)
        sock.connect.assert_called_with(("127.0.0.1", 9876))
        self.assertIn(b"get_livemcp_info", sock.sendall.call_args.args[0])


class ProcessSelectionTests(unittest.TestCase):
    @mock.patch("livemcp.ableton.subprocess.run")
    def test_selects_only_exact_live_executable(self, run):
        run.return_value.stdout = (
            "  8 /Applications/Ableton Live 11 Suite.app/Contents/MacOS/Live\n"
            " 12 /Applications/Ableton Live 12 Suite.app/Contents/MacOS/Live\n"
            " 31 /tmp/Live\n"
        )
        self.assertEqual(ableton._live_pid("Ableton Live 12 Suite"), 12)
        self.assertIsNone(ableton._live_pid("Ableton Live 12 Lite"))


class QuitAbletonTests(unittest.TestCase):
    def setUp(self):
        pid = mock.patch("livemcp.ableton._live_pid", return_value=123)
        self.addCleanup(pid.stop)
        self.pid = pid.start()

    def test_default_quit_leaves_save_prompt_for_user(self):
        with (
            mock.patch.object(ableton, "_launch_osascript"),
            mock.patch.object(ableton, "_send_quick_command") as socket,
            mock.patch.object(ableton, "_click_dialog_button") as click,
            mock.patch.object(ableton, "force_kill") as kill,
            mock.patch.object(ableton.time, "sleep"),
            mock.patch.object(ableton, "is_process_running", side_effect=[True, False]),
        ):
            ableton.quit_ableton(app_name="Ableton Live 12 Suite")
        socket.assert_not_called()
        click.assert_not_called()
        kill.assert_not_called()

    def test_restart_preserves_recovery_and_requests_normal_quit(self):
        with (
            mock.patch.object(ableton, "find_ableton_app", return_value="Ableton Live 12 Suite"),
            mock.patch.object(ableton, "quit_ableton") as quit_live,
            mock.patch.object(ableton, "_sync_install_if_needed"),
            mock.patch.object(ableton, "clear_remote_script_pycache"),
            mock.patch.object(ableton, "clear_recovery_state") as clear,
            mock.patch.object(ableton, "launch_ableton"),
            mock.patch.object(ableton, "wait_for_livemcp_socket", return_value=True),
        ):
            ableton.restart_ableton()
        quit_live.assert_called_once_with(force=False, app_name="Ableton Live 12 Suite")
        clear.assert_not_called()

    def test_force_only_kills_original_pid(self):
        with (
            mock.patch.object(ableton, "_launch_osascript"),
            mock.patch.object(ableton.time, "sleep"),
            mock.patch.object(ableton.time, "time", side_effect=[0, 6]),
            mock.patch.object(ableton.os, "kill") as kill,
        ):
            self.pid.side_effect = [123, 123, None]
            ableton.quit_ableton(force=True, app_name="Ableton Live 12 Suite")
        kill.assert_called_once_with(123, ableton.signal.SIGKILL)

    @mock.patch("livemcp.ableton.time.sleep", return_value=None)
    @mock.patch("livemcp.ableton.wait_for_dialog", return_value=None)
    @mock.patch("livemcp.ableton._dismiss_quit_dialog_via_livemcp", return_value=False)
    @mock.patch("livemcp.ableton.is_process_running", side_effect=[True, False])
    @mock.patch("livemcp.ableton._launch_osascript")
    @mock.patch("livemcp.ableton.find_ableton_app", return_value="Ableton Live 12 Suite")
    def test_quit_ableton_launches_quit_script_asynchronously(
        self,
        _find_ableton_app,
        launch_osascript,
        _is_process_running,
        dismiss_quit_dialog,
        wait_for_dialog,
        _sleep,
    ):
        ableton.quit_ableton(force=True)

        launch_osascript.assert_called_once_with('tell application "Ableton Live 12 Suite" to quit')
        dismiss_quit_dialog.assert_called()
        wait_for_dialog.assert_called()

    def test_find_remote_script_dir_prefers_packaged_layout(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            package_dir = temp_path / "package"
            repo_root = temp_path / "repo"
            packaged_remote_script = package_dir / "remote_script"
            repo_remote_script = repo_root / "remote_script"
            packaged_remote_script.mkdir(parents=True)
            repo_remote_script.mkdir(parents=True)

            found = ableton._find_remote_script_dir(repo_root=repo_root, package_dir=package_dir)

        self.assertEqual(found, packaged_remote_script)

    def test_missing_version_never_uses_another_versions_recovery_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            other = root / "Live 11.3.25"
            other.mkdir()
            self.assertIsNone(ableton.find_ableton_preferences_dir("Ableton Live 12 Suite", root))
            self.assertEqual(ableton.find_ableton_preferences_dir(prefs_root=root), other)

    def test_find_ableton_preferences_dir_prefers_matching_app_version(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs_root = Path(temp_dir)
            latest_other = prefs_root / "Live 12.3.1"
            matching = prefs_root / "Live 11.3.25"
            older_matching = prefs_root / "Live 11.2.10"
            for path in (latest_other, matching, older_matching):
                path.mkdir(parents=True)

            found = ableton.find_ableton_preferences_dir(
                app_name="Ableton Live 11 Suite",
                prefs_root=prefs_root,
            )

        self.assertEqual(found, matching)

    @mock.patch(
        "livemcp.installer.get_install_status",
        return_value={
            "ableton_found": True,
            "source_found": True,
            "installed": False,
            "in_sync": False,
            "needs_install": True,
        },
    )
    @mock.patch("builtins.print")
    def test_warn_if_install_outdated_prints_when_missing(self, print_mock, _get_install_status):
        with mock.patch("livemcp.installer.install") as install:
            ableton._sync_install_if_needed()

        install.assert_called_once_with(use_symlink=False)
        print_mock.assert_called_once()

    @mock.patch("livemcp.ableton.time.sleep", return_value=None)
    @mock.patch("livemcp.ableton.time.time", side_effect=[0, 16])
    @mock.patch("livemcp.ableton.is_process_running", return_value=True)
    @mock.patch("livemcp.ableton._launch_osascript")
    @mock.patch("livemcp.ableton.find_ableton_app", return_value="Ableton Live 12 Suite")
    def test_quit_ableton_raises_when_not_forced_and_process_still_running(
        self,
        _find_ableton_app,
        _launch_osascript,
        _is_process_running,
        _time,
        _sleep,
    ):
        with self.assertRaises(RuntimeError) as context:
            ableton.quit_ableton(force=False)

        self.assertIn("did not exit", str(context.exception))


if __name__ == "__main__":
    unittest.main()
