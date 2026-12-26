"""TCP socket connection to the LiveMCP remote script running inside Ableton Live."""

import json
import select
import socket
import time
import threading

from .errors import RemoteCommandError, error_from_payload

HOST = "127.0.0.1"
PORT = 9877
RECV_SIZE = 8192
TIMEOUT = 15.0
# Max discovery (1s), session, patcher, full list and named fallback (5s each).
BOX_LIST_TIMEOUT = 22.0
MAX_RETRIES = 3
RETRY_DELAY = 1.0
MESSAGE_TERMINATOR = b"\n"

# Max edits also run on the socket thread, so the dispatch registry alone
# cannot determine replay safety. Unknown commands must never be replayed.
_RETRYABLE_READS = frozenset("""
    ping get_session_info get_livemcp_info get_song_time get_cue_points
    get_selected_track get_selected_scene get_scene_properties get_application_info
    get_application_dialog get_application_cpu_usage get_available_main_views
    is_view_visible get_record_mode get_link_state get_count_in_state
    get_session_record_status get_view_state get_selected_device get_selected_parameter
    get_selected_chain get_punch_state get_session_automation_record get_session_metadata
    get_song_smpte_time get_scene_info get_scene_clips get_track_info get_return_tracks
    get_track_routing get_group_info get_all_tracks_info get_track_freeze_status
    get_clip_slot_status get_return_track_sends get_take_lanes get_track_output_meter
    get_browser_tree get_browser_items_at_path get_device_parameters
    get_device_display_values get_master_track_devices get_return_track_devices
    get_master_device_parameters get_return_device_parameters get_rack_chains
    get_drum_chains get_drum_pads get_notes_from_clip get_clip_envelope
    get_notes_extended get_clip_properties get_clip_playing_position get_clip_fades
    get_arrangement_clips get_arrangement_length get_arrangement_overdub
    get_mixer_state get_master_mixer_state get_master_output_meter
    get_return_track_output_meter get_all_track_meters get_groove_pool
    get_groove_properties get_selected_max_device get_current_patcher
    list_patcher_boxes get_box_attrs
""".split())

# Earlier remotes can erase notes before validation, write the wrong envelope
# step, or toggle an existing locator instead of preserving or targeting it.
_REQUIRES_PROTOCOL_4 = {
    "replace_all_notes", "insert_clip_envelope_step", "create_locator", "delete_locator",
}

_MAX_EDITS = {
    "open_selected_device_in_max", "set_box_attrs", "create_box", "create_patchline",
    "delete_box", "delete_patchline", "set_presentation_rect", "toggle_presentation_mode",
    "save_max_device",
}


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Ableton request timed out")
    return seconds


_lock = threading.Lock()
_instance = None


