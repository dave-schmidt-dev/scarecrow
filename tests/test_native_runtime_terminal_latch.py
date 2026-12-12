"""
Terminal-outcome latch reset, replay, and idempotent teardown across headless sessions.
"""

from __future__ import annotations

import socket
import threading
import time

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_bridge.writer import _SocketWriter
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.runtime_protocol import RuntimeErrorCode
from tests._native_bridge_support import (
    _BridgeCapture,
    recv_frame,
    recv_until,
)
from tests._native_runtime_support import (
    FakeCapture,
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    command,
)

# Per-session terminal latches (review R2)


def test_terminal_latches_reset_between_headless_capture_sessions(tmp_path) -> None:
    class _CountingRecorder(_HeadlessResource):
        def __init__(self) -> None:
            super().__init__()
            self.stop_calls = 0

        def stop(self) -> None:
            self.stop_calls += 1
            super().stop()

    class _NoPostprocessingOwner(ScarecrowHeadlessCaptureOwner):
        @property
        def post_processing_pending(self) -> bool:
            return False

    sessions: list[_HeadlessSession] = []
    recorders: list[_CountingRecorder] = []

    def session_factory(**_kwargs) -> _HeadlessSession:
        root = tmp_path / f"recording-{len(sessions)}"
        root.mkdir()
        session = _HeadlessSession(root)
        sessions.append(session)
        return session

    def recorder_factory(**_kwargs) -> _CountingRecorder:
        recorder = _CountingRecorder()
        recorders.append(recorder)
        return recorder

    owner = _NoPostprocessingOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=session_factory,
        recorder_factory=recorder_factory,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)

    assert runtime.dispatch(command("start", "start-1")).ok
    first_stop = runtime.dispatch(command("stop", "stop-1"))
    assert first_stop.ok
    assert runtime.dispatch(command("start", "start-2")).ok
    second_stop = runtime.dispatch(command("stop", "stop-2"))
    assert second_stop.ok
    runtime.shutdown()

    assert sum(recorder.stop_calls for recorder in recorders) == 2
    assert [first_stop.request_id, second_stop.request_id] == ["stop-1", "stop-2"]
    assert all(session.finalized for session in sessions)
    assert runtime.state is RuntimeState.STOPPED


def test_repeated_stop_replays_the_recorded_terminal_outcome() -> None:
    class BlockingStopCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.stop_started = threading.Event()
            self.allow_stop = threading.Event()

        def stop(self) -> object:
            self.calls.append(("stop", None))
            self.stop_started.set()
            assert self.allow_stop.wait(timeout=1.0)
            return "closed"

    capture = BlockingStopCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok

    first = coordinator.dispatch_operation(command("stop", "stop-1"))
    assert capture.stop_started.wait(timeout=1.0)
    replayed: list = []
    second = coordinator.dispatch_operation(
        command("stop", "stop-2"), on_complete=replayed.append
    )
    capture.allow_stop.set()
    outcome = first.wait(timeout=1.0)

    assert second is first
    assert replayed[0].operation_id == outcome.operation_id
    assert replayed[0].response.request_id == "stop-2"
    assert [name for name, _payload in capture.calls].count("stop") == 1


def test_synchronous_terminal_replay_readdresses_the_response() -> None:
    capture = FakeCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok

    first = coordinator.dispatch(command("stop", "stop-1"))
    replayed = coordinator.dispatch(command("stop", "stop-2"))

    assert first.request_id == "stop-1"
    assert replayed.request_id == "stop-2"
    assert [name for name, _payload in capture.calls].count("stop") == 1


def test_stop_retry_can_change_transport_operation_id() -> None:
    capture = FakeCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    first = coordinator.dispatch_operation(
        command("stop", "stop-1", operation_id="one")
    )
    assert first.wait(timeout=1.0).ok
    replay = coordinator.dispatch_operation(
        command("stop", "stop-2", operation_id="two")
    )
    assert replay is first
    assert [name for name, _ in capture.calls].count("stop") == 1


