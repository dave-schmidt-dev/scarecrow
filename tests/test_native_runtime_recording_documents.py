"""Tests for native runtime archive recording document commands and bridge.

Verifies async dispatch, finite shutdown, queue isolation, and overload.
"""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
from pathlib import Path

from scarecrow.native_bridge.connection import ConnectionMixin
from scarecrow.native_bridge.writer import _SocketWriter
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)


def _seed_session(
    root: Path,
    session_id: str,
    entries_count: int = 5,
    summary: str = "Test summary",
) -> Path:
    sdir = root / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "session_start", "timestamp": "2026-10-01T10:00:00Z"},
    ] + [
        {
            "type": "transcript",
            "id": f"e{i}",
            "text": f"Transcript sentence number {i}.",
            "speaker": "SPEAKER_00",
            "elapsed": float(i),
        }
        for i in range(entries_count)
    ]
    (sdir / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    (sdir / "summary.md").write_text(summary, encoding="utf-8")
    (sdir / "audio.wav").write_bytes(b"RIFF" + b"\x00" * 100)
    return sdir


def test_native_runtime_archive_document_and_read(tmp_path: Path) -> None:
    session_id = "session_rt_doc_01"
    _seed_session(tmp_path, session_id, entries_count=4)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        cmd = RuntimeCommand(
            name=CommandName.RECORDING_DOCUMENT,
            request_id="req_doc_1",
            payload={"session_id": session_id},
        )
        resp = runtime.dispatch(cmd)
        assert resp.ok is True
        assert resp.command == CommandName.RECORDING_DOCUMENT.value
        assert resp.payload is not None
        assert resp.payload["session_id"] == session_id
        assert resp.payload["revision"] == 0
        assert len(resp.payload["entries"]) == 4
        assert resp.payload["recovered_intervals"] == []
        assert resp.payload["recovered_intervals_identity"] == {
            "state": "absent",
            "sha256": None,
        }

        cmd_read = RuntimeCommand(
            name=CommandName.RECORDING_READ,
            request_id="req_read_1",
            payload={"session_id": session_id},
        )
        resp_read = runtime.dispatch(cmd_read)
        assert resp_read.ok is True
        assert resp_read.command == CommandName.RECORDING_READ.value
        assert resp_read.payload["session_id"] == session_id
    finally:
        runtime.shutdown()


def test_recovered_intervals_page_separately_with_repeated_sidecar_identity(
    tmp_path: Path,
) -> None:
    from scarecrow import gap_fills
    from scarecrow.batch_jobs.dropped_intervals import SIDECAR_NAME

    session_id = "session_recovered_pages"
    session = _seed_session(tmp_path, session_id, entries_count=0)
    (session / SIDECAR_NAME).write_text('{"schema":"scarecrow.stt_gaps.v2"}')
    gaps_sha = gap_fills.gaps_digest(session)
    assert gaps_sha is not None
    gap_fills.write_rows(
        session,
        [
            {
                "schema": gap_fills.SCHEMA,
                "interval_id": f"gap-{index}",
                "gaps_sha256": gaps_sha,
                "source": "sys",
                "start_s": float(index * 10 + 1),
                "duration_s": 2.0,
                "status": gap_fills.FILLED,
                "text": "Recovered " + str(index) + " " + "word " * 1500,
                "ranges": [],
                "provenance": {"kind": "after_stop_stt"},
            }
            for index in range(3)
        ],
    )
    expected_sha = hashlib.sha256(
        (session / gap_fills.SIDECAR_NAME).read_bytes()
    ).hexdigest()

    from scarecrow.native_bridge import BRIDGE_PROTOCOL, encode_frame

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    pages = []
    frame_sizes = []
    cursor = 0
    try:
        while True:
            payload = {
                "session_id": session_id,
                "cursor": cursor,
                "byte_budget": 14_000,
            }
            if pages:
                payload["expected_revision"] = pages[0]["revision"]
                payload["expected_source_sha256"] = pages[0]["source_sha256"]
            response = runtime.dispatch(
                RuntimeCommand(
                    name=CommandName.RECORDING_DOCUMENT,
                    request_id=f"req_recovered_{cursor}",
                    payload=payload,
                )
            )
            assert response.ok, response.error
            frame_sizes.append(
                len(
                    encode_frame(
                        {"protocol": BRIDGE_PROTOCOL, **response.to_message()},
                        max_bytes=256 * 1024,
                    )
                )
            )
            pages.append(response.payload)
            if not response.payload["has_more"]:
                break
            cursor = response.payload["next_cursor"]
        assert len(pages) > 1
        assert all(
            page["recovered_intervals_identity"]
            == {"state": "present", "sha256": expected_sha}
            for page in pages
        )
        recovered = [row for page in pages for row in page["recovered_intervals"]]
        assert [row["interval_id"] for row in recovered] == [
            "gap-0",
            "gap-1",
            "gap-2",
        ]
        assert all(len(page["recovered_intervals"]) <= 1 for page in pages)
        assert all(len(json.dumps(page).encode()) <= 14_000 for page in pages)
        assert all(size <= 14_000 for size in frame_sizes)
        assert all(page["entries"] == [] for page in pages)
    finally:
        runtime.shutdown()


def test_native_runtime_archive_edit_and_undo(tmp_path: Path) -> None:
    session_id = "session_rt_edit_01"
    _seed_session(tmp_path, session_id, entries_count=3)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        doc_resp = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_DOCUMENT,
                request_id="req_1",
                payload={"session_id": session_id},
            )
        )
        entry0 = doc_resp.payload["entries"][0]
        source_sha = doc_resp.payload["source_sha256"]

        edit_payload = {
            "session_id": session_id,
            "mutation_id": "mut_rt_1",
            "expected_revision": 0,
            "expected_source_sha256": source_sha,
            "edits": [
                {
                    "entry_id": entry0["entry_id"],
                    "expected_digest": entry0["source_digest"],
                    "text": "Corrected sentence zero.",
                }
            ],
        }
        edit_resp = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_EDIT,
                request_id="req_edit_1",
                payload=edit_payload,
            )
        )
        assert edit_resp.ok is True
        assert edit_resp.command == CommandName.RECORDING_EDIT.value
        assert edit_resp.payload["revision"] == 1
        assert edit_resp.payload["mutation_id"] == "mut_rt_1"

        undo_payload = {
            "session_id": session_id,
            "mutation_id": "mut_undo_1",
            "expected_revision": 1,
            "expected_source_sha256": source_sha,
        }
        undo_resp = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_UNDO,
                request_id="req_undo_1",
                payload=undo_payload,
            )
        )
        assert undo_resp.ok is True
        assert undo_resp.command == CommandName.RECORDING_UNDO.value
        assert undo_resp.payload["revision"] == 2
    finally:
        runtime.shutdown()