class AbletonConnection:
    """Manages a persistent TCP connection to the LiveMCP remote script."""

    def __init__(self):
        self._socket = None
        self._recv_buffer = b""
        self._request_lock = threading.RLock()
        self._request_id_lock = threading.Lock()
        self._request_id = 0
        self._server_info = None

    def _next_request_id(self) -> int:
        """Return the next monotonically increasing request id."""
        with self._request_id_lock:
            self._request_id += 1
            return self._request_id

    @staticmethod
    def _build_payload(
        command_type: str, params: dict, request_id: int, deadline: float | None = None
    ) -> bytes:
        """Share the remaining budget across processes using wall-clock milliseconds."""
        request = {"id": request_id, "type": command_type, "params": params}
        if deadline is not None:
            request["deadline_ms"] = int((time.time() + _remaining(deadline)) * 1000)
        return json.dumps(request).encode("utf-8")

    def _open_socket(self, deadline: float):
        """Create and connect a fresh TCP socket."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(_remaining(deadline))
            sock.connect((HOST, PORT))
        except OSError:
            sock.close()
            raise
        return sock

    def _send_payload_unlocked(
        self, payload: bytes, expected_request_id: int, deadline: float, edit: str | None = None
    ) -> dict:
        """Send a framed payload and return the decoded response."""
        if self._socket is None:
            raise ConnectionError("Not connected to Ableton")
        self._socket.settimeout(_remaining(deadline))
        try:
            # Even a failing sendall may already have delivered the edit.
            self._socket.sendall(payload + MESSAGE_TERMINATOR)
            return self._receive_response(expected_request_id, deadline)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            if edit is None:
                raise
            self.disconnect()
            raise RemoteCommandError(
                f"{edit} may have completed. Check Live before retrying.",
                code="live/outcome-unknown",
                details={"command": edit, "may_have_completed": True},
            ) from exc

    def _receive_response(self, expected_request_id: int, deadline: float) -> dict:
        sock = self._socket
        if sock is None:
            raise ConnectionError("Not connected to Ableton")
        while MESSAGE_TERMINATOR not in self._recv_buffer:
            remaining = _remaining(deadline)
            ready, _, _ = select.select([sock], [], [], min(remaining, 2.0))
            if not ready:
                # No newline yet — try parsing what we have (legacy compat)
                if self._recv_buffer.strip():
                    try:
                        json.loads(self._recv_buffer.decode("utf-8"))
                        break  # Valid JSON without terminator
                    except (json.JSONDecodeError, ValueError):
                        pass
                continue
            sock.settimeout(_remaining(deadline))
            chunk = sock.recv(RECV_SIZE)
            if not chunk:
                raise ConnectionError("Remote script closed the connection")
            self._recv_buffer += chunk

        if MESSAGE_TERMINATOR in self._recv_buffer:
            message, _, self._recv_buffer = self._recv_buffer.partition(MESSAGE_TERMINATOR)
        else:
            message = self._recv_buffer.strip()
            self._recv_buffer = b""

        if not message:
            raise ConnectionError("Remote script returned an empty response")
        response = json.loads(message.decode("utf-8"))
        if not isinstance(response, dict) or response.get("status") not in ("success", "error"):
            raise ConnectionError("Invalid response from Ableton")
        response_id = response.get("id")
        if response_id is not None and response_id != expected_request_id:
            raise ConnectionError(
                "Mismatched response id: expected {0}, got {1}".format(
                    expected_request_id,
                    response_id,
                )
            )
        return response

    def connect(self, deadline: float | None = None):
        """Establish connection and validate with a get_session_info ping."""
        if deadline is None:
            deadline = time.monotonic() + TIMEOUT
        self.disconnect()
        self._socket = self._open_socket(deadline)
        self._recv_buffer = b""
        request_id = self._next_request_id()
        payload = self._build_payload("get_session_info", {}, request_id, deadline)
        response = self._send_payload_unlocked(payload, request_id, deadline)
        if response.get("status") == "error":
            raise error_from_payload(response.get("error") or response.get("message"))
        self._refresh_server_info(deadline)

    def _refresh_server_info(self, deadline: float) -> dict:
        """Fetch server capability info, falling back to legacy defaults."""
        request_id = self._next_request_id()
        payload = self._build_payload("get_livemcp_info", {}, request_id, deadline)
        response = self._send_payload_unlocked(payload, request_id, deadline)
        if response.get("status") == "error":
            error = error_from_payload(response.get("error") or response.get("message"))
            if "Unknown command: get_livemcp_info" in str(error):
                self._server_info = {
                    "protocol_version": 1,
                    "supports_request_ids": False,
                    "transport": "tcp-json-lines",
                    "legacy_compatibility_mode": True,
                }
                return self._server_info
            raise error

        result = response.get("result", {})
        result.setdefault("protocol_version", 1)
        result.setdefault("supports_request_ids", True)
        result.setdefault("transport", "tcp-json-lines")
        result["legacy_compatibility_mode"] = False
        self._server_info = result
        return result

    def disconnect(self):
        """Close the socket connection."""
        if self._socket:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None
        self._recv_buffer = b""
        self._server_info = None

    def _peer_closed(self) -> bool:
        """Return whether Live closed the idle connection, for example by restarting."""
        if self._socket is None:
            return False
        try:
            if not select.select([self._socket], [], [], 0)[0]:
                return False
            return self._socket.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def send_command(self, command_type: str, params: dict) -> dict:
        """Send a JSON command and return the parsed result.

        Raises RuntimeError if the remote script returns an error status.
        Raises ConnectionError after exhausting retries.
        """
        timeout = BOX_LIST_TIMEOUT if command_type == "list_patcher_boxes" else TIMEOUT
        deadline = time.monotonic() + timeout
        request_id = self._next_request_id()
        payload = self._build_payload(command_type, params, request_id, deadline)

        if not self._request_lock.acquire(timeout=_remaining(deadline)):
            raise TimeoutError(f"{command_type} timed out before dispatch")
        try:
            last_error = None
            for attempt in range(MAX_RETRIES):
                _remaining(deadline)
                try:
                    if self._peer_closed():
                        self.disconnect()
                    if self._socket is None:
                        self.connect(deadline)

                    version = (self._server_info or {}).get("protocol_version")
                    needs_v4 = command_type in _REQUIRES_PROTOCOL_4 or (
                        command_type == "duplicate_clip" and params.get("overwrite") is not True
                    )
                    legacy = type(version) is not int or version < 4
                    if needs_v4 and legacy:
                        raise RemoteCommandError(
                            f"{command_type} needs a newer remote script. "
                            "Run livemcp --install and restart Live.",
                            code="live/remote-outdated",
                            details={"command": command_type, "protocol_version": version},
                        )
                    response = self._send_payload_unlocked(
                        payload, request_id, deadline,
                        edit=None if command_type in _RETRYABLE_READS else command_type,
                    )
                    if response.get("status") == "error":
                        error = error_from_payload(response.get("error") or response.get("message"))
                        # Older remotes report a lost Max edit reply as a plain timeout.
                        if (
                            legacy and command_type in _MAX_EDITS
                            and isinstance(error, RemoteCommandError)
                            and error.code == "max/bridge-timeout"
                            and error.details.get("may_have_completed") is not False
                        ):
                            raise RemoteCommandError(
                                f"{command_type} may have completed. Check the patcher before retrying.",
                                code="max/outcome-unknown",
                                details={
                                    **error.details, "command": command_type, "may_have_completed": True,
                                },
                            ) from error
                        raise error
                    return response.get("result", {})
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    last_error = exc
                    self.disconnect()
                    remaining = _remaining(deadline)
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(min(RETRY_DELAY, remaining))
            raise ConnectionError(
                f"Failed to communicate with Ableton after {MAX_RETRIES} attempts: {last_error}"
            ) from last_error
        finally:
            self._request_lock.release()

    def get_server_info(self) -> dict | None:
        """Return the last negotiated server capability info, if available."""
        return dict(self._server_info) if self._server_info is not None else None


def get_connection() -> AbletonConnection:
    """Return a global singleton AbletonConnection, creating it on first use."""
    global _instance
    with _lock:
        if _instance is None:
            _instance = AbletonConnection()
        return _instance


def probe_command(command_type: str, params: dict, timeout: float = 2.0) -> dict:
    """Send a one-off command over a short-lived socket.

    This avoids the singleton retry/timeouts when a status probe only needs a
    quick answer about whether the Ableton-side socket is reachable.
    """
    request_id = 1
    deadline = time.monotonic() + timeout
    payload = AbletonConnection._build_payload(command_type, params, request_id, deadline)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(_remaining(deadline))
        sock.connect((HOST, PORT))
        sock.settimeout(_remaining(deadline))
        sock.sendall(payload + MESSAGE_TERMINATOR)

        buffer = b""
        while MESSAGE_TERMINATOR not in buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([sock], [], [], min(remaining, 1.0))
            if not ready:
                if buffer.strip():
                    try:
                        json.loads(buffer.decode("utf-8"))
                        break
                    except (json.JSONDecodeError, ValueError):
                        pass
                if remaining <= 0:
                    raise socket.timeout("timed out")
                continue
            chunk = sock.recv(RECV_SIZE)
            if not chunk:
                raise ConnectionError("Remote script closed the connection")
            buffer += chunk

    if MESSAGE_TERMINATOR in buffer:
        message, _, _ = buffer.partition(MESSAGE_TERMINATOR)
    else:
        message = buffer.strip()
    if not message:
        raise ConnectionError("Remote script returned an empty response")

    response = json.loads(message.decode("utf-8"))
    response_id = response.get("id")
    if response_id is not None and response_id != request_id:
        raise ConnectionError(
            "Mismatched response id: expected {0}, got {1}".format(request_id, response_id)
        )
    if response.get("status") == "error":
        raise error_from_payload(response.get("error") or response.get("message"))
    return response.get("result", {})
