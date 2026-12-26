import socket
import threading
import time
import unittest
import json
from pathlib import Path
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from livemcp.connection import AbletonConnection, MESSAGE_TERMINATOR
from livemcp.errors import RemoteCommandError
from livemcp.mcp_handlers import mcp_handler


def _always_readable_fd(owner):
    """An fd that select() always reports ready.

    connection.py select()s on the socket before recv (WSL2 compat, ecd41a3),
    so a socket double must expose a real descriptor or select raises
    TypeError. A socketpair with a byte already in the pipe is always ready,
    which hands control straight back to the double's own recv().
    """
    rd, wr = socket.socketpair()
    wr.sendall(b"\x00")
    owner._fd_pair = (rd, wr)          # keep alive for the object's lifetime
    return rd.fileno()


class BlockingFakeSocket:
    def __init__(self):
        self._readable_fd = _always_readable_fd(self)
        self.first_send_started = threading.Event()
        self.release_first_send = threading.Event()
        self.first_send = True
        self.concurrent_send_detected = False
        self._sending = False
        self._responses = []
        self.sent_payloads = []

    def fileno(self):
        # connection.py select()s on the socket (WSL2 compat, ecd41a3), and
        # select.select requires a real file descriptor. Hand it one from a
        # throwaway socketpair that is always readable, so select returns
        # immediately and the double's own recv() drives the test.
        return self._readable_fd

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, payload):
        if self._sending:
            self.concurrent_send_detected = True
        self._sending = True
        try:
            self.sent_payloads.append(payload)
            request = json.loads(payload.rstrip(MESSAGE_TERMINATOR).decode("utf-8"))
            if self.first_send:
                self.first_send = False
                self.first_send_started.set()
                self.release_first_send.wait(timeout=1.0)
            self._responses.append(
                json.dumps(
                    {"id": request["id"], "status": "success", "result": {"ok": True}}
                ).encode("utf-8")
                + MESSAGE_TERMINATOR
            )
        finally:
            self._sending = False

    def recv(self, _size, flags=0):
        if flags == socket.MSG_PEEK:
            return b"\x00"  # The connection is still open.
        deadline = time.time() + 1.0
        while not self._responses and time.time() < deadline:
            time.sleep(0.01)
        if not self._responses:
            return b""
        return self._responses.pop(0)

    def close(self):
        return None


class ScriptedFakeSocket:
    def __init__(self, response_builder):
        self._readable_fd = _always_readable_fd(self)
        self._response_builder = response_builder
        self._responses = []
        self.sent_payloads = []
        self.closed = False

    def fileno(self):
        # connection.py select()s on the socket (WSL2 compat, ecd41a3), and
        # select.select requires a real file descriptor. Hand it one from a
        # throwaway socketpair that is always readable, so select returns
        # immediately and the double's own recv() drives the test.
        return self._readable_fd

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, payload):
        self.sent_payloads.append(payload)
        request = json.loads(payload.rstrip(MESSAGE_TERMINATOR).decode("utf-8"))
        response = self._response_builder(request, len(self.sent_payloads))
        if response is not None:
            self._responses.append(json.dumps(response).encode("utf-8") + MESSAGE_TERMINATOR)

    def recv(self, _size, flags=0):
        if flags == socket.MSG_PEEK:
            return b"\x00"  # The connection is still open.
        if not self._responses:
            return b""
        return self._responses.pop(0)

    def close(self):
        self.closed = True


