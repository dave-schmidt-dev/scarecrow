"""Task 4.2: deterministic sys-before-mic display/submit ordering.

Signal-level AEC cancels mic echo upstream, so there is no
more transcript-level echo filter to feed. The sys-before-mic ordering at
each drain boundary is retained purely for deterministic display order: the
sys column should reflect what was said before the mic response appears.

Because the batch executor is a single-worker (``max_workers=1``) FIFO
``ThreadPoolExecutor`` whose result callback fires synchronously inline on
the worker thread, submission order == completion order. So the ordering fix
at each drain boundary (segment rotation and pause) is a plain
reorder of the ``.submit()`` calls (sys before mic) — these tests assert that
ordering, plus the pause boundary's per-source gating fix (a busy mic slot
must not drop the sys buffer) and the single-worker invariant the whole
scheme depends on.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow import capture_rotation
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.batch_jobs import BatchCoordinatorBindings
from scarecrow.batching import BatchCoordinator
from tests.helpers import _mock_recorder, _mock_sys_capture, _sys_app

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _track_submit_order(app: ScarecrowApp) -> list[str]:
    """Inject a supported observer that records public submission order."""
    submit_order: list[str] = []
    app._batch = BatchCoordinator(
        BatchCoordinatorBindings(
            transcriber=app._transcriber,
            on_transcript=app._record_transcript,
            on_warning=app._warn_transcript,
            on_error=app._show_error,
            post_to_ui=app._post_to_ui,
            cfg=app._cfg,
            mic_muted=lambda: app._mic_muted,
            sys_muted=lambda: app._sys_muted,
            rotation_guard=lambda: app._capture_busy,
            on_status=app._set_status,
            on_submit=lambda source, _audio, _elapsed: submit_order.append(source),
        )
    )
    return submit_order


def _hold_mic_submission(app: ScarecrowApp) -> threading.Event:
    """Create a real in-flight mic job through the public submit operation."""
    release = threading.Event()
    assert app._transcriber is not None
    app._transcriber.transcribe_batch.side_effect = lambda *_args, **_kwargs: (
        release.wait(2.0) or ""
    )
    audio = np.ones(4000, dtype=np.float32)
    assert app._batch.submit("mic", audio, 0) is True
    assert app._batch.snapshot.mic_busy is True
    return release


# ---------------------------------------------------------------------------
# 1. Segment rotation — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_rotate_segment_submits_sys_before_mic(
    mock_session, mock_rec, mock_sac
) -> None:
    """_rotate_segment must submit the sys batch before the mic batch."""
    mock_recorder = _mock_recorder()
    # A1.3: _rotate_segment's boundary_drain now drains mic via
    # drain_buffer_with_energies() too (real-speech energies here so the
    # new abs-floor gate is a no-op and this test's ordering assertion is
    # unaffected by it) — mirrors the sys change just below.
    mock_recorder.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    # B1.3: _rotate_segment's boundary_drain now drains sys via
    # drain_buffer_with_energies() (real-speech energies here so the near-
    # silence gate is a no-op and this test's ordering assertion is
    # unaffected by it).
    mock_sys.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_sac.return_value = mock_sys

    mock_session_obj = MagicMock()
    mock_session.return_value = mock_session_obj

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        submit_order = _track_submit_order(app)

        capture_rotation.rotate_segment(app)
        await pilot.pause()

        assert submit_order == ["sys", "mic"], (
            f"Expected sys submitted before mic at rotation; got {submit_order}"
        )


# ---------------------------------------------------------------------------
# 2. Pause — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_pause_submits_sys_before_mic(mock_session, mock_rec, mock_sac) -> None:
    """action_pause's force-flush must submit the sys batch before the mic
    batch. drain_to_silence returns None for both sources so the only
    submissions come from the force-flush (drain_buffer) path, isolating the
    ordering under test from the mid-pause silence-boundary drains."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None
    # A1.3: pause_drain's Stage 2 force-flush now drains mic via
    # drain_buffer_with_energies() too — real-speech energies keep this
    # ordering test unaffected by the new abs-floor gate.
    mock_recorder.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    # B1.3: pause_drain's Stage 2 force-flush now drains sys via
    # drain_buffer_with_energies() — real-speech energies keep this ordering
    # test unaffected by the new near-silence gate.
    mock_sys.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        submit_order = _track_submit_order(app)

        app.action_pause()
        await pilot.pause()

        assert app.state is AppState.PAUSED
        assert submit_order == ["sys", "mic"], (
            f"Expected sys submitted before mic at pause; got {submit_order}"
        )


