"""
Wire framing bounds and the core lifecycle/meter/transcript/decision socket protocol.
"""

from __future__ import annotations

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
from scarecrow.native_runtime import (
    RuntimeCoordinator,
)
from tests._native_bridge_support import _BridgeCapture, recv_frame, recv_until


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
        hello = recv_frame(client)
        assert hello["type"] == "hello_ack"
        assert {
            "commands",
            "events",
            "decisions",
            "audio_controls",
            "input_devices",
            "processing_recovery",
            "meters",
            "transcripts",
            "quick_stop",
            "speaker_recall",
        } <= set(hello["capabilities"])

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


def test_same_session_stop_replay_preserves_each_wire_request_id() -> None:
    """A replayed stop is correlated to its own socket request exactly once."""

    class CountingStopCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self):
            self.stop_calls += 1
            return "closed"

    path = Path("/tmp") / f"scarecrow-stop-replay-{time.time_ns()}.sock"
    capture = CountingStopCapture()
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=capture),
        handshake_timeout=1.0,
        idle_timeout=2.0,
    )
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
        client.sendall(
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        assert recv_until(client, lambda frame: frame.get("request_id") == "start")[
            "ok"
        ]

        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop-1"})
        )
        first = recv_until(client, lambda frame: frame.get("request_id") == "stop-1")
        assert first["type"] == "response" and first["ok"] is True
        # The dedicated bridge stop path sends before clearing its busy flag.
        deadline = time.monotonic() + 1.0
        while server._stop_finalizing.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not server._stop_finalizing.is_set()

        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop-2"})
        )
        second = recv_until(client, lambda frame: frame.get("request_id") == "stop-2")
        assert second["type"] == "response" and second["ok"] is True
        assert capture.stop_calls == 1
        client.settimeout(0.3)
        with pytest.raises(TimeoutError):
            recv_until(
                client,
                lambda frame: (
                    frame.get("type") == "response"
                    and frame.get("request_id") in {"stop-1", "stop-2"}
                ),
            )
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_socket_bridge_returns_busy_for_back_to_back_lifecycle_commands() -> None:
    class BlockingCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def start(self, _payload):
            self.started.set()
            self.release.wait(1.0)
            return "test-session"

    path = Path("/tmp") / f"scarecrow-busy-{time.time_ns()}.sock"
    capture = BlockingCapture()
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=capture),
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
                {"type": "command", "command": "start", "request_id": "start-1"}
            )
        )
        assert capture.started.wait(1.0)
        client.sendall(
            encode_frame(
                {"type": "command", "command": "pause", "request_id": "pause-1"}
            )
        )

        busy = recv_until(client, lambda frame: frame.get("request_id") == "pause-1")
        assert busy["ok"] is False
        assert busy["error_code"] == "busy"
        assert busy["request_id"] == "pause-1"

        capture.release.set()
        assert recv_until(client, lambda frame: frame.get("request_id") == "start-1")[
            "ok"
        ]
    finally:
        capture.release.set()
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)
