"""Background speech-gap recovery stays independent of live capture."""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

from scarecrow.config import Config
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.native_runtime.recording_repair_scheduler import (
    RecordingRepairScheduler,
)
from scarecrow.session import Session
from scarecrow.session_layout import STT_GAPS
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)


def _write_closed_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * 16)


def _saved_gap_session(root: Path, name: str, *, live: bool = False) -> Session:
    session = Session(base_dir=root, name=name)
    _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic", encoding="utf-8")
    if not live:
        marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
        marker.update(pid=2_000_000_000, create_time=1.0)
        session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")
    return session


class _WriterLease:
    owner = None


class _SchedulerCapture:
    _recording = False
    post_processing_pending = False
    _pipeline_thread = None


class _CoordinatorCapture:
    """Small capture owner for exercising real coordinator transitions."""

    def __init__(
        self,
        root: Path,
        outcome: str,
        *,
        start_result: bool = True,
        pipeline_success: bool = False,
        pending_after_failure: bool = True,
    ):
        self.root = root
        self.outcome = outcome
        self.start_result = start_result
        self.pipeline_success = pipeline_success
        self.pending_after_failure = pending_after_failure
        self.session = None
        self.post_processing_pending = False
        self.postprocessing_resumable = True
        self._recording = False
        self._pipeline_thread = None
        self.begin_calls = 0
        self.start_calls = 0
        self.recovered_names: list[str] = []

    def recover_postprocessing(self, name: str) -> str:
        self.session = SimpleNamespace(session_dir=self.root / name)
        self.recovered_names.append(name)
        self.post_processing_pending = True
        self.postprocessing_resumable = self.outcome == "resumable"
        return self.outcome

    def begin_postprocessing(self, callback) -> bool:
        self.begin_calls += 1
        if not self.start_result:
            return False

        def finish_pipeline() -> None:
            session_name = Path(self.session.session_dir).name
            success = self.pipeline_success
            if success or not self.pending_after_failure:
                self.post_processing_pending = False
            self._pipeline_thread = None
            callback(
                success,
                None if success else "synthetic pipeline failure",
                recording_address=session_name,
            )

        self._pipeline_thread = threading.Thread(target=finish_pipeline, daemon=True)
        self._pipeline_thread.start()
        return True

    def start(self, _payload) -> str:
        self.start_calls += 1
        self.session = SimpleNamespace(session_dir=self.root / "new-session")
        self.post_processing_pending = False
        self._recording = True
        return "started"

    def stop(self) -> None:
        self._recording = False


def _coordinator_scheduler(root: Path, capture, monkeypatch):
    import scarecrow.gap_fills as gap_fills

    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _path: {"pending": False, "capacity_blocked": False},
    )
    runtime = RuntimeCoordinator(capture=capture, recordings_root=root)
    scheduler = RecordingRepairScheduler(
        runtime,
        root,
        run_after_stop=lambda *_args, **_kwargs: SimpleNamespace(
            available=True, yielded=False
        ),
        wait_interval=0.02,
    )
    return runtime, scheduler


class _Runtime:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = RuntimeState.IDLE
        self._accepting = True
        self._closed = threading.Event()
        self.writer_lease = _WriterLease()
        self.capture = _SchedulerCapture()
        self._postprocessing_ready = False
        self.recovered: list[str] = []
        self.statuses: list[tuple[str, dict]] = []

    @property
    def state(self):
        return self._state

    def emit_status(self, message: str, **fields) -> None:
        self.statuses.append((message, fields))

    def recover_postprocessing(self, name: str, *, announce: bool = True) -> bool:
        self.recovered.append(name)
        self._postprocessing_ready = True
        self._state = RuntimeState.PROCESSING
        return True

    def start_pending_postprocessing(self) -> bool:
        self._postprocessing_ready = False
        self._state = RuntimeState.STOPPED
        observer = getattr(self, "_saved_gap_repair_completion_observer", None)
        if observer is not None:
            observer.notify(True)
        return True