# ---------------------------------------------------------------------------
# 4. Pause-drop regression: a busy MIC slot must not drop the SYS buffer
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_pause_still_submits_sys_when_mic_slot_busy(
    mock_session, mock_rec, mock_sac
) -> None:
    """Pause-drop regression.

    Pre-fix, both the mic and sys force-flush blocks gated on shared
    coordinator state. An in-flight MIC job therefore made the shared-set
    check see "busy" and the SYS buffer was silently discarded —
    even though only the mic slot was actually busy. The fix gates each
    source on its OWN per-source busy check (``_submit_batch_transcription``
    -> ``_reap_source_future(source)``), so a busy mic slot must no longer
    prevent the sys buffer from being submitted.
    """
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None
    # Mic force-flush return value is irrelevant to this assertion (the mic
    # slot is busy so _submit_batch_transcription will skip it either way),
    # but give it something to drain to mirror a realistic busy state. A1.3:
    # pause_drain Stage 2 now drains mic via drain_buffer_with_energies().
    mock_recorder.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    sys_leftover = np.zeros(4000, dtype=np.float32)
    # B1.3: pause_drain's Stage 2 force-flush now drains sys via
    # drain_buffer_with_energies() — real-speech energies keep this test's
    # busy-mic-slot assertion unaffected by the new near-silence gate.
    mock_sys.drain_buffer_with_energies.return_value = (sys_leftover, [1.0] * 10)
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        submit_order = _track_submit_order(app)
        # Simulate a genuinely busy mic slot through a real public submission.
        release = _hold_mic_submission(app)
        submit_order.clear()

        app.action_pause()
        await pilot.pause()

        assert "sys" in submit_order, (
            "SYS batch must still be submitted at pause even when the MIC "
            f"slot is busy; got submit_order={submit_order}"
        )
        mock_sys.drain_buffer_with_energies.assert_called()
        # A NEW sys future must have been created (submission actually
        # succeeded, not just attempted).
        assert app._batch.snapshot.sys_busy is True
        # Mic's slot was busy, so submit()'s per-source guard must have
        # skipped the (attempted) mic resubmission.
        assert app._batch.snapshot.mic_busy is True, (
            "Busy mic slot must be left untouched (no resubmission) while "
            "the sys buffer still gets submitted"
        )

        # Clean up the still-pending future so teardown doesn't warn/hang.
        release.set()
        app._batch.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 6. Executor single-worker guard — MOVED to tests/test_batching.py
# (test_ensure_executor_is_single_worker) as a Phase 3 coordinator-internal
# concern. The executor now lives entirely on BatchCoordinator; the
# coordinator-level test covers executor construction directly.
# ---------------------------------------------------------------------------
# 7. Steady-state VAD poll — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_vad_poll_submits_sys_before_mic(
    mock_session, mock_rec, mock_sac
) -> None:
    """_on_vad_poll's steady-state VAD path (both sources have silence-boundary
    audio ready in the same tick) must drain/submit sys before mic — the same
    invariant as the rotate/pause force-flush boundaries above, but
    exercised through the ordinary polling path rather than a drain boundary.
    """
    mock_recorder = _mock_recorder()
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Pause the real VAD poll timer so it doesn't race with our manual
        # tick.
        if app._batch_timer is not None:
            app._batch_timer.pause()

        # Both sources have silence-boundary audio ready this tick.
        mock_recorder.drain_to_silence.return_value = (
            np.zeros(16000, dtype=np.float32),
            [0.05] * 10,
        )
        mock_sys.drain_to_silence.return_value = (
            np.zeros(16000, dtype=np.float32),
            [0.05] * 10,
        )

        submit_order = _track_submit_order(app)

        app._on_vad_poll()
        await pilot.pause()

        assert submit_order == ["sys", "mic"], (
            f"Expected sys submitted before mic at steady-state VAD poll; "
            f"got {submit_order}"
        )


