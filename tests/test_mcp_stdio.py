"""Exercise the public MCP protocol through the actual stdio server process."""

import json
import socketserver
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import anyio
from mcp import Client, MCPError, StdioServerParameters

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from remote_script.LiveMCP.server import LiveMCPServer


@dataclass(slots=True, kw_only=True)
class Note:
    pitch: int
    start_time: float
    duration: float
    velocity: float = 90
    mute: bool = False
    probability: float = 1
    velocity_deviation: float = 0
    release_velocity: float = 64


class StrictClip:
    __slots__ = ("notes",)
    length = 4

    def __init__(self):
        self.notes = (Note(pitch=48, start_time=6, duration=1),)

    def get_all_notes_extended(self):
        return self.notes

    def remove_notes_extended(self, from_pitch, pitch_span, from_time, time_span):
        self.notes = tuple(n for n in self.notes if not (
            from_pitch <= n.pitch < from_pitch + pitch_span
            and from_time <= n.start_time < from_time + time_span
        ))

    def add_new_notes(self, specs):
        self.notes += specs


class BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(20)
        slot = SimpleNamespace(has_clip=True, clip=StrictClip())
        song = SimpleNamespace(tracks=[SimpleNamespace(clip_slots=[slot])])
        view = SimpleNamespace(available_main_views=lambda: ["Session", "Arranger"])
        surface = SimpleNamespace(
            song=lambda: song,
            application=lambda: SimpleNamespace(view=view),
            schedule_message=lambda delay, callback: callback(),
            log_message=lambda message: None,
        )
        remote = LiveMCPServer(surface)
        for line in self.rfile:
            request = json.loads(line)
            command = request["type"]
            response = {"id": request["id"], "status": "success"}
            if command == "get_session_info":
                response["result"] = {"tempo": 123.0, "track_count": 4}
            elif command == "get_livemcp_info":
                response["result"] = {"protocol_version": 3, "supports_request_ids": True}
            elif command in {"get_available_main_views", "get_notes_extended", "replace_all_notes"}:
                try:
                    with mock.patch.dict(sys.modules, {"Live.Clip": SimpleNamespace(MidiNoteSpecification=Note)}):
                        response["result"] = remote._dispatch(request)
                except Exception as exc:
                    response.update(status="error", error=remote._error_payload(exc))
            elif command == "get_song_time":
                response["result"] = {
                    "current_song_time": 12.5,
                    "can_undo": True,
                    "can_redo": False,
                }
            elif command == "get_track_info":
                response.update(status="error", error="Track index out of range")
            else:
                response.update(status="error", error=f"Unexpected command: {command}")
            self.wfile.write(json.dumps(response).encode() + b"\n")
            self.wfile.flush()


class MCPStdioTests(unittest.TestCase):
    def test_stdio_discovery_concurrent_calls_resources_and_errors(self):
        # Independent TCP peer, rather than a mock of the SDK or tool conversion.
        # Concurrent MCP tool/resource requests must share the Ableton socket safely.
        with socketserver.TCPServer(("127.0.0.1", 0), BridgeHandler) as bridge:
            thread = threading.Thread(target=bridge.serve_forever, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory() as docs_dir:
                    for mode in ("legacy", "auto"):
                        with self.subTest(mode=mode):
                            anyio.run(self._exercise, bridge.server_address[1], docs_dir, mode)
            finally:
                bridge.shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())

    async def _exercise(self, port, docs_dir, mode):
        root = Path(__file__).resolve().parents[1]
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-c",
                (
                    "from livemcp import connection, server; "
                    f"connection.PORT = {port}; server.main([])"
                ),
            ],
            env={"PYTHONPATH": str(root / "src"), "LIVEMCP_DOCS_DIR": docs_dir},
        )
        with anyio.fail_after(20):
            async with Client(params, mode=mode, cache=None, read_timeout_seconds=10) as connected:
                self.assertEqual(connected.server_info.name, "LiveMCP")
                if mode == "auto":
                    self.assertIsNone(connected.session.initialize_result)
                else:
                    self.assertIsNotNone(connected.session.initialize_result)
                client = connected.session
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertEqual(len(tools), 221)
                self.assertIn("tempo", tools["set_tempo"].input_schema["properties"])
                self.assertIn("tempo", tools["get_session_info"].output_schema["properties"])
                schema = tools["get_available_main_views"].output_schema
                self.assertIn("available_main_views", schema["required"])
                views = await client.call_tool("get_available_main_views", {})
                self.assertFalse(views.is_error)
                self.assertEqual(views.structured_content, {"available_main_views": ["Session", "Arranger"]})
                clip = {"track_index": 0, "clip_index": 0}
                invalid_batch = [{"pitch": 60, "start_time": 0, "duration": 1},
                                 {"pitch": 64, "start_time": 1}]
                rejected = await client.call_tool("replace_all_notes", dict(clip, notes=invalid_batch))
                self.assertTrue(rejected.is_error)
                self.assertIn("duration", rejected.content[0].text)
                retained = await client.call_tool("get_notes_extended", clip)
                self.assertFalse(retained.is_error)
                notes = json.loads(retained.content[0].text)["notes"]
                self.assertEqual([(n["pitch"], n["start_time"]) for n in notes], [(48, 6)])
                templates = await client.list_resource_templates()
                self.assertIn(
                    "live://track/{track_index}",
                    {template.uri_template for template in templates.resource_templates},
                )
                resources = await client.list_resources()
                self.assertIn("live://session/current", {r.uri for r in resources.resources})

                async def call_session():
                    result = await client.call_tool("get_session_info", {})
                    self.assertFalse(result.is_error)
                    self.assertEqual(result.structured_content, {"tempo": 123.0, "track_count": 4})
                    self.assertEqual(json.loads(result.content[0].text)["tempo"], 123.0)

                async def read_time():
                    result = await client.read_resource("live://song/time")
                    self.assertEqual(result.contents[0].mime_type, "application/json")
                    self.assertEqual(
                        json.loads(result.contents[0].text),
                        {
                            "current_song_time": 12.5,
                            "can_undo": True,
                            "can_redo": False,
                        },
                    )

                async with anyio.create_task_group() as group:
                    for _ in range(5):
                        group.start_soon(call_session)
                        group.start_soon(read_time)
                docs = await client.read_resource("docs://status")
                self.assertEqual(json.loads(docs.contents[0].text)["total_pages"], 0)
                error = await client.call_tool("get_track_info", {"track_index": -1})
                self.assertTrue(error.is_error)
                self.assertIn("Track index out of range", error.content[0].text)
                with self.assertRaisesRegex(MCPError, "Track index out of range"):
                    await client.read_resource("live://track/-1")
                invalid = await client.call_tool("set_tempo", {"tempo": "not a number"})
                self.assertTrue(invalid.is_error)
