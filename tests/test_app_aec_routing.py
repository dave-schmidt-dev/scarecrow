"""Signal-level AEC (Stage C, Step 3.3) routing-chokepoint tests.

Covers the app.py wiring added on top of the already-tested
``EchoCancelledCapture`` (``scarecrow/aec_capture.py``, tests in
``tests/test_aec_capture.py``): the ``_stt_mic_source`` selection primitive
every mic drain routes through, the per-tick raw-buffer discard guard
(PM-3), ``_shutdown_context``'s resolved-source field, and final AEC
teardown (CR-4). See the integration contract at
``~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-stepC-integration-contract.md``.

AEC is unconditional; these tests drive ``_aec_capture`` directly. The shared
``_neutralize_aec`` autouse fixture in ``conftest.py`` stubs the
hardware-touching capture class for the rest of the suite; these tests
override it per-test as noted above.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import sounddevice as sd

from scarecrow import (
    audio_plane,
    capture,
    capture_aec,
    capture_rotation,
    devices,
    shutdown,
)
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.recorder import AudioRecorder
from scarecrow.sys_audio import SystemAudioCapture
from tests.helpers import (
    _app,
    _install_sync_teardown,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
)


def _mock_aec(
    *, is_alive: bool = True, has_received_callback: bool = True
) -> MagicMock:
    """Return a MagicMock standing in for EchoCancelledCapture's mic-slot surface.

    ``has_received_callback`` defaults True — the common case tests want is
    "genuinely dead", not "still in its cold-start warm-up window"; tests for
    the masked-liveness grace path override it explicitly.
    """
    mock = MagicMock()
    mock.is_alive = is_alive
    mock.has_received_callback = has_received_callback
    mock.buffer_seconds = 0.0
    mock.drain_buffer.return_value = None
    mock.drain_to_silence.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.stop.return_value = None
    mock.restart_stream.return_value = None
    return mock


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


# ---------------------------------------------------------------------------
# _cleanup_clear_recorder — final AEC teardown (CR-4)
# ---------------------------------------------------------------------------


async def test_cleanup_clear_recorder_stops_and_clears_aec() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(aec=aec)
        app._runtime_capture.update_resources(mic=_mock_recorder())
        app._runtime_capture.update_resources(system=_mock_sys_capture())

        shutdown.cleanup_clear_recorder(app)

        aec.stop.assert_called_once()
        assert app._runtime_capture.resource_view.aec is None
        assert app._runtime_capture.resource_view.mic is None
        assert app._runtime_capture.resource_view.system is None


async def test_cleanup_clear_recorder_tolerates_missing_aec() -> None:
    """A missing AEC capture must not make cleanup raise."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(aec=None)
        app._runtime_capture.update_resources(mic=_mock_recorder())

        shutdown.cleanup_clear_recorder(app)  # must not raise

        assert app._runtime_capture.resource_view.aec is None
        assert app._runtime_capture.resource_view.mic is None


