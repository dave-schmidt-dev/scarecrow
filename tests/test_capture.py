"""Tests for aggregate-fed segment recorder construction and rotation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow import capture
from tests.helpers import _mock_recorder, _mock_sys_capture


def _cfg() -> MagicMock:
    return MagicMock(RECORDING_SAMPLE_RATE=16000, SYS_GAIN=1.5)


def _session() -> MagicMock:
    session = MagicMock()
    session.audio_path_for_segment.return_value = Path("/tmp/seg2.wav")
    session.audio_sys_path_for_segment.return_value = Path("/tmp/seg2_sys.wav")
    return session


@patch("scarecrow.capture_factories.segment_system_capture_factory")
@patch("scarecrow.capture_factories.segment_recorder_factory")
def test_build_recorders_starts_mic_and_aggregate_writer(mock_rec_cls, mock_sys_cls):
    mic = _mock_recorder()
    sys_capture = _mock_sys_capture()
    mock_rec_cls.return_value = mic
    mock_sys_cls.return_value = sys_capture

    result = capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        sys_audio_enabled=True,
        aggregate_sample_rate=48000,
    )

    assert result == capture.BuiltRecorders(mic, sys_capture)
    mock_rec_cls.assert_called_once_with(
        output_path=Path("/tmp/seg2.wav"),
        sample_rate=16000,
        device=7,
        cfg=mock_rec_cls.call_args.kwargs["cfg"],
    )
    mock_sys_cls.assert_called_once_with(
        output_path=Path("/tmp/seg2_sys.wav"), sample_rate=48000
    )
    mic.start.assert_called_once()
    sys_capture.start.assert_called_once()
    assert sys_capture._gain == 1.5


@patch("scarecrow.capture_factories.segment_system_capture_factory")
@patch("scarecrow.capture_factories.segment_recorder_factory")
def test_builder_keeps_mic_when_sys_writer_fails(mock_rec_cls, mock_sys_cls):
    mic = _mock_recorder()
    mock_rec_cls.return_value = mic
    mock_sys_cls.side_effect = RuntimeError("writer unavailable")

    result = capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        sys_audio_enabled=True,
        aggregate_sample_rate=48000,
    )

    assert result.mic_recorder is mic
    assert result.sys_capture is None


@patch("scarecrow.capture_factories.segment_system_capture_factory")
@patch("scarecrow.capture_factories.segment_recorder_factory")
def test_builder_keeps_sys_when_mic_fails(mock_rec_cls, mock_sys_cls):
    mock_rec_cls.side_effect = RuntimeError("mic unavailable")
    sys_capture = _mock_sys_capture()
    mock_sys_cls.return_value = sys_capture

    result = capture.build_recorders_for_segment(
        _session(),
        _cfg(),
        2,
        mic_device_id=7,
        sys_audio_enabled=True,
        aggregate_sample_rate=48000,
    )

    assert result.mic_recorder is None
    assert result.sys_capture is sys_capture


def test_builder_requires_aggregate_rate_when_sys_enabled():
    result = capture.build_recorders_for_segment(
        None, _cfg(), 1, mic_device_id=None, sys_audio_enabled=True
    )
    assert result == capture.BuiltRecorders(None, None)


@patch("scarecrow.capture_factories.segment_recorder_factory")
def test_builder_skips_sys_writer_when_disabled(mock_rec_cls):
    mic = _mock_recorder()
    mock_rec_cls.return_value = mic

    with patch(
        "scarecrow.capture_factories.segment_system_capture_factory"
    ) as mock_sys_cls:
        result = capture.build_recorders_for_segment(
            _session(), _cfg(), 1, mic_device_id=None, sys_audio_enabled=False
        )

    assert result.mic_recorder is mic
    assert result.sys_capture is None
    mock_sys_cls.assert_not_called()


def test_rotation_worker_stops_mic_but_leaves_old_sys_until_swap():
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    build = MagicMock(return_value=(new_mic, new_sys))

    result = capture.finalize_rotation_worker(old_mic, old_sys, build, 5, 7)

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_not_called()
    build.assert_called_once_with(5, mic_device_id=7)
    assert result == capture.BuiltRecorders(new_mic, new_sys)


def test_rotation_worker_tolerates_stop_failure_and_missing_recorders():
    old_mic = _mock_recorder()
    old_mic.stop.side_effect = RuntimeError("already stopped")
    build = MagicMock(return_value=(None, None))

    result = capture.finalize_rotation_worker(old_mic, None, build, 1, None)

    old_mic.stop.assert_called_once()
    build.assert_called_once_with(1, mic_device_id=None)
    assert result == capture.BuiltRecorders(None, None)
