"""TCP socket server and command dispatcher for LiveMCP."""

import json
import socket
import threading
import time
import traceback
from collections import deque
from concurrent.futures import Future, TimeoutError

from .errors import LiveMCPError
from .handlers import MAX_READ, get_all_read_handlers, get_all_write_handlers
from .handlers.max import MaxRequest, snapshot_selection
from .max_bridge import MaxBridgeClient

PORT = 9877
RECV_SIZE = 8192
RESPONSE_TIMEOUT = 14.0  # Leave time for the reply before the client's 15s deadline.
MESSAGE_TERMINATOR = b"\n"
DRAIN_INTERVAL_MS = 10
DRAIN_BUDGET = 0.010


class LiveMCPServer:
    """TCP server that accepts JSON commands and dispatches to handlers."""

    def __init__(self, control_surface):
        self._cs = control_surface
        self._main_thread = threading.current_thread()
        self._timer = None
        self._calls = deque()
        self._waiting = set()
        self._call_lock = threading.Lock()
        self._server_socket = None
        self._server_thread = None
        self._client_threads = []
        self._client_sockets = []
        self._client_lock = threading.Lock()
        self._running = False
        self._stopped = threading.Event()
        self._read_handlers = get_all_read_handlers()
        self._write_handlers = get_all_write_handlers()
        self._max_bridge = MaxBridgeClient()

    def log(self, msg):
        if threading.current_thread() is self._main_thread:
            try:
                self._cs.log_message("LiveMCP: " + str(msg))
            except Exception:
                # Live stops the repeating timer if a callback raises.
                pass
        else:
            self._enqueue(lambda: self.log(msg))

    def _enqueue(self, task, response=None):
        # Register the waiter and queue the call atomically with respect to stop().
        with self._call_lock:
            if not self._running:
                if response is not None:
                    raise RuntimeError("LiveMCP server stopped")
                return
            if response is not None:
                self._waiting.add(response)
            self._calls.append((task, response))

    def _drain(self):
        """Only the Live thread consumes the queue. Give it back after a short slice."""
        if not self._calls or threading.current_thread() is not self._main_thread:
            return
        end = time.monotonic() + DRAIN_BUDGET
        while self._calls:
            task, response = self._calls.popleft()
            try:
                task()
            except Exception as exc:
                with self._call_lock:
                    if response is not None and not response.done():
                        response.set_exception(exc)
                self.log("Queued task failed: " + traceback.format_exc())
            if time.monotonic() >= end:
                break

    def _scheduled_drain(self):
        if self._running:
            self._drain()
            self._cs.schedule_message(1, self._scheduled_drain)

    def _start_drain(self):
        try:
            import Live
            timer = Live.Base.Timer
        except (ImportError, AttributeError):
            self._cs.schedule_message(1, self._scheduled_drain)
        else:
            self._timer = timer(self._drain, DRAIN_INTERVAL_MS, repeat=True)
            self._timer.start()

    def _stop_drain(self):
        self._stopped.set()
        with self._call_lock:
            self._running = False
            self._calls.clear()
            # This includes handlers waiting for a scheduled second step.
            for response in self._waiting:
                if not response.done():
                    response.set_exception(RuntimeError("LiveMCP server stopped"))
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def start(self):
        """Start the TCP server on a background thread."""
        self._main_thread = threading.current_thread()
        try:
            self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._server_socket.settimeout(1.0)
            self._server_socket.bind(("127.0.0.1", PORT))
            self._server_socket.listen(5)
            self._stopped = threading.Event()
            self._running = True
            self._start_drain()
            self._server_thread = threading.Thread(target=self._accept_loop, daemon=True)
            self._server_thread.start()
            self.log("Server started on port {0}".format(PORT))
        except Exception as e:
            self._stop_drain()
            if self._server_socket is not None:
                self._server_socket.close()
                self._server_socket = None
            self._server_thread = None
            self.log("Failed to start server: {0}".format(e))
            raise

    def stop(self):
        """Shut down the server and all client threads."""
        self._stop_drain()
        if self._server_socket:
            try:
                self._server_socket.close()
            except Exception:
                pass

        with self._client_lock:
            client_sockets = list(self._client_sockets)
            client_threads = list(self._client_threads)

        for client in client_sockets:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

        if self._server_thread:
            self._server_thread.join(timeout=2.0)
        for thread in client_threads:
            thread.join(timeout=2.0)
        self.log("Server stopped")

    def _accept_loop(self):
        """Accept incoming connections."""
        while self._running:
            try:
                client, addr = self._server_socket.accept()
                client.settimeout(1.0)
                self.log("Client connected from {0}".format(addr))
                with self._client_lock:
                    self._client_threads = [t for t in self._client_threads if t.is_alive()]
                    self._client_sockets = [sock for sock in self._client_sockets if sock.fileno() != -1]
                t = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
                t.start()
                with self._client_lock:
                    self._client_threads.append(t)
                    self._client_sockets.append(client)
            except socket.timeout:
                continue
            except Exception as e:
                if self._running:
                    self.log("Accept error: {0}".format(e))

    def _handle_client(self, client):
        """Handle a single client connection."""
        buffer = b""
        try:
            while self._running:
                try:
                    data = client.recv(RECV_SIZE)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buffer += data

                while MESSAGE_TERMINATOR in buffer:
                    payload, _, buffer = buffer.partition(MESSAGE_TERMINATOR)
                    if not payload.strip():
                        continue

                    try:
                        command = json.loads(payload.decode("utf-8"))
                    except (json.JSONDecodeError, ValueError) as e:
                        self.log("Invalid JSON payload: {0}\n{1}".format(e, traceback.format_exc()))
                        self._send_json(client, {"status": "error", "error": "Invalid JSON payload"})
                        continue

                    request_id = command.get("id")
                    try:
                        response = self._dispatch(command)
                        self._send_json(
                            client,
                            {"status": "success", "result": response},
                            request_id=request_id,
                        )
                    except Exception as e:
                        self.log("Command error: {0}\n{1}".format(e, traceback.format_exc()))
                        self._send_json(
                            client,
                            {"status": "error", "error": self._error_payload(e)},
                            request_id=request_id,
                        )
        except Exception as e:
            self.log("Client error: {0}".format(e))
        finally:
            with self._client_lock:
                self._client_sockets = [sock for sock in self._client_sockets if sock is not client]
                self._client_threads = [
                    thread for thread in self._client_threads if thread is not threading.current_thread()
                ]
            try:
                client.close()
            except Exception:
                pass

    def _send_json(self, client, data, request_id=None):
        """Send a JSON response to the client."""
        if request_id is not None:
            data = dict(data)
            data["id"] = request_id
        payload = json.dumps(data).encode("utf-8") + MESSAGE_TERMINATOR
        client.sendall(payload)

    @staticmethod
    def _error_payload(error):
        """Serialize remote errors while preserving structured payloads."""
        if isinstance(error, LiveMCPError):
            return error.to_payload()
        return str(error)

    def _dispatch(self, command):
        """Route a command to the appropriate handler."""
        cmd_type = command.get("type", "")
        params = command.get("params", {})
        # Convert once so changes to the wall clock cannot extend queued work.
        deadline = None
        deadline_ms = command.get("deadline_ms")
        if type(deadline_ms) in (int, float):
            now = time.monotonic()
            wall_ms = time.time() * 1000
            if wall_ms - 86_400_000 <= deadline_ms <= wall_ms + 86_400_000:
                deadline = now + (deadline_ms - wall_ms) / 1000.0

        if cmd_type in self._read_handlers:
            handler = self._read_handlers[cmd_type]
            if cmd_type in MAX_READ:
                stopped = self._stopped
                selection = self._run_on_main_thread(
                    snapshot_selection, {}, write=False, deadline=deadline
                )
                return handler(MaxRequest(self, selection, deadline, stopped), params)
            if cmd_type == "get_livemcp_info":
                # The reply uses protocol constants and the probe, with no Live access.
                return handler(None, params, max_bridge=self.get_max_bridge_info(deadline))
            return self._run_on_main_thread(handler, params, write=False, deadline=deadline)

        if cmd_type in self._write_handlers:
            handler = self._write_handlers[cmd_type]
            return self._run_on_main_thread(handler, params, deadline=deadline)

        raise ValueError("Unknown command: {0}".format(cmd_type))

    def _run_on_main_thread(self, handler, params, write=True, deadline=None):
        """Run inline on Live's thread, or queue a call and wait on the socket thread."""
        response = Future()
        local_limit = time.monotonic() + RESPONSE_TIMEOUT
        deadline = local_limit if deadline is None else min(local_limit, deadline)

        def expired():
            if not write:
                return TimeoutError("Timed out waiting for Live.")
            return LiveMCPError(
                "live/write-expired", "Command timed out before it started. No changes were made.",
                {"may_have_completed": False},
            )

        def task(step=None):
            if response.done():
                return
            if step is None and not response.set_running_or_notify_cancel():
                return
            if time.monotonic() >= deadline:
                response.set_exception(expired())
                return
            try:
                result = step() if step is not None else handler(self._cs, params)
                if callable(result):
                    # A handler can return a second step that must run one tick later.
                    self._cs.schedule_message(1, lambda: task(result))
                    return
                response.set_result(result)
            except Exception as e:
                response.set_exception(e)
                self.log("Handler error: " + traceback.format_exc())

        on_main = threading.current_thread() is self._main_thread
        if on_main:
            task()
        else:
            self._enqueue(task, response)

        try:
            return response.result(timeout=max(0, deadline - time.monotonic()))
        except TimeoutError:
            with self._call_lock:
                cancelled = response.cancel()
            if cancelled:
                raise expired() from None
            if response.done():
                # Includes a TimeoutError from the handler itself.
                return response.result()
            if not write:
                raise expired() from None
            raise LiveMCPError(
                "live/outcome-unknown", "Command still running. Check Live before retrying.",
                {"may_have_completed": True},
            ) from None
        finally:
            if not on_main:
                with self._call_lock:
                    self._waiting.discard(response)

    def get_max_bridge_info(self, deadline=None):
        """Return local Max bridge capability metadata."""
        if self._stopped.is_set():
            raise RuntimeError("LiveMCP server stopped")
        if deadline is None:
            return self._max_bridge.get_info()
        return self._max_bridge.get_info(deadline=deadline)

    def get_max_bridge_client(self):
        """Return the internal Max bridge client."""
        return self._max_bridge
