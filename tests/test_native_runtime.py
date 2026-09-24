"""Focused contracts for the headless runtime owner."""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest

from scarecrow.aec_recovery import (
    FLAP_ABANDON_WARNING,
    MAX_RECOVERY_ATTEMPTS,
    UNAVAILABLE_WARNING,
)
from scarecrow.annotations import project_annotations
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    CommandName,
    DecisionKind,
    DecisionRequest,
    DecisionResult,
    DurableDecisionAdapter,
    EventName,
    QueueDecisionAdapter,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
    TUIDecisionAdapter,
    WriterLease,
)
from scarecrow.session import Session


class FakeCapture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def start(self, payload) -> object:
        self.calls.append(("start", dict(payload)))
        return "capture-1"

    def pause(self) -> object:
        self.calls.append(("pause", None))
        return None

    def resume(self) -> object:
        self.calls.append(("resume", None))
        return None

    def stop(self) -> object:
        self.calls.append(("stop", None))
        return "closed"

    def discard(self) -> object:
        self.calls.append(("discard", None))
        return "discarded"


class _HeadlessSession:
    def __init__(self, tmp_path) -> None:
        self.session_dir = tmp_path / "session"
        self.session_dir.mkdir()
        self.audio_path = self.session_dir / "audio.wav"
        self.audio_sys_path = self.session_dir / "audio_sys.wav"
        self.events: list[dict] = []
        self.finalized = False
        self.released = False
        self.pending_name = None
        self.flushes = 0
        self.boundaries: list[dict] = []

    def audio_path_for_segment(self, segment) -> object:
        return self.session_dir / f"audio_seg{segment}.wav"

    def audio_sys_path_for_segment(self, segment) -> object:
        return self.session_dir / f"audio_sys_seg{segment}.wav"

    def append_event(self, event) -> None:
        self.events.append(event)

    def set_pending_name(self, name) -> None:
        self.pending_name = name

    def force_flush(self) -> None:
        self.flushes += 1

    def write_end_header(self) -> None:
        self.events.append({"type": "session_end"})

    def write_segment_boundary(self, segment: int, elapsed: int) -> None:
        self.boundaries.append(
            {"type": "segment_boundary", "segment": segment, "elapsed": elapsed}
        )
        self.events.append(
            {"type": "segment_boundary", "segment": segment, "elapsed": elapsed}
        )

    def finalize(self) -> None:
        self.finalized = True

    def release_active_marker(self) -> None:
        self.released = True


class _HeadlessResource:
    def __init__(self, *, alive: bool = True) -> None:
        self.started = False
        self.stopped = False
        self.paused = False
        self.peak_level = 0.25
        self.is_alive = alive
        self.has_received_callback = alive
        self.buffer_seconds = 0.0
        self.drains = 0

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def pause(self, **_kwargs) -> None:
        self.paused = True

    def resume(self, **_kwargs) -> None:
        self.paused = False

    def ingest_frames(self, _frames) -> None:
        pass

    def drain_to_silence(self) -> None:
        self.drains += 1


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ProgressResource(_HeadlessResource):
    def __init__(self, clock: _FakeClock) -> None:
        super().__init__()
        self.capture_progress = {
            "started_at": clock(),
            "first_frame_at": 0.0,
            "last_frame_at": 0.0,
            "frame_count": 0,
            "last_write_at": 0.0,
            "write_count": 0,
            "write_failed": False,
        }


@pytest.fixture()
def liveness_fixture():
    clock = _FakeClock()
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._started_at = clock()
    owner._aec_liveness_started_at = clock()
    owner._audio_recorder = _ProgressResource(clock)
    return clock, owner, events


def _liveness_messages(events: list) -> list[str]:
    return [
        str(event.payload["message"])
        for event in events
        if event.name in {EventName.WARNING, EventName.ERROR}
    ]


def test_liveness_reports_no_first_frame_after_warmup(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    clock.advance(9.9)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []

    clock.advance(0.1)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "Capture failure: mic delivered no frames within 10s"
    ]


