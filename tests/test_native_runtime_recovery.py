"""Startup recovery of interrupted recordings and targeted postprocessing recovery."""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path

import pytest

from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session, durable_wav_capture_layout
from tests._native_runtime_support import FakeCapture, command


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


@pytest.mark.parametrize("channel", ["mic", "sys"])
def test_durable_layout_rejects_huge_segment_indices_without_range_allocation(
    tmp_path: Path, monkeypatch, channel: str
) -> None:
    import scarecrow.session.audio_layout as audio_layout

    index = "99999999999999999999"
    _write_closed_wav(tmp_path / "audio.wav")
    if channel == "mic":
        _write_closed_wav(tmp_path / f"audio_seg{index}.wav")
    else:
        _write_closed_wav(tmp_path / "audio_sys.wav")
        _write_closed_wav(tmp_path / f"audio_sys_seg{index}.wav")

    monkeypatch.setattr(
        audio_layout,
        "range",
        lambda *_args: pytest.fail("unexpected numeric-range allocation"),
        raising=False,
    )
    assert durable_wav_capture_layout(tmp_path) is None


@pytest.mark.parametrize("channel", ["mic", "sys"])
def test_durable_layout_accepts_complete_two_digit_segments(
    tmp_path: Path, channel: str
) -> None:
    _write_closed_wav(tmp_path / "audio.wav")
    for segment in range(2, 11):
        _write_closed_wav(tmp_path / f"audio_seg{segment}.wav")
    if channel == "sys":
        _write_closed_wav(tmp_path / "audio_sys.wav")
        for segment in range(2, 11):
            _write_closed_wav(tmp_path / f"audio_sys_seg{segment}.wav")

    assert durable_wav_capture_layout(tmp_path) == (10, channel == "sys")


@pytest.mark.parametrize("channel", ["mic", "sys"])
def test_durable_layout_rejects_gap_before_two_digit_segment(
    tmp_path: Path, channel: str
) -> None:
    mic_segments = range(1, 10) if channel == "mic" else range(1, 12)
    for segment in mic_segments:
        name = "audio.wav" if segment == 1 else f"audio_seg{segment}.wav"
        _write_closed_wav(tmp_path / name)
    if channel == "mic":
        _write_closed_wav(tmp_path / "audio_seg11.wav")
    if channel == "sys":
        for segment in (*range(1, 10), 11):
            name = "audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"
            _write_closed_wav(tmp_path / name)

    assert durable_wav_capture_layout(tmp_path) is None


def test_runtime_default_recordings_root_uses_current_config(tmp_path, monkeypatch):
    from scarecrow import config

    monkeypatch.setattr(config.config, "DEFAULT_RECORDINGS_DIR", tmp_path)
    runtime = RuntimeCoordinator()
    try:
        assert runtime.document_store.recordings_root == tmp_path.resolve()
    finally:
        runtime.shutdown()


