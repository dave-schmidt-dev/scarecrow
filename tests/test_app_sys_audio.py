"""System audio capture lifecycle, quit paths, and launch flag tests."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import numpy as np

from scarecrow import devices
from scarecrow.app import AppState, InfoBar, ScarecrowApp
from scarecrow.audio_tap import AudioProcess
from scarecrow.devices import DeviceRefreshResult
from tests.helpers import (
    _app,
    _install_sync_teardown,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
    _sys_app,
)

# ---------------------------------------------------------------------------
# Ordered-call-journal helpers (Task 1.2 C-cluster device pins).
#
# These record the REAL order in which production code invokes spied calls,
# so a reordering in scarecrow/app.py — not just a changed final value —
# makes the affected test fail. Shared by the _sync_audio_devices_if_stale
# and action_sys_focus ordered-journal tests below.
# ---------------------------------------------------------------------------


def _record_call(journal: list[str], event: str):
    """Return a Mock side_effect that appends *event* to *journal*."""

    def _side_effect(*_args, **_kwargs):
        journal.append(event)

    return _side_effect


def _record_call_returning(journal: list[str], event: str, value):
    """Like ``_record_call``, but the side_effect returns *value*."""

    def _side_effect(*_args, **_kwargs):
        journal.append(event)
        return value

    return _side_effect


@contextmanager
def _journal_segment_bumps(app: ScarecrowApp, journal: list[str]):
    """Temporarily journal every write to ``app._current_segment``.

    ``_current_segment`` is a plain instance attribute (not a reactive or
    property), so there is no production hook to spy on. This swaps the
    instance onto a throwaway subclass that exposes it as a property
    recording each assignment into *journal* before delegating to the
    instance ``__dict__``, then restores the original class on exit.
    Test-only instrumentation — makes zero edits to scarecrow/app.py.
    """
    original_cls = type(app)

    class _SegmentJournalApp(original_cls):
        pass

    def _get(self):
        return self.__dict__.get("_current_segment", 1)

    def _set(self, value):
        journal.append("bump-segment")
        self.__dict__["_current_segment"] = value

    _SegmentJournalApp._current_segment = property(_get, _set)
    app.__class__ = _SegmentJournalApp
    try:
        yield
    finally:
        app.__class__ = original_cls


# ---------------------------------------------------------------------------
# _start_recording() with sys audio
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_start_recording_with_blackhole_starts_sys_capture(
    mock_session, mock_rec, mock_sac
) -> None:
    """When BlackHole is found, SystemAudioCapture.start() is called."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING
        mock_sys.start.assert_called_once()
        assert app._sys_capture is mock_sys


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_start_recording_without_tap_no_sys_capture(
    mock_session, mock_rec, mock_sac
) -> None:
    """When no tap handle is provided, _sys_capture stays None."""
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app(tap_handle=None).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING
        assert app._sys_capture is None
        mock_sac.assert_not_called()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_start_recording_sys_capture_exception_mic_continues(
    mock_session, mock_rec, mock_sac
) -> None:
    """If sys capture .start() raises, app stays RECORDING with _sys_capture=None."""
    mock_sys = _mock_sys_capture()
    mock_sys.start.side_effect = OSError("device busy")
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING
        assert app._sys_capture is None


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_info_bar_has_sys_audio_when_capture_present(
    mock_session, mock_rec, mock_sac
) -> None:
    """InfoBar.has_sys_audio is True when sys capture is active."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        bar = app.query_one(InfoBar)
        assert bar.has_sys_audio is True


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_info_bar_no_sys_audio_without_capture(mock_session, mock_rec) -> None:
    """InfoBar.has_sys_audio is False when sys_audio=False."""
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        bar = app.query_one(InfoBar)
        assert bar.has_sys_audio is False


# ---------------------------------------------------------------------------
# _on_sys_batch_result()
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_batch_result_writes_to_view(
    mock_session, mock_rec, mock_sac
) -> None:
    """_on_sys_batch_result() writes content to the TwoColumnView (sys column)."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        # Clear view state so we can measure deltas cleanly
        app._view.reset()

        thread = threading.Thread(
            target=app._batch.on_sys_batch_result,
            args=("system audio transcript content", 5),
        )
        thread.start()
        await pilot.pause(delay=0.2)
        thread.join(timeout=1)

        all_sys_text = " ".join(" ".join(b.sys) for b in app._view._buckets.values())
        assert "system audio transcript content" in all_sys_text


# ---------------------------------------------------------------------------
# Shutdown with sys audio
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap.destroy_system_tap")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_cleanup_stops_sys_capture(
    mock_session, mock_rec, mock_sac, mock_destroy_tap
) -> None:
    """cleanup_after_exit() calls stop() on the sys capture."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._sys_capture is mock_sys
        mock_sys.stop.reset_mock()
        app.cleanup_after_exit(include_ui=True)
        await pilot.pause(delay=0.1)
        mock_sys.stop.assert_called()


@patch("scarecrow.audio_tap.destroy_system_tap")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_cleanup_clears_sys_capture_ref(
    mock_session, mock_rec, mock_sac, mock_destroy_tap
) -> None:
    """After cleanup_after_exit(), app._sys_capture is None."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.cleanup_after_exit(include_ui=True)
        await pilot.pause(delay=0.1)
        assert app._sys_capture is None


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_post_exit_cleanup_compresses_sys_audio(
    mock_session, mock_rec, mock_sac
) -> None:
    """post_exit_cleanup() calls compress_sys_audio when sys_audio is enabled."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session = MagicMock()
    mock_session.return_value = mock_session

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        # Simulate completed session reference (normally set by cleanup_after_exit)
        app._completed_session = mock_session
        app._sys_audio_enabled = True
        app._skip_summary = True  # avoid hitting summarizer
        app.post_exit_cleanup()
        mock_session.compress_sys_audio_segment.assert_called_once_with(1)


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_post_exit_cleanup_skips_when_disabled(mock_session, mock_rec) -> None:
    """post_exit_cleanup() does not call compress_sys_audio when sys_audio=False."""
    mock_rec.return_value = _mock_recorder()
    mock_session = MagicMock()
    mock_session.return_value = mock_session

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app._completed_session = mock_session
        app._sys_audio_enabled = False
        app._skip_summary = True
        app.post_exit_cleanup()
        mock_session.compress_sys_audio_segment.assert_not_called()


# ---------------------------------------------------------------------------
# Footer binding visibility — Quick Quit hidden (Bug 3)
# ---------------------------------------------------------------------------


async def test_quick_quit_binding_is_shown_in_footer() -> None:
    """Quick Quit binding must have show=True so it appears in the footer."""
    from scarecrow.app import ScarecrowApp

    bindings = [b for b in ScarecrowApp.BINDINGS if b.action == "quick_quit"]
    assert bindings, "quick_quit binding not found in BINDINGS"
    assert bindings[0].show, "quick_quit binding should have show=True"


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_quick_quit_action_sets_skip_summary(mock_session, mock_rec) -> None:
    """action_quick_quit() sets _skip_summary=True when invoked."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    session_mock = MagicMock()
    session_mock.audio_path.exists.return_value = False
    session_mock.transcript_path.exists.return_value = False
    mock_session.return_value = session_mock

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        assert app._skip_summary is False
        # Patch _deferred_quit so the app doesn't actually exit during the test
        app._deferred_quit = lambda: None  # type: ignore[method-assign]
        app.action_quick_quit()
        assert app._skip_summary is True


# ---------------------------------------------------------------------------
# _check_device_loss() skips restart when mic is muted (Bug 1)
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_skips_restart_when_mic_muted(
    mock_session, mock_rec
) -> None:
    """_check_device_loss() must not call restart_stream() when mic is muted."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        # Mute the mic, then simulate a stale callback window
        app._mic_muted = True
        recorder.seconds_since_last_callback = 5.0  # > _DEVICE_LOSS_THRESHOLD (3.0)
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        app._check_device_loss()
        recorder.restart_stream.assert_not_called()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_restarts_when_mic_not_muted(
    mock_session, mock_rec
) -> None:
    """restart_stream() fires when threshold exceeded and mic not muted."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        assert app._mic_muted is False
        _install_sync_teardown(app)
        recorder.seconds_since_last_callback = 5.0  # > _DEVICE_LOSS_THRESHOLD (3.0)
        recorder.default_device_changed = False
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        app._check_device_loss()
        recorder.restart_stream.assert_called_once()


# ---------------------------------------------------------------------------
# _check_device_loss() has_received_callback wiring (TASKS.md line ~63).
#
# Mirrors the masked-liveness / warm-up-grace tests in
# test_app_aec_routing.py's _recover_aec_if_dead suite, adapted for
# AudioRecorder's own structural difference: unlike SystemAudioCapture,
# AudioRecorder.restart_stream() DOES stamp _last_callback_time to a real
# timestamp (recorder.py), so `stale` alone already self-resolves after any
# restart -- the fix instead needs a per-instance warm-up clock
# (AudioRecorder._start_monotonic, new) to avoid a restart-storm regression,
# not a naive `stale < threshold and has_received_callback` AND-gate.
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_never_warmed_up_within_cold_start_grace(
    mock_session, mock_rec
) -> None:
    """A recorder that has never produced a callback yet, within its own
    warm-up window, is a normal cold start -- must not be touched."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        recorder.has_received_callback = False
        recorder.seconds_since_last_callback = 0.0  # masked sentinel
        recorder.default_device_changed = False
        recorder._start_monotonic = time.monotonic()  # just started
        recorder.restart_stream.reset_mock()
        app._elapsed = 2  # within the session's own 10s cold-start grace
        app._check_device_loss()

        recorder.restart_stream.assert_not_called()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_recovers_masked_stuck_recorder_past_grace(
    mock_session, mock_rec
) -> None:
    """THE REGRESSION TEST for TASKS.md's has_received_callback gap.

    seconds_since_last_callback returns a hardcoded 0.0 sentinel (masked as
    "not stale") until the very first real callback ever arrives -- a mic
    that never produces a single callback looked permanently healthy under
    the pre-fix `stale < threshold` check alone: 0.0 < 3.0 is always True,
    no matter how much real time passes or what _elapsed is. Against that
    pre-fix code, this assertion fails -- restart_stream() would never be
    called no matter how long ago the recorder started. With the fix, a
    per-instance warm-up clock (_start_monotonic, deliberately NOT session
    _elapsed -- see the companion "past_warm_up_grace_after_restart" test
    below for why session-level grace alone is wrong for a mid-session
    restart) governs instead: once THIS instance's own grace has elapsed
    with still no callback, it is correctly treated as dead and recovered.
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
        _install_sync_teardown(app)

        recorder.has_received_callback = False
        recorder.seconds_since_last_callback = 0.0  # masked sentinel -- forever
        recorder.default_device_changed = False
        # Session-level _elapsed deliberately kept LOW (still "early" in the
        # session) to prove the PER-INSTANCE clock governs, not _elapsed --
        # mirrors test_check_sys_capture_loss_recovers_past_warm_up_grace.
        # Backdated past even the WIDENED 10.0s cold-start threshold.
        recorder._start_monotonic = time.monotonic() - 11.0
        recorder.restart_stream.reset_mock()
        app._elapsed = 2
        app._check_device_loss()

        recorder.restart_stream.assert_called_once()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_no_restart_storm_immediately_after_restart(
    mock_session, mock_rec
) -> None:
    """Negative control for a naive has_received_callback AND-gate.

    AudioRecorder.restart_stream() resets BOTH has_received_callback to
    False AND _last_callback_time to a real (non-masked) timestamp --
    unlike SystemAudioCapture, whose restart_stream() deliberately leaves
    _last_callback_time stale. A literal `stale < threshold and
    has_received_callback` gate, with no per-instance grace, would treat
    that reset has_received_callback as "not proven alive" on the very next
    tick and restart AGAIN immediately -- storming forever, since every
    restart just re-triggers the same condition. The per-instance
    _start_monotonic clock (also stamped fresh in restart_stream()) must
    give the freshly-restarted stream the same grace a genuine cold start
    gets, or this test fails (restart_stream called a second time).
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

        # Simulate the instant right after restart_stream() returned: fresh
        # warm-up clock, no callback proven yet, but seconds_since_last_
        # callback is also small/real (restart_stream stamps a real
        # timestamp, unlike SystemAudioCapture).
        recorder.has_received_callback = False
        recorder.seconds_since_last_callback = 0.05
        recorder.default_device_changed = False
        recorder._start_monotonic = time.monotonic()
        recorder.restart_stream.reset_mock()
        app._elapsed = 15  # a mid-session restart, not a fresh session start
        app._check_device_loss()

        recorder.restart_stream.assert_not_called()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_recovers_stale_recorder_past_warm_up_grace(
    mock_session, mock_rec
) -> None:
    """Companion to the restart-storm negative control: the grace only
    DELAYS recovery of a genuine post-restart death, it doesn't mask it
    forever -- once this instance's own warm-up window has elapsed with
    still no callback, it must still be recovered."""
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

        recorder.has_received_callback = False
        recorder.seconds_since_last_callback = 3.5  # itself past threshold too
        recorder.default_device_changed = False
        # Past the per-instance warm-up grace; session elapsed no longer
        # selects the threshold for a mid-session recorder.
        recorder._start_monotonic = time.monotonic() - 15.0
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        app._check_device_loss()

        recorder.restart_stream.assert_called_once()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_device_changed_restarts_regardless_of_callback_state(
    mock_session, mock_rec
) -> None:
    """default_device_changed must still trigger an unconditional restart --
    the has_received_callback gate only governs the staleness-detection
    path, not the (unrelated) device-change path."""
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

        recorder.has_received_callback = False  # would otherwise be graced
        recorder.seconds_since_last_callback = 0.0
        recorder.default_device_changed = True
        recorder._start_monotonic = time.monotonic()  # fresh -- irrelevant here
        recorder.restart_stream.reset_mock()
        app._elapsed = 15
        app._check_device_loss()

        recorder.restart_stream.assert_called_once()


# ---------------------------------------------------------------------------
# Launch flags: --mic-only / --sys-only (initial mute state)
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mic_only_flag_starts_sys_muted(mock_session, mock_rec, mock_sac) -> None:
    """--mic-only flag starts with sys audio muted and paused."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app(sys_muted=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING
        assert app._sys_muted is True
        assert app._mic_muted is False
        mock_sys.pause.assert_called_once()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_only_flag_starts_mic_muted(mock_session, mock_rec, mock_sac) -> None:
    """--sys-only flag starts with mic muted and paused."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_recorder = _mock_recorder()
    mock_rec.return_value = mock_recorder
    mock_session.return_value = MagicMock()

    async with _sys_app(mic_muted=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING
        assert app._mic_muted is True
        assert app._sys_muted is False
        mock_recorder.pause.assert_called_once()


# ---------------------------------------------------------------------------
# action_sys_focus
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_rebuilds_tap_and_writes_event(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """action_sys_focus(pid) drains, rebuilds, replaces recorders, writes event."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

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

        original_segment = app._current_segment
        app.action_sys_focus(1234)
        # The drain/wait/stop/rebuild/rebuild-recorders work now runs in a
        # worker thread — wait for it (and its on-loop completion) before
        # asserting the side effects.
        await pilot.app.workers.wait_for_complete()

        # Rebuild was called with the right focus_pid
        mock_rebuild.assert_called_once()
        _, kwargs = mock_rebuild.call_args
        assert kwargs["focus_pid"] == 1234

        # Segment bumped
        assert app._current_segment == original_segment + 1

        # Tap handle updated to the new one
        assert app._tap_handle is new_tap
        assert app._tap_handle.device_index == 33

        # sys_focus_pid updated
        assert app._sys_focus_pid == 1234

        # sys_source_changed event written
        event_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "sys_source_changed"
        ]
        assert len(event_calls) == 1
        event = event_calls[0][0][0]
        assert event["pid"] == 1234
        assert event["bundle_id"] == "us.zoom.xos"
        assert event["display_name"] == "Xos"
        assert event["source"] == "user"


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_none_returns_to_system_wide(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """action_sys_focus(None) rebuilds with focus cleared; event has pid: null."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    new_tap = MagicMock(device_index=5, tap_id=11, aggregate_id=21)
    mock_rebuild.return_value = new_tap
    mock_list.return_value = []

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Pre-set a focused PID so None is not a no-op
        app._sys_focus_pid = 1234

        app.action_sys_focus(None)
        await pilot.app.workers.wait_for_complete()

        # Rebuild called with focus_pid=None
        mock_rebuild.assert_called_once()
        _, kwargs = mock_rebuild.call_args
        assert kwargs["focus_pid"] is None

        # Event written with pid: None
        event_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "sys_source_changed"
        ]
        assert len(event_calls) == 1
        event = event_calls[0][0][0]
        assert event["pid"] is None
        assert event["source"] == "user"

        # _sys_focus_pid cleared
        assert app._sys_focus_pid is None


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_rebuild_failure_keeps_old_handle(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """On rebuild failure, recover on a FRESH segment (no truncation), no event."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session
    mock_list.return_value = []

    # rebuild returns the SAME handle object (failure case)
    mock_rebuild.side_effect = lambda current, focus_pid: current

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        original_segment = app._current_segment
        original_pid = app._sys_focus_pid
        session.append_event.reset_mock()

        app.action_sys_focus(9999)
        await pilot.app.workers.wait_for_complete()

        # Segment bumped to a FRESH file — recovery never reopens (truncates)
        # the current segment (F1).
        assert app._current_segment == original_segment + 1

        # _sys_focus_pid unchanged (still on the previous source)
        assert app._sys_focus_pid == original_pid

        # No sys_source_changed event
        event_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "sys_source_changed"
        ]
        assert len(event_calls) == 0

        # Error status set
        assert app._status_is_error is True
        assert "Sys focus failed" in app._status_message