# ---------------------------------------------------------------------------
# 8. F8 / "/flush" — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_handle_flush_submits_sys_before_mic(
    mock_session, mock_rec, mock_sac
) -> None:
    """_handle_flush (F8 / "/flush") must submit the sys batch before mic —
    same sys-before-mic invariant as the other drain boundaries, applied to
    the manual force-flush path."""
    mock_recorder = _mock_recorder()
    # A1.3: _handle_flush's boundary_drain(check_busy=True) now drains mic
    # via drain_buffer_with_energies() too — real-speech energies keep this
    # ordering test unaffected by the new abs-floor gate.
    mock_recorder.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    # B1.3: _handle_flush's boundary_drain(check_busy=True) now drains sys
    # via drain_buffer_with_energies() — real-speech energies keep this
    # ordering test unaffected by the new near-silence gate.
    mock_sys.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        submit_order = _track_submit_order(app)

        app._handle_flush()
        await pilot.pause()

        assert submit_order == ["sys", "mic"], (
            f"Expected sys submitted before mic at flush; got {submit_order}"
        )


# ---------------------------------------------------------------------------
# 11. _reap_source_future during rotation — busy mic slot pin
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_rotate_segment_reap_busy_mic_slot_during_rotation(
    mock_session, mock_rec, mock_sac
) -> None:
    """_reap_source_future-during-rotation pin.

    _rotate_segment sets _rotation_pending=True BEFORE reaping per-source
    futures, then reaps unconditionally (~779-782) — _reap_source_future's
    busy/free verdict never consults _rotation_pending. So a genuinely busy
    mic future is left untouched by rotation exactly as it would be at any
    other boundary: _rotate_segment still calls _submit_batch_transcription
    for mic (the call-site order — sys then mic — is unconditional), but the
    per-source reap inside that call fails, so the freshly drained mic
    buffer is attempted-and-dropped rather than queued. Sys, whose slot is
    free, still submits normally (same shape as
    test_pause_still_submits_sys_when_mic_slot_busy above, applied to the
    rotation boundary instead of pause).
    """
    mock_recorder = _mock_recorder()
    # A1.3: _rotate_segment's boundary_drain now drains mic via
    # drain_buffer_with_energies() too — real-speech energies keep this
    # test's busy-mic-slot assertion unaffected by the new abs-floor gate.
    mock_recorder.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    # B1.3: _rotate_segment's boundary_drain now drains sys via
    # drain_buffer_with_energies() — real-speech energies keep this test's
    # busy-mic-slot assertion unaffected by the new near-silence gate.
    mock_sys.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        submit_order = _track_submit_order(app)
        # Simulate a genuinely busy mic slot through a real public submission.
        release = _hold_mic_submission(app)
        submit_order.clear()

        assert app._capture_busy is False
        capture_rotation.rotate_segment(app)
        await pilot.pause()

        assert app._capture_busy is True, (
            "_rotate_segment must set _rotation_pending unconditionally, "
            "even with a busy mic slot"
        )
        assert submit_order == ["sys"], (
            "_rotate_segment must preserve sys-before-mic ordering and skip "
            f"the busy mic slot; got {submit_order}"
        )
        mock_recorder.drain_buffer_with_energies.assert_called_once()
        assert app._batch.snapshot.mic_busy is True, (
            "Busy mic future must be left untouched by rotation's "
            "per-source reap — the freshly drained mic buffer is dropped, "
            "not queued"
        )
        assert app._batch.snapshot.sys_busy is True, (
            "Sys slot is free, so rotation must still submit a new sys future"
        )

        # Clean up the still-pending future so teardown doesn't warn/hang.
        release.set()
        app._batch.shutdown(wait=True)