async def test_cleanup_clear_recorder_swallows_stop_exception() -> None:
    """A raising aec.stop() must not prevent _aec_capture from being cleared."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        aec = _mock_aec(is_alive=True)
        aec.stop.side_effect = RuntimeError("aggregate teardown failed")
        app._runtime_capture.update_resources(aec=aec)
        app._runtime_capture.update_resources(mic=_mock_recorder())

        shutdown.cleanup_clear_recorder(app)  # must not raise

        assert app._runtime_capture.resource_view.aec is None


# ---------------------------------------------------------------------------
# _build_fresh_aec — rebuild/fallback identity (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_no_old_builds_and_starts(mock_aec_cls) -> None:
    """With no old capture, build and start a fresh AEC capture."""
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(None, cfg, False)

    mock_aec_cls.assert_called_once_with(cfg=cfg, far_sink_holder=None)
    fresh.start.assert_called_once()
    fresh.pause.assert_not_called()
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_with_old_and_muted_stops_builds_pauses(
    mock_aec_cls,
) -> None:
    """With an old capture present and mic muted, stop, rebuild, and pause it;
    mute state must carry across
    a rebuild rather than resetting to unmuted."""
    old = _mock_aec(is_alive=True)
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(old, cfg, True)

    old.stop.assert_called_once()
    mock_aec_cls.assert_called_once_with(cfg=cfg, far_sink_holder=None)
    fresh.start.assert_called_once()
    fresh.pause.assert_called_once()
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_supplied_handle_passed_to_aec(mock_aec_cls) -> None:
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()
    sentinel_handle = object()

    result = capture_aec.build_fresh_aec(
        None, cfg, False, mic_tap_handle=sentinel_handle
    )

    mock_aec_cls.assert_called_once_with(
        mic_tap_handle=sentinel_handle, cfg=cfg, far_sink_holder=None
    )
    fresh.start.assert_called_once()
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_transfers_old_handle(mock_aec_cls) -> None:
    old = _mock_aec(is_alive=False)
    fresh = _mock_aec(is_alive=True)
    handle = object()
    old.detach_mic_tap_handle.return_value = handle
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(old, cfg, False, reuse_old_handle=True)

    old.detach_mic_tap_handle.assert_called_once()
    old.stop.assert_not_called()
    mock_aec_cls.assert_called_once_with(
        mic_tap_handle=handle, cfg=cfg, far_sink_holder=None
    )
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_failed_start_stays_degraded(mock_aec_cls) -> None:
    old = _mock_aec(is_alive=False)
    old.detach_mic_tap_handle.return_value = object()
    fresh = _mock_aec(is_alive=False)
    mock_aec_cls.return_value = fresh

    result = capture_aec.build_fresh_aec(old, MagicMock(), False, reuse_old_handle=True)

    fresh.start.assert_called_once()
    fresh.stop.assert_called_once()
    assert result is None


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_failed_handoff_cleans_old_capture(
    mock_aec_cls,
) -> None:
    old = _mock_aec(is_alive=False)
    old.detach_mic_tap_handle.side_effect = RuntimeError("stream close failed")

    with pytest.raises(RuntimeError, match="stream close failed"):
        capture_aec.build_fresh_aec(old, MagicMock(), False, reuse_old_handle=True)

    old.stop.assert_called_once()
    mock_aec_cls.assert_not_called()


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_without_old_handle_stays_degraded(
    mock_aec_cls,
) -> None:
    old = _mock_aec(is_alive=False)
    old.detach_mic_tap_handle.return_value = None

    result = capture_aec.build_fresh_aec(old, MagicMock(), False, reuse_old_handle=True)

    old.detach_mic_tap_handle.assert_called_once()
    mock_aec_cls.assert_not_called()
    assert result is None


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_default_handle_is_none_constructs_without_kwarg(
    mock_aec_cls,
) -> None:
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(None, cfg, False)

    mock_aec_cls.assert_called_once_with(cfg=cfg, far_sink_holder=None)
    fresh.start.assert_called_once()
    fresh.pause.assert_not_called()
    assert result is fresh


# ---------------------------------------------------------------------------
# INV-4 fallback — _start_recording's AEC construction (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_aec_dead_falls_back_to_raw(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """INV-4: EchoCancelledCapture.start() never raises — on failure is_alive
    stays False. Recording must proceed anyway (AEC never blocks recording),
    ``_aec_capture`` holds the dead instance, and ``_stt_mic_source`` must
    fall back to the raw recorder for the whole session."""
    mock_session_cls.return_value = MagicMock()
    raw = _mock_recorder()
    mock_recorder_cls.return_value = raw
    dead_aec = _mock_aec(is_alive=False)
    mock_aec_cls.return_value = dead_aec

    # on_mount() auto-calls _start_recording() (guarded by _preflight_check,
    # which _app(with_transcriber=True) overrides to True) BEFORE the pilot
    app = _app(with_transcriber=True)
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        assert app.state is AppState.RECORDING
        assert app._runtime_capture.resource_view.aec is dead_aec
        assert capture._stt_mic_source(app) is raw


@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_aec_alive_becomes_stt_source(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """Primary path: the AEC capture _start_recording constructs, once alive,
    IS the STT mic source (routed through the real construction call, not a
    hand-assigned mock)."""
    mock_session_cls.return_value = MagicMock()
    raw = _mock_recorder()
    mock_recorder_cls.return_value = raw
    live_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = live_aec

    app = _app(with_transcriber=True)
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        assert app.state is AppState.RECORDING
        assert app._runtime_capture.resource_view.aec is live_aec
        assert capture._stt_mic_source(app) is live_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_passes_preset_mic_tap_handle_to_aec(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """The pre-built mic_tap_handle (2026-07-22 sys-audio-silence fix —
    created in __main__ before any sounddevice stream opens) must be
    threaded through to EchoCancelledCapture's construction as-is, and
    consumed (cleared to None) so nothing later could reuse a one-shot
    startup handle."""
    mock_session_cls.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    live_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = live_aec

    sentinel_handle = object()
    app = ScarecrowApp(transcriber=_mock_transcriber(), mic_tap_handle=sentinel_handle)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        _, kwargs = mock_aec_cls.call_args
        assert kwargs["mic_tap_handle"] is sentinel_handle
        assert app._runtime_capture.resource_view.mic_tap is None


# ---------------------------------------------------------------------------
# CV-1 — rebuild-path identity changes across switch/refresh (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.devices.start_input_device", return_value=2)
@patch("sounddevice.query_devices", return_value={"name": "Test Mic"})
@patch("scarecrow.devices.switch_input_device")
@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_switch_input_device_rebuilds_aec_with_new_identity(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_switch,
    _mock_query_devices,
    _mock_start_input,
) -> None:
    """CV-1: an input-device switch must STOP the pre-switch AEC capture and
    construct a BRAND-NEW instance — never reuse/resurrect it. The resampler
    and AEC3 adaptive-filter state are stale for the newly opened device."""
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    new_recorder = _mock_recorder()
    mock_switch.return_value = MagicMock(mic_recorder=new_recorder)

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        old_mock = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(aec=old_mock)
        app._capture_busy = False
        # Distinct from the device_id passed below so the no-op guard
        # (`_opened_device_id == device_id`) doesn't short-circuit the switch.
        app._runtime_capture.resource_view.mic._opened_device_id = 1
        _install_sync_teardown(app)

        devices.switch_input_device_for_app(app, 2)
        # Rebuild admission is deferred past the caller's inline lease.
        await pilot.pause()

        assert app._runtime_capture.resource_view.aec is not old_mock
        assert app._runtime_capture.resource_view.aec is fresh_aec
        old_mock.stop.assert_called_once()


@patch("scarecrow.devices.start_input_device", return_value=2)
@patch("sounddevice.query_devices", return_value={"name": "Test Mic"})
@patch("scarecrow.devices.switch_input_device")
@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_switch_input_device_clears_maturity_clock_for_fresh_aec(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_switch,
    _mock_query_devices,
    _mock_start_input,
) -> None:
    """Finding 1 (2026-07-23 review), AEC side: an input-device switch installs
    a FRESH AEC capture, so its maturity clock (``_aec_alive_since``) must be
    nulled at the install site. Otherwise the fresh instance inherits the old
    capture's already-matured stamp, and its very first alive tick zeroes the
    tier-1 flap give-up budget (``_aec_recovery_failures``) — re-arming the
    never-give-up storm the flap-aware reset exists to end.

    Mirror of ``test_refresh_clears_maturity_clock_for_fresh_sys_capture`` for
    the AEC watchdog. Negative-controlled: removing the input-switch reset
    (``app.py`` line 2395) makes this fail — a matured clock survives the swap.
    """
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec
    mock_switch.return_value = MagicMock(mic_recorder=_mock_recorder())

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._runtime_capture.update_resources(aec=_mock_aec(is_alive=True))
        app._capture_busy = False
        # Distinct from the switch target so the no-op guard doesn't short it.
        app._runtime_capture.resource_view.mic._opened_device_id = 1
        _install_sync_teardown(app)

        # Recovery storm in flight: the give-up budget is partly consumed (2 of
        # 3) and the OLD instance's maturity clock is a stale, already-matured
        # leftover about to be carried across the rebuild.
        app._aec_policy.recovery_failing = True
        app._aec_policy.recovery_failures = 2
        app._aec_policy.alive_since = time.monotonic() - (
            app._RECOVERY_STABLE_SECONDS + 5.0
        )

        devices._switch_input_device_for_app(app, 2)
        # Rebuild admission is deferred past the caller's inline lease.
        await pilot.pause()
        assert app._runtime_capture.resource_view.aec is fresh_aec

        # Invariant: the fresh instance carries no matured clock — either cleared
        # (None) or freshly restarted by a watchdog tick, never still matured.
        ais = app._aec_policy.alive_since
        assert ais is None or (time.monotonic() - ais) < app._RECOVERY_STABLE_SECONDS

        # Behavioral consequence: a single alive tick on the fresh instance must
        # NOT reset the tier-1 flap give-up budget — it only STARTS a new clock.
        # (Pre-fix, the inherited matured clock zeroed failures here.)
        capture_aec.recover_aec_if_dead(app)
        assert app._aec_policy.recovery_failures == 2
        assert app._aec_policy.recovery_failing is True


@patch("scarecrow.devices.switching.device_name")
@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.devices.switching.refresh_devices")
@patch("scarecrow.capture_factories.aggregate_factory")
@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_sync_audio_devices_stale_rebuilds_aec_with_new_identity(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_create_mta,
    mock_refresh,
    mock_list_ids,
    mock_device_name,
) -> None:
    """CV-1: a stale-PortAudio device refresh (hot-plug recovery) must also
    rebuild AEC fresh — same identity-change invariant as an explicit input
    switch, just triggered by ``_sync_audio_devices_if_stale`` instead."""
    mock_session_cls.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    mock_device_name.return_value = "Test Mic"

    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    # Task B.3: create_mic_tap_aggregate is now called inside _blocking()
    # before refresh_devices.  Return a preset handle so the CV-2 guard
    # doesn't prevent AEC construction.
    mock_create_mta.return_value = MagicMock()

    new_mic_recorder = _mock_recorder()
    mock_refresh.return_value = MagicMock(
        new_mic_device_id=7,
        mic_recorder=new_mic_recorder,
        sys_capture=None,
    )

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        old_mock = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(aec=old_mock)
        app._capture_busy = False
        # Baseline vs. a lower live count is what _sync_audio_devices_if_stale
        # reads as a topology change (device unplugged) — the trigger for the
        # refresh-and-rebuild path.
        app._ca_device_count = 4
        # Keep this regression focused on the count-triggered path. UID
        # identity coverage lives in the topology tests; an unknown UID
        # baseline is also the fail-safe state during startup/rebuild.
        app._ca_device_uids = None
        mock_list_ids.return_value = [1, 2, 3]
        _install_sync_teardown(app)

        refreshed = devices.sync_audio_devices_if_stale(app)

        assert refreshed is True
        assert app._runtime_capture.resource_view.aec is not old_mock
        assert app._runtime_capture.resource_view.aec is fresh_aec
        old_mock.stop.assert_called_once()


async def test_sync_audio_devices_if_stale_with_non_none_aggregate_uid() -> None:
    """Both UID-baseline branches use the live aggregate identity."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app_uid = "com.scarecrow.mictap-test-uid"
        mock_aec = _mock_aec(is_alive=True)
        mock_aec.aggregate_uid = app_uid
        mock_aec._handle.aggregate_id = 42
        app._runtime_capture.update_resources(session=MagicMock(), aec=mock_aec)
        assert app._plane.self_aggregate_uid() == app_uid

        topo = devices.DeviceTopology(
            count=2, uids=frozenset({app_uid, "external-uid"})
        )
        baseline_uids = audio_plane.self_excluded_uids(topo, app_uid, 42)
        external_count = audio_plane.external_device_count(topo, 42)

        with patch("scarecrow.devices.snapshot_device_topology", return_value=topo):
            app.state = AppState.RECORDING
            try:
                app._ca_device_count = external_count
                app._ca_device_uids = baseline_uids
                assert devices._sync_audio_devices_if_stale(app) is False

                app._ca_device_count = None
                app._ca_device_uids = None
                assert devices._sync_audio_devices_if_stale(app) is False
                assert app._ca_device_count == external_count
                assert app._ca_device_uids == baseline_uids
                assert app_uid not in app._ca_device_uids
            finally:
                app.state = AppState.IDLE


