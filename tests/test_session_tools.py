import json
import sys
import unittest
from enum import IntEnum
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from livemcp import server
from livemcp.tools import mixer, session
from remote_script.LiveMCP.handlers import arrangement
from remote_script.LiveMCP.handlers import mixer as mixer_handlers
from remote_script.LiveMCP.handlers import session as session_handlers


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.mixer = SimpleNamespace(crossfade_assign=1)
        self.song = SimpleNamespace(tracks=[SimpleNamespace(mixer_device=self.mixer)],
                                    back_to_arranger=True, clip_trigger_quantization=4)
        self.surface = SimpleNamespace(song=lambda: self.song)

    def test_create_locator_preserves_named_cue(self):
        song = self.song
        song.current_song_time = 8
        song.cue_points = []
        song.is_cue_point_selected = lambda: any(
            cue.time == song.current_song_time for cue in song.cue_points)

        def toggle():
            if song.is_cue_point_selected():
                song.cue_points.pop()
            else:
                song.cue_points.append(SimpleNamespace(time=song.current_song_time, name=""))

        song.set_or_delete_cue = mock.Mock(side_effect=toggle)
        self.assertTrue(session_handlers.create_locator(self.surface, {})["created"])
        original = song.cue_points[0]
        original.name = "Chorus"
        for _ in range(2):
            result = session_handlers.create_locator(self.surface, {})
            self.assertEqual(result, {"created": False, "playhead_time": 8})
            self.assertEqual(len(song.cue_points), 1)
            self.assertIs(song.cue_points[0], original)
            self.assertEqual((original.name, original.time), ("Chorus", 8))
        song.set_or_delete_cue.assert_called_once_with()

    def test_song_time_is_answered_after_live_moved_the_playhead(self):
        song = self.song
        song.current_song_time = 0
        verify = session_handlers.set_song_time(self.surface, {"time": 12.5})
        self.assertTrue(callable(verify))
        song.current_song_time = 12
        self.assertEqual(verify(), {"current_song_time": 12})

    def test_song_time_and_locator_deletion_wait_for_a_busy_live(self):
        cues = [SimpleNamespace(time=8)]
        for name, params in (("set_song_time", {"time": 8}), ("delete_locator", {"index": 0})):
            for late in (3, 100):
                song = mock.Mock(is_playing=False, cue_points=list(cues))
                song.set_or_delete_cue = song.cue_points.pop
                reads = iter(range(1000))
                type(song).current_song_time = mock.PropertyMock(
                    side_effect=lambda *value, reads=reads, late=late: None if value else (8 if next(reads) > late else 0))
                self.song = song
                result = getattr(session_handlers, name)(self.surface, params)
                while callable(result):
                    result = result()
                moved = late == 3
                if name == "delete_locator":
                    self.assertEqual((result["deleted"], len(song.cue_points)), (moved, 0 if moved else 1))
                else:
                    self.assertEqual(result, {"current_song_time": 8 if moved else 0})

    def test_create_locator_reports_grid_position_between_existing_cues(self):
        song = self.song
        song.current_song_time = 12.7
        song.cue_points = [SimpleNamespace(time=8), SimpleNamespace(time=16)]
        song.is_cue_point_selected = lambda: False
        song.set_or_delete_cue = lambda: song.cue_points.insert(1, SimpleNamespace(time=12))
        result = session_handlers.create_locator(self.surface, {})
        self.assertTrue(result["created"])
        self.assertEqual(result["playhead_time"], 12.7)
        self.assertEqual(result["locator_time"], 12)
        self.assertIn("grid", session.create_locator.__doc__)

    def test_back_to_arrangement_clears_session_override(self):
        verify = arrangement.trigger_back_to_arrangement(self.surface, {})
        self.assertFalse(self.song.back_to_arranger)
        self.assertTrue(verify()["triggered"])

    def test_back_to_arrangement_reads_only_after_live_applies_the_write(self):
        self.song = mock.Mock()
        override = mock.PropertyMock(return_value=True)
        type(self.song).back_to_arranger = override
        verify = arrangement.trigger_back_to_arrangement(self.surface, {})
        override.assert_called_once_with(False)
        override.return_value = False
        self.assertTrue(verify()["triggered"])
        self.assertEqual(override.call_args_list, [mock.call(False), mock.call()])

    def test_back_to_arrangement_waits_for_a_busy_live(self):
        self.song = mock.Mock()
        type(self.song).back_to_arranger = mock.PropertyMock(side_effect=[None, True, True, False])
        result = arrangement.trigger_back_to_arrangement(self.surface, {})
        steps = 0
        while callable(result):
            result = result()
            steps += 1
        self.assertEqual((result, steps), ({"triggered": True}, 3))

    @mock.patch.object(mixer, "get_connection")
    def test_crossfade_routes_match_live(self, connection):
        class Crossfade(IntEnum):
            A = 0
            NONE = 1
            B = 2

        send = connection.return_value.send_command
        send.side_effect = lambda command, params: mixer_handlers.set_crossfade_assign(
            self.surface, params)
        for side in Crossfade:
            name = side.name.title()
            self.assertIn(f"{side.value}={name}", mixer.set_crossfade_assign.__doc__)
            for choice in (side.value, name):
                with self.subTest(choice=choice):
                    self.mixer.crossfade_assign = -1
                    result = json.loads(mixer.set_crossfade_assign(0, choice))
                    send.assert_called_with("set_crossfade_assign",
                                            {"track_index": 0, "assignment": side.value})
                    self.assertEqual(self.mixer.crossfade_assign, side)
                    self.assertEqual(result["crossfade_assign"], side)
        for invalid in (-1, 3, 1.5, "C"):
            with self.assertRaisesRegex(ValueError, "0=A, 1=None, 2=B"):
                mixer_handlers.set_crossfade_assign(
                    self.surface, {"track_index": 0, "assignment": invalid})
            self.assertEqual(self.mixer.crossfade_assign, Crossfade.B)

    def test_launch_subdivisions_match_song_quantization(self):
        # Live.Song.Quantization uses these spellings, unlike Clip.LaunchQuantization.
        class Quantization(IntEnum):
            q_no_q = 0
            q_8_bars = 1
            q_4_bars = 2
            q_2_bars = 3
            q_bar = 4
            q_half = 5
            q_half_triplet = 6
            q_quarter = 7
            q_quarter_triplet = 8
            q_eight = 9
            q_eight_triplet = 10
            q_sixtenth = 11
            q_sixtenth_triplet = 12
            q_thirtytwoth = 13

        labels = ("None", "8 Bars", "4 Bars", "2 Bars", "1 Bar", "1/2", "1/2T",
                  "1/4", "1/4T", "1/8", "1/8T", "1/16", "1/16T", "1/32")
        for member in Quantization:
            with self.subTest(member=member.name):
                label = labels[member]
                self.assertRegex(session.set_clip_trigger_quantization.__doc__,
                                 rf"\b{member.value}={label}\b")
                result = session_handlers.set_clip_trigger_quantization(
                    self.surface, {"value": member.value})
                self.assertEqual(self.song.clip_trigger_quantization, member)
                self.assertEqual(result["clip_trigger_quantization"], member)
                self.assertEqual(result["subdivision"], label)
        for invalid in (-1, 14, 1.5, True):
            with self.assertRaises(ValueError):
                session_handlers.set_clip_trigger_quantization(self.surface, {"value": invalid})
            self.assertEqual(self.song.clip_trigger_quantization, Quantization.q_thirtytwoth)

    def test_ignored_playback_writes_report_observed_state(self):
        self.song = mock.Mock(tracks=[SimpleNamespace(mixer_device=mock.Mock())])
        type(self.song).back_to_arranger = mock.PropertyMock(return_value=True)
        type(self.song).clip_trigger_quantization = mock.PropertyMock(return_value=9)
        type(self.song.tracks[0].mixer_device).crossfade_assign = mock.PropertyMock(return_value=2)
        result = arrangement.trigger_back_to_arrangement(self.surface, {})
        while callable(result):
            result = result()
        self.assertFalse(result["triggered"])
        result = session_handlers.set_clip_trigger_quantization(self.surface, {"value": 1})
        self.assertEqual(result["clip_trigger_quantization"], 9)
        self.assertEqual(result["subdivision"], "1/8")
        result = mixer_handlers.set_crossfade_assign(
            self.surface, {"track_index": 0, "assignment": 0})
        self.assertEqual(result["crossfade_assign"], 2)