def test_repeated_internal_cleanup_replays_without_running_twice() -> None:
    """Internal terminal replay must use the same callback path safely."""
    coordinator = RuntimeCoordinator(capture=FakeCapture())
    calls: list[str] = []
    completions: list = []
    first_done = threading.Event()

    def cleanup(_token) -> str:
        calls.append("cleanup")
        return "closed"

    def on_complete(outcome) -> None:
        completions.append(outcome)
        first_done.set()

    first = coordinator.dispatch_capture_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        cleanup,
        operation_id="cleanup-1",
        metadata={"target": {"session": "one", "part": 1}},
        on_complete=on_complete,
    )
    assert first.wait(timeout=1.0).ok
    assert first_done.wait(timeout=1.0)

    second = coordinator.dispatch_capture_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        cleanup,
        operation_id="cleanup-2",
        metadata={"target": {"part": 1, "session": "one"}},
        on_complete=on_complete,
    )

    assert second is first
    changed = coordinator.dispatch_capture_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        cleanup,
        operation_id="cleanup-3",
        metadata={"target": {"session": "two", "part": 1}},
    )
    assert (
        changed.wait(timeout=1.0).response.error_code is RuntimeErrorCode.INVALID_STATE
    )
    assert calls == ["cleanup"]
    assert len(completions) == 2


def test_replayed_terminal_completion_does_not_hold_the_terminal_lock() -> None:
    coordinator = RuntimeCoordinator(capture=FakeCapture())
    assert coordinator.dispatch(command("start", "start")).ok
    first = coordinator.dispatch_operation(command("stop", "stop-1"))
    first.wait(timeout=1.0)
    callback_ran = threading.Event()

    def on_complete(_outcome) -> None:
        assert coordinator._terminal_operation_lock.acquire(blocking=False)
        coordinator._terminal_operation_lock.release()
        callback_ran.set()

    second = coordinator.dispatch_operation(
        command("stop", "stop-2"), on_complete=on_complete
    )

    assert second is first
    assert callback_ran.is_set()


def test_reset_terminal_latch_preserves_an_in_progress_direct_teardown() -> None:
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    entered = threading.Event()
    release = threading.Event()

    def direct_teardown() -> None:
        entered.set()
        assert release.wait(timeout=1.0)

    worker = threading.Thread(
        target=lambda: owner._run_terminal("stop", direct_teardown), daemon=True
    )
    worker.start()
    assert entered.wait(timeout=1.0)

    assert owner.reset_terminal_latch_for_new_session() is False
    assert owner._terminal_action == "stop"
    assert owner._terminal_done is False

    release.set()
    worker.join(timeout=1.0)
    assert not worker.is_alive()


# Terminal replay versus shutdown (task 1.6)


class _PendingPostprocessingCapture(FakeCapture):
    """Stop leaves post-processing pending, so the runtime stays PROCESSING."""

    def __init__(self) -> None:
        super().__init__()
        self.stop_calls = 0

    @property
    def post_processing_pending(self) -> bool:
        return True

    def begin_postprocessing(self, _complete) -> bool:
        return True

    def stop(self) -> object:
        self.stop_calls += 1
        return super().stop()


def test_discard_after_completed_stop_conflicts_without_second_action() -> None:
    capture = FakeCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    assert coordinator.dispatch(command("stop", "stop-1")).ok

    conflict = coordinator.dispatch(command("discard", "discard-1"))

    assert conflict.ok is False
    assert conflict.error_code is RuntimeErrorCode.INVALID_STATE
    assert conflict.request_id == "discard-1"
    assert conflict.command == "discard"
    assert [name for name, _ in capture.calls] == ["start", "stop"]


def test_different_stop_mode_after_stop_conflicts() -> None:
    capture = FakeCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    assert coordinator.dispatch(command("stop", "stop-1")).ok

    conflict = coordinator.dispatch(command("stop_without_summary", "quick-1"))

    assert conflict.ok is False
    assert conflict.error_code is RuntimeErrorCode.INVALID_STATE
    assert conflict.request_id == "quick-1"
    assert [name for name, _ in capture.calls].count("stop") == 1


