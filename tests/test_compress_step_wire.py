"""Compression progress reported by the native runtime for synthetic recordings."""

from itertools import groupby

import pytest

from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
    audio_compaction_trigger,
)
from scarecrow.runtime_protocol import ProcessingStepName
from scarecrow.session import Session
from scarecrow.session.audio_compaction import CompactionResult
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)
from tests.test_native_runtime_compaction import SESSION_NAME, _synthetic_audio


def _finish(root, monkeypatch, *, skip_processing=False, events=None):
    session = Session(base_dir=root, name=SESSION_NAME)
    directory = session.session_dir
    _synthetic_audio(directory)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **kwargs: session,
        recorder_factory=lambda **kwargs: _HeadlessResource(),
        aec_factory=lambda **kwargs: _HeadlessResource(),
        batch_factory=lambda **kwargs: _HeadlessBatch(),
        preferences_store=CapturePreferencesStore(root / "preferences.json"),
        sys_audio=False,
    )
    # Force the native step-reporting path.
    monkeypatch.setattr(
        "scarecrow.legacy_summary.pipeline.deliberate_legacy_default",
        lambda *args, **kwargs: False,
    )
    if events is None:
        events = []

    def receive(event):
        events.append(event)
        if (
            skip_processing
            and event.name is EventName.PROCESSING_STEP
            and event.payload["step"] == "review"
            and event.payload["state"] == "skipped"
        ):
            owner.request_processing_control("skip")

    runtime = RuntimeCoordinator(
        capture=owner, event_sink=receive, recordings_root=root
    )
    assert runtime.dispatch(command("start", surface="native")).ok
    assert runtime.dispatch(command("stop_without_summary", "stop-1")).ok
    assert runtime.start_pending_postprocessing()
    worker = owner._pipeline_thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()

    (finished,) = [e for e in events if e.name is EventName.PIPELINE_FINISHED]
    assert finished.payload["success"] is True, finished.payload
    assert finished.payload["processing_skipped"] is skip_processing
    boundary = events.index(finished)
    assert all(e.name is not EventName.PROCESSING_STEP for e in events[boundary:])
    steps = [
        e.payload for e in events[:boundary] if e.name is EventName.PROCESSING_STEP
    ]
    last = {p["step"]: p["state"] for p in steps}
    assert set(last) == {step.value for step in ProcessingStepName}
    assert set(last.values()) <= {"done", "skipped", "failed"}
    compress = [p for p in steps if p["step"] == "compress"]
    states = [state for state, _ in groupby(p["state"] for p in compress)]
    return directory, states, compress[-1]["detail"]


def test_real_compaction_reports_running_then_done(tmp_path, monkeypatch):
    directory, states, _ = _finish(tmp_path, monkeypatch)
    assert not (directory / "audio.wav").exists()
    assert (directory / "audio.flac").is_file()
    assert states == ["pending", "running", "done"]


def _raise_oserror(directory):
    raise OSError(f"synthetic-diagnostic {directory}/audio.wav")


def _return_problems(directory):
    return CompactionResult((), {}, {"audio.wav": f"synthetic-diagnostic {directory}"})


@pytest.mark.parametrize("failure", [_raise_oserror, _return_problems])
def test_failed_compaction_reports_content_free_reason(tmp_path, monkeypatch, failure):
    events = []
    observed = []

    def fail(directory, **kwargs):
        latest = next(
            (
                e.payload["state"]
                for e in reversed(events)
                if e.name is EventName.PROCESSING_STEP
                and e.payload["step"] == "compress"
            ),
            None,
        )
        observed.append(latest)
        assert latest == "running"
        return failure(directory)

    monkeypatch.setattr(audio_compaction_trigger, "compact_recording", fail)
    directory, states, detail = _finish(tmp_path, monkeypatch, events=events)
    # The runtime can catch the stub's assertion on the pipeline thread.
    assert observed == ["running"]
    assert (directory / "audio.wav").is_file()
    assert states == ["pending", "running", "skipped"]
    assert detail.strip() and len(detail) <= 200
    assert detail != "not needed"
    for private in ("/", "\\", directory.name, "audio.wav", "synthetic-diagnostic"):
        assert private not in detail


def test_skipped_processing_does_not_start_compression(tmp_path, monkeypatch):
    directory, states, detail = _finish(tmp_path, monkeypatch, skip_processing=True)
    assert (directory / "audio.wav").is_file()
    assert states == ["pending", "skipped"]
    assert detail in {"not needed", "stop requested"}