@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_rebuild_exception_recovers_recorders(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild, mock_capture_rec
) -> None:
    """A raise from rebuild_system_tap is funneled into recovery, not raised (F5).

    Phase 5.1 (capture.py extraction) note: the recovery-path rebuild
    constructs its recorder via ``scarecrow.capture.AudioRecorder`` (the
    builder moved there); ``scarecrow.app.AudioRecorder`` still governs only
    ``_start_recording``'s initial recorder.
    """
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_capture_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session
    mock_list.return_value = []

    # rebuild RAISES (ctypes/CoreAudio error)
    mock_rebuild.side_effect = RuntimeError("CoreAudio tap rebuild failed")

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        original_segment = app._current_segment
        session.append_event.reset_mock()

        # Must NOT raise out of the callback
        app.action_sys_focus(9999)
        await pilot.app.workers.wait_for_complete()

        # Recovered on a fresh segment with recorders restarted (not left dead)
        assert app._current_segment == original_segment + 1
        assert app._audio_recorder is not None
        assert app._sys_capture is not None

        # Error surfaced, no success event
        assert app._status_is_error is True
        assert "Sys focus failed" in app._status_message
        event_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "sys_source_changed"
        ]
        assert len(event_calls) == 0


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_focus_no_op_when_pid_unchanged(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """Re-selecting the same target does not rebuild (no-op guard)."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_list.return_value = []

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Pre-set the same PID
        app._sys_focus_pid = 1234

        app.action_sys_focus(1234)

        # rebuild should NOT have been called
        mock_rebuild.assert_not_called()


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_returns_early_when_not_recording(
    mock_session, mock_rec, mock_sac, mock_rebuild
) -> None:
    """action_sys_focus does nothing when state is not RECORDING."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Force state back to IDLE to simulate non-recording condition.
        app._reactive_state = AppState.IDLE
        assert app.state is not AppState.RECORDING
        sentinel = app._sys_focus_pid
        app.action_sys_focus(1234)
        mock_rebuild.assert_not_called()
        assert app._sys_focus_pid == sentinel


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_returns_early_when_rotation_pending(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """action_sys_focus skips rebuild when a rotation is already in progress."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_list.return_value = []

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        original_pid = app._sys_focus_pid
        app._rotation_pending = True
        try:
            app.action_sys_focus(5678)
            mock_rebuild.assert_not_called()
            assert app._sys_focus_pid == original_pid
        finally:
            app._rotation_pending = False


@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_watcher_source_writes_fallback_event(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild
) -> None:
    """action_sys_focus(None, source='watcher') writes sys_source_fallback event."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    new_tap = MagicMock(device_index=42, tap_id=15, aggregate_id=25)
    mock_rebuild.return_value = new_tap
    mock_list.return_value = [
        AudioProcess(
            pid=1234,
            bundle_id="us.zoom.xos",
            display_name="Zoom",
            is_running_output=True,
            audio_object_id=101,
        )
    ]

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Simulate an active focus that the watcher is clearing
        app._sys_focus_pid = 1234

        app.action_sys_focus(None, source="watcher")
        await pilot.app.workers.wait_for_complete()

        # Event type must be sys_source_fallback (not sys_source_changed)
        event_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "sys_source_fallback"
        ]
        assert len(event_calls) == 1
        event = event_calls[0][0][0]
        assert event["source"] == "watcher"
        assert event["pid"] is None

        # Status message should reflect the watcher fallback form
        assert "sys is now system-wide" in app._status_message


@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.audio_tap.rebuild_system_tap")
@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_action_sys_focus_ordered_call_journal(
    mock_session, mock_rec, mock_sac, mock_list, mock_rebuild, mock_capture_rec
) -> None:
    """Pin action_sys_focus's real call order: drain sys, then mic (CR-6
    sys-before-mic ordering) -> look up the target process -> stop mic, then
    sys -> rebuild the Process Tap -> rebuild+restart mic -> rebuild+restart
    sys -> bump the segment counter -> append the sys_source_changed event.

    Drives the REAL ``_build_recorders_for_segment`` (not a stub) — see the
    module-level docstring on ``_journal_segment_bumps`` for why.

    Phase 5.1 (capture.py extraction) note: the rebuild's recorder now
    constructs via ``scarecrow.capture.AudioRecorder`` (the builder moved
    there), so the "rebuild-mic" journal entry is wired through that patch
    instead of ``scarecrow.app.AudioRecorder`` (which still governs only
    ``_start_recording``'s initial recorder).
    """
    journal: list[str] = []

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    new_tap = MagicMock(device_index=33, tap_id=10, aggregate_id=20)
    mock_rebuild.side_effect = _record_call_returning(journal, "rebuild-tap", new_tap)
    fake_process = AudioProcess(
        pid=1234,
        bundle_id="us.zoom.xos",
        display_name="Xos",
        is_running_output=True,
        audio_object_id=101,
    )
    mock_list.side_effect = _record_call_returning(
        journal, "lookup-bundle", [fake_process]
    )

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Journal only the ROTATION's own calls, not the initial start's.
        # B1.3/A1.3: action_sys_focus's boundary drain now calls
        # drain_buffer_with_energies() for BOTH sys and mic (A1.3 mirrored
        # B1.3's mic-only-with-drain_buffer() state) — journal the
        # actually-invoked method so this ordering pin tracks real
        # production behavior.
        app._sys_capture.drain_buffer_with_energies.side_effect = _record_call(
            journal, "drain-sys"
        )
        app._audio_recorder.drain_buffer_with_energies.side_effect = _record_call(
            journal, "drain-mic"
        )
        app._audio_recorder.stop.side_effect = _record_call(journal, "stop-mic")
        app._sys_capture.stop.side_effect = _record_call(journal, "stop-sys")

        new_mic = _mock_recorder()
        new_sys = _mock_sys_capture()
        mock_sac.reset_mock(return_value=True, side_effect=True)
        mock_capture_rec.side_effect = _record_call_returning(
            journal, "rebuild-mic", new_mic
        )
        mock_sac.side_effect = _record_call_returning(journal, "rebuild-sys", new_sys)
        new_mic.start.side_effect = _record_call(journal, "restart-mic")
        new_sys.start.side_effect = _record_call(journal, "restart-sys")

        session.append_event.side_effect = _record_call(journal, "append-event")

        with _journal_segment_bumps(app, journal):
            app.action_sys_focus(1234)
            await pilot.app.workers.wait_for_complete()

        assert journal == [
            "drain-sys",
            "drain-mic",
            "lookup-bundle",
            "stop-mic",
            "stop-sys",
            "rebuild-tap",
            "rebuild-mic",
            "restart-mic",
            "rebuild-sys",
            "restart-sys",
            "bump-segment",
            "append-event",
        ], journal


# ─ Sys focus watcher (Task 3.2) ─


@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_focus_watcher_falls_back_after_two_misses(
    mock_session, mock_rec, mock_sac, mock_list
) -> None:
    """Watcher fires fallback after 2 consecutive polls with the focused PID absent."""
    from scarecrow.config import Config

    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    # Return a list that does NOT contain pid=1234 on every call
    mock_list.return_value = [
        AudioProcess(
            pid=9999,
            bundle_id="com.other.app",
            display_name="Other",
            is_running_output=True,
            audio_object_id=101,
        ),
    ]

    fast_cfg = Config(SYS_FOCUS_WATCH_INTERVAL_SECONDS=0.05)
    async with _sys_app(cfg=fast_cfg).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        # Simulate active focus
        app._sys_focus_pid = 1234
        app._sys_focus_miss_count = 0

        # Spy on action_sys_focus BEFORE resuming the timer so we don't miss the call
        with patch.object(app, "action_sys_focus") as mock_action:
            app._sys_focus_watch_timer.resume()
            await pilot.pause(delay=0.25)  # ~5 ticks at 0.05s

        # Should have been called once with (None, source="watcher")
        watcher_calls = [
            c
            for c in mock_action.call_args_list
            if c.args == (None,) and c.kwargs.get("source") == "watcher"
        ]
        assert len(watcher_calls) >= 1, (
            f"Expected ≥1 watcher call, got: {mock_action.call_args_list}"
        )


@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_focus_watcher_recovers_from_transient_miss(
    mock_session, mock_rec, mock_sac, mock_list
) -> None:
    """A single missing-PID poll followed by recovery does NOT fire the fallback."""
    from scarecrow.config import Config

    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    target = AudioProcess(
        pid=1234,
        bundle_id="us.zoom.xos",
        display_name="Xos",
        is_running_output=True,
        audio_object_id=101,
    )
    other = AudioProcess(
        pid=9999,
        bundle_id="com.other.app",
        display_name="Other",
        is_running_output=True,
        audio_object_id=202,
    )

    # Pattern: miss, hit, miss, hit, hit, hit, ... never two misses in a row.
    poll_index = {"i": 0}

    def _polls(*_args, **_kwargs):
        seq = [[other], [target, other], [other], [target, other], [target, other]]
        idx = poll_index["i"]
        poll_index["i"] += 1
        return seq[idx] if idx < len(seq) else [target, other]

    mock_list.side_effect = _polls

    fast_cfg = Config(SYS_FOCUS_WATCH_INTERVAL_SECONDS=0.05)
    async with _sys_app(cfg=fast_cfg).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._sys_focus_pid = 1234
        app._sys_focus_miss_count = 0

        with patch.object(app, "action_sys_focus") as mock_action:
            app._sys_focus_watch_timer.resume()
            await pilot.pause(delay=0.25)  # ~5 ticks

        watcher_calls = [
            c
            for c in mock_action.call_args_list
            if c.args == (None,) and c.kwargs.get("source") == "watcher"
        ]
        assert len(watcher_calls) == 0, (
            f"Did not expect watcher fallback, got: {mock_action.call_args_list}"
        )


# ---------------------------------------------------------------------------
# _poll_sys_focus() — defensive self-pause when _sys_capture becomes None
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap.list_audio_processes")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_poll_sys_focus_self_pauses_when_sys_capture_none(
    mock_session, mock_rec, mock_sac, mock_list
) -> None:
    """_poll_sys_focus() must pause itself when _sys_capture becomes None mid-poll.

    Covers the defensive branch added to handle cleanup paths that bypass
    action_sys_focus (e.g. a stop() that sets _sys_capture = None).
    Without the guard, the timer keeps firing uselessly after audio teardown.
    """
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_list.return_value = []

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Establish a focus state then null out _sys_capture externally
        app._sys_focus_pid = 1234
        app._sys_capture = None

        # Call the poll method directly
        with patch.object(app._sys_focus_watch_timer, "pause") as mock_pause:
            app._poll_sys_focus()

        # Timer must have been paused and miss count reset
        mock_pause.assert_called_once()
        assert app._sys_focus_miss_count == 0
        # list_audio_processes must NOT have been called (early return)
        mock_list.assert_not_called()