def test_different_terminal_request_during_stop_is_busy_and_correlated() -> None:
    class BlockingStopCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.stop_started = threading.Event()
            self.allow_stop = threading.Event()

        def stop(self) -> object:
            self.calls.append(("stop", None))
            self.stop_started.set()
            assert self.allow_stop.wait(timeout=1.0)
            return "closed"

    capture = BlockingStopCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    stop = coordinator.dispatch_operation(command("stop", "stop-1"))
    assert capture.stop_started.wait(timeout=1.0)
    completions: list = []

    def on_complete(outcome) -> None:
        assert coordinator._terminal_operation_lock.acquire(blocking=False)
        coordinator._terminal_operation_lock.release()
        completions.append(outcome)

    mismatch = coordinator.dispatch_operation(
        command("stop_without_summary", "quick-1"), on_complete=on_complete
    )
    outcome = mismatch.wait(timeout=1.0)

    assert outcome.ok is False
    assert outcome.response.request_id == "quick-1"
    assert outcome.response.command == "stop_without_summary"
    assert outcome.response.error_code is RuntimeErrorCode.BUSY
    assert completions == [outcome]
    assert [name for name, _ in capture.calls].count("stop") == 1

    capture.allow_stop.set()
    assert stop.wait(timeout=1.0).ok


def test_inline_terminal_completion_runs_outside_the_latch() -> None:
    coordinator = RuntimeCoordinator(capture=FakeCapture())
    assert coordinator.dispatch(command("start", "start")).ok
    callbacks: list[bool] = []

    def on_complete(_outcome) -> None:
        acquired = coordinator._terminal_operation_lock.acquire(blocking=False)
        callbacks.append(acquired)
        if acquired:
            coordinator._terminal_operation_lock.release()

    handle = coordinator.dispatch_operation(
        command("stop", "stop-inline"), inline=True, on_complete=on_complete
    )

    assert handle.done
    assert callbacks == [True]


def test_mismatched_terminal_after_failed_stop_is_rejected() -> None:
    class FailingStopCapture(FakeCapture):
        def stop(self) -> object:
            self.calls.append(("stop", None))
            raise RuntimeError("synthetic stop failure")

    capture = FailingStopCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    failed_stop = coordinator.dispatch(command("stop", "stop-1"))
    assert failed_stop.ok is False

    conflict = coordinator.dispatch(command("discard", "discard-1"))

    assert conflict.ok is False
    assert conflict.error_code is RuntimeErrorCode.INVALID_STATE
    assert conflict.request_id == "discard-1"
    assert [name for name, _ in capture.calls].count("stop") == 1
    assert [name for name, _ in capture.calls].count("discard") == 0


def test_terminal_conflict_reports_fresh_correlated_error_asynchronously() -> None:
    coordinator = RuntimeCoordinator(capture=FakeCapture())
    assert coordinator.dispatch(command("start", "start")).ok
    first = coordinator.dispatch_operation(command("stop", "stop-1"))
    assert first.wait(timeout=1.0).ok
    completions: list = []

    def on_complete(outcome) -> None:
        # A completion must never run while the terminal latch is held.
        assert coordinator._terminal_operation_lock.acquire(blocking=False)
        coordinator._terminal_operation_lock.release()
        completions.append(outcome)

    conflict = coordinator.dispatch_operation(
        command("discard", "discard-1"), on_complete=on_complete
    )
    outcome = conflict.wait(timeout=1.0)

    assert outcome.ok is False
    assert outcome.response.request_id == "discard-1"
    assert outcome.response.error_code is RuntimeErrorCode.INVALID_STATE
    assert outcome.response.command == "discard"
    assert outcome.error == outcome.response.error
    assert outcome.error_code == RuntimeErrorCode.INVALID_STATE.value
    assert completions == [outcome]


