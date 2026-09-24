"""Focused contracts for the supervised versioned native bridge."""

from __future__ import annotations

import ast
import json
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import scarecrow.native_bridge as native_bridge_module
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    BridgeProtocolError,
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
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session


@pytest.fixture
def short_socket_path() -> Iterator[Path]:
    """Provide a test-owned Unix socket path below macOS's length limit."""
    with tempfile.TemporaryDirectory(prefix="scb-", dir="/tmp") as directory:
        yield Path(directory) / "bridge.sock"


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


def test_slow_stop_keeps_heartbeat_alive_and_response_precedes_pipeline() -> None:
    class SlowStopCapture(_BridgeCapture):
        post_processing_pending = True

        def __init__(self) -> None:
            self.stop_started = threading.Event()
            self.allow_close = threading.Event()
            self.pipeline_started = threading.Event()

        def bind_runtime(self, runtime) -> None:
            self.runtime = runtime

        def stop(self):
            self.stop_started.set()
            assert self.allow_close.wait(1.0)
            return "durably-closed"

        def begin_postprocessing(self, callback) -> bool:
            self.pipeline_started.set()
            self.runtime.emit_status("pipeline-started")
            callback(True, None)
            return True

    path = Path("/tmp") / f"scarecrow-slow-stop-{time.time_ns()}.sock"
    capture = SlowStopCapture()
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=capture),
        handshake_timeout=1.0,
        idle_timeout=1.0,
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
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop"})
        )
        assert capture.stop_started.wait(0.5)

        client.sendall(encode_frame({"type": "heartbeat", "request_id": "during-stop"}))
        pong = recv_until(
            client,
            lambda frame: (
                frame.get("type") == "pong" and frame.get("request_id") == "during-stop"
            ),
        )
        assert pong["state"] == "processing"
        assert not capture.pipeline_started.is_set()

        capture.allow_close.set()
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop")
        assert stop["ok"] is True
        assert stop["payload"]["result"] == "durably-closed"
        pipeline = recv_until(
            client,
            lambda frame: (
                frame.get("event") == "status"
                and frame.get("payload", {}).get("message") == "pipeline-started"
            ),
        )
        assert pipeline["state"] == "processing"
        assert capture.pipeline_started.is_set()
    finally:
        capture.allow_close.set()
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_stop_in_flight_rejects_commands_and_decisions_but_pongs() -> None:
    class SlowCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.stop_started = threading.Event()
            self.allow_close = threading.Event()

        def stop(self):
            self.stop_started.set()
            assert self.allow_close.wait(1.0)
            return "closed"

    class DispatchSpy(RuntimeCoordinator):
        def __init__(self, capture) -> None:
            super().__init__(capture=capture)
            self.commands = []

        def dispatch(self, command):
            self.commands.append(command.get("command"))
            return super().dispatch(command)

    path = Path("/tmp") / f"scarecrow-concurrent-stop-{time.time_ns()}.sock"
    capture = SlowCapture()
    runtime = DispatchSpy(capture)
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=1.0)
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
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop"})
        )
        assert capture.stop_started.wait(0.5)

        client.sendall(
            encode_frame({"type": "command", "command": "pause", "request_id": "pause"})
            + encode_frame(
                {"type": "command", "command": "stop", "request_id": "duplicate"}
            )
            + encode_frame(
                {
                    "type": "decision",
                    "request_id": "decision",
                    "kind": "summary",
                    "value": "accept",
                }
            )
            + encode_frame({"type": "heartbeat", "request_id": "heartbeat"})
        )
        by_id = {}
        expected_ids = {"pause", "duplicate", "decision", "heartbeat"}
        while set(by_id) != expected_ids:
            frame = recv_frame(client)
            request_id = frame.get("request_id")
            if request_id in expected_ids:
                by_id[request_id] = frame
        assert by_id["pause"]["error_code"] == "busy"
        assert by_id["duplicate"]["error_code"] == "busy"
        assert by_id["decision"]["error_code"] == "busy"
        # A refusal carries no payload, so the client cannot tell what was
        # refused from its shape; it has to be told.
        assert by_id["pause"]["command"] == "pause"
        assert by_id["duplicate"]["command"] == "stop"
        assert by_id["decision"]["command"] == "decision"
        assert by_id["heartbeat"]["type"] == "pong"
        # The bridge admits ordinary commands through dispatch_operation;
        # only the dedicated stop-finalization path calls the synchronous
        # coordinator dispatch hook.
        assert runtime.commands == ["stop"]

        capture.allow_close.set()
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop")
        assert stop["ok"] is True
    finally:
        capture.allow_close.set()
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_closed_writer_cannot_authorize_postprocessing() -> None:
    class PendingCapture(_BridgeCapture):
        post_processing_pending = True

        def __init__(self) -> None:
            self.pipeline_started = False

        def begin_postprocessing(self, _callback) -> bool:
            self.pipeline_started = True
            return True

    local, peer = socket.socketpair()
    writer = _SocketWriter(local, capacity=1)
    writer.close()
    capture = PendingCapture()
    runtime = RuntimeCoordinator(capture=capture)
    runtime.dispatch({"type": "command", "command": "start", "request_id": "start"})
    server = NativeBridgeServer(runtime=runtime)
    try:
        server._stop_finalizing.set()
        server._finalize_stop(
            {"type": "command", "command": "stop", "request_id": "stop"},
            writer,
        )
        assert not capture.pipeline_started
        assert writer.queue.empty()
    finally:
        peer.close()
        local.close()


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
    while not server.stopped and time.monotonic() < deadline:
        time.sleep(0.01)

    assert not server.running
    assert server.stopped
    assert not path.exists()