# ---------------------------------------------------------------------------
# Menu refresh: PortAudio device table is stale after a hot-unplug (Task 11)
# Opening the audio menu must cycle PortAudio when the live CoreAudio device
# count changes, so the input menu lists live devices, not zombie indices.
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_menu_refreshes_portaudio_on_device_count_change(
    mock_session, mock_rec
) -> None:
    """A drop in the CoreAudio device count triggers a one-time PortAudio cycle.

    Regression: PortAudio caches its device list at init, so after a Bluetooth
    disconnect the Ctrl+V input menu kept showing the dead device and the
    selected mic never registered audio.
    """
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []  # nothing to re-resolve

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]  # baseline: 4 devices at record start
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING
            assert app._ca_device_count == 4

            seg_before = app._current_segment
            mock_sd._terminate.reset_mock()
            mock_sd._initialize.reset_mock()

            # Bluetooth disconnect: live device count drops 4 → 3.
            mock_ids.return_value = [1, 2, 3]
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True
            # The refresh (recorder stop, PortAudio cycle, rebuild) now runs in
            # a worker thread — wait for it (and its on-loop completion) before
            # asserting the side effects.
            await pilot.app.workers.wait_for_complete()
            mock_sd._terminate.assert_called_once()
            mock_sd._initialize.assert_called_once()
            assert app._ca_device_count == 3
            assert app._current_segment == seg_before + 1


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_menu_no_refresh_when_device_count_unchanged(
    mock_session, mock_rec
) -> None:
    """No PortAudio cycle when the topology is unchanged — menu open stays cheap."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            assert app._ca_device_count == 4

            seg_before = app._current_segment
            mock_sd._terminate.reset_mock()

            # Same device set — nothing should happen.
            refreshed = app._sync_audio_devices_if_stale()
            # No worker is dispatched in the not-stale branch, but wait anyway
            # for consistency with the other refresh tests in this group.
            await pilot.app.workers.wait_for_complete()

            assert refreshed is False
            mock_sd._terminate.assert_not_called()
            assert app._current_segment == seg_before


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_refresh_repins_mic_by_name_after_renumber(
    mock_session, mock_rec
) -> None:
    """A pinned mic is re-resolved by name when a cycle renumbers indices."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()

    def _query(index=None):
        # Before/after the cycle the mic "Built-in" lives at a different index.
        table = [
            {"name": "Aggregate", "max_input_channels": 2},
            {"name": "Built-in", "max_input_channels": 1},
        ]
        if index is None:
            return table
        # The pre-cycle pinned index 3 maps to "Built-in" (old table).
        return {"name": "Built-in", "max_input_channels": 1}

    mock_sd.query_devices.side_effect = _query

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app._mic_device_id = 3  # user had pinned "Built-in" at old index 3

            mock_ids.return_value = [1, 2, 3]  # topology changed
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True
            # The refresh (recorder stop, PortAudio cycle, re-resolve, rebuild)
            # now runs in a worker thread — wait for it (and its on-loop
            # completion) before asserting the side effects.
            await pilot.app.workers.wait_for_complete()
            # "Built-in" is at index 1 in the post-cycle table.
            assert app._mic_device_id == 1


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_refresh_rebuilds_sys_capture_with_reresolved_tap_index(
    mock_session, mock_rec, mock_sac
) -> None:
    """The sys-capture rebuild after a PortAudio cycle must use the freshly
    re-resolved tap index, not the stale pre-cycle ``tap_handle.device_index``.

    Regression: ``_blocking()`` re-resolved the tap's new index via
    ``find_tap_index()`` but still passed the (unmodified) ``tap_handle``
    into ``_build_recorders_for_segment()``, which read
    ``tap_handle.device_index`` — the stale value, since that attribute is
    only overwritten later in ``_done()``, after the rebuild already ran.
    That mismatch is exactly what produced ``PortAudioError: Error querying
    device 8`` in the field: the old index no longer existed post-cycle.
    """
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []  # find_tap_index is mocked directly below

    # Tap starts pinned at the stale index (8) — mirrors the real crash log.
    stale_tap_handle = MagicMock(device_index=8, tap_id=1, aggregate_id=2)

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.object(devices, "find_tap_index", return_value=5),
    ):
        mock_ids.return_value = [1, 2, 3, 4]  # baseline: 4 devices at record start
        async with _sys_app(tap_handle=stale_tap_handle).run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING
            assert app._tap_handle.device_index == 8

            # Ignore the SystemAudioCapture() call made by the initial
            # start_recording() build — only the refresh rebuild matters here.
            mock_sac.reset_mock()
            mock_sac.return_value = mock_sys

            mock_ids.return_value = [1, 2, 3]  # topology changed (BT unplug)
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True
            await pilot.app.workers.wait_for_complete()

            # The rebuild must have used the RE-RESOLVED index (5), not the
            # stale tap_handle.device_index (8) that was still in place when
            # _build_recorders_for_segment() ran.
            mock_sac.assert_called_once()
            _, kwargs = mock_sac.call_args
            assert kwargs["device"] == 5, (
                f"Expected re-resolved device=5, got: {mock_sac.call_args}"
            )
            assert app._sys_capture is not None


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_refresh_clears_maturity_clock_for_fresh_sys_capture(
    mock_session, mock_rec, mock_sac
) -> None:
    """A device-refresh rebuild installs a FRESH sys capture, so its maturity
    clock (``_sys_capture_alive_since``) must be nulled at the install site —
    otherwise the fresh instance inherits the OLD instance's matured timestamp
    and the very first alive tick wrongly zeroes the recovery give-up budget.

    Regression (2026-07-23 review, Finding 1): a topology change *mid recovery
    storm* rebuilds the capture. If the stale, already-matured
    ``_sys_capture_alive_since`` survives the swap, ``_check_sys_capture_loss``
    sees ``now - alive_since >= _RECOVERY_STABLE_SECONDS`` on the fresh
    instance's very first tick and resets ``_sys_capture_recovery_failures`` to
    0 — re-arming a recovery loop the give-up backstop had been counting down,
    the same never-give-up failure mode the flap-aware reset was added to stop.
    The fix nulls the clock alongside the instance assignment so the fresh
    capture must earn a full sustained alive-run before its budget resets.
    """
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []  # find_tap_index is mocked directly

    tap_handle = MagicMock(device_index=8, tap_id=1, aggregate_id=2)

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.object(devices, "find_tap_index", return_value=5),
    ):
        mock_ids.return_value = [1, 2, 3, 4]  # baseline: 4 devices at record start
        async with _sys_app(tap_handle=tap_handle).run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # Simulate a recovery storm in flight: the give-up budget is partly
            # consumed (2 of 3), and the OLD instance's maturity clock is a
            # stale, already-matured leftover about to be carried across the
            # rebuild. Only a genuine sustained alive-run should reset the
            # budget — a rebuilt instance must not inherit that maturity.
            app._sys_capture_recovery_failing = True
            app._sys_capture_recovery_failures = 2
            app._sys_capture_alive_since = time.monotonic() - (
                app._RECOVERY_STABLE_SECONDS + 5.0
            )

            # Topology change -> device refresh -> rebuild installs a fresh
            # capture (mock_sys) in the _done() callback.
            mock_ids.return_value = [1, 2, 3]  # BT unplug: topology changed
            assert app._sync_audio_devices_if_stale() is True
            await pilot.app.workers.wait_for_complete()

            # Invariant: the fresh instance must NOT carry a matured clock. It is
            # either cleared (None) or, if a watchdog tick already ran, freshly
            # restarted (< the stable window) — never still matured.
            ais = app._sys_capture_alive_since
            assert (
                ais is None or (time.monotonic() - ais) < app._RECOVERY_STABLE_SECONDS
            )

            # Behavioral consequence: a single alive tick on the fresh instance
            # must NOT reset the give-up budget — it only STARTS a new clock.
            # (Pre-fix, the inherited matured clock zeroed failures here.)
            app._check_sys_capture_loss()
            assert app._sys_capture_recovery_failures == 2
            assert app._sys_capture_recovery_failing is True


@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sync_audio_devices_if_stale_ordered_call_journal(
    mock_session, mock_rec, mock_sac, mock_capture_rec
) -> None:
    """Pin the refresh's real call order: drain sys, then mic (A.2 adds the
    sys-side drain+submit ahead of the pre-existing mic drain-and-discard) ->
    record the intentional gap start -> stop (mic, then sys) -> cycle
    PortAudio -> re-resolve indices (tap, then mic) -> rebuild+restart mic ->
    rebuild+restart sys -> append the transcript event -> bump the segment
    counter -> record the gap end.

    Drives the REAL ``_build_recorders_for_segment`` (not a stub) — a
    stubbed builder previously hid the 2026-07-17 regression where the
    rebuild used the stale, pre-cycle tap index instead of the freshly
    re-resolved one (see HISTORY.md and
    test_refresh_rebuilds_sys_capture_with_reresolved_tap_index above). A
    reordering that rebuilds recorders before the indices are re-resolved
    must fail this test.

    Phase 5.1 (capture.py extraction) note: the rebuild's recorder now
    constructs via ``scarecrow.capture.AudioRecorder`` (the builder moved
    there), so the "rebuild-mic" journal entry is wired through that patch
    instead of ``scarecrow.app.AudioRecorder`` (which still governs only
    ``_start_recording``'s initial recorder).
    """
    journal: list[str] = []

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    mock_sd = MagicMock()

    def _query_devices(index=None):
        if index is None:
            return []
        return {"name": "Built-in", "max_input_channels": 1}

    mock_sd.query_devices.side_effect = _query_devices
    mock_sd._terminate.side_effect = _record_call(journal, "cycle-terminate")
    mock_sd._initialize.side_effect = _record_call(journal, "cycle-initialize")

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.object(
            devices,
            "find_tap_index",
            side_effect=_record_call_returning(journal, "re-resolve-tap", 5),
        ),
        patch.object(
            devices,
            "find_input_index_by_name",
            side_effect=_record_call_returning(journal, "re-resolve-mic", 7),
        ),
    ):
        mock_ids.return_value = [1, 2, 3, 4]  # baseline: 4 devices at record start
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING
            assert app._ca_device_count == 4

            app._mic_device_id = 3  # pinned mic, resolvable via device_name

            # Journal only the REFRESH's own calls, not the initial start's.
            # A.2: sys's drain_to_silence returns None here (default mock),
            # so _drain_sys_gate_and_submit early-returns without a submit —
            # only the call itself is journaled.
            app._sys_capture.drain_to_silence.side_effect = _record_call(
                journal, "drain-sys"
            )
            app._audio_recorder.drain_to_silence.side_effect = _record_call(
                journal, "drain-mic"
            )
            app._audio_recorder.stop.side_effect = _record_call(journal, "stop-mic")
            app._sys_capture.stop.side_effect = _record_call(journal, "stop-sys")

            new_mic = _mock_recorder()
            new_sys = _mock_sys_capture()
            mock_sac.reset_mock(return_value=True, side_effect=True)
            mock_capture_rec.side_effect = _record_call_returning(
                journal, "rebuild-mic", new_mic
            )
            mock_sac.side_effect = _record_call_returning(
                journal, "rebuild-sys", new_sys
            )
            new_mic.start.side_effect = _record_call(journal, "restart-mic")
            new_sys.start.side_effect = _record_call(journal, "restart-sys")

            session.append_event.side_effect = _record_call(journal, "append-event")

            mock_ids.return_value = [1, 2, 3]  # topology changed -> stale

            with _journal_segment_bumps(app, journal):
                refreshed = app._sync_audio_devices_if_stale()
                await pilot.app.workers.wait_for_complete()

            assert refreshed is True
            assert journal == [
                "drain-sys",
                "drain-mic",
                "append-event",
                "stop-mic",
                "stop-sys",
                "cycle-terminate",
                "cycle-initialize",
                "re-resolve-tap",
                "re-resolve-mic",
                "rebuild-mic",
                "restart-mic",
                "rebuild-sys",
                "restart-sys",
                "append-event",
                "bump-segment",
                "append-event",
            ], journal

            gap_events = [
                call_args.args[0]
                for call_args in session.append_event.call_args_list
                if call_args.args
                and call_args.args[0].get("type") == "device_switch_gap"
            ]
            assert [event["phase"] for event in gap_events] == ["start", "end"]
            assert gap_events[0]["gap_id"] == gap_events[1]["gap_id"]
            assert gap_events[1]["outcome"] == "completed"


