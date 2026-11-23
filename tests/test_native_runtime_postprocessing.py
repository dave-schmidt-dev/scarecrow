"""``pipeline_finished`` names the finished recording so the Mac app can open it."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

from scarecrow import gap_fills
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
    order: list[str] = []
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: (order.append("replay"), outcomes.pop(0))[1],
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
    assert order == [
        "Retrying saved speech gaps (2/3)",
        "Retrying saved speech gaps (3/3)",
    ]


def test_summary_stays_held_when_gap_has_no_replayable_audio(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic unlocated gap")
    monkeypatch.setattr(
        "scarecrow.gap_fill_job.run_after_stop_hook",
        lambda *_args, **_kwargs: SimpleNamespace(
            available=True, counts={"skipped": 1}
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

    try:
        gap_recovery.recover_gaps_before_summary(
            session, lambda _message: None, lambda: False
        )
    except RuntimeError as exc:
        assert str(exc) == "Speech recovery could not verify the saved audio ranges."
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

    try:
        gap_recovery.recover_gaps_before_summary(
            session, lambda _message: None, lambda: False
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "Speech recovery left archived audio unresolved; summary is held."
        )
    else:
        raise AssertionError("a truncated recovery must block summary admission")
