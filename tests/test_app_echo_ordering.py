"""Task 4.2: deterministic sys-before-mic display/submit ordering.

Signal-level AEC (now default-on) cancels mic echo upstream, so there is no
more transcript-level echo filter to feed. The sys-before-mic ordering at
each drain boundary is retained purely for deterministic display order: the
sys column should reflect what was said before the mic response appears.

Because the batch executor is a single-worker (``max_workers=1``) FIFO
``ThreadPoolExecutor`` whose result callback fires synchronously inline on
the worker thread, submission order == completion order. So the ordering fix
at each drain boundary (segment rotation, sys-focus, pause) is a plain
reorder of the ``.submit()`` calls (sys before mic) — these tests assert that
ordering, plus the pause boundary's per-source gating fix (a busy mic slot
must not drop the sys buffer) and the single-worker invariant the whole
scheme depends on.
"""

from __future__ import annotations

from concurrent.futures import Future
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, ScarecrowApp
from scarecrow.audio_tap import AudioProcess
from tests.helpers import _mock_recorder, _mock_sys_capture, _sys_app

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _track_submit_order(app: ScarecrowApp) -> list[str]:
    """Monkeypatch app._batch.submit to record submit order.

    Mirrors the wrap pattern in tests/test_app_vad_events.py (~143-150):
    delegates to the original implementation so real submission still
    happens, but records the source first.
    """
    submit_order: list[str] = []
    original_submit = app._batch.submit

    def track_submit(source, audio, elapsed):
        submit_order.append(source)
        return original_submit(source, audio, elapsed)

    app._batch.submit = track_submit  # type: ignore[method-assign]
    return submit_order


# ---------------------------------------------------------------------------
# 1. Segment rotation — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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

        app._rotate_segment()
        await pilot.pause()

        assert submit_order == ["sys", "mic"], (
            f"Expected sys submitted before mic at rotation; got {submit_order}"
        )


# ---------------------------------------------------------------------------
# 2. Sys-focus — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_focus_submits_sys_before_mic(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """action_sys_focus must submit the sys batch before the mic batch."""
    mock_recorder = _mock_recorder()
    # A1.3: _boundary_drain_unconditional (action_sys_focus) now drains mic
    # via drain_buffer_with_energies() too — real-speech energies keep this
    # ordering test unaffected by the new abs-floor gate.
    mock_recorder.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    # B1.3: _boundary_drain_unconditional (action_sys_focus) now drains sys
    # via drain_buffer_with_energies() — real-speech energies keep this
    # ordering test unaffected by the new near-silence gate.
    mock_sys.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    new_tap = MagicMock(device_index=33, tap_id=10, aggregate_id=20)
    mock_rebuild.return_value = new_tap
    mock_list.return_value = [
        AudioProcess(
            pid=1234,
            bundle_id="us.zoom.xos",
            display_name="Xos",
            is_running_output=True,
            audio_object_id=101,
        )
    ]

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        submit_order = _track_submit_order(app)

        app.action_sys_focus(1234)
        # Submission happens synchronously on-loop before the off-loop
        # teardown worker runs, so submit_order is already final here — but
        # wait for the worker so the test tears down cleanly.
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()

        assert submit_order == ["sys", "mic"], (
            f"Expected sys submitted before mic at sys-focus; got {submit_order}"
        )


# ---------------------------------------------------------------------------
# 3. Pause — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_pause_still_submits_sys_when_mic_slot_busy(
    mock_session, mock_rec, mock_sac
) -> None:
    """Pause-drop regression.

    Pre-fix, both the mic and sys force-flush blocks gated on the SHARED
    ``_batch_futures`` set (``_reap_batch_futures()`` + ``if not
    self._batch_futures:``). An in-flight MIC future therefore made the
    shared-set check see "busy" and the SYS buffer was silently discarded —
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

        # Simulate a genuinely busy mic slot: an in-flight (not-done) future
        # tracked both per-source (_batch._mic_future) and in the coordinator's
        # shared set (_batch._batch_futures) — exactly the state a real
        # in-flight mic batch would leave behind.
        busy_future: Future = Future()
        app._batch._mic_future = busy_future
        app._batch._batch_futures.add(busy_future)

        submit_order = _track_submit_order(app)

        app.action_pause()
        await pilot.pause()

        assert "sys" in submit_order, (
            "SYS batch must still be submitted at pause even when the MIC "
            f"slot is busy; got submit_order={submit_order}"
        )
        mock_sys.drain_buffer_with_energies.assert_called()
        # A NEW sys future must have been created (submission actually
        # succeeded, not just attempted).
        assert (
            app._batch._sys_future is not None
            and app._batch._sys_future is not busy_future
        )
        # Mic's slot was busy, so submit()'s per-source guard must have
        # skipped the (attempted) mic resubmission — the busy future must
        # still be the one tracked as _mic_future.
        assert app._batch._mic_future is busy_future, (
            "Busy mic slot must be left untouched (no resubmission) while "
            "the sys buffer still gets submitted"
        )

        # Clean up the still-pending future so teardown doesn't warn/hang.
        busy_future.set_result("")
        app._batch._reap_source_future("mic")


# ---------------------------------------------------------------------------
# 6. Executor single-worker guard — MOVED to tests/test_batching.py
# (test_ensure_executor_is_single_worker) as a Phase 3 coordinator-internal
# concern. The executor now lives entirely on BatchCoordinator; app.py has
# no remaining surface to assert against beyond app._batch._ensure_executor(),
# which is exactly what the coordinator-level test already covers.
# ---------------------------------------------------------------------------
# 7. Steady-state VAD poll — sys submitted before mic
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_vad_poll_submits_sys_before_mic(
    mock_session, mock_rec, mock_sac
) -> None:
    """_on_vad_poll's steady-state VAD path (both sources have silence-boundary
    audio ready in the same tick) must drain/submit sys before mic — the same
    invariant as the rotate/sys-focus/pause force-flush boundaries above, but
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
        # tick, and clear any futures a timer-triggered call left behind
        # (mirrors tests/test_app_vad_events.py's ~143-150 wrap pattern).
        if app._batch_timer is not None:
            app._batch_timer.pause()
        app._batch._mic_future = None
        app._batch._sys_future = None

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


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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

        # Simulate a genuinely busy mic slot going into rotation.
        busy_future: Future = Future()
        app._batch._mic_future = busy_future
        app._batch._batch_futures.add(busy_future)

        submit_order = _track_submit_order(app)

        assert app._rotation_pending is False
        app._rotate_segment()
        await pilot.pause()

        assert app._rotation_pending is True, (
            "_rotate_segment must set _rotation_pending unconditionally, "
            "even with a busy mic slot"
        )
        assert submit_order == ["sys", "mic"], (
            "_rotate_segment must still attempt sys before mic at the call "
            f"site even when the mic slot is busy; got {submit_order}"
        )
        mock_recorder.drain_buffer_with_energies.assert_called_once()
        assert app._batch._mic_future is busy_future, (
            "Busy mic future must be left untouched by rotation's "
            "per-source reap — the freshly drained mic buffer is dropped, "
            "not queued"
        )
        assert (
            app._batch._sys_future is not None
            and app._batch._sys_future is not busy_future
        ), "Sys slot is free, so rotation must still submit a new sys future"

        # Clean up the still-pending future so teardown doesn't warn/hang.
        busy_future.set_result("")
        app._batch._reap_source_future("mic")
