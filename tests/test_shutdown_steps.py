"""Unit tests for scarecrow.shutdown, in isolation.

No Textual App involved — every step function is exercised directly against
a ``shutdown.ShutdownContext`` built from fakes (mirroring how
tests/test_capture.py and tests/test_devices.py fake recorders/sessions for
their free-function modules). ``batch``/``session``/``transcriber`` are
``MagicMock``s; ``show_error``/``record_transcript`` are plain
list-appending callables so assertions can inspect exactly what surfaced.
See ``scarecrow/shutdown.py``'s module docstring for the app.py
``_cleanup_*`` methods each function replaces.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import shutdown

# ---------------------------------------------------------------------------
# ShutdownContext construction helper
# ---------------------------------------------------------------------------


def _fmt_elapsed(secs: int) -> str:
    """Stand-in for app.py's ``_format_elapsed`` — same HH:MM:SS contract,
    without importing app.py (and Textual) into these unit tests."""
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


def _ctx_defaults(overrides: dict) -> dict:
    base = dict(
        batch=MagicMock(),
        transcriber=None,
        session=None,
        audio_recorder=None,
        sys_capture=None,
        capture_health=None,
        stt_mic_source=None,
        tick_timer=None,
        batch_timer=None,
        elapsed=0,
        word_count=0,
        current_segment=1,
        include_ui=False,
        show_error=lambda _msg: None,
        record_transcript=lambda *a, **kw: None,
        format_elapsed=_fmt_elapsed,
    )
    base.update(overrides)
    return base


def _ctx(**overrides) -> shutdown.ShutdownContext:
    """Build a ShutdownContext for tests that don't need to inspect what
    show_error/record_transcript were called with — use _ctx_with_captures
    for those."""
    return shutdown.ShutdownContext(**_ctx_defaults(overrides))


def _ctx_with_captures(**overrides):
    """Like _ctx but returns (ctx, show_error_calls, record_transcript_calls)
    so callers can assert on exactly what was surfaced."""
    show_error_calls: list[str] = []
    record_transcript_calls: list[tuple] = []
    merged = {
        "show_error": lambda msg: show_error_calls.append(msg),
        "record_transcript": lambda *a, **kw: record_transcript_calls.append((a, kw)),
        **overrides,
    }
    ctx = shutdown.ShutdownContext(**_ctx_defaults(merged))
    return ctx, show_error_calls, record_transcript_calls


def test_shutdown_context_missing_field_raises_loudly() -> None:
    """PM-5: a construction call missing a required field must fail loudly
    (TypeError), never silently default. ShutdownContext deliberately
    defines no field defaults."""
    with pytest.raises(TypeError):
        shutdown.ShutdownContext(batch=MagicMock())  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# pause_timers()
# ---------------------------------------------------------------------------


def test_pause_timers_pauses_both_present_timers() -> None:
    tick_timer = MagicMock()
    batch_timer = MagicMock()
    ctx = _ctx(tick_timer=tick_timer, batch_timer=batch_timer)

    shutdown.pause_timers(ctx)

    tick_timer.pause.assert_called_once()
    batch_timer.pause.assert_called_once()


def test_pause_timers_tolerates_absent_timers() -> None:
    """app.py origin used hasattr() guards for timers not yet created
    (pre-on_mount construction); the None-supplying getattr() at the
    call-site collapses to the same no-op here. Must not raise."""
    ctx = _ctx(tick_timer=None, batch_timer=None)

    shutdown.pause_timers(ctx)  # must not raise


# ---------------------------------------------------------------------------
# stop_recorder()
# ---------------------------------------------------------------------------


def test_stop_recorder_stops_mic_and_aggregate_writer() -> None:
    mic = MagicMock()
    sys_cap = MagicMock()
    shutdown.stop_recorder(_ctx(audio_recorder=mic, sys_capture=sys_cap))
    mic.stop.assert_called_once()
    sys_cap.stop.assert_called_once()


def test_stop_recorder_surfaces_mic_stop_failure_when_include_ui() -> None:
    """INV-6: a failed mic .stop() must be logged AND surfaced via
    show_error when include_ui is True."""
    mic = MagicMock()
    mic.stop.side_effect = RuntimeError("PortAudio closed")
    ctx, show_error_calls, _ = _ctx_with_captures(audio_recorder=mic, include_ui=True)

    shutdown.stop_recorder(ctx)

    assert len(show_error_calls) == 1
    assert "PortAudio closed" in show_error_calls[0]


def test_stop_recorder_mic_stop_failure_not_surfaced_without_include_ui() -> None:
    """Without include_ui, the failure is logged but must not call show_error
    (mirrors every other include_ui-gated step)."""
    mic = MagicMock()
    mic.stop.side_effect = RuntimeError("PortAudio closed")
    ctx, show_error_calls, _ = _ctx_with_captures(audio_recorder=mic, include_ui=False)

    shutdown.stop_recorder(ctx)  # must not raise

    assert show_error_calls == []


def test_stop_recorder_sys_stop_failure_is_swallowed_not_surfaced() -> None:
    """Sys-capture stop failures are logged only — never routed through
    show_error, matching the app.py original (asymmetric with the mic
    branch, which does surface)."""
    sys_cap = MagicMock()
    sys_cap.stop.side_effect = RuntimeError("sys tap gone")
    ctx, show_error_calls, _ = _ctx_with_captures(sys_capture=sys_cap, include_ui=True)

    shutdown.stop_recorder(ctx)  # must not raise

    assert show_error_calls == []


# ---------------------------------------------------------------------------
# flush_audio()
# ---------------------------------------------------------------------------


def test_flush_audio_sets_ignore_results_before_waiting() -> None:
    """Shutdown race guard: set_ignore_results(True) must be called before
    wait_for_workers, or a late callback can duplicate captured text."""
    call_order: list[str] = []
    batch = MagicMock()
    batch.set_ignore_results.side_effect = lambda v: call_order.append(
        "set_ignore_results"
    )
    batch.wait_for_workers.side_effect = lambda: (
        call_order.append("wait_for_workers") or (True, [])
    )
    ctx = _ctx(batch=batch)

    shutdown.flush_audio(ctx)

    assert call_order == ["set_ignore_results", "wait_for_workers"]


def test_flush_audio_replays_captured_transcripts_and_flushes_final() -> None:
    batch = MagicMock()
    batch.wait_for_workers.return_value = (True, [("hello world", "mic", 12)])
    ctx, _, record_calls = _ctx_with_captures(batch=batch, include_ui=True)

    shutdown.flush_audio(ctx)

    assert record_calls == [
        (("hello world", 12), {"include_ui": True, "source": "mic"})
    ]
    batch.flush_final.assert_called_once_with(
        ctx.audio_recorder, ctx.sys_capture, include_ui=True
    )


def test_flush_audio_worker_timeout_skips_final_flush_and_shows_error() -> None:
    batch = MagicMock()
    batch.wait_for_workers.return_value = (False, [])
    ctx, show_error_calls, _ = _ctx_with_captures(batch=batch, include_ui=True)

    shutdown.flush_audio(ctx)

    batch.flush_final.assert_not_called()
    assert len(show_error_calls) == 1
    assert "timed out" in show_error_calls[0]


def test_flush_audio_worker_timeout_without_include_ui_stays_silent() -> None:
    batch = MagicMock()
    batch.wait_for_workers.return_value = (False, [])
    ctx, show_error_calls, _ = _ctx_with_captures(batch=batch, include_ui=False)

    shutdown.flush_audio(ctx)

    batch.flush_final.assert_not_called()
    assert show_error_calls == []


def test_flush_audio_keyboard_interrupt_does_not_propagate_or_surface_error() -> None:
    """H1/data-loss guard: KeyboardInterrupt during wait_for_workers must be
    swallowed (continuing cleanup) and must NOT be routed through
    show_error (only genuine Exceptions are user-facing errors).

    Negative-control verified: temporarily narrowing shutdown.flush_audio's
    ``except BaseException`` to ``except Exception`` makes this test fail
    with an unhandled KeyboardInterrupt, confirming the assertion actually
    exercises the BaseException-catching branch rather than passing
    vacuously.
    """
    batch = MagicMock()
    batch.wait_for_workers.side_effect = KeyboardInterrupt
    ctx, show_error_calls, _ = _ctx_with_captures(batch=batch, include_ui=True)

    shutdown.flush_audio(ctx)  # must not raise

    assert show_error_calls == []


def test_flush_audio_generic_exception_surfaces_via_show_error() -> None:
    """Contrasts with the KeyboardInterrupt case: a genuine Exception during
    the flush IS a user-facing error when include_ui is True."""
    batch = MagicMock()
    batch.wait_for_workers.side_effect = RuntimeError("GPU OOM")
    ctx, show_error_calls, _ = _ctx_with_captures(batch=batch, include_ui=True)

    shutdown.flush_audio(ctx)  # must not raise

    assert len(show_error_calls) == 1
    assert "GPU OOM" in show_error_calls[0]


# ---------------------------------------------------------------------------
# shutdown_executor()
# ---------------------------------------------------------------------------


def test_shutdown_executor_calls_batch_shutdown_with_grace_period() -> None:
    batch = MagicMock()
    ctx = _ctx(batch=batch)

    shutdown.shutdown_executor(ctx)

    batch.shutdown.assert_called_once_with(wait=True, grace_seconds=10.0)


# ---------------------------------------------------------------------------
# shutdown_transcriber()
# ---------------------------------------------------------------------------


def test_shutdown_transcriber_none_is_a_noop() -> None:
    ctx = _ctx(transcriber=None)

    shutdown.shutdown_transcriber(ctx)  # must not raise


def test_shutdown_transcriber_not_ready_is_a_noop() -> None:
    transcriber = MagicMock(is_ready=False)
    ctx = _ctx(transcriber=transcriber)

    shutdown.shutdown_transcriber(ctx)

    transcriber.shutdown.assert_not_called()


def test_shutdown_transcriber_ready_calls_shutdown_with_timeout() -> None:
    transcriber = MagicMock(is_ready=True)
    ctx = _ctx(transcriber=transcriber)

    shutdown.shutdown_transcriber(ctx)

    transcriber.shutdown.assert_called_once_with(timeout=5)


def test_shutdown_transcriber_failure_surfaces_when_include_ui() -> None:
    transcriber = MagicMock(is_ready=True)
    transcriber.shutdown.side_effect = RuntimeError("daemon hung")
    ctx, show_error_calls, _ = _ctx_with_captures(
        transcriber=transcriber, include_ui=True
    )

    shutdown.shutdown_transcriber(ctx)  # must not raise

    assert len(show_error_calls) == 1
    assert "daemon hung" in show_error_calls[0]


# ---------------------------------------------------------------------------
# session_metrics()
# ---------------------------------------------------------------------------


def test_session_metrics_none_session_is_a_noop() -> None:
    ctx = _ctx(session=None)

    shutdown.session_metrics(ctx)  # must not raise


def test_session_metrics_appends_expected_event() -> None:
    session = MagicMock()
    ctx = _ctx(session=session, elapsed=125, word_count=42)

    shutdown.session_metrics(ctx)

    session.append_event.assert_called_once()
    (event,), _kwargs = session.append_event.call_args
    assert event["type"] == "session_metrics"
    assert event["elapsed"] == 125
    assert event["word_count"] == 42
    assert "timestamp" in event


# ---------------------------------------------------------------------------
# session_end_header()
# ---------------------------------------------------------------------------


def test_session_end_header_none_session_is_a_noop() -> None:
    ctx = _ctx(session=None)

    shutdown.session_end_header(ctx)  # must not raise


def test_session_end_header_writes_header() -> None:
    session = MagicMock()
    ctx = _ctx(session=session)

    shutdown.session_end_header(ctx)

    session.write_end_header.assert_called_once()


# ---------------------------------------------------------------------------
# finalize_session()
# ---------------------------------------------------------------------------


def test_finalize_session_none_session_is_a_noop() -> None:
    ctx = _ctx(session=None)

    shutdown.finalize_session(ctx)  # must not raise


def test_finalize_session_calls_finalize() -> None:
    session = MagicMock()
    ctx = _ctx(session=session)

    shutdown.finalize_session(ctx)

    session.finalize.assert_called_once()


def test_finalize_session_failure_surfaces_when_include_ui() -> None:
    session = MagicMock()
    session.finalize.side_effect = RuntimeError("disk full")
    ctx, show_error_calls, _ = _ctx_with_captures(session=session, include_ui=True)

    shutdown.finalize_session(ctx)  # must not raise

    assert len(show_error_calls) == 1
    assert "disk full" in show_error_calls[0]


def test_finalize_session_failure_silent_without_include_ui() -> None:
    session = MagicMock()
    session.finalize.side_effect = RuntimeError("disk full")
    ctx, show_error_calls, _ = _ctx_with_captures(session=session, include_ui=False)

    shutdown.finalize_session(ctx)  # must not raise

    assert show_error_calls == []


# ---------------------------------------------------------------------------
# CLEANUP_STEP_NAMES
# ---------------------------------------------------------------------------


def test_cleanup_step_names_matches_pinned_ten_step_order() -> None:
    """Reference constant only (not consumed by cleanup_after_exit's own
    executable list — see app.py) but must stay in sync with the pinned
    order in tests/test_app_shutdown.py::
    test_cleanup_after_exit_step_order_and_no_swallowed_errors."""
    assert shutdown.CLEANUP_STEP_NAMES == (
        "pause_timers",
        "stop_recorder",
        "flush_audio",
        "clear_recorder",
        "shutdown_executor",
        "shutdown_transcriber",
        "session_metrics",
        "session_end_header",
        "session_finalize",
        "reset_state",
    )


# ---------------------------------------------------------------------------
# Phase 2 (post-exit): run_post_exit ordering + write-backs
#
# These exercise shutdown.run_post_exit directly rather than through
# ScarecrowApp. That matters for the marker ordering below: the app-level
# INV-5 test asserts on the .active file itself, and cannot see an early
# release, because _run_pipeline's first act is stamp_active_phase(), which
# rewrites the marker whole and so RE-CREATES one that was just released
# (session.py:766-775). Asserting on call order instead of on the file makes
# the ordering observable.
# ---------------------------------------------------------------------------


def _pipeline_result(**overrides) -> SimpleNamespace:
    base = dict(skipped=True, summary_path=None, diar_elapsed=0.0, summ_elapsed=0.0)
    base.update(overrides)
    return SimpleNamespace(**base)


def _post_exit_session(tmp_path: Path, calls: list[str]) -> MagicMock:
    session = MagicMock()
    session.session_dir = tmp_path
    session.finalize_rename.side_effect = lambda: calls.append("finalize_rename")
    session.release_active_marker.side_effect = lambda: calls.append("release_marker")
    return session


def test_run_post_exit_renames_then_runs_the_pipeline_then_releases(
    tmp_path: Path,
) -> None:
    """INV-5 ordering, pinned as call order: the pending ``/mn`` rename lands
    first (writers are closed, and external tools must still see a live
    marker across the move), the pipeline runs second, and the marker is
    released only afterwards.

    Fails if the rename is dropped, if it moves after the pipeline, or if the
    release is hoisted ahead of the pipeline.
    """
    calls: list[str] = []
    session = _post_exit_session(tmp_path, calls)

    def fake_pipeline(*_args, **_kwargs):
        calls.append("pipeline")
        return _pipeline_result()

    with patch("scarecrow.pipeline.run_post_session_pipeline", fake_pipeline):
        shutdown.run_post_exit(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            skip_summary=True,
            obsidian_dir=None,
            set_summary_path=lambda _p: None,
        )

    assert calls == ["finalize_rename", "pipeline", "release_marker"], (
        f"post-exit must rename -> process -> release; got {calls}"
    )


def test_run_post_exit_releases_the_marker_when_the_rename_itself_raises(
    tmp_path: Path,
) -> None:
    """The ``finally`` has to cover the rename too, not just the pipeline —
    a session whose rename fails must not keep a stuck ``.active`` marker."""
    calls: list[str] = []
    session = _post_exit_session(tmp_path, calls)
    session.finalize_rename.side_effect = OSError("rename failed")

    with (
        patch("scarecrow.pipeline.run_post_session_pipeline", lambda *a, **kw: None),
        pytest.raises(OSError),
    ):
        shutdown.run_post_exit(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            skip_summary=True,
            obsidian_dir=None,
            set_summary_path=lambda _p: None,
        )

    assert calls == ["release_marker"], (
        f"the marker must be released even if finalize_rename raises; got {calls}"
    )


def test_a_skipped_pipeline_reports_no_summary_path(tmp_path: Path) -> None:
    """``skipped`` (quick-quit) must return before any summary write-back."""
    written: list[Path] = []
    session = _post_exit_session(tmp_path, [])

    with patch(
        "scarecrow.pipeline.run_post_session_pipeline",
        lambda *a, **kw: _pipeline_result(skipped=True, summary_path=tmp_path / "x.md"),
    ):
        shutdown.run_post_exit(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            skip_summary=True,
            obsidian_dir=None,
            set_summary_path=written.append,
        )

    assert written == [], f"a skipped pipeline must write back nothing; got {written}"


def test_both_summary_write_backs_reach_the_caller_in_order(tmp_path: Path) -> None:
    """``set_summary_path`` replaces the old ``self._summary_path`` assignment,
    and must still fire at BOTH points the inline version assigned: once from
    ``_regenerate_summary`` mid-review, and once with the pipeline's final
    path.

    Dropping either one leaves the app pointing at a stale summary (or at
    ``None``) after a review that rewrote the file, which is what the app
    reports on exit.
    """
    regenerated = tmp_path / "regenerated.md"
    final = tmp_path / "final.md"
    written: list[Path] = []
    session = _post_exit_session(tmp_path, [])

    def fake_pipeline(_session_dir, *, review_fn, **_kwargs):
        review_fn(tmp_path / "draft.md")  # pipeline reached the review stage
        return _pipeline_result(skipped=False, summary_path=final)

    def fake_review(_session_dir, _result, *, regenerate_fn, **_kwargs):
        regenerate_fn(["a round of edits"])
        return (final, False, False)

    with (
        patch("scarecrow.pipeline.run_post_session_pipeline", fake_pipeline),
        patch("scarecrow.pipeline.run_summary_task_review", fake_review),
        patch("scarecrow.summarizer.apply_targeted_edits", return_value=regenerated),
    ):
        shutdown.run_post_exit(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            skip_summary=False,
            obsidian_dir=None,
            set_summary_path=written.append,
        )

    assert written == [regenerated, final], (
        f"both write-backs must fire, regenerate first; got {written}"
    )


# ---------------------------------------------------------------------------
# Phase 2 (post-exit): collect_metrics
# ---------------------------------------------------------------------------


def test_collect_metrics_formats_duration_through_the_injected_helper() -> None:
    """Duration comes from ``ctx.format_elapsed``, not from a local
    reimplementation — the app injects the same helper its live clock uses."""
    out = shutdown.collect_metrics(_ctx(elapsed=3661, word_count=42))

    assert "  Duration:    01:01:01" in out
    assert "  Words:       42" in out


def test_dropped_system_audio_frames_are_surfaced_in_the_summary() -> None:
    """INV-6: dropped frames are always surfaced, never silently swallowed.

    This summary is the only place a user is told, so a mutant that skips the
    branch loses the report entirely.
    """
    health = shutdown.CaptureHealth(frames_dropped=7, disk_write_failed=False)
    out = shutdown.collect_metrics(_ctx(capture_health=health))

    assert "7 frame(s) were dropped" in out, (
        f"a dropped-frame count must appear in the shutdown summary; got:\n{out}"
    )


def test_a_writer_failure_outranks_the_dropped_frame_count() -> None:
    """A disk write failure is the more serious report and replaces the
    frame-count line rather than being listed alongside it."""
    health = shutdown.CaptureHealth(frames_dropped=7, disk_write_failed=True)
    out = shutdown.collect_metrics(_ctx(capture_health=health))

    assert "writer reported a write failure" in out
    assert "frame(s) were dropped" not in out


def test_a_clean_capture_adds_no_warning_line() -> None:
    """Guards the two tests above from passing vacuously."""
    health = shutdown.CaptureHealth(frames_dropped=0, disk_write_failed=False)
    out = shutdown.collect_metrics(_ctx(capture_health=health))

    assert "⚠" not in out, f"a clean capture must not warn; got:\n{out}"