def _wait_for(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_scheduler_handles_multiple_stale_sessions_and_skips_live_owner(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.gap_fills as gap_fills

    first = _saved_gap_session(tmp_path, "capture-a")
    second = _saved_gap_session(tmp_path, "capture-b")
    live = _saved_gap_session(tmp_path, "capture-live", live=True)
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _path: {"pending": False, "capacity_blocked": False},
    )

    runtime = _Runtime()
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def repair(session_dir, **_kwargs):
        calls.append(Path(session_dir).name)
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
        return SimpleNamespace(available=True, yielded=False)

    scheduler = RecordingRepairScheduler(
        runtime, tmp_path, run_after_stop=repair, wait_interval=0.02
    )
    try:
        assert scheduler.schedule()
        assert entered.wait(2)
        assert scheduler.schedule()
        assert calls == [first.session_dir.name]
        release.set()
        assert _wait_for(lambda: len(runtime.recovered) == 2)
        assert calls == [first.session_dir.name, second.session_dir.name]
        assert runtime.recovered == [first.session_dir.name, second.session_dir.name]
        assert any("live recording owner" in message for message, _ in runtime.statuses)
        assert live.active_marker_path.exists()
    finally:
        release.set()
        scheduler.stop()


def test_start_succeeds_and_repair_yields_at_next_slice_boundary(tmp_path) -> None:
    _saved_gap_session(tmp_path, "capture-old")
    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=cfg,
        transcriber=_HeadlessTranscriber(),
        sys_audio=False,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: None,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
    )
    runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    entered = threading.Event()
    allow_start = threading.Event()
    yielded = threading.Event()

    def repair(_session_dir, *, should_yield, **_kwargs):
        entered.set()
        assert allow_start.wait(3)
        if should_yield():
            yielded.set()
            return SimpleNamespace(available=True, yielded=True)
        return SimpleNamespace(available=True, yielded=False)

    scheduler = RecordingRepairScheduler(
        runtime, tmp_path, run_after_stop=repair, wait_interval=0.02
    )
    try:
        assert scheduler.schedule()
        assert entered.wait(2)
        allow_start.set()
        started = runtime.dispatch(
            command(
                "start",
                "gap-repair-start",
                surface="native",
                session_name="new-capture",
            )
        )
        assert started.ok
        assert runtime.state is RuntimeState.RECORDING
        assert yielded.wait(2)
    finally:
        scheduler.stop()
        runtime.shutdown()