# ---------------------------------------------------------------------------
# _sync_audio_devices_if_stale() — A.2 sys-only drain+submit at the device-
# refresh teardown boundary (PM-2, INV-6). Regression: the refresh boundary
# used to never drain sys at all — any speech buffered in _sys_capture's VAD
# accumulator at the moment of a topology change was silently discarded when
# old_sys_capture was replaced. Ported (sys-side only) from the parked
# "2a-boundary-drain-parity" patch, adapted from that patch's drain_buffer
# hard-drain to _soft_drain_sys's drain_to_silence + speech-ratio gate — 2a
# drained BOTH mic and sys and failed owner hardware Check 1 on 2026-07-18
# (duplicate speech on both channels on return to Mac speakers); A.2 narrows
# to sys only, so the mic-side tests from that patch are deliberately NOT
# ported here.
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sync_audio_devices_if_stale_submits_drained_sys_audio(
    mock_session, mock_rec, mock_sac
) -> None:
    """A.2 trap: the refresh boundary must SUBMIT the drained sys buffer
    (via ``BatchCoordinator.drain_sys_before_teardown``), not merely call
    ``drain_to_silence`` and discard the result — and not skip sys entirely.

    Negative control: reverting ``_sync_audio_devices_if_stale`` to drop the
    sys drain call added by A.2 makes ``submit_spy`` see zero calls, failing
    this test.
    """
    mock_rec.return_value = _mock_recorder()  # mic buffer empty (default None)
    mock_sys = _mock_sys_capture()
    # Left at the _mock_sys_capture() default (None) until AFTER the initial
    # pause below — the 150ms VAD poll (VAD_POLL_INTERVAL_MS) fires during
    # that 0.3s window and would otherwise drain+submit this same canned
    # tuple itself (via the coordinator's real, not-yet-spied submit()),
    # racing this test's own drain on the sys future slot.
    drained_audio = np.ones(4000, dtype=np.float32)
    mock_sac.return_value = mock_sys
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # Arm the drain now, only just before exercising the refresh —
            # see the comment above for why this can't be set up-front.
            # Energies well above the (silence_threshold * 0.5) speech-gate
            # floor, so the speech-ratio gate in _drain_sys_gate_and_submit
            # passes.
            mock_sys.drain_to_silence.return_value = (drained_audio, [1.0, 1.0, 1.0])

            submit_spy = MagicMock(return_value=True)
            app._batch.submit = submit_spy  # type: ignore[method-assign]
            # A.2's warning goes through the coordinator's OWN bindings
            # (BatchCoordinatorBindings.on_warning), captured at __init__
            # time — reassigning app._warn_transcript post-construction
            # would NOT be seen here (see BatchCoordinatorBindings'
            # docstring "footgun" note; test_app_shutdown.py's on_warning
            # tests patch the same way).
            warn_spy = MagicMock()
            app._batch._bindings.on_warning = warn_spy  # type: ignore[method-assign]

            mock_ids.return_value = [1, 2, 3]  # topology changed -> stale
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True

            # Submission happens synchronously on-loop before the off-loop
            # teardown worker runs.
            submit_spy.assert_called_once()
            args, _kwargs = submit_spy.call_args
            assert args[0] == "sys"
            assert args[1] is drained_audio, (
                "The drained sys buffer must be the exact object submitted "
                "for transcription — a reverted A.2 never drains/submits "
                "sys at this boundary at all."
            )
            warn_spy.assert_not_called()

            await pilot.app.workers.wait_for_complete()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sync_audio_devices_if_stale_surfaces_drop_on_busy_sys(
    mock_session, mock_rec, mock_sac
) -> None:
    """INV-6 (sys half): when the sys worker slot is busy at the device-
    refresh boundary, the drop must be surfaced via ``_warn_transcript``
    instead of silently vanishing when ``old_sys_capture`` is torn down —
    and the busy buffer must NOT be submitted.

    Negative control: reverting A.2's sys drain call means sys is never
    even inspected at this boundary, so ``warn_spy`` sees zero calls and
    this test fails.
    """
    mock_rec.return_value = _mock_recorder()  # mic buffer empty (default None)
    mock_sys = _mock_sys_capture()
    mock_sys.buffer_seconds = 1.7
    mock_sac.return_value = mock_sys
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # A real, never-resolved Future pinned to the sys slot — mirrors
            # a batch that is still transcribing.
            pending = Future()
            app._batch._sys_future = pending
            app._batch._batch_futures.add(pending)

            submit_spy = MagicMock(return_value=True)
            app._batch.submit = submit_spy  # type: ignore[method-assign]
            # See the sibling test above for why this patches the
            # coordinator's own bindings rather than app._warn_transcript.
            warn_spy = MagicMock()
            app._batch._bindings.on_warning = warn_spy  # type: ignore[method-assign]
            # The 150ms VAD poll has already been calling drain_to_silence
            # (harmlessly returning None) during the pause above — reset so
            # the assertion below reflects only this call.
            mock_sys.drain_to_silence.reset_mock()

            mock_ids.return_value = [1, 2, 3]
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True

            submit_spy.assert_not_called()
            warn_spy.assert_called_once()
            (message,), kwargs = warn_spy.call_args
            assert "1.7" in message and "system" in message.lower(), message
            # Same coalesce key as the free-slot residual path so both
            # device-refresh drop variants fold into one line (D-a UI fix).
            assert kwargs.get("dedup_key") == "sys-drop-refresh", kwargs
            # The busy branch must not have attempted drain_to_silence — the
            # slot is busy, so there is nothing to gate/submit; the buffer
            # is left in place (the old capture is discarded moments later
            # by refresh_devices regardless).
            mock_sys.drain_to_silence.assert_not_called()

            await pilot.app.workers.wait_for_complete()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sync_audio_devices_if_stale_surfaces_residual_speech_on_free_sys(
    mock_session, mock_rec, mock_sac
) -> None:
    """INV-6 (sys half, free-slot residual): when the sys slot is FREE at the
    device-refresh boundary but ``drain_to_silence`` returns None — an
    in-progress far-end utterance with no silence boundary yet — the buffered
    tail about to die with ``old_sys_capture`` must be SURFACED via
    ``on_warning`` (not silently swallowed), and nothing must be submitted
    (recovering it would require hard-draining past the speech-ratio gate,
    which PM-8 forbids — an owner call pinned to D-a).

    The discriminator is the post-drain ``buffer_seconds``: a residual at or
    above ``SYS_VAD_MIN_BUFFER_SECONDS`` is continuous above-threshold speech
    (near-silence would have formed its own boundary and been gate-dropped to
    a sub-floor remnant instead).

    Negative control: reverting A.2's residual-surfacing block makes
    ``warn_spy`` see zero calls, failing this test. Sibling
    ``..._submits_drained_sys_audio`` (residual 0.0) guards the inverse — no
    spurious warn when the buffer was fully drained.
    """
    mock_rec.return_value = _mock_recorder()  # mic buffer empty (default None)
    mock_sys = _mock_sys_capture()
    # >= SYS_VAD_MIN_BUFFER_SECONDS (2.0): continuous in-progress speech left
    # buffered after a boundary-less drain.
    mock_sys.buffer_seconds = 3.4
    mock_sac.return_value = mock_sys
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # No silence boundary to transcribe on -> drain yields nothing,
            # so the gate submits nothing and the buffer stays put.
            mock_sys.drain_to_silence.return_value = None

            submit_spy = MagicMock(return_value=True)
            app._batch.submit = submit_spy  # type: ignore[method-assign]
            # See sibling tests for why this patches the coordinator's own
            # bindings rather than app._warn_transcript.
            warn_spy = MagicMock()
            app._batch._bindings.on_warning = warn_spy  # type: ignore[method-assign]

            mock_ids.return_value = [1, 2, 3]  # topology changed -> stale
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True

            # Nothing submittable (no boundary), but the drop is surfaced.
            submit_spy.assert_not_called()
            warn_spy.assert_called_once()
            (message,), kwargs = warn_spy.call_args
            assert "3.4" in message and "system" in message.lower(), message
            # Coalesce key so repeated device-refresh drops fold into one
            # (×N) overlay line instead of stacking (D-a UI-clutter fix).
            assert kwargs.get("dedup_key") == "sys-drop-refresh", kwargs

            await pilot.app.workers.wait_for_complete()


# ---------------------------------------------------------------------------
# _switch_input_device() — functional device-id verification
# ---------------------------------------------------------------------------


@patch("scarecrow.devices.AudioRecorder")
@patch("scarecrow.devices.start_input_device", return_value=3)
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_opens_requested_device_id(
    mock_session, mock_rec, mock_start_input, mock_switch_rec
) -> None:
    """The constructor receives the request, but app state records the opened id.

    Regression guard: asserting only ``app._mic_device_id`` afterwards would
    pass even if the wrong device were physically opened, since that field
    is set independently of the ``AudioRecorder(device=...)`` call — this
    inspects the actual constructor call instead.

    Two DISTINCT ``AudioRecorder`` bindings are patched: the initial
    recorder is built by ``_build_recorders_for_segment`` (still in app.py,
    using ``scarecrow.app.AudioRecorder``), while the switch's replacement
    recorder is built by ``devices.switch_input_device`` (using its own
    ``scarecrow.devices.AudioRecorder`` import) — Phase 4 moved that
    construction out of app.py.
    """
    initial_recorder = _mock_recorder()
    initial_recorder._opened_device_id = 2
    mock_rec.return_value = initial_recorder
    session = MagicMock()
    session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session.return_value = session

    with patch("sounddevice.query_devices", return_value={"name": "USB Mic"}):
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING
            assert app._audio_recorder is initial_recorder

            requested_device_id = 7
            new_recorder = _mock_recorder()
            mock_switch_rec.return_value = new_recorder

            app._switch_input_device(requested_device_id)
            await pilot.app.workers.wait_for_complete()

            # The NEW recorder must have been constructed with the exact
            # requested device id — not the old one, not a default.
            mock_switch_rec.assert_called_once()
            _, kwargs = mock_switch_rec.call_args
            assert kwargs["device"] == requested_device_id, (
                f"Expected device={requested_device_id}, "
                f"got: {mock_switch_rec.call_args}"
            )
            mock_start_input.assert_called_once_with(
                new_recorder,
                mic_muted=False,
                device_id=requested_device_id,
                device_name="USB Mic",
            )
            assert app._audio_recorder is new_recorder
            assert app._mic_device_id == 3
            changed = [
                call_args.args[0]
                for call_args in session.append_event.call_args_list
                if call_args.args
                and call_args.args[0].get("type") == "input_device_changed"
            ]
            assert changed[-1]["device_id"] == 3


@patch("scarecrow.devices.AudioRecorder")
@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_closes_streams_before_aec_and_marks_gap(
    mock_session_cls, mock_app_rec, mock_aec_cls, mock_device_rec
) -> None:
    """Manual input switching leaves no raw stream open during AEC rebuild."""
    journal: list[str] = []
    old_recorder = _mock_recorder()
    old_recorder._opened_device_id = 1
    old_recorder.stop.side_effect = _record_call(journal, "stop-old-mic")
    mock_app_rec.return_value = old_recorder

    session = MagicMock()
    session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session_cls.return_value = session

    startup_aec = _vc_ok_aec()
    fresh_aec = _vc_ok_aec()
    mock_aec_cls.return_value = startup_aec
    new_recorder = _mock_recorder()
    mock_device_rec.return_value = new_recorder

    def _start_input(*_args, **_kwargs):
        journal.append("start-new-mic")
        return 2

    with (
        patch("sounddevice.query_devices", return_value={"name": "USB Mic"}),
        patch(
            "scarecrow.devices.start_input_device",
            side_effect=_start_input,
        ),
    ):
        async with _app(with_transcriber=True).run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            app._start_recording()
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING

            old_aec = _vc_ok_aec()
            old_aec.stop.side_effect = _record_call(journal, "stop-old-aec")
            app._aec_capture = old_aec
            app._audio_recorder = old_recorder
            app._rotation_pending = False

            def _construct_fresh_aec(*_args, **_kwargs):
                journal.append("construct-aec")
                fresh_aec.start.side_effect = _record_call(journal, "start-aec")
                return fresh_aec

            mock_aec_cls.side_effect = _construct_fresh_aec
            session.append_event.reset_mock()
            _install_sync_teardown(app)

            app._switch_input_device(2)

            assert journal == [
                "stop-old-mic",
                "stop-old-aec",
                "construct-aec",
                "start-aec",
                "start-new-mic",
            ], journal
            assert journal.index("start-aec") < journal.index("start-new-mic")

            gap_events = [
                call_args.args[0]
                for call_args in session.append_event.call_args_list
                if call_args.args
                and call_args.args[0].get("type") == "device_switch_gap"
            ]
            assert [event["phase"] for event in gap_events] == ["start", "end"]
            assert gap_events[0]["gap_id"] == gap_events[1]["gap_id"]
            assert gap_events[1]["outcome"] == "completed"


@patch("scarecrow.devices.AudioRecorder")
@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_stops_old_aec_when_replacement_construction_fails(
    mock_session_cls, mock_app_rec, mock_aec_cls, mock_device_rec
) -> None:
    """A failed replacement constructor cannot orphan the old AEC stream."""
    old_recorder = _mock_recorder()
    old_recorder._opened_device_id = 1
    mock_app_rec.return_value = old_recorder
    mock_session_cls.return_value = MagicMock(
        audio_path_for_segment=MagicMock(return_value=Path("/tmp/switch-seg.wav"))
    )
    startup_aec = _vc_ok_aec()
    mock_aec_cls.return_value = startup_aec
    mock_device_rec.side_effect = OSError("replacement device unavailable")

    with patch("sounddevice.query_devices", return_value={"name": "USB Mic"}):
        async with _app(with_transcriber=True).run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            app._start_recording()
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING

            old_aec = _vc_ok_aec()
            app._aec_capture = old_aec
            app._audio_recorder = old_recorder
            session = app._session
            assert session is not None
            session.append_event.reset_mock()
            app._rotation_pending = False
            _install_sync_teardown(app)

            app._switch_input_device(2)

            old_aec.stop.assert_called_once()
            gap_events = [
                call_args.args[0]
                for call_args in session.append_event.call_args_list
                if call_args.args
                and call_args.args[0].get("type") == "device_switch_gap"
            ]
            assert [event["phase"] for event in gap_events] == ["start", "end"]
            assert gap_events[1]["outcome"] == "error"


@patch("scarecrow.devices.AudioRecorder")
@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_aborts_aggregate_creation_when_old_aec_stop_fails(
    mock_session_cls, mock_app_rec, mock_aec_cls, mock_device_rec
) -> None:
    """A failed old-AEC teardown cannot reach fresh aggregate creation."""
    old_recorder = _mock_recorder()
    old_recorder._opened_device_id = 1
    mock_app_rec.return_value = old_recorder
    mock_session_cls.return_value = MagicMock(
        audio_path_for_segment=MagicMock(return_value=Path("/tmp/switch-seg.wav"))
    )
    startup_aec = _vc_ok_aec()
    mock_aec_cls.return_value = startup_aec
    old_aec = _vc_ok_aec()
    old_aec.stop.side_effect = RuntimeError("aggregate stream still open")

    with (
        patch.object(ScarecrowApp, "_build_fresh_aec") as build_fresh_aec,
        patch("sounddevice.query_devices", return_value={"name": "USB Mic"}),
    ):
        async with _app(with_transcriber=True).run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            app._start_recording()
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING
            build_fresh_aec.reset_mock()

            app._aec_capture = old_aec
            app._audio_recorder = old_recorder
            app._rotation_pending = False
            session = app._session
            assert session is not None
            session.append_event.reset_mock()
            _install_sync_teardown(app)

            app._switch_input_device(2)

    build_fresh_aec.assert_not_called()
    old_aec.stop.assert_called_once()
    gap_events = [
        call_args.args[0]
        for call_args in session.append_event.call_args_list
        if call_args.args and call_args.args[0].get("type") == "device_switch_gap"
    ]
    assert [event["phase"] for event in gap_events] == ["start", "end"]
    assert gap_events[1]["outcome"] == "error"


@patch("scarecrow.devices.AudioRecorder")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_intentionally_discards_drained_audio(
    mock_session, mock_rec, mock_switch_rec
) -> None:
    """The pre-teardown ``drain_to_silence()`` call in ``_switch_input_device``
    must NOT submit its result for transcription — the discard is deliberate.

    Regression context (PM-2): the parked "2a-boundary-drain-parity" patch
    submitted drained mic audio at a rebuild boundary and failed owner
    hardware Check-1 on 2026-07-18 (duplicate speech on both channels on
    return to Mac speakers), root-caused to the mic side. This pins the
    current, intentional discard so a future change can't silently start
    submitting that buffer again.

    Negative control: wiring the drained result into ``self._batch.submit``
    right after the ``drain_to_silence()`` call at app.py:3066 would make
    ``submit_spy`` see a call and fail this test.
    """
    initial_recorder = _mock_recorder()
    initial_recorder._opened_device_id = 2
    drained_audio = np.ones(4000, dtype=np.float32)
    initial_recorder.drain_to_silence.return_value = (
        drained_audio,
        [1.0, 1.0, 1.0],
    )
    mock_rec.return_value = initial_recorder
    session = MagicMock()
    session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session.return_value = session

    with patch("sounddevice.query_devices", return_value={"name": "USB Mic"}):
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING
            assert app._audio_recorder is initial_recorder

            submit_spy = MagicMock(return_value=True)
            app._batch.submit = submit_spy  # type: ignore[method-assign]

            new_recorder = _mock_recorder()
            mock_switch_rec.return_value = new_recorder

            app._switch_input_device(7)
            await pilot.app.workers.wait_for_complete()

            # The switch's own drain call is bare (no args) — distinct from
            # the periodic VAD-poll drains (``max_buffer_seconds=30``) that
            # also fire during the pilot pauses above.
            assert call() in initial_recorder.drain_to_silence.call_args_list
            submit_spy.assert_not_called()


