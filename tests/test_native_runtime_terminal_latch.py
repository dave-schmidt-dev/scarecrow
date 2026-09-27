"""
Terminal-outcome latch reset, replay, and idempotent teardown across headless sessions.
"""

from __future__ import annotations

import threading

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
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
        on_complete=on_complete,
    )
    assert first.wait(timeout=1.0).ok
    assert first_done.wait(timeout=1.0)

    second = coordinator.dispatch_capture_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        cleanup,
        operation_id="cleanup-2",
        on_complete=on_complete,
    )

    assert second is first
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
