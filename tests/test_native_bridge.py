"""Focused contracts for the supervised versioned native bridge."""

from __future__ import annotations

import ast
import json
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
    DecisionKind,
    DecisionRequest,
    DurableDecisionAdapter,
    EventName,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session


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


def test_stop_response_precedes_decision_and_pipeline_finished_on_same_socket() -> None:
    class PipelineCapture(_BridgeCapture):
        post_processing_pending = True

        def bind_runtime(self, runtime) -> None:
            self.runtime = runtime

        def begin_postprocessing(self, callback) -> bool:
            def run() -> None:
                result = self.runtime.request_summary_decision(
                    "Review summary", options=("accept",), timeout=1.0
                )
                callback(result is not None, None if result is not None else "timeout")

            threading.Thread(target=run, daemon=True).start()
            return True

    path = Path("/tmp") / f"scarecrow-pipeline-{time.time_ns()}.sock"
    runtime = RuntimeCoordinator(capture=PipelineCapture())
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=2.0)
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
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop"})
        )
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop")
        assert stop["state"] == "processing"
        decision = recv_until(
            client, lambda frame: frame.get("event") == "decision_request"
        )
        client.sendall(
            encode_frame(
                {
                    "type": "decision",
                    "request_id": decision["payload"]["request_id"],
                    "kind": "summary",
                    "value": "accept",
                }
            )
        )
        ack = recv_until(
            client,
            lambda frame: frame.get("request_id") == decision["payload"]["request_id"],
        )
        assert ack["ok"] is True
        finished = recv_until(
            client, lambda frame: frame.get("event") == "pipeline_finished"
        )
        assert finished["state"] == "stopped"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_stop_without_summary_starts_postprocessing_over_the_socket() -> None:
    """Regression: the bridge started the prepared pipeline only after a plain
    ``stop``; ``stop_without_summary`` left the session in PROCESSING until the
    next reconnect replayed ``start_pending_postprocessing``."""

    class QuickStopCapture(_BridgeCapture):
        post_processing_pending = True
        skip_summary = False

        def begin_postprocessing(self, callback) -> bool:
            skipped = self.skip_summary

            def run() -> None:
                callback(True, None, skipped)

            threading.Thread(target=run, daemon=True).start()
            return True

    path = Path("/tmp") / f"scarecrow-quickstop-{time.time_ns()}.sock"
    runtime = RuntimeCoordinator(capture=QuickStopCapture())
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=2.0)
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
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "stop_without_summary",
                    "request_id": "quick",
                }
            )
        )
        stop = recv_until(client, lambda frame: frame.get("request_id") == "quick")
        assert stop["ok"] is True and stop["state"] == "processing"
        finished = recv_until(
            client, lambda frame: frame.get("event") == "pipeline_finished"
        )
        assert finished["state"] == "stopped"
        assert finished["payload"]["summary_skipped"] is True
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_reconnect_replays_one_unresolved_request_without_buffer_duplicate(
    tmp_path: Path,
) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("reconnect-id", DecisionKind.TASK, "Review tasks")
    adapter.request(request)
    runtime = RuntimeCoordinator(decision_adapter=adapter)
    runtime._emit(EventName.DECISION_REQUEST, **request.to_payload())
    path = Path("/tmp") / f"scarecrow-reconnect-{time.time_ns()}.sock"
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=1.0)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for _attempt in range(2):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(0.15)
            client.connect(str(path))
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
            event = recv_frame(client)
            assert event["event"] == "decision_request"
            assert event["payload"]["request_id"] == "reconnect-id"
            with pytest.raises(TimeoutError):
                recv_frame(client)
            client.close()
            time.sleep(0.05)
    finally:
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_production_bridge_relaunch_recovers_and_resumes_exact_session(
    tmp_path: Path, monkeypatch
) -> None:
    from scarecrow import config as config_module
    from scarecrow.pipeline import PostSessionResult

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    session.finalize()
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")
    checkpoint = {
        "version": 1,
        "completed": ["compress", "diarize", "speaker_review", "summarize"],
        "n_segments": 1,
        "sys_audio_enabled": False,
        "skip_summary": True,
    }
    (session.session_dir / ".native-pipeline.json").write_text(
        json.dumps(checkpoint), encoding="utf-8"
    )
    adapter = DurableDecisionAdapter()
    adapter.bind_session(session.session_dir)
    adapter.request(DecisionRequest("task-review", DecisionKind.TASK, "Review tasks"))
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)

    def resumed_pipeline(_session, *, request_decision, **_kwargs):
        from scarecrow.session import session_is_live

        assert session_is_live(_session.session_dir)
        # A recovered pipeline resumes the summary steps even when the
        # original stop was a quick stop.
        assert _kwargs.get("skip_summary") is False
        answer = request_decision(
            "task", "Review tasks", request_id="task-review", timeout=1.0
        )
        if answer is None:
            raise RuntimeError("decision unresolved")
        return PostSessionResult()

    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline", resumed_pipeline
    )
    path = Path("/tmp") / f"scarecrow-relaunch-{time.time_ns()}.sock"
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
        request = recv_until(
            client, lambda frame: frame.get("event") == "decision_request"
        )
        assert request["payload"]["request_id"] == "task-review"
        client.sendall(
            encode_frame(
                {
                    "type": "decision",
                    "request_id": "task-review",
                    "kind": "task",
                    "value": "accept",
                }
            )
        )
        assert recv_until(
            client, lambda frame: frame.get("request_id") == "task-review"
        )["ok"]
        finished = recv_until(
            client, lambda frame: frame.get("event") == "pipeline_finished"
        )
        assert finished["payload"]["success"] is True
        assert server.runtime.state.value == "stopped"
        assert not session.active_marker_path.exists()
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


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
    while server.running and time.monotonic() < deadline:
        time.sleep(0.01)

    assert not server.running
    assert not path.exists()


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


def test_production_bridge_constructs_switch_capable_capture_owner(tmp_path) -> None:
    server = NativeBridgeServer(tmp_path / "bridge.sock")
    capture = server.runtime.capture
    assert isinstance(capture, ScarecrowHeadlessCaptureOwner)
    assert capture._input_switcher.__self__ is capture
    assert capture._input_switcher.__name__ == "_prepare_input_switch"
