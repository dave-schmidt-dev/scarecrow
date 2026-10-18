"""Relaunch handshake protection, idle heartbeat, and hello/owner-token rejection."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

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
    RuntimeCoordinator,
    RuntimeState,
)
from scarecrow.session import Session
from tests._native_bridge_support import bridge_socket_path, recv_frame, recv_until


@pytest.mark.parametrize("stale_session", [False, True])
def test_protected_recovery_without_new_session_keeps_bridge_available(
    tmp_path: Path, stale_session: bool
) -> None:
    from types import SimpleNamespace

    from tests._native_bridge_support import _BridgeCapture

    class ProtectedCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.session = (
                SimpleNamespace(session_dir=tmp_path / "completed-session")
                if stale_session
                else None
            )
            self.recovery_warning = "Selected recording remains protected"

        def recover_postprocessing(self, _session_name: str) -> str:
            return "protected"

    capture = ProtectedCapture()
    adapter = DurableDecisionAdapter()
    runtime = RuntimeCoordinator(capture=capture, decision_adapter=adapter)
    if stale_session:
        # A completed capture owner retains its last Session object after the
        # runtime reaches STOPPED. A failed recovery must not mistake it for
        # the explicitly selected session.
        runtime._state = RuntimeState.STOPPED
    path = bridge_socket_path(f"scarecrow-protected-{time.time_ns()}.sock")
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=2.0)
    prior_state = runtime.state.value
    prior_session = capture.session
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
                    "command": "recover",
                    "request_id": "protected-recover",
                    "payload": {"session_dir": "selected-session"},
                }
            )
        )
        frames = []
        while not any(
            frame.get("request_id") == "protected-recover" for frame in frames
        ):
            frames.append(recv_frame(client))
        recovery = next(
            frame for frame in frames if frame.get("request_id") == "protected-recover"
        )
        warning = next(frame for frame in frames if frame.get("event") == "warning")
        assert recovery["ok"] is False
        assert recovery["error_code"] == "unavailable"
        assert recovery["state"] == prior_state
        assert warning["payload"]["message"] == capture.recovery_warning
        assert runtime.state.value == prior_state
        assert capture.session is prior_session
        assert adapter._journal_dir is None

        client.sendall(
            encode_frame(
                {"type": "command", "command": "start", "request_id": "start-after"}
            )
        )
        started = recv_until(
            client, lambda frame: frame.get("request_id") == "start-after"
        )
        assert started["ok"] is True
        assert runtime.state.value == "recording"
    finally:
        if runtime.state.value == "recording":
            client.sendall(
                encode_frame(
                    {"type": "command", "command": "stop", "request_id": "cleanup"}
                )
            )
            recv_until(client, lambda frame: frame.get("request_id") == "cleanup")
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_recovery_reply_replays_only_native_recovered_result(tmp_path: Path) -> None:
    from types import SimpleNamespace

    runtime = RuntimeCoordinator()
    server = NativeBridgeServer(tmp_path / "bridge.sock", runtime=runtime)
    writer = object()
    server._writer = writer
    sent = []
    replayed = []
    server._send_operation_outcome = lambda outcome, captured, **_wire: sent.append(
        (outcome, captured)
    )
    runtime.drain_events = lambda: []
    runtime.replay_pending_decisions = lambda *, skip_ids: replayed.append(skip_ids)

    try:
        for result in ("reprocessing", "recovered"):
            response = SimpleNamespace(
                ok=True,
                command="recover",
                payload={"result": result},
            )
            outcome = SimpleNamespace(response=response)
            server._complete_command_operation(outcome, writer)

        assert len(sent) == 2
        assert replayed == [set()]
        stale_writer_outcome = SimpleNamespace(
            response=SimpleNamespace(
                ok=True,
                command="recover",
                payload={"result": "recovered"},
            )
        )
        server._writer = object()
        server._complete_command_operation(stale_writer_outcome, writer)
        assert replayed == [set()]
    finally:
        server._writer = None
        server.close()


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
    marker_before_launch = session.active_marker_path.read_bytes()
    journal = session.session_dir / DurableDecisionAdapter.JOURNAL_DIR
    journal_before_launch = {
        str(path.relative_to(journal)): path.read_bytes()
        for path in journal.rglob("*")
        if path.is_file()
    }
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)

    path = bridge_socket_path(f"scarecrow-decision-only-{time.time_ns()}.sock")
    server = NativeBridgeServer(path, idle_timeout=2.0)
    pipeline_calls = []

    def unexpected_pipeline(*_args, **_kwargs):
        pipeline_calls.append(True)

    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline", unexpected_pipeline
    )
    assert server.runtime.state.value == "idle"
    assert server.runtime.capture.session is None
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
        client.settimeout(0.15)
        with pytest.raises(TimeoutError):
            recv_frame(client)
        client.settimeout(2.0)
        assert server.runtime.state.value == "idle"
        assert server.runtime.capture.session is None
        assert session.active_marker_path.read_bytes() == marker_before_launch
        assert {
            str(path.relative_to(journal)): path.read_bytes()
            for path in journal.rglob("*")
            if path.is_file()
        } == journal_before_launch

        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "recover",
                    "request_id": "recover-missing",
                    "payload": {"session_dir": "not-present"},
                }
            )
        )
        failed_recovery = recv_until(
            client, lambda frame: frame.get("request_id") == "recover-missing"
        )
        assert failed_recovery["ok"] is False
        with pytest.raises(TimeoutError):
            client.settimeout(0.15)
            recv_frame(client)
        client.settimeout(2.0)
        assert server.runtime.state.value == "idle"
        assert server.runtime.capture.session is None
        assert session.active_marker_path.read_bytes() == marker_before_launch
        assert {
            str(path.relative_to(journal)): path.read_bytes()
            for path in journal.rglob("*")
            if path.is_file()
        } == journal_before_launch

        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "recover",
                    "request_id": "recover-decision-only",
                    "payload": {"session_dir": session.session_dir.name},
                }
            )
        )
        frames = []
        while not any(frame.get("event") == "decision_request" for frame in frames):
            frames.append(recv_frame(client))
        recovery = next(
            frame
            for frame in frames
            if frame.get("request_id") == "recover-decision-only"
        )
        assert recovery["ok"] is True
        warning = next(frame for frame in frames if frame.get("event") == "warning")
        assert warning["payload"]["recovery"] is True
        assert "checkpoint is missing" in warning["payload"]["message"]
        decision = next(
            frame for frame in frames if frame.get("event") == "decision_request"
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
        assert pipeline_calls == []
        with pytest.raises(TimeoutError):
            client.settimeout(0.15)
            recv_frame(client)
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_heartbeat_keeps_an_idle_connection_alive_without_weakening_timeout() -> None:
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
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
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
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
    path = bridge_socket_path(f"scarecrow-owner-{time.time_ns()}.sock")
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
    path = bridge_socket_path(f"scarecrow-owner-reap-{time.time_ns()}.sock")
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