def test_native_runtime_archive_search(tmp_path: Path) -> None:
    _seed_session(tmp_path, "session_alpha", summary="Alpha summary mentions avocados.")
    _seed_session(
        tmp_path, "session_beta", summary="Beta summary mentions blueberries."
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        cmd_search = RuntimeCommand(
            name=CommandName.RECORDING_SEARCH,
            request_id="req_search_1",
            payload={"query": "sentence", "batch_size": 5},
        )
        resp = runtime.dispatch(cmd_search)
        assert resp.ok is True
        assert resp.command == CommandName.RECORDING_SEARCH.value
        assert len(resp.payload["results"]) >= 1
    finally:
        runtime.shutdown()


def test_archive_error_isolation_preserves_runtime_state(tmp_path: Path) -> None:
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        assert runtime.state == RuntimeState.IDLE

        bad_cmd = RuntimeCommand(
            name=CommandName.RECORDING_DOCUMENT,
            request_id="bad_req_1",
            payload={"session_id": "nonexistent_session"},
        )
        resp = runtime.dispatch(bad_cmd)
        assert resp.ok is False
        assert resp.error is not None
        assert runtime.state == RuntimeState.IDLE

        traversal_cmd = RuntimeCommand(
            name=CommandName.RECORDING_DOCUMENT,
            request_id="bad_req_2",
            payload={"session_id": "../../etc"},
        )
        resp2 = runtime.dispatch(traversal_cmd)
        assert resp2.ok is False
        assert runtime.state == RuntimeState.IDLE
    finally:
        runtime.shutdown()


def test_async_archive_dispatch_operation_token_and_timestamps(tmp_path: Path) -> None:
    session_id = "session_async_01"
    _seed_session(tmp_path, session_id, entries_count=5)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        start_mono = time.monotonic()
        cmd = RuntimeCommand(
            name=CommandName.RECORDING_DOCUMENT,
            request_id="req_async_1",
            payload={"session_id": session_id},
        )

        completed_events: list[object] = []
        handle = runtime.dispatch_operation(
            cmd,
            operation_id="op_async_1",
            deadline=10.0,
            on_complete=lambda outcome: completed_events.append(outcome),
        )

        assert handle.token.admitted_at >= start_mono
        assert handle.token.deadline > handle.token.admitted_at

        outcome = handle.wait(timeout=5.0)
        assert outcome.ok is True
        assert outcome.admitted_at >= start_mono
        assert outcome.completed_at >= outcome.admitted_at
        assert len(completed_events) == 1
    finally:
        runtime.shutdown()


def test_archive_queue_admission_without_capture_eviction() -> None:
    sock1, sock2 = socket.socketpair()
    try:
        writer = _SocketWriter(sock1, capacity=3, archive_capacity=2)
        writer.start()

        # Enqueue archive frames up to archive capacity
        assert writer.send({"type": "archive", "id": 1}, is_archive=True) is True
        assert writer.send({"type": "archive", "id": 2}, is_archive=True) is True

        # Third archive frame exceeds archive capacity -> rejected
        # without touching control queue
        assert writer.send({"type": "archive", "id": 3}, is_archive=True) is False

        # Enqueue capture frames on control queue -> succeeds
        assert writer.send({"type": "capture", "id": 1}, is_archive=False) is True
        assert writer.send({"type": "capture", "id": 2}, is_archive=False) is True
    finally:
        writer.close()
        sock1.close()
        sock2.close()


def test_safe_send_overload_response_and_receipt_preservation(tmp_path: Path) -> None:
    sock1, sock2 = socket.socketpair()
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        writer = _SocketWriter(sock1, capacity=10, archive_capacity=1)
        # Leave the writer stopped so queue admission is deterministic.

        # Mock connection helper with ConnectionMixin
        class DummyConn(ConnectionMixin):
            def __init__(self, rt, wr):
                self.runtime = rt
                self._writer = wr
                self._shutdown_condition = threading.Condition()
                self._version = 1

        conn = DummyConn(runtime, writer)

        # Fill archive queue
        assert writer.send({"command": "read", "id": 0}, is_archive=True) is True

        # Now _safe_send a non-committed archive query -> overload response
        # sent over control queue
        query_msg = {
            "request_id": "req_query_overload",
            "command": CommandName.RECORDING_DOCUMENT.value,
            "ok": True,
            "payload": {},
        }
        sent = conn._safe_send(query_msg, is_archive=True)
        assert sent is True
        assert writer.queue.empty()
        busy = json.loads(writer.archive_control_queue.get_nowait())
        assert busy["request_id"] == "req_query_overload"
        assert busy["error_code"] == "busy"

        # Permanent error categories must survive a saturated archive data queue.
        rejected = {
            "request_id": "permanent-rejection",
            "command": "recording_edit",
            "ok": False,
            "error_code": "document_capacity",
            "error": "full",
        }
        assert conn._safe_send(rejected, is_archive=True)
        preserved_error = json.loads(writer.archive_control_queue.get_nowait())
        assert preserved_error["error_code"] == "document_capacity"
        assert writer.queue.empty()

        # Now _safe_send a committed edit receipt -> preserved and sent over
        # control queue
        receipt_msg = {
            "request_id": "req_receipt_preserve",
            "command": CommandName.RECORDING_EDIT.value,
            "ok": True,
            "payload": {"mutation_id": "m1", "revision": 1},
        }
        sent_receipt = conn._safe_send(receipt_msg, is_archive=True)
        # Archive queue was full, but receipt delivered on control queue:
        assert sent_receipt is True
        assert writer.queue.empty()
        preserved = json.loads(writer.archive_control_queue.get_nowait())
        assert preserved["payload"]["mutation_id"] == "m1"
    finally:
        writer.close()
        runtime.shutdown()
        sock1.close()
        sock2.close()


def test_finite_shutdown_drain_does_not_block_indefinitely(tmp_path: Path) -> None:
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        t0 = time.monotonic()
        runtime.shutdown_recording_documents(wait_timeout=0.1)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0

        # Further admissions rejected visibly with SHUTTING_DOWN
        cmd = RuntimeCommand(
            name=CommandName.RECORDING_DOCUMENT,
            request_id="post_shut_1",
            payload={"session_id": "any"},
        )
        resp = runtime.dispatch(cmd)
        assert resp.ok is False
        assert resp.error_code == RuntimeErrorCode.SHUTTING_DOWN
    finally:
        runtime.shutdown()


def test_socket_archive_during_capture_stop_and_heartbeat(tmp_path: Path) -> None:
    import os
    import tempfile

    from scarecrow.native_bridge import (
        BRIDGE_PROTOCOL,
        NativeBridgeServer,
        encode_frame,
    )
    from tests._native_bridge_support import _BridgeCapture, recv_frame, recv_until

    class SlowCapture(_BridgeCapture):
        started = threading.Event()
        release = threading.Event()

        def stop(self):
            self.started.set()
            assert self.release.wait(3)
            return "closed"

    _seed_session(tmp_path, "archive")
    capture = SlowCapture()
    runtime = RuntimeCoordinator(capture=capture, recordings_root=tmp_path)
    with tempfile.TemporaryDirectory(
        prefix="sc-a-", dir=os.environ.get("TMPDIR")
    ) as scratch:
        path = Path(scratch) / "s"
        server = NativeBridgeServer(path, runtime=runtime, idle_timeout=2)
        server.start()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(2)
        try:
            client.connect(str(path))
            client.sendall(
                encode_frame(
                    {"protocol": BRIDGE_PROTOCOL, "versions": [1], "type": "hello"}
                )
            )
            assert recv_frame(client)["type"] == "hello_ack"
            client.sendall(
                encode_frame(
                    {"type": "command", "command": "start", "request_id": "start"}
                )
            )
            assert recv_until(client, lambda f: f.get("request_id") == "start")["ok"]
            client.sendall(
                encode_frame(
                    {
                        "type": "command",
                        "command": "recording_document",
                        "request_id": "live",
                        "payload": {"session_id": "archive"},
                    }
                )
            )
            assert recv_until(client, lambda f: f.get("request_id") == "live")["ok"]
            client.sendall(
                encode_frame(
                    {"type": "command", "command": "stop", "request_id": "stop"}
                )
            )
            assert capture.started.wait(1)
            client.sendall(
                encode_frame(
                    {
                        "type": "command",
                        "command": "recording_document",
                        "request_id": "stopping",
                        "payload": {"session_id": "archive"},
                    }
                )
            )
            client.sendall(encode_frame({"type": "heartbeat", "request_id": "beat"}))
            received = {}
            while len(received) < 2:
                frame = recv_frame(client)
                if frame.get("request_id") in {"stopping", "beat"}:
                    received[frame["request_id"]] = frame
            assert received["stopping"]["ok"]
            assert received["beat"]["type"] == "pong"
            capture.release.set()
            assert recv_until(client, lambda f: f.get("request_id") == "stop")["ok"]
        finally:
            capture.release.set()
            client.close()
            server.close()
            worker.join(timeout=2)
    assert not worker.is_alive()


def test_archive_admission_rejections_preserve_command_request_id_and_archive_queue(
    tmp_path,
):
    """Rejected admissions still resolve document awaiters on protected queues."""
    from scarecrow.runtime_protocol import RuntimeResponse

    sock1, sock2 = socket.socketpair()
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    writer = _SocketWriter(sock1, capacity=1, archive_capacity=4)

    class Connection(ConnectionMixin):
        def __init__(self):
            self.runtime = runtime
            self._writer = writer
            self._shutdown_condition = threading.Condition()
            self._version = 1

    conn = Connection()
    try:
        assert writer.send({"capture": "retained"})
        for rejecting, expected in (("full", "busy"), ("shutdown", "shutting_down")):
            runtime._archive_pending = (
                runtime._archive_max_pending if rejecting == "full" else 0
            )
            runtime._archive_shutting_down = rejecting == "shutdown"
            handle = runtime.dispatch_operation(
                RuntimeCommand(
                    CommandName.RECORDING_EDIT, f"transport-{rejecting}", {}
                ),
                operation_id=f"operation-{rejecting}",
                on_complete=conn._send_operation_outcome,
            )
            outcome = handle.wait(timeout=0.2)
            assert isinstance(outcome.response, RuntimeResponse)
            assert outcome.response.request_id == f"transport-{rejecting}"
            assert outcome.response.command == "recording_edit"
            message = json.loads(writer.archive_queue.get_nowait())
            assert message["request_id"] == f"transport-{rejecting}"
            assert message["command"] == "recording_edit"
            assert message["error_code"] == expected
            assert writer.queue.qsize() == 1
        assert json.loads(writer.queue.get_nowait()) == {"capture": "retained"}
    finally:
        runtime._archive_pending = 0
        runtime.shutdown()
        writer.close()
        sock1.close()
        sock2.close()


def test_unknown_command_rejects_without_start_lifecycle_admission(tmp_path):
    """Old peers receive a correlated error without touching capture operations."""
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        runtime.lifecycle.dispatch_operation = lambda *args, **kwargs: (
            _ for _ in ()
        ).throw(AssertionError("protocol errors must not enter capture lifecycle"))
        response = (
            runtime.dispatch_operation(
                {
                    "command": "unknown_document_command",
                    "request_id": "original-request",
                }
            )
            .wait(timeout=0.2)
            .response
        )
        assert response.request_id == "original-request"
        assert response.command == "unknown_document_command"
        assert response.error_code == RuntimeErrorCode.INVALID_COMMAND
    finally:
        runtime.shutdown()


def test_shutdown_durable_closes_capture_before_blocked_archive_drain(tmp_path):
    from tests._native_bridge_support import _BridgeCapture

    closed = threading.Event()
    worker_started = threading.Event()
    release_worker = threading.Event()

    class Capture(_BridgeCapture):
        def durable_close(self):
            closed.set()

    runtime = RuntimeCoordinator(capture=Capture(), recordings_root=tmp_path)
    assert runtime.dispatch(RuntimeCommand(CommandName.START, "start", {})).ok

    def blocked():
        worker_started.set()
        release_worker.wait(2)

    runtime._archive_executor.submit(blocked)
    assert worker_started.wait(0.5)
    shutdown = threading.Thread(target=runtime.shutdown)
    shutdown.start()
    try:
        assert closed.wait(0.5), "capture close must precede archive worker drain"
        assert runtime._archive_shutting_down
        assert shutdown.is_alive(), "test worker must still be blocking archive drain"
        response = (
            runtime.dispatch_operation(
                RuntimeCommand(CommandName.RECORDING_DOCUMENT, "late-request", {})
            )
            .wait(timeout=0.2)
            .response
        )
        assert response.error_code == RuntimeErrorCode.SHUTTING_DOWN
    finally:
        release_worker.set()
        shutdown.join(timeout=2)
        assert not shutdown.is_alive()


def test_bounded_archive_worker_saturation_rejects_and_capture_heartbeat_continues(
    tmp_path,
):
    """Real occupied workers hit the admission bound without capture contention."""
    from scarecrow.runtime_protocol import RuntimeResponse

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    release = threading.Event()
    workers_started = threading.Barrier(3)
    runtime._archive_max_pending = 2

    def blocked(command):
        workers_started.wait(timeout=1)
        release.wait(2)
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload={},
            command=command.name.value,
        )

    runtime.dispatch_archive_command = blocked
    try:
        handles = [
            runtime.dispatch_operation(
                RuntimeCommand(CommandName.RECORDING_DOCUMENT, f"worker-{i}", {})
            )
            for i in range(2)
        ]
        workers_started.wait(timeout=1)
        rejected = (
            runtime.dispatch_operation(
                RuntimeCommand(CommandName.RECORDING_EDIT, "full-request", {}),
                operation_id="different-operation",
            )
            .wait(timeout=0.2)
            .response
        )
        assert rejected.error_code == RuntimeErrorCode.BUSY
        assert rejected.request_id == "full-request"
        assert rejected.command == "recording_edit"
        assert runtime._archive_pending == 2
        heartbeat = runtime.dispatch(RuntimeCommand(CommandName.HEARTBEAT, "hb", {}))
        assert heartbeat.ok
        release.set()
        assert all(handle.wait(timeout=1).ok for handle in handles)
    finally:
        release.set()
        runtime.shutdown()


