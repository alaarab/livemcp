import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from remote_script.LiveMCP.errors import LiveMCPError
from remote_script.LiveMCP.max_bridge.client import (
    BRIDGE_PROTOCOL_VERSION,
    MESSAGE_TERMINATOR,
    MaxBridgeClient,
)


class _FakeSocket:
    def __init__(self, response):
        self._response = response
        self._sent = []

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, payload):
        self._sent.append(payload)

    def recv(self, _size):
        if self._response is None:
            return b""
        response = self._response
        self._response = None
        return response

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class MaxBridgeClientTests(unittest.TestCase):
    def test_late_create_reply_is_uncertain_and_never_replayed(self):
        peer = _FakeSocket(b'{"id":1,"status":"success","result":{"box":{}}}\n')
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: peer
        with (
            mock.patch("remote_script.LiveMCP.max_bridge.client.time.time", return_value=100),
            mock.patch.object(peer, "recv", side_effect=TimeoutError("late reply")),
            self.assertRaises(LiveMCPError) as raised,
        ):
            client.send_command("create_box", {"classname": "message"})
        self.assertEqual(raised.exception.code, "max/outcome-unknown")
        self.assertTrue(raised.exception.details["may_have_completed"])
        self.assertEqual(json.loads(peer.recv(8192))["status"], "success")
        self.assertEqual(len(peer._sent), 1)
        self.assertEqual(json.loads(peer._sent[0])["deadline_ms"], 105000)

    def test_lost_or_unmatched_edit_replies_are_uncertain(self):
        for response in (None, b'{"id":99,"status":"success"}\n', b'not json\n',
                         b'{"id":1,"status":"error","error":{"code":"max/bridge-timeout"}}\n'):
            peer = _FakeSocket(response)
            client = MaxBridgeClient()
            client._open_socket = lambda _timeout: peer
            with self.subTest(response=response), self.assertRaises(LiveMCPError) as raised:
                client.send_command("delete_box", {"box_id": "gain"})
            self.assertTrue(raised.exception.details["may_have_completed"])
            self.assertEqual(len(peer._sent), 1)

    def test_send_command_accepts_stringified_matching_response_id(self):
        response = json.dumps(
            {"id": "1", "status": "success", "result": {"bridge_session_id": "session-1"}}
        ).encode("utf-8") + MESSAGE_TERMINATOR
        fake_socket = _FakeSocket(response)
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: fake_socket

        result = client.send_command("find_device_session", {})

        self.assertEqual(result, {"bridge_session_id": "session-1"})
        request = json.loads(fake_socket._sent[0].decode("utf-8"))
        self.assertEqual(request["id"], 1)
        self.assertEqual(request["protocol_version"], BRIDGE_PROTOCOL_VERSION)

    def test_send_command_rejects_missing_response_id(self):
        response = json.dumps(
            {"status": "success", "result": {"bridge_session_id": "session-1"}}
        ).encode("utf-8") + MESSAGE_TERMINATOR
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: _FakeSocket(response)

        with self.assertRaises(LiveMCPError) as raised:
            client.send_command("find_device_session", {})

        self.assertEqual(raised.exception.code, "max/protocol-error")
        self.assertEqual(raised.exception.details["expected_id"], 1)
        self.assertIsNone(raised.exception.details["response_id"])

    def test_send_command_rejects_mismatched_response_id(self):
        response = json.dumps(
            {"id": 99, "status": "success", "result": {}}
        ).encode("utf-8") + MESSAGE_TERMINATOR
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: _FakeSocket(response)

        with self.assertRaises(LiveMCPError) as raised:
            client.send_command("find_device_session", {})

        self.assertEqual(raised.exception.code, "max/protocol-error")
        self.assertEqual(
            raised.exception.details,
            {"expected_id": 1, "response_id": 99},
        )

    def test_receive_timeout_during_listing_retries_with_named_boxes(self):
        from unittest import mock
        from remote_script.LiveMCP.handlers import max as handlers

        client = MaxBridgeClient()
        first = _FakeSocket(b'{"id":1,"status":"success","result":{"box_count":8}}\n')
        stalled = _FakeSocket(None)
        stalled.recv = mock.Mock(side_effect=TimeoutError("stalled listing"))
        last = _FakeSocket(b'{"id":3,"status":"success","result":{"boxes":[{"box_id":"gain"}]}}\n')
        client._open_socket = mock.Mock(side_effect=[first, stalled, last])
        session = ({"selected_device": {}}, client, {"bridge_session_id": "one"})
        with mock.patch.object(handlers, "_resolve_bridge_session", return_value=session):
            result = handlers.list_patcher_boxes(None, {})
        self.assertEqual(json.loads(stalled._sent[0])["type"], "list_boxes")
        self.assertEqual(json.loads(last._sent[0])["type"], "list_named_boxes")
        self.assertEqual(result["fallback_reason"], "max/bridge-timeout")
        self.assertEqual(result["boxes"], [{"box_id": "gain"}])
        self.assertFalse(result["complete"])

    def test_send_command_maps_structured_bridge_error(self):
        response = json.dumps(
            {
                "id": 1,
                "status": "error",
                "error": {
                    "code": "max/unsupported-attr",
                    "message": "Unsupported object attribute.",
                    "details": {"attr": "filename"},
                },
            }
        ).encode("utf-8") + MESSAGE_TERMINATOR
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: _FakeSocket(response)

        with self.assertRaises(LiveMCPError) as raised:
            client.send_command("set_box_attrs", {})

        self.assertEqual(raised.exception.code, "max/unsupported-attr")
        self.assertEqual(raised.exception.details, {"attr": "filename"})

    def test_stalled_discovery_still_returns_live_info_within_probe_budget(self):
        from types import SimpleNamespace
        from remote_script.LiveMCP.handlers.session import get_livemcp_info

        class StalledSocket(_FakeSocket):
            def recv(self, _size):
                raise TimeoutError("no reply")

        peer = StalledSocket(None)
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: peer
        surface = SimpleNamespace(_server=SimpleNamespace(get_max_bridge_info=client.get_info))
        info = get_livemcp_info(surface, {})
        self.assertEqual(info["transport"], "tcp-json-lines")
        self.assertFalse(info["max_bridge"]["reachable"])
        self.assertLess(peer.timeout, 2)

    def test_get_info_rejects_unsupported_protocol_version(self):
        response = json.dumps(
            {
                "id": 1,
                "status": "success",
                "result": {"reachable": True, "protocol_version": 2},
            }
        ).encode("utf-8") + MESSAGE_TERMINATOR
        client = MaxBridgeClient()
        client._open_socket = lambda _timeout: _FakeSocket(response)

        result = client.get_info()

        self.assertFalse(result["reachable"])
        self.assertEqual(result["error_code"], "max/protocol-version-mismatch")


if __name__ == "__main__":
    unittest.main()