# ---------------------------------------------------------------------------
# SR-4 — the AEC singleton survives segment rotation unchanged (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture.finalize_rotation_worker")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_finalize_rotation_leaves_aec_singleton_untouched(
    mock_session_cls, mock_recorder_cls, mock_finalize_worker
) -> None:
    """SR-4: segment rotation rebuilds the mic/sys recorders every segment,
    but the AEC singleton must survive unchanged across the boundary — it is
    NOT stopped, replaced, or otherwise referenced by the rotation path."""
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/rotate-seg.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    rotated_recorder = _mock_recorder()
    mock_finalize_worker.return_value = MagicMock(
        mic_recorder=rotated_recorder, sys_capture=None
    )

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._runtime_capture.update_resources(session=mock_session)
        # _mock_aec, not a bare MagicMock: the sentinel is the live STT mic
        # source while the app is RECORDING, and a 150 ms VAD poll tick that
        # lands during this test drains it. A bare mock returns a MagicMock
        # from drain_to_silence, which _soft_drain_mic cannot unpack — a
        # failure that only appears when the host is loaded enough for a tick
        # to land between _finalize_rotation and teardown.
        sentinel = _mock_aec()
        app._runtime_capture.update_resources(aec=sentinel)
        app._capture_busy = True
        capture_rotation.finalize_rotation(app)
        for _ in range(20):
            await pilot.pause(delay=0.01)
            if not app._capture_busy:
                break

        assert app._runtime_capture.resource_view.aec is sentinel
        sentinel.stop.assert_not_called()
        # Confirms the rotation itself actually completed (not a no-op that
        # would trivially leave _aec_capture alone too).
        assert app._runtime_capture.resource_view.mic is rotated_recorder


# ---------------------------------------------------------------------------
# _recover_aec_if_dead — two-tier mid-session AEC recovery (regression)
#
# Root-cause regression for the 2026-07-22 mic-bleed session: a dead AEC
# capture (aggregate stream stalled by a cold-start mic warm-up, device COUNT
# unchanged) had no recovery path — _switch_input_device and
# _sync_audio_devices_if_stale only rebuild AEC on a device switch / count
# change. The FIRST fix (8ea48bd, reverted c1b65b3) closed that gap but always
# did a full CoreAudio aggregate rebuild, which churns the SAME physical mic
# sub-device the raw AudioRecorder has open on its own stream — confirmed by
# owner hardware re-test to disrupt it, tripping _check_device_loss's own
# restart_stream() ~3s later, which re-killed the freshly-rebuilt AEC capture:
# a self-sustaining feedback loop (continuous warning storm, near-total
# transcription outage).
#
# This suite drives the two-tier replacement: tier 1
# (EchoCancelledCapture.restart_stream(), in-place, never touches the shared
# aggregate) is tried first; tier 2 replaces the AEC instance while transferring
# its existing aggregate handle, and is reached only when tier 1 itself fails.
# It is additionally deferred while the raw recorder's own stream also looks
# unsettled — the critical negative control below (
# test_recover_aec_if_dead_tier2_deferred_when_raw_recorder_unsettled) proves
# the exact mechanism that caused the reverted regression can no longer fire.
# ---------------------------------------------------------------------------


