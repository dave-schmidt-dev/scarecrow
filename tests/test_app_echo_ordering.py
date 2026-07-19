"""Task 4.2: echo-bleed ordering stopgap (verify-then-reorder).

The echo filter suppresses mic-column transcript lines that are acoustic
echoes of system audio bleeding into the mic. For it to catch mic bleed, the
SYS batch must be transcribed (recorded into the echo filter via
``record_sys``/``on_sys_batch_result``) BEFORE the MIC batch is echo-checked
(``is_echo``/``on_batch_result``).

Because the batch executor is a single-worker (``max_workers=1``) FIFO
``ThreadPoolExecutor`` whose result callback fires synchronously inline on
the worker thread, submission order == completion order. So the fix at each
drain boundary (segment rotation, sys-focus, pause) is a plain reorder of the
``.submit()`` calls (sys before mic) — these tests assert that ordering, plus
the pause boundary's per-source gating fix (a busy mic slot must not drop the
sys buffer) and the single-worker invariant the whole scheme depends on.
"""

from __future__ import annotations

import threading
import time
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
    """Monkeypatch app._submit_batch_transcription to record submit order.

    Mirrors the wrap pattern in tests/test_app_vad_events.py (~143-150):
    delegates to the original implementation so real submission still
    happens, but records the (positional-default-or-keyword) source first.
    """
    submit_order: list[str] = []
    original_submit = app._submit_batch_transcription

    def track_submit(audio, batch_elapsed, *, source="mic"):
        submit_order.append(source)
        return original_submit(audio, batch_elapsed, source=source)

    app._submit_batch_transcription = track_submit  # type: ignore[method-assign]
    return submit_order


async def _wait_futures_done(pilot, *futures, timeout: float = 5.0) -> None:
    """Poll (yielding to the event loop) until all given futures are done.

    A plain blocking ``future.result()`` would deadlock here: the worker
    thread's result callback calls back into the app via
    ``call_from_thread``, which blocks until the app's asyncio event loop
    (this test's own thread) processes it. Polling via ``pilot.pause()``
    keeps that loop responsive instead of blocking it.
    """
    deadline = time.monotonic() + timeout
    while not all(f is None or f.done() for f in futures):
        if time.monotonic() > deadline:
            raise AssertionError("Batch futures did not complete in time")
        await pilot.pause(delay=0.05)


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
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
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
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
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
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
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
    # but give it something to drain to mirror a realistic busy state.
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    sys_leftover = np.zeros(4000, dtype=np.float32)
    mock_sys.drain_buffer.return_value = sys_leftover
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Simulate a genuinely busy mic slot: an in-flight (not-done) future
        # tracked both per-source (_mic_future) and in the legacy shared set
        # (_batch_futures) — exactly the state a real in-flight mic batch
        # would leave behind.
        busy_future: Future = Future()
        app._mic_future = busy_future
        app._batch_futures.add(busy_future)

        submit_order = _track_submit_order(app)

        app.action_pause()
        await pilot.pause()

        assert "sys" in submit_order, (
            "SYS batch must still be submitted at pause even when the MIC "
            f"slot is busy; got submit_order={submit_order}"
        )
        mock_sys.drain_buffer.assert_called()
        # A NEW sys future must have been created (submission actually
        # succeeded, not just attempted).
        assert app._sys_future is not None and app._sys_future is not busy_future
        # Mic's slot was busy, so _submit_batch_transcription's per-source
        # guard must have skipped the (attempted) mic resubmission — the
        # busy future must still be the one tracked as _mic_future.
        assert app._mic_future is busy_future, (
            "Busy mic slot must be left untouched (no resubmission) while "
            "the sys buffer still gets submitted"
        )

        # Clean up the still-pending future so teardown doesn't warn/hang.
        busy_future.set_result("")
        app._reap_source_future("mic")


