"""
_stt_mic_source routing chokepoint (aec-alive/dead/never-warmed-up/none),
_discard_raw_if_aec_alive's bounded buffer and flush-on-handoff, the _pending_raw_flush
handoff-flag semantics, and _shutdown_context's stt_mic_source resolution.
"""

from __future__ import annotations

import numpy as np

from scarecrow import (
    capture,
    shutdown,
)
from scarecrow.app import ScarecrowApp
from tests._app_aec_routing_support import _mock_aec
from tests.helpers import (
    _app,
    _mock_recorder,
)

# _install_sync_teardown moved to tests/helpers.py (shared with
# test_app_sys_audio.py, which also exercises off-loop-dispatched recovery
# paths since the 2026-08-01 TUI-freeze fix).


# ---------------------------------------------------------------------------
# _stt_mic_source — the routing chokepoint (CR-3)
# ---------------------------------------------------------------------------


async def test_stt_mic_source_returns_aec_when_alive() -> None:
    """The primary path: a live AEC capture becomes the STT mic source."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        assert capture._stt_mic_source(app) is aec


async def test_stt_mic_source_falls_back_to_raw_when_aec_dead() -> None:
    """INV-4/INV-6: a dead/rebuilding AEC capture must fall back to raw."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        assert capture._stt_mic_source(app) is recorder


async def test_stt_mic_source_raw_when_aec_alive_but_never_warmed_up() -> None:
    """Regression (2026-07-24, session 17-19-32): a capture that was reopened
    but "never stayed alive" reads is_alive True (restart_stream stamps
    _last_callback_time = now, so staleness < 2s) while has_received_callback
    is still False. Routing on is_alive alone sent STT to that dead capture
    (no audio) and — via _discard_raw_if_aec_alive — wiped the raw fallback
    every tick, silencing the mic for the rest of the session. STT routing
    must use the SAME is_alive AND has_received_callback predicate the
    recovery watchdog (_recover_aec_if_dead) uses, and fall back to raw."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        assert capture._stt_mic_source(app) is recorder


async def test_stt_mic_source_falls_back_to_raw_when_aec_capture_is_none() -> None:
    """A missing AEC capture falls back to the raw recorder."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=None)
        assert capture._stt_mic_source(app) is recorder


# ---------------------------------------------------------------------------
# _discard_raw_if_aec_alive — PM-3 bounded raw buffer while AEC is live
# ---------------------------------------------------------------------------


async def test_discard_raw_calls_drain_buffer_once_when_aec_alive() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = False

        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 1


async def test_discard_raw_noop_when_aec_dead() -> None:
    """Dead/rebuilding AEC: the raw recorder IS the fallback, keep its buffer."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = False

        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 0


async def test_discard_raw_noop_when_aec_alive_but_never_warmed_up() -> None:
    """Regression (2026-07-24, session 17-19-32): the raw buffer is the ONLY
    fallback while a reopened capture is is_alive True but has_received_callback
    False (restart_stream stamps _last_callback_time = now, masking staleness).
    Wiping the raw buffer every tick in that window — as the old is_alive-only
    guard did — leaves STT nothing to read once _stt_mic_source also (wrongly)
    routes to the not-yet-warm capture: total mic silence for the session.
    The discard guard must use the same is_alive AND has_received_callback
    predicate as _recover_aec_if_dead / _stt_mic_source and stay a no-op."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = False

        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 0


async def test_discard_raw_noop_when_mic_muted() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = True

        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 0


# ---------------------------------------------------------------------------
# _discard_raw_if_aec_alive — flush-on-handoff (2026-08-01 bugfix)
#
# Regression (owner manual test, 2026-08-01, ~/recordings/2026-08-01_17-23-35):
# during a cold-start AEC warm-up window, STT falls back to the raw recorder
# (see _stt_mic_source), which accumulates real speech in its own STT
# buffer. The instant AEC becomes alive, _discard_raw_if_aec_alive used to
# call rec.drain_buffer() and throw the return value away every tick,
# including the FIRST tick after the handoff — silently discarding whatever
# raw-mic audio had accumulated during the fallback window (AEC never
# captured it). The owner lost ~20s of speech this way. Fix: _stt_mic_source
# sets a one-shot _pending_raw_flush flag on the raw->aec transition;
# _discard_raw_if_aec_alive consumes it exactly once, submitting the drained
# buffer through the normal mic path instead of discarding it. Every
# subsequent tick (flag already consumed) goes back to a plain discard.
# ---------------------------------------------------------------------------