def _prime_dead_aec_app(
    app: ScarecrowApp, *, has_received_callback: bool = True
) -> MagicMock:
    """Put ``app`` in the dead-AEC state _recover_aec_if_dead must recover.

    Returns the dead capture so tests can assert what happens to it.
    """
    app._runtime_capture.update_resources(mic=_mock_recorder())
    dead_aec = _mock_aec(is_alive=False, has_received_callback=has_received_callback)
    app._runtime_capture.update_resources(aec=dead_aec)
    app._mic_muted = False
    app._capture_busy = False
    app._aec_policy.last_recovery_time = 0.0
    app._aec_policy.last_full_rebuild_time = 0.0
    app._aec_started_at = 0.0
    app.state = AppState.RECORDING
    return dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier1_restarts_in_place_not_full_rebuild(
    mock_aec_cls,
) -> None:
    """Primary path: a dead capture recovers via the lightweight tier-1
    restart_stream(), NOT an AEC-instance replacement.

    Without the fix, the dead capture persists forever (no recovery path) —
    ``_stt_mic_source`` stays on the raw recorder for the whole session (the
    observed bleed). With the OLD (reverted) fix, this would instead go
    straight to an AEC replacement (EchoCancelledCapture constructed fresh) even
    though the existing aggregate was still perfectly good to restart against
    — exactly the unnecessary churn that caused the regression.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()
        dead_aec.stop.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec, (
            "same object — not replaced"
        )
        assert app._capture_busy is False  # tier 1 never touches it


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_noop_when_alive_and_warmed_up(mock_aec_cls) -> None:
    """A healthy, warmed-up AEC capture is never touched."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        live_aec = _mock_aec(is_alive=True, has_received_callback=True)
        app._runtime_capture.update_resources(aec=live_aec)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        live_aec.restart_stream.assert_not_called()
        live_aec.stop.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is live_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_noop_when_muted(mock_aec_cls) -> None:
    """Muted mic: the AEC stream is intentionally paused — do not recover."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._mic_muted = True
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_noop_when_rotation_pending(mock_aec_cls) -> None:
    """A teardown/rebuild already owns the recorders — must not race it."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._capture_busy = True
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_backoff_blocks_immediate_second_attempt(
    mock_aec_cls,
) -> None:
    """Backoff: a persistently-dead capture must not retry every tick."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)
        assert dead_aec.restart_stream.call_count == 1

        # Still dead immediately after (a genuine wedge). The next tick is
        # inside the backoff window -- no second attempt is dispatched.
        capture_aec.recover_aec_if_dead(app)

        assert dead_aec.restart_stream.call_count == 1
        mock_aec_cls.assert_not_called()


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_falls_back_to_tier2_when_tier1_raises(
    mock_aec_cls,
) -> None:
    """When restart_stream() itself raises (the aggregate is truly gone, not
    just stalled), tier 2 replaces the AEC instance off-loop while reusing the
    old aggregate handle."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        dead_aec.restart_stream.side_effect = RuntimeError("no aggregate")
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_called_once()
        assert app._runtime_capture.resource_view.aec is fresh_aec
        assert app._capture_busy is False
        assert capture._stt_mic_source(app) is fresh_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_aec_replacement_respects_closed_lifecycle_admission(
    mock_aec_cls,
) -> None:
    """AEC tier 2 must not prepare a replacement after admission closes.

    This exercises the shared lifecycle rather than a monkeypatched teardown
    worker: a closed lifecycle rejects the replacement before its blocking
    factory can run.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        dead_aec.restart_stream.side_effect = RuntimeError("no aggregate")
        _install_sync_teardown(app)
        app._runtime_owner.lifecycle.stop_admission(expire_active=False)

        capture_aec.recover_aec_if_dead(app)

        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is None
        assert app._capture_busy is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier2_used_when_aec_is_none(mock_aec_cls) -> None:
    """Without an old aggregate, recovery stays raw and leaves sys audio gapped."""

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        app._runtime_capture.update_resources(aec=None)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is None
        assert app._aec_policy.abandoned is True
        assert capture._stt_mic_source(app) is app._runtime_capture.resource_view.mic
        assert any(
            "system audio remains unavailable" in str(line)
            for line in app._overlay_lines
        )


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier2_accounts_for_tee_gap(
    mock_aec_cls, tmp_path
) -> None:
    """Tier 2 emits an auditable, sample-rate-based tee archive gap."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec
    sys_capture = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=48_000)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        # Force the full-rebuild tier so this test exercises the tee-gap
        # accounting rather than the in-place tier-1 restart path.
        app._runtime_capture.resource_view.aec.restart_stream.side_effect = (
            RuntimeError("no aggregate")
        )
        app._sys_tee_active = True
        app._runtime_capture.update_resources(system=sys_capture)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        events = sys_capture.aec_gap_events
        assert [event["phase"] for event in events] == ["start", "end"]
        end = events[-1]
        assert end["outcome"] == "completed"
        assert end["sample_rate"] == 48_000
        assert end["expected_frames"] == end["missed_frames"]
        assert sys_capture.aec_gap_expected_frames == end["expected_frames"]
        assert sys_capture.aec_gap_missed_frames == end["missed_frames"]
        assert sys_capture.aec_gap_active is False
        assert app._runtime_capture.resource_view.aggregate.target is not None


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier2_replacement_backoff_blocks_second_attempt(
    mock_aec_cls,
) -> None:
    """Tier 2's long backoff still limits repeated handle-reuse attempts."""
    first = _mock_aec(is_alive=True)
    first.restart_stream.side_effect = RuntimeError("no aggregate")
    first.detach_mic_tap_handle.return_value = object()
    second = _mock_aec(is_alive=False)
    second.restart_stream.side_effect = RuntimeError("no aggregate")
    second.detach_mic_tap_handle.return_value = object()
    mock_aec_cls.side_effect = [first, second]

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        old = _prime_dead_aec_app(app)
        old.restart_stream.side_effect = RuntimeError("no aggregate")
        old.detach_mic_tap_handle.return_value = object()
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)
        assert mock_aec_cls.call_count == 1
        assert app._runtime_capture.resource_view.aec is first

        first.is_alive = False
        app._aec_policy.last_recovery_time = 0.0
        app._aec_started_at = time.monotonic() - 20.0

        capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == 1
        assert app._runtime_capture.resource_view.aec is first
        assert app._capture_busy is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_gives_up_after_max_replacement_attempts(
    mock_aec_cls,
) -> None:
    """Repeated failed handle-reuse replacements eventually give up."""
    replacements = []
    for _ in range(ScarecrowApp._AEC_MAX_REBUILD_ATTEMPTS):
        replacement = _mock_aec(is_alive=True)
        replacement.restart_stream.side_effect = RuntimeError("no aggregate")
        replacement.detach_mic_tap_handle.return_value = object()
        replacements.append(replacement)
    mock_aec_cls.side_effect = replacements

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        old = _prime_dead_aec_app(app)
        old.restart_stream.side_effect = RuntimeError("no aggregate")
        old.detach_mic_tap_handle.return_value = object()
        app._warn_transcript = MagicMock()
        _install_sync_teardown(app)

        for _ in range(app._AEC_MAX_REBUILD_ATTEMPTS):
            if app._runtime_capture.resource_view.aec is not None:
                app._runtime_capture.resource_view.aec.is_alive = False
            app._aec_started_at = time.monotonic() - 20.0
            app._aec_policy.last_recovery_time = 0.0
            app._aec_policy.last_full_rebuild_time = 0.0
            capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == app._AEC_MAX_REBUILD_ATTEMPTS
        assert app._aec_policy.full_rebuild_failures == app._AEC_MAX_REBUILD_ATTEMPTS
        assert app._aec_policy.abandoned is False

        app._runtime_capture.resource_view.aec.is_alive = False
        app._aec_started_at = time.monotonic() - 20.0
        app._aec_policy.last_recovery_time = 0.0
        app._aec_policy.last_full_rebuild_time = 0.0
        capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == app._AEC_MAX_REBUILD_ATTEMPTS
        assert app._aec_policy.abandoned is True
        assert app._capture_busy is False
        degraded_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "failed to recover after multiple attempts" in call.args[0]
        ]
        assert len(degraded_warnings) == 1

        app._aec_started_at = time.monotonic() - 20.0
        app._aec_policy.last_recovery_time = 0.0
        app._aec_policy.last_full_rebuild_time = 0.0
        capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == app._AEC_MAX_REBUILD_ATTEMPTS
        degraded_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "failed to recover after multiple attempts" in call.args[0]
        ]
        assert len(degraded_warnings) == 1


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_gives_up_when_tier1_flaps(mock_aec_cls) -> None:
    """Flap give-up for tier 1 (2026-07-23 BT-output-switch storm).

    The reverted-then-fixed storms all lived in tier 2; this one lives ENTIRELY
    in tier 1. After a Bluetooth output switch, ``restart_stream()`` kept
    briefly reviving the capture (real callbacks resume) only for it to die
    again ~2s later -- sys and AEC recovery killing each other's Process-Tap
    aggregate stream in a ping-pong. Each brief revival reset the give-up
    budget on the pre-fix code, so recovery never gave up and tier 2 (the only
    path that HAD a give-up counter) was never reached: a warning storm with
    no natural end.

    This drives that exact flap -- dead -> tier-1 restart -> brief revival that
    never lasts ``_RECOVERY_STABLE_SECONDS`` -> dead again -- and asserts
    recovery is now abandoned via the tier-1 counter, WITHOUT ever escalating
    to a tier-2 AEC replacement. Against the pre-fix code (no tier-1 give-up at
    all, instant reset on any alive tick) ``_aec_recovery_abandoned`` never
    becomes True and this fails.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(
            app
        )  # is_alive=False, has_received_callback=True
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()

        # More cycles than the cap so the loop covers the give-up tick; it
        # breaks as soon as recovery is abandoned.
        for _ in range(app._AEC_MAX_RECOVERY_ATTEMPTS + 2):
            if app._aec_policy.abandoned:
                break
            # Dead -> a real tier-1 restart is dispatched (restart_stream is a
            # no-op mock that returns without raising).
            dead_aec.is_alive = False
            app._aec_policy.last_recovery_time = 0.0  # clear the tier-1 entry backoff
            app._aec_started_at = time.monotonic() - 20.0  # past warm-up grace
            capture_aec.recover_aec_if_dead(app)
            # Brief revival: alive, but for far less than _RECOVERY_STABLE_SECONDS
            # (test time barely advances), so the stability clock never matures
            # and the give-up budget is NOT reset.
            dead_aec.is_alive = True
            capture_aec.recover_aec_if_dead(app)

        assert app._aec_policy.abandoned is True
        # The flap must give up within tier 1 -- it must NEVER escalate to a
        # tier-2 AEC replacement (the repeated recovery this whole design
        # exists to avoid).
        mock_aec_cls.assert_not_called()
        give_up_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "kept dropping" in call.args[0]
        ]
        assert len(give_up_warnings) == 1


async def test_recover_aec_if_dead_tier2_deferred_when_raw_recorder_unsettled() -> None:
    """THE CRITICAL NEGATIVE CONTROL for the 2026-07-22 regression.

    Reproduces the exact confirmed feedback-loop precondition: tier 2 (the
    disruptive aggregate replacement) is about to run (aec is None — tier 1
    unavailable) at the SAME moment the raw recorder's own stream also looks
    stale enough that ``_check_device_loss`` would independently restart it
    on the SAME physical mic this aggregate shares. Without this guard, tier 2
    would replace the AEC right then — the exact churn that disrupted
    the raw recorder's stream and re-killed the freshly-rebuilt AEC capture in
    the reverted fix, a self-sustaining loop (continuous warning storm,
    near-total transcription outage) confirmed by owner hardware re-test.

    With the guard, tier 2 must be deferred (skipped) for this tick — no
    replacement, no aggregate churn, no race with the raw recorder's own
    watchdog. A later tick, once the raw recorder has settled again, retries.
    """
    with patch("scarecrow.capture_factories.fresh_aec_factory") as mock_aec_cls:
        async with _app().run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            await pilot.pause()

            _prime_dead_aec_app(app)
            app._runtime_capture.update_resources(
                aec=None
            )  # tier 1 unavailable -> would reach tier 2
            # Past the 10s session cold-start grace, so the fixed 3.0s
            # _DEVICE_LOSS_THRESHOLD (not the widened 10s one) governs both
            # this check and the raw recorder's own _check_device_loss.
            app._elapsed = 15
            # The raw recorder's stream also looks stale enough that its own
            # watchdog would restart it around now.
            app._runtime_capture.resource_view.mic.seconds_since_last_callback = 3.5
            _install_sync_teardown(app)

            capture_aec.recover_aec_if_dead(app)

            mock_aec_cls.assert_not_called()
            assert app._runtime_capture.resource_view.aec is None
            assert app._capture_busy is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier1_still_runs_when_raw_recorder_unsettled(
    mock_aec_cls,
) -> None:
    """Companion to the critical negative control above: tier 1 is safe to
    run even while the raw recorder's stream also looks unsettled, because it
    never touches the shared aggregate — only tier 2's AEC replacement needs
    to be deferred in that situation."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._elapsed = 15
        app._runtime_capture.resource_view.mic.seconds_since_last_callback = 3.5
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_warns_once_across_persistent_failure(
    mock_aec_cls,
) -> None:
    """A persistently-dead aggregate must warn once per failure episode, not
    once per retry — and only a later tick observing REAL liveness (is_alive
    AND has_received_callback) clears the latch."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()

        capture_aec.recover_aec_if_dead(app)
        assert app._warn_transcript.call_count == 1
        assert app._aec_policy.recovery_failing is True
        assert dead_aec.restart_stream.call_count == 1

        # Second attempt, a LATER tick: both the entry backoff AND this
        # instance's own warm-up grace (reset by tier 1's restart_stream()
        # above -- a fresh restart gets a fresh warm-up window, same as any
        # other (re)start) have elapsed. Still dead -> must NOT re-warn.
        app._aec_policy.last_recovery_time = 0.0
        app._aec_started_at = time.monotonic() - 20.0
        capture_aec.recover_aec_if_dead(app)
        assert dead_aec.restart_stream.call_count == 2
        assert app._warn_transcript.call_count == 1

        # Recovery actually lands and HOLDS: the capture stays alive past
        # _RECOVERY_STABLE_SECONDS (a sustained recovery, not a brief flap),
        # so the warn-once latch clears. A brief revival would NOT clear it —
        # see test_recover_aec_if_dead_gives_up_when_tier1_flaps.
        dead_aec.is_alive = True
        dead_aec.has_received_callback = True
        app._aec_policy.alive_since = time.monotonic() - (
            app._RECOVERY_STABLE_SECONDS + 1.0
        )
        capture_aec.recover_aec_if_dead(app)
        assert app._aec_policy.recovery_failing is False

        # New episode: dead again -> warns again (latch was cleared above).
        # Grace must be past again too (same reasoning as above).
        dead_aec.is_alive = False
        app._aec_policy.last_recovery_time = 0.0
        app._aec_started_at = time.monotonic() - 20.0
        capture_aec.recover_aec_if_dead(app)
        assert app._warn_transcript.call_count == 2


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_no_recovery_within_cold_start_grace(
    mock_aec_cls,
) -> None:
    """A capture that looks alive (is_alive True) but has never produced a
    callback yet is a normal cold start within the grace window — must not
    be touched."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        warming_up = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(aec=warming_up)
        app._aec_started_at = time.monotonic()  # just started
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        warming_up.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is warming_up


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_treats_silent_start_as_idle_with_live_raw_mic(
    mock_aec_cls,
) -> None:
    """A silent tap is idle, not dead, when the physical mic is healthy.

    The AEC's ``seconds_since_last_callback`` 0.0 sentinel makes
    ``is_alive`` look fresh before the first far-end callback. At the 10s
    warm-up boundary that used to trigger a spurious tier-1 restart even
    though the raw mic was already delivering callbacks.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        idle_aec = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(aec=idle_aec)
        app._elapsed = 15
        app._aec_started_at = time.monotonic() - 15.0
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        idle_aec.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._aec_policy.recovery_failing is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_recovers_masked_stuck_capture_past_grace(
    mock_aec_cls,
) -> None:
    """The masked-liveness case: is_alive reads True purely because
    seconds_since_last_callback's 0.0 sentinel never went stale (zero
    callbacks ever) -- once the cold-start grace has elapsed with STILL no
    callback, this must be treated as dead and recovered, not left alone
    forever."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        stuck = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(aec=stuck)
        # The raw mic is also unproven, so the healthy-sibling idle guard must
        # not mask recovery of a genuinely dead-from-birth capture.
        app._runtime_capture.resource_view.mic.has_received_callback = False
        app._elapsed = 15  # past the session cold-start window
        # Past the per-instance warm-up grace (not merely the 3s loss
        # threshold); this remains a recovery assertion after anchoring the
        # grace to each capture's own start clock.
        app._aec_started_at = time.monotonic() - 15.0
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        stuck.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_no_recovery_when_stale_within_warm_up_grace(
    mock_aec_cls,
) -> None:
    """Regression (bug-hunter finding, medium-high severity): the cold-start
    grace was ASYMMETRIC. It only applied inside the ``if aec.is_alive:``
    branch, so a capture that WAS alive (received a real callback) and then
    went stale -- ``is_alive`` reading False, the FAR more common
    one-callback-then-stall warm-up pattern that trips
    ``EchoCancelledCapture``'s own fixed ``STALENESS_THRESHOLD_SECONDS``
    (which has no cold-start widening) -- skipped the grace entirely and was
    recovered almost immediately (first call has ``_last_aec_recovery_time
    == 0.0``, so even the 3.0s entry backoff doesn't block it).

    ``_check_device_loss`` already documents and tolerates this exact
    pattern for the raw recorder for the first 10s of a session ("CoreAudio/
    Bluetooth mics can yield one callback then stall for seconds while
    warming up"). Without this fix, the AEC path would fire tier 1 within
    ~2s of a completely normal warm-up, resetting the capture's own warm-up
    clock and emitting a false "Echo cancellation dropped" warning -- and on
    slow-warming hardware, repeated restarts could prevent AEC from ever
    finishing warm-up for the whole session.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        # _prime_dead_aec_app already builds is_alive=False,
        # has_received_callback=True -- the "was alive, got a callback, then
        # stalled" shape this test targets.
        stalled = _prime_dead_aec_app(app)
        app._aec_started_at = time.monotonic()  # just (re)started -- within grace
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        stalled.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is stalled


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_recovers_stale_capture_past_warm_up_grace(
    mock_aec_cls,
) -> None:
    """Companion to the warm-up-grace test above: the grace only DELAYS
    recovery of a genuine mid-session death, it doesn't mask it forever --
    once this instance's own warm-up grace has elapsed, the SAME
    ``is_alive=False, has_received_callback=True`` capture must still be
    recovered via tier 1."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        stalled = _prime_dead_aec_app(app)
        app._elapsed = 15  # past the session cold-start window
        # Past the per-instance warm-up grace; session elapsed no longer
        # selects the threshold for a mid-session capture.
        app._aec_started_at = time.monotonic() - 15.0
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        stalled.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_tick_drives_aec_recovery_via_tier1_for_dead_capture(
    mock_aec_cls, mock_list_ids
) -> None:
    """Wiring guard: the live poll loop ``_tick`` must invoke recovery.

    All the other recover tests call ``_recover_aec_if_dead`` directly, so
    they stay green even if the ``self._recover_aec_if_dead()`` call is
    dropped from ``_tick`` — leaving the fix dead code and the bleed silently
    restored. This test drives the real ``_tick`` in the exact 12-52s failure
    shape: device topology stable (so ``_sync_audio_devices_if_stale``
    returns False) and the raw recorder healthy (so ``_check_device_loss``
    early-returns without restarting), with only the AEC capture dead.
    Recovery must still fire, via tier 1 (no AEC replacement).
    """
    mock_list_ids.return_value = [0, 1, 2, 3, 4]

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._recording_start_time = time.monotonic()  # _elapsed ~= 0
        app._ca_device_count = 5  # matches len(mock_list_ids) -> topology unchanged
        session = MagicMock()
        session.write_failed = False
        app._runtime_capture.update_resources(session=session)
        _install_sync_teardown(app)

        # Pre-condition: dead AEC -> STT silently on the raw mic (the bug).
        assert capture._stt_mic_source(app) is app._runtime_capture.resource_view.mic

        app._tick()

        # _check_device_loss took the healthy-recorder early return (no
        # restart) and recovery still ran off the same tick, via tier 1.
        app._runtime_capture.resource_view.mic.restart_stream.assert_not_called()
        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