def test_stop_is_stopping_until_close_completes_terminal_cleanup(
    short_socket_path: Path,
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    path = short_socket_path
    runtime = ShutdownSpy()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()

    server.stop()

    assert not server.running
    assert not server.stopped
    assert runtime.calls == 0
    assert path.exists()

    server.close()

    assert server.stopped
    assert runtime.calls == 1
    assert not path.exists()


def test_concurrent_close_has_one_teardown_owner_and_no_writer_left(
    short_socket_path: Path,
) -> None:
    class BlockingShutdown:
        def __init__(self) -> None:
            self.calls = 0
            self.entered = threading.Event()
            self.release = threading.Event()
            self.lock = threading.Lock()

        def shutdown(self) -> None:
            with self.lock:
                self.calls += 1
            self.entered.set()
            assert self.release.wait(1.0)

    path = short_socket_path
    runtime = BlockingShutdown()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()
    barrier = threading.Barrier(3)
    failures: list[BaseException] = []

    def close_from_client() -> None:
        try:
            barrier.wait()
            server.close()
        except BaseException as exc:  # pragma: no cover - assertion aid
            failures.append(exc)

    callers = [threading.Thread(target=close_from_client) for _ in range(2)]
    for caller in callers:
        caller.start()
    barrier.wait()
    assert runtime.entered.wait(0.5)
    runtime.release.set()
    for caller in callers:
        caller.join(timeout=1.0)

    assert not failures
    assert all(not caller.is_alive() for caller in callers)
    assert runtime.calls == 1
    assert server.stopped
    assert server._writer is None
    assert not path.exists()


def test_repeated_stop_and_close_are_idempotent(short_socket_path: Path) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    server.start()

    server.stop()
    server.stop()
    server.close()
    server.close()

    assert runtime.calls == 1
    assert server.stopped


def test_serve_forever_finally_owns_terminal_cleanup(short_socket_path: Path) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    path = short_socket_path
    runtime = ShutdownSpy()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    serving = threading.Thread(target=server.serve_forever)
    serving.start()
    deadline = time.monotonic() + 1.0
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)

    server.stop()
    serving.join(timeout=1.0)

    assert not serving.is_alive()
    assert runtime.calls == 1
    assert server.stopped
    assert not path.exists()


