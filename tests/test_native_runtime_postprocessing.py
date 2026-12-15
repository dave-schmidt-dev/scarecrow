"""``pipeline_finished`` names the finished recording so the Mac app can open it."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from scarecrow import gap_fill_job, gap_fills
from scarecrow.capture_executor import gap_recovery
from scarecrow.legacy_summary import native_pipeline
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.pipeline import PostSessionResult
from scarecrow.session import Session
from scarecrow.session_layout import STT_GAPS
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)

Stage = Callable[..., PostSessionResult]


def _finish(
    tmp_path, stage: Stage, *, stop: str = "stop"
) -> tuple[Session, RuntimeCoordinator, dict[str, object]]:
    """Record, stop, run post-processing through ``stage``; return the finish payload.

    ``stage(session, owner, **pipeline_kwargs)`` stands in for the post-session
    pipeline so a test can rename, fail, or request a discard mid-run.
    """
    session = Session(base_dir=tmp_path)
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
    assert runtime.dispatch(command(stop, "stop-1")).ok
    assert runtime.state is RuntimeState.PROCESSING
    # Patch the name where the native wrapper looks it up, not its origin.
    with patch.object(native_pipeline, "run_post_session_pipeline") as pipeline:
        pipeline.side_effect = lambda _dir, **kwargs: stage(session, owner, **kwargs)
        assert runtime.start_pending_postprocessing()
        worker = owner._pipeline_thread
        assert worker is not None
        worker.join(timeout=5.0)
        assert not worker.is_alive()
    assert pipeline.call_count == 1
    finished = [e for e in events if e.name is EventName.PIPELINE_FINISHED]
    assert len(finished) == 1
    return session, runtime, finished[0].payload


def _assert_names_folder(payload: dict[str, object], session: Session) -> None:
    """The address is the bare folder name the library lists, read after the run."""
    address = payload["recording_address"]
    assert isinstance(address, str)
    assert address == session.session_dir.name
    assert "/" not in address
    assert session.session_dir.is_dir()


def test_full_pipeline_finish_names_the_recording_folder(tmp_path) -> None:
    session, runtime, payload = _finish(
        tmp_path, lambda *_args, **_kwargs: PostSessionResult()
    )

    assert payload["success"] is True
    assert payload["summary_skipped"] is False
    assert runtime.state is RuntimeState.STOPPED
    _assert_names_folder(payload, session)


def test_expiry_flag_survives_the_capture_completion_callback(tmp_path) -> None:
    session, runtime, payload = _finish(
        tmp_path, lambda *_args, **_kwargs: PostSessionResult(review_timed_out=True)
    )
    assert payload["success"] is True
    assert payload["error"] is None
    assert payload["review_timed_out"] is True
    assert runtime.state is RuntimeState.STOPPED
    _assert_names_folder(payload, session)


def test_skip_summary_finish_names_the_recording_folder(tmp_path) -> None:
    def skip(*_args, skip_summary=False, **_kwargs) -> PostSessionResult:
        assert skip_summary is True
        return PostSessionResult(skipped=True)

    session, runtime, payload = _finish(tmp_path, skip, stop="stop_without_summary")

    assert payload["success"] is True
    assert payload["summary_skipped"] is True
    assert runtime.state is RuntimeState.STOPPED
    _assert_names_folder(payload, session)


def test_address_is_the_folder_after_a_rename_during_processing(tmp_path) -> None:
    before: list[str] = []

    def rename(session, *_args, **_kwargs) -> PostSessionResult:
        before.append(session.session_dir.name)
        session.rename("Synthetic review")
        return PostSessionResult()

    session, _, payload = _finish(tmp_path, rename)

    assert payload["success"] is True
    _assert_names_folder(payload, session)
    assert payload["recording_address"] == f"{before[0][:19]}_synthetic-review"
    assert payload["recording_address"] != before[0]


def test_failed_finish_still_names_the_kept_folder(tmp_path) -> None:
    def fail(*_args, **_kwargs) -> PostSessionResult:
        raise RuntimeError("synthetic stage failure")

    session, runtime, payload = _finish(tmp_path, fail)

    assert payload["success"] is False
    assert runtime.state is RuntimeState.PROCESSING
    _assert_names_folder(payload, session)


def test_discarded_finish_carries_no_address(tmp_path) -> None:
    folders: list = []

    def discard(session, owner, **_kwargs) -> PostSessionResult:
        folders.append(session.session_dir)
        owner.request_processing_control("discard")
        raise RuntimeError("synthetic stage stopped for discard")

    _, runtime, payload = _finish(tmp_path, discard)

    assert payload["success"] is True
    assert payload["discarded"] is True
    assert payload["recording_address"] is None
    assert runtime.state is RuntimeState.DISCARDED
    assert not folders[0].exists()
    assert (tmp_path / ".discarded" / folders[0].name).is_dir()


def test_saved_gap_retry_completes_before_summary_admission(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    gaps = STT_GAPS.at(session.session_dir)
    gaps.write_text("synthetic pending gap")
    outcomes = [
        SimpleNamespace(available=True, counts={"failed": 1}),
        SimpleNamespace(available=True, counts={"failed": 1}),
        SimpleNamespace(available=True, counts={"filled": 1}),
    ]
    runs = [0]
    durable_progress = [0]

    def run_recovery(*_args, **_kwargs):
        outcome = outcomes.pop(0)
        runs[0] += 1
        if outcome.counts.get("filled"):
            durable_progress[0] += 1
        return outcome

    order: list[str] = []
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: (order.append("replay"), run_recovery())[1],
    )
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _session: {"pending": runs[0] < 3, "capacity_blocked": False},
    )
    monkeypatch.setattr(
        gap_recovery,
        "_recovery_progress_signature",
        lambda _session: tuple(durable_progress),
    )
    monkeypatch.setattr(
        gap_recovery, "_assert_terminal_skips_are_documented", lambda _session: None
    )
    monkeypatch.setattr(
        "scarecrow.recording_recovered_intervals.assert_recovery_ready",
        lambda _session: None,
    )
    monkeypatch.setattr(
        gap_recovery.time, "sleep", lambda delay: order.append(str(delay))
    )
    monkeypatch.setattr(gap_fills, "load_rows", lambda _session: [])

    gap_recovery.recover_gaps_before_summary(session, order.append, lambda: False)
    order.append("summary")

    assert order == [
        "replay",
        "Retrying saved speech gaps (2/3)",
        "0.25",
        "replay",
        "Retrying saved speech gaps (3/3)",
        "0.5",
        "replay",
        "summary",
    ]


def test_summary_waits_when_saved_gap_retries_are_exhausted(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic pending gap")
    order: list[str] = []
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: SimpleNamespace(available=True, counts={"failed": 1}),
    )
    monkeypatch.setattr(
        gap_recovery.gap_fills,
        "load_rows",
        lambda _session: [
            {
                "status": gap_fills.FAILED,
                "reason": "timeout_drops",
                "provenance": {"retry_exhausted": True},
            }
        ],
    )
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _session: {"pending": True, "capacity_blocked": False},
    )
    monkeypatch.setattr(
        gap_recovery, "_retry_exhaustion_cause", lambda _session: "timeout_drops"
    )
    monkeypatch.setattr(gap_recovery.time, "sleep", lambda _delay: None)

    try:
        gap_recovery.recover_gaps_before_summary(session, order.append, lambda: False)
    except RuntimeError as exc:
        assert str(exc) == (
            "Speech recovery exhausted three attempts after timeout_drops; "
            "transcript gaps remain."
        )
    else:
        raise AssertionError("unrecovered speech gaps must block summary admission")
    assert order == []


def test_summary_stays_held_when_gap_has_no_replayable_audio(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic unlocated gap")
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: SimpleNamespace(
            available=True, counts={"skipped": 1}
        ),
    )
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _session: {"pending": False, "capacity_blocked": False},
    )
    monkeypatch.setattr(
        gap_recovery,
        "_assert_terminal_skips_are_documented",
        lambda _session: (_ for _ in ()).throw(
            RuntimeError(
                "Speech recovery found audio that cannot be replayed; summary is held."
            )
        ),
    )

    try:
        gap_recovery.recover_gaps_before_summary(
            session, lambda _message: None, lambda: False
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "Speech recovery found audio that cannot be replayed; summary is held."
        )
    else:
        raise AssertionError("unarchived audio must block a complete summary")


def test_summary_stays_held_when_gap_audio_cannot_be_verified(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic gap")
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: SimpleNamespace(available=False, counts={}),
    )
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _session: {"pending": True, "capacity_blocked": False},
    )
    monkeypatch.setattr(
        gap_recovery, "_recovery_progress_signature", lambda _session: None
    )
    monkeypatch.setattr(gap_recovery.time, "sleep", lambda _delay: None)

    try:
        gap_recovery.recover_gaps_before_summary(
            session, lambda _message: None, lambda: False
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "Speech recovery could not complete saved audio ranges; "
            "transcript gaps remain."
        )
    else:
        raise AssertionError("unverified saved audio must block summary admission")


def test_summary_stays_held_when_a_filled_row_truncated_audio(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic gap")
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: SimpleNamespace(available=True, counts={"filled": 1}),
    )
    monkeypatch.setattr(
        gap_fills,
        "load_rows",
        lambda _session: [{"truncated_seconds": 1.0, "unlocated_seconds": 0.0}],
    )
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _session: {"pending": True, "capacity_blocked": False},
    )
    monkeypatch.setattr(
        gap_recovery, "_recovery_progress_signature", lambda _session: ()
    )
    monkeypatch.setattr(gap_recovery, "_retry_exhaustion_cause", lambda _session: None)
    monkeypatch.setattr(gap_recovery.time, "sleep", lambda _delay: None)

    try:
        gap_recovery.recover_gaps_before_summary(
            session, lambda _message: None, lambda: False
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "Speech recovery could not complete saved audio ranges; "
            "transcript gaps remain."
        )
    else:
        raise AssertionError("a truncated recovery must block summary admission")


def test_stop_path_continues_replay_after_the_180_second_run_cap(tmp_path, monkeypatch):
    """Normal post-processing waits until every archived slice is replayed."""
    session = Session(base_dir=tmp_path)
    duration = 181.0
    gap = {
        "source": "sys",
        "start_s": 10.0,
        "duration_s": duration,
        "bucket": "timeout_drops",
        "bounds": "audio",
        "ranges": [
            {
                "source": "sys",
                "segment_id": "1",
                "audio_asset_id": "audio_sys",
                "start_frame": 0,
                "end_frame": int(duration * gap_fill_job.STT_RATE),
                "sample_rate": gap_fill_job.STT_RATE,
            }
        ],
        "ranges_rejected": [],
        "unlocated": [],
    }
    STT_GAPS.at(session.session_dir).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": [gap]}),
        encoding="utf-8",
    )
    audio_map = SimpleNamespace(available=True, gaps=[gap])
    monkeypatch.setattr(gap_fill_job, "build_turn_audio_map", lambda _path: audio_map)
    monkeypatch.setattr(
        "scarecrow.turn_audio_map.build_turn_audio_map", lambda _path: audio_map
    )
    monkeypatch.setattr(
        gap_fill_job,
        "_pcm_pieces",
        lambda _map, _gap: [
            np.zeros(int(duration * gap_fill_job.STT_RATE), dtype=np.float32)
        ],
    )
    monkeypatch.setattr(gap_fill_job, "_model_name", lambda *_a, **_k: "test-model")
    calls: list[int] = []

    def transcribe(audio, _source, _elapsed):
        calls.append(len(audio))
        return "recovered phrase"

    monkeypatch.setattr(gap_fill_job, "_default_transcriber", lambda *_a: transcribe)
    monkeypatch.setattr(gap_recovery.time, "sleep", lambda _delay: None)

    gap_recovery.recover_gaps_before_summary(
        session, lambda _message: None, lambda: False
    )

    assert len(calls) == 7
    row = gap_fills.load_rows(session.session_dir)[0]
    assert row["status"] == gap_fills.FILLED
    assert row["truncated_seconds"] == 0
    assert row["text"] == " ".join(["recovered phrase"] * 7)


def test_stop_path_admits_a_digest_bound_incomplete_audio_notice(tmp_path, monkeypatch):
    """Only a valid fixed notice can make a terminal skipped interval ready."""
    session = Session(base_dir=tmp_path)
    gap = {
        "source": "sys",
        "start_s": 10.0,
        "duration_s": 1.0,
        "bucket": "timeout_drops",
        "bounds": "none",
        "ranges": [],
        "ranges_rejected": [],
        "unlocated": [],
    }
    STT_GAPS.at(session.session_dir).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": [gap]}),
        encoding="utf-8",
    )
    audio_map = SimpleNamespace(available=True, gaps=[gap])
    monkeypatch.setattr(gap_fill_job, "build_turn_audio_map", lambda _path: audio_map)
    monkeypatch.setattr(
        "scarecrow.turn_audio_map.build_turn_audio_map", lambda _path: audio_map
    )
    monkeypatch.setattr(
        gap_fill_job,
        "_default_transcriber",
        lambda *_a: lambda *_args: (_ for _ in ()).throw(AssertionError("unused")),
    )

    gap_recovery.recover_gaps_before_summary(
        session, lambda _message: None, lambda: False
    )

    row = gap_fills.load_rows(session.session_dir)[0]
    assert row["status"] == gap_fills.SKIPPED
    assert row["gaps_sha256"] == gap_fills.gaps_digest(session.session_dir)
    assert row["incomplete_audio"]["notice"] == gap_fills.INCOMPLETE_AUDIO_NOTICE
