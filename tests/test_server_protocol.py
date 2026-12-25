import json
import sys
import unittest
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from remote_script.LiveMCP.errors import LiveMCPError
from remote_script.LiveMCP.server import LiveMCPServer


class FakeControlSurface:
    def log_message(self, _message):
        return None

    def schedule_message(self, _delay, callback):
        callback()


class FakeClient:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.sent = []
        self.closed = False

    def recv(self, _size):
        if self._chunks:
            return self._chunks.pop(0)
        return b""

    def sendall(self, payload):
        self.sent.append(payload)

    def close(self):
        self.closed = True

    def fileno(self):
        return -1 if self.closed else 3

    def shutdown(self, _how):
        self.closed = True


class FakeThread:
    def __init__(self):
        self.join_calls = []

    def join(self, timeout=None):
        self.join_calls.append(timeout)

    def is_alive(self):
        return False


class ServerProtocolTests(unittest.TestCase):
    @mock.patch("remote_script.LiveMCP.server.socket.socket")
    def test_bind_failure_closes_socket_and_propagates(self, socket):
        server = LiveMCPServer(FakeControlSurface())
        socket.return_value.bind.side_effect = OSError("address in use")
        with self.assertRaisesRegex(OSError, "address in use"):
            server.start()
        socket.return_value.close.assert_called_once()
        self.assertFalse(server._running)

    def test_delete_locator_waits_for_playhead_and_checks_target(self):
        for scenario in ("normal", "moved", "wrong_toggle"):
            with self.subTest(scenario=scenario):
                surface = FakeControlSurface()
                cues = [SimpleNamespace(time=4), SimpleNamespace(time=8)]
                song = SimpleNamespace(current_song_time=4, cue_points=cues, is_playing=False)
                surface.song = lambda: song
                previous = 4

                def schedule(delay, callback):
                    nonlocal previous
                    if delay:
                        previous = song.current_song_time
                        if scenario == "moved":
                            song.current_song_time = 10
                    callback()

                def toggle():
                    beat = 4 if scenario == "wrong_toggle" else previous
                    cues.remove(next(cue for cue in cues if cue.time == beat))

                surface.schedule_message = schedule
                song.set_or_delete_cue = toggle
                result = LiveMCPServer(surface)._dispatch({
                    "type": "delete_locator", "params": {"index": 1},
                })
                self.assertEqual(result["deleted"], scenario == "normal")
                if scenario != "wrong_toggle":
                    self.assertEqual([c.time for c in cues], [4] if scenario == "normal" else [4, 8])

    def test_handle_client_processes_multiple_newline_delimited_commands(self):
        server = LiveMCPServer(FakeControlSurface())
        server._running = True
        server._read_handlers = {
            "ping": lambda _cs, params: {"pong": params["value"]},
        }
        server._write_handlers = {}

        payload = (
            b'{"id":1,"type":"ping","params":{"value":1}}\n'
            b'{"id":2,"type":"ping","params":{"value":2}}\n'
        )
        client = FakeClient([payload, b""])

        server._handle_client(client)

        responses = [json.loads(item.decode("utf-8")) for item in client.sent]
        self.assertEqual(
            responses,
            [
                {"id": 1, "status": "success", "result": {"pong": 1}},
                {"id": 2, "status": "success", "result": {"pong": 2}},
            ],
        )
        self.assertTrue(all(item.endswith(b"\n") for item in client.sent))
        self.assertTrue(client.closed)

    def test_handle_client_echoes_request_id_on_errors(self):
        server = LiveMCPServer(FakeControlSurface())
        server._running = True
        server._read_handlers = {}
        server._write_handlers = {}
        client = FakeClient([b'{"id":9,"type":"missing","params":{}}\n', b""])

        server._handle_client(client)

        responses = [json.loads(item.decode("utf-8")) for item in client.sent]
        self.assertEqual(
            responses,
            [{"id": 9, "status": "error", "error": "Unknown command: missing"}],
        )

    def test_handle_client_preserves_structured_write_errors(self):
        server = LiveMCPServer(FakeControlSurface())
        server._running = True
        server._read_handlers = {}

        def explode(_cs, _params):
            raise LiveMCPError(
                "max/not-max-device",
                "Selected device is not a Max for Live device.",
                {"device_name": "EQ Eight"},
            )

        server._write_handlers = {"explode": explode}
        client = FakeClient([b'{"id":4,"type":"explode","params":{}}\n', b""])

        server._handle_client(client)

        responses = [json.loads(item.decode("utf-8")) for item in client.sent]
        self.assertEqual(
            responses,
            [
                {
                    "id": 4,
                    "status": "error",
                    "error": {
                        "code": "max/not-max-device",
                        "message": "Selected device is not a Max for Live device.",
                        "details": {"device_name": "EQ Eight"},
                    },
                }
            ],
        )

    @mock.patch("remote_script.LiveMCP.server.RESPONSE_TIMEOUT", 0)
    def test_expired_write_cannot_run_on_a_later_tick(self):
        surface = FakeControlSurface()
        pending = []
        surface.schedule_message = lambda delay, callback: pending.append(callback)
        server = LiveMCPServer(surface)
        edit = mock.Mock()
        with self.assertRaises(LiveMCPError) as raised:
            server._run_on_main_thread(edit, {})
        self.assertEqual(raised.exception.code, "live/write-expired")
        pending.pop()()
        edit.assert_not_called()

    @mock.patch("remote_script.LiveMCP.server.RESPONSE_TIMEOUT", 0.2)
    def test_running_write_reports_uncertain_outcome(self):
        surface = FakeControlSurface()
        started = threading.Event()
        release = threading.Event()
        edits = []

        def edit(_cs, _params):
            started.set()
            if release.wait(timeout=2):
                edits.append(1)

        def schedule(delay, callback):
            self.worker = threading.Thread(target=callback)
            self.worker.start()
            self.assertTrue(started.wait(timeout=1))

        surface.schedule_message = schedule
        try:
            with self.assertRaises(LiveMCPError) as raised:
                LiveMCPServer(surface)._run_on_main_thread(edit, {})
            self.assertTrue(raised.exception.details["may_have_completed"])
        finally:
            release.set()
            self.worker.join(timeout=1)
        self.assertEqual(edits, [1])

    def test_stop_closes_client_sockets_and_joins_threads(self):
        server = LiveMCPServer(FakeControlSurface())
        server._running = True
        server_socket = FakeClient([])
        client = FakeClient([])
        server_thread = FakeThread()
        client_thread = FakeThread()
        server._server_socket = server_socket
        server._server_thread = server_thread
        server._client_sockets = [client]
        server._client_threads = [client_thread]

        server.stop()

        self.assertFalse(server._running)
        self.assertTrue(server_socket.closed)
        self.assertTrue(client.closed)
        self.assertEqual(server_thread.join_calls, [2.0])
        self.assertEqual(client_thread.join_calls, [2.0])


if __name__ == "__main__":
    unittest.main()