def test_unlink_failure_is_not_reported_as_fully_stopped(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    path = short_socket_path
    runtime = ShutdownSpy()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()
    original_unlink = Path.unlink
    attempts = 0

    def fail_once(target: Path, *args, **kwargs) -> None:
        nonlocal attempts
        if target == path and attempts == 0:
            attempts += 1
            raise PermissionError("endpoint is busy")
        original_unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_once)

    with pytest.raises(PermissionError, match="endpoint is busy"):
        server.close()

    assert runtime.calls == 1
    assert not server.stopped
    assert path.exists()

    server.close()

    assert server.stopped
    assert runtime.calls == 1
    assert not path.exists()


def test_writer_start_and_close_are_serialized_at_a_real_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local, remote = socket.socketpair()
    writer = _SocketWriter(local, capacity=1)
    start_entered = threading.Event()
    allow_start = threading.Event()
    close_returned = threading.Event()
    original_start = writer._thread.start

    def blocked_start() -> None:
        start_entered.set()
        assert allow_start.wait(1.0)
        original_start()

    monkeypatch.setattr(writer._thread, "start", blocked_start)
    starter = threading.Thread(target=writer.start)
    closer = threading.Thread(target=lambda: (writer.close(), close_returned.set()))
    starter.start()
    assert start_entered.wait(0.5)
    closer.start()
    assert not close_returned.wait(0.05)

    allow_start.set()
    starter.join(timeout=1.0)
    closer.join(timeout=1.0)
    try:
        assert close_returned.is_set()
        assert not writer._thread.is_alive()
    finally:
        local.close()
        remote.close()


