"""Local JSON-lines client for the Max Bridge Hub."""

import json
import socket
import threading
import time

from ..errors import LiveMCPError

HOST = "127.0.0.1"
PORT = 9881
RECV_SIZE = 8192
TIMEOUT = 5.0
INFO_TIMEOUT = 1.0  # Optional discovery must finish inside the 2s Live status probe.
MESSAGE_TERMINATOR = b"\n"
BRIDGE_PROTOCOL_VERSION = 1
_READ_COMMANDS = {
    "get_max_bridge_info", "find_device_session", "get_current_patcher",
    "list_boxes", "list_named_boxes", "get_box_attrs",
}


class MaxBridgeClient:
    """Short-lived TCP client for the local Max Bridge Hub."""

    def __init__(self, host=HOST, port=PORT, timeout=TIMEOUT):
        self._host = host
        self._port = port
        self._timeout = timeout
        self._request_id = 0
        self._request_id_lock = threading.Lock()

    def _next_request_id(self):
        with self._request_id_lock:
            self._request_id += 1
            return self._request_id

    def _open_socket(self, timeout):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(min(timeout, INFO_TIMEOUT))
        try:
            sock.connect((self._host, self._port))
        except OSError:
            sock.close()
            raise
        return sock

    @staticmethod
    def _error_from_payload(payload):
        if isinstance(payload, dict):
            return LiveMCPError(
                payload.get("code") or "max/bridge-error",
                str(payload.get("message") or "Unknown Max bridge error"),
                payload.get("details"),
            )
        return LiveMCPError("max/bridge-error", str(payload or "Unknown Max bridge error"))

    @staticmethod
    def _ids_match(expected_id, response_id):
        if response_id is None:
            return False
        return str(response_id) == str(expected_id)

    def send_command(self, command_type, params=None, deadline=None):
        """Send a command to the Max bridge and return the decoded result."""
        if params is None:
            params = {}

        timeout = self._timeout
        if command_type == "get_max_bridge_info":
            timeout = min(timeout, INFO_TIMEOUT)
        wall_time = time.time()
        now = time.monotonic()
        if deadline is not None:
            timeout = min(timeout, deadline - now)
        deadline = now + timeout
        request_id = self._next_request_id()
        # Max and Node share this host's wall clock, but not Python's monotonic clock.
        payload = json.dumps(
            {
                "id": request_id,
                "protocol_version": BRIDGE_PROTOCOL_VERSION,
                "type": command_type,
                "params": params,
                "deadline_ms": int((wall_time + timeout) * 1000),
            }
        ).encode("utf-8") + MESSAGE_TERMINATOR

        def remaining():
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                if not dispatched:
                    raise LiveMCPError(
                        "max/request-expired", "Max request expired before dispatch.",
                        {"command": command_type, "may_have_completed": False},
                    )
                raise socket.timeout("Max bridge request timed out")
            return seconds

        dispatched = False
        try:
            with self._open_socket(remaining()) as sock:
                sock.settimeout(remaining())
                dispatched = True
                sock.sendall(payload)
                response = self._receive_response(sock, request_id, remaining)
        except (OSError, LiveMCPError) as exc:
            if dispatched and command_type not in _READ_COMMANDS:
                raise self._unknown_outcome(command_type) from exc
            if isinstance(exc, LiveMCPError):
                raise
            if isinstance(exc, socket.timeout) and dispatched:
                raise LiveMCPError(
                    "max/bridge-timeout", "Timed out waiting for Max bridge response.",
                    {"command": command_type},
                ) from exc
            raise LiveMCPError(
                "max/bridge-unavailable",
                "Max bridge is not currently reachable.",
                {"host": self._host, "port": self._port, "error": str(exc)},
            ) from exc

        if response["status"] == "error":
            error = self._error_from_payload(response.get("error") or response.get("message"))
            # Older Node sidecars also time out after forwarding a mutation.
            if error.code == "max/bridge-timeout" and command_type not in _READ_COMMANDS:
                raise self._unknown_outcome(command_type) from error
            raise error
        return response.get("result", {})

    @staticmethod
    def _unknown_outcome(command_type):
        return LiveMCPError(
            "max/outcome-unknown",
            "{0} may have completed. Check the patcher before retrying.".format(command_type),
            {"command": command_type, "may_have_completed": True},
        )

    def _receive_response(self, sock, request_id, remaining):
        buffer = b""
        while MESSAGE_TERMINATOR not in buffer:
            sock.settimeout(remaining())
            chunk = sock.recv(RECV_SIZE)
            if not chunk:
                raise LiveMCPError(
                    "max/bridge-unavailable",
                    "Max bridge closed the connection unexpectedly.",
                )
            buffer += chunk

        message, _, _ = buffer.partition(MESSAGE_TERMINATOR)
        if not message:
            raise LiveMCPError("max/protocol-error", "Max bridge returned an empty response.")

        try:
            response = json.loads(message.decode("utf-8"))
        except (json.JSONDecodeError, ValueError) as exc:
            raise LiveMCPError(
                "max/protocol-error",
                "Max bridge returned invalid JSON.",
                {"error": str(exc)},
            )
        if not isinstance(response, dict):
            raise LiveMCPError(
                "max/protocol-error",
                "Max bridge response must be a JSON object.",
                {"response_type": type(response).__name__},
            )

        response_id = response.get("id")
        if not self._ids_match(request_id, response_id):
            raise LiveMCPError(
                "max/protocol-error",
                "Mismatched Max bridge response id.",
                {"expected_id": request_id, "response_id": response_id},
            )

        if response.get("status") not in ("success", "error"):
            raise LiveMCPError("max/protocol-error", "Invalid Max bridge response status.")
        return response

    def get_info(self, deadline=None):
        """Return bridge capability metadata or a structured unavailable payload."""
        try:
            result = self.send_command("get_max_bridge_info", {}, deadline=deadline)
            protocol_version = result.get("protocol_version")
            if protocol_version != BRIDGE_PROTOCOL_VERSION:
                raise LiveMCPError(
                    "max/protocol-version-mismatch",
                    "Max bridge protocol version is not supported.",
                    {
                        "expected_version": BRIDGE_PROTOCOL_VERSION,
                        "received_version": protocol_version,
                    },
                )
            result.setdefault("reachable", True)
            result.setdefault("transport", "tcp-json-lines")
            result.setdefault("host", self._host)
            result.setdefault("port", self._port)
            return result
        except LiveMCPError as exc:
            return {
                "reachable": False,
                "transport": "tcp-json-lines",
                "host": self._host,
                "port": self._port,
                "error_code": exc.code,
                "error_message": str(exc),
                "capabilities": {
                    "selected_device": False,
                    "patcher_read": False,
                    "patcher_write": False,
                    "window_control": False,
                    "save": False,
                },
            }