# ---------------------------------------------------------------------------
# 5. Direct invariant: sys text is in the echo filter before mic is checked
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_pause_sys_text_available_before_mic_echo_check(
    mock_session, mock_rec, mock_sac
) -> None:
    """Direct invariant (not just call order): at the pause force-flush
    boundary, sys text must already be recorded into the echo filter
    (``EchoFilter._recent_sys`` populated via ``_on_sys_batch_result`` ->
    ``record_sys``) BEFORE the mic batch's echo check
    (``_on_batch_result`` -> ``is_echo``) runs.

    Exercises the REAL single-worker executor and the real
    ``_on_sys_batch_result``/``_on_batch_result`` callback wiring by giving
    the mocked ``Transcriber.transcribe_batch`` a side_effect that mirrors
    the real implementation's synchronous-inline callback dispatch. This
    survives a future change to the executor that a submit-order-only test
    would not catch.
    """
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        observations: list[tuple[str, bool]] = []
        lock = threading.Lock()

        def fake_transcribe(audio, batch_elapsed, *, source="mic"):
            # Mirrors Transcriber.transcribe_batch's real behavior: fire the
            # bound result callback synchronously, inline, before returning.
            with lock:
                if source == "sys":
                    app._on_sys_batch_result("sys marker text", batch_elapsed)
                    return "sys marker text"
                sys_seen_before_check = bool(app._echo_filter._recent_sys)
                observations.append(("mic", sys_seen_before_check))
                app._on_batch_result("mic marker text", batch_elapsed)
                return "mic marker text"

        app._transcriber.transcribe_batch.side_effect = fake_transcribe

        app.action_pause()
        await pilot.pause()

        await _wait_futures_done(pilot, app._sys_future, app._mic_future)

        assert observations, "Expected the mic transcribe call to run"
        assert observations[-1] == ("mic", True), (
            "Sys text must already be in the echo filter (_recent_sys) "
            f"before the mic batch's on_batch_result/is_echo check runs; "
            f"got {observations}"
        )


# ---------------------------------------------------------------------------
# 6. Executor single-worker guard
# ---------------------------------------------------------------------------


async def test_batch_executor_is_single_worker() -> None:
    """The batch executor must stay max_workers=1.

    Echo-ordering correctness at the rotation/sys-focus/pause drain
    boundaries depends on this: with one FIFO worker, submission order ==
    completion order, so a plain reorder of the .submit() calls is
    sufficient. If this is ever raised above 1, that guarantee breaks.
    """
    async with _sys_app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        executor = app._ensure_batch_executor()
        assert executor._max_workers == 1, (
            "Batch executor must remain single-worker — echo-ordering at "
            "the drain boundaries relies on submission order == completion "
            "order, which only holds for a single FIFO worker"
        )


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
        app._mic_future = None
        app._sys_future = None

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
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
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
# 9. _flush_final_batch pinned AS-IS — mic before sys, echo filter bypassed
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_flush_final_batch_pins_mic_before_sys_and_bypasses_echo_filter(
    mock_session, mock_rec, mock_sac
) -> None:
    """_flush_final_batch (the quit-time synchronous final flush) is pinned
    AS-IS and is the one deliberate exception to the sys-before-mic rule
    exercised everywhere else in this file: mic flushes BEFORE sys, and both
    calls pass emit_callback=False so record_sys/is_echo never run — the
    echo filter is bypassed entirely at this boundary. See the comment at
    the top of _flush_final_batch in scarecrow/app.py for why this is
    deliberate. (The emit_callback=False pin itself is already covered by
    test_app_shutdown.py:203-235 — this test narrows to order + echo-bypass.)
    """
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        call_order: list[str] = []

        def fake_transcribe(
            audio,
            batch_elapsed,
            *,
            source="mic",
            emit_callback=True,
            max_retries=None,
        ):
            assert emit_callback is False, (
                "_flush_final_batch must always pass emit_callback=False"
            )
            call_order.append(source)
            return f"{source} marker text"

        app._transcriber.transcribe_batch.side_effect = fake_transcribe

        with (
            patch.object(app._echo_filter, "record_sys") as mock_record_sys,
            patch.object(app._echo_filter, "is_echo") as mock_is_echo,
        ):
            app._flush_final_batch()
            await pilot.pause()

        assert call_order == ["mic", "sys"], (
            f"_flush_final_batch must flush mic before sys (pinned AS-IS, "
            f"the opposite of every other boundary in this file); got "
            f"{call_order}"
        )
        mock_record_sys.assert_not_called()
        mock_is_echo.assert_not_called()


