"""
Stop-without-summary lifecycle, zero-content flags, and session word-count metrics.
"""

from __future__ import annotations

import json

from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    command,
)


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

    # Patch the import site: ``native_pipeline`` binds the name at import time,
    # so patching ``scarecrow.pipeline`` only works if this test imports it first.
    with patch(
        "scarecrow.legacy_summary.native_pipeline.run_post_session_pipeline"
    ) as mock_pipeline:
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

    # Use the event this call published: the owner may emit its own meter
    # events earlier, with an earlier word count.
    meter_event = runtime.emit_meter(
        0.5, 0.25, elapsed=3.0, word_count=owner.word_count
    )
    assert meter_event in runtime_events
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


def test_start_after_discard_with_live_binding_succeeds(tmp_path) -> None:
    """Owner repro 2026-10-19: start, discard, start failed with ENOENT."""
    from scarecrow.batch_jobs.live_sink import LiveSessionBinder
    from scarecrow.session.archive_turn_spans import JOURNAL_NAME, MARKER_NAME

    sessions: list[Session] = []

    def make_session(**_kwargs):
        sessions.append(Session(base_dir=tmp_path))
        return sessions[-1]

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=make_session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    assert owner._address_book.root == tmp_path.resolve()
    # The production binder, minus the speaker-detection child process.
    binder = LiveSessionBinder(runtime.live_publisher)
    owner.live_turn_sink = binder

    assert runtime.dispatch(command("start", surface="native")).ok
    first = sessions[0]
    assert binder._session is first
    assert runtime.dispatch(command("discard", "d1")).ok
    # Discard closed the binding and journal before moving the folder.
    assert binder._session is None
    discarded = tmp_path / ".discarded" / first.session_dir.name
    assert (discarded / JOURNAL_NAME).exists()
    assert not (discarded / MARKER_NAME).exists()

    response = runtime.dispatch(command("start", "start-2", surface="native"))
    assert response.ok, response.error
    assert binder._session is sessions[1]
    assert runtime.dispatch(command("stop", "stop")).ok