# ---------------------------------------------------------------------------
# _recover_aec_if_dead — Task B.1/B.2 structured transition/restart-call
# logging (2026-07-23 BT-switch diagnostics). Schema: every new line reads
# "watchdog tag=aec event=<alive_flip|restart_call> ... t=<float>",
# where ``t`` is ``time.monotonic()`` formatted to ms precision (``%.3f``)
# and ``alive_flip`` lines additionally carry ``from=<bool|None> to=<bool>``
# (``from`` is None only on an instance's first-observation edge). See
# the AEC watchdog tests below, which keep the transition schema sortable.
# ---------------------------------------------------------------------------


def _watchdog_field(message: str, field: str) -> str:
    """Extract ``field``'s value from a space-delimited ``key=value`` log line."""
    for token in message.split():
        if token.startswith(f"{field}="):
            return token[len(field) + 1 :]
    raise AssertionError(f"field {field!r} not found in {message!r}")


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_restart_call_log_schema(
    mock_aec_cls, caplog
) -> None:
    """Task B.2: the restart-call log line fires the instant restart_stream()
    is called and carries the documented schema (tag=aec,
    event=restart_call, a parseable monotonic timestamp)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        before = time.monotonic()
        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            capture_aec.recover_aec_if_dead(app)
        after = time.monotonic()

        dead_aec.restart_stream.assert_called_once()
        restart_lines = [
            r.getMessage()
            for r in caplog.records
            if "event=restart_call" in r.getMessage()
        ]
        assert len(restart_lines) == 1, restart_lines
        msg = restart_lines[0]
        assert _watchdog_field(msg, "tag") == "aec"
        t = float(_watchdog_field(msg, "t"))
        # %.3f rounds to the nearest ms, so the parsed value can land a hair
        # below an unrounded `before` sampled just before the call -- widen
        # by 1ms to absorb that rounding, not a real ordering violation.
        assert before - 0.001 <= t <= after + 0.001


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_first_observation_alive_logs_a_from_none_flip(
    mock_aec_cls, caplog
) -> None:
    """2026-08-14 survivorship fix. ``_aec_last_alive_state`` starts at None, so
    an AEC already alive+callback at its FIRST watchdog tick used to set the
    state to True having logged nothing — leaving the log unable to distinguish
    the fastest possible start from one that never came alive at all. Any
    warm-up distribution built from these lines then described only the starts
    that were seen dead first, i.e. the slow tail.

    The flip must fire exactly once: it is a first-observation edge, not a
    per-tick heartbeat.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        _install_sync_teardown(app)
        # Alive from the very first observation — no prior recorded state.
        app._runtime_capture.update_resources(
            aec=_mock_aec(is_alive=True, has_received_callback=True)
        )
        assert app._aec_policy.last_alive_state is None

        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            capture_aec.recover_aec_if_dead(app)

            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 1, flip_lines
            assert _watchdog_field(flip_lines[0], "from") == "None"
            assert _watchdog_field(flip_lines[0], "to") == "True"

            for _ in range(3):
                capture_aec.recover_aec_if_dead(app)
            still_one = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(still_one) == 1, still_one


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_alive_flip_log_transition_only(
    mock_aec_cls, caplog
) -> None:
    """Task B.2: the alive_flip line fires exactly once per True<->False
    transition of the "proven alive" reading, never on repeated
    steady-state ticks where nothing changes."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)  # is_alive=False to start
        _install_sync_teardown(app)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            # The shared policy makes every first observation diagnostic,
            # including an already-dead capture, so hardware logs distinguish
            # it from a watchdog that never ran at all.
            capture_aec.recover_aec_if_dead(app)
            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 1, flip_lines
            assert _watchdog_field(flip_lines[0], "from") == "None"
            assert _watchdog_field(flip_lines[0], "to") == "False"

            # Revives: False->True is the second real edge.
            dead_aec.is_alive = True
            capture_aec.recover_aec_if_dead(app)
            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 2, flip_lines
            assert _watchdog_field(flip_lines[-1], "from") == "False"
            assert _watchdog_field(flip_lines[-1], "to") == "True"

            # Repeated steady-state ticks, still alive, no state change:
            # must NOT add any more alive_flip or restart_call lines.
            for _ in range(4):
                capture_aec.recover_aec_if_dead(app)

            flip_lines_after = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            restart_lines_after = [
                r.getMessage()
                for r in caplog.records
                if "event=restart_call" in r.getMessage()
            ]
            assert len(flip_lines_after) == 2  # unchanged from above
            assert len(restart_lines_after) == 1  # only the very first attempt


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_watchdog_log_timestamps_monotonic(
    mock_aec_cls, caplog
) -> None:
    """Task B.2: timestamps on a sequence of watchdog events are
    monotonically non-decreasing, so a human reading debug.log can order
    them on one timeline."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            capture_aec.recover_aec_if_dead(app)  # event: restart_call
            dead_aec.is_alive = True
            capture_aec.recover_aec_if_dead(app)  # event: alive_flip False->True
            dead_aec.is_alive = False
            app._aec_policy.last_recovery_time = 0.0
            app._aec_started_at = time.monotonic() - 20.0
            capture_aec.recover_aec_if_dead(app)  # alive_flip True->False, restart_call

        watchdog_lines = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("watchdog tag=aec")
        ]
        assert len(watchdog_lines) >= 3, watchdog_lines
        timestamps = [float(_watchdog_field(m, "t")) for m in watchdog_lines]
        assert timestamps == sorted(timestamps)