# ---------------------------------------------------------------------------
# 10. Phase-lock — force_mic_drain set by sys and consumed by mic same tick
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_vad_poll_phase_locks_mic_drain_within_same_tick(
    mock_session, mock_rec, mock_sac
) -> None:
    """_on_vad_poll must set AND consume _force_mic_drain_pending within the
    SAME tick: a speech-gated sys batch sets the flag (_sys_vad_transcribe,
    ~1659-1668), and the mic drain later in that same poll consumes it
    (_vad_transcribe, ~1566-1572), passing max_buffer_seconds=0.0 and
    clearing the flag. Elsewhere the set and consume are only exercised in
    isolation — test_app_sys_vad.py sets the flag directly via
    _sys_vad_transcribe and checks it becomes True; test_app_vad_events.py
    pre-sets the flag directly and checks _vad_transcribe's consume. This
    test pins the same-tick causal chain through the real poll instead.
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

        if app._batch_timer is not None:
            app._batch_timer.pause()
        app._mic_future = None
        app._sys_future = None
        app._force_mic_drain_pending = False

        # Sys batch passes the speech gate (SYS_VAD_MIN_SPEECH_RATIO=0.05);
        # mic has nothing ready to drain — isolates the assertion to the
        # max_buffer_seconds kwarg _vad_transcribe passes, not to whether a
        # buffer happens to come back.
        mock_sys.drain_to_silence.return_value = (
            np.zeros(16000, dtype=np.float32),
            [0.05] * 10,
        )
        mock_recorder.drain_to_silence.return_value = None
        mock_recorder.drain_to_silence.reset_mock()

        app._on_vad_poll()
        await pilot.pause()

        assert mock_recorder.drain_to_silence.called, (
            "_vad_transcribe must still run (and call drain_to_silence) "
            "within the same tick as the sys batch that set the flag"
        )
        call = mock_recorder.drain_to_silence.call_args
        assert call.kwargs.get("max_buffer_seconds") == 0.0, (
            "mic drain must be phase-locked to max_buffer_seconds=0.0 in "
            "the same tick a speech-gated sys batch set "
            "_force_mic_drain_pending; got "
            f"{call.kwargs.get('max_buffer_seconds')!r}"
        )
        assert app._force_mic_drain_pending is False, (
            "_force_mic_drain_pending must be consumed (cleared) by the "
            "end of the same tick"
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
    mock_recorder.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_rec.return_value = mock_recorder

    mock_sys = _mock_sys_capture()
    mock_sys.drain_buffer.return_value = np.zeros(4000, dtype=np.float32)
    mock_sac.return_value = mock_sys

    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Simulate a genuinely busy mic slot going into rotation.
        busy_future: Future = Future()
        app._mic_future = busy_future
        app._batch_futures.add(busy_future)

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
        mock_recorder.drain_buffer.assert_called_once()
        assert app._mic_future is busy_future, (
            "Busy mic future must be left untouched by rotation's "
            "per-source reap — the freshly drained mic buffer is dropped, "
            "not queued"
        )
        assert app._sys_future is not None and app._sys_future is not busy_future, (
            "Sys slot is free, so rotation must still submit a new sys future"
        )

        # Clean up the still-pending future so teardown doesn't warn/hang.
        busy_future.set_result("")
        app._reap_source_future("mic")
