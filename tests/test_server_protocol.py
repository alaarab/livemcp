import json
import socket
import sys
import threading
import unittest
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from remote_script.LiveMCP.browser import get_browser_tree
from remote_script.LiveMCP.errors import LiveMCPError
from remote_script.LiveMCP.server import LiveMCPServer


class FakeControlSurface:
    def log_message(self, _message):
        return None

    def schedule_message(self, _delay, callback):
        callback()


class LiveObject:
    def __init__(self, violations, **fields):
        object.__setattr__(self, "owner", threading.current_thread())
        object.__setattr__(self, "violations", violations)
        vars(self).update(fields)

    def _check_thread(self, name):
        if threading.current_thread() is not object.__getattribute__(self, "owner"):
            object.__getattribute__(self, "violations").append(name)
            raise AssertionError("Off-thread Live access: " + name)

    def __getattribute__(self, name):
        LiveObject._check_thread(self, name)
        return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        LiveObject._check_thread(self, name)
        object.__setattr__(self, name, value)


class MainThreadSurface(LiveObject):
    def __init__(self):
        super().__init__([])
        self.messages = []
        self.callbacks = []

        def live(**fields):
            return LiveObject(self.violations, **fields)

        device = live(name="Probe", class_name="MaxDevice")
        track = live(name="Synth", devices=[device], view=live(selected_device=device))
        mixer = live(volume=live(value=1), panning=live(value=0))
        self.song = mock.Mock(return_value=live(
            tempo=120, signature_numerator=4, signature_denominator=4,
            tracks=[track], return_tracks=[], master_track=live(mixer_device=mixer),
            view=live(selected_track=track), is_playing=False,
            loop=False, loop_start=0, loop_length=4,
        ))

    def log_message(self, message):
        self.messages.append(message)

    def schedule_message(self, delay, callback):
        assert delay == 1
        self.callbacks.append(callback)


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
    def _worker(self, call):
        result = Future()

        def run():
            try:
                result.set_result(call())
            except Exception as exc:
                result.set_exception(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(self._join, thread)
        return thread, result

    def _join(self, thread):
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive(), "Worker did not finish within two seconds")

    def test_nested_live_reads_and_writes_require_owner_thread(self):
        surface = MainThreadSurface()
        song = surface.song()
        view = song.view
        device = view.selected_track.devices[0]
        volume = song.master_track.mixer_device.volume
        for operation in (
            lambda: song.view.selected_track,
            lambda: view.selected_track,
            lambda: device.name,
            lambda: volume.value,
            lambda: setattr(song, "tempo", 140),
        ):
            _, result = self._worker(operation)
            with self.assertRaisesRegex(AssertionError, "Off-thread Live access"):
                result.result(timeout=1)
        self.assertEqual(surface.violations, ["view", "selected_track", "name", "value", "tempo"])
        self.assertEqual(song.tempo, 120)

    def test_capabilities_need_no_live_tick(self):
        surface = MainThreadSurface()
        server = LiveMCPServer(surface)
        server._running = True
        self.addCleanup(server.stop)
        probe = {"reachable": False, "error_code": "max/bridge-timeout"}
        server._max_bridge.get_info = mock.Mock(return_value=probe)
        _, result = self._worker(lambda: server._dispatch({"type": "get_livemcp_info"}))
        info = result.result(timeout=1)
        self.assertEqual(info["max_bridge"], probe)
        self.assertEqual(info["transport"], "tcp-json-lines")
        self.assertTrue(info["supports_request_ids"])
        server._max_bridge.get_info.assert_called_once_with()
        self.assertFalse(server._calls)
        self.assertEqual(surface.violations, [])

    @mock.patch("remote_script.LiveMCP.server.PORT", 0)
    def test_socket_uses_main_thread_for_live_and_worker_for_max(self):
        surface = MainThreadSurface()
        server = surface._server = LiveMCPServer(surface)
        owner = threading.current_thread()
        network = []

        def bridge(command="info", params=None):
            self.assertIsNot(threading.current_thread(), owner)
            network.append(command)
            if command == "info":
                return {"reachable": True}
            self.assertEqual(params["device_fingerprint"]["live_path"], "live_set tracks 0 devices 0")
            return {"bridge_session_id": "session-1"}

        server._max_bridge = SimpleNamespace(get_info=bridge, send_command=bridge)
        timer = mock.Mock()
        with mock.patch.dict(sys.modules, {"Live": SimpleNamespace(Base=SimpleNamespace(Timer=timer))}):
            server.start()
        try:
            timer.assert_called_once_with(server._drain, 10, repeat=True)
            timer.return_value.start.assert_called_once_with()
            tick = timer.call_args.args[0]
            commands = [
                {"type": "get_session_info"},
                {"type": "get_livemcp_info"},
                {"type": "set_tempo", "params": {"tempo": 130}},
                {"type": "get_session_info"},
                {"type": "set_tempo", "params": {"tempo": -1}},
                {"type": "get_selected_max_device"},
                {"type": "get_current_patcher"},
            ]
            with socket.create_connection(server._server_socket.getsockname(), timeout=2) as client:
                client.sendall(b"bad json\n" + b"".join(json.dumps(c).encode() + b"\n" for c in commands))
                client.settimeout(0.005)
                data = b""
                for _ in range(400):
                    tick()
                    try:
                        data += client.recv(8192)
                    except socket.timeout:
                        continue
                    if data.count(b"\n") == len(commands) + 1:
                        break
                else:
                    self.fail("Timed out waiting for socket responses")
                tick()
            replies = [json.loads(line) for line in data.splitlines()]
            self.assertEqual(replies[0]["error"], "Invalid JSON payload")
            self.assertEqual(replies[1]["result"]["tempo"], 120)
            self.assertEqual(replies[2]["result"]["protocol_version"], 4)
            self.assertTrue(replies[2]["result"]["max_bridge"]["reachable"])
            self.assertEqual(replies[3]["result"]["tempo"], 130)
            self.assertEqual(replies[4]["result"]["tempo"], 130)
            self.assertIn("Tempo", replies[5]["error"])
            self.assertTrue(replies[6]["result"]["bridge_attached"])
            self.assertEqual(replies[7]["result"]["bridge_session_id"], "session-1")
            self.assertEqual(surface.song.call_count, 5)
            self.assertEqual(network, [
                "info", "info", "find_device_session",
                "info", "find_device_session", "get_current_patcher",
            ])
            for message in ("Client connected", "Invalid JSON", "Handler error", "Command error"):
                self.assertTrue(any(message in line for line in surface.messages), message)
        finally:
            server.stop()
        timer.return_value.stop.assert_called_once_with()
        self.assertEqual(surface.violations, [])

    @mock.patch("remote_script.LiveMCP.server.PORT", 0)
    def test_fallback_rearms_on_main_thread_and_limits_work_per_tick(self):
        surface = MainThreadSurface()
        server = LiveMCPServer(surface)
        with mock.patch.dict(sys.modules, {"Live": SimpleNamespace()}):
            server.start()
        try:
            surface.messages.clear()
            _, logged = self._worker(lambda: [server.log(str(i)) for i in range(4)])
            logged.result(timeout=1)
            self.assertEqual(surface.messages, [])
            with mock.patch("remote_script.LiveMCP.server.time") as clock:
                clock.monotonic.side_effect = [0, 0.006, 0.012]
                surface.callbacks.pop(0)()
            self.assertEqual(surface.messages, ["LiveMCP: 0", "LiveMCP: 1"])
            surface.callbacks.pop(0)()
            self.assertEqual(surface.messages, ["LiveMCP: " + str(i) for i in range(4)])
        finally:
            server.stop()
        surface.callbacks.pop(0)()
        self.assertEqual(surface.callbacks, [])
        self.assertEqual(surface.violations, [])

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
        server = LiveMCPServer(MainThreadSurface())
        server._running = True
        edit = mock.Mock()
        _, result = self._worker(lambda: server._run_on_main_thread(edit, {}))
        with self.assertRaises(LiveMCPError) as raised:
            result.result(timeout=1)
        self.assertEqual(raised.exception.code, "live/write-expired")
        self.assertEqual(len(server._calls), 1)
        server._drain()
        self.assertFalse(server._calls)
        edit.assert_not_called()

    @mock.patch("remote_script.LiveMCP.server.RESPONSE_TIMEOUT", 0)
    def test_expired_read_is_a_plain_timeout(self):
        surface = MainThreadSurface()
        server = LiveMCPServer(surface)
        server._running = True
        _, result = self._worker(lambda: server._dispatch({"type": "get_session_info"}))
        self.assertIsInstance(result.exception(timeout=1), TimeoutError)
        server._drain()
        surface.song.assert_not_called()

    def test_main_thread_call_runs_without_scheduling(self):
        surface = MainThreadSurface()
        server = LiveMCPServer(surface)
        result = server._dispatch({"type": "set_tempo", "params": {"tempo": 140}})
        self.assertEqual(result, {"tempo": 140})
        self.assertEqual(surface.callbacks, [])
        self.assertFalse(server._calls)

    def _queue_call(self, server, call):
        queued = threading.Event()
        enqueue = server._enqueue

        def notify(*args, **kwargs):
            enqueue(*args, **kwargs)
            queued.set()

        with mock.patch.object(server, "_enqueue", notify):
            worker = self._worker(call)
            self.assertTrue(queued.wait(timeout=1), "Timed out waiting for queued call")
        return worker

    def test_main_queue_cannot_extend_client_deadline(self):
        server = LiveMCPServer(MainThreadSurface())
        server._running = True
        edit = server._write_handlers["delete_track"] = mock.Mock(return_value={})
        request = {"type": "delete_track", "deadline_ms": 115000}
        with mock.patch("remote_script.LiveMCP.server.time") as clock:
            clock.time.return_value = 113
            clock.monotonic.return_value = 13
            _, result = self._queue_call(server, lambda: server._dispatch(request))
            clock.monotonic.return_value = 17
            server._drain()
            error = result.exception(timeout=1)
        self.assertIsInstance(error, LiveMCPError)
        self.assertEqual(error.code, "live/write-expired")
        self.assertFalse(error.details["may_have_completed"])
        edit.assert_not_called()

    def test_clock_skew_is_ignored_and_client_cannot_extend_local_limit(self):
        server = LiveMCPServer(MainThreadSurface())
        server._running = True
        edit = server._write_handlers["delete_track"] = mock.Mock(return_value={"ok": True})
        with mock.patch("remote_script.LiveMCP.server.time") as clock:
            clock.time.return_value = 100000
            clock.monotonic.return_value = 0
            self.assertEqual(server._dispatch({"type": "delete_track", "deadline_ms": 1}), {"ok": True})
            _, result = self._queue_call(server, lambda: server._dispatch(
                {"type": "delete_track", "deadline_ms": 100060000}
            ))
            clock.monotonic.return_value = 15
            server._drain()
            self.assertEqual(result.exception(timeout=1).code, "live/write-expired")
        edit.assert_called_once()

    def test_max_discovery_and_creation_share_original_expiry(self):
        request = {"type": "create_box", "deadline_ms": 115000,
                   "params": {"classname": "message", "left": 0, "top": 0}}
        for delay in (2, 4):
            server = LiveMCPServer(MainThreadSurface())
            sent = []
            with (
                self.subTest(delay=delay),
                mock.patch("remote_script.LiveMCP.server.time") as clock,
                mock.patch("remote_script.LiveMCP.max_bridge.client.time", clock),
                mock.patch.object(server._max_bridge, "_open_socket") as connect,
            ):
                clock.time.return_value = 112
                clock.monotonic.return_value = 12
                peer = connect.return_value.__enter__.return_value
                peer.sendall.side_effect = lambda data: sent.append(json.loads(data))

                def reply(_size):
                    command = sent[-1]
                    if command["type"] == "find_device_session":
                        clock.time.return_value += delay
                        clock.monotonic.return_value += delay
                    return json.dumps({"id": command["id"], "status": "success", "result": {
                        "protocol_version": 1, "bridge_session_id": "one",
                    }}).encode() + b"\n"

                peer.recv.side_effect = reply
                if delay == 2:
                    server._dispatch(request)
                    self.assertEqual([item["deadline_ms"] for item in sent], [113000, 115000, 115000])
                    self.assertEqual(sent[-1]["type"], "create_box")
                else:
                    with self.assertRaises(LiveMCPError) as raised:
                        server._dispatch(request)
                    self.assertEqual(raised.exception.code, "max/request-expired")
                    self.assertFalse(raised.exception.details["may_have_completed"])
                    self.assertEqual([item["type"] for item in sent],
                                     ["get_max_bridge_info", "find_device_session"])

    def test_failed_logging_preserves_handler_error_and_next_request(self):
        surface = MainThreadSurface()
        server = LiveMCPServer(surface)
        server._running = True
        command = {"type": "set_tempo", "params": {"tempo": -1}}
        _, failed = self._queue_call(server, lambda: server._dispatch(command))
        response, = server._waiting
        completed_at_log = []

        def fail_log(message):
            completed_at_log.append(response.done())
            raise RuntimeError("logging failed")

        surface.log_message = fail_log
        server._drain()
        with self.assertRaisesRegex(ValueError, "Tempo"):
            failed.result(timeout=1)
        self.assertEqual(completed_at_log, [True])
        server.log("still running")
        _, next_read = self._queue_call(server, lambda: server._dispatch({"type": "get_session_info"}))
        server._drain()
        self.assertEqual(next_read.result(timeout=1)["tempo"], 120)

    def test_unexpected_queued_error_completes_future_and_keeps_draining(self):
        server = LiveMCPServer(MainThreadSurface())
        server._running = True
        response = Future()
        server._enqueue(mock.Mock(side_effect=ValueError("bad task")), response)
        next_task = mock.Mock()
        server._enqueue(next_task)
        with mock.patch("remote_script.LiveMCP.server.time") as clock:
            clock.monotonic.return_value = 0
            server._drain()
        with self.assertRaisesRegex(ValueError, "bad task"):
            response.result(timeout=1)
        next_task.assert_called_once_with()

    def test_stop_during_max_session_lookup_blocks_later_edit(self):
        server = LiveMCPServer(MainThreadSurface())
        server._running = True
        resolving = threading.Event()
        release = threading.Event()
        sent = []

        def send(command, params):
            sent.append(command)
            if command == "find_device_session":
                resolving.set()
                self.assertTrue(release.wait(timeout=3), "Timed out waiting for shutdown")
            return {"bridge_session_id": "session-1"}

        server._max_bridge = SimpleNamespace(get_info=lambda: {"reachable": True}, send_command=send)
        command = {"type": "create_box", "params": {"classname": "button", "left": 0, "top": 0}}
        _, result = self._queue_call(server, lambda: server._dispatch(command))
        try:
            server._drain()
            self.assertTrue(resolving.wait(timeout=1), "Timed out waiting for Max session lookup")
            server.stop()
        finally:
            release.set()
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            result.result(timeout=1)
        self.assertEqual(sent, ["find_device_session"])

    def test_browser_tree_yields_between_batches_and_stops_at_deadline(self):
        for expire in (False, True):
            with self.subTest(expire=expire), mock.patch("remote_script.LiveMCP.server.time") as clock:
                clock.monotonic.return_value = 0
                surface = MainThreadSurface()
                server = LiveMCPServer(surface)
                server._running = True
                visits = []

                def live(**fields):
                    return LiveObject(surface.violations, **fields)

                def children():
                    for index in range(1000):
                        visits.append(index)
                        yield live(name=str(index), uri="sample/" + str(index), is_loadable=True)

                root = live(name="Sounds", is_folder=True, children=children())
                browser = live(sounds=root, drums=live(name="Drums"))
                surface.application = lambda: live(browser=browser)
                _, result = self._queue_call(server, lambda: server._dispatch({"type": "get_browser_tree"}))
                server._drain()
                self.assertGreater(len(visits), 0)
                self.assertLessEqual(len(visits), 256)
                self.assertFalse(result.done())
                if expire:
                    clock.monotonic.return_value = 30
                    before = len(visits)
                    surface.callbacks.pop(0)()
                    self.assertIsInstance(result.exception(timeout=1), TimeoutError)
                    self.assertEqual(len(visits), before)
                    self.assertFalse(surface.callbacks)
                    continue
                for _ in range(100):
                    if not surface.callbacks:
                        break
                    before = len(visits)
                    surface.callbacks.pop(0)()
                    self.assertLessEqual(len(visits) - before, 256)
                else:
                    self.fail("Browser traversal exceeded 100 ticks")
                self.assertEqual(visits, list(range(1000)))
                tree = result.result(timeout=1)
                sounds, drums = tree["categories"]
                self.assertEqual((sounds["name"], drums["name"]), ("Sounds", "Drums"))
                self.assertEqual(sounds["children"], [
                    {"name": str(i), "uri": "sample/" + str(i), "is_folder": False,
                     "is_loadable": True, "children": []}
                    for i in range(1000)
                ])
                root.children = children()
                self.assertEqual(tree, get_browser_tree(browser))
                self.assertEqual(surface.violations, [])

    def test_stop_releases_waiters_before_join_and_drops_late_work(self):
        for deferred in (False, True):
            with self.subTest(deferred=deferred):
                surface = MainThreadSurface()
                server = LiveMCPServer(surface)
                server._running = True
                second = mock.Mock()
                first = mock.Mock(return_value=second)
                thread, result = self._queue_call(server, lambda: server._run_on_main_thread(first, {}))
                server._client_threads.append(thread)
                if deferred:
                    server._drain()
                    first.assert_called_once_with(surface, {})
                server.stop()
                self.assertFalse(thread.is_alive())
                self.assertIsInstance(result.exception(timeout=1), RuntimeError)
                if deferred:
                    surface.callbacks.pop(0)()
                else:
                    first.assert_not_called()
                second.assert_not_called()
                _, late = self._worker(lambda: server.log("late"))
                late.result(timeout=1)
                self.assertFalse(server._calls)
                self.assertEqual(surface.violations, [])

    @mock.patch("remote_script.LiveMCP.server.RESPONSE_TIMEOUT", 0.2)
    def _running_timeout(self, write):
        server = LiveMCPServer(MainThreadSurface())
        server._running = True
        started = threading.Event()
        release = threading.Event()
        edits = []

        def edit(_cs, _params):
            started.set()
            if release.wait(timeout=2):
                edits.append(1)

        def dispatch():
            try:
                return server._run_on_main_thread(edit, {}, write=write)
            finally:
                release.set()

        _, result = self._queue_call(server, dispatch)
        server._drain()
        self.assertTrue(started.is_set())
        self.assertEqual(edits, [1])
        return result.exception(timeout=1)

    def test_running_write_reports_uncertain_outcome(self):
        error = self._running_timeout(write=True)
        self.assertIsInstance(error, LiveMCPError)
        self.assertEqual(error.code, "live/outcome-unknown")
        self.assertTrue(error.details["may_have_completed"])

    def test_running_read_reports_plain_timeout(self):
        self.assertIsInstance(self._running_timeout(write=False), TimeoutError)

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