def test_edit_and_undo_invalid_source_guard_types_are_validation_failures(tmp_path):
    from tests._native_bridge_support import _BridgeCapture

    session_id = "guard-types"
    session_dir = _seed_session(tmp_path, session_id)
    runtime = RuntimeCoordinator(capture=_BridgeCapture(), recordings_root=tmp_path)
    try:
        assert runtime.dispatch(RuntimeCommand(CommandName.START, "start", {})).ok
        for name in (CommandName.RECORDING_EDIT, CommandName.RECORDING_UNDO):
            for index, source_guard in enumerate((None, 7, [])):
                request_id = f"{name.value}-{index}"
                response = runtime.dispatch(
                    RuntimeCommand(
                        name,
                        request_id,
                        {
                            "session_id": session_id,
                            "mutation_id": f"mutation-{index}",
                            "expected_revision": 0,
                            "expected_source_sha256": source_guard,
                            "edits": [{"entry_id": "e0", "text": "must not write"}],
                        },
                    )
                )
                assert not response.ok
                assert response.request_id == request_id
                assert response.command == name.value
                assert response.error_code == RuntimeErrorCode.DOCUMENT_VALIDATION
                assert runtime.state == RuntimeState.RECORDING
                assert not (session_dir / "recording_document.json").exists()
                assert runtime.dispatch(
                    RuntimeCommand(CommandName.HEARTBEAT, "hb", {})
                ).ok
    finally:
        runtime.shutdown()