def test_protocol_rejection_is_not_a_capture_operation_error() -> None:
    coordinator = RuntimeCoordinator(capture=FakeCapture())
    outcome = coordinator.dispatch_operation(
        {"command": "unknown", "request_id": "bad"}, operation_id="op"
    ).wait(timeout=1)
    assert outcome.operation_id == "op"
    assert outcome.response.request_id == "bad"
    assert outcome.response.error_code is RuntimeErrorCode.INVALID_COMMAND
    assert outcome.response.error
    assert outcome.error is None and outcome.error_code is None


def test_terminal_conflict_resets_for_a_new_capture_session() -> None:
    capture = FakeCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start-1")).ok
    assert coordinator.dispatch(command("stop", "stop-1")).ok
    assert (
        coordinator.dispatch(command("discard", "discard-1")).error_code
        is RuntimeErrorCode.INVALID_STATE
    )

    assert coordinator.dispatch(command("start", "start-2")).ok
    assert coordinator.dispatch(command("discard", "discard-2")).ok
    assert [name for name, _ in capture.calls] == ["start", "stop", "start", "discard"]


def test_internal_cleanup_after_completed_stop_conflicts_without_action() -> None:
    coordinator = RuntimeCoordinator(capture=FakeCapture())
    assert coordinator.dispatch(command("start", "start")).ok
    assert coordinator.dispatch(command("stop", "stop-1")).ok
    cleanup_calls: list[str] = []

    conflict = coordinator.dispatch_capture_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        lambda _token: cleanup_calls.append("cleanup") or "closed",
        operation_id="cleanup-1",
    )
    outcome = conflict.wait(timeout=1.0)

    assert outcome.ok is False
    assert outcome.response.error_code is RuntimeErrorCode.INVALID_STATE
    assert cleanup_calls == []


def test_shutdown_after_completed_stop_closes_capture_once() -> None:
    capture = _PendingPostprocessingCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    assert coordinator.dispatch(command("stop", "stop-1")).ok
    assert coordinator.state is RuntimeState.PROCESSING

    shutdown = coordinator.dispatch(command("shutdown", "shutdown-1"))

    assert shutdown.ok is True
    assert shutdown.request_id == "shutdown-1"
    assert shutdown.command == "shutdown"
    assert capture.stop_calls == 1
    assert coordinator.state is RuntimeState.STOPPED


def test_repeated_shutdown_replays_the_recorded_outcome() -> None:
    capture = FakeCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    assert coordinator.dispatch(command("stop", "stop-1")).ok

    first = coordinator.dispatch(command("shutdown", "shutdown-1"))
    replayed = coordinator.dispatch(command("shutdown", "shutdown-2"))

    assert first.ok is True and replayed.ok is True
    assert replayed.request_id == "shutdown-2"
    late = coordinator.dispatch(command("stop", "late-stop"))
    assert late.request_id == "late-stop" and late.command == "stop"
    assert not late.ok and late.error_code is RuntimeErrorCode.INVALID_STATE
    assert [name for name, _ in capture.calls].count("stop") == 1


def test_shutdown_while_stop_is_in_flight_is_busy_and_retryable() -> None:
    class BlockingStopCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.stop_started = threading.Event()
            self.allow_stop = threading.Event()

        def stop(self) -> object:
            self.calls.append(("stop", None))
            self.stop_started.set()
            assert self.allow_stop.wait(timeout=1.0)
            return "closed"

    capture = BlockingStopCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    stop = coordinator.dispatch_operation(command("stop", "stop-1"))
    assert capture.stop_started.wait(timeout=1.0)

    busy = coordinator.dispatch_operation(command("shutdown", "shutdown-1"))
    busy_outcome = busy.wait(timeout=1.0)
    assert busy_outcome.ok is False
    assert busy_outcome.error_code == "busy"

    capture.allow_stop.set()
    assert stop.wait(timeout=1.0).ok
    shutdown = coordinator.dispatch(command("shutdown", "shutdown-2"))
    assert shutdown.ok is True
    assert [name for name, _ in capture.calls].count("stop") == 1