# ---------------------------------------------------------------------------
# #34 fast-detect: AudioRecorder.is_stream_dead wired into _check_device_loss
#
# The direct _check_device_loss() tests live in test_app_sys_audio.py (the
# @patch("scarecrow.capture_factories.app_recorder_factory") + run_test()
# + set-recorder-attrs +
# devices.check_device_loss(app) idiom below is copied from there), not in this
# file -- placed here anyway per this change's file-scope constraint.
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_stream_dead_restarts_despite_sub_threshold_staleness(
    mock_session, mock_rec
) -> None:
    """is_stream_dead=True must fast-restart even though staleness and
    has_received_callback both look healthy -- the PortAudio-reinit-kill
    case this fix exists for (app.py's tier-2 AEC rebuild path nets zero
    device-count change, so the topology-rebuild path never fires and this
    is the only recovery)."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        _install_sync_teardown(app)

        recorder.is_stream_dead = True
        recorder.seconds_since_last_callback = 0.5  # well under threshold
        recorder.has_received_callback = True
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        devices.check_device_loss(app)

        recorder.restart_stream.assert_called_once()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_stream_dead_bypasses_cold_start_grace(
    mock_session, mock_rec
) -> None:
    """is_stream_dead=True must fast-restart even during the recorder's own
    cold-start warm-up window (never-proven-alive grace), not just the
    ordinary staleness path."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        _install_sync_teardown(app)

        recorder.is_stream_dead = True
        recorder.has_received_callback = False
        recorder.seconds_since_last_callback = 0.0  # masked sentinel
        recorder.default_device_changed = False
        recorder._start_monotonic = time.monotonic()  # just started -- in grace
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        devices.check_device_loss(app)

        recorder.restart_stream.assert_called_once()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_stream_not_dead_healthy_path_unchanged(
    mock_session, mock_rec
) -> None:
    """is_stream_dead=False must leave the healthy early-return alone --
    additive-only, no restart when nothing is actually wrong."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        recorder.is_stream_dead = False
        recorder.seconds_since_last_callback = 0.5
        recorder.has_received_callback = True
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        devices.check_device_loss(app)

        recorder.restart_stream.assert_not_called()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_stream_not_dead_staleness_path_preserved(
    mock_session, mock_rec
) -> None:
    """Regression guard: is_stream_dead=False with staleness past threshold
    must still restart via the pre-existing plain-staleness path."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        _install_sync_teardown(app)

        recorder.is_stream_dead = False
        recorder.seconds_since_last_callback = 5.0  # > _DEVICE_LOSS_THRESHOLD (3.0)
        recorder.has_received_callback = True
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        devices.check_device_loss(app)

        recorder.restart_stream.assert_called_once()


