"""Focused contracts for bounded capture operation admission."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from scarecrow.capture_executor import CaptureExecutor
from scarecrow.capture_lifecycle import (
    CaptureLifecycle,
    OperationConflictError,
    OperationKind,
    OperationState,
)
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    RuntimeState,
)


def test_dispatch_operation_returns_before_a_blocked_worker_completes() -> None:
    entered = threading.Event()
    release = threading.Event()
    lifecycle = CaptureLifecycle(default_deadline=2.0)

    handle = lifecycle.dispatch_operation(
        OperationKind.START,
        lambda _token: (entered.set(), release.wait(1.0), "started")[2],
    )

    assert not handle.done
    assert entered.wait(0.5)
    release.set()
    outcome = handle.wait(1.0)
    assert outcome.ok is True
    assert outcome.state is OperationState.COMPLETED
    assert outcome.generation == handle.generation == 1
    lifecycle.close()


def test_exclusive_admission_and_operation_id_replay_are_fail_closed() -> None:
    release = threading.Event()
    lifecycle = CaptureLifecycle(default_deadline=2.0)
    first = lifecycle.dispatch_operation(
        OperationKind.ROTATION,
        lambda _token: (release.wait(1.0), "rotated")[1],
        operation_id="rotation-1",
        metadata={"segment": 2},
    )

    duplicate = lifecycle.dispatch_operation(
        OperationKind.ROTATION,
        lambda _token: "duplicate",
        operation_id="rotation-1",
        metadata={"segment": 2},
    )
    assert duplicate is first

    busy = lifecycle.dispatch_operation(
        OperationKind.DEVICE_SWITCH,
        lambda _token: "switched",
        operation_id="switch-1",
    )
    assert busy.done
    assert busy.wait().ok is False
    assert "rotation" in (busy.wait().error or "")
    busy_replay = lifecycle.dispatch_operation(
        OperationKind.DEVICE_SWITCH,
        lambda _token: "retry",
        operation_id="switch-1",
    )
    assert busy_replay is busy

    with pytest.raises(OperationConflictError):
        lifecycle.dispatch_operation(
            OperationKind.ROTATION,
            lambda _token: "different",
            operation_id="rotation-1",
            metadata={"segment": 3},
        )
    release.set()
    assert first.wait(1.0).ok
    lifecycle.close()


def test_deadline_quarantines_a_stale_completion_and_advances_generation() -> None:
    release = threading.Event()
    lifecycle = CaptureLifecycle(default_deadline=0.05)
    handle = lifecycle.dispatch_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        lambda _token: (release.wait(1.0), "late-success")[1],
    )

    outcome = handle.wait(1.0)
    assert outcome.ok is False
    assert outcome.state is OperationState.QUARANTINED
    assert outcome.quarantined is True
    assert lifecycle.generation == 2
    release.set()
    lifecycle.close()


def test_completion_callbacks_cover_busy_and_closed_rejections() -> None:
    release = threading.Event()
    observed = []
    lifecycle = CaptureLifecycle(default_deadline=2.0, on_outcome=observed.append)
    first = lifecycle.dispatch_operation(
        OperationKind.START,
        lambda _token: (release.wait(1.0), "started")[1],
    )

    busy_callbacks = []
    busy = lifecycle.dispatch_operation(
        OperationKind.PAUSE,
        lambda _token: None,
        on_complete=busy_callbacks.append,
    )
    assert busy_callbacks == [busy.wait(1.0)]
    assert busy_callbacks[0].error_code == "busy"

    lifecycle.stop_admission(expire_active=False)
    closed_callbacks = []
    closed = lifecycle.dispatch_operation(
        OperationKind.RESUME,
        lambda _token: None,
        on_complete=closed_callbacks.append,
    )
    assert closed_callbacks == [closed.wait(1.0)]
    assert closed_callbacks[0].error_code == "closed"
    # Rejections are fresh outcomes, so the global observer sees each once.
    assert observed == [busy_callbacks[0], closed_callbacks[0]]

    release.set()
    assert first.wait(1.0).ok
    lifecycle.close()


def test_expiry_delivers_callback_once_when_finish_runs_late() -> None:
    release = threading.Event()
    lifecycle = CaptureLifecycle(default_deadline=2.0)
    callbacks = []
    handle = lifecycle.dispatch_operation(
        OperationKind.CLEANUP_AFTER_EXIT,
        lambda _token: (release.wait(1.0), "late-success")[1],
        on_complete=callbacks.append,
    )
    lease = lifecycle.active
    assert lease is not None

    assert lifecycle.expire(handle.operation_id)
    outcome = handle.wait(1.0)
    assert outcome.error_code == "timeout"
    assert callbacks == [outcome]

    lifecycle._finish(lease, handle, ok=True, result="late-success")
    assert callbacks == [outcome]

    release.set()
    lifecycle.close()


def test_completed_operation_id_dedupe_delivers_recorded_outcome() -> None:
    outcome_callbacks = []
    lifecycle = CaptureLifecycle(on_outcome=outcome_callbacks.append)
    first_callbacks = []
    first = lifecycle.dispatch_operation(
        OperationKind.PAUSE,
        lambda _token: "paused",
        operation_id="pause-1",
        on_complete=first_callbacks.append,
        inline=True,
    )
    outcome = first.wait(1.0)
    duplicate_callbacks = []

    duplicate = lifecycle.dispatch_operation(
        OperationKind.PAUSE,
        lambda _token: "duplicate",
        operation_id="pause-1",
        on_complete=duplicate_callbacks.append,
    )

    assert duplicate is first
    assert first_callbacks == [outcome]
    assert duplicate_callbacks == [outcome]
    assert outcome_callbacks == [outcome]
    lifecycle.close()


def test_callback_failure_does_not_break_later_admission() -> None:
    lifecycle = CaptureLifecycle()

    def fail_callback(_outcome) -> None:
        raise RuntimeError("callback failed")

    failed_callback = lifecycle.dispatch_operation(
        OperationKind.PAUSE,
        lambda _token: None,
        on_complete=fail_callback,
        inline=True,
    )
    next_operation = lifecycle.dispatch_operation(
        OperationKind.RESUME,
        lambda _token: None,
        inline=True,
    )

    assert failed_callback.wait(1.0).ok
    assert next_operation.wait(1.0).ok
    lifecycle.close()


def test_runtime_coordinator_keeps_sync_dispatch_and_adds_async_handle() -> None:
    calls: list[str] = []
    capture = CaptureExecutor(
        start=lambda _payload: calls.append("start") or "session",
        pause=lambda: calls.append("pause"),
        resume=lambda: calls.append("resume"),
        stop=lambda: calls.append("stop") or "closed",
    )
    runtime = RuntimeCoordinator(capture=capture)
    handle = runtime.dispatch_operation(
        {"command": "start", "request_id": "start-1", "payload": {}}
    )
    outcome = handle.wait(1.0)
    assert outcome.ok is True
    assert outcome.response.ok is True
    assert runtime.state is RuntimeState.RECORDING
    sync = runtime.dispatch({"command": "status", "request_id": "status-1"})
    assert sync.ok is True
    assert sync.payload["state"] == "recording"
    assert calls == ["start"]
    runtime.shutdown()


def test_injected_executor_is_used_without_creating_a_second_scheduler() -> None:
    executor = ThreadPoolExecutor(max_workers=1)
    seen: list[str] = []
    lifecycle = CaptureLifecycle(executor=executor)
    handle = lifecycle.dispatch_operation(
        OperationKind.PAUSE,
        lambda _token: seen.append("worker") or None,
    )
    assert handle.wait(1.0).ok
    assert seen == ["worker"]
    lifecycle.close()
    executor.shutdown(wait=True)
