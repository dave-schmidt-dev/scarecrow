"""Processing-control commands, fenced polling, and stage-exit acknowledgement."""

from __future__ import annotations

import json
import threading

import pytest

from scarecrow.capture_lifecycle import OperationKind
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
from scarecrow.session import Session
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    _rotating_owner,
    command,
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