# ---------------------------------------------------------------------------
# _snapshot_device_topology() — success + exception/None-fallback branch (CV-4)
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_snapshot_device_topology_success_and_exception_fallback(
    mock_session, mock_rec
) -> None:
    """Records the live CoreAudio count AND the (self-excluded) UID set on
    success, and falls back to None for BOTH (rather than raising or leaving a
    stale value) when enumeration fails.

    CV-4: _ca_device_count and _ca_device_uids advance and reset in lockstep —
    the UID baseline is not left stale on an enumeration failure.
    """
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    # sys_audio=False → no AEC → no self-aggregate to exclude → the UID baseline
    # is exactly the resolved device UID set.
    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        with (
            patch("scarecrow._coreaudio.list_device_ids", return_value=[1, 2, 3]),
            patch(
                "scarecrow._coreaudio.get_string_property",
                side_effect=lambda dev_id, _sel: f"uid-{dev_id}",
            ),
        ):
            app._snapshot_device_topology()
        assert app._ca_device_count == 3
        assert app._ca_device_uids == frozenset({"uid-1", "uid-2", "uid-3"})

        # Exception branch: BOTH count and uids reset to None (paired), so the
        # next staleness tick re-bootstraps rather than trusting a stale UID set.
        with patch(
            "scarecrow._coreaudio.list_device_ids",
            side_effect=OSError("CoreAudio enumeration failed"),
        ):
            app._snapshot_device_topology()
        assert app._ca_device_count is None
        assert app._ca_device_uids is None


def test_self_owned_audio_uids_are_removed_from_topology_baseline() -> None:
    """Reminted Scarecrow virtual devices do not change the external count."""
    app = _app()
    topology = devices.DeviceTopology(
        count=3,
        uids=frozenset(
            {
                "uid-mic",
                "com.scarecrow.mictap-first",
                "com.scarecrow.tap-interim",
            }
        ),
    )

    assert app._external_device_count(topology) == 1
    assert app._self_excluded_uids(topology, None) == frozenset({"uid-mic"})

    fallback_topology = devices.DeviceTopology(
        count=2,
        uids=frozenset({"uid-mic", "id:171"}),
    )
    assert app._external_device_count(fallback_topology, self_device_id=171) == 1
    assert app._self_excluded_uids(
        fallback_topology, None, self_device_id=171
    ) == frozenset({"uid-mic"})