def test_start_does_not_publish_socket_after_concurrent_close(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    bound = threading.Event()
    release_bind = threading.Event()
    original_chmod = native_bridge_module.os.chmod

    def pause_after_bind(path, mode) -> None:
        original_chmod(path, mode)
        if Path(path) == short_socket_path:
            bound.set()
            assert release_bind.wait(1.0)

    monkeypatch.setattr(native_bridge_module.os, "chmod", pause_after_bind)
    start_errors: list[BaseException] = []

    def start_server() -> None:
        try:
            server.start()
        except BaseException as exc:
            start_errors.append(exc)

    starter = threading.Thread(target=start_server)
    closer = threading.Thread(target=server.close)
    starter.start()
    assert bound.wait(0.5)
    closer.start()
    deadline = time.monotonic() + 0.5
    while server.running and time.monotonic() < deadline:
        time.sleep(0.005)
    release_bind.set()
    starter.join(timeout=1.0)
    closer.join(timeout=1.0)

    assert len(start_errors) == 1
    assert isinstance(start_errors[0], RuntimeError)
    assert not starter.is_alive()
    assert not closer.is_alive()
    assert server.stopped
    assert server._server is None
    assert runtime.calls == 1
    assert not short_socket_path.exists()


def test_concurrent_close_wait_is_bounded_and_eventually_retryable(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BlockingShutdown:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self.release = threading.Event()

        def shutdown(self) -> None:
            self.entered.set()
            assert self.release.wait(1.0)

    runtime = BlockingShutdown()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    server.start()
    monkeypatch.setattr(native_bridge_module, "SHUTDOWN_WAIT_TIMEOUT", 0.05)
    owner = threading.Thread(target=server.close)
    owner.start()
    assert runtime.entered.wait(0.5)

    with pytest.raises(TimeoutError, match="shutdown did not complete"):
        server.close()
    assert not server.stopped

    runtime.release.set()
    owner.join(timeout=1.0)
    server.close()
    assert not owner.is_alive()
    assert server.stopped


def test_failed_async_shutdown_thread_launch_resets_owner_state(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    class LifecycleWriter:
        on_writer_thread = True

        def runs_on_current_thread(self) -> bool:
            return self.on_writer_thread

        def close(self) -> None:
            return None

    class FailedThread:
        def start(self) -> None:
            raise RuntimeError("thread launch failed")

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    writer = LifecycleWriter()
    server._writer = writer  # type: ignore[assignment]
    real_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        if kwargs.get("name") == "scarecrow-bridge-close":
            return FailedThread()
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(threading, "Thread", thread_factory)
    with pytest.raises(RuntimeError, match="thread launch failed"):
        server.close()
    assert not server._shutdown_in_progress
    assert server._shutdown_owner is None
    assert not server.stopped

    monkeypatch.setattr(threading, "Thread", real_thread)
    writer.on_writer_thread = False
    server.close()
    assert runtime.calls == 1
    assert server.stopped


def test_connected_client_and_active_writer_are_cleared_by_close(
    short_socket_path: Path,
) -> None:
    class BlockingRuntime(RuntimeCoordinator):
        def __init__(self) -> None:
            super().__init__(capture=_BridgeCapture())
            self.entered = threading.Event()
            self.release = threading.Event()

        def shutdown(self) -> None:
            self.entered.set()
            assert self.release.wait(1.0)
            super().shutdown()

    runtime = BlockingRuntime()
    server = NativeBridgeServer(short_socket_path, runtime=runtime, idle_timeout=1.0)
    serving = threading.Thread(target=server.serve_forever)
    serving.start()
    deadline = time.monotonic() + 1.0
    while not short_socket_path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(1.0)
    closer: threading.Thread | None = None
    try:
        client.connect(str(short_socket_path))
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
        assert server._writer is not None
        closer = threading.Thread(target=server.close)
        closer.start()
        assert runtime.entered.wait(0.5)
        runtime.release.set()
        closer.join(timeout=1.0)
        serving.join(timeout=1.0)

        assert not closer.is_alive()
        assert not serving.is_alive()
        assert server.stopped
        assert server._connection is None
        assert server._writer is None
        assert not short_socket_path.exists()
    finally:
        runtime.release.set()
        try:
            client.close()
        finally:
            try:
                server.close()
            finally:
                if closer is not None:
                    closer.join(timeout=1.0)
                serving.join(timeout=1.0)


def test_writer_thread_can_trigger_asynchronous_terminal_cleanup(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    triggered = threading.Event()

    def close_from_writer(_writer: _SocketWriter) -> None:
        triggered.set()
        server.close()

    monkeypatch.setattr(_SocketWriter, "_run", close_from_writer)
    local, remote = socket.socketpair()
    writer = _SocketWriter(local, capacity=1)
    server._connection = local
    server._writer = writer
    writer.start()
    assert triggered.wait(0.5)
    deadline = time.monotonic() + 1.0
    while not server.stopped and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert server.stopped
        assert runtime.calls == 1
        assert server._writer is None
        assert server._connection is None
        assert not writer._thread.is_alive()
    finally:
        local.close()
        remote.close()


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


def test_response_frames_name_the_command_over_the_socket() -> None:
    """Correlation survives serialization, for successes and refusals alike.

    A client holding several in-flight requests needs more than
    ``request_id`` to route a reply into the right piece of UI -- it needs to
    know what kind of answer it is looking at, including when the answer is
    an error and carries no payload to infer it from.
    """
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
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"

        client.sendall(
            encode_frame({"type": "command", "command": "status", "request_id": "s1"})
        )
        ok = recv_until(client, lambda frame: frame.get("request_id") == "s1")
        assert ok["ok"] is True
        assert ok["command"] == "status"

        # Nothing is recording, so this one is refused -- and still named.
        client.sendall(
            encode_frame(
                {"type": "command", "command": "annotations", "request_id": "s2"}
            )
        )
        refused = recv_until(client, lambda frame: frame.get("request_id") == "s2")
        assert refused["ok"] is False
        assert refused["command"] == "annotations"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Bridge file logging (TASKS.md row 0a). The Mac app routes this process's
# stderr to FileHandle.nullDevice, so without a file handler the whole Python
# half of the app is silent — including which AEC failure branch fired, which
# is exactly what the attended --debug hardware gate has to read.
# ---------------------------------------------------------------------------


def test_supervisor_and_worker_log_to_separate_files() -> None:
    """One RotatingFileHandler per process; two on one path race on rotation."""
    worker = native_bridge_module._bridge_log_path(worker=True)
    supervisor = native_bridge_module._bridge_log_path(worker=False)
    assert worker != supervisor
    assert worker.parent == supervisor.parent
    assert worker.parent.name == ".logs"


def test_supervisor_logs_abnormal_worker_exit_and_restart_without_child_content(
    caplog,
) -> None:
    """The GUI discards child stdio, so lifecycle-only file logging is vital."""

    class ExitingWorker:
        def wait(self) -> int:
            return 23

    workers = [ExitingWorker(), ExitingWorker()]
    supervisor = native_bridge_module.BridgeSupervisor(
        ["bridge", "do-not-log-transcript"],
        max_restarts=1,
        backoff=0,
        process_factory=lambda *_args, **_kwargs: workers.pop(0),
    )

    with caplog.at_level("WARNING", logger="scarecrow.native_bridge"):
        assert supervisor.run() == 23

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "exit_status=23" in message and "restart_attempt=1" in message
        for message in messages
    )
    assert any("restart scheduled attempt=1" in message for message in messages)
    assert any("restart exhausted" in message for message in messages)
    assert all("do-not-log-transcript" not in message for message in messages)


def test_debug_is_requested_by_flag_or_environment(monkeypatch) -> None:
    """A GUI launch has no command line of its own, only the ambient env."""
    monkeypatch.delenv("SCARECROW_DEBUG", raising=False)
    assert native_bridge_module._debug_requested(False) is False
    assert native_bridge_module._debug_requested(True) is True
    for falsey in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("SCARECROW_DEBUG", falsey)
        assert native_bridge_module._debug_requested(False) is False, falsey
    monkeypatch.setenv("SCARECROW_DEBUG", "1")
    assert native_bridge_module._debug_requested(False) is True


def test_worker_command_propagates_debug() -> None:
    """The worker runs the capture code, so the flag has to reach it."""
    plain = native_bridge_module._worker_command(Path("/tmp/scarecrow.sock"))
    assert "--debug" not in plain
    debugged = native_bridge_module._worker_command(
        Path("/tmp/scarecrow.sock"), debug=True
    )
    assert debugged[-1] == "--debug"


def test_configure_bridge_logging_writes_warnings(tmp_path, monkeypatch) -> None:
    import logging

    log_path = tmp_path / ".logs" / "scarecrow-bridge.log"
    monkeypatch.setattr(
        native_bridge_module, "_bridge_log_path", lambda *, worker: log_path
    )
    previous = logging.root.handlers[:]
    previous_level = logging.root.level
    try:
        assert (
            native_bridge_module._configure_bridge_logging(worker=True, debug=False)
            == log_path
        )
        logging.getLogger("scarecrow.test").warning("aec branch marker")
        logging.getLogger("scarecrow.test").debug("verbose marker")
        for handler in logging.root.handlers:
            handler.flush()
        contents = log_path.read_text()
    finally:
        for handler in logging.root.handlers:
            handler.close()
        logging.root.handlers = previous
        logging.root.setLevel(previous_level)
    assert "aec branch marker" in contents
    assert "verbose marker" not in contents, "DEBUG is opt-in"
    assert oct(log_path.stat().st_mode)[-3:] == "600"


def test_configure_bridge_logging_survives_an_unwritable_location(
    tmp_path, monkeypatch
) -> None:
    """Losing diagnostics must never stop the bridge from serving."""
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("")
    monkeypatch.setattr(
        native_bridge_module,
        "_bridge_log_path",
        lambda *, worker: blocked / ".logs" / "scarecrow-bridge.log",
    )
    assert (
        native_bridge_module._configure_bridge_logging(worker=True, debug=False) is None
    )