def test_concurrent_equivalent_stops_share_one_admission() -> None:
    class BlockingStopCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.stop_started = threading.Event()
            self.allow_stop = threading.Event()

        def stop(self) -> object:
            self.calls.append(("stop", None))
            self.stop_started.set()
            assert self.allow_stop.wait(timeout=1.0)
            return "closed"

    capture = BlockingStopCapture()
    coordinator = RuntimeCoordinator(capture=capture)
    assert coordinator.dispatch(command("start", "start")).ok
    handles: list = []
    completions: list = []
    barrier = threading.Barrier(4)

    def dispatch_stop(index: int) -> None:
        barrier.wait()
        handle = coordinator.dispatch_operation(
            command("stop", f"stop-{index}"),
            on_complete=completions.append,
        )
        handles.append(handle)

    threads = [
        threading.Thread(target=dispatch_stop, args=(index,)) for index in range(4)
    ]
    for thread in threads:
        thread.start()
    assert capture.stop_started.wait(timeout=1.0)
    capture.allow_stop.set()
    for thread in threads:
        thread.join(timeout=1.0)
    assert all(not thread.is_alive() for thread in threads)

    assert len({id(handle) for handle in handles}) == 1
    assert handles[0].wait(timeout=1.0).ok
    assert len(completions) == 4
    assert {outcome.response.request_id for outcome in completions} == {
        f"stop-{index}" for index in range(4)
    }
    assert [name for name, _ in capture.calls].count("stop") == 1


def test_bridge_shutdown_after_stop_correlates_and_closes_capture_once(
    tmp_path,
) -> None:
    """A synthetic bridge answers Shutdown after Stop and stops exactly once."""

    class PendingBridgeCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self):
            self.stop_calls += 1
            return "closed"

        @property
        def post_processing_pending(self) -> bool:
            return True

        def begin_postprocessing(self, _complete) -> bool:
            return True

    from scarecrow.native_bridge import (
        BRIDGE_PROTOCOL,
        BRIDGE_VERSION,
        NativeBridgeServer,
        encode_frame,
    )

    capture = PendingBridgeCapture()
    runtime = RuntimeCoordinator(capture=capture)
    server = NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
    client, connection = socket.socketpair()
    client.settimeout(2.0)
    worker = threading.Thread(target=server.serve_connection, args=(connection,))
    worker.start()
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
        for request, name in (("start-1", "start"), ("stop-1", "stop")):
            client.sendall(
                encode_frame(
                    {"type": "command", "command": name, "request_id": request}
                )
            )
            assert recv_until(
                client,
                lambda frame, matched=request: frame.get("request_id") == matched,
            )["ok"]
        deadline = time.monotonic() + 1.0
        while server._stop_finalizing.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not server._stop_finalizing.is_set()
        client.sendall(
            encode_frame(
                {"type": "command", "command": "shutdown", "request_id": "shutdown-1"}
            )
        )
        shutdown = recv_until(
            client, lambda frame: frame.get("request_id") == "shutdown-1"
        )
        assert shutdown["type"] == "response" and shutdown["ok"] is True
        assert shutdown["command"] == "shutdown"
        assert capture.stop_calls == 1
        assert server._stop.wait(timeout=1.0)
        worker.join(timeout=1.0)
        assert not worker.is_alive()
    finally:
        client.close()
        server.close()
        worker.join(timeout=1.0)


def test_disconnected_shutdown_writer_stops_server_and_wakes_reader() -> None:
    class DisconnectedPeer:
        def __init__(self) -> None:
            self.reader_woken = threading.Event()

        def sendall(self, _frame: bytes) -> None:
            raise BrokenPipeError("synthetic peer disconnect")

        def shutdown(self, _how: int) -> None:
            self.reader_woken.set()

    peer = DisconnectedPeer()
    server_stop = threading.Event()
    writer = _SocketWriter(peer, capacity=2)
    writer.start()

    assert writer.send(
        {
            "type": "response",
            "request_id": "shutdown-1",
            "command": "shutdown",
            "ok": True,
            "state": "stopped",
            "payload": {},
        },
        close_after=True,
        stop_event=server_stop,
    )
    assert server_stop.wait(timeout=1.0)
    assert peer.reader_woken.is_set()

    writer.close()
    assert not writer._thread.is_alive()