def test_same_runtime_recovery_uses_b_marker_and_preserves_a_snapshot(
    tmp_path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from scarecrow.components.assets import Asset, LoadReceipt
    from scarecrow.components.gguf_metadata import GGUFMetadata
    from scarecrow.components.settings_store import Selection
    from scarecrow.native_runtime.summary_admission import (
        capture_summary_job,
        persist_summary_job_snapshot,
    )
    from scarecrow.summarizer.backends import GenerationSettings, SummaryJob

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    session_a = Session(base_dir=tmp_path, name="capture-a")
    session_b = Session(base_dir=tmp_path, name="recovery-b")

    def selection(revision: int, stem: str) -> Selection:
        asset = Asset(
            str(tmp_path / f"{stem}.gguf"),
            str(revision) * 64,
            128,
            GGUFMetadata("gemma4", stem, 2, None, 1),
        )
        receipt = LoadReceipt("synthetic-owner", asset.sha256, "fixture", True)
        return Selection(revision, asset, receipt)

    selection_a, selection_b = selection(1, "a"), selection(2, "b")
    runtime.freeze_capture_component_selection(selection_a, session_a)
    persist_summary_job_snapshot(
        session_b, SummaryJob(selection_b, GenerationSettings(40))
    )
    monkeypatch.setattr(
        runtime,
        "component_selection_snapshot",
        lambda: pytest.fail("recovery consulted mutable component settings"),
    )

    recovered_selection = runtime.capture_component_selection_for(session_b)
    assert recovered_selection is None
    recovered_job = capture_summary_job(
        runtime,
        SimpleNamespace(
            SUMMARIZER_OUTPUT_BUDGET=40,
            SUMMARIZER_CHARS_PER_TOKEN=4,
        ),
        session_b,
        selection=recovered_selection,
    )

    assert recovered_job.selection == selection_b
    assert runtime.capture_component_selection_for(session_a) is selection_a
    runtime.shutdown()


@pytest.mark.parametrize("pinned_marker", [False, True])
def test_existing_v1_checkpoint_reports_explicit_admission_guard(
    tmp_path, monkeypatch, caplog, pinned_marker
) -> None:
    from types import SimpleNamespace

    from scarecrow.components.assets import Asset, LoadReceipt
    from scarecrow.components.gguf_metadata import GGUFMetadata
    from scarecrow.components.settings_store import Selection
    from scarecrow.config import Config
    from scarecrow.native_runtime import summary_admission
    from scarecrow.pipeline import NativePipelineIncompleteError
    from scarecrow.summarizer.backends import GenerationSettings, SummaryJob

    recordings = tmp_path / "recordings"
    session = _finalized_protected_session(recordings, n_segments=1)
    if pinned_marker:
        asset = Asset(
            str(tmp_path / "pinned.gguf"),
            "a" * 64,
            128,
            GGUFMetadata("gemma4", "pinned", 2, None, 1),
        )
        receipt = LoadReceipt("synthetic-owner", asset.sha256, "fixture", True)
        job = SummaryJob(Selection(1, asset, receipt), GenerationSettings(40))
        assert session.update_active_metadata(summary_job=job.to_payload())
    _mark_not_live(session)
    control_path = session.session_dir / ".native-processing-control.json"
    control_path.unlink()
    transcript_before = session.transcript_path.read_bytes()
    checkpoint = session.session_dir / ".native-pipeline.json"
    checkpoint.write_text(
        json.dumps(
            {
                "version": 1,
                "completed": [],
                "n_segments": 1,
                "sys_audio_enabled": True,
                "skip_summary": False,
            }
        ),
        encoding="utf-8",
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("v1 recovery attempted asset discovery, inspection, or pinning")

    monkeypatch.setattr(summary_admission, "inspect_asset", unexpected)
    monkeypatch.setattr(summary_admission, "persist_summary_job_snapshot", unexpected)
    monkeypatch.setattr(
        "scarecrow.summarizer.gguf_discovery._discover_gguf", unexpected
    )
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=Config(DEFAULT_RECORDINGS_DIR=recordings), sys_audio=False
    )
    runtime = RuntimeCoordinator(
        capture=owner,
        component_processing_owner=SimpleNamespace(owner_id="synthetic-owner"),
        recordings_root=recordings,
    )
    finished = threading.Event()
    events = []
    runtime.bind_event_sink(
        lambda event: (
            (events.append(event), finished.set())
            if event.name is EventName.PIPELINE_FINISHED
            else None
        )
    )
    try:
        response = runtime.dispatch(
            command("recover", "v1-recovery", session_dir=session.session_dir.name)
        )
        assert response.ok, response
        assert finished.wait(3)
        completion = next(
            event for event in events if event.name is EventName.PIPELINE_FINISHED
        )
        assert completion.payload["success"] is False
        assert completion.payload["error"] == (
            "legacy pipeline checkpoint requires explicit admission"
        )
        assert any(
            record.exc_info and record.exc_info[0] is NativePipelineIncompleteError
            for record in caplog.records
        )
        assert json.loads(checkpoint.read_bytes())["version"] == 1
        assert not control_path.exists()
        assert session.transcript_path.read_bytes() == transcript_before
        marker = json.loads(session.active_marker_path.read_bytes())
        assert (marker.get("summary_job") is not None) is pinned_marker
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "control_file,auto_recovery,empty_decision_journal",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (False, False, True),
    ],
)
def test_recover_pinned_pre_admission_source_without_synthesizing_v1(
    tmp_path, monkeypatch, control_file, auto_recovery, empty_decision_journal
) -> None:
    from types import SimpleNamespace

    from scarecrow.components.assets import Asset, LoadReceipt
    from scarecrow.components.gguf_metadata import GGUFMetadata
    from scarecrow.components.settings_store import Selection
    from scarecrow.config import Config
    from scarecrow.decision_runtime import DurableDecisionAdapter
    from scarecrow.native_runtime import summary_admission, summary_versions
    from scarecrow.pipeline import PostSessionResult
    from scarecrow.summarizer.backends import GenerationSettings, SummaryJob

    recordings = tmp_path / "recordings"
    if control_file:
        session = _finalized_protected_session(recordings, n_segments=1)
    else:
        session = Session(base_dir=recordings)
        session.finalize()
        _write_closed_wav(session.audio_path)
        _write_closed_wav(session.audio_sys_path)
    checkpoint_path = session.session_dir / ".native-pipeline.json"
    assert not checkpoint_path.exists()
    transcript_before = session.transcript_path.read_bytes()
    control_path = session.session_dir / ".native-processing-control.json"
    control_before = control_path.read_bytes() if control_file else None

    def selection(revision: int, stem: str) -> Selection:
        asset = Asset(
            str(tmp_path / f"{stem}.gguf"),
            str(revision) * 64,
            128,
            GGUFMetadata("gemma4", stem, 2, None, 1),
        )
        receipt = LoadReceipt("synthetic-owner", asset.sha256, "fixture", True)
        return Selection(revision, asset, receipt)

    selection_a = selection(1, "runtime-a")
    selection_b = selection(2, "pinned-b")
    pinned_job = SummaryJob(selection_b, GenerationSettings(40))
    assert session.update_active_metadata(summary_job=pinned_job.to_payload())
    _mark_not_live(session)
    marker_before = json.loads(session.active_marker_path.read_bytes())

    owner = ScarecrowHeadlessCaptureOwner(
        cfg=Config(DEFAULT_RECORDINGS_DIR=recordings), sys_audio=False
    )
    recovery_outcomes: list[str | None] = []
    recover_owner = owner.recover_postprocessing

    def track_recovery(session_name=None):
        outcome = recover_owner(session_name)
        recovery_outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(owner, "recover_postprocessing", track_recovery)
    decision_adapter = DurableDecisionAdapter()
    if empty_decision_journal:
        decision_adapter.bind_session(session.session_dir)
        assert (session.session_dir / DurableDecisionAdapter.JOURNAL_DIR).is_dir()
    runtime = RuntimeCoordinator(
        capture=owner,
        decision_adapter=decision_adapter,
        component_processing_owner=SimpleNamespace(owner_id="synthetic-owner"),
        recordings_root=recordings,
    )
    session_a = Session(base_dir=tmp_path / "runtime-a")
    runtime.freeze_capture_component_selection(selection_a, session_a)
    monkeypatch.setattr(
        runtime,
        "component_selection_snapshot",
        lambda: pytest.fail("recovery rebound the source from mutable settings"),
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("pinned recovery attempted discovery or real asset inspection")

    monkeypatch.setattr(summary_admission, "inspect_asset", unexpected)
    monkeypatch.setattr(
        "scarecrow.summarizer.gguf_discovery._discover_gguf", unexpected
    )
    qualification_started = threading.Event()
    release_qualification = threading.Event()
    qualified_on: list[str] = []
    admitted_on: list[str] = []
    admission_token = object()

    def qualify(job, _processing_owner, **_kwargs):
        qualified_on.append(threading.current_thread().name)
        assert job.selection.asset.path == selection_b.asset.path
        assert not checkpoint_path.exists()
        qualification_started.set()
        assert release_qualification.wait(3)
        return job

    def prepare(*_args, **_kwargs):
        admitted_on.append(threading.current_thread().name)
        assert not checkpoint_path.exists()
        return admission_token

    monkeypatch.setattr(summary_admission, "qualify_summary_job", qualify)
    monkeypatch.setattr(summary_versions, "prepare_pipeline_admission", prepare)

    def pipeline(_session, **kwargs):
        assert kwargs["summary_job"].selection.asset.path == selection_b.asset.path
        assert kwargs["summary_admission"] is admission_token
        assert kwargs["legacy_default"] is False
        assert not checkpoint_path.exists()
        assert kwargs["processing_control"]() == ("skip" if control_file else None)
        if control_before is not None:
            assert control_path.read_bytes() == control_before
        return PostSessionResult()

    monkeypatch.setattr("scarecrow.pipeline.run_native_post_session_pipeline", pipeline)
    finished = threading.Event()
    completions = []

    def event_sink(event):
        if event.name is EventName.PIPELINE_FINISHED:
            completions.append(event.payload)
            finished.set()

    runtime.bind_event_sink(event_sink)
    try:
        if auto_recovery:
            assert runtime.recover_postprocessing()
            assert runtime.start_pending_postprocessing()
        else:
            response = runtime.dispatch(
                command(
                    "recover", "pinned-recovery", session_dir=session.session_dir.name
                )
            )
            assert response.ok, response
        assert recovery_outcomes == ["resumable"]
        assert qualification_started.wait(3)
        assert not checkpoint_path.exists()
        recovered_marker = json.loads(session.active_marker_path.read_bytes())
        assert recovered_marker["summary_job"] == marker_before["summary_job"]
        assert qualified_on == ["scarecrow-native-post-session"]
        assert session.transcript_path.read_bytes() == transcript_before
        if control_before is not None:
            assert control_path.read_bytes() == control_before
        else:
            assert not control_path.exists()
        release_qualification.set()
        # Observe completion before shutdown can start a second durable close.
        assert finished.wait(3)
    finally:
        release_qualification.set()
        runtime.shutdown()

    assert finished.wait(3)
    assert admitted_on == ["scarecrow-native-post-session"]
    assert not checkpoint_path.exists()
    assert session.transcript_path.read_bytes() == transcript_before
    assert len(completions) == 1
    completion = completions[0]
    assert completion["success"] is True and completion["error"] is None
    assert completion["processing_skipped"] is control_file
    assert completion["discarded"] is False
    assert completion["summary_skipped"] is False
    assert completion["recording_address"] == session.session_dir.name
    assert session.session_dir.is_dir()
    assert not control_path.exists()
    assert not session.active_marker_path.exists()
    assert not owner.post_processing_pending


@pytest.mark.parametrize("auto_recovery", [False, True])
def test_malformed_pinned_source_with_empty_decision_journal_stays_protected(
    tmp_path, auto_recovery
) -> None:
    from scarecrow.config import Config
    from scarecrow.decision_runtime import DurableDecisionAdapter

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    session.finalize()
    _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    assert session.update_active_metadata(summary_job={"selection": {}})
    _mark_not_live(session)
    marker_before = session.active_marker_path.read_bytes()
    transcript_before = session.transcript_path.read_bytes()

    decision_adapter = DurableDecisionAdapter()
    decision_adapter.bind_session(session.session_dir)
    journal = session.session_dir / DurableDecisionAdapter.JOURNAL_DIR
    assert journal.is_dir()

    owner = ScarecrowHeadlessCaptureOwner(
        cfg=Config(DEFAULT_RECORDINGS_DIR=recordings), sys_audio=False
    )
    outcome = owner.recover_postprocessing(
        None if auto_recovery else session.session_dir.name
    )

    assert outcome == "protected"
    assert "summary source snapshot is malformed" in (owner.recovery_warning or "")
    assert not (session.session_dir / ".native-pipeline.json").exists()
    assert session.active_marker_path.read_bytes() == marker_before
    assert session.transcript_path.read_bytes() == transcript_before


def test_recover_interrupted_recording_adopts_closed_wavs_without_v1_checkpoint(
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

    # Summary admission refuses v1, so recovery must not synthesize one.
    assert not (session.session_dir / ".native-pipeline.json").exists()
    assert (owner._segment, owner._sys_audio) == (1, True)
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
        # Bytes past a closed data chunk may be a real chunk: never salvaged.
        with session.audio_path.open("ab") as raw:
            raw.write(b"LIST\0\0\0\0")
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


def test_recover_command_refuses_with_busy_while_recording(tmp_path) -> None:
    capture = FakeCapture()
    runtime = RuntimeCoordinator(capture=capture, recordings_root=tmp_path)

    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("recover", session_dir="whatever"))

    assert not response.ok
    assert response.error_code is RuntimeErrorCode.BUSY
    assert capture.calls == [("start", {})]


def test_recover_command_dispatches_targeted_recovery_and_resumes_pipeline(
    tmp_path,
) -> None:
    from types import SimpleNamespace

    class RecoveringCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.recovered_with: str | None = None
            self.post_processing_pending = True
            self.recovery_warning = None
            self.session = None

        def recover_postprocessing(self, session_name: str) -> str | None:
            self.recovered_with = session_name
            self.session = SimpleNamespace(session_dir=Path(session_name))
            return "resumable"

        def begin_postprocessing(self, callback) -> bool:
            self.calls.append(("begin_postprocessing", None))
            return True

    capture = RecoveringCapture()
    runtime = RuntimeCoordinator(capture=capture, recordings_root=tmp_path)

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
    from types import SimpleNamespace

    from scarecrow.native_runtime import summary_admission, summary_versions
    from scarecrow.pipeline import NativePipelineControlRequestedError

    session = Session(base_dir=tmp_path)
    transcript_before = session.transcript_path.read_bytes()
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._post_processing_pending = True
    runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    synthetic_selection = SimpleNamespace(
        asset=object(), receipt=object(), invalidated=False, load_verified=True
    )
    synthetic_job = SimpleNamespace(selection=synthetic_selection)
    runtime.component_processing_owner = SimpleNamespace(owner_id="synthetic-test")
    monkeypatch.setattr(
        summary_admission,
        "capture_summary_job",
        lambda *_args, **_kwargs: synthetic_job,
    )
    monkeypatch.setattr(
        summary_admission, "persist_summary_job_snapshot", lambda *_args: None
    )
    monkeypatch.setattr(
        summary_admission,
        "qualify_summary_job",
        lambda job, _owner, **_kwargs: job,
    )
    monkeypatch.setattr(
        summary_versions,
        "prepare_pipeline_admission",
        lambda *_args, **_kwargs: object(),
    )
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
        assert session.transcript_path.read_bytes() == transcript_before
    else:
        discarded = tmp_path / ".discarded" / session.session_dir.name
        assert discarded.exists()
        assert not (discarded / ".active").exists()
        assert (discarded / "transcript.jsonl").read_bytes() == transcript_before


@pytest.mark.parametrize(
    "payload",
    [
        {"session_dir": "selected", "expected_marker_digest": "0" * 64},
        {
            "session_dir": "selected",
            "action": "resume_legacy",
            "expected_marker_digest": "0" * 64,
        },
        {
            "session_dir": "../outside",
            "action": "reprocess_legacy",
            "expected_marker_digest": "0" * 64,
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": None,
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": "A" * 64,
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": "0",
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": "0" * 64,
            "force": True,
        },
    ],
)
def test_explicit_legacy_reprocess_requires_exact_intent_and_digest(tmp_path, payload):
    capture = FakeCapture()
    runtime = RuntimeCoordinator(capture=capture, recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            {"command": "recover", "request_id": "invalid-intent", "payload": payload}
        )
        assert not response.ok
        assert response.error_code is RuntimeErrorCode.INVALID_COMMAND
        assert runtime.state is RuntimeState.IDLE
    finally:
        runtime.shutdown()