# ---------------------------------------------------------------------------
# #34 fast-detect: AudioRecorder.is_stream_dead property itself
#
# tests/test_recorder.py is AudioRecorder's usual home, but this change's
# file-scope constraint keeps everything in this file instead.
# ---------------------------------------------------------------------------


class _StreamStub:
    """Stand-in for sd.InputStream: controls what .active does on access."""

    def __init__(
        self, *, active: bool = False, raises: Exception | None = None
    ) -> None:
        self._active = active
        self._raises = raises

    @property
    def active(self) -> bool:
        if self._raises is not None:
            raise self._raises
        return self._active


def test_is_stream_dead_false_when_never_started(tmp_path: Path) -> None:
    """No stream yet (_stream is None) is 'not started', not 'invalid' --
    the caller's existing None-handling owns that case."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    assert recorder.is_stream_dead is False


def test_is_stream_dead_false_when_active_answers_without_raising(
    tmp_path: Path,
) -> None:
    """A healthy (or merely slow-but-alive) stream's .active answers True
    without raising -- not dead."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(active=True)
    assert recorder.is_stream_dead is False


def test_is_stream_dead_true_when_active_raises_portaudioerror(
    tmp_path: Path,
) -> None:
    """The fast-detect signal itself: a PortAudio reinit leaves the stream
    pointer invalid, so probing .active raises PortAudioError."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(
        raises=sd.PortAudioError("[PaErrorCode -9988] Invalid stream pointer")
    )
    assert recorder.is_stream_dead is True


def test_is_stream_dead_does_not_swallow_other_exceptions(tmp_path: Path) -> None:
    """Only sd.PortAudioError is caught -- any other exception from .active
    is a real bug and must propagate, not be silently treated as 'dead'."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(raises=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        _ = recorder.is_stream_dead


