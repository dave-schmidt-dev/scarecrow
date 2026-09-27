"""
#34/#37 fast-detect: is_stream_dead and callback_stalled wired into _check_device_loss,
plus the AudioRecorder.is_stream_dead/is_stream_active properties themselves via the
_StreamStub double.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import sounddevice as sd

from scarecrow import (
    devices,
)
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.recorder import AudioRecorder
from tests.helpers import (
    _install_sync_teardown,
    _mock_recorder,
    _mock_transcriber,
)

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
