"""File-import recovery shares the native worker and its durable decision journal."""

import json
import threading

import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_executor import imported_postprocessing as handoff
from scarecrow.config import Config
from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import DecisionKind, DecisionRequest, RuntimeState
from scarecrow.session import read_active_marker


def _start(runtime, directory, *, resume=True):
    receipt = json.loads((directory / "audio_import.json").read_bytes())
    return runtime.start_imported_postprocessing(
        directory.name, receipt["intent_id"], receipt["intent_digest"], resume=resume
    )


@pytest.fixture
def imported_runtime(tmp_path, monkeypatch):
    from tests._audio_import_fixtures import seed_import

    directory = seed_import(tmp_path)
    monkeypatch.setattr(handoff, "_this_process_create_time", lambda: 127.0)
    receipt = json.loads((directory / "audio_import.json").read_bytes())
    handoff.mark_import_for_processing(
        directory,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
    )
    owner = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path), sys_audio=False
    )
    adapter = DurableDecisionAdapter()
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path, capture=owner, decision_adapter=adapter
    )
    try:
        yield directory, owner, adapter, runtime
    finally:
        runtime.shutdown()


def test_held_import_preserves_pending_speaker_and_reuses_native_pipeline(
    imported_runtime, monkeypatch
):
    directory, owner, adapter, runtime = imported_runtime
    adapter.bind_session(directory)
    decision = DecisionRequest(
        "import-speaker", DecisionKind.SPEAKER, "Select the speaker", ("Skip",), {}
    )
    adapter.request(decision)

    assert runtime.hold_imported_postprocessing(directory.name)
    assert not _start(runtime, directory, resume=False)
    assert read_active_marker(directory)["import_held"]
    assert not owner.recover_postprocessing(directory.name)

    invoked = []

    def begin(complete):
        invoked.append((owner.session.session_dir, owner._segment, owner._sys_audio))
        return True

    monkeypatch.setattr(owner, "begin_postprocessing", begin)
    assert _start(runtime, directory)
    assert invoked == [(directory, 1, False)]
    assert runtime.state is RuntimeState.PROCESSING
    assert not read_active_marker(directory)["import_held"]
    presentations = [
        event.payload["request_id"]
        for event in runtime.events.drain()
        if event.name.value == "decision_request"
    ]
    assert presentations == ["import-speaker"]

    assert runtime.hold_imported_postprocessing(directory.name)
    assert owner.processing_control() == "hold"
    owner.finish_processing_control("hold")
    assert read_active_marker(directory)["import_held"]
    reopened = DurableDecisionAdapter()
    reopened.bind_session(directory)
    assert [request.request_id for request in reopened.replay()] == ["import-speaker"]
    assert reopened.replay() == []
    assert not owner.post_processing_pending


def test_import_cannot_adopt_capture_or_replace_active_session(imported_runtime):
    directory, owner, _, runtime = imported_runtime
    path = directory / ".active"
    original = path.read_bytes()
    owner._recording = True
    with pytest.raises(ValueError, match="busy"):
        _start(runtime, directory)
    assert original == path.read_bytes()
    owner._recording = False
    marker = json.loads(original)
    marker.pop("origin")
    path.write_text(json.dumps(marker))
    with pytest.raises(ValueError, match="not owned"):
        _start(runtime, directory)
    assert owner.session is None


def test_archive_handoff_sees_released_slot(tmp_path):
    capture = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path), sys_audio=False
    )
    released = threading.Event()
    result = []

    def hand_over():
        result.append((capture._archive_pipeline_active, capture._pipeline_thread))
        released.set()

    assert capture.begin_archive_model_job(lambda: None, on_release=hand_over)
    assert released.wait(3)
    assert result == [(False, None)]


