"""Shared helpers and fixtures for the test_recorder_* test modules."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.capture_gain import WriterQueueItem


def spy_queued_items(recorder) -> list[WriterQueueItem]:
    """Capture items delivered to recorder._write_queue.

    Each item is a tuple whose first element is its tag ("audio" or "silence").
    """
    queued: list[WriterQueueItem] = []
    original_put = recorder._write_queue.put_nowait

    def recording_put(item):
        queued.append(item)
        return original_put(item)

    recorder._write_queue.put_nowait = recording_put
    return queued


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
    import soundfile as real_sf

    mock = MagicMock()
    mock.LibsndfileError = real_sf.LibsndfileError
    mock.SoundFileError = real_sf.SoundFileError
    mock_file = MagicMock()
    mock.SoundFile.return_value = mock_file
    with patch.dict("sys.modules", {"soundfile": mock}):
        yield mock, mock_file
