"""Focused contracts for the headless runtime owner."""

from __future__ import annotations

import threading
import time

import pytest

from scarecrow.native_runtime import (
    CommandName,
    DecisionKind,
    DecisionResult,
    EventName,
    QueueDecisionAdapter,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
    TUIDecisionAdapter,
    WriterLease,
)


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

    def append_event(self, event) -> None:
        self.events.append(event)

    def write_end_header(self) -> None:
        self.events.append({"type": "session_end"})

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


class _HeadlessBatch:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def poll_drain(self, _mic, _system, _elapsed) -> None:
        self.calls.append("poll")

    def pause_drain(self, _mic, _system, _elapsed) -> None:
        self.calls.append("pause-drain")

    def flush_final(self, _mic, _system, *, include_ui) -> None:
        assert include_ui is False
        self.calls.append("flush")

    def shutdown(self, *, wait) -> None:
        assert wait is True
        self.calls.append("shutdown")

    def set_ignore_results(self, value) -> None:
        self.calls.append(f"ignore={value}")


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