# ---------------------------------------------------------------------------
# #37 fast-detect: AudioRecorder.is_stream_active property itself
#
# Complement of is_stream_dead above -- covers the VALID-pointer case
# (.active answers without raising) rather than the invalid-pointer/raise
# case. Same _StreamStub, same file-scope constraint as #34's property tests.
# ---------------------------------------------------------------------------


def test_is_stream_active_false_when_never_started(tmp_path: Path) -> None:
    """No stream yet (_stream is None) reports not-active, not 'dead'."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    assert recorder.is_stream_active is False


def test_is_stream_active_true_on_a_mock_active_stream(tmp_path: Path) -> None:
    """A stream whose .active answers True without raising is active."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(active=True)
    assert recorder.is_stream_active is True


def test_is_stream_active_false_when_active_answers_false(tmp_path: Path) -> None:
    """.active answering False without raising is reported verbatim."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(active=False)
    assert recorder.is_stream_active is False


def test_is_stream_active_false_when_active_raises_portaudioerror(
    tmp_path: Path,
) -> None:
    """The raise case is is_stream_dead's job to report, not this one's --
    is_stream_active swallows the same PortAudioError and reports False."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(
        raises=sd.PortAudioError("[PaErrorCode -9988] Invalid stream pointer")
    )
    assert recorder.is_stream_active is False


# ---------------------------------------------------------------------------
# #37 fast-detect: callback_stalled wired into _check_device_loss
#
# Complement of #34 above: is_stream_dead covers the INVALID-pointer case
# (.active raises). This covers the VALID-pointer case -- .active reports
# True but no callback has arrived in _CALLBACK_STALL_THRESHOLD (1.0s,
# strictly less than _DEVICE_LOSS_THRESHOLD's 3.0s) -- so the wedged/stalled
# device is caught faster than the slow staleness path.
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_callback_stalled_restarts_past_stall_threshold(
    mock_session, mock_rec
) -> None:
    """cessation classified: has_callback True, is_stream_active True,
    is_stream_dead False, stale >= _CALLBACK_STALL_THRESHOLD, post-warm-up
    -- restart_stream() IS called via the callback_stalled branch, well
    before the slower _DEVICE_LOSS_THRESHOLD (3.0s) would ever fire."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        _install_sync_teardown(app)

        recorder.has_received_callback = True
        recorder.is_stream_dead = False
        recorder.is_stream_active = True
        recorder.seconds_since_last_callback = 1.5  # >= 1.0, well < 3.0
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15  # past the 10s warm-up window
        devices.check_device_loss(app)

        recorder.restart_stream.assert_called_once()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_callback_stalled_not_misclassified_below_threshold(
    mock_session, mock_rec
) -> None:
    """normal gap NOT misclassified: same setup but stale strictly below
    _CALLBACK_STALL_THRESHOLD -- a normal, healthy callback gap must not
    trip the fast-detect branch."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        recorder.has_received_callback = True
        recorder.is_stream_dead = False
        recorder.is_stream_active = True
        recorder.seconds_since_last_callback = 0.5  # < 1.0 -- healthy gap
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        devices.check_device_loss(app)

        recorder.restart_stream.assert_not_called()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_callback_stalled_suppressed_during_warm_up(
    mock_session, mock_rec
) -> None:
    """Warm-up suppression uses the recorder's own <10s start grace.

    BT mics legitimately stall for seconds while warming up; the session's
    elapsed timer is not the recorder lifecycle clock.
    """
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        recorder.has_received_callback = True
        recorder.is_stream_dead = False
        recorder.is_stream_active = True
        recorder.seconds_since_last_callback = 5.0  # would classify post-warm-up
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        recorder._start_monotonic = time.monotonic() - (app._WARMUP_GRACE - 1.0)
        app._elapsed = 5  # unrelated to the recorder's warm-up window
        devices.check_device_loss(app)

        recorder.restart_stream.assert_not_called()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_check_device_loss_stream_dead_still_restarts_alongside_callback_stalled(
    mock_session, mock_rec
) -> None:
    """#34 still distinct: is_stream_dead=True still restarts via its own
    branch (ordered before callback_stalled) even when is_stream_active is
    left at its mock default -- the two signals don't regress each other."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        _install_sync_teardown(app)

        recorder.has_received_callback = True
        recorder.is_stream_dead = True  # #34's own signal
        recorder.seconds_since_last_callback = 0.1  # sub-threshold for both
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        devices.check_device_loss(app)

        recorder.restart_stream.assert_called_once()
