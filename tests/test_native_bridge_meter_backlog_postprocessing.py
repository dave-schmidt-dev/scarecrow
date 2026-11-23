"""
Meter coalescing under backlog and postprocessing/relaunch continuity over the socket.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    _SocketWriter,
    decode_frame,
    encode_frame,
)
from scarecrow.native_runtime import (
    DecisionKind,
    DecisionRequest,
    DurableDecisionAdapter,
    EventName,
    RuntimeCoordinator,
)
from scarecrow.session import Session
from tests._native_bridge_support import (
    _BridgeCapture,
    bridge_socket_path,
    recv_frame,
    recv_until,
)
from tests.helpers import timeout_scale

# The decision is answered over a real socket by this test's own client, so the
# pipeline's wait and the client's receives only have to be finite; a loaded
# host must not turn a slow round trip into an unresolved decision.
_DECISION_WAIT = 30.0 * timeout_scale()


def test_socket_writer_coalesces_meter_after_bounded_fifo_backlog() -> None:
    class BlockedConnection:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.finished = threading.Event()
            self.frames: list[bytes] = []

        def sendall(self, frame: bytes) -> None:
            if not self.frames:
                self.started.set()
                if not self.release.wait(2.0):
                    raise OSError("test send was not released")
            self.frames.append(frame)
            if len(self.frames) == 5:
                self.finished.set()

    connection = BlockedConnection()
    writer = _SocketWriter(connection, capacity=3)  # type: ignore[arg-type]
    accepted_meters: list[bool] = []
    try:
        writer.start()
        assert writer.send({"kind": "control", "sequence": 0})
        assert connection.started.wait(1.0)

        for sequence in range(1, 4):
            assert writer.send({"kind": "control", "sequence": sequence})

        def send_meters() -> None:
            for sequence in range(50):
                accepted_meters.append(
                    writer.send(
                        {"event": EventName.METER.value, "sequence": sequence},
                        event_name=EventName.METER.value,
                    )
                )

        producer = threading.Thread(target=send_meters)
        producer.start()
        producer.join(timeout=1.0)
        assert not producer.is_alive(), "meter sends blocked behind socket I/O"
        assert all(accepted_meters)
        assert writer.queue.qsize() == writer.queue.maxsize == 3

        connection.release.set()
        assert connection.finished.wait(1.0)
        writer.close()

        frames = [decode_frame(frame) for frame in connection.frames]
        controls = [
            frame["sequence"] for frame in frames if frame.get("kind") == "control"
        ]
        meters = [
            frame["sequence"] for frame in frames if frame.get("event") == "meter"
        ]
        assert controls == [0, 1, 2, 3]
        assert meters == [49]
        assert frames[-1]["event"] == EventName.METER.value
    finally:
        connection.release.set()
        writer.close()


def test_socket_writer_services_latest_meter_during_backlog() -> None:
    class BackloggedConnection:
        def __init__(self) -> None:
            self.first_started = threading.Event()
            self.release_first = threading.Event()
            self.second_started = threading.Event()
            self.release_second = threading.Event()
            self.meter_sent = threading.Event()
            self.post_meter_control_started = threading.Event()
            self.release_post_meter_control = threading.Event()
            self.frames: list[bytes] = []

        def sendall(self, data: bytes) -> None:
            frame = decode_frame(data)
            if frame.get("sequence") == 0:
                self.first_started.set()
                assert self.release_first.wait(2.0)
            elif frame.get("sequence") == 1:
                self.second_started.set()
                assert self.release_second.wait(2.0)
            elif frame.get("sequence") == 16:
                self.post_meter_control_started.set()
                assert self.release_post_meter_control.wait(2.0)
            self.frames.append(data)
            if frame.get("event") == EventName.METER.value:
                self.meter_sent.set()

    connection = BackloggedConnection()
    writer = _SocketWriter(connection, capacity=32)  # type: ignore[arg-type]
    try:
        writer.start()
        assert writer.send({"kind": "control", "sequence": 0})
        assert connection.first_started.wait(1.0)

        for sequence in range(1, 17):
            assert writer.send({"kind": "control", "sequence": sequence})
        for sequence in range(8):
            assert writer.send(
                {"event": EventName.METER.value, "sequence": sequence},
                event_name=EventName.METER.value,
            )

        connection.release_first.set()
        assert connection.second_started.wait(1.0)
        for sequence in range(17, 21):
            assert writer.send({"kind": "control", "sequence": sequence})
        for sequence in range(8, 50):
            assert writer.send(
                {"event": EventName.METER.value, "sequence": sequence},
                event_name=EventName.METER.value,
            )

        connection.release_second.set()
        assert connection.meter_sent.wait(1.0)
        assert connection.post_meter_control_started.wait(1.0)
        frames = [decode_frame(frame) for frame in connection.frames]
        controls = [
            frame["sequence"] for frame in frames if frame.get("kind") == "control"
        ]
        meters = [
            frame["sequence"] for frame in frames if frame.get("event") == "meter"
        ]
        assert controls == list(range(16))
        assert meters == [49]
        assert frames[-1]["event"] == EventName.METER.value
        assert not writer.queue.empty()
    finally:
        connection.release_first.set()
        connection.release_second.set()
        connection.release_post_meter_control.set()
        writer.close()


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

    path = bridge_socket_path(f"scarecrow-quickstop-{time.time_ns()}.sock")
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


def test_bridge_hello_starts_saved_gap_recovery_without_manual_command(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    path = bridge_socket_path(f"scarecrow-auto-gap-{time.time_ns()}.sock")
    runtime = RuntimeCoordinator()
    candidate = threading.Event()
    recovered: list[str | None] = []
    monkeypatch.setattr(
        runtime,
        "capture",
        SimpleNamespace(
            session=None,
            saved_stt_gap_recovery_candidate=lambda: "synthetic-gap-session",
        ),
    )

    def recover(session_name: str | None = None) -> str:
        recovered.append(session_name)
        candidate.set()
        return "resumable"

    monkeypatch.setattr(runtime, "recover_postprocessing", recover)
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=1.0)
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
        assert candidate.wait(1.0)
        assert recovered == ["synthetic-gap-session"]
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
    path = bridge_socket_path(f"scarecrow-reconnect-{time.time_ns()}.sock")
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


@pytest.mark.parametrize("answer_before_waiter_return", [False, True])
def test_production_bridge_relaunch_recovers_and_resumes_exact_session(
    tmp_path: Path, monkeypatch, answer_before_waiter_return
) -> None:
    from types import SimpleNamespace

    from scarecrow import config as config_module
    from scarecrow.native_runtime import summary_admission, summary_versions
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
    marker_before_launch = session.active_marker_path.read_bytes()
    checkpoint_path = session.session_dir / ".native-pipeline.json"
    checkpoint_before_launch = checkpoint_path.read_bytes()
    journal = session.session_dir / DurableDecisionAdapter.JOURNAL_DIR

    def journal_contents() -> dict[str, bytes]:
        return {
            str(path.relative_to(journal)): path.read_bytes()
            for path in journal.rglob("*")
            if path.is_file()
        }

    journal_before_launch = journal_contents()
    # This test covers bridge relaunch and durable decision replay. The v1
    # checkpoint's production eligibility guard has its own recovery test.
    synthetic_selection = SimpleNamespace(
        asset=object(), receipt=object(), invalidated=False, load_verified=True
    )
    synthetic_job = SimpleNamespace(selection=synthetic_selection)
    monkeypatch.setattr(
        summary_admission,
        "capture_summary_job",
        lambda *_args, **_kwargs: synthetic_job,
    )
    monkeypatch.setattr(
        summary_admission, "persist_summary_job_snapshot", lambda *_args: None
    )
    monkeypatch.setattr(
        summary_admission,
        "qualify_summary_job",
        lambda job, _owner, **_kwargs: job,
    )
    monkeypatch.setattr(
        summary_versions,
        "prepare_pipeline_admission",
        lambda *_args, **_kwargs: object(),
    )

    pipeline_sessions = []

    def resumed_pipeline(_session, *, request_decision, **_kwargs):
        from scarecrow.session import session_is_live

        pipeline_sessions.append(_session.session_dir)
        assert session_is_live(_session.session_dir)
        # A recovered pipeline resumes the summary steps even when the
        # original stop was a quick stop.
        assert _kwargs.get("skip_summary") is False
        answer = request_decision(
            "task", "Review tasks", request_id="task-review", timeout=_DECISION_WAIT
        )
        if answer is None:
            raise RuntimeError("decision unresolved")
        return PostSessionResult()

    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline", resumed_pipeline
    )
    path = bridge_socket_path(f"scarecrow-relaunch-{time.time_ns()}.sock")
    server = NativeBridgeServer(path, idle_timeout=2.0)
    waiter_captured, answered = threading.Event(), threading.Event()
    if answer_before_waiter_return:
        adapter = server.runtime.decision_adapter
        original_handoff, original_resolve = (
            adapter.request_with_waiter,
            adapter.resolve,
        )

        def handoff(request):
            captured = original_handoff(request)
            waiter_captured.set()
            assert answered.wait(_DECISION_WAIT)
            return captured

        def resolve(result):
            ack = original_resolve(result)
            answered.set()
            return ack

        monkeypatch.setattr(adapter, "request_with_waiter", handoff)
        monkeypatch.setattr(adapter, "resolve", resolve)
    assert server.runtime.state.value == "idle"
    assert server.runtime.capture.session is None
    assert pipeline_sessions == []
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(_DECISION_WAIT)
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
        with pytest.raises(TimeoutError):
            client.settimeout(0.15)
            recv_frame(client)
        client.settimeout(_DECISION_WAIT)
        assert server.runtime.state.value == "idle"
        assert server.runtime.capture.session is None
        assert pipeline_sessions == []
        assert session.active_marker_path.read_bytes() == marker_before_launch
        assert checkpoint_path.read_bytes() == checkpoint_before_launch
        assert journal_contents() == journal_before_launch
        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "recover",
                    "request_id": "recover-selected-session",
                    "payload": {"session_dir": session.session_dir.name},
                }
            )
        )
        recovery = recv_until(
            client,
            lambda frame: frame.get("request_id") == "recover-selected-session",
        )
        assert recovery["ok"] is True
        request = recv_until(
            client, lambda frame: frame.get("event") == "decision_request"
        )
        assert request["payload"]["request_id"] == "task-review"
        if answer_before_waiter_return:
            assert waiter_captured.wait(_DECISION_WAIT)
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
        assert pipeline_sessions == [session.session_dir]
        assert not session.active_marker_path.exists()
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)