# ---------------------------------------------------------------------------
# Same-count UID SWAP detection (B.3 / INV-6) + AEC self-churn anti-loop (CR-1)
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_same_count_uid_swap_triggers_refresh(
    mock_session, mock_rec, mock_sac
) -> None:
    """A same-LENGTH device swap ([1,2,3] → [1,2,4]: count unchanged, but a
    distinct UID appears) must trigger a refresh.

    Written to FAIL against the pre-fix count-only comparison: 3 == 3 would
    return False (no refresh). It only passes once the UID-set comparison
    (B.3) is in place, so it genuinely exercises the new logic rather than
    something the count check already caught (INV-6: a topology change must
    surface, never be silently swallowed).
    """
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []  # find_tap_index is patched directly

    tap_handle = MagicMock(device_index=8, tap_id=1, aggregate_id=2)

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch(
            "scarecrow._coreaudio.get_string_property",
            side_effect=lambda dev_id, _sel: f"uid-{dev_id}",
        ),
        patch.object(devices, "find_tap_index", return_value=5),
    ):
        mock_ids.return_value = [1, 2, 3]  # baseline: 3 devices
        async with _sys_app(tap_handle=tap_handle).run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # Install a known self-aggregate so the UID comparison can exclude
            # it from both the baseline and live topology.
            app._aec_capture = _vc_ok_aec()
            app._aec_capture.aggregate_uid = "AGG-1"
            app._snapshot_device_topology()
            assert app._ca_device_count == 3
            assert app._ca_device_uids == frozenset({"uid-1", "uid-2", "uid-3"})

            # Same COUNT (3), but device 3 → device 4: a UID swap the count
            # check cannot see.
            mock_ids.return_value = [1, 2, 4]
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True, (
                "same-count UID swap must trigger a refresh; the pre-fix "
                "count-only check (3 == 3) would return False"
            )
            await pilot.app.workers.wait_for_complete()


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.audio_tap.destroy_mic_tap_aggregate")
@patch("scarecrow.audio_tap.create_mic_tap_aggregate")
@patch("scarecrow.devices.refresh_devices")
@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_aec_self_churn_does_not_loop_refresh(
    mock_session,
    mock_rec,
    mock_sac,
    mock_capture_rec,
    mock_refresh_devices,
    mock_create_mta,
    mock_destroy_mta,
    mock_aec_cls,
) -> None:
    """CR-1: the app's OWN mic+tap aggregate is re-minted with a FRESH UID on
    every rebuild. Exclusion-first must record the POST-rebuild self-excluded
    UID set in ``_done`` so the very next poll does NOT read the self-churn as
    an external device swap and refresh forever.

    Device 99 is the app's self-aggregate; its UID flips AGG-1 → AGG-2 across
    the rebuild (as CoreAudio does). Without exclusion, ``_ca_device_uids``
    would carry AGG-1 and the next poll would see AGG-2 and re-trigger — an
    infinite loop.
    """
    state = {"self_uid": "AGG-1"}

    def _uid(dev_id: int, _sel: int) -> str:
        return state["self_uid"] if dev_id == 99 else f"uid-{dev_id}"

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_aec_cls.return_value = _vc_ok_aec()  # safe startup AEC

    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    mock_refresh_devices.return_value = DeviceRefreshResult(
        new_tap_idx=3,
        new_mic_device_id=None,
        mic_recorder=new_mic,
        sys_capture=new_sys,
    )

    # The rebuild mints a FRESH aggregate UID (AGG-2), exactly as CoreAudio does.
    def _create(*_a, **_k):
        state["self_uid"] = "AGG-2"
        return MagicMock(aggregate_uid="AGG-2")

    mock_create_mta.side_effect = _create

    fresh_aec = _vc_ok_aec()
    fresh_aec.aggregate_uid = "AGG-2"

    with (
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch("scarecrow._coreaudio.get_string_property", side_effect=_uid),
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        mock_ids.return_value = [1, 2, 99]  # 99 = the app's own aggregate
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # Install a known self-aggregate (AGG-1) and re-baseline so the
            # self UID is excluded from the baseline.
            app._mic_muted = False
            app._aec_capture = _vc_ok_aec()
            app._aec_capture.aggregate_uid = "AGG-1"
            app._snapshot_device_topology()
            assert app._ca_device_count == 3
            assert app._ca_device_uids == frozenset({"uid-1", "uid-2"})  # AGG-1 gone

            # Route the fresh AEC install through _build_fresh_aec.
            mock_aec_cls.reset_mock()
            mock_aec_cls.return_value = fresh_aec

            # Trigger a refresh (external device 3 added). The rebuild swaps the
            # self-aggregate UID AGG-1 → AGG-2 via create_mic_tap_aggregate.
            mock_ids.return_value = [1, 2, 3, 99]
            refreshed = app._sync_audio_devices_if_stale()
            await pilot.app.workers.wait_for_complete()
            assert refreshed is True

            # _done installed the fresh AEC and re-baselined from a FRESH
            # post-rebuild snapshot with the NEW self UID (AGG-2) excluded.
            assert app._aec_capture is fresh_aec
            assert "AGG-2" not in app._ca_device_uids
            assert app._ca_device_uids == frozenset({"uid-1", "uid-2", "uid-3"})
            assert app._ca_device_count == 4

            # THE ANTI-LOOP GUARANTEE: real devices unchanged, self-aggregate
            # still AGG-2 — the very next poll must NOT re-trigger a refresh.
            assert app._sync_audio_devices_if_stale() is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_uid_compare_falls_through_to_count_when_self_uid_unknown(
    mock_session, mock_rec, mock_sac
) -> None:
    """CR-1 guard branch: with the self-aggregate UID briefly
    unknown (``_aec_capture`` None mid-rebuild), the UID compare must be
    skipped and the poll fall through to the count-only fail-safe — NOT read
    the app's own re-minted aggregate as an external swap.

    The baseline was taken while the self UID (AGG-1) was known and therefore
    self-excluded. Mid-rebuild the live set cannot exclude anything (self UID
    unknown), so the self-aggregate's NEW UID (AGG-2) would appear only on the
    live side — an asymmetric diff. Without the ``self_uid is None`` guard,
    that asymmetry reads as a same-count UID swap and triggers a
    spurious refresh → the exact self-rebuild loop CR-1 forbids. The guard makes
    the poll return False (real devices unchanged, count 3 == 3).
    """
    state = {"self_uid": "AGG-1"}

    def _uid(dev_id: int, _sel: int) -> str:
        return state["self_uid"] if dev_id == 99 else f"uid-{dev_id}"

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    with (
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch("scarecrow._coreaudio.get_string_property", side_effect=_uid),
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        mock_ids.return_value = [1, 2, 99]  # 99 = the app's own aggregate
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            # Baseline WHILE the self UID (AGG-1) is known → AGG-1 excluded.
            app._aec_capture = _vc_ok_aec()
            app._aec_capture.aggregate_uid = "AGG-1"
            app._snapshot_device_topology()
            assert app._ca_device_count == 3
            assert app._ca_device_uids == frozenset({"uid-1", "uid-2"})

            # Mid-rebuild: self UID becomes unknown (no AEC capture, no pending
            # one-shot handle) AND the self-aggregate re-mints to AGG-2. Real
            # external devices are unchanged.
            app._aec_capture = None
            app._mic_tap_handle = None
            state["self_uid"] = "AGG-2"

            # Guard trips (self_uid None) → UID compare skipped →
            # count-only fail-safe → 3 == 3 → no spurious refresh.
            assert app._sync_audio_devices_if_stale() is False


# ---------------------------------------------------------------------------
# Watchdog auto-refresh: unattended BT unplug recovers without opening the
# Ctrl+V menu (Task 11 Edge 1)
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_watchdog_triggers_full_refresh_after_unplug(
    mock_session, mock_rec
) -> None:
    """_check_device_loss() drives the full refresh cycle on its own — no
    Ctrl+V menu open required.

    Regression: previously only opening the device menu called
    ``_sync_audio_devices_if_stale()``, so an unattended session recording
    through a Bluetooth unplug never recovered until a human intervened.
    """
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []  # nothing to re-resolve

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]  # baseline: 4 devices at record start
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING
            assert app._ca_device_count == 4

            seg_before = app._current_segment
            mock_sd._terminate.reset_mock()
            mock_sd._initialize.reset_mock()

            # Bluetooth disconnect: live device count drops 4 → 3. No menu is
            # opened — only the periodic watchdog tick runs.
            mock_ids.return_value = [1, 2, 3]
            app._elapsed = 15
            app._check_device_loss()
            await pilot.app.workers.wait_for_complete()

            mock_sd._terminate.assert_called_once()
            mock_sd._initialize.assert_called_once()
            assert app._ca_device_count == 3
            assert app._current_segment == seg_before + 1

            events = [
                call.args[0]
                for call in mock_session.return_value.append_event.call_args_list
            ]
            assert any(e.get("type") == "audio_devices_refreshed" for e in events)


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_failed_reinit_does_not_advance_count_and_warns(
    mock_session, mock_rec
) -> None:
    """A failed PortAudio re-init must not advance the staleness baseline
    (PM-1/CR-1) and must surface a warning instead of silently treating a
    failed refresh as done (INV-6).
    """
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = []
    mock_sd._initialize.side_effect = OSError("PortAudio re-init failed")

    with (
        patch.dict("sys.modules", {"sounddevice": mock_sd}),
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            assert app._ca_device_count == 4

            seg_before = app._current_segment

            # Bluetooth disconnect, but the PortAudio cycle itself fails
            # (e.g. a busy/unstable driver).
            mock_ids.return_value = [1, 2, 3]
            refreshed = app._sync_audio_devices_if_stale()
            assert refreshed is True
            await pilot.app.workers.wait_for_complete()

            # Must NOT advance the baseline — the next tick retries instead
            # of the failure being silently treated as "refreshed".
            assert app._ca_device_count == 4
            assert app._current_segment == seg_before
            assert app._rotation_pending is False

            warning_texts = [
                call.args[0]["text"]
                for call in mock_session.return_value.append_event.call_args_list
                if call.args[0].get("type") == "warning"
            ]
            assert any("device" in text.lower() for text in warning_texts)


# ---------------------------------------------------------------------------
# F6: Device-loss watchdog recreates a mic recorder that failed to start
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_device_loss_recreates_missing_mic_recorder(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_check_device_loss recreates a None mic recorder on the current segment."""
    from pathlib import Path

    initial_recorder = _mock_recorder()
    mock_recorder_cls.return_value = initial_recorder
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/seg1.wav")
    mock_session_cls.return_value = mock_session

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._mic_device_id = 5
        app._audio_recorder = None  # simulate a failed start
        app._session = mock_session

        # Reset so only the recovery constructor call is visible
        recovered_recorder = _mock_recorder()
        mock_recorder_cls.reset_mock()
        mock_recorder_cls.return_value = recovered_recorder

        app._elapsed = 15
        app._check_device_loss()

        # A new AudioRecorder was built on the current segment with the right device
        mock_recorder_cls.assert_called_once()
        call_kw = mock_recorder_cls.call_args.kwargs
        assert call_kw.get("device") == 5, (
            f"Expected device=5, got: {mock_recorder_cls.call_args}"
        )
        recovered_recorder.start.assert_called_once()
        assert app._audio_recorder is recovered_recorder

        # A warning was surfaced to the transcript overlay
        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "Mic recorder" in overlay_text, (
            f"Expected 'Mic recorder' in overlay, got: {overlay_text!r}"
        )


# ---------------------------------------------------------------------------
# INV-6: sys-capture disk_write_failed / frames_dropped reach the user
# ---------------------------------------------------------------------------


class _StubSysCapture:
    """Minimal stand-in exposing only the two read-only warning properties."""

    def __init__(self, *, disk_write_failed: bool, frames_dropped: int) -> None:
        self.disk_write_failed = disk_write_failed
        self.frames_dropped = frames_dropped


def test_check_recorder_warnings_surfaces_sys_write_failure() -> None:
    """A sys-capture disk write failure is surfaced via _warn_transcript once."""
    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=True)
    app._sys_capture = _StubSysCapture(disk_write_failed=True, frames_dropped=0)

    warned: list[str] = []
    app._warn_transcript = lambda msg: warned.append(msg)  # type: ignore[method-assign]

    assert app._sys_disk_warn_shown is False
    assert app._sys_drop_warn_shown is False

    app._check_recorder_warnings()

    assert len(warned) == 1
    assert "System-audio write failed" in warned[0]
    assert app._sys_disk_warn_shown is True

    # One-time guard: a second poll must not warn again.
    app._check_recorder_warnings()
    assert len(warned) == 1


# ---------------------------------------------------------------------------
# _check_sys_capture_loss() — 2026-07-23 sys-audio-silent-death fix, Task A.2
#
# Mirrors the _recover_aec_if_dead() test suite in test_app_aec_routing.py:
# same guard ordering, same warm-up-grace/backoff/give-up-latch shape. Unlike
# AEC's two-tier design, recovery here is single-tier (revalidate_tap_index +
# restart_stream, no full CoreAudio tap rebuild), so there is no tier-2
# raw-recorder-unsettled deferral to test.
# ---------------------------------------------------------------------------


def _prime_dead_sys_capture_app(
    app: ScarecrowApp, *, has_received_callback: bool = True
) -> MagicMock:
    """Put ``app`` in the dead-sys-capture state _check_sys_capture_loss must recover.

    Returns the dead capture so tests can assert what happens to it.
    """
    app._audio_recorder = _mock_recorder()
    dead = _mock_sys_capture()
    dead.is_alive = False
    dead.has_received_callback = has_received_callback
    dead._start_monotonic = 0.0  # long ago -- past any warm-up grace by default
    app._sys_capture = dead
    app._tap_handle = MagicMock(
        device_index=7, tap_id=1, aggregate_id=2, device_name="Scarecrow Tap abc123"
    )
    app._sys_muted = False
    app._rotation_pending = False
    app._last_sys_capture_recovery_time = 0.0
    app._sys_capture_recovery_failing = False
    app._sys_capture_recovery_failures = 0
    app._sys_capture_recovery_abandoned = False
    app._elapsed = 15  # past the 10s session cold-start grace
    app.state = AppState.RECORDING
    return dead


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_restarts_stream_via_revalidated_index(
    mock_revalidate,
) -> None:
    """Primary path: revalidate_tap_index() finds the (possibly moved) index,
    restart_stream() reopens the sys capture's own stream against it."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        old_handle = app._tap_handle
        new_handle = MagicMock(device_index=9, device_name=old_handle.device_name)
        mock_revalidate.return_value = new_handle

        app._check_sys_capture_loss()

        mock_revalidate.assert_called_once_with(old_handle)
        # on_phase is the Task A.3 restart-timing hook (diagnostic only); the
        # assertion that matters here is the revalidated index.
        assert dead.restart_stream.call_count == 1
        assert dead.restart_stream.call_args.args == (9,)
        assert app._tap_handle is new_handle
        # _sys_device_id must move with the handle (mirrors the two other
        # index-update sites, _sync_audio_devices_if_stale and
        # action_sys_focus) -- otherwise the Ctrl+V mic menu's name filter
        # keeps excluding the OLD index after it's become a real, selectable
        # mic again.
        assert app._sys_device_id == 9


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_noop_when_alive_and_warmed_up(
    mock_revalidate,
) -> None:
    """A healthy, warmed-up sys capture is never touched."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_sys_capture_app(app)
        live = _mock_sys_capture()
        live.is_alive = True
        live.has_received_callback = True
        app._sys_capture = live

        app._check_sys_capture_loss()

        live.restart_stream.assert_not_called()
        mock_revalidate.assert_not_called()


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_noop_when_muted(mock_revalidate) -> None:
    """Muted sys audio: the capture stream is intentionally paused -- do not recover."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        app._sys_muted = True

        app._check_sys_capture_loss()

        dead.restart_stream.assert_not_called()
        mock_revalidate.assert_not_called()


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_noop_when_rotation_pending(
    mock_revalidate,
) -> None:
    """A teardown/rebuild worker already owns the recorders -- must not race it."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        app._rotation_pending = True

        app._check_sys_capture_loss()

        dead.restart_stream.assert_not_called()
        mock_revalidate.assert_not_called()


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_noop_when_no_capture(mock_revalidate) -> None:
    """Sys audio disabled / never started: nothing to recover."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_sys_capture_app(app)
        app._sys_capture = None

        app._check_sys_capture_loss()

        mock_revalidate.assert_not_called()


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_no_recovery_within_warm_up_grace(
    mock_revalidate,
) -> None:
    """A capture that just (re)started is given the same 10s cold-start grace
    _check_device_loss / _recover_aec_if_dead use, against ITS OWN start time."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        dead._start_monotonic = time.monotonic()  # just started
        app._elapsed = 2  # within the session's own 10s grace too

        app._check_sys_capture_loss()

        dead.restart_stream.assert_not_called()
        mock_revalidate.assert_not_called()


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_recovers_past_warm_up_grace(
    mock_revalidate,
) -> None:
    """Once past this instance's own warm-up window, a dead capture recovers
    even if the overall session is still within its first 10s."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        dead._start_monotonic = (
            time.monotonic() - 11.0
        )  # past DEVICE_LOSS_THRESHOLD grace
        app._elapsed = 2  # session-level _elapsed deliberately NOT consulted (PM-1)
        mock_revalidate.return_value = app._tap_handle

        app._check_sys_capture_loss()

        dead.restart_stream.assert_called_once()


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_revalidate_none_skips_restart_counts_failure(
    mock_revalidate,
) -> None:
    """PM-4: a failed revalidation must never reach restart_stream(None) --
    it's treated as a failed attempt and counted toward the give-up backstop."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        old_handle = app._tap_handle
        mock_revalidate.return_value = None

        app._check_sys_capture_loss()

        dead.restart_stream.assert_not_called()
        assert app._tap_handle is old_handle  # untouched on a failed revalidation
        assert app._sys_capture_recovery_failures == 1


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_backoff_blocks_immediate_second_attempt(
    mock_revalidate,
) -> None:
    """Backoff: a persistently-dead capture must not retry every tick."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        mock_revalidate.return_value = app._tap_handle

        app._check_sys_capture_loss()
        assert dead.restart_stream.call_count == 1

        # Still dead immediately after -- next tick is inside the backoff window.
        app._check_sys_capture_loss()

        assert dead.restart_stream.call_count == 1
        assert mock_revalidate.call_count == 1


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_gives_up_after_max_attempts(
    mock_revalidate,
) -> None:
    """Give-up backstop, mirroring the AEC give-up test.

    Without it, a persistently-unrecoverable tap (revalidate_tap_index()
    always returns None) would retry forever on the fast backoff cadence.
    """
    mock_revalidate.return_value = None  # every attempt fails to revalidate

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        app._warn_transcript = MagicMock()

        max_attempts = app._SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS
        for _ in range(max_attempts):
            app._check_sys_capture_loss()
            app._last_sys_capture_recovery_time = (
                0.0  # clear backoff for the next attempt
            )

        assert mock_revalidate.call_count == max_attempts
        assert app._sys_capture_recovery_failures == max_attempts
        # The gate fires on the NEXT attempt (checked before dispatch), not
        # retroactively on the attempt that reached the count.
        assert app._sys_capture_recovery_abandoned is False

        app._check_sys_capture_loss()

        assert (
            mock_revalidate.call_count == max_attempts
        )  # no further attempt dispatched
        assert app._sys_capture_recovery_abandoned is True
        assert app._rotation_pending is False
        dead.restart_stream.assert_not_called()
        give_up_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "multiple attempts" in call.args[0]
        ]
        assert len(give_up_warnings) == 1

        # Yet another tick, backoff cleared again: fully short-circuited by the
        # top-level abandoned check -- no more attempts, no repeated warning.
        app._last_sys_capture_recovery_time = 0.0
        app._check_sys_capture_loss()

        assert mock_revalidate.call_count == max_attempts
        give_up_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "multiple attempts" in call.args[0]
        ]
        assert len(give_up_warnings) == 1


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_resets_failures_on_confirmed_alive(
    mock_revalidate,
) -> None:
    """A SUSTAINED alive-run clears the give-up counter and the warn-once
    latch -- but a brief flap-revival does NOT (2026-07-23 BT-switch storm)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        mock_revalidate.return_value = None  # first attempt fails to revalidate

        app._check_sys_capture_loss()
        assert app._sys_capture_recovery_failures == 1
        assert app._sys_capture_recovery_failing is True

        # A BRIEF revival (alive for less than _RECOVERY_STABLE_SECONDS) must
        # NOT clear the budget -- otherwise a flapping capture resets every
        # cycle and never gives up.
        dead.is_alive = True
        dead.has_received_callback = True
        app._check_sys_capture_loss()
        assert app._sys_capture_recovery_failures == 1
        assert app._sys_capture_recovery_failing is True

        # Once the capture has stayed alive past _RECOVERY_STABLE_SECONDS (a
        # genuine, sustained recovery), the budget and warn-once latch clear --
        # a FUTURE dead spell warns and counts again.
        app._sys_capture_alive_since = time.monotonic() - (
            app._RECOVERY_STABLE_SECONDS + 1.0
        )
        app._check_sys_capture_loss()

        assert app._sys_capture_recovery_failures == 0
        assert app._sys_capture_recovery_failing is False


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_gives_up_when_recovery_flaps(
    mock_revalidate,
) -> None:
    """Flap give-up (2026-07-23 BT-output-switch storm).

    After a Bluetooth output switch the sys capture flapped: it briefly revived
    after each ``restart_stream()`` (real callbacks resume) then died again ~2s
    later -- sys and AEC recovery killing each other's Process-Tap aggregate
    stream. Because the give-up counter reset on ANY confirmed-alive tick, each
    brief revival zeroed it, so it never reached
    ``_SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS`` and the warning storm had no natural
    end. Now the counter only resets after a SUSTAINED alive-run, so a flap
    still climbs to the cap and gives up cleanly.

    Against the pre-fix code (instant reset), ``_sys_capture_recovery_abandoned``
    never becomes True and this fails.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()
        # revalidate always succeeds, so each attempt performs a REAL restart
        # (a genuine flap, not the revalidate-failure give-up path).
        mock_revalidate.side_effect = lambda handle: handle

        # More cycles than the cap so the loop reaches the give-up tick; it
        # breaks as soon as recovery is abandoned.
        for _ in range(app._SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS + 2):
            if app._sys_capture_recovery_abandoned:
                break
            dead.is_alive = False
            dead.has_received_callback = True
            app._last_sys_capture_recovery_time = 0.0  # clear backoff
            app._check_sys_capture_loss()
            # Brief revival -- alive for far less than _RECOVERY_STABLE_SECONDS
            # (test time barely advances), so the stability clock never matures
            # and the give-up budget is NOT reset.
            dead.is_alive = True
            app._check_sys_capture_loss()

        assert app._sys_capture_recovery_abandoned is True
        give_up_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "multiple attempts" in call.args[0]
        ]
        assert len(give_up_warnings) == 1


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_tick_drives_sys_capture_recovery(mock_revalidate, mock_list_ids) -> None:
    """Wiring guard: the live poll loop _tick() must invoke recovery.

    All the other tests above call _check_sys_capture_loss() directly, so they
    stay green even if the self._check_sys_capture_loss() call is dropped from
    _tick() -- leaving the fix dead code and the sys-audio silent death bug
    silently restored. This drives the real _tick() with device topology
    stable and the raw mic recorder healthy, so only the sys capture is dead.
    """
    mock_list_ids.return_value = [0, 1, 2, 3, 4]
    mock_revalidate.side_effect = lambda handle: handle

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        # _tick() recomputes self._elapsed from _recording_start_time on its
        # own first line, so setting it here would just be overwritten. The
        # warm-up grace is bypassed instead via _prime_dead_sys_capture_app's
        # _start_monotonic = 0.0 (an "ancient" instance start), which alone
        # is enough to clear even the widened 10s cold-start threshold.
        app._recording_start_time = time.monotonic()
        app._ca_device_count = 5  # matches len(mock_list_ids) -> topology unchanged
        session = MagicMock()
        session.write_failed = False
        app._session = session

        app._tick()

        app._audio_recorder.restart_stream.assert_not_called()
        dead.restart_stream.assert_called_once()


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.audio_tap.revalidate_tap_index")
@patch("scarecrow.app.EchoCancelledCapture")
async def test_tick_recovers_mic_sys_and_aec_independently_after_shared_kill(
    mock_aec_cls, mock_revalidate, mock_list_ids
) -> None:
    """SR-3 cross-watchdog convergence (Task A.2 pre-mortem, plan Tests section).

    Reproduces the confirmed real-world failure shape: a single PortAudio
    re-init inside _sync_audio_devices_if_stale (refresh_devices' own reinit,
    then _build_fresh_aec's mic-tap-aggregate cache-miss reinit) silently
    kills every other open sounddevice stream in the process at once -- the
    raw mic, the standalone sys tap, AND the AEC mic+tap aggregate if it was
    already alive. All three watchdogs (_check_device_loss,
    _check_sys_capture_loss, _recover_aec_if_dead) run on the same _tick()
    and must each recover their own capture without racing or wrongly
    advancing another watchdog's give-up counter.
    """
    mock_list_ids.return_value = [0, 1, 2, 3, 4]
    mock_revalidate.side_effect = lambda handle: handle

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_sys = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        # Backdated well past the session-level 10s cold-start grace so
        # _check_device_loss's raw-mic threshold is the normal 3.0s, not the
        # widened 10.0s -- matching the real bug, which happens mid-session,
        # not at cold start. (The sys/AEC watchdogs bypass grace via their
        # own per-instance _start_monotonic/_aec_started_at = 0.0 instead.)
        app._recording_start_time = time.monotonic() - 20.0
        app._ca_device_count = 5  # matches len(mock_list_ids) -> topology unchanged

        dead_mic = app._audio_recorder
        dead_mic.seconds_since_last_callback = 5.0
        dead_mic.default_device_changed = False

        dead_aec = MagicMock()
        dead_aec.is_alive = False
        dead_aec.has_received_callback = True
        dead_aec.restart_stream.return_value = None
        app._aec_capture = dead_aec
        app._mic_muted = False
        app._last_aec_recovery_time = 0.0
        app._last_aec_full_rebuild_time = 0.0
        app._aec_started_at = 0.0

        session = MagicMock()
        session.write_failed = False
        app._session = session

        app._tick()

        dead_mic.restart_stream.assert_called_once()
        dead_sys.restart_stream.assert_called_once()
        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()  # tier 1 succeeded, no full rebuild dispatched

        assert app._sys_capture_recovery_abandoned is False
        assert app._aec_recovery_abandoned is False
        assert app._sys_capture_recovery_failures == 1
        assert app._aec_full_rebuild_failures == 0


# ---------------------------------------------------------------------------
# Task B.1 — signature-scoped restart mutex + settle-grace. Damps the
# within-tick ping-pong CV-1 (above) exercises the shared-kill side of:
# restarting one Process-Tap aggregate (sys / aec) HAL-kills the OTHER's
# stream, so a sys restart early in a tick can kill a currently-alive AEC,
# whose watchdog would then restart it later in the SAME tick. A watchdog
# defers ONE tick (full no-op — no backoff stamp, no give-up increment, no
# warn) only when the sibling aggregate restarted earlier this tick AND this
# aggregate was alive at tick start (the mutual-kill signature); an
# independent death (already dead at tick start) is never deferred, which is
# what keeps CV-1 itself green.
# ---------------------------------------------------------------------------