async def test_discard_raw_flushes_pending_buffer_on_handoff() -> None:
    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        audio = np.full(160, 0.5, dtype=np.float32)
        recorder = _mock_recorder()
        recorder.drain_buffer.return_value = audio
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = False
        app._pending_raw_flush = True

        submit_calls: list[tuple] = []
        original_submit = app._batch.submit

        def track_submit(source, submitted_audio, elapsed):
            submit_calls.append((source, submitted_audio, elapsed))
            return original_submit(source, submitted_audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 1
        assert len(submit_calls) == 1
        source, submitted_audio, _elapsed = submit_calls[0]
        assert source == "mic"
        assert np.array_equal(submitted_audio, audio)
        assert app._pending_raw_flush is False


async def test_discard_raw_flush_clears_flag_when_buffer_empty() -> None:
    """Nothing accumulated during the fallback window: no submit, but the
    one-shot flag must still be consumed so later ticks resume discarding."""
    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        recorder.drain_buffer.return_value = None
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = False
        app._pending_raw_flush = True

        submit_calls: list[tuple] = []
        app._batch.submit = lambda *a: submit_calls.append(a)  # type: ignore[method-assign]

        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 1
        assert submit_calls == []
        assert app._pending_raw_flush is False


async def test_discard_raw_steady_state_discards_after_flush_consumed() -> None:
    """Two consecutive ticks: first consumes the handoff flush, second (flag
    already False) goes back to a plain discard -- proves the flush is truly
    one-shot, not sticky."""
    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        recorder.drain_buffer.return_value = np.full(160, 0.5, dtype=np.float32)
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._mic_muted = False
        app._pending_raw_flush = True

        submit_calls: list[tuple] = []
        original_submit = app._batch.submit

        def track_submit(source, submitted_audio, elapsed):
            submit_calls.append((source, submitted_audio, elapsed))
            return original_submit(source, submitted_audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        capture._discard_raw_if_aec_alive(app)
        capture._discard_raw_if_aec_alive(app)

        assert recorder.drain_buffer.call_count == 2
        assert len(submit_calls) == 1, "second tick must not submit again"


# ---------------------------------------------------------------------------
# _stt_mic_source — _pending_raw_flush handoff-flag semantics
# ---------------------------------------------------------------------------


async def test_stt_mic_source_sets_pending_flush_on_raw_to_aec_transition() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._stt_source_kind = "raw"
        app._pending_raw_flush = False

        assert capture._stt_mic_source(app) is aec
        assert app._pending_raw_flush is True


async def test_stt_mic_source_no_pending_flush_on_initial_resolution() -> None:
    """Fresh session (_stt_source_kind starts None): resolving straight to
    aec is not a raw->aec handoff -- there was no fallback window to flush."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._stt_source_kind = None
        app._pending_raw_flush = False

        assert capture._stt_mic_source(app) is aec
        assert app._pending_raw_flush is False


async def test_stt_mic_source_no_pending_flush_when_staying_on_raw() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        app._stt_source_kind = "raw"
        app._pending_raw_flush = False

        assert capture._stt_mic_source(app) is recorder
        assert app._pending_raw_flush is False


# ---------------------------------------------------------------------------
# _shutdown_context — stt_mic_source resolution (CR-4)
# ---------------------------------------------------------------------------


async def test_shutdown_context_stt_mic_source_is_aec_when_live() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        ctx = shutdown._shutdown_context(app, include_ui=False)

        assert ctx.stt_mic_source is aec


async def test_shutdown_context_stt_mic_source_is_raw_when_aec_dead() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._runtime_capture.update_resources(mic=recorder)
        app._runtime_capture.update_resources(aec=aec)
        ctx = shutdown._shutdown_context(app, include_ui=False)

        assert ctx.stt_mic_source is recorder