def test_hold_while_worker_owns_session_stops_at_boundary(
    imported_runtime, monkeypatch
):
    """A cancel during the native worker leaves a resumable committed recording."""
    from scarecrow.pipeline import NativePipelineControlRequestedError

    directory, owner, _, runtime = imported_runtime
    running = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    transcript = directory / "transcript.jsonl"
    before = transcript.read_bytes()

    # Keep real worker/marker/decision ownership, substituting expensive inference.
    def unavailable(*_args, **_kwargs):
        raise ValueError("No synthetic summary model")

    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_admission.capture_summary_job", unavailable
    )

    def pipeline(session, **kwargs):
        assert session.session_dir == directory
        assert kwargs["sys_audio_enabled"]
        assert not kwargs["legacy_default"]
        running.set()
        assert release.wait(5)
        action = kwargs["processing_control"]()
        assert action == "hold"
        raise NativePipelineControlRequestedError(action)

    monkeypatch.setattr("scarecrow.pipeline.run_native_post_session_pipeline", pipeline)
    runtime.bind_event_sink(
        lambda event: (
            finished.set() if event.name.value == "pipeline_finished" else None
        )
    )
    try:
        assert _start(runtime, directory)
        assert running.wait(5)
        assert runtime.hold_imported_postprocessing(directory.name)
    finally:
        release.set()
    assert finished.wait(5)
    assert runtime.state is RuntimeState.STOPPED
    assert read_active_marker(directory)["import_held"]
    assert not owner.post_processing_pending
    assert transcript.read_bytes() == before


def test_explicit_import_resume_adopts_stale_owner_without_microphone(
    imported_runtime, monkeypatch
):
    import os

    directory, owner, _, runtime = imported_runtime
    path = directory / ".active"
    marker = read_active_marker(directory)
    marker.update(pid=2_000_000_000, create_time=1.0, phase="awaiting-decision")
    path.write_text(json.dumps(marker))
    monkeypatch.setattr(owner, "begin_postprocessing", lambda complete: True)
    assert not owner.recover_postprocessing()
    assert _start(runtime, directory)
    adopted = read_active_marker(directory)
    assert adopted["pid"] == os.getpid()
    assert adopted["origin"] == "audio-file-import"
    assert adopted["phase"] == "awaiting-decision"
    assert not (directory / "audio.wav").exists()


def test_successful_import_never_runs_live_gap_transcription(
    imported_runtime, monkeypatch
):
    directory, _, _, runtime = imported_runtime
    finished = threading.Event()
    gap_runs = []
    completed = []

    def finish(event):
        if event.name.value == "pipeline_finished":
            completed.append(event.payload["success"])
            finished.set()

    def no_model(*args, **kwargs):
        raise ValueError("No synthetic summary model")

    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_admission.capture_summary_job", no_model
    )
    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *args, **kwargs: gap_runs.append(args),
    )
    runtime.bind_event_sink(finish)
    assert _start(runtime, directory)
    assert finished.wait(8)
    assert completed == [True]
    assert gap_runs == []
    receipt = json.loads((directory / "audio_import.json").read_bytes())
    assert not (directory / ".active").exists()
    assert handoff.import_completion_matches(directory, receipt)
    assert not handoff.import_completion_matches(
        directory, {**receipt, "intent_id": "other"}
    )


def test_failed_model_leaves_import_resumable_and_capture_idle(
    imported_runtime, monkeypatch
):
    directory, owner, _, runtime = imported_runtime
    finished = threading.Event()

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Synthetic model unavailable")

    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_admission.capture_summary_job", unavailable
    )
    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline", unavailable
    )
    runtime.bind_event_sink(
        lambda event: (
            finished.set() if event.name.value == "pipeline_finished" else None
        )
    )
    assert _start(runtime, directory)
    assert finished.wait(5)
    assert runtime.state is RuntimeState.STOPPED
    assert read_active_marker(directory)["import_held"] is True
    assert not owner.post_processing_pending
    assert not (directory / "audio_import_complete.json").exists()


def test_only_explicit_resume_restores_missing_import_marker(
    imported_runtime, monkeypatch
):
    directory, owner, _, runtime = imported_runtime
    (directory / ".active").unlink()
    monkeypatch.setattr(owner, "begin_postprocessing", lambda complete: True)
    assert not _start(runtime, directory, resume=False)
    assert not (directory / ".active").exists()
    assert _start(runtime, directory)
    marker = read_active_marker(directory)
    receipt = json.loads((directory / "audio_import.json").read_bytes())
    assert marker["intent_id"] == receipt["intent_id"]
    assert marker["intent_digest"] == receipt["intent_digest"]