class _FlipAliveAEC:
    """A minimal AEC-capture stand-in whose ``is_alive`` flips when killed.

    A plain ``MagicMock`` with ``is_alive`` set as a static attribute can't
    model "alive at tick-top snapshot, dead moments later after the sibling
    sys restart" causally -- this makes ``is_alive`` a real property so the
    kill can be wired via ``dead_sys.restart_stream.side_effect``.
    """

    def __init__(self) -> None:
        self._alive = True
        self.has_received_callback = True
        self.restart_stream = MagicMock()

    @property
    def is_alive(self) -> bool:
        return self._alive


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_tick_defers_aec_restart_when_sys_restart_kills_it_same_tick(
    mock_revalidate, mock_list_ids
) -> None:
    """Test A -- mutual-kill deferred (integration via real _tick, CAUSAL kill).

    The sys restart HAL-kills the (currently alive) AEC stream within the
    same tick. Because AEC was alive at tick start and sys restarted first,
    the settle-grace defers the AEC watchdog's restart this tick as a full
    no-op -- no backoff stamp, no give-up increment, no warn -- so it can
    retry, unpunished, next tick.
    """
    mock_list_ids.return_value = [0, 1, 2, 3, 4]
    mock_revalidate.side_effect = lambda handle: handle

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_sys = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        app._ca_device_count = 5  # matches len(mock_list_ids) -> topology unchanged
        app._recording_start_time = time.monotonic() - 20.0  # bypass warm-up grace

        dead_mic = app._audio_recorder
        dead_mic.default_device_changed = False
        dead_mic.seconds_since_last_callback = 0.0  # healthy raw mic, stays out of it

        aec = _FlipAliveAEC()
        app._aec_capture = aec
        app._mic_muted = False
        app._last_aec_recovery_time = 0.0
        app._aec_started_at = 0.0
        # Mutual kill: the sys restart HAL-kills the (currently alive) AEC stream.
        dead_sys.restart_stream.side_effect = lambda idx, **kw: setattr(
            aec, "_alive", False
        )

        session = MagicMock()
        session.write_failed = False
        app._session = session

        app._tick()

        aec.restart_stream.assert_not_called()  # deferred
        dead_sys.restart_stream.assert_called_once()  # sys DID restart (the killer)
        assert app._aec_recovery_failures == 0  # counter untouched (CV-3)
        assert app._last_aec_recovery_time == 0.0  # backoff NOT stamped (CV-2/3)
        assert app._aec_recovery_failing is False  # no episode/warn (CV-3)
        assert (
            "sys" in app._tick_restarted_aggregates
        )  # ledger recorded the sys restart
        assert app._tick_start_alive["aec"] is True  # snapshot saw AEC alive at start


async def test_recover_aec_if_dead_does_not_defer_independent_death() -> None:
    """Test B -- independent AEC death NOT deferred (the CV-1 discriminator).

    Even though the sibling sys capture restarted this tick, an AEC that was
    ALREADY dead at tick start is an independent death, not a mutual kill --
    the watchdog must still restart it.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._recording_start_time = time.monotonic() - 20.0
        app._elapsed = 15
        app.state = AppState.RECORDING
        app._rotation_pending = False

        # aec dead at tick start (independent), even though sys restarted this tick
        app._tick_restarted_aggregates = {"sys"}
        app._tick_start_alive = {"sys": False, "aec": False}
        aec = MagicMock()
        aec.is_alive = False
        aec.has_received_callback = True
        aec.restart_stream.return_value = None
        app._aec_capture = aec
        app._mic_muted = False
        app._aec_started_at = 0.0
        app._last_aec_recovery_time = 0.0

        app._recover_aec_if_dead()

        # independent death -> restarts, NOT deferred
        aec.restart_stream.assert_called_once()


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_tick_snapshots_liveness_and_resets_ledger(
    mock_revalidate, mock_list_ids
) -> None:
    """Test C -- _tick populates the snapshot + resets the ledger (wiring pin).

    Without this, Test A's precondition ("sibling restarted THIS tick") would
    be vacuous -- _tick must actually take a fresh snapshot and clear the
    per-tick ledger every tick, before any watchdog runs.
    """
    mock_list_ids.return_value = [0, 1, 2, 3, 4]
    mock_revalidate.side_effect = lambda handle: handle

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._audio_recorder = _mock_recorder()
        app._audio_recorder.default_device_changed = False
        app._audio_recorder.seconds_since_last_callback = 0.0
        app._ca_device_count = 5
        app._recording_start_time = time.monotonic() - 20.0

        live_sys = _mock_sys_capture()
        live_sys.is_alive = True
        live_sys.has_received_callback = True
        app._sys_capture = live_sys
        app._sys_muted = False
        app._sys_capture_recovery_abandoned = False

        live_aec = MagicMock()
        live_aec.is_alive = True
        live_aec.has_received_callback = True
        app._aec_capture = live_aec
        app._mic_muted = False

        session = MagicMock()
        session.write_failed = False
        app._session = session

        # stale ledger from a prior tick must be cleared
        app._tick_restarted_aggregates = {"aec", "sys"}

        app._tick()

        assert app._tick_start_alive["aec"] is True  # fresh snapshot reflects live AEC
        assert app._tick_start_alive["sys"] is True
        assert (
            app._tick_restarted_aggregates == set()
        )  # ledger reset (healthy tick, no restarts)


# ---------------------------------------------------------------------------
# TASKS.md re-verification: AEC tier-2 rebuild colliding with sys recovery
# on the same tick (post-e276573 flap-aware give-up). The stale note this
# replaces reasoned "sys's give-up counter resets on every confirmed-alive
# tick, so it can't reach give-up from this alone" -- true before e276573,
# false after (the counter now resets only after a SUSTAINED alive-run of
# _RECOVERY_STABLE_SECONDS). Re-derived against CURRENT code below.
# ---------------------------------------------------------------------------


@patch("scarecrow.audio_tap.revalidate_tap_index")
@patch("scarecrow.app.EchoCancelledCapture")
async def test_check_sys_capture_loss_recovers_after_aec_tier2_rebuild_collision(
    mock_aec_cls, mock_revalidate
) -> None:
    """Positive pin: a single AEC-tier2/sys-restart collision is benign.

    ``_recover_aec_if_dead``'s tier-2 deferral guard (app.py, near "AEC
    tier-2 rebuild deferred") only checks the RAW recorder's own staleness
    before dispatching the disruptive full aggregate rebuild -- it has no
    way to know the standalone sys capture might be mid-recovery on the very
    same tick. In production this collision is real: ``_tick()`` runs
    ``_check_sys_capture_loss()`` before ``_recover_aec_if_dead()``, so a
    sys ``restart_stream()`` that just revived the capture can be silently
    undone moments later by tier 2's ``create_mic_tap_aggregate()``
    cache-miss reinit -- the same ``sd._terminate()``/``sd._initialize()``
    mechanism proven (``scripts/repro_portaudio_reinit_kills_streams.py``)
    to silently kill every other open ``sounddevice`` stream in the process.

    This is NOT a negative control for the reset-semantics change itself --
    a single collision recovers under both the pre- and post-``e276573``
    counter semantics. Its job is to pin the ACTUAL current-code behavior:
    the collision costs sys exactly one extra failed-attempt entry, never
    strands it, and the counter still reaches a clean reset once the second,
    uncontested attempt sticks for a sustained ``_RECOVERY_STABLE_SECONDS``.
    Tier 2 cannot re-fire again before that happens -- it has its own
    independent ``_AEC_FULL_REBUILD_BACKOFF`` (30s), far longer than sys's
    recovery-and-stabilize window (``_DEVICE_LOSS_THRESHOLD`` +
    ``_RECOVERY_STABLE_SECONDS`` ~= 11s). Extending the tier-2 deferral
    guard to also check sys's staleness (the fix TASKS.md's stale note
    contemplated) is therefore NOT needed for this interaction.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_sys = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        app._mic_muted = False
        app._aec_capture = None  # tier 1 unavailable -> tier 2 fires directly
        app._last_aec_recovery_time = 0.0
        app._last_aec_full_rebuild_time = 0.0
        app._aec_started_at = 0.0

        mock_revalidate.side_effect = lambda handle: handle

        def _construct_and_collide(*, cfg, **_kwargs):
            # Models the confirmed real mechanism: tier 2's cache-miss reinit
            # silently kills every other open sounddevice stream, including
            # the sys capture's stream sys just (re)opened moments earlier.
            # has_received_callback is deliberately left untouched -- a real
            # reinit-kill just stops callbacks arriving, it doesn't run
            # SystemAudioCapture.restart_stream() (that only resets on an
            # explicit restart, per sys_audio.py's has_received_callback).
            dead_sys.is_alive = False
            fresh = MagicMock()
            fresh.start.return_value = None
            return fresh

        mock_aec_cls.side_effect = _construct_and_collide

        # Tick N: sys is dead -- recovers via its own restart_stream().
        app._check_sys_capture_loss()
        assert app._sys_capture_recovery_failures == 1
        dead_sys.restart_stream.assert_called_once()

        # The revival lands (a real callback would confirm it) -- right
        # before AEC's tier-2 rebuild fires later in the SAME tick.
        dead_sys.is_alive = True
        dead_sys.has_received_callback = True

        app._recover_aec_if_dead()
        await pilot.app.workers.wait_for_complete()

        mock_aec_cls.assert_called_once()
        assert dead_sys.is_alive is False  # collision landed, as in production

        # Tick N+1: sys is dead again (via the collision) -- recovers via a
        # SECOND, uncontested attempt. Tier 2 will not fire again for 30s.
        app._last_sys_capture_recovery_time = 0.0  # clear backoff
        app._check_sys_capture_loss()
        assert app._sys_capture_recovery_failures == 2
        assert dead_sys.restart_stream.call_count == 2
        assert app._sys_capture_recovery_abandoned is False

        # This second recovery sticks and stays alive for a full
        # _RECOVERY_STABLE_SECONDS -- the give-up budget resets cleanly.
        dead_sys.is_alive = True
        dead_sys.has_received_callback = True
        app._sys_capture_alive_since = time.monotonic() - (
            app._RECOVERY_STABLE_SECONDS + 1.0
        )
        app._check_sys_capture_loss()

        assert app._sys_capture_recovery_failures == 0
        assert app._sys_capture_recovery_failing is False
        assert app._sys_capture_recovery_abandoned is False


@patch("scarecrow.audio_tap.revalidate_tap_index")
@patch("scarecrow.app.EchoCancelledCapture")
async def test_check_sys_capture_loss_gives_up_under_repeated_aec_tier2_collisions(
    mock_aec_cls, mock_revalidate
) -> None:
    """Idealized/compressed pin for the give-up counter's own correctness.

    NOT achievable under real constants -- included as a worst-case pin in
    case the constants ever change. Real tier 2 is throttled to once per
    ``_AEC_FULL_REBUILD_BACKOFF`` (30s), while a full sys recovery-and-
    stabilize cycle takes roughly ``_DEVICE_LOSS_THRESHOLD +
    _RECOVERY_STABLE_SECONDS`` (~11s) -- sys always gets ample quiet time to
    mature its alive-run and reset well before tier 2 could fire again. This
    test manually clears BOTH tiers' backoffs every iteration to force the
    collision on EVERY attempt, verifying the give-up backstop still trips
    cleanly under that artificial worst case: the counter advances exactly
    once per ``_check_sys_capture_loss()`` attempt (no double-counting from
    the collision), ``_rotation_pending`` never stays wedged True, and
    exactly one give-up warning fires -- not a storm of repeated warnings.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_sys = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()
        app._mic_muted = False
        app._aec_capture = None
        app._last_aec_recovery_time = 0.0
        app._last_aec_full_rebuild_time = 0.0
        app._aec_started_at = 0.0

        mock_revalidate.side_effect = lambda handle: handle

        def _construct_and_collide(*, cfg):
            dead_sys.is_alive = False
            fresh = MagicMock()
            fresh.start.return_value = None
            return fresh

        mock_aec_cls.side_effect = _construct_and_collide

        max_attempts = app._SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS
        for _ in range(max_attempts):
            dead_sys.is_alive = False
            app._last_sys_capture_recovery_time = 0.0
            app._check_sys_capture_loss()

            # Compressed worst case: force tier 2 to fire again THIS
            # iteration (real code throttles it to once per 30s) and
            # collide with sys's fresh restart before any tick ever
            # observes the revival.
            app._aec_capture = None
            app._last_aec_recovery_time = 0.0
            app._last_aec_full_rebuild_time = 0.0
            app._recover_aec_if_dead()
            await pilot.app.workers.wait_for_complete()

        assert mock_revalidate.call_count == max_attempts
        assert mock_aec_cls.call_count == max_attempts  # collided every time
        assert app._sys_capture_recovery_failures == max_attempts
        assert app._sys_capture_recovery_abandoned is False  # fires on the NEXT attempt

        app._last_sys_capture_recovery_time = 0.0
        app._check_sys_capture_loss()

        assert app._sys_capture_recovery_abandoned is True
        assert (
            app._sys_capture_recovery_failures == max_attempts
        )  # frozen, not double-counted
        assert dead_sys.restart_stream.call_count == max_attempts
        assert app._rotation_pending is False
        give_up_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "multiple attempts" in call.args[0]
        ]
        assert len(give_up_warnings) == 1


def test_check_recorder_warnings_surfaces_sys_frames_dropped() -> None:
    """A sys-capture frame-drop count is surfaced via _warn_transcript once."""
    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=True)
    app._sys_capture = _StubSysCapture(disk_write_failed=False, frames_dropped=5)

    warned: list[str] = []
    app._warn_transcript = lambda msg: warned.append(msg)  # type: ignore[method-assign]

    assert app._sys_disk_warn_shown is False
    assert app._sys_drop_warn_shown is False

    app._check_recorder_warnings()

    assert len(warned) == 1
    assert "dropped 5 frame(s)" in warned[0]
    assert app._sys_drop_warn_shown is True

    # One-time guard: a second poll must not warn again.
    app._check_recorder_warnings()
    assert len(warned) == 1


# ---------------------------------------------------------------------------
# _check_sys_capture_loss — Task B.1/B.2 structured transition/restart-call
# logging (2026-07-23 BT-switch diagnostics). Schema: every new line reads
# "watchdog tag=<sys|aec> event=<alive_flip|restart_call> ... t=<float>",
# where ``t`` is ``time.monotonic()`` formatted to ms precision (``%.3f``)
# and ``alive_flip`` lines additionally carry ``from=<bool> to=<bool>``.
# Mirrors the AEC-side suite in test_app_aec_routing.py. The final test here
# additionally drives ``_recover_aec_if_dead`` to prove the two watchdogs'
# independent log lines share one sortable timeline (the suspected
# BT-switch flap scenario: sys and AEC recovery interleaving).
# ---------------------------------------------------------------------------


def _watchdog_field(message: str, field: str) -> str:
    """Extract ``field``'s value from a space-delimited ``key=value`` log line."""
    for token in message.split():
        if token.startswith(f"{field}="):
            return token[len(field) + 1 :]
    raise AssertionError(f"field {field!r} not found in {message!r}")


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_restart_call_log_schema(
    mock_revalidate, caplog
) -> None:
    """Task B.2: the restart-call log line fires the instant restart_stream()
    is called and carries the documented schema (tag=sys,
    event=restart_call, a parseable monotonic timestamp)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        new_handle = MagicMock(device_index=9, device_name=app._tap_handle.device_name)
        mock_revalidate.return_value = new_handle

        before = time.monotonic()
        with caplog.at_level(logging.DEBUG, logger="scarecrow.app"):
            app._check_sys_capture_loss()
        after = time.monotonic()

        dead.restart_stream.assert_called_once()
        restart_lines = [
            r.getMessage()
            for r in caplog.records
            if "event=restart_call" in r.getMessage()
        ]
        assert len(restart_lines) == 1, restart_lines
        msg = restart_lines[0]
        assert _watchdog_field(msg, "tag") == "sys"
        t = float(_watchdog_field(msg, "t"))
        # %.3f rounds to the nearest ms, so the parsed value can land a hair
        # below an unrounded `before` sampled just before the call -- widen
        # by 1ms to absorb that rounding, not a real ordering violation.
        assert before - 0.001 <= t <= after + 0.001


@patch("scarecrow.audio_tap.revalidate_tap_index")
async def test_check_sys_capture_loss_alive_flip_log_transition_only(
    mock_revalidate, caplog
) -> None:
    """Task B.2: the alive_flip line fires exactly once per True<->False
    transition of the "proven alive" reading, never on repeated
    steady-state ticks where nothing changes."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead = _prime_dead_sys_capture_app(app)  # is_alive=False to start
        _install_sync_teardown(app)
        mock_revalidate.return_value = app._tap_handle

        with caplog.at_level(logging.DEBUG, logger="scarecrow.app"):
            # First-ever tick: no prior recorded state, so this is NOT a
            # flip (nothing to flip FROM) even though a real recovery
            # attempt (restart_call) fires.
            app._check_sys_capture_loss()
            assert not any("event=alive_flip" in r.getMessage() for r in caplog.records)

            # Revives: False->True IS a real flip -- exactly one line.
            dead.is_alive = True
            app._check_sys_capture_loss()
            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 1, flip_lines
            assert _watchdog_field(flip_lines[0], "from") == "False"
            assert _watchdog_field(flip_lines[0], "to") == "True"

            # Repeated steady-state ticks, still alive, no state change:
            # must NOT add any more alive_flip or restart_call lines.
            for _ in range(4):
                app._check_sys_capture_loss()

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
            assert len(flip_lines_after) == 1  # unchanged from above
            assert len(restart_lines_after) == 1  # only the very first attempt