class SessionToolTests(unittest.TestCase):
    @mock.patch("livemcp.tools.session.get_connection")
    def test_get_session_info_returns_structured_data(self, get_connection):
        get_connection.return_value.send_command.return_value = {
            "tempo": 120.0,
            "is_playing": True,
            "track_count": 8,
        }

        result = session.get_session_info()

        self.assertIsInstance(result, dict)
        self.assertEqual(result["tempo"], 120.0)
        self.assertTrue(result["is_playing"])

    @mock.patch("livemcp.tools.session.get_connection")
    @mock.patch("livemcp.tools.session.probe_command")
    @mock.patch("livemcp.tools.session.get_install_status")
    def test_get_livemcp_status_combines_local_and_remote_state(
        self,
        get_install_status,
        probe_command,
        get_connection,
    ):
        get_install_status.return_value = {
            "installed": True,
            "needs_install": False,
            "install_mode": "copy",
        }
        probe_command.return_value = {
            "protocol_version": 4,
            "supports_request_ids": True,
            "transport": "tcp-json-lines",
            "namespaces": ["live", "docs", "max"],
            "max_bridge": {"reachable": True, "capabilities": {"patcher_read": True}},
        }
        get_connection.return_value.get_server_info.return_value = {
            "protocol_version": 4,
            "supports_request_ids": True,
            "transport": "tcp-json-lines",
            "namespaces": ["live", "docs", "max"],
            "max_bridge": {"reachable": True, "capabilities": {"patcher_read": True}},
            "legacy_compatibility_mode": False,
        }

        result = session.get_livemcp_status()

        self.assertTrue(result["remote_reachable"])
        self.assertEqual(result["remote_info"]["protocol_version"], 4)
        self.assertEqual(result["client_protocol_version"], 4)
        self.assertEqual(result["max_bridge"]["reachable"], True)
        self.assertEqual(result["warnings"], [])

    @mock.patch("livemcp.tools.session.get_connection")
    @mock.patch("livemcp.tools.session.probe_command")
    @mock.patch("livemcp.tools.session.get_install_status")
    def test_get_livemcp_status_treats_legacy_remote_as_reachable(
        self,
        get_install_status,
        probe_command,
        get_connection,
    ):
        get_install_status.return_value = {
            "installed": True,
            "needs_install": False,
            "install_mode": "copy",
        }
        probe_command.side_effect = RuntimeError("Unknown command: get_livemcp_info")
        get_connection.return_value.get_server_info.return_value = None

        result = session.get_livemcp_status()

        self.assertTrue(result["remote_reachable"])
        self.assertEqual(result["remote_info"]["protocol_version"], 1)
        self.assertIsNone(result["remote_error"])
        self.assertIn(
            "Ableton is running an older LiveMCP transport protocol; reinstall and restart Ableton.",
            result["warnings"],
        )
        self.assertNotIn("LiveMCP socket is not currently reachable.", result["warnings"])

    @mock.patch("livemcp.tools.session.get_connection")
    @mock.patch("livemcp.tools.session.probe_command")
    @mock.patch("livemcp.tools.session.get_install_status")
    def test_get_livemcp_status_warns_when_max_bridge_unreachable(
        self,
        get_install_status,
        probe_command,
        get_connection,
    ):
        get_install_status.return_value = {
            "installed": True,
            "needs_install": False,
            "install_mode": "copy",
        }
        probe_command.return_value = {
            "protocol_version": 3,
            "supports_request_ids": True,
            "transport": "tcp-json-lines",
            "namespaces": ["live", "docs", "max"],
            "max_bridge": {
                "reachable": False,
                "capabilities": {"patcher_read": False},
            },
        }
        get_connection.return_value.get_server_info.return_value = {
            "protocol_version": 3,
            "supports_request_ids": True,
            "transport": "tcp-json-lines",
            "namespaces": ["live", "docs", "max"],
            "max_bridge": {
                "reachable": False,
                "capabilities": {"patcher_read": False},
            },
            "legacy_compatibility_mode": False,
        }

        result = session.get_livemcp_status()

        self.assertEqual(result["max_bridge"]["reachable"], False)
        self.assertIn(
            "Max bridge is not currently reachable; Max for Live patcher tools will fail until a local bridge session is available.",
            result["warnings"],
        )

    @mock.patch("livemcp.tools.session.get_selected_device")
    @mock.patch("livemcp.tools.session.get_selected_track")
    @mock.patch("livemcp.tools.session.get_livemcp_status")
    def test_get_validation_readiness_summarizes_selection_and_bridge_state(
        self,
        get_livemcp_status,
        get_selected_track,
        get_selected_device,
    ):
        get_livemcp_status.return_value = {
            "remote_reachable": True,
            "remote_error": None,
            "max_bridge": {"reachable": False},
            "warnings": [
                "Max bridge is not currently reachable; Max for Live patcher tools will fail until a local bridge session is available."
            ],
        }
        get_selected_track.return_value = {
            "index": 2,
            "name": "3-Audio",
            "type": "audio",
        }
        get_selected_device.return_value = {
            "selected_device": {
                "track_index": 2,
                "device_index": 2,
                "device_name": "Linear Phase EQ",
            }
        }

        result = session.get_validation_readiness()

        self.assertTrue(result["remote_reachable"])
        self.assertEqual(result["selected_track"]["name"], "3-Audio")
        self.assertEqual(result["selected_device"]["device_name"], "Linear Phase EQ")
        self.assertTrue(result["ready_for_live_validation"])
        self.assertFalse(result["ready_for_max_inspection"])
        self.assertIn("Ready for Live-side validation of Linear Phase EQ.", result["suggested_next_steps"])
        self.assertIn(
            "Max bridge is not attached; load or focus a bridge-enabled device session before using Max patcher inspection tools.",
            result["suggested_next_steps"],
        )

    @mock.patch("livemcp.tools.session.get_livemcp_status", return_value={"remote_reachable": True})
    @mock.patch("livemcp.tools.session.get_selected_track", return_value={"index": 0, "name": "A"})
    @mock.patch("livemcp.tools.session.get_selected_device")
    def test_confirmation_cannot_mix_two_selections(self, get_device, _track, _status):
        get_device.return_value = {"selected_device": {
            "track_scope": "track", "track_index": 1, "track_name": "B",
            "device_index": 0, "device_name": "Filter",
        }}
        result = session.confirm_validation_target(track_name="A", device_name="Filter")
        self.assertFalse(result["matches"])
        self.assertEqual(result["selected_track"], {"index": 1, "name": "B"})
        self.assertTrue(session.confirm_validation_target(track_index=1, device_name="Filter")["matches"])

    @mock.patch("livemcp.tools.session.get_livemcp_status", return_value={
        "remote_reachable": True, "max_bridge": {"reachable": True}})
    @mock.patch("livemcp.tools.session.get_selected_track", return_value={"index": 0, "name": "A"})
    @mock.patch("livemcp.tools.session.get_selected_device")
    @mock.patch("livemcp.tools.session.get_selected_max_device")
    def test_max_readiness_requires_matching_readable_session(self, max_device, device, _track, _status):
        selection = {"track_scope": "track", "track_index": 0, "device_index": 0,
                     "track_name": "A", "device_name": "Probe", "class_name": "MaxDevice"}
        device.return_value = {"selected_device": selection}
        valid = {"selected_device": selection, "supported": True, "bridge_attached": True,
                 "bridge_session_id": "session", "bridge_capabilities": {"patcher_read": True}}
        for change in ({"supported": False}, {"bridge_attached": False}, {"bridge_session_id": None},
                       {"bridge_capabilities": {"patcher_read": False}},
                       {"selected_device": {**selection, "track_index": 1}}):
            with self.subTest(change=change):
                max_device.return_value = {**valid, **change}
                result = session.get_validation_readiness()
                self.assertTrue(result["ready_for_live_validation"])
                self.assertFalse(result["ready_for_max_inspection"])
        max_device.return_value = valid
        self.assertTrue(session.get_validation_readiness()["ready_for_max_inspection"])

    @mock.patch("livemcp.tools.session.get_validation_readiness")
    def test_confirm_validation_target_reports_success(self, get_validation_readiness):
        get_validation_readiness.return_value = {
            "remote_reachable": True,
            "selected_track": {"index": 3, "name": "PEQ V2"},
            "selected_device": {
                "track_index": 3,
                "device_index": 1,
                "device_name": "Parametric EQ V2",
            },
            "warnings": [],
            "suggested_next_steps": ["Ready for Live-side validation of Parametric EQ V2."],
        }

        result = session.confirm_validation_target(
            track_name="PEQ V2",
            device_name="Parametric EQ V2",
        )

        self.assertTrue(result["matches"])
        self.assertTrue(result["track_matches"])
        self.assertTrue(result["device_matches"])
        self.assertIn("matches the expected validation target", result["message"])

    @mock.patch("livemcp.tools.session.get_validation_readiness")
    def test_confirm_validation_target_reports_mismatch(self, get_validation_readiness):
        get_validation_readiness.return_value = {
            "remote_reachable": True,
            "selected_track": {"index": 5, "name": "LPEQ V2"},
            "selected_device": {
                "track_index": 5,
                "device_index": 1,
                "device_name": "Linear Phase EQ V2",
            },
            "warnings": [],
            "suggested_next_steps": [],
        }

        result = session.confirm_validation_target(
            track_name="PEQ V2",
            device_name="Parametric EQ V2",
        )

        self.assertFalse(result["matches"])
        self.assertFalse(result["track_matches"])
        self.assertFalse(result["device_matches"])
        self.assertIn("Select the intended comparison track/device", result["suggested_next_steps"][0])
        self.assertIn("Expected track 'PEQ V2', device 'Parametric EQ V2'", result["message"])

    def test_confirm_validation_target_requires_expected_selector(self):
        with self.assertRaises(ValueError):
            session.confirm_validation_target()

    def test_controller_tools_publish_output_schema(self):
        structured_tools = [
            "get_session_info",
            "get_livemcp_status",
            "get_validation_readiness",
            "confirm_validation_target",
            "get_view_state",
            "get_selected_track",
            "get_selected_scene",
            "get_selected_device",
        ]

        for tool_name in structured_tools:
            with self.subTest(tool_name=tool_name):
                tool = server.mcp._tool_manager.get_tool(tool_name)
                self.assertIsNotNone(tool.output_schema)


if __name__ == "__main__":
    unittest.main()