def test_retryable_first_session_rotates_behind_next_recording(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.gap_fills as gap_fills

    first = _saved_gap_session(tmp_path, "capture-a")
    second = _saved_gap_session(tmp_path, "capture-b")
    status_calls: dict[str, int] = {}

    def recovery_status(path):
        name = Path(path).name
        status_calls[name] = status_calls.get(name, 0) + 1
        if name == first.session_dir.name:
            return {"pending": True, "capacity_blocked": False}
        return {"pending": False, "capacity_blocked": False}

    monkeypatch.setattr(gap_fills, "recovery_status", recovery_status)
    runtime = _Runtime()
    calls: list[str] = []

    def repair(session_dir, **_kwargs):
        calls.append(Path(session_dir).name)
        return SimpleNamespace(available=True, yielded=False)

    scheduler = RecordingRepairScheduler(
        runtime, tmp_path, run_after_stop=repair, wait_interval=0.02
    )
    try:
        assert scheduler.schedule()
        assert _wait_for(lambda: runtime.recovered == [second.session_dir.name])
        assert calls == [
            first.session_dir.name,
            second.session_dir.name,
            first.session_dir.name,
            first.session_dir.name,
        ]
        assert status_calls[first.session_dir.name] == 3
        assert any(
            fields.get("recovery_cause") == "retry_exhausted"
            for _message, fields in runtime.statuses
        )
    finally:
        scheduler.stop()


def test_busy_first_session_yields_so_next_recording_gets_a_turn(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.gap_fills as gap_fills

    first = _saved_gap_session(tmp_path, "capture-a")
    second = _saved_gap_session(tmp_path, "capture-b")
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _path: {"pending": False, "capacity_blocked": False},
    )
    runtime = _Runtime()
    second_yielded = threading.Event()
    calls: list[str] = []

    def repair(session_dir, *, should_yield, **_kwargs):
        name = Path(session_dir).name
        calls.append(name)
        if len(calls) == 1:
            runtime._state = RuntimeState.RECORDING
            return SimpleNamespace(available=True, yielded=should_yield())
        if len(calls) == 2:
            second_yielded.set()
            assert should_yield()
            runtime._state = RuntimeState.IDLE
            return SimpleNamespace(available=True, yielded=True)
        return SimpleNamespace(available=True, yielded=False)

    scheduler = RecordingRepairScheduler(
        runtime, tmp_path, run_after_stop=repair, wait_interval=0.02
    )
    try:
        assert scheduler.schedule()
        assert second_yielded.wait(2)
        assert calls[:2] == [first.session_dir.name, second.session_dir.name]
        assert _wait_for(lambda: len(runtime.recovered) == 2)
    finally:
        scheduler.stop()


def test_capacity_blocked_session_can_retry_after_a_later_handshake(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.gap_fills as gap_fills

    session = _saved_gap_session(tmp_path, "capture-capacity")
    runtime = _Runtime()
    capacity_blocked = True
    calls = []

    def recovery_status(_path):
        return {
            "pending": capacity_blocked,
            "capacity_blocked": capacity_blocked,
        }

    monkeypatch.setattr(gap_fills, "recovery_status", recovery_status)

    def repair(session_dir, **_kwargs):
        calls.append(Path(session_dir).name)
        return SimpleNamespace(available=True, yielded=False)

    scheduler = RecordingRepairScheduler(
        runtime, tmp_path, run_after_stop=repair, wait_interval=0.02
    )
    try:
        assert scheduler.schedule()
        assert _wait_for(
            lambda: scheduler._thread is None or not scheduler._thread.is_alive()
        )
        assert runtime.recovered == []
        assert any(
            fields.get("recovery_cause") == "manifest_capacity"
            for _message, fields in runtime.statuses
        )

        capacity_blocked = False
        assert scheduler.schedule()
        assert _wait_for(lambda: runtime.recovered == [session.session_dir.name])
        assert calls == [session.session_dir.name, session.session_dir.name]
    finally:
        scheduler.stop()


def test_pipeline_failure_restores_idle_and_preserves_retry_evidence(
    tmp_path, monkeypatch
) -> None:
    session = _saved_gap_session(tmp_path, "capture-failed-pipeline")
    capture = _CoordinatorCapture(tmp_path, "resumable")
    runtime, scheduler = _coordinator_scheduler(tmp_path, capture, monkeypatch)
    try:
        assert scheduler.schedule()
        assert _wait_for(
            lambda: scheduler._thread is None or not scheduler._thread.is_alive()
        )

        assert runtime.state is RuntimeState.IDLE
        assert capture.post_processing_pending is True
        assert capture.session.session_dir == session.session_dir
        assert session.active_marker_path.exists()
        assert runtime._postprocessing_ready is False
        started = runtime.dispatch(
            command("start", "start-after-failed-recovery", surface="native")
        )
        assert started.ok, started.error
        assert runtime.state is RuntimeState.RECORDING
        assert capture.start_calls == 1
    finally:
        scheduler.stop()
        runtime.shutdown()


def test_start_failure_restores_idle_for_the_next_capture(
    tmp_path, monkeypatch
) -> None:
    _saved_gap_session(tmp_path, "capture-start-rejected")
    capture = _CoordinatorCapture(tmp_path, "resumable", start_result=False)
    runtime, scheduler = _coordinator_scheduler(tmp_path, capture, monkeypatch)
    try:
        assert scheduler.schedule()
        assert _wait_for(
            lambda: scheduler._thread is None or not scheduler._thread.is_alive()
        )

        assert runtime.state is RuntimeState.IDLE
        assert runtime._postprocessing_ready is False
        assert capture.post_processing_pending is True
        started = runtime.dispatch(
            command("start", "start-after-worker-rejected", surface="native")
        )
        assert started.ok, started.error
        assert runtime.state is RuntimeState.RECORDING
    finally:
        scheduler.stop()
        runtime.shutdown()


def test_pipeline_failure_restores_idle_even_if_pending_was_cleared(
    tmp_path, monkeypatch
) -> None:
    session = _saved_gap_session(tmp_path, "capture-failed-after-release")
    capture = _CoordinatorCapture(tmp_path, "resumable", pending_after_failure=False)
    runtime, scheduler = _coordinator_scheduler(tmp_path, capture, monkeypatch)
    try:
        assert scheduler.schedule()
        assert _wait_for(
            lambda: scheduler._thread is None or not scheduler._thread.is_alive()
        )
        assert runtime.state is RuntimeState.IDLE
        assert capture.post_processing_pending is False
        assert session.active_marker_path.exists()
        assert runtime.dispatch(
            command("start", "start-after-late-pipeline-failure", surface="native")
        ).ok
        assert runtime.state is RuntimeState.RECORDING
    finally:
        scheduler.stop()
        runtime.shutdown()


def test_completion_waits_for_the_pipeline_finished_notification(
    tmp_path, monkeypatch
) -> None:
    session = _saved_gap_session(tmp_path, "capture-completion-notification")
    capture = _CoordinatorCapture(tmp_path, "resumable", pipeline_success=True)
    runtime, scheduler = _coordinator_scheduler(tmp_path, capture, monkeypatch)
    notification_entered = threading.Event()
    publish_notification = threading.Event()
    original_emit = runtime._emit

    def hold_pipeline_finished(name, **payload):
        if (
            name is EventName.PIPELINE_FINISHED
            and payload.get("recording_address") == session.session_dir.name
        ):
            notification_entered.set()
            assert publish_notification.wait(4)
        return original_emit(name, **payload)

    monkeypatch.setattr(runtime, "_emit", hold_pipeline_finished)
    try:
        assert scheduler.schedule()
        assert notification_entered.wait(2)
        assert runtime.state is RuntimeState.STOPPED
        assert capture._pipeline_thread is None
        assert not scheduler._completion_signals[
            session.session_dir.name
        ].event.is_set()
        assert scheduler._thread is not None and scheduler._thread.is_alive()
        publish_notification.set()
        assert _wait_for(lambda: session.session_dir.name in scheduler._completed)
        assert session.session_dir.name not in scheduler._admission_queue
    finally:
        publish_notification.set()
        scheduler.stop()
        runtime.shutdown()


def test_completion_removes_its_queue_identity_when_another_is_deferred(
    tmp_path, monkeypatch
) -> None:
    first = _saved_gap_session(tmp_path, "capture-first-completion")
    second = _saved_gap_session(tmp_path, "capture-second-completion")
    capture = _CoordinatorCapture(tmp_path, "resumable", pipeline_success=True)
    runtime, scheduler = _coordinator_scheduler(tmp_path, capture, monkeypatch)
    entered = {
        name: threading.Event()
        for name in (first.session_dir.name, second.session_dir.name)
    }
    release = {name: threading.Event() for name in entered}
    original_emit = runtime._emit

    def hold_each_finished(name, **payload):
        recording = payload.get("recording_address")
        if name is EventName.PIPELINE_FINISHED and recording in entered:
            entered[recording].set()
            assert release[recording].wait(4)
        return original_emit(name, **payload)

    monkeypatch.setattr(runtime, "_emit", hold_each_finished)
    try:
        assert scheduler.schedule()
        assert entered[first.session_dir.name].wait(2)
        with scheduler._condition:
            scheduler._admission_queue = [
                second.session_dir.name,
                first.session_dir.name,
            ]
        release[first.session_dir.name].set()

        assert entered[second.session_dir.name].wait(2)
        with scheduler._condition:
            assert scheduler._admission_queue == [second.session_dir.name]
        assert first.session_dir.name in scheduler._completed
        release[second.session_dir.name].set()
        assert _wait_for(
            lambda: (
                set(scheduler._completed)
                == {first.session_dir.name, second.session_dir.name}
            )
        )
        assert scheduler._admission_queue == []
    finally:
        for signal in release.values():
            signal.set()
        scheduler.stop()
        runtime.shutdown()


def test_protected_recovery_keeps_the_deliberate_human_wait(
    tmp_path, monkeypatch
) -> None:
    _saved_gap_session(tmp_path, "capture-human-recovery")
    capture = _CoordinatorCapture(tmp_path, "protected")
    runtime, scheduler = _coordinator_scheduler(tmp_path, capture, monkeypatch)
    try:
        assert scheduler.schedule()
        assert _wait_for(
            lambda: scheduler._thread is None or not scheduler._thread.is_alive()
        )

        assert runtime.state is RuntimeState.PROCESSING
        assert capture.post_processing_pending is True
        assert capture.postprocessing_resumable is False
        assert capture.begin_calls == 0
        blocked = runtime.dispatch(
            command("start", "start-during-human-recovery", surface="native")
        )
        assert not blocked.ok
        assert runtime.state is RuntimeState.PROCESSING
    finally:
        scheduler.stop()
        runtime.shutdown()