class AbletonConnectionTests(unittest.TestCase):
    def test_unsafe_edits_require_protocol_four(self):
        edits = (
            ("replace_all_notes", {"track_index": 0, "clip_index": 0,
                                   "notes": [{"pitch": 60, "start_time": 0}]}),
            ("insert_clip_envelope_step", {"track_index": 0, "clip_index": 0,
                                           "time": 0, "value": 0.75}),
            ("delete_locator", {"index": 1}),
            ("create_locator", {}),
            ("duplicate_clip", {}),
            ("duplicate_clip", {"overwrite": False}),
        )

        def respond(request, _count):
            result = {"protocol_version": version} if request["type"] == "get_livemcp_info" else {}
            return {"status": "success", "id": request["id"], "result": result}

        connection = AbletonConnection()
        for version in (1, 2, 3, 4):
            connection.disconnect()
            peer = ScriptedFakeSocket(respond)
            with self.subTest(version=version), mock.patch.object(connection, "_open_socket", return_value=peer):
                connection.send_command("get_track_info", {"track_index": 0})
                connection.send_command("set_tempo", {"tempo": 110})
                connection.send_command("duplicate_clip", {"overwrite": True})
                for command, params in edits:
                    if version == 4:
                        connection.send_command(command, params)
                    else:
                        with self.subTest(command=command), self.assertRaisesRegex(
                            RemoteCommandError, "livemcp --install.*restart"
                        ):
                            connection.send_command(command, params)
                expected = ["get_session_info", "get_livemcp_info", "get_track_info",
                            "set_tempo", "duplicate_clip"]
                if version == 4:
                    expected.extend(command for command, _ in edits)
                self.assertEqual([json.loads(p)["type"] for p in peer.sent_payloads], expected)

    def test_queued_edit_sends_original_wall_clock_expiry(self):
        connection = AbletonConnection()
        peer = ScriptedFakeSocket(lambda request, count: {"status": "success", "result": {}})
        connection._socket = peer
        with mock.patch("livemcp.connection.time") as clock:
            clock.time.return_value = 100
            clock.monotonic.return_value = 0

            def acquire(timeout):
                self.assertEqual(timeout, 15)
                clock.time.return_value = 113
                clock.monotonic.return_value = 13
                return True

            connection._request_lock = mock.Mock(acquire=acquire)
            connection.send_command("delete_track", {"track_index": 0})
        request = json.loads(peer.sent_payloads[0])
        self.assertEqual(request["deadline_ms"], 115000)
        self.assertEqual(request["params"], {"track_index": 0})

    def test_legacy_max_edit_timeout_warns_without_replay(self):
        connection = AbletonConnection()
        peer = ScriptedFakeSocket(lambda request, count: {
            "status": "error", "error": {"code": "max/bridge-timeout", "message": "Timed out"},
        })
        connection._socket = peer
        connection._server_info = {"protocol_version": 3}
        for command in ("create_box", "delete_patchline", "save_max_device", "list_patcher_boxes"):
            with self.subTest(command=command), self.assertRaises(RemoteCommandError) as raised:
                connection.send_command(command, {})
            if command == "list_patcher_boxes":
                self.assertEqual(raised.exception.code, "max/bridge-timeout")
            else:
                self.assertEqual(raised.exception.code, "max/outcome-unknown")
                self.assertTrue(raised.exception.details["may_have_completed"])
                self.assertIn("may have completed", str(raised.exception))
        self.assertEqual(len(peer.sent_payloads), 4)
        # Protocol 4 reports uncertainty itself. A discovery timeout is still a read failure.
        connection._server_info = {"protocol_version": 4}
        with self.assertRaises(RemoteCommandError) as raised:
            connection.send_command("create_box", {})
        self.assertEqual(raised.exception.code, "max/bridge-timeout")
        self.assertEqual(len(peer.sent_payloads), 5)

    def test_queued_delete_expires_before_slow_listing_finishes(self):
        connection = AbletonConnection()
        peer = BlockingFakeSocket()
        connection._socket = peer
        tracks = ["A", "B"]
        send = peer.sendall

        def record_edit(payload):
            request = json.loads(payload)
            if request["type"] == "delete_track":
                tracks.pop(request["params"]["track_index"])
            send(payload)

        peer.sendall = record_edit
        results = []

        def list_boxes():
            results.append(connection.send_command("list_patcher_boxes", {}))

        reader = threading.Thread(target=list_boxes)
        reader.start()
        try:
            self.assertTrue(peer.first_send_started.wait(timeout=1), "listing did not start")
            with mock.patch("livemcp.connection.TIMEOUT", 0.03), self.assertRaises(TimeoutError):
                connection.send_command("delete_track", {"track_index": 0})
            tracks.reverse()
        finally:
            peer.release_first_send.set()
            reader.join(timeout=2)
        self.assertFalse(reader.is_alive(), "listing timed out")
        self.assertEqual(tracks, ["B", "A"])
        self.assertEqual(results, [{"ok": True}])
        self.assertEqual([json.loads(p)["type"] for p in peer.sent_payloads], ["list_patcher_boxes"])

    def test_reconnect_cannot_reset_an_edit_deadline(self):
        connection = AbletonConnection()
        now = 0

        def respond(request, _count):
            nonlocal now
            if request["type"] == "get_livemcp_info":
                now = 16
            return {"status": "success", "id": request["id"], "result": {}}

        peer = ScriptedFakeSocket(respond)
        with (
            mock.patch("livemcp.connection.time.monotonic", side_effect=lambda: now),
            mock.patch.object(connection, "_open_socket", return_value=peer),
            self.assertRaises(TimeoutError),
        ):
            connection.send_command("delete_track", {"track_index": 0})
        self.assertEqual([json.loads(p)["type"] for p in peer.sent_payloads],
                         ["get_session_info", "get_livemcp_info"])

    def test_edit_reconnects_first_when_live_closed_the_idle_connection(self):
        connection = AbletonConnection()
        stale, peer = socket.socketpair()
        self.addCleanup(peer.close)
        connection._socket = stale
        self.assertFalse(connection._peer_closed())
        peer.close()
        fresh = ScriptedFakeSocket(
            lambda request, _count: {"id": request["id"], "status": "success", "result": {"ok": True}}
        )
        connection._open_socket = lambda _deadline: fresh
        self.assertEqual(connection.send_command("set_tempo", {"tempo": 120}), {"ok": True})
        self.assertEqual(sum(b"set_tempo" in payload for payload in fresh.sent_payloads), 1)

    def test_send_command_serializes_access_to_shared_socket(self):
        connection = AbletonConnection()
        fake_socket = BlockingFakeSocket()
        connection._socket = fake_socket

        results = []
        exceptions = []

        def run_command():
            try:
                results.append(connection.send_command("ping", {}))
            except Exception as exc:  # pragma: no cover - test should stay clean
                exceptions.append(exc)

        thread_one = threading.Thread(target=run_command)
        thread_two = threading.Thread(target=run_command)

        thread_one.start()
        self.assertTrue(fake_socket.first_send_started.wait(timeout=1.0))
        thread_two.start()
        time.sleep(0.1)
        fake_socket.release_first_send.set()

        thread_one.join(timeout=1.0)
        thread_two.join(timeout=1.0)

        self.assertFalse(exceptions)
        self.assertEqual(len(results), 2)
        self.assertFalse(fake_socket.concurrent_send_detected)
        self.assertTrue(all(payload.endswith(MESSAGE_TERMINATOR) for payload in fake_socket.sent_payloads))
        payload_ids = [json.loads(payload.rstrip(MESSAGE_TERMINATOR).decode("utf-8"))["id"] for payload in fake_socket.sent_payloads]
        self.assertEqual(payload_ids, [1, 2])

    def test_lost_delete_reply_does_not_delete_the_next_track(self):
        connection = AbletonConnection()
        tracks = ["A", "B", "C"]

        def respond(request, _count):
            if request["type"] == "delete_track":
                tracks.pop(request["params"]["track_index"])
                return None
            return {"status": "success", "result": {}}

        connection._open_socket = lambda _deadline: ScriptedFakeSocket(respond)
        with self.assertRaises(RemoteCommandError) as raised:
            connection.send_command("delete_track", {"track_index": 0})

        self.assertEqual(tracks, ["B", "C"])
        self.assertIsNone(connection._socket)
        self.assertEqual(raised.exception.code, "live/outcome-unknown")
        self.assertTrue(raised.exception.details["may_have_completed"])

    def test_send_command_retries_after_response_id_mismatch(self):
        connection = AbletonConnection()

        socket_one = ScriptedFakeSocket(
            lambda request, _send_count: (
                {"id": request["id"], "status": "success", "result": {"tempo": 120.0}}
                if request["type"] == "get_session_info"
                else {
                    "id": request["id"],
                    "status": "success",
                    "result": {
                        "protocol_version": 3,
                        "supports_request_ids": True,
                        "transport": "tcp-json-lines",
                        "namespaces": ["live", "docs", "max"],
                        "max_bridge": {"reachable": False},
                    },
                }
                if request["type"] == "get_livemcp_info"
                else {"id": 999, "status": "success", "result": {"ok": "wrong"}}
            )
        )
        socket_two = ScriptedFakeSocket(
            lambda request, _send_count: {
                "id": request["id"],
                "status": "success",
                "result": {"ok": request["type"]},
            }
        )

        sockets = iter([socket_one, socket_two])
        connection._open_socket = lambda _deadline: next(sockets)

        original_sleep = time.sleep
        try:
            time.sleep = lambda _seconds: None
            result = connection.send_command("ping", {"value": 1})
        finally:
            time.sleep = original_sleep

        self.assertEqual(result, {"ok": "ping"})
        self.assertTrue(socket_one.closed)
        command_ids = []
        for fake_socket in (socket_one, socket_two):
            for payload in fake_socket.sent_payloads:
                command = json.loads(payload.rstrip(MESSAGE_TERMINATOR).decode("utf-8"))
                if command["type"] == "ping":
                    command_ids.append(command["id"])

        self.assertEqual(command_ids, [1, 1])

    def test_lost_acknowledgment_preserves_outcome_at_mcp_boundary(self):
        connection = AbletonConnection()
        edits = []

        def respond(request, _count):
            if request["type"] == "delete_track":
                edits.append(request["params"]["track_index"])
                return None
            return {"status": "success", "id": request["id"], "result": {}}

        connection._open_socket = lambda _deadline: ScriptedFakeSocket(respond)

        def delete_track(track_index: int) -> dict:
            return connection.send_command("delete_track", {"track_index": track_index})

        tool = mcp_handler(delete_track, ValueError)
        with self.assertRaises(ValueError) as raised:
            tool(0)
        self.assertEqual(edits, [0])
        message, metadata = str(raised.exception).rsplit("\n", 1)
        self.assertIn("may have completed", message)
        self.assertEqual(json.loads(metadata), {
            "code": "live/outcome-unknown",
            "details": {"command": "delete_track", "may_have_completed": True},
        })

    def test_send_command_accepts_legacy_response_without_request_id(self):
        connection = AbletonConnection()
        connection._socket = ScriptedFakeSocket(
            lambda _request, _send_count: {"status": "success", "result": {"ok": "legacy"}}
        )

        result = connection.send_command("ping", {})

        self.assertEqual(result, {"ok": "legacy"})

    def test_connect_records_server_info_when_supported(self):
        connection = AbletonConnection()
        connection._open_socket = lambda _deadline: ScriptedFakeSocket(
            lambda request, _send_count: (
                {
                    "id": request["id"],
                    "status": "success",
                    "result": {"tempo": 120.0},
                }
                if request["type"] == "get_session_info"
                else {
                    "id": request["id"],
                    "status": "success",
                    "result": {
                        "protocol_version": 3,
                        "supports_request_ids": True,
                        "transport": "tcp-json-lines",
                        "namespaces": ["live", "docs", "max"],
                        "max_bridge": {"reachable": True},
                    },
                }
            )
        )

        connection.connect()

        self.assertEqual(
            connection.get_server_info(),
            {
                "protocol_version": 3,
                "supports_request_ids": True,
                "transport": "tcp-json-lines",
                "namespaces": ["live", "docs", "max"],
                "max_bridge": {"reachable": True},
                "legacy_compatibility_mode": False,
            },
        )

    def test_connect_falls_back_to_legacy_server_info(self):
        connection = AbletonConnection()
        connection._open_socket = lambda _deadline: ScriptedFakeSocket(
            lambda request, _send_count: (
                {
                    "id": request["id"],
                    "status": "success",
                    "result": {"tempo": 120.0},
                }
                if request["type"] == "get_session_info"
                else {
                    "status": "error",
                    "error": "Unknown command: get_livemcp_info",
                }
            )
        )

        connection.connect()

        self.assertEqual(
            connection.get_server_info(),
            {
                "protocol_version": 1,
                "supports_request_ids": False,
                "transport": "tcp-json-lines",
                "legacy_compatibility_mode": True,
            },
        )

    def test_send_command_raises_structured_remote_error(self):
        connection = AbletonConnection()
        connection._socket = ScriptedFakeSocket(
            lambda request, _send_count: {
                "id": request["id"],
                "status": "error",
                "error": {
                    "code": "max/not-max-device",
                    "message": "Selected device is not a Max for Live device.",
                    "details": {"device_name": "EQ Eight"},
                },
            }
        )

        with self.assertRaises(RemoteCommandError) as raised:
            connection.send_command("get_current_patcher", {})

        self.assertEqual(raised.exception.code, "max/not-max-device")
        self.assertEqual(
            raised.exception.details,
            {"device_name": "EQ Eight"},
        )


if __name__ == "__main__":
    unittest.main()