def test_liveness_reports_mid_session_stall_and_rearms_replacement(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    progress = owner._audio_recorder.capture_progress
    progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    clock.advance(2.0)
    owner._monitor_capture_liveness()
    assert "Capture failure: mic frames stalled for 2s" in _liveness_messages(events)

    owner._audio_recorder = _ProgressResource(clock)
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1
    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert (
        _liveness_messages(events).count(
            "Capture failure: mic delivered no frames within 10s"
        )
        == 1
    )


def test_liveness_resume_rearms_startup_grace(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1

    owner._paused = True
    owner._elapsed = 10
    owner.resume()
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1

    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 2


def test_liveness_uses_frames_not_energy_and_suppresses_pause_and_mute(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    progress = owner._audio_recorder.capture_progress
    progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=4,
        last_write_at=clock(),
        write_count=4,
    )
    owner._audio_recorder.peak_level = 0.0
    clock.advance(1.0)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []

    owner._paused = True
    clock.advance(20.0)
    owner._monitor_capture_liveness()
    owner._paused = False
    owner._mic_muted = True
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []


def test_liveness_reports_writer_stall_while_callbacks_continue(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    progress = owner._audio_recorder.capture_progress
    progress.update(
        first_frame_at=clock(),
        last_frame_at=clock() + 4.0,
        frame_count=8,
        last_write_at=clock(),
        write_count=1,
    )
    clock.advance(4.0)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "Archive failure: mic writer made no progress for 4s"
    ]


def test_liveness_reports_disk_failure_distinctly(liveness_fixture) -> None:
    _clock, owner, events = liveness_fixture
    owner._audio_recorder.capture_progress["write_failed"] = True
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "Archive failure: mic audio file write failed"
    ]


def test_liveness_reports_aec_only_loss_while_raw_capture_is_healthy(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    owner._audio_recorder.capture_progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    owner._aec_capture = _HeadlessResource()
    owner._aec_capture.seconds_since_last_callback = 2.0
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "AEC degraded: cleaned microphone frames stalled; continuing with raw mic"
    ]


class _RestartSensitiveAEC(_HeadlessResource):
    def __init__(self) -> None:
        super().__init__(alive=False)
        self.restart_count = 0

    def restart_stream(self) -> None:
        self.restart_count += 1


class _HeadlessBatch:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.pause_sources: list[tuple[object, object]] = []

    def poll_drain(self, _mic, _system, _elapsed) -> None:
        self.calls.append("poll")

    def pause_drain(self, _mic, _system, _elapsed) -> None:
        self.calls.append("pause-drain")
        self.pause_sources.append((_mic, _system))

    def flush_final(self, _mic, _system, *, include_ui) -> None:
        assert include_ui is False
        self.calls.append("flush")

    def shutdown(self, *, wait) -> None:
        assert wait is True
        self.calls.append("shutdown")


class _BlockingPauseBatch(_HeadlessBatch):
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.fail = fail
        self.pause_args: list[tuple[object, object, int]] = []

    def pause_drain(self, mic, system, elapsed) -> None:
        self.calls.append("pause-drain")
        self.pause_args.append((mic, system, elapsed))
        self.entered.set()
        assert self.release.wait(2.0)
        self.finished.set()
        if self.fail:
            raise RuntimeError("pause drain failed")


class _RotatingHeadlessBatch(_HeadlessBatch):
    """Batch fake exposing the TUI rotation seams (`BatchCoordinator`)."""

    def __init__(self) -> None:
        super().__init__()
        self.boundary_drain_calls: list[tuple[object, object, int]] = []
        self.reap_count = 0
        self.reset_windows_calls: list[int] = []
        self.both_done_result = True

    def boundary_drain(self, mic, system, elapsed, *, check_busy=False) -> None:
        self.calls.append("boundary-drain")
        self.boundary_drain_calls.append((mic, system, elapsed))

    def both_done(self) -> bool:
        self.calls.append("both-done")
        return self.both_done_result

    def reap(self) -> None:
        self.calls.append("reap")
        self.reap_count += 1

    def reset_windows(self, elapsed: int) -> None:
        self.calls.append("reset-windows")
        self.reset_windows_calls.append(elapsed)

    def pending(self) -> list:
        return []

    def set_ignore_results(self, value) -> None:
        self.calls.append(f"ignore={value}")


class _FinalTranscriptBatch(_HeadlessBatch):
    def __init__(self, owner: ScarecrowHeadlessCaptureOwner) -> None:
        super().__init__()
        self.owner = owner

    def flush_final(self, _mic, _system, *, include_ui) -> None:
        self.calls.append("flush")
        self.owner._on_batch_transcript(
            "final words", 12, include_ui=include_ui, source="mic"
        )


class _HeadlessTranscriber:
    is_ready = True

    def bind(self, _bindings) -> None:
        pass

    def shutdown(self) -> None:
        pass


def command(name: str, request_id: str = "r1", **payload: object) -> RuntimeCommand:
    return RuntimeCommand(CommandName(name), request_id, payload)


def test_owner_lifecycle_has_one_capture_writer() -> None:
    capture = FakeCapture()
    owner = RuntimeCoordinator(capture=capture, owner_id="tui")

    assert owner.dispatch(command("start", session="a")).ok
    assert owner.state is RuntimeState.RECORDING
    assert owner.dispatch(command("pause", "r2")).ok
    assert owner.dispatch(command("resume", "r3")).ok
    assert owner.dispatch(command("stop", "r4")).ok
    assert owner.state is RuntimeState.STOPPED
    assert [name for name, _ in capture.calls] == ["start", "pause", "resume", "stop"]

    second = RuntimeCoordinator(
        capture=FakeCapture(), writer_lease=owner.writer_lease, owner_id="bridge"
    )
    assert second.dispatch(command("start", "r5")).ok
    assert second.dispatch(command("stop", "r6")).ok


def test_invalid_lifecycle_command_is_typed_and_does_not_call_capture() -> None:
    capture = FakeCapture()
    owner = RuntimeCoordinator(capture=capture)
    result = owner.dispatch(command("pause"))
    assert not result.ok
    assert result.error_code.value == "invalid_state"
    assert capture.calls == []


def test_live_events_are_bounded_and_meter_is_coalesced() -> None:
    owner = RuntimeCoordinator(event_capacity=4)
    for index in range(30):
        owner.emit_meter(index / 30, elapsed=index)
    owner.emit_status("still recording")
    owner.emit_transcript("hello", elapsed=1.0, final=True)
    events = owner.drain_events()
    assert len(events) <= 4
    assert sum(event.name is EventName.METER for event in events) <= 1
    assert any(event.name is EventName.TRANSCRIPT for event in events)
    assert owner.events.dropped > 0


def test_decisions_are_bidirectional_without_terminal_access() -> None:
    owner = RuntimeCoordinator()
    result_holder: list[object] = []

    def request() -> None:
        result_holder.append(
            owner.request_decision(
                DecisionKind.SPEAKER,
                "Who is speaking?",
                options=("Dave", "Guest"),
                timeout=1.0,
            )
        )

    worker = threading.Thread(target=request)
    worker.start()
    deadline = time.monotonic() + 1.0
    pending = []
    while time.monotonic() < deadline and not pending:
        pending = owner.decision_adapter.pending()
        time.sleep(0.01)
    assert len(pending) == 1
    request_id = pending[0].request_id
    response = owner.dispatch(
        RuntimeCommand(
            CommandName.DECISION,
            "answer",
            {"request_id": request_id, "kind": "speaker", "value": "Dave"},
        )
    )
    assert response.ok
    worker.join(timeout=1.0)
    assert result_holder and result_holder[0].value == "Dave"
    assert any(
        event.name is EventName.DECISION_REQUEST for event in owner.drain_events()
    )


def test_durable_decision_replays_once_and_duplicate_resolution_is_accepted(
    tmp_path,
) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("original-id", DecisionKind.SUMMARY, "Review", ("accept",))
    assert adapter.request(item) is None
    assert (tmp_path / ".native-decisions" / "original-id.json").exists()

    relaunched = DurableDecisionAdapter()
    relaunched.bind_session(tmp_path)
    assert [value.request_id for value in relaunched.replay()] == ["original-id"]
    assert relaunched.replay() == []
    result = DecisionResult("original-id", DecisionKind.SUMMARY, "accept")
    assert relaunched.resolve(result)
    assert not (tmp_path / ".native-decisions" / "original-id.json").exists()
    assert (tmp_path / ".native-decisions" / "resolved" / "original-id.json").exists()
    assert relaunched.resolve(result)


def test_durable_rejected_decision_is_retried_for_same_request_id(tmp_path) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("retry-id", DecisionKind.SUMMARY, "Review", ("accept",))
    assert adapter.request(item) is None
    assert adapter.resolve(
        DecisionResult("retry-id", DecisionKind.SUMMARY, "reject", accepted=False)
    )
    assert (tmp_path / ".native-decisions" / "retry-id.json").exists()
    assert not (tmp_path / ".native-decisions" / "resolved" / "retry-id.json").exists()

    assert adapter.request(item) is None
    assert adapter.resolve(DecisionResult("retry-id", DecisionKind.SUMMARY, "accept"))
    assert not (tmp_path / ".native-decisions" / "retry-id.json").exists()
    assert (tmp_path / ".native-decisions" / "resolved" / "retry-id.json").exists()


def test_durable_false_resolved_receipt_replays_as_unresolved(tmp_path) -> None:
    resolved = tmp_path / ".native-decisions" / "resolved"
    resolved.mkdir(parents=True)
    (resolved / "legacy-id.json").write_text(
        json.dumps(
            {
                "request_id": "legacy-id",
                "kind": "summary",
                "value": "reject",
                "accepted": False,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("legacy-id", DecisionKind.SUMMARY, "Review", ("accept",))
    assert adapter.request(item) is None
    assert [value.request_id for value in adapter.pending()] == ["legacy-id"]
    assert (tmp_path / ".native-decisions" / "legacy-id.json").exists()
    assert adapter.resolve(DecisionResult("legacy-id", DecisionKind.SUMMARY, "accept"))
    assert not (tmp_path / ".native-decisions" / "legacy-id.json").exists()
    resolved_data = json.loads(
        (tmp_path / ".native-decisions" / "resolved" / "legacy-id.json").read_text(
            encoding="utf-8"
        )
    )
    assert resolved_data["accepted"] is True


def test_durable_decision_rejects_wrong_kind_without_resolving(tmp_path) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("kind-check", DecisionKind.SUMMARY, "Review")
    adapter.request(item)
    assert not adapter.resolve(
        DecisionResult("kind-check", DecisionKind.TASK, "accept")
    )
    assert (tmp_path / ".native-decisions" / "kind-check.json").exists()
    assert not (
        tmp_path / ".native-decisions" / "resolved" / "kind-check.json"
    ).exists()


def test_decision_wait_stamps_atomic_marker_with_resume_context(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    runtime = RuntimeCoordinator(capture=owner)

    assert (
        runtime.request_decision(
            DecisionKind.SPEAKER,
            "Name cluster",
            request_id="speaker-1-SPEAKER_00",
            context={"segment": 1, "cluster": "SPEAKER_00"},
            timeout=0.01,
        )
        is None
    )
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    assert marker["phase"] == "awaiting-decision"
    assert marker["decision"] == {
        "request_id": "speaker-1-SPEAKER_00",
        "kind": "speaker",
        "context": {"segment": 1, "cluster": "SPEAKER_00"},
    }


def test_processing_stop_is_completed_by_owned_worker_callback() -> None:
    finished = threading.Event()

    class AsyncCapture(FakeCapture):
        post_processing_pending = True

        def begin_postprocessing(self, callback) -> bool:
            def run() -> None:
                callback(True, None)
                finished.set()

            threading.Thread(target=run, daemon=True).start()
            return True

    runtime = RuntimeCoordinator(capture=AsyncCapture())
    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("stop", "stop"))
    assert response.ok and response.state is RuntimeState.PROCESSING
    assert runtime.start_pending_postprocessing()
    assert finished.wait(1.0)
    assert runtime.state is RuntimeState.STOPPED
    assert any(
        event.name is EventName.PIPELINE_FINISHED for event in runtime.drain_events()
    )


@pytest.mark.parametrize(
    ("command_name", "expected_action"),
    [("skip_processing", "skip"), ("discard_processing", "discard")],
)
def test_processing_control_unblocks_pending_decision_exactly_once(
    command_name: str, expected_action: str
) -> None:
    class ProcessingCapture(FakeCapture):
        post_processing_pending = True

        def request_processing_control(self, action: str) -> dict[str, object]:
            self.calls.append(("processing-control", action))
            return {"action": action, "pending": True}

    adapter = QueueDecisionAdapter()
    capture = ProcessingCapture()
    runtime = RuntimeCoordinator(capture=capture, decision_adapter=adapter)
    runtime._state = RuntimeState.PROCESSING
    result_holder: list[DecisionResult | None] = []
    waiter = threading.Thread(
        target=lambda: result_holder.append(
            runtime.request_decision(
                DecisionKind.SUMMARY,
                "Review summary",
                request_id="processing-control-review",
                timeout=1,
            )
        )
    )
    waiter.start()
    deadline = time.monotonic() + 1
    while not adapter.has_request("processing-control-review"):
        assert time.monotonic() < deadline
        time.sleep(0.01)

    response = runtime.dispatch(command(command_name, "control-request"))

    assert response.ok
    assert response.payload == {
        "action": expected_action,
        "pending": True,
        "decisions_unblocked": 1,
    }
    waiter.join(timeout=1)
    assert not waiter.is_alive()
    assert len(result_holder) == 1
    assert result_holder[0] is not None
    assert result_holder[0].value == {"action": expected_action}
    assert adapter.resolve_processing_control(expected_action) == 0
    assert capture.calls == [("processing-control", expected_action)]
    statuses = [
        event
        for event in runtime.drain_events()
        if event.name is EventName.STATUS
        and event.payload.get("processing_control") == expected_action
    ]
    assert len(statuses) == 1
    assert statuses[0].payload["pending"] is True


@pytest.mark.parametrize(
    ("method", "kind"),
    [
        ("request_speaker_decision", DecisionKind.SPEAKER),
        ("request_summary_decision", DecisionKind.SUMMARY),
        ("request_task_decision", DecisionKind.TASK),
    ],
)
def test_tui_and_native_decision_services_cover_all_typed_kinds(method, kind) -> None:
    """Both presentation adapters expose the same typed decision surface."""

    def answer(request):
        return DecisionResult(
            request.request_id,
            request.kind,
            f"{request.kind.value}-answer",
        )

    adapters = (
        QueueDecisionAdapter(on_request=answer),
        TUIDecisionAdapter(on_request=answer),
    )
    for adapter in adapters:
        runtime = RuntimeCoordinator(decision_adapter=adapter)
        result = getattr(runtime, method)("choose", options=("yes",))
        assert result is not None
        assert result.kind is kind


def test_command_message_accepts_typed_payload() -> None:
    parsed = RuntimeCommand.from_message(
        {
            "version": 1,
            "type": "command",
            "command": "task",
            "id": 7,
            "text": "Call back",
        }
    )
    assert parsed.name is CommandName.TASK
    assert parsed.request_id == "7"
    assert parsed.payload == {"text": "Call back"}


def test_writer_lease_rejects_competing_owner() -> None:
    lease = WriterLease()
    lease.acquire("tui")
    with pytest.raises(RuntimeError):
        lease.acquire("bridge")
    lease.release("tui")
    lease.acquire("bridge")


def test_concrete_headless_owner_shares_capture_batching_and_marker_teardown(
    tmp_path,
) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _HeadlessBatch()
    handle = type("Tap", (), {"sample_rate": 48_000})()

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=handle,
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    runtime = RuntimeCoordinator(capture=owner)

    assert runtime.dispatch(command("start", session_name="native")).ok
    owner.poll(2)
    assert mic.started and system.started and aec.started
    assert batch.calls == ["poll"]
    assert any(event.name is EventName.METER for event in runtime.drain_events())

    assert runtime.dispatch(command("pause", "pause")).ok
    assert runtime.dispatch(command("resume", "resume")).ok
    assert runtime.dispatch(command("stop", "stop")).ok
    assert batch.calls[-3:] == ["pause-drain", "flush", "shutdown"]
    assert session.finalized and not session.released
    assert owner.post_processing_pending

    # Marker release is a phase-2 boundary, not part of audio stop or runtime
    # shutdown. The explicit completion hook closes it after post-processing.
    runtime.shutdown()
    assert not session.released
    assert owner.post_processing_pending
    owner.complete_postprocessing()
    assert session.released
    assert not owner.post_processing_pending


def test_paused_poll_keeps_meters_zero_after_pause(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
    )
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)

    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause", "pause")).ok
    owner.poll(elapsed=2)

    meters = [event for event in events if event.name is EventName.METER]
    assert meters[-1].payload["mic"] == 0.0
    assert meters[-1].payload["system"] == 0.0


def test_lifecycle_fenced_poll_emits_meter_without_vad_or_recovery(
    tmp_path,
) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok
    fenced: list[str] = []
    fixture.owner.recover_aec_if_dead = (  # type: ignore[method-assign]
        lambda: fenced.append("recovery")
    )

    entered = threading.Event()
    release = threading.Event()
    handle = fixture.runtime.lifecycle.dispatch_operation(
        OperationKind.ROTATION,
        lambda _token: (entered.set(), release.wait(1.0))[1],
        operation_id="meter-fence",
    )
    assert entered.wait(1.0)
    fixture.owner.poll(elapsed=2)

    assert fixture.batch.calls == []
    assert fenced == []
    assert any(event.name is EventName.METER for event in fixture.events)

    release.set()
    assert handle.wait(1.0).ok


def test_processing_skip_preserves_session_and_discard_moves_after_stage_exit(
    tmp_path,
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=True)
    owner._session = session
    owner._segment = 2
    owner._post_processing_pending = True

    skipped = owner.request_processing_control("skip")
    control_path = session.session_dir / ".native-processing-control.json"
    assert skipped == {"action": "skip", "pending": True}
    assert json.loads(control_path.read_text(encoding="utf-8")) == {
        "action": "skip",
        "n_segments": 2,
        "requested_at": json.loads(control_path.read_text(encoding="utf-8"))[
            "requested_at"
        ],
        "skip_summary": False,
        "sys_audio_enabled": True,
        "version": 1,
    }
    assert session.session_dir.exists()

    escalated = owner.request_processing_control("discard")
    assert escalated["action"] == "discard"
    target = owner.finish_processing_control("discard")

    assert target is not None
    discarded = tmp_path / ".discarded" / session.session_dir.name
    assert target == str(discarded)
    assert discarded.exists()
    assert not session.session_dir.exists()
    assert not (discarded / ".active").exists()
    assert not owner.post_processing_pending


def test_processing_control_persists_before_stop_marks_pipeline_pending(
    tmp_path,
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._recording = True
    owner._post_processing_pending = False
    runtime = RuntimeCoordinator(capture=owner)
    runtime._state = RuntimeState.PROCESSING

    response = runtime.dispatch(command("skip_processing", "early-control"))

    assert response.ok
    assert response.payload["action"] == "skip"
    assert owner.processing_control() == "skip"


@pytest.mark.parametrize(
    "payload",
    ["not json", '{"version":2,"action":"skip"}', '{"version":1,"action":"x"}'],
)
def test_processing_control_rejects_malformed_state(tmp_path, payload) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner()
    owner._session = session
    (session.session_dir / ".native-processing-control.json").write_text(
        payload, encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match="processing control is malformed"):
        owner.processing_control()


def test_discard_move_failure_keeps_protected_session_for_retry(
    tmp_path, monkeypatch
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner()
    owner._session = session
    owner._post_processing_pending = True
    owner.request_processing_control("discard")
    original_rename = type(session.session_dir).rename

    def fail_target_rename(path, target):
        if path == session.session_dir:
            raise OSError("synthetic move failure")
        return original_rename(path, target)

    monkeypatch.setattr(type(session.session_dir), "rename", fail_target_rename)

    with pytest.raises(OSError, match="synthetic move failure"):
        owner.finish_processing_control("discard")

    assert session.session_dir.exists()
    assert session.active_marker_path.exists()
    assert owner.processing_control() == "discard"
    assert owner.post_processing_pending


def test_recovered_pipeline_honors_persisted_processing_control(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    session.finalize()
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")
    (session.session_dir / ".native-processing-control.json").write_text(
        json.dumps(
            {
                "version": 1,
                "action": "skip",
                "n_segments": 3,
                "sys_audio_enabled": True,
                "skip_summary": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing() == "resumable"
    assert owner.processing_control() == "skip"
    checkpoint = json.loads(
        (session.session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )
    assert checkpoint == {
        "version": 1,
        "completed": [],
        "n_segments": 3,
        "sys_audio_enabled": True,
        "skip_summary": False,
    }


def _finalized_protected_session(recordings: Path, *, n_segments: int = 2) -> Session:
    session = Session(base_dir=recordings)
    session.finalize()
    (session.session_dir / ".native-processing-control.json").write_text(
        json.dumps(
            {
                "version": 1,
                "action": "skip",
                "n_segments": n_segments,
                "sys_audio_enabled": True,
                "skip_summary": False,
            }
        ),
        encoding="utf-8",
    )
    return session


def _mark_not_live(session: Session) -> None:
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")


def _write_closed_wav(path: Path) -> None:
    """Make a small real RIFF/WAV fixture without touching audio hardware."""
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * 16)


def test_recover_interrupted_recording_creates_checkpoint_only_for_closed_wavs(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    transcript_before = session.transcript_path.read_text(encoding="utf-8")
    _mark_not_live(session)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "resumable"

    checkpoint = json.loads(
        (session.session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )
    assert checkpoint == {
        "version": 1,
        "completed": [],
        "n_segments": 1,
        "sys_audio_enabled": True,
        "skip_summary": False,
    }
    assert session.transcript_path.read_text(encoding="utf-8") == transcript_before
    assert session.audio_path.exists() and session.audio_sys_path.exists()


@pytest.mark.parametrize("corrupt,incomplete", [(True, False), (False, True)])
def test_recover_interrupted_recording_refuses_corrupt_or_incomplete_wavs(
    tmp_path, monkeypatch, corrupt, incomplete
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    if corrupt:
        session.audio_path.write_bytes(b"not a wav")
    else:
        _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    if incomplete:
        session.audio_path.with_name("audio.wav.incomplete").touch()
    transcript_before = session.transcript_path.read_text(encoding="utf-8")
    _mark_not_live(session)
    marker_before = session.active_marker_path.read_text(encoding="utf-8")
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"

    assert "manual recovery required" in (owner.recovery_warning or "")
    assert not (session.session_dir / ".native-pipeline.json").exists()
    assert session.active_marker_path.read_text(encoding="utf-8") == marker_before
    assert session.transcript_path.read_text(encoding="utf-8") == transcript_before


def test_startup_discovery_leaves_plain_interrupted_recording_for_explicit_review(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _write_closed_wav(session.audio_path)
    _mark_not_live(session)
    marker_before = session.active_marker_path.read_text(encoding="utf-8")
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing() is None

    assert not (session.session_dir / ".native-pipeline.json").exists()
    assert session.active_marker_path.read_text(encoding="utf-8") == marker_before


def test_recover_postprocessing_targets_named_session_leaving_others_untouched(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    older = _finalized_protected_session(recordings, n_segments=3)
    time.sleep(0.01)
    newer = _finalized_protected_session(recordings, n_segments=5)
    _mark_not_live(older)
    _mark_not_live(newer)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(older.session_dir.name) == "resumable"

    assert owner.session.session_dir == older.session_dir
    checkpoint = json.loads(
        (older.session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )
    assert checkpoint["n_segments"] == 3
    assert not (newer.session_dir / ".native-pipeline.json").exists()
    newer_marker = json.loads(newer.active_marker_path.read_text(encoding="utf-8"))
    assert newer_marker["pid"] == 2_000_000_000


def test_recover_postprocessing_refuses_marker_owned_by_live_process(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = _finalized_protected_session(recordings)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"

    assert owner.recovery_warning is not None
    assert "ownership changed" in owner.recovery_warning
    assert owner.session is None


def test_recover_command_refuses_with_busy_while_recording() -> None:
    capture = FakeCapture()
    runtime = RuntimeCoordinator(capture=capture)

    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("recover", session_dir="whatever"))

    assert not response.ok
    assert response.error_code is RuntimeErrorCode.BUSY
    assert capture.calls == [("start", {})]


def test_recover_command_dispatches_targeted_recovery_and_resumes_pipeline() -> None:
    class RecoveringCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.recovered_with: str | None = None
            self.post_processing_pending = True
            self.recovery_warning = None

        def recover_postprocessing(self, session_name: str) -> str | None:
            self.recovered_with = session_name
            return "resumable"

        def begin_postprocessing(self, callback) -> bool:
            self.calls.append(("begin_postprocessing", None))
            return True

    capture = RecoveringCapture()
    runtime = RuntimeCoordinator(capture=capture)

    response = runtime.dispatch(command("recover", session_dir="2026-09-10-030000"))

    assert response.ok
    assert capture.recovered_with == "2026-09-10-030000"
    assert ("begin_postprocessing", None) in capture.calls


@pytest.mark.parametrize(
    ("command_name", "action", "final_state"),
    [
        ("skip_processing", "skip", RuntimeState.STOPPED),
        ("discard_processing", "discard", RuntimeState.DISCARDED),
    ],
)
def test_processing_control_commands_acknowledge_before_current_stage_exits(
    tmp_path, monkeypatch, command_name, action, final_state
) -> None:
    from scarecrow.pipeline import NativePipelineControlRequestedError

    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._post_processing_pending = True
    runtime = RuntimeCoordinator(capture=owner)
    runtime._state = RuntimeState.PROCESSING
    runtime._postprocessing_ready = True
    stage_started = threading.Event()
    allow_stage_exit = threading.Event()
    pipeline_finished = threading.Event()

    def blocked_pipeline(*_args, processing_control, **_kwargs):
        stage_started.set()
        assert allow_stage_exit.wait(1)
        raise NativePipelineControlRequestedError(processing_control())

    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline", blocked_pipeline
    )
    runtime.bind_event_sink(
        lambda event: (
            pipeline_finished.set()
            if event.name is EventName.PIPELINE_FINISHED
            else None
        )
    )
    assert runtime.start_pending_postprocessing()
    assert stage_started.wait(1)

    response = runtime.dispatch(command(command_name, "control"))

    assert response.ok
    assert response.payload["action"] == action
    assert not pipeline_finished.is_set()
    assert session.session_dir.exists()
    allow_stage_exit.set()
    assert pipeline_finished.wait(1)
    assert runtime.state is final_state
    events = runtime.drain_events()
    finished = next(
        event for event in events if event.name is EventName.PIPELINE_FINISHED
    )
    assert finished.payload["processing_skipped"] is (action == "skip")
    assert finished.payload["discarded"] is (action == "discard")
    if action == "skip":
        assert session.session_dir.exists()
        assert not session.active_marker_path.exists()
    else:
        discarded = tmp_path / ".discarded" / session.session_dir.name
        assert discarded.exists()
        assert not (discarded / ".active").exists()


def test_annotations_are_persisted_with_provenance(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok

    for kind in ("name", "note", "context", "task", "speaker"):
        response = runtime.dispatch(command(kind, kind, text=f"{kind} value"))
        assert response.ok

    notes = [event for event in session.events if event.get("type") == "note"]
    assert [event["tag"] for event in notes] == [
        "NAME",
        "NOTE",
        "CONTEXT",
        "TASK",
        "SPEAKERS",
    ]
    assert session.pending_name == "name value"
    assert all(event["source"] == "native" for event in notes)
    assert all(isinstance(event["elapsed"], int) for event in notes)
    assert all("T" in event["timestamp"] for event in notes)
    assert session.flushes == 5


def test_annotation_projector_preserves_creation_and_safe_noops() -> None:
    """Projection is append-only, deterministic, and safe on hostile history."""
    history = [
        {"type": "transcript", "text": "keep this", "elapsed": 1},
        {
            "type": "note",
            "tag": "TASK",
            "text": "original",
            "annotation_id": "task-1",
            "timestamp": "created",
            "elapsed": 2,
            "source": "native",
        },
        {"type": "note", "tag": "NOTE", "text": "legacy"},
        {
            "type": "annotation_update",
            "annotation_id": "task-1",
            "operation_id": "update-1",
            "text": "edited",
            "timestamp": "edited-at",
            "elapsed": 3,
            "source": "mac",
            "tag": "NOTE",
        },
        {
            "type": "annotation_update",
            "annotation_id": "task-1",
            "operation_id": "update-1",
            "text": "duplicate must not apply",
        },
        {
            "type": "annotation_update",
            "annotation_id": "missing",
            "operation_id": "missing-1",
            "text": "missing target",
        },
        {"type": "annotation_delete", "annotation_id": "task-1"},
    ]

    projected = project_annotations(history)
    task = next(event for event in projected if event.get("annotation_id") == "task-1")
    assert [event["type"] for event in projected] == ["transcript", "note", "note"]
    assert task["tag"] == "TASK"
    assert task["text"] == "edited"
    assert task["timestamp"] == "created"
    assert task["elapsed"] == 2
    assert task["source"] == "native"
    assert task["mutation"] == {
        "type": "annotation_update",
        "operation_id": "update-1",
        "source": "mac",
        "timestamp": "edited-at",
        "elapsed": 3,
    }
    assert projected[-1]["text"] == "legacy"
    assert project_annotations(projected) == projected


def test_annotation_projector_deletes_and_rejects_malformed_creates() -> None:
    history = [
        {"type": "note", "tag": "NAME", "text": "first", "annotation_id": "one"},
        {"type": "note", "tag": "NAME", "text": "second", "annotation_id": "two"},
        {"type": "annotation_delete", "annotation_id": "two", "operation_id": "d2"},
        {"type": "annotation_delete", "annotation_id": "two", "operation_id": "d3"},
        {"type": "annotation_delete", "annotation_id": "one", "operation_id": "d1"},
        {"type": "note", "tag": "TASK", "annotation_id": "bad"},
    ]
    assert project_annotations(history) == []


def test_runtime_annotation_mutations_refresh_pending_name(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("name", text="First", annotation_id="name-1")).ok
    assert runtime.dispatch(command("name", text="Second", annotation_id="name-2")).ok
    assert session.pending_name == "Second"
    assert runtime.dispatch(
        command("annotation_delete", annotation_id="name-2", operation_id="delete-2")
    ).ok
    assert session.pending_name == "First"
    assert runtime.dispatch(
        command("annotation_delete", annotation_id="name-1", operation_id="delete-1")
    ).ok
    assert session.pending_name is None
    assert [event["type"] for event in session.events[-2:]] == [
        "annotation_delete",
        "annotation_delete",
    ]


def test_annotation_snapshot_replays_the_durable_projection(tmp_path) -> None:
    """Task 2.1 / reconnect replay.

    A Mac client keeps its annotation list optimistically, so a client that
    attaches mid-session — or reconnects after a dropped socket — knows
    nothing about what is durable. The snapshot is the only correct answer:
    reissuing the mutation commands would duplicate operations, and trusting
    the client's local list would resurrect deleted notes.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    empty = runtime.dispatch(command("annotations"))
    assert empty.ok and empty.payload["annotations"] == []
    assert empty.payload["revision"] == 0

    assert runtime.dispatch(command("note", text="one", annotation_id="a1")).ok
    assert runtime.dispatch(command("note", text="two", annotation_id="a2")).ok
    assert runtime.dispatch(command("note", text="three", annotation_id="a3")).ok
    assert runtime.dispatch(
        command(
            "annotation_update",
            annotation_id="a2",
            text="two edited",
            operation_id="op-1",
        )
    ).ok
    assert runtime.dispatch(
        command("annotation_delete", annotation_id="a3", operation_id="op-2")
    ).ok

    snapshot = runtime.dispatch(command("annotations"))
    assert snapshot.ok
    items = snapshot.payload["annotations"]
    # Matches durable create/update/delete history: the edit is applied, the
    # delete is honored, and nothing is duplicated.
    assert [(i["annotation_id"], i["text"]) for i in items] == [
        ("a1", "one"),
        ("a2", "two edited"),
    ]
    assert snapshot.payload["revision"] == 5
    assert snapshot.payload["session_id"] == str(session.session_dir)


def test_annotation_snapshot_revision_only_advances_on_applied_changes(
    tmp_path,
) -> None:
    """A rejected duplicate must not look like fresh state.

    The revision is what a reconnecting client uses to decide whether a
    snapshot is newer than its own edit. If a no-op mutation bumped it, a
    stale snapshot would out-rank a real local change.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("note", text="one", annotation_id="a1")).ok
    first = runtime.dispatch(command("annotations")).payload["revision"]

    # Replayed operation id — the projector already treats it as a no-op.
    assert runtime.dispatch(
        command(
            "annotation_update", annotation_id="a1", text="edited", operation_id="op-1"
        )
    ).ok
    applied = runtime.dispatch(command("annotations")).payload["revision"]
    assert applied == first + 1

    replay = runtime.dispatch(
        command(
            "annotation_update",
            annotation_id="a1",
            text="edited again",
            operation_id="op-1",
        )
    )
    assert replay.ok
    assert replay.payload["result"]["applied"] is False
    assert runtime.dispatch(command("annotations")).payload["revision"] == applied
    # And the duplicate created no second item.
    assert len(runtime.dispatch(command("annotations")).payload["annotations"]) == 1


def test_annotation_snapshot_is_scoped_to_the_live_session(tmp_path) -> None:
    """A snapshot names its session so a reply from the previous one can be
    discarded instead of rendered as cross-session state."""
    sessions: list[_HeadlessSession] = []

    def _make_session(**_kwargs):
        root = tmp_path / f"run-{len(sessions)}"
        root.mkdir()
        session = _HeadlessSession(root)
        sessions.append(session)
        return session

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=_make_session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    owner.start({"surface": "native"})
    owner.append_annotation(
        "note", "first session", source="native", annotation_id="a1"
    )
    first = owner.annotation_snapshot()
    owner.stop()

    owner.start({"surface": "native"})
    second = owner.annotation_snapshot()

    assert first["session_id"] != second["session_id"]
    assert second["annotations"] == []
    assert second["revision"] == 0  # not carried across sessions


def test_annotation_snapshot_requires_an_active_capture() -> None:
    runtime = RuntimeCoordinator()
    response = runtime.dispatch(command("annotations"))
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_STATE


def test_operator_notices_reach_the_event_lane(tmp_path) -> None:
    """Saves and control changes echo into the native surface's event lane.

    The native transcript has a centre column for what the TUI splits between
    its banner row and its overlay panel.  Before this, only segment rotation
    reached it, so saving context produced a transient toast and nothing else.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    assert runtime.dispatch(command("start", surface="native")).ok

    assert runtime.dispatch(command("context", text="Q3 planning")).ok
    assert runtime.dispatch(command("task", text="")).ok
    assert runtime.dispatch(command("speaker", text="mic:Dave sys:Mike,Justin")).ok
    assert runtime.dispatch(command("mute", source="mic", muted=True)).ok
    assert runtime.dispatch(command("gain", source="mic", preset="high")).ok
    assert runtime.dispatch(command("pause")).ok
    assert runtime.dispatch(command("resume")).ok
    assert runtime.dispatch(command("flush")).ok

    lane = [
        event.payload["text"]
        for event in events
        if event.name is EventName.TRANSCRIPT and event.payload.get("source") == "event"
    ]
    assert lane == [
        "[CONTEXT] Q3 planning",
        "\u2691 [TASK] moment flagged",
        "[SPEAKERS] mic:Dave sys:Mike,Justin",
        "Speakers set \u2014 mic: Dave | sys: Mike, Justin",
        "Mic muted",
        "Mic gain \u2192 high",
        "Recording paused",
        "Recording resumed",
        "Flushed pending audio",
    ]
    # The lane is a live echo, not a second record: the durable copy is the
    # session's own ``note`` event, which must not gain transcript rows.
    assert not [
        event
        for event in session.events
        if event.get("type") == "transcript" and event.get("source") == "event"
    ]


def test_event_lane_notices_never_fail_the_command_they_describe() -> None:
    """A notice that cannot be rendered is dropped, not raised."""
    runtime = RuntimeCoordinator()

    class _Exploding:
        @property
        def elapsed(self):
            raise RuntimeError("elapsed unavailable")

    runtime.capture = _Exploding()
    runtime._emit_event_line("still fine")
    runtime._emit_event_line("   ")


def test_annotations_survive_owner_stop_in_canonical_jsonl(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok
    assert runtime.dispatch(command("name", "name", text="Parity Check")).ok
    assert runtime.dispatch(command("note", "note", text="Persist me")).ok
    assert runtime.dispatch(command("stop", "stop")).ok

    events = [
        json.loads(line)
        for line in session.transcript_path.read_text(encoding="utf-8").splitlines()
    ]
    annotations = [event for event in events if event.get("type") == "note"]
    assert [event["tag"] for event in annotations] == ["NAME", "NOTE"]
    assert [event["text"] for event in annotations] == ["Parity Check", "Persist me"]
    assert all(event["source"] == "native" for event in annotations)
    assert all("timestamp" in event and "elapsed" in event for event in annotations)


def test_native_stop_persists_and_emits_final_flush_transcript(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **kwargs: _FinalTranscriptBatch(kwargs["owner"]),
        sys_audio=False,
    )
    runtime_events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=runtime_events.append)

    assert runtime.dispatch(command("start", surface="native")).ok
    stopped = runtime.dispatch(command("stop", "stop"))
    assert stopped.ok

    events = [
        json.loads(line)
        for line in session.transcript_path.read_text(encoding="utf-8").splitlines()
    ]
    transcript = next(event for event in events if event.get("type") == "transcript")
    assert transcript["text"] == "final words"
    assert transcript["elapsed"] == 12
    emitted = next(
        event for event in runtime_events if event.name is EventName.TRANSCRIPT
    )
    assert emitted.payload == {
        "text": "final words",
        "source": "mic",
        "final": True,
        "elapsed": 12.0,
    }


def test_annotation_validation_and_invalid_state_are_typed() -> None:
    runtime = RuntimeCoordinator()
    assert runtime.dispatch(command("note", text="hello")).error_code.value == (
        "invalid_state"
    )
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("note", "empty", text="   ")).error_code.value == (
        "invalid_command"
    )
    oversized = "x" * 16_385
    assert (
        runtime.dispatch(command("note", "oversized", text=oversized)).error_code.value
        == "invalid_command"
    )


def test_force_flush_mute_gain_inventory_and_switch(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    mic._opened_device_id = 1
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _HeadlessBatch()
    switched: list[int] = []
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [
            {"name": "Output", "max_input_channels": 0},
            {"name": "Built-in Mic", "max_input_channels": 1},
        ],
        input_switcher=lambda device_id: switched.append(device_id) or "ok",
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("flush", "flush")).ok
    assert session.flushes == 1 and "pause-drain" in batch.calls
    assert runtime.dispatch(command("mute", "mute", source="mic", muted=True)).ok
    assert mic.paused and aec.paused
    assert batch.pause_sources[-1] == (aec, None)
    assert runtime.dispatch(command("mute", "unmute", source="mic", muted=False)).ok
    assert not mic.paused
    gain = runtime.dispatch(command("gain", "gain", source="sys", preset="high"))
    assert gain.ok and system._gain == 2.0
    inventory = runtime.dispatch(command("input_devices", "devices"))
    assert inventory.payload["devices"] == [{"id": 1, "name": "Built-in Mic"}]
    assert inventory.payload["active_device_id"] == 1
    unavailable = runtime.dispatch(
        command("switch_input", "missing-device", device_id=99)
    )
    assert unavailable.error_code.value == "unavailable"
    switch = runtime.dispatch(command("switch_input", "switch", device_id=1))
    assert switch.ok and switched == [1]


def test_explicit_factory_bundle_prepares_input_switch_with_injected_kwargs(
    tmp_path, monkeypatch
) -> None:
    """The native owner must adapt the public device command to the factory seam."""
    session = _HeadlessSession(tmp_path)
    old_mic = _HeadlessResource()
    old_aec = _HeadlessResource()
    new_mic = _HeadlessResource()
    replacement_aec = _HeadlessResource()
    batch = _HeadlessBatch()
    aec_resources = iter((old_aec, replacement_aec))
    switch_calls: list[dict[str, object]] = []

    def switcher(**kwargs):
        switch_calls.append(kwargs)
        return SimpleNamespace(mic_recorder=new_mic)

    factories = CaptureFactories(
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: old_mic,
        system_capture_factory=lambda **_kwargs: None,
        aec_factory=lambda **_kwargs: next(aec_resources),
        aggregate_factory=lambda **_kwargs: None,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [{"name": "USB Mic", "max_input_channels": 1}],
        input_switcher=switcher,
        destroy_aggregate_factory=lambda **_kwargs: None,
    )

    def fake_start_input_device(_recorder, **kwargs):
        return kwargs["device_id"]

    monkeypatch.setattr("scarecrow.devices.start_input_device", fake_start_input_device)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        factories=factories,
        batch_factory=lambda **_kwargs: batch,
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)

    assert runtime.dispatch(command("start")).ok
    switch = runtime.dispatch(command("switch_input", "switch", device_id=0))

    assert switch.ok
    assert owner.audio_recorder is new_mic
    assert switch_calls == [
        {
            "new_mic_path": session.audio_path_for_segment(2),
            "device_id": 0,
            "device_name": "USB Mic",
            "cfg": owner._default_cfg(),
            "mic_muted": False,
            "pre_futures": [],
            "old_recorder": old_mic,
            "start_recorder": False,
            "require_old_stop": True,
            "factories": factories,
        }
    ]


def test_mute_while_paused_changes_policy_without_resuming_hardware(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    aec = _HeadlessResource()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause", "pause")).ok
    assert mic.paused and aec.paused

    assert runtime.dispatch(command("mute", "mute-paused", source="mic", muted=True)).ok
    assert runtime.dispatch(
        command("mute", "unmute-paused", source="mic", muted=False)
    ).ok
    assert mic.paused and aec.paused

    assert runtime.dispatch(command("resume", "resume")).ok
    assert not mic.paused and not aec.paused


def _warmed_up_dead_aec_owner(tmp_path):
    """Owner whose AEC is past its warm-up and delivering nothing."""
    session = _HeadlessSession(tmp_path)
    raw_mic = _HeadlessResource()
    aec = _RestartSensitiveAEC()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: raw_mic,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    owner._started_at = time.monotonic() - owner._WARMUP_SECONDS - 0.1
    # AEC warmup is measured from its own start so a resumed or switched
    # capture gets a fresh cold-start allowance.
    owner._aec_liveness_started_at = owner._started_at
    return owner, runtime, raw_mic, aec


def _age_dead_aec(owner) -> None:
    """Advance past both gates a real session crosses by simply waiting.

    Tier 1 re-stamps the warm-up clock on every restart (that is the point),
    so a test that only clears the entry backoff sees exactly one restart and
    would pass a give-up assertion for the wrong reason.
    """
    owner._aec_policy.last_recovery_time = 0.0
    owner._aec_liveness_started_at = time.monotonic() - owner._WARMUP_SECONDS - 0.1


def test_dead_aec_restarts_in_place_before_degrading(tmp_path) -> None:
    """TASKS.md row 0a: the native owner used to give up on the FIRST dead
    observation, making the Mac app strictly worse than the TUI on the same
    hardware. Tier 1 must reopen the existing stream instead."""
    owner, runtime, raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)

    assert owner.recover_aec_if_dead() is True
    assert aec.restart_count == 1
    # STT stays on the durable raw archive while the AEC is not delivering.
    assert owner._stt_source() is raw_mic
    assert raw_mic.started and not raw_mic.stopped
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert "Echo cancellation dropped — recovering cleaned mic" in messages
    assert "AEC unavailable; continuing with raw mic" not in messages


def test_dead_aec_warns_once_per_episode_not_once_per_tick(tmp_path) -> None:
    owner, runtime, _raw_mic, _aec = _warmed_up_dead_aec_owner(tmp_path)
    for _ in range(2):
        _age_dead_aec(owner)
        owner.recover_aec_if_dead()
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert messages.count("Echo cancellation dropped — recovering cleaned mic") == 1


def test_dead_aec_stops_restarting_after_the_flap_cap(tmp_path) -> None:
    """The 2026-07-23 BT-switch storm: a capture that keeps dying seconds
    after each restart must stop churning the shared aggregate."""
    owner, runtime, _raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)
    for _ in range(MAX_RECOVERY_ATTEMPTS + 1):
        _age_dead_aec(owner)
        owner.recover_aec_if_dead()

    assert aec.restart_count == MAX_RECOVERY_ATTEMPTS
    assert owner._aec_policy.abandoned is True
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert FLAP_ABANDON_WARNING in messages

    # Latched: further ticks are silent no-ops for the rest of the session.
    _age_dead_aec(owner)
    assert owner.recover_aec_if_dead() is False
    assert aec.restart_count == MAX_RECOVERY_ATTEMPTS


def test_aec_recovery_backoff_rate_limits_restarts(tmp_path) -> None:
    owner, _runtime, _raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)
    assert owner.recover_aec_if_dead() is True
    # Same tick window: the entry backoff must swallow the second attempt.
    assert owner.recover_aec_if_dead() is False
    assert aec.restart_count == 1


def test_aec_recovery_is_a_noop_while_muted_or_paused(tmp_path) -> None:
    owner, _runtime, _raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)
    owner._mic_muted = True
    assert owner.recover_aec_if_dead() is False
    owner._mic_muted = False
    owner._paused = True
    assert owner.recover_aec_if_dead() is False
    assert aec.restart_count == 0


def test_tier1_restart_rearms_the_warmup_clock(tmp_path) -> None:
    """Otherwise the next tick judges the reopened stream against the dead
    instance's age and restarts it again immediately."""
    owner, _runtime, _raw_mic, _aec = _warmed_up_dead_aec_owner(tmp_path)
    before = owner._aec_liveness_started_at
    assert owner.recover_aec_if_dead() is True
    assert owner._aec_liveness_started_at > before

    owner._aec_policy.last_recovery_time = 0.0
    assert owner.recover_aec_if_dead() is False, "fresh stream is still warming up"


def test_absent_aec_replaces_the_instance_on_the_existing_handle(tmp_path) -> None:
    """Tier 2 must transfer the live aggregate handle, never build a second
    aggregate while the raw recorder is open (reverted 8ea48bd/c1b65b3)."""
    session = _HeadlessSession(tmp_path)
    raw_mic = _HeadlessResource()
    handle = object()
    built: list[object] = []

    class _DetachableAEC(_HeadlessResource):
        def __init__(self) -> None:
            super().__init__(alive=True)
            self.detached = False

        def detach_mic_tap_handle(self):
            self.detached = True
            return handle

    def _factory(**kwargs):
        capture = _DetachableAEC()
        built.append(kwargs.get("mic_tap_handle"))
        return capture

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: raw_mic,
        aec_factory=_factory,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    original = owner._aec_capture
    owner._started_at = time.monotonic() - owner._WARMUP_SECONDS - 0.1
    owner._aec_liveness_started_at = owner._started_at

    assert owner._aec_tier2_replace() is True
    assert original.detached is True
    assert built[-1] is handle, "the replacement reused the live handle"
    assert owner._aec_capture is not original
    assert owner.current_operation_token is None
    assert raw_mic.started and not raw_mic.stopped, "raw-mic fallback survived tier 2"


def test_tier2_with_no_handle_abandons_with_the_unavailable_message(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)

    class _HandlelessAEC(_HeadlessResource):
        def detach_mic_tap_handle(self):
            return None

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HandlelessAEC(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert owner._aec_tier2_replace() is False
    assert owner._aec_policy.abandoned is True
    assert owner.current_operation_token is None
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert UNAVAILABLE_WARNING in messages


def test_a_transient_tier2_failure_does_not_abandon_the_session(tmp_path) -> None:
    """A rebuild that raises must stay retryable.

    Abandoning on the first transient failure makes MAX_REBUILD_ATTEMPTS
    unreachable and reproduces the single-shot degrade this row replaced.
    """
    session = _HeadlessSession(tmp_path)

    class _ExplodingAEC(_HeadlessResource):
        def detach_mic_tap_handle(self):
            raise OSError("device busy")

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _ExplodingAEC(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert owner._aec_tier2_replace() is False
    assert owner._aec_policy.abandoned is False, "a retryable failure gave up"
    assert owner.current_operation_token is None
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert UNAVAILABLE_WARNING not in messages


def test_a_replacement_that_opens_dead_stays_retryable(tmp_path) -> None:
    """A fresh instance that starts but never goes alive is transient too."""
    session = _HeadlessSession(tmp_path)
    handle = object()

    class _DeadOnArrivalAEC(_HeadlessResource):
        def __init__(self, alive: bool) -> None:
            super().__init__(alive=alive)

        def detach_mic_tap_handle(self):
            return handle

    dead = _DeadOnArrivalAEC(False)
    captures = [_DeadOnArrivalAEC(True), dead]

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: captures.pop(0),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert owner._aec_tier2_replace() is False
    assert dead.stopped is True, "the replacement branch under test never ran"
    assert owner._aec_policy.abandoned is False
    assert owner.current_operation_token is None


def test_new_session_clears_a_previous_sessions_abandon_latch(tmp_path) -> None:
    owner, _runtime, _raw_mic, _aec = _warmed_up_dead_aec_owner(tmp_path)
    owner._aec_policy.abandoned = True
    owner.stop()
    assert owner.start({}) is not None
    assert owner._aec_policy.abandoned is False


def test_poll_waits_for_input_switch_and_uses_replacement_resources(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    old_mic = _HeadlessResource()
    old_aec = _HeadlessResource()
    new_mic = _HeadlessResource()
    new_aec = _HeadlessResource()
    batch = _HeadlessBatch()
    entered = threading.Event()
    release = threading.Event()

    def switcher(_device_id):
        entered.set()
        assert release.wait(1)
        from scarecrow.native_runtime import _PreparedInputSwitch

        return _PreparedInputSwitch(new_mic, new_aec, 0)

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: old_mic,
        aec_factory=lambda **_kwargs: old_aec,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [{"name": "Mic", "max_input_channels": 1}],
        input_switcher=switcher,
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    switch_thread = threading.Thread(
        target=lambda: runtime.dispatch(
            command("switch_input", "switch-race", device_id=0)
        )
    )
    switch_thread.start()
    assert entered.wait(1)
    busy = runtime.dispatch(command("switch_input", "switch-busy", device_id=0))
    assert busy.error_code.value == "busy"
    poll_thread = threading.Thread(target=lambda: owner.poll(12))
    poll_thread.start()
    time.sleep(0.02)
    # Observation must not hold an independent capture lock behind a pending
    # lifecycle-admitted device switch.
    assert not poll_thread.is_alive()
    assert "poll" not in batch.calls

    release.set()
    switch_thread.join(1)
    poll_thread.join(1)
    assert not switch_thread.is_alive() and not poll_thread.is_alive()
    assert owner.audio_recorder is new_mic


def test_lifecycle_lease_owns_switch_staleness_without_shared_generation_guard(
    tmp_path,
) -> None:
    session = _HeadlessSession(tmp_path)
    system = _HeadlessResource()
    entered = threading.Event()
    release = threading.Event()

    def switcher(_device_id):
        entered.set()
        release.wait(1)
        return "replacement"

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        device_provider=lambda: [{"name": "Mic", "max_input_channels": 1}],
        input_switcher=switcher,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            runtime.dispatch(command("switch_input", "switch", device_id=0))
        )
    )
    worker.start()
    assert entered.wait(1)
    release.set()
    worker.join(1)
    assert result[0].ok
    assert not system.stopped
    assert runtime.dispatch(command("switch_input", "switch-2", device_id=0)).ok


def test_default_production_switch_installs_replacement_resources(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import devices

    session = _HeadlessSession(tmp_path)
    original_mic = _HeadlessResource()
    original_aec = _HeadlessResource()
    replacement_mic = _HeadlessResource()
    replacement_aec = _HeadlessResource()
    aec_values = iter((original_aec, replacement_aec))

    def prepare_switch(**_kwargs):
        original_mic.stop()
        return type("Switch", (), {"mic_recorder": replacement_mic})()

    monkeypatch.setattr(
        devices,
        "switch_input_device",
        prepare_switch,
    )
    monkeypatch.setattr(devices, "start_input_device", lambda *_args, **_kwargs: 0)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: original_mic,
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        device_provider=lambda: [{"name": "Built-in Mic", "max_input_channels": 1}],
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("switch_input", "switch", device_id=0))
    assert response.ok
    assert owner.audio_recorder is replacement_mic
    assert owner.aec_capture is replacement_aec
    assert original_mic.stopped and original_aec.stopped


class _RecordingFactory:
    """Recorder/system-capture factory that records each ``output_path``."""

    def __init__(self) -> None:
        self.paths: list[object] = []
        self.kwargs: list[dict[str, object]] = []
        self.made: list[_HeadlessResource] = []
        self.raise_on_call: int | None = None

    def __call__(self, **kwargs: object) -> _HeadlessResource:
        self.paths.append(kwargs.get("output_path"))
        self.kwargs.append(dict(kwargs))
        if self.raise_on_call == len(self.paths):
            raise RuntimeError("replacement device unavailable")
        resource = _HeadlessResource()
        self.made.append(resource)
        return resource


class _RotationFixture(NamedTuple):
    """The real owner/coordinator pair wired for timed segment rotation."""

    cfg: object
    session: _HeadlessSession
    owner: ScarecrowHeadlessCaptureOwner
    runtime: RuntimeCoordinator
    events: list
    batch: _RotatingHeadlessBatch
    mic_factory: _RecordingFactory
    sys_factory: _RecordingFactory


def _rotating_owner(tmp_path, **overrides) -> _RotationFixture:
    """Build a real headless owner whose segment boundary lands at 30 s."""
    from scarecrow.config import Config

    cfg = Config()
    cfg.SEGMENT_DURATION_SECONDS = 30
    session = _HeadlessSession(tmp_path)
    mic_factory = _RecordingFactory()
    sys_factory = _RecordingFactory()
    batch = _RotatingHeadlessBatch()
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=cfg,
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        sys_audio=True,
        session_factory=lambda **_kwargs: session,
        recorder_factory=mic_factory,
        sys_capture_factory=sys_factory,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: batch,
        **overrides,
    )
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    return _RotationFixture(
        cfg, session, owner, runtime, events, batch, mic_factory, sys_factory
    )


def test_timed_boundary_rotates_capture_segment_on_the_poll_thread(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start", session_name="rotate")).ok
    old_mic = fixture.mic_factory.made[0]
    old_sys = fixture.sys_factory.made[0]

    fixture.owner.poll(elapsed=29)
    assert fixture.owner._segment == 1
    assert fixture.batch.boundary_drain_calls == []
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1
    assert not old_mic.stopped

    fixture.owner.poll(elapsed=30)

    assert [call[2] for call in fixture.batch.boundary_drain_calls] == [30]
    assert fixture.batch.boundary_drain_calls[0][1] is old_sys
    assert fixture.batch.reap_count == 1
    assert fixture.batch.reset_windows_calls == [30]
    assert old_mic.stopped and old_sys.stopped

    new_mic = fixture.mic_factory.made[1]
    new_sys = fixture.sys_factory.made[1]
    assert fixture.mic_factory.paths[1] == fixture.session.audio_path_for_segment(2)
    assert fixture.sys_factory.paths[1] == fixture.session.audio_sys_path_for_segment(2)
    assert new_mic.started and new_sys.started
    assert fixture.owner.audio_recorder is new_mic
    assert fixture.owner.sys_capture is new_sys
    assert fixture.session.boundaries == [
        {"type": "segment_boundary", "segment": 1, "elapsed": 30}
    ]
    assert fixture.owner._segment == 2
    assert fixture.owner._far_sink_holder.target == new_sys.ingest_frames

    banners = [
        event
        for event in fixture.events
        if event.name is EventName.TRANSCRIPT and event.payload["source"] == "event"
    ]
    assert [event.payload["text"] for event in banners] == ["segment 2 (0m)"]
    assert banners[0].payload["elapsed"] == 30.0

    fixture.owner.poll(elapsed=31)
    assert fixture.owner._segment == 2
    assert len(fixture.mic_factory.made) == 2
    assert len(fixture.sys_factory.made) == 2
    assert fixture.batch.reap_count == 1
    assert fixture.batch.reset_windows_calls == [30]
    assert len(fixture.session.boundaries) == 1


def test_paused_capture_does_not_rotate_at_the_timed_boundary(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok
    assert fixture.runtime.dispatch(command("pause", "pause")).ok

    fixture.owner.poll(elapsed=30)
    fixture.owner.poll(elapsed=61)

    assert fixture.owner._segment == 1
    assert fixture.batch.boundary_drain_calls == []
    assert fixture.batch.reap_count == 0
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1


def test_segment_banner_transcript_does_not_add_to_word_count(tmp_path) -> None:
    """The rotation's own "segment N (Mm)" banner is an event-lane transcript
    line, not spoken content -- it must not inflate the running word count
    that flows into ``session_metrics`` and the live meter.
    """
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start", session_name="rotate")).ok

    fixture.owner._on_batch_transcript(
        "hello world", 10, include_ui=False, source="mic"
    )
    assert fixture.owner.word_count == 2

    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 2
    banners = [
        event
        for event in fixture.events
        if event.name is EventName.TRANSCRIPT and event.payload["source"] == "event"
    ]
    assert banners and banners[0].payload["text"] == "segment 2 (0m)"
    # "segment 2 (0m)" is 3 whitespace-separated tokens -- if the banner were
    # routed through _on_batch_transcript like real speech, the count would
    # jump to 5.
    assert fixture.owner.word_count == 2


def test_lifecycle_admission_blocks_rotation_at_the_timed_boundary(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok

    entered = threading.Event()
    release = threading.Event()
    handle = fixture.runtime.lifecycle.dispatch_operation(
        OperationKind.ROTATION,
        lambda _token: (entered.set(), release.wait(1.0))[1],
        operation_id="rotation-blocker",
    )
    assert entered.wait(1.0)
    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 1
    assert fixture.batch.boundary_drain_calls == []
    assert fixture.batch.reap_count == 0
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1

    release.set()
    assert handle.wait(1.0).ok
    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 2
    assert len(fixture.mic_factory.made) == 2
    assert fixture.session.boundaries == [
        {"type": "segment_boundary", "segment": 1, "elapsed": 30}
    ]


def test_rotation_reapplies_mute_state_to_replacement_recorders(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok
    assert fixture.runtime.dispatch(
        command("mute", "mute-mic", source="mic", muted=True)
    ).ok
    assert fixture.runtime.dispatch(
        command("mute", "mute-sys", source="sys", muted=True)
    ).ok

    fixture.owner.poll(elapsed=30)

    new_mic = fixture.mic_factory.made[1]
    new_sys = fixture.sys_factory.made[1]
    assert fixture.owner._segment == 2
    assert fixture.owner.audio_recorder is new_mic
    assert fixture.owner.sys_capture is new_sys
    assert new_mic.started and new_mic.paused
    assert new_sys.started and new_sys.paused


def test_switch_input_after_rotation_advances_segment_and_carries_device_id(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import capture as capture_module
    from scarecrow.native_runtime import _PreparedInputSwitch

    original_worker = capture_module.finalize_rotation_worker
    worker_calls: list[tuple[int, int | None]] = []

    def recording_worker(old_mic, old_sys, build_recorders, next_seg, mic_device_id):
        worker_calls.append((next_seg, mic_device_id))
        return original_worker(
            old_mic, old_sys, build_recorders, next_seg, mic_device_id
        )

    monkeypatch.setattr(capture_module, "finalize_rotation_worker", recording_worker)

    switched_mic = _HeadlessResource()
    switched_aec = _HeadlessResource()
    fixture = _rotating_owner(
        tmp_path,
        device_provider=lambda: [{"name": "USB Mic", "max_input_channels": 1}],
        input_switcher=lambda _device_id: _PreparedInputSwitch(
            switched_mic, switched_aec, 7
        ),
    )
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)
    assert fixture.owner._segment == 2
    assert worker_calls == [(2, None)]

    switch = fixture.runtime.dispatch(command("switch_input", "switch", device_id=0))
    assert switch.ok and switch.payload["result"]["device_id"] == 7
    assert fixture.owner._segment == 3
    assert fixture.owner._mic_device_id == 7
    assert fixture.owner.audio_recorder is switched_mic

    fixture.owner.poll(elapsed=90)

    assert fixture.owner._segment == 4
    assert worker_calls == [(2, None), (4, 7)]
    assert switched_mic.stopped
    assert fixture.mic_factory.paths[2] == fixture.session.audio_path_for_segment(4)
    assert fixture.mic_factory.kwargs[2]["device"] == 7
    assert fixture.session.boundaries == [
        {"type": "segment_boundary", "segment": 1, "elapsed": 30},
        {"type": "segment_boundary", "segment": 3, "elapsed": 90},
    ]


def test_failed_rotation_reopen_warns_and_switch_input_recovers_microphone(
    tmp_path,
) -> None:
    from scarecrow.native_runtime import _PreparedInputSwitch

    replacement_mic = _HeadlessResource()
    replacement_aec = _HeadlessResource()
    fixture = _rotating_owner(
        tmp_path,
        device_provider=lambda: [{"name": "USB Mic", "max_input_channels": 1}],
        input_switcher=lambda _device_id: _PreparedInputSwitch(
            replacement_mic, replacement_aec, 7
        ),
    )
    fixture.mic_factory.raise_on_call = 2
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert fixture.owner.audio_recorder is None
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert any(
        "reopened without microphone" in event.payload["message"] for event in warnings
    )

    switch = fixture.runtime.dispatch(command("switch_input", "recover", device_id=0))

    assert switch.ok and switch.payload["result"]["device_id"] == 7
    assert fixture.owner.audio_recorder is replacement_mic


def test_rotation_result_is_discarded_when_the_generation_advances(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import capture as capture_module

    fixture = _rotating_owner(tmp_path)
    original_worker = capture_module.finalize_rotation_worker

    def advancing_worker(old_mic, old_sys, build_recorders, next_seg, mic_device_id):
        fixture.runtime.lifecycle.stop_admission(expire_active=True)
        return original_worker(
            old_mic, old_sys, build_recorders, next_seg, mic_device_id
        )

    monkeypatch.setattr(capture_module, "finalize_rotation_worker", advancing_worker)
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert len(fixture.mic_factory.made) == 2
    assert len(fixture.sys_factory.made) == 2
    assert fixture.mic_factory.made[1].stopped
    assert fixture.sys_factory.made[1].stopped
    assert fixture.owner.audio_recorder is fixture.mic_factory.made[0]
    assert fixture.owner.sys_capture is fixture.sys_factory.made[0]
    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert fixture.owner.current_operation_token is None


def test_failed_rotation_build_keeps_recorders_and_warns_once(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import capture as capture_module

    def failing_worker(*_args, **_kwargs):
        raise RuntimeError("replacement device unavailable")

    monkeypatch.setattr(capture_module, "finalize_rotation_worker", failing_worker)

    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert fixture.owner.audio_recorder is fixture.mic_factory.made[0]
    assert fixture.owner.sys_capture is fixture.sys_factory.made[0]
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1
    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert fixture.owner.current_operation_token is None
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert [event.payload["message"] for event in warnings] == [
        "Segment rotation failed"
    ]


def test_stop_during_rotation_releases_the_poll_thread_without_committing(
    tmp_path,
) -> None:
    fixture = _rotating_owner(tmp_path)
    fixture.batch.both_done_result = False
    assert fixture.runtime.dispatch(command("start")).ok

    poll_thread = threading.Thread(target=lambda: fixture.owner.poll(elapsed=30))
    poll_thread.start()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not fixture.batch.boundary_drain_calls:
        time.sleep(0.01)
    assert fixture.batch.boundary_drain_calls

    assert fixture.runtime.dispatch(command("stop", "stop")).ok
    poll_thread.join(2.0)
    assert not poll_thread.is_alive()

    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1
    assert fixture.mic_factory.made[0].stopped
    assert fixture.sys_factory.made[0].stopped
    assert not any(
        event.name is EventName.TRANSCRIPT
        and str(event.payload["text"]).startswith("segment 2")
        for event in fixture.events
    )


def test_pause_during_rotation_is_refused_so_replacements_never_run_unpaused(
    tmp_path,
) -> None:
    """Regression: pause() had no rebuild guard, so a pause landing inside the
    rotation's flush wait returned ok and flipped the UI to Paused while the
    rotation then committed fresh, running recorders — capture continued
    silently. The TUI refuses pause/resume during rotation (INV-3); so must
    the native owner."""
    fixture = _rotating_owner(tmp_path)
    fixture.batch.both_done_result = False
    assert fixture.runtime.dispatch(command("start")).ok

    poll_thread = threading.Thread(target=lambda: fixture.owner.poll(elapsed=30))
    poll_thread.start()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not fixture.batch.boundary_drain_calls:
        time.sleep(0.01)
    assert fixture.batch.boundary_drain_calls

    paused = fixture.runtime.dispatch(command("pause", "pause-mid-rotation"))
    assert not paused.ok
    assert paused.error_code is RuntimeErrorCode.BUSY
    # Typed refusal, not a capture failure: the coordinator must stay RECORDING
    # rather than dropping into ERROR.
    assert fixture.runtime.state is RuntimeState.RECORDING
    assert fixture.owner._paused is False

    fixture.batch.both_done_result = True
    poll_thread.join(2.0)
    assert not poll_thread.is_alive()
    assert fixture.owner._segment == 2
    replacement_mic = fixture.mic_factory.made[1]
    replacement_sys = fixture.sys_factory.made[1]
    assert not replacement_mic.paused and not replacement_sys.paused

    # Once the boundary has committed, pause applies to the live replacements.
    assert fixture.runtime.dispatch(command("pause", "pause-after")).ok
    assert fixture.runtime.state is RuntimeState.PAUSED
    assert replacement_mic.paused and replacement_sys.paused


def test_pause_returns_after_hardware_pauses_while_drain_is_blocked(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _BlockingPauseBatch()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    result = runtime.dispatch(command("pause", "pause-now"))

    assert result.ok
    assert result.state is RuntimeState.PAUSED
    assert batch.entered.wait(1.0)
    assert not batch.finished.is_set()
    assert mic.paused and system.paused and aec.paused
    assert batch.pause_args == [(aec, system, owner._elapsed)]

    batch.release.set()
    owner._pause_drain_thread.join(1.0)
    assert batch.finished.is_set()


@pytest.mark.parametrize("next_command", ["resume", "stop", "discard"])
def test_lifecycle_commands_wait_for_the_pause_drain(tmp_path, next_command) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _BlockingPauseBatch()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause", "pause-first")).ok
    assert batch.entered.wait(1.0)

    result: list = []
    command_thread = threading.Thread(
        target=lambda: result.append(
            runtime.dispatch(command(next_command, f"{next_command}-after-pause"))
        )
    )
    command_thread.start()
    command_thread.join(0.05)

    assert command_thread.is_alive()
    assert mic.paused and system.paused and aec.paused
    assert not mic.stopped and not system.stopped and not aec.stopped
    assert session.session_dir.exists()

    batch.release.set()
    command_thread.join(2.0)
    assert not command_thread.is_alive()
    assert result[0].ok
    if next_command == "resume":
        assert runtime.state is RuntimeState.RECORDING
        assert not mic.paused and not system.paused and not aec.paused
    elif next_command == "stop":
        assert runtime.state is RuntimeState.PROCESSING
        assert mic.stopped and system.stopped and aec.stopped
    else:
        assert runtime.state is RuntimeState.DISCARDED
        assert mic.stopped and system.stopped and aec.stopped
        assert not session.session_dir.exists()


def test_pause_drain_failure_is_surfaced_without_leaving_paused(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _BlockingPauseBatch(fail=True)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    assert runtime.dispatch(command("start")).ok

    result = runtime.dispatch(command("pause", "pause-fails"))
    assert result.ok
    assert batch.entered.wait(1.0)
    batch.release.set()
    owner._pause_drain_thread.join(1.0)

    assert runtime.state is RuntimeState.PAUSED
    assert owner._paused is True
    assert mic.paused and system.paused and aec.paused
    assert any(
        event.name is EventName.ERROR
        and event.payload.get("message")
        == "Pause transcript drain failed: pause drain failed"
        for event in events
    )

    resume = runtime.dispatch(command("resume", "resume-after-failed-drain"))

    assert not resume.ok
    assert resume.error_code is RuntimeErrorCode.CAPTURE_FAILURE
    assert runtime.state is RuntimeState.PAUSED
    assert owner._paused is True
    assert mic.paused and system.paused and aec.paused


def test_discard_during_rotation_never_renames_an_active_writer(
    tmp_path, monkeypatch
) -> None:
    """Regression: discard() bypassed the capture operation owner. It tore down
    sources and renamed the session directory to .discarded while a rotation
    still held the recorders and was about to build replacements into that same
    directory, so the move could land on top of a live writer."""
    fixture = _rotating_owner(tmp_path)
    fixture.batch.both_done_result = False
    entered_flush = threading.Event()
    blocked_both_done = fixture.batch.both_done

    def both_done() -> bool:
        entered_flush.set()
        return blocked_both_done()

    fixture.batch.both_done = both_done

    observed: dict[str, object] = {}
    real_rename = Path.rename

    def observing_rename(self, target):
        observed["active_token"] = fixture.runtime.lifecycle.active is not None
        observed["live"] = [
            resource
            for resource in fixture.mic_factory.made + fixture.sys_factory.made
            if resource.started and not resource.stopped
        ]
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", observing_rename)
    assert fixture.runtime.dispatch(command("start")).ok

    poll_thread = threading.Thread(target=lambda: fixture.owner.poll(elapsed=30))
    poll_thread.start()
    assert entered_flush.wait(2.0)

    assert fixture.runtime.dispatch(command("discard", "discard-mid-rotation")).ok
    poll_thread.join(5.0)
    assert not poll_thread.is_alive()

    assert fixture.runtime.dispatch(command("discard", "discard-after-rotation")).ok

    # The rename is the destructive step: no rotation may still own the
    # recorders and no writer may still be open when the directory moves.
    assert observed["active_token"] is True
    assert observed["live"] == []
    built = fixture.mic_factory.made + fixture.sys_factory.made
    assert len(built) >= 2
    assert all(resource.stopped for resource in built)
    assert fixture.owner._segment == 1
    assert not (tmp_path / "session").exists()
    assert (tmp_path / ".discarded" / "session").exists()


def test_blocked_rotation_flush_still_reports_progress_and_meters(tmp_path) -> None:
    """Regression: poll() ran the whole rotation while holding the capture
    operation lock, so a flush that waited the full ten seconds emitted no
    meter and no status at all — the surface looked frozen (INV-1)."""
    fixture = _rotating_owner(tmp_path)
    blocked_polls = [3]

    def both_done() -> bool:
        fixture.batch.calls.append("both-done")
        if blocked_polls[0] > 0:
            blocked_polls[0] -= 1
            return False
        return True

    fixture.batch.both_done = both_done
    assert fixture.runtime.dispatch(command("start")).ok

    meter_busy: list[bool] = []
    status_busy: list[tuple[str, bool]] = []
    real_emit_meter = fixture.runtime.emit_meter
    real_emit_status = fixture.runtime.emit_status

    def emit_meter(*args, **kwargs):
        meter_busy.append(fixture.runtime.lifecycle.active is not None)
        return real_emit_meter(*args, **kwargs)

    def emit_status(message, **kwargs):
        status_busy.append((str(message), fixture.runtime.lifecycle.active is not None))
        return real_emit_status(message, **kwargs)

    fixture.runtime.emit_meter = emit_meter
    fixture.runtime.emit_status = emit_status

    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 2
    assert any(meter_busy), "no meter was emitted while the flush was blocked"
    during_flush = [
        message
        for message, busy in status_busy
        if busy
        and "Segment 2" not in message
        and message != "rotation operation admitted"
    ]
    # Bounded: one progress notice for the blocked flush, not one per poll.
    assert during_flush == ["Finishing segment 1"]
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert warnings == []


def test_rotation_stops_replacements_when_the_commit_step_fails(tmp_path) -> None:
    """Regression: only the stale-generation branch stopped the recorders it
    built. An exception raised after the build — a session boundary write
    against a directory a concurrent discard had already moved — left both
    replacement writers running and unreferenced."""
    fixture = _rotating_owner(tmp_path)

    def failing_boundary(_segment: int, _elapsed: int) -> None:
        raise OSError("session directory moved")

    fixture.session.write_segment_boundary = failing_boundary
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert len(fixture.mic_factory.made) == 2
    assert len(fixture.sys_factory.made) == 2
    assert fixture.mic_factory.made[1].stopped
    assert fixture.sys_factory.made[1].stopped
    assert fixture.owner.audio_recorder is fixture.mic_factory.made[0]
    assert fixture.owner.sys_capture is fixture.sys_factory.made[0]
    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert fixture.owner.current_operation_token is None
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert [event.payload["message"] for event in warnings] == [
        "Segment rotation failed"
    ]


def test_late_transcript_never_attaches_to_a_superseded_session(tmp_path) -> None:
    """Task 1.7 / contract §3.4.

    The owner outlives every session it opens, so a transcript that lands
    after a session ended must not be written into whichever session happens
    to be current. Binding the callback to the session that was live when the
    coordinator was built makes that structurally impossible; reading
    ``self._session`` at callback time would silently mis-file it.
    """
    sessions: list[_HeadlessSession] = []

    def _make_session(**_kwargs):
        root = tmp_path / f"run-{len(sessions)}"
        root.mkdir()
        session = _HeadlessSession(root)
        sessions.append(session)
        return session

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=_make_session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    # Driven at the owner, not through the coordinator: the coordinator parks
    # in PROCESSING awaiting a summary decision after stop, and the behavior
    # under test is the owner's session binding, not that lifecycle.
    owner.start({"surface": "native"})
    first = sessions[0]
    owner.stop()
    owner.start({"surface": "native"})
    second = sessions[1]
    assert first is not second

    # A worker from session one finally returns.
    owner._on_batch_transcript(
        "late words", 5, include_ui=False, source="mic", session=first
    )

    assert not any(event.get("type") == "transcript" for event in second.events), (
        "a superseded session's transcript was written into the live one"
    )
    # The live session still accepts its own results.
    owner._on_batch_transcript(
        "live words", 6, include_ui=False, source="mic", session=second
    )
    assert [e["text"] for e in second.events if e.get("type") == "transcript"] == [
        "live words"
    ]


def test_stop_without_summary_lifecycle_and_pipeline(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)

    assert runtime.dispatch(command("start", surface="native")).ok
    assert runtime.state is RuntimeState.RECORDING

    stopped = runtime.dispatch(command("stop_without_summary", "req-1"))
    assert stopped.ok
    assert runtime.state is RuntimeState.PROCESSING
    assert owner.skip_summary is True
    lifecycle_events = [e for e in events if e.name is EventName.LIFECYCLE]
    assert any(e.payload.get("action") == "capture_closed" for e in lifecycle_events)

    from unittest.mock import patch

    with patch("scarecrow.pipeline.run_post_session_pipeline") as mock_pipeline:
        from scarecrow.pipeline import PostSessionResult

        def fake_post_pipeline(*args, progress_callback, skip_summary=False, **kwargs):
            if skip_summary:
                progress_callback("Summary skipped (quick quit).")
                return PostSessionResult(skipped=True)
            return PostSessionResult()

        mock_pipeline.side_effect = fake_post_pipeline

        assert runtime.start_pending_postprocessing()
        worker = owner._pipeline_thread
        assert worker is not None
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    assert mock_pipeline.call_args.kwargs["skip_summary"] is True
    assert runtime.state is RuntimeState.STOPPED
    assert owner.skip_summary is False
    assert any(
        e.name is EventName.STATUS
        and e.payload.get("message") == "Summary skipped (quick quit)."
        for e in events
    )
    pipeline_finished = next(e for e in events if e.name is EventName.PIPELINE_FINISHED)
    assert pipeline_finished.payload["success"] is True
    assert pipeline_finished.payload["summary_skipped"] is True
    assert not (session.session_dir / ".active").exists()


def test_stop_without_summary_from_paused_flushes_and_closes(tmp_path) -> None:
    """``stop_without_summary`` is dispatchable from PAUSED, not just RECORDING.

    The regular ``stop`` path is only exercised in this suite after a
    pause->resume round trip (never a bare pause->stop), so this both closes
    that gap for the shared owner.stop() and locks the quick-stop flag being
    set from the PAUSED state.
    """
    session = Session(base_dir=tmp_path)
    mic = _HeadlessResource()
    batch = _HeadlessBatch()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: batch,
        sys_audio=False,
    )
    events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)

    assert runtime.dispatch(command("start", surface="native")).ok
    assert runtime.dispatch(command("pause", "pause-1")).ok
    assert runtime.state is RuntimeState.PAUSED
    assert mic.paused

    stopped = runtime.dispatch(command("stop_without_summary", "req-paused"))

    assert stopped.ok
    assert runtime.state is RuntimeState.PROCESSING
    assert owner.skip_summary is True
    assert "pause-drain" in batch.calls
    assert "flush" in batch.calls
    lifecycle_events = [e for e in events if e.name is EventName.LIFECYCLE]
    assert any(e.payload.get("action") == "capture_closed" for e in lifecycle_events)
    # Phase-1 close only -- the marker survives until post-processing explicitly
    # releases it (owner.complete_postprocessing()), so it must still be here.
    assert owner.post_processing_pending is True
    assert session.active_marker_path.exists()


def test_zero_content_moment_flags(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok

    task_res = runtime.dispatch(command("task", "t1", text=""))
    assert task_res.ok and task_res.payload["text"] == ""
    ctx_res = runtime.dispatch(command("context", "c1", text=""))
    assert ctx_res.ok and ctx_res.payload["text"] == ""

    name_res = runtime.dispatch(command("name", "n1", text=""))
    assert not name_res.ok and name_res.error_code.value == "invalid_command"
    note_res = runtime.dispatch(command("note", "no1", text=""))
    assert not note_res.ok and note_res.error_code.value == "invalid_command"
    spk_res = runtime.dispatch(command("speaker", "s1", text=""))
    assert not spk_res.ok and spk_res.error_code.value == "invalid_command"

    notes = [event for event in session.events if event.get("type") == "note"]
    assert len(notes) == 2
    assert notes[0]["tag"] == "TASK" and notes[0]["text"] == ""
    assert notes[1]["tag"] == "CONTEXT" and notes[1]["text"] == ""


def test_word_count_and_session_metrics(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime_events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=runtime_events.append)

    assert runtime.dispatch(command("start", surface="native")).ok
    assert owner.word_count == 0

    owner._on_batch_transcript("hello world", 1, include_ui=False, source="mic")
    assert owner.word_count == 2
    owner._on_batch_transcript("one two three four", 2, include_ui=False, source="sys")
    assert owner.word_count == 6

    runtime.emit_meter(0.5, 0.25, elapsed=3.0, word_count=owner.word_count)
    meter_event = next(e for e in runtime_events if e.name is EventName.METER)
    assert meter_event.payload["word_count"] == 6

    runtime.dispatch(command("stop", "stop-1"))
    lines = [
        json.loads(line)
        for line in session.transcript_path.read_text(encoding="utf-8").splitlines()
    ]
    metrics_idx = next(
        i for i, ev in enumerate(lines) if ev.get("type") == "session_metrics"
    )
    end_idx = next(i for i, ev in enumerate(lines) if ev.get("type") == "session_end")
    assert metrics_idx == end_idx - 1
    assert lines[metrics_idx]["word_count"] == 6
    assert isinstance(lines[metrics_idx]["elapsed"], int)
    assert "timestamp" in lines[metrics_idx]


def test_discard_does_not_append_session_metrics(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok
    owner._on_batch_transcript("hello world", 1, include_ui=False, source="mic")
    assert runtime.dispatch(command("discard", "d1")).ok

    discarded_session_dir = tmp_path / ".discarded" / session.session_dir.name
    transcript_file = discarded_session_dir / "transcript.jsonl"
    assert transcript_file.exists()
    lines = [
        json.loads(line)
        for line in transcript_file.read_text(encoding="utf-8").splitlines()
    ]
    assert any(ev.get("type") == "transcript" for ev in lines)
    assert not any(ev.get("type") in {"session_metrics", "session_end"} for ev in lines)


def _recall_owner(recordings_root) -> tuple[ScarecrowHeadlessCaptureOwner, object]:
    """A real headless owner whose recordings root is *recordings_root*."""
    from scarecrow.config import Config

    cfg = Config()
    cfg.DEFAULT_RECORDINGS_DIR = recordings_root
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=cfg,
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        sys_audio=False,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
    )
    return owner, RuntimeCoordinator(capture=owner)


def test_speaker_recall_returns_prior_same_tag_hint(tmp_path) -> None:
    from scarecrow.diarizer import save_speaker_overrides

    root = tmp_path / "recordings"
    root.mkdir()
    prior = root / "2026-01-08_10-00-00_itn260-week3"
    prior.mkdir()
    save_speaker_overrides(prior, {"SPEAKER_00": "Dr. Smith", "SPEAKER_01": "Jane"})

    _owner, runtime = _recall_owner(root)
    started = runtime.dispatch(
        command("start", session_name="2026-01-15_10-00-00_itn260-week4")
    )
    assert started.ok
    assert started.payload["result"] == str(root / "2026-01-15_10-00-00_itn260-week4")

    recalled = runtime.dispatch(command("speaker_recall", "recall-1"))

    assert recalled.ok
    # The leading "/sp " prefix is stripped so a native editor receives names.
    assert recalled.payload == {
        "hint": 'sys:"Dr. Smith",Jane',
        "prior_session": "2026-01-08_10-00-00_itn260-week3",
    }

    # Recall is equally available while paused.
    assert runtime.dispatch(command("pause", "pause")).ok
    assert runtime.dispatch(command("speaker_recall", "recall-2")).payload == (
        recalled.payload
    )


def test_speaker_recall_without_a_matching_prior_session_is_null(tmp_path) -> None:
    from scarecrow.diarizer import save_speaker_overrides

    root = tmp_path / "recordings"
    root.mkdir()
    other_class = root / "2026-01-08_10-00-00_bio101-lab2"
    other_class.mkdir()
    save_speaker_overrides(other_class, {"SPEAKER_00": "Someone Else"})

    _owner, runtime = _recall_owner(root)
    assert runtime.dispatch(
        command("start", session_name="2026-01-15_10-00-00_itn260-week4")
    ).ok

    recalled = runtime.dispatch(command("speaker_recall", "recall-miss"))

    assert recalled.ok
    assert recalled.payload == {"hint": None, "prior_session": None}


def test_speaker_recall_falls_back_to_raw_note_when_speakers_json_is_malformed(
    tmp_path,
) -> None:
    """A corrupt ``speakers.json`` degrades to the raw ``/sp`` note, not an error.

    ``load_speaker_overrides`` already swallows the JSON decode error and
    returns ``None``; this proves the owner's recall wiring actually takes
    that fallback branch end-to-end rather than surfacing the null result.
    """
    root = tmp_path / "recordings"
    root.mkdir()
    prior = root / "2026-01-08_10-00-00_itn260-week3"
    prior.mkdir()
    (prior / "speakers.json").write_text("{not valid json", encoding="utf-8")
    (prior / "transcript.jsonl").write_text(
        json.dumps(
            {"type": "note", "tag": "SPEAKERS", "text": 'mic:Dave sys:"Dr. Smith"'}
        )
        + "\n",
        encoding="utf-8",
    )

    _owner, runtime = _recall_owner(root)
    assert runtime.dispatch(
        command("start", session_name="2026-01-15_10-00-00_itn260-week4")
    ).ok

    recalled = runtime.dispatch(command("speaker_recall", "recall-malformed"))

    assert recalled.ok
    assert recalled.payload == {
        "hint": 'mic:Dave sys:"Dr. Smith"',
        "prior_session": "2026-01-08_10-00-00_itn260-week3",
    }


def test_speaker_recall_is_state_gated_and_null_on_the_null_owner() -> None:
    runtime = RuntimeCoordinator()

    idle = runtime.dispatch(command("speaker_recall", "recall-idle"))
    assert not idle.ok and idle.error_code.value == "invalid_state"

    assert runtime.dispatch(command("start")).ok
    recording = runtime.dispatch(command("speaker_recall", "recall-null"))
    assert recording.ok
    assert recording.payload == {"hint": None, "prior_session": None}

    assert runtime.dispatch(command("stop", "stop-recall")).ok
    stopped = runtime.dispatch(command("speaker_recall", "recall-stopped"))
    assert not stopped.ok and stopped.error_code.value == "invalid_state"


def test_response_names_the_command_it_answers() -> None:
    """Replies carry their originating command so a client never has to guess.

    Without this the Mac client sniffs the payload's shape to decide what a
    reply is, so any command whose payload is empty -- or that failed, and so
    has no payload at all -- becomes an anonymous ``command_response``.  A
    failed ``annotations`` reply then looks exactly like a failed ``pause``,
    and the annotation pane's in-flight request is never released.
    """
    runtime = RuntimeCoordinator(capture=FakeCapture())

    ok = runtime.dispatch(command("start", session="a"))
    assert ok.ok is True
    assert ok.command == "start"
    assert ok.to_message()["command"] == "start"

    # A rejected command still names itself.
    refused = runtime.dispatch(command("annotations"))
    assert refused.ok is False
    assert refused.command == "annotations"
    assert refused.to_message()["command"] == "annotations"


def test_unparseable_command_response_still_names_what_was_attempted() -> None:
    """Even a frame that fails validation reports the command it claimed to be.

    The client correlates on ``request_id``; naming the command as well keeps
    an unroutable error attributable instead of anonymous.
    """
    runtime = RuntimeCoordinator(capture=FakeCapture())
    response = runtime.dispatch({"command": "annotations", "request_id": "r9"})
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_STATE
    assert response.command == "annotations"

    unknown = runtime.dispatch({"command": "no_such_command", "request_id": "r10"})
    assert unknown.ok is False
    assert unknown.error_code is RuntimeErrorCode.INVALID_COMMAND
    # Not a CommandName, so it is reported verbatim rather than invented.
    assert unknown.command == "no_such_command"


def test_state_events_carry_a_canonical_session_start_wall_clock(tmp_path) -> None:
    """The recorder owns the session's wall clock, and a pause does not move it.

    ``elapsed`` deliberately excludes paused time, so a client that derives the
    anchor as ``now - elapsed`` slides it forward by the whole pause duration
    on resume -- and every transcript line recorded before the pause is then
    relabelled with a later clock time.  Transporting the real start instead
    makes the anchor a fact rather than a reconstruction.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)

    before = time.time()
    assert runtime.dispatch(command("start", surface="native")).ok
    after = time.time()

    def _started_at(name: str) -> float:
        for event in reversed(events):
            if event.name is EventName.STATE and event.state.value == name:
                return float(event.payload["started_at"])
        raise AssertionError(f"no {name} state event")

    recording = _started_at("recording")
    assert before <= recording <= after

    assert runtime.dispatch(command("pause")).ok
    assert _started_at("paused") == recording
    assert runtime.dispatch(command("resume")).ok
    assert _started_at("recording") == recording

    # A reconnecting client asks for status and gets the same anchor.
    assert runtime.dispatch(command("status")).payload["started_at"] == recording

    assert runtime.dispatch(command("stop")).ok
    # Nothing is recording, so there is no anchor to report.
    assert runtime.dispatch(command("status")).payload["started_at"] == 0.0


def test_status_reports_real_capture_telemetry_or_omits_it(tmp_path) -> None:
    """Status carries measured buffer/processing counters, never invented ones.

    A capture owner that cannot measure them omits the key entirely, which is
    what lets a client say "unavailable" instead of rendering a zero it has no
    reason to believe.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok

    telemetry = runtime.dispatch(command("status")).payload["telemetry"]
    assert telemetry["segment"] == 1
    assert telemetry["elapsed"] >= 0
    # The fake batch keeps no ledger, so no loss counters are claimed.
    assert "dropped_audio_seconds" not in telemetry

    # An owner with no telemetry at all reports none, rather than zeroes.
    assert (
        "telemetry"
        not in RuntimeCoordinator(capture=FakeCapture())
        .dispatch(command("status"))
        .payload
    )


def test_a_timed_out_speaker_recall_is_reported_not_reported_as_empty(
    tmp_path, monkeypatch
) -> None:
    """An unfinished library scan is distinguishable from a clean miss.

    Both answers carry no hint, but only one of them is worth retrying, and a
    client that cannot tell them apart shows "no prior speakers" for what was
    really a timeout.
    """
    from scarecrow import speaker_recall

    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok

    def _timeout(_base, _current):
        raise speaker_recall.RecallScanTimeoutError(scanned=2, candidates=90)

    monkeypatch.setattr(speaker_recall, "recall_speaker_hint", _timeout)
    timed_out = runtime.dispatch(command("speaker_recall"))
    assert timed_out.ok is True
    assert timed_out.payload == {
        "hint": None,
        "prior_session": None,
        "timed_out": True,
    }

    def _miss(_base, _current):
        return None

    monkeypatch.setattr(speaker_recall, "recall_speaker_hint", _miss)
    missed = runtime.dispatch(command("speaker_recall"))
    assert missed.payload == {"hint": None, "prior_session": None}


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
