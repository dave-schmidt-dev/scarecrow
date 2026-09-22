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
from scarecrow.session import Session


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


def test_crossed_terminal_commands_join_one_operation_and_publish_once() -> None:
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
    discard_handle = runtime.dispatch_operation(
        {"command": "discard", "request_id": "discard"}
    )
    shutdown_handle = runtime.dispatch_operation(
        {"command": "shutdown", "request_id": "shutdown"}
    )
    release.set()

    assert discard_handle is stop_handle
    assert shutdown_handle is stop_handle
    assert stop_handle.wait(1.0).ok
    assert calls == ["stop"]
    assert events.count("lifecycle") == 1
    runtime.shutdown()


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
    second = runtime.dispatch_operation(
        {"command": "shutdown", "request_id": "shutdown-2"}
    )

    assert second is first
    assert not first.wait(1.0).ok
    assert not second.wait(1.0).ok
    assert calls == ["stop"]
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
