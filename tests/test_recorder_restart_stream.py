"""Regression tests for AudioRecorder.restart_stream()'s safe-reconstruction
ordering (INV-4).

Mirrors the pattern already covered for the sibling implementations:
- tests/test_sys_audio.py::
  test_sys_restart_stream_start_failure_leaves_stream_assigned_for_cleanup
- tests/test_aec_capture.py::
  test_restart_stream_start_failure_leaves_stream_assigned_for_cleanup

Those cover a start() failure (constructed stream retained for cleanup).
This file covers the other half of the ordering: a construction failure
(``sd.InputStream(...)`` itself raising) must leave ``self._stream`` as
``None`` -- never the old, now-closed stream, and never a half-built object.
Without the fix, the old code assigned ``self._stream = sd.InputStream(...)``
directly; if the constructor raised, the old (already .stop()/.close()'d)
stream object was left in place, and callers checking
``self._stream is not None`` would wrongly believe recording was still
active.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.recorder import AudioRecorder


@pytest.fixture()
def output_path(tmp_path: Path) -> Path:
    return tmp_path / "audio.wav"


@pytest.fixture()
def mock_sd():
    """Patch sounddevice so no real audio hardware is touched."""
    mock = MagicMock()
    mock_stream = MagicMock()
    mock.InputStream.return_value = mock_stream
    with patch.dict("sys.modules", {"sounddevice": mock}):
        yield mock, mock_stream


@pytest.fixture()
def mock_sf():
    """Patch soundfile so no real files are written."""
    mock = MagicMock()
    mock_file = MagicMock()
    mock.SoundFile.return_value = mock_file
    with patch.dict("sys.modules", {"soundfile": mock}):
        yield mock, mock_file


def test_restart_stream_construction_failure_leaves_stream_none(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """INV-4: if constructing the replacement stream raises, self._stream
    must end up None -- not the old (already stopped/closed) stream object.

    Regression: the old code did ``self._stream = sd.InputStream(...)``
    directly, so a raise there left self._stream pointing at the stale,
    already-closed stream from before the restart, and any caller checking
    ``self._stream is not None`` would wrongly conclude recording was active.
    """
    mock_sd_module, old_stream = mock_sd
    recorder = AudioRecorder(output_path, device=7)
    recorder.start()
    assert recorder._stream is old_stream

    # The next construction attempt blows up entirely (never returns an
    # object) -- simulates e.g. PortAudio refusing the device outright.
    mock_sd_module.InputStream.side_effect = RuntimeError("no such device")

    with pytest.raises(RuntimeError, match="no such device"):
        recorder.restart_stream()

    assert recorder._stream is None, (
        "a construction failure must leave self._stream None, not the old "
        "closed stream or a partial object"
    )
    # The old stream must have been torn down on the way in.
    old_stream.stop.assert_called_once()
    old_stream.close.assert_called_once()


def test_restart_stream_success_points_at_new_stream(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """On a successful restart, self._stream must point at the newly
    constructed stream object (not the old one, not None)."""
    mock_sd_module, _ = mock_sd
    recorder = AudioRecorder(output_path, device=7)
    recorder.start()
    old_stream = recorder._stream

    new_stream = MagicMock(name="new_stream")
    mock_sd_module.InputStream.return_value = new_stream

    recorder.restart_stream()

    assert recorder._stream is new_stream
    assert recorder._stream is not old_stream
    new_stream.start.assert_called_once()
    recorder.stop()