async def test_watchdog_logs_correlate_across_sys_and_aec_by_timestamp(
    caplog,
) -> None:
    """Task B.2: sys and AEC watchdog log lines are tagged and timestamped so
    an operator reading debug.log from a live session can reconstruct their
    interleaved firing order -- the suspected BT-switch flap scenario where
    both watchdogs restart on the same tick.

    Drives both ``_check_sys_capture_loss`` and ``_recover_aec_if_dead``
    directly (mirroring how ``_tick`` calls both watchdogs in sequence) and
    confirms both watchdogs' restart_call lines carry the tag/timestamp
    fields needed to interleave them.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_sys_capture_app(app)
        _install_sync_teardown(app)
        new_handle = MagicMock(device_index=9, device_name=app._tap_handle.device_name)

        # A minimal EchoCancelledCapture-shaped double -- avoids importing
        # test_app_aec_routing.py's `_mock_aec` to keep the two test modules
        # independent; this watchdog only touches is_alive/
        # has_received_callback/restart_stream.
        dead_aec = MagicMock()
        dead_aec.is_alive = False
        dead_aec.has_received_callback = True
        dead_aec.restart_stream.return_value = None
        app._aec_capture = dead_aec
        app._mic_muted = False
        app._last_aec_recovery_time = 0.0
        app._last_aec_full_rebuild_time = 0.0
        app._aec_started_at = 0.0

        with (
            patch("scarecrow.audio_tap.revalidate_tap_index") as mock_revalidate,
            caplog.at_level(logging.DEBUG, logger="scarecrow.app"),
        ):
            mock_revalidate.return_value = new_handle
            # Both watchdogs fire their restart_call on the SAME tick, the
            # way _tick calls _check_sys_capture_loss then _recover_aec_if_dead.
            app._check_sys_capture_loss()
            app._recover_aec_if_dead()

        dead_aec.restart_stream.assert_called_once()

        watchdog_lines = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("watchdog tag=")
        ]
        by_tag = {
            _watchdog_field(m, "tag"): m
            for m in watchdog_lines
            if "event=restart_call" in m
        }
        assert set(by_tag) == {"sys", "aec"}

        # Both lines carry a numeric timestamp field usable to interleave
        # them on one timeline -- the whole point of the correlation.
        timestamps = {tag: float(_watchdog_field(m, "t")) for tag, m in by_tag.items()}
        # Sequential same-tick calls on a monotonic clock: sys fired first
        # (called first above), so its timestamp must not be LATER than aec's.
        assert timestamps["sys"] <= timestamps["aec"]


# ---------------------------------------------------------------------------
# Task B.3 -- sys-audio silent death fix: _blocking() reorder tests
# ---------------------------------------------------------------------------


def _vc_ok_aec() -> MagicMock:
    """Return an AEC-shaped MagicMock safe for the VAD poll timer."""
    mock = MagicMock()
    mock.is_alive = True
    mock.has_received_callback = True
    mock.buffer_seconds = 0.0
    mock.drain_to_silence.return_value = None
    mock.drain_buffer.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.stop.return_value = None
    return mock


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.audio_tap.destroy_mic_tap_aggregate")
@patch("scarecrow.audio_tap.create_mic_tap_aggregate")
@patch("scarecrow.devices.refresh_devices")
@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_task_b3_call_order_create_tap_then_refresh_then_aec(
    mock_session,
    mock_rec,
    mock_sac,
    mock_capture_rec,
    mock_refresh_devices,
    mock_create_mta,
    mock_destroy_mta,
    mock_aec_cls,
) -> None:
    """Task B.3 call-order regression: create_mic_tap_aggregate ->
    refresh_devices(skip_reinit=True) -> EchoCancelledCapture(mic_tap_handle=...).

    A reordering that calls refresh_devices BEFORE the aggregate is created
    (or that fails to pass skip_reinit/mic_tap_handle) must fail this test.
    """
    journal: list[str] = []

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    # AEC mock safe for VAD timer during startup.
    mock_aec_cls.return_value = _vc_ok_aec()

    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    mock_refresh_devices.side_effect = _record_call_returning(
        journal,
        "refresh_devices",
        DeviceRefreshResult(
            new_tap_idx=3,
            new_mic_device_id=None,
            mic_recorder=new_mic,
            sys_capture=new_sys,
        ),
    )

    fake_handle = MagicMock()
    mock_create_mta.side_effect = _record_call_returning(
        journal, "create_mic_tap_aggregate", fake_handle
    )

    with (
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING
            assert app._ca_device_count == 4

            # Clear the startup EchoCancelledCapture call.
            mock_aec_cls.reset_mock()
            fake_aec = _vc_ok_aec()
            mock_aec_cls.side_effect = _record_call_returning(
                journal, "EchoCancelledCapture", fake_aec
            )

            app._mic_muted = False
            app._aec_capture = _vc_ok_aec()

            mock_ids.return_value = [1, 2, 3]  # topology changed -> stale

            refreshed = app._sync_audio_devices_if_stale()
            await pilot.app.workers.wait_for_complete()

            assert refreshed is True
            assert journal == [
                "create_mic_tap_aggregate",
                "refresh_devices",
                "EchoCancelledCapture",
            ], journal

    mock_refresh_devices.assert_called_once()
    _, kwargs = mock_refresh_devices.call_args
    assert kwargs["skip_reinit"] is True, (
        f"Expected skip_reinit=True, got {kwargs.get('skip_reinit')}"
    )

    mock_aec_cls.assert_called_once()
    _, aec_kwargs = mock_aec_cls.call_args
    assert "mic_tap_handle" in aec_kwargs, (
        "EchoCancelledCapture must be called with mic_tap_handle=..."
    )
    assert aec_kwargs["mic_tap_handle"] is fake_handle


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.audio_tap.destroy_mic_tap_aggregate")
@patch("scarecrow.audio_tap.create_mic_tap_aggregate")
@patch("scarecrow.devices.refresh_devices")
@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_task_b3_cr4_destroys_orphaned_aggregate_on_create_raise(
    mock_session,
    mock_rec,
    mock_sac,
    mock_capture_rec,
    mock_refresh_devices,
    mock_create_mta,
    mock_destroy_mta,
    mock_aec_cls,
) -> None:
    """Task B.3 CR-4: destroy_mic_tap_aggregate is called when
    create_mic_tap_aggregate() raises, preventing an orphaned aggregate.
    """
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_aec_cls.return_value = _vc_ok_aec()

    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    mock_refresh_devices.return_value = DeviceRefreshResult(
        new_tap_idx=3,
        new_mic_device_id=None,
        mic_recorder=new_mic,
        sys_capture=new_sys,
    )

    mock_create_mta.side_effect = RuntimeError("aggregate creation failed")

    with (
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            mock_aec_cls.reset_mock()
            app._mic_muted = False
            app._aec_capture = _vc_ok_aec()

            mock_ids.return_value = [1, 2, 3]  # topology changed

            refreshed = app._sync_audio_devices_if_stale()
            await pilot.app.workers.wait_for_complete()

            assert refreshed is True

    mock_destroy_mta.assert_called_once()
    mock_aec_cls.assert_not_called()


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.audio_tap.destroy_mic_tap_aggregate")
@patch("scarecrow.audio_tap.create_mic_tap_aggregate")
@patch("scarecrow.devices.refresh_devices")
@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_task_b3_cr4_destroys_aggregate_on_refresh_raise(
    mock_session,
    mock_rec,
    mock_sac,
    mock_capture_rec,
    mock_refresh_devices,
    mock_create_mta,
    mock_destroy_mta,
    mock_aec_cls,
) -> None:
    """Task B.3 CR-4: destroy_mic_tap_aggregate is called when
    create_mic_tap_aggregate() succeeds but refresh_devices() raises --
    the preset aggregate must not leak.
    """
    fake_handle = MagicMock()

    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_aec_cls.return_value = _vc_ok_aec()

    mock_create_mta.return_value = fake_handle
    mock_refresh_devices.side_effect = RuntimeError("PortAudio reinit failed")

    with (
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            mock_aec_cls.reset_mock()
            app._mic_muted = False
            app._aec_capture = _vc_ok_aec()

            mock_ids.return_value = [1, 2, 3]  # topology changed

            refreshed = app._sync_audio_devices_if_stale()
            await pilot.app.workers.wait_for_complete()

            assert refreshed is True

    mock_destroy_mta.assert_called_once_with(fake_handle)
    mock_aec_cls.assert_not_called()


@patch("scarecrow.audio_tap.create_mic_tap_aggregate")
@patch("scarecrow.devices.refresh_devices")
def test_topology_refresh_fails_closed_when_old_stream_stop_raises(
    mock_refresh_devices, mock_create_mta
) -> None:
    """Never create a replacement aggregate while an old InputStream may live.

    Every old stream is still attempted, but the first stop error aborts the
    refresh before PortAudio reinitialization or replacement construction.
    """
    app = _app(with_transcriber=True)
    app._sync_info_bar = MagicMock()  # type: ignore[method-assign]
    app.state = AppState.RECORDING
    app._session = MagicMock()
    app._sys_tee_active = False
    app._sys_standalone_active = True
    app._mic_muted = False
    app._sys_muted = False
    app._mic_device_id = 1
    app._ca_device_count = 3
    app._ca_device_uids = frozenset({"uid-1", "uid-2", "uid-3"})
    app._batch = MagicMock()
    app._warn_transcript = MagicMock()  # type: ignore[method-assign]
    app._set_status = MagicMock()  # type: ignore[method-assign]

    old_aec = MagicMock()
    old_aec.aggregate_uid = "aggregate-old"
    old_aec.stop.side_effect = RuntimeError("AEC stop failed")
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    app._aec_capture = old_aec
    app._audio_recorder = old_mic
    app._sys_capture = old_sys
    _install_sync_teardown(app)

    with (
        patch("scarecrow._coreaudio.list_device_ids", return_value=[1, 2, 4]),
        patch(
            "scarecrow._coreaudio.get_string_property",
            side_effect=lambda device_id, _selector: f"uid-{device_id}",
        ),
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        assert app._sync_audio_devices_if_stale() is True

    old_aec.stop.assert_called_once()
    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    mock_create_mta.assert_not_called()
    mock_refresh_devices.assert_not_called()
    assert app._rotation_pending is False
    app._warn_transcript.assert_called_once()


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.audio_tap.destroy_mic_tap_aggregate")
@patch("scarecrow.audio_tap.create_mic_tap_aggregate")
@patch("scarecrow.devices.refresh_devices")
@patch("scarecrow.capture.AudioRecorder")
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_task_b3_cv2_no_silent_retry_when_aggregate_returns_none(
    mock_session,
    mock_rec,
    mock_sac,
    mock_capture_rec,
    mock_refresh_devices,
    mock_create_mta,
    mock_destroy_mta,
    mock_aec_cls,
) -> None:
    """Task B.3 CV-2: EchoCancelledCapture is NOT called when
    create_mic_tap_aggregate() returns None --
    prevents the internal aggregate retry from killing live streams.
    """
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    mock_aec_cls.return_value = _vc_ok_aec()

    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    mock_refresh_devices.return_value = DeviceRefreshResult(
        new_tap_idx=3,
        new_mic_device_id=None,
        mic_recorder=new_mic,
        sys_capture=new_sys,
    )

    mock_create_mta.return_value = None

    with (
        patch("scarecrow._coreaudio.list_device_ids") as mock_ids,
        patch.dict("sys.modules", {"sounddevice": MagicMock()}),
    ):
        mock_ids.return_value = [1, 2, 3, 4]
        async with _sys_app().run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause(delay=0.3)
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            assert app.state is AppState.RECORDING

            mock_aec_cls.reset_mock()
            app._mic_muted = False
            app._aec_capture = _vc_ok_aec()

            mock_ids.return_value = [1, 2, 3]  # topology changed

            refreshed = app._sync_audio_devices_if_stale()
            await pilot.app.workers.wait_for_complete()

            assert refreshed is True
            assert app._aec_capture is None, (
                "CV-2 guard must leave _aec_capture=None when fresh_aec is None"
            )

    mock_aec_cls.assert_not_called()
    mock_destroy_mta.assert_not_called()
