"""Unit tests for scarecrow.capture, in isolation.

No Textual App involved and no real PortAudio/CoreAudio touched — every
function is exercised directly with fake recorders (mirroring how
tests/test_devices.py fakes ``AudioRecorder``/``SystemAudioCapture``). See
``scarecrow/capture.py``'s module docstring for the app.py methods each
function replaces.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow import capture
from tests.helpers import _mock_recorder, _mock_sys_capture

# ---------------------------------------------------------------------------
# build_recorders_for_segment()
# ---------------------------------------------------------------------------


def _cfg() -> MagicMock:
    return MagicMock(RECORDING_SAMPLE_RATE=16000, SYS_GAIN=1.5)


def _session(mic_path="/tmp/seg2.wav", sys_path="/tmp/seg2_sys.wav") -> MagicMock:
    session = MagicMock()
    session.audio_path_for_segment.return_value = Path(mic_path)
    session.audio_sys_path_for_segment.return_value = Path(sys_path)
    return session


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.capture.AudioRecorder")
def test_build_recorders_for_segment_builds_both(mock_rec_cls, mock_sac_cls) -> None:
    mic_recorder = _mock_recorder()
    sys_capture = _mock_sys_capture()
    mock_rec_cls.return_value = mic_recorder
    mock_sac_cls.return_value = sys_capture
    cfg = _cfg()

    tap_handle = MagicMock(device_index=3)
    result = capture.build_recorders_for_segment(
        _session(),
        cfg,
        2,
        mic_device_id=7,
        tap_handle=tap_handle,
    )

    assert isinstance(result, capture.BuiltRecorders)
    assert result.mic_recorder is mic_recorder
    assert result.sys_capture is sys_capture
    mock_rec_cls.assert_called_once_with(
        output_path=Path("/tmp/seg2.wav"),
        sample_rate=16000,
        device=7,
        cfg=cfg,
    )
    mic_recorder.start.assert_called_once()
    sys_capture.start.assert_called_once()
    assert sys_capture._gain == 1.5


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.capture.AudioRecorder")
def test_build_recorders_for_segment_mic_failure_still_builds_sys(
    mock_rec_cls, mock_sac_cls
) -> None:
    """Real builder: a mic construction failure must not stop sys from
    building (INV-4)."""
    mock_rec_cls.side_effect = RuntimeError("mic hardware unavailable")
    mock_sac_cls.return_value = _mock_sys_capture()

    tap_handle = MagicMock(device_index=3)
    result = capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        tap_handle=tap_handle,
    )

    assert result.mic_recorder is None
    assert result.sys_capture is not None


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.capture.AudioRecorder")
def test_build_recorders_for_segment_sys_failure_still_builds_mic(
    mock_rec_cls, mock_sac_cls
) -> None:
    """Real builder: a sys construction failure must not stop mic from
    building (INV-4)."""
    mock_rec_cls.return_value = _mock_recorder()
    mock_sac_cls.side_effect = RuntimeError("sys tap unavailable")

    tap_handle = MagicMock(device_index=3)
    result = capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        tap_handle=tap_handle,
    )

    assert result.mic_recorder is not None
    assert result.sys_capture is None


def test_build_recorders_for_segment_session_none_returns_both_none() -> None:
    result = capture.build_recorders_for_segment(
        None,
        _cfg(),
        2,
        mic_device_id=7,
        tap_handle=MagicMock(device_index=3),
    )

    assert result.mic_recorder is None
    assert result.sys_capture is None


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.capture.AudioRecorder")
def test_build_recorders_for_segment_no_tap_handle_skips_sys(
    mock_rec_cls, mock_sac_cls
) -> None:
    mock_rec_cls.return_value = _mock_recorder()

    result = capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        tap_handle=None,
    )

    assert result.mic_recorder is not None
    assert result.sys_capture is None
    mock_sac_cls.assert_not_called()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.capture.AudioRecorder")
def test_build_recorders_for_segment_tap_device_index_override_wins(
    mock_rec_cls, mock_sac_cls
) -> None:
    """F1 / stale-index guard (2026-07-17 fix): when ``tap_device_index`` is
    given, it must be used INSTEAD of ``tap_handle.device_index`` — a caller
    that re-resolved the tap index off-loop (e.g. after a PortAudio cycle)
    would otherwise reopen the stale, pre-renumbering index.

    Negative-control verified: reverting the selection in capture.py to
    always use ``tap_handle.device_index`` (dropping the override) makes
    this test fail (device=8 instead of device=99) before reverting back.
    """
    mock_rec_cls.return_value = _mock_recorder()
    mock_sac_cls.return_value = _mock_sys_capture()
    tap_handle = MagicMock(device_index=8)  # stale — must be overridden

    capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        tap_handle=tap_handle,
        tap_device_index=99,
    )

    assert mock_sac_cls.call_args.kwargs["device"] == 99


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.capture.AudioRecorder")
def test_build_recorders_for_segment_tap_device_index_falls_back_to_handle(
    mock_rec_cls, mock_sac_cls
) -> None:
    """When ``tap_device_index`` is omitted (None), fall back to
    ``tap_handle.device_index`` — the normal, non-refresh path."""
    mock_rec_cls.return_value = _mock_recorder()
    mock_sac_cls.return_value = _mock_sys_capture()
    tap_handle = MagicMock(device_index=8)

    capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        tap_handle=tap_handle,
    )

    assert mock_sac_cls.call_args.kwargs["device"] == 8


# ---------------------------------------------------------------------------
# finalize_rotation_worker()
# ---------------------------------------------------------------------------


def test_finalize_rotation_worker_stops_both_and_builds() -> None:
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    build_recorders = MagicMock(return_value=(new_mic, new_sys))
    tap_handle = MagicMock(device_index=3)

    result = capture.finalize_rotation_worker(
        old_mic, old_sys, build_recorders, 5, 7, tap_handle
    )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    build_recorders.assert_called_once_with(5, mic_device_id=7, tap_handle=tap_handle)
    assert isinstance(result, capture.BuiltRecorders)
    assert result.mic_recorder is new_mic
    assert result.sys_capture is new_sys


def test_finalize_rotation_worker_tolerates_none_old_recorders() -> None:
    """Both old recorders absent must not raise — mirrors the truthiness
    checks (``if old_mic_recorder:`` / ``if old_sys_capture:``) in the
    original."""
    build_recorders = MagicMock(return_value=(None, None))

    result = capture.finalize_rotation_worker(
        None, None, build_recorders, 1, None, None
    )

    assert result.mic_recorder is None
    assert result.sys_capture is None
    build_recorders.assert_called_once_with(1, mic_device_id=None, tap_handle=None)


def test_finalize_rotation_worker_suppresses_stop_exceptions() -> None:
    """A failed ``.stop()`` on either old recorder must be logged, not
    raised, and must not prevent the build from proceeding.

    Negative-control verified: removing the try/except around either stop()
    call in capture.py makes this test raise (instead of returning
    normally) before reverting.
    """
    old_mic = _mock_recorder()
    old_mic.stop.side_effect = RuntimeError("PortAudio stream already closed")
    old_sys = _mock_sys_capture()
    old_sys.stop.side_effect = RuntimeError("CoreAudio tap already torn down")
    build_recorders = MagicMock(return_value=(_mock_recorder(), _mock_sys_capture()))

    result = capture.finalize_rotation_worker(
        old_mic, old_sys, build_recorders, 2, None, None
    )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    build_recorders.assert_called_once()
    assert result.mic_recorder is not None
    assert result.sys_capture is not None


def test_finalize_rotation_worker_stops_mic_before_sys_before_build() -> None:
    """Pin the worker body's real call order: stop mic, then sys, then
    build — mirrors ``_finalize_rotation``'s original ``_blocking`` closure.

    Negative-control verified: swapping the mic-stop/sys-stop order in
    capture.py made the journal assertion below fail before reverting.
    """
    journal: list[str] = []

    old_mic = _mock_recorder()
    old_mic.stop.side_effect = lambda: journal.append("stop-mic")
    old_sys = _mock_sys_capture()
    old_sys.stop.side_effect = lambda: journal.append("stop-sys")

    def _build_recorders(*_args, **_kwargs):
        journal.append("build")
        return _mock_recorder(), _mock_sys_capture()

    capture.finalize_rotation_worker(old_mic, old_sys, _build_recorders, 3, None, None)

    assert journal == ["stop-mic", "stop-sys", "build"]


def test_finalize_rotation_worker_can_defer_sys_stop_until_holder_swap() -> None:
    """Tee rotation leaves the old writer open until the loop swaps targets."""
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    build_recorders = MagicMock(return_value=(_mock_recorder(), _mock_sys_capture()))

    capture.finalize_rotation_worker(
        old_mic,
        old_sys,
        build_recorders,
        3,
        None,
        None,
        defer_sys_stop=True,
    )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_not_called()
    build_recorders.assert_called_once()
