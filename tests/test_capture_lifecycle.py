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
