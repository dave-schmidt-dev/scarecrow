"""Focused contracts for the supervised versioned native bridge."""

from __future__ import annotations

import ast
import socket
import threading
import time
from pathlib import Path

import pytest

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    BridgeProtocolError,
    NativeBridgeServer,
    decode_frame,
    encode_frame,
)
from scarecrow.native_runtime import RuntimeCoordinator


class _BridgeCapture:
    """Protocol-only capture fake; production bridge uses the real owner."""

    def start(self, _payload):
        return "test-session"

    def pause(self):
        return None

    def resume(self):
        return None

    def stop(self):
        return "closed"

    def discard(self):
        return "discarded"


def recv_frame(sock: socket.socket) -> dict:
    data = bytearray()
    while not data.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise AssertionError("bridge closed before response")
        data.extend(chunk)
    return decode_frame(bytes(data))


def recv_until(sock: socket.socket, predicate) -> dict:
    """Read through asynchronous events until the requested frame arrives."""
    while True:
        frame = recv_frame(sock)
        if predicate(frame):
            return frame


def test_framing_is_versioned_and_bounded() -> None:
    encoded = encode_frame({"version": 1, "type": "status", "text": "ready"})
    assert encoded.endswith(b"\n")
    assert decode_frame(encoded)["type"] == "status"
    with pytest.raises(BridgeProtocolError):
        encode_frame({"text": "x" * 20}, max_bytes=10)
    with pytest.raises(BridgeProtocolError):
        decode_frame(b"[]\n")


def test_socket_bridge_handles_lifecycle_meters_transcripts_and_decision() -> None:
    path = Path("/tmp") / f"scarecrow-test-{time.time_ns()}.sock"
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=_BridgeCapture()),
        handshake_timeout=1.0,
        idle_timeout=2.0,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"

        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "start",
                    "request_id": "start-1",
                    "payload": {},
                }
            )
        )
        start = recv_until(client, lambda frame: frame.get("type") == "response")
        assert start["type"] == "response" and start["ok"] is True

        client.sendall(
            encode_frame(
                {"type": "command", "command": "status", "request_id": "status-1"}
            )
        )
        status = recv_until(client, lambda frame: frame.get("request_id") == "status-1")
        assert status["payload"]["state"] == "recording"

        server.runtime.emit_meter(0.5, 0.25, elapsed=1.0)
        server.runtime.emit_transcript("local words", final=True)
        # Runtime events are sent asynchronously by the single writer.
        events = [recv_frame(client), recv_frame(client)]
        assert {event["event"] for event in events} >= {"meter", "transcript"}

        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop-1"})
        )
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop-1")
        assert stop["type"] == "response" and stop["ok"] is True
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_heartbeat_keeps_an_idle_connection_alive_without_weakening_timeout() -> None:
    path = Path("/tmp") / f"scarecrow-test-{time.time_ns()}.sock"
    server = NativeBridgeServer(path, handshake_timeout=1.0, idle_timeout=0.15)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(1.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"
        for index in range(4):
            client.sendall(
                encode_frame({"type": "heartbeat", "request_id": f"hb-{index}"})
            )
            pong = recv_frame(client)
            assert pong["type"] == "pong"
            time.sleep(0.05)
        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "status",
                    "request_id": "status-after-heartbeat",
                }
            )
        )
        response = recv_until(
            client,
            lambda frame: frame.get("request_id") == "status-after-heartbeat",
        )
        assert response["type"] == "response"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_bridge_rejects_incompatible_hello() -> None:
    path = Path("/tmp") / f"scarecrow-test-{time.time_ns()}.sock"
    server = NativeBridgeServer(path, handshake_timeout=1.0)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {"protocol": BRIDGE_PROTOCOL, "versions": [99], "type": "hello"}
            )
        )
        # The server is fail-closed; it may send an error before closing.
        frame = recv_frame(client)
        assert frame["type"] == "error"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_bridge_source_has_no_terminal_or_editor_access() -> None:
    source = Path("scarecrow/native_bridge.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "readline" not in imported
    assert "prompt_toolkit" not in imported
    assert "input(" not in source
    assert "sys.stdin" not in source