def test_immediate_outcome_callback_failure_does_not_escape_or_lose_response(
    tmp_path, caplog
):
    """Disconnected response consumers cannot throw out terminal handles."""
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    original_submit = runtime._archive_executor.submit
    callbacks = []

    def callback(outcome):
        callbacks.append(outcome)
        raise ConnectionError("response consumer disconnected")

    def rejected_submit(_callback):
        raise RuntimeError("archive executor queue full")

    try:
        for mode, code in (
            ("invalid", RuntimeErrorCode.INVALID_COMMAND),
            ("shutdown", RuntimeErrorCode.SHUTTING_DOWN),
            ("busy", RuntimeErrorCode.BUSY),
            ("executor", RuntimeErrorCode.BUSY),
        ):
            runtime._archive_shutting_down = mode == "shutdown"
            runtime._archive_pending = (
                runtime._archive_max_pending if mode == "busy" else 0
            )
            runtime._archive_executor.submit = (
                rejected_submit if mode == "executor" else original_submit
            )
            command = (
                {"command": "unknown", "request_id": mode}
                if mode == "invalid"
                else RuntimeCommand(CommandName.RECORDING_DOCUMENT, mode, {})
            )
            handle = runtime.dispatch_operation(command, on_complete=callback)
            outcome = handle.wait(timeout=0.2)
            assert outcome is callbacks[-1]
            assert outcome.response.request_id == mode
            assert outcome.response.error_code == code
            assert not outcome.ok
            assert runtime.state == RuntimeState.IDLE
        assert len(callbacks) == 4
        assert (
            sum(
                record.message == "runtime on_complete failed"
                for record in caplog.records
            )
            == 4
        )
    finally:
        runtime._archive_pending = 0
        runtime._archive_executor.submit = original_submit
        runtime.shutdown()
