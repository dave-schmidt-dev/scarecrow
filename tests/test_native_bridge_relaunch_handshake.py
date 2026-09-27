"""Relaunch handshake protection, idle heartbeat, and hello/owner-token rejection."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import (
    DecisionKind,
    DecisionRequest,
    DurableDecisionAdapter,
)
from scarecrow.session import Session
from tests._native_bridge_support import recv_frame, recv_until


def test_production_bridge_decision_only_relaunch_stays_protected_and_warns(
    tmp_path: Path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    session.finalize()
    adapter = DurableDecisionAdapter()
    adapter.bind_session(session.session_dir)
    adapter.request(
        DecisionRequest("orphan-decision", DecisionKind.SUMMARY, "Review summary")
    )
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)

    path = Path("/tmp") / f"scarecrow-decision-only-{time.time_ns()}.sock"
    server = NativeBridgeServer(path, idle_timeout=2.0)
    assert server.runtime.state.value == "processing"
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
        warning = recv_until(client, lambda frame: frame.get("event") == "warning")
        assert warning["payload"]["recovery"] is True
        assert "checkpoint is missing" in warning["payload"]["message"]
        decision = recv_until(
            client, lambda frame: frame.get("event") == "decision_request"
        )
        assert decision["payload"]["request_id"] == "orphan-decision"
        client.sendall(
            encode_frame(
                {
                    "type": "decision",
                    "request_id": "orphan-decision",
                    "kind": "summary",
                    "value": "accept",
                }
            )
        )
        assert recv_until(
            client, lambda frame: frame.get("request_id") == "orphan-decision"
        )["ok"]
        assert server.runtime.state.value == "processing"
        assert session.active_marker_path.exists()
        assert (
            session.session_dir
            / ".native-decisions"
            / "resolved"
            / "orphan-decision.json"
        ).exists()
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


def test_bridge_rejects_stale_owner_token_before_acknowledgement() -> None:
    path = Path("/tmp") / f"scarecrow-owner-{time.time_ns()}.sock"
    server = NativeBridgeServer(path, owner_token="current-owner")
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
                    "owner_token": "stale-owner",
                }
            )
        )
        assert recv_frame(client)["type"] == "error"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_bridge_reaps_when_its_owner_process_is_gone() -> None:
    path = Path("/tmp") / f"scarecrow-owner-reap-{time.time_ns()}.sock"
    server = NativeBridgeServer(
        path,
        owner_pids=[4242],
        process_is_alive=lambda _pid: False,
    )
    server.start()
    deadline = time.monotonic() + 1.0
    while not server.stopped and time.monotonic() < deadline:
        time.sleep(0.01)

    assert not server.running
    assert server.stopped
    assert not path.exists()
