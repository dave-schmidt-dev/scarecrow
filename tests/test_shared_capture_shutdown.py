"""Shared terminal-capture ownership contracts."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from scarecrow.capture_executor import CaptureExecutor
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.runtime_protocol import RuntimeErrorCode, RuntimeState
from scarecrow.session import Session
from tests.test_system_routing_boundary import staged_capture as staged_capture


def test_executor_repeated_stop_joins_one_terminal_operation() -> None:
    calls: list[str] = []
    owner = CaptureExecutor(
        start=lambda _payload: None,
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: calls.append("stop") or "closed",
    )
    barrier = threading.Barrier(3)
    results: list[object] = []

    def close() -> None:
        barrier.wait()
        results.append(owner.stop())

    workers = [threading.Thread(target=close) for _ in range(2)]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(timeout=1.0)

    assert results == ["closed", "closed"]
    assert calls == ["stop"]


def test_runtime_repeated_terminal_operation_reuses_handle() -> None:
    calls: list[str] = []
    owner = CaptureExecutor(
        start=lambda _payload: calls.append("start") or "session",
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: calls.append("stop") or "closed",
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch({"command": "start", "request_id": "start"}).ok

    first = runtime.dispatch_operation({"command": "stop", "request_id": "stop-1"})
    second = runtime.dispatch_operation({"command": "stop", "request_id": "stop-2"})

    assert second is first
    assert first.wait(1.0).ok
    assert calls == ["start", "stop"]
    runtime.shutdown()


def test_runtime_shutdown_uses_durable_close_and_is_repeatable() -> None:
    calls: list[str] = []
    owner = CaptureExecutor(
        start=lambda _payload: calls.append("start") or "session",
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: calls.append("durable-close") or "closed",
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch({"command": "start", "request_id": "start"}).ok

    runtime.shutdown()
    runtime.shutdown()

    assert calls == ["start", "durable-close"]


def test_crossed_terminal_commands_report_busy_and_stop_publishes_once() -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    events: list[str] = []

    def stop() -> str:
        calls.append("stop")
        entered.set()
        assert release.wait(1.0)
        return "closed"

    owner = CaptureExecutor(
        start=lambda _payload: "session",
        pause=lambda: None,
        resume=lambda: None,
        stop=stop,
        discard=lambda: calls.append("discard") or "discarded",
    )
    runtime = RuntimeCoordinator(
        capture=owner,
        event_sink=lambda event: events.append(event.name.value),
    )
    assert runtime.dispatch({"command": "start", "request_id": "start"}).ok
    events.clear()

    stop_handle = runtime.dispatch_operation({"command": "stop", "request_id": "stop"})
    assert entered.wait(0.5)
    try:
        repeated = runtime.dispatch_operation(
            {"command": "stop", "request_id": "again"}
        )
        assert repeated is stop_handle
        for action in ("discard", "shutdown"):
            request_id = f"while-stopping-{action}"
            conflict = runtime.dispatch_operation(
                {"command": action, "request_id": request_id}
            )
            assert conflict is not stop_handle and conflict.done
            outcome = conflict.wait(0.5)
            assert not outcome.ok
            assert outcome.response.command == action
            assert outcome.response.request_id == request_id
            assert outcome.response.error_code is RuntimeErrorCode.BUSY
    finally:
        release.set()

    assert stop_handle.wait(1.0).ok
    assert calls == ["stop"]
    assert events.count("lifecycle") == 1
    runtime.shutdown()
    assert calls == ["stop"]


def test_failed_terminal_operation_replays_failure_without_retrying() -> None:
    calls: list[str] = []
    owner = CaptureExecutor(
        start=lambda _payload: "session",
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: calls.append("stop") or _raise_terminal(),
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch({"command": "start", "request_id": "start"}).ok

    first = runtime.dispatch_operation({"command": "stop", "request_id": "stop-1"})
    second = runtime.dispatch_operation({"command": "stop", "request_id": "stop-2"})

    assert second is first
    failed = first.wait(1.0)
    assert not failed.ok
    assert failed.response.error_code is RuntimeErrorCode.CAPTURE_FAILURE
    assert failed.response.error == "terminal close failed"
    assert second.wait(1.0) is failed
    replayed = runtime.dispatch({"command": "stop", "request_id": "stop-3"})
    assert not replayed.ok and replayed.request_id == "stop-3"
    assert replayed.error == failed.response.error
    shutdown = runtime.dispatch({"command": "shutdown", "request_id": "exit"})
    assert shutdown.ok and shutdown.state is RuntimeState.STOPPED
    assert shutdown.command == "shutdown" and shutdown.request_id == "exit"
    assert calls == ["stop"]
    runtime.shutdown()
    assert calls == ["stop"]


def test_disconnected_terminal_conflict_callback_keeps_its_response(caplog) -> None:
    calls = []

    def disconnected(outcome):
        calls.append(outcome)
        raise ConnectionError("consumer disconnected")

    owner = CaptureExecutor(
        start=lambda _payload: "session",
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: "closed",
    )
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert runtime.dispatch({"command": "start", "request_id": "start"}).ok
        assert runtime.dispatch({"command": "stop", "request_id": "stop"}).ok
        conflict = runtime.dispatch_operation(
            {"command": "discard", "request_id": "late"}, on_complete=disconnected
        ).wait(0.5)
        assert calls == [conflict]
        assert conflict.response.error_code is RuntimeErrorCode.INVALID_STATE
        assert conflict.response.request_id == "late"
        assert caplog.messages.count("runtime on_complete failed") == 1
    finally:
        runtime.shutdown()


def _raise_terminal() -> str:
    raise RuntimeError("terminal close failed")


def test_discard_relocation_success_removes_marker(tmp_path: Path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._post_processing_pending = True

    result = owner.finish_processing_control("discard")

    target = tmp_path / ".discarded" / session.session_dir.name
    assert result == str(target)
    assert target.exists()
    assert not (target / ".active").exists()
    assert not (tmp_path / session.session_dir.name).exists()


def test_discard_relocation_failure_keeps_source_marker_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._post_processing_pending = True
    original_rename = Path.rename

    def fail_source_rename(self: Path, target: Path):
        if self == session.session_dir:
            raise OSError("rename failed")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_source_rename)
    with pytest.raises(OSError, match="rename failed"):
        owner.finish_processing_control("discard")

    assert session.active_marker_path.exists()
    assert not (tmp_path / ".discarded" / session.session_dir.name).exists()


@pytest.mark.parametrize("stale", [False, True])
def test_normal_stop_releases_only_acknowledged_current_staged_tail(
    staged_capture,
    monkeypatch,
    stale,
):
    import time

    import numpy as np

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    assert boundary.admit_intake(capture._clock, current=lambda: True)
    entered, release = threading.Event(), threading.Event()
    write = capture._sound_file.write

    def blocked(data):
        entered.set()
        assert release.wait(1)
        write(data)

    monkeypatch.setattr(capture._sound_file, "write", blocked)
    capture.ingest_frames(np.full(160, 0.25, np.float32))
    assert entered.wait(1)
    if stale:
        boundary.revoke_intake()
    errors = []

    def stop():
        try:
            capture.stop(deadline=time.monotonic() + 1)
        except Exception as exc:
            errors.append(exc)

    closing = threading.Event()
    fence = capture._fence_ingestion

    def observed_fence(deadline=None):
        closing.set()
        return fence(deadline)

    monkeypatch.setattr(capture, "_fence_ingestion", observed_fence)
    worker = threading.Thread(target=stop)
    worker.start()
    assert closing.wait(1)
    # Observe the real Stop closing gate, then prove no new PCM is accepted.
    with capture._source_condition:
        assert capture._source_closing
    capture.ingest_frames(np.full(160, 0.9, np.float32))
    release.set()
    worker.join(2)
    assert not worker.is_alive() and not errors and capture.is_durably_closed
    drain = capture.drain_buffer_with_spans()
    if stale:
        assert drain is None
    else:
        assert drain is not None and len(drain.audio) == 160
        assert drain.span_map.spans == (capture.source_clock_ack,)
    assert not boundary.take_recovery_request()


def test_cached_aec_failure_logs_once_without_retry_or_resource_retirement(caplog):
    import time

    from scarecrow.aec_capture import EchoCancelledCapture
    from scarecrow.aec_capture.components import AECTerminalError, AECTerminalOutcome
    from scarecrow.capture_executor.teardown import TeardownMixin

    failure = AECTerminalError(AECTerminalOutcome(False, False, False))
    source = object.__new__(EchoCancelledCapture)
    calls = []

    def source_stop(*, deadline):
        calls.append(deadline)
        raise failure

    source.stop = source_stop
    owner = CaptureExecutor(
        start=lambda _payload: None,
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: TeardownMixin._teardown_sources(
            owner, deadline=time.monotonic() + 1
        ),
    )
    owner._aec_capture = source
    owner._retain_terminal_failure = lambda *args, **kwargs: None
    with caplog.at_level("ERROR"):
        for _ in range(2):
            with pytest.raises(AECTerminalError) as caught:
                owner.stop()
            assert caught.value is failure
    assert len(calls) == 1 and owner._aec_capture is source
    records = [r for r in caplog.records if r.msg.startswith("AEC terminal evidence")]
    assert len(records) == 1 and records[0].args[-2:] == (False, 0)
    assert owner._terminal_error is failure
