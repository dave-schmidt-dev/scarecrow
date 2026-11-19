"""Basic state machine (start/pause/resume/stop) and stream/file I/O wiring."""

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from scarecrow.recorder import AudioRecorder
from tests._recorder_support import mock_sd as mock_sd
from tests._recorder_support import mock_sf as mock_sf
from tests._recorder_support import output_path as output_path
from tests._recorder_support import spy_queued_items


def test_initial_state_not_recording(output_path: Path, mock_sd, mock_sf) -> None:
    """Recorder starts in a non-recording, non-paused state."""
    recorder = AudioRecorder(output_path)
    assert not recorder.is_recording
    assert not recorder.is_paused


def test_start_transitions_to_recording(output_path: Path, mock_sd, mock_sf) -> None:
    """start() transitions is_recording to True."""
    recorder = AudioRecorder(output_path)
    recorder.start()
    assert recorder.is_recording
    assert not recorder.is_paused


def test_pause_transitions_to_paused(output_path: Path, mock_sd, mock_sf) -> None:
    """pause() sets is_paused to True while still recording."""
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.pause()
    assert recorder.is_recording
    assert recorder.is_paused


def test_resume_clears_paused(output_path: Path, mock_sd, mock_sf) -> None:
    """resume() clears is_paused."""
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.pause()
    recorder.resume()
    assert recorder.is_recording
    assert not recorder.is_paused


def test_stop_transitions_to_stopped(output_path: Path, mock_sd, mock_sf) -> None:
    """stop() sets is_recording to False."""
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.stop()
    assert not recorder.is_recording


def test_stop_returns_output_path(output_path: Path, mock_sd, mock_sf) -> None:
    """stop() returns the WAV file path."""
    recorder = AudioRecorder(output_path)
    recorder.start()
    result = recorder.stop()
    assert result == output_path


def test_start_opens_soundfile_with_correct_params(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """start() opens SoundFile with PCM_16 subtype, correct sample rate and channels."""
    mock_sf_module, _ = mock_sf
    recorder = AudioRecorder(output_path, sample_rate=44100, channels=1)
    recorder.start()
    mock_sf_module.SoundFile.assert_called_once_with(
        output_path,
        mode="w",
        samplerate=44100,
        channels=1,
        subtype="PCM_16",
    )
    recorder.stop()


def test_start_opens_input_stream(output_path: Path, mock_sd, mock_sf) -> None:
    """start() opens a sounddevice InputStream."""
    mock_sd_module, mock_stream = mock_sd
    recorder = AudioRecorder(output_path, sample_rate=44100, channels=1)
    recorder.start()
    mock_sd_module.InputStream.assert_called_once()
    mock_stream.start.assert_called_once()
    recorder.stop()


def test_stop_closes_stream_and_file(output_path: Path, mock_sd, mock_sf) -> None:
    """stop() must close both the stream and the sound file."""
    _, mock_stream = mock_sd
    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.stop()
    mock_stream.stop.assert_called_once()
    mock_stream.close.assert_called_once()
    mock_file.close.assert_called()


def test_callback_writes_audio_when_recording(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Callback must enqueue audio data which the writer thread writes to file."""
    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)
    recorder.start()

    indata = np.zeros((1024, 1), dtype="int16")
    recorder._callback(indata, 1024, None, None)

    # stop() joins the writer thread, ensuring all queued data is written
    recorder.stop()
    assert mock_file.write.call_count >= 1
    written = mock_file.write.call_args[0][0]
    assert written.shape == (1024, 1)


def test_capture_progress_separates_callbacks_from_successful_writes(
    output_path: Path, mock_sd, mock_sf
) -> None:
    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder._callback(np.zeros((32, 1), dtype="int16"), 32, None, None)
    recorder.stop()

    progress = recorder.capture_progress
    assert progress["frame_count"] == 1
    assert progress["first_frame_at"] > 0
    assert progress["write_count"] == 1
    assert progress["last_write_at"] > 0
    mock_file.write.assert_called_once()


def test_failed_write_does_not_advance_successful_progress(
    output_path: Path, mock_sd, mock_sf
) -> None:
    recorder = AudioRecorder(output_path)
    recorder._sound_file = mock_sf[1]
    mock_sf[1].write.side_effect = OSError("disk full")

    recorder._write_chunk(np.zeros((8, 1), dtype="int16"), MagicMock())

    progress = recorder.capture_progress
    assert progress["write_count"] == 0
    assert progress["write_failed"] is True


def test_callback_writes_silence_when_paused(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Callback must enqueue silence (zeros) when paused, written to file."""
    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.pause()

    indata = np.ones((1024, 1), dtype="int16") * 1000
    recorder._callback(indata, 1024, None, None)

    # stop() joins the writer thread, ensuring silence was flushed to file
    recorder.stop()
    assert mock_file.write.call_count >= 1
    written = mock_file.write.call_args[0][0]
    assert np.all(written == 0)


def test_callback_does_nothing_when_stopped(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Callback must not enqueue after stop() is called."""
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.stop()

    indata = np.zeros((1024, 1), dtype="int16")
    recorder._callback(indata, 1024, None, None)

    assert recorder._write_queue.empty()


def test_start_is_idempotent(output_path: Path, mock_sd, mock_sf) -> None:
    """Calling start() twice does not open a second stream."""
    mock_sd_module, _ = mock_sd
    recorder = AudioRecorder(output_path)
    recorder.start()
    recorder.start()
    assert mock_sd_module.InputStream.call_count == 1
    recorder.stop()


def test_start_paused_true_callback_queues_silence_buffer_seconds_zero(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """After start(paused=True), one delivered callback with nonzero input queues

    one writer item whose kind equals "silence" and the recorder's
    buffer_seconds equals 0.0.
    """
    recorder = AudioRecorder(output_path)
    recorder.start(paused=True)
    queued_items = spy_queued_items(recorder)

    nonzero_input = np.ones((1024, 1), dtype="int16") * 1000
    recorder._callback(nonzero_input, 1024, None, None)

    assert len(queued_items) == 1
    assert queued_items[0][0] == "silence"
    assert recorder.buffer_seconds == 0.0
    recorder.stop()


def test_start_no_args_callback_nonzero_input_queues_zero_silence(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """After start() with no arguments, one delivered callback with nonzero input

    queues one writer item and the count of queued items of kind "silence"
    equals 0.
    """
    recorder = AudioRecorder(output_path)
    recorder.start()
    queued_items = spy_queued_items(recorder)

    nonzero_input = np.ones((1024, 1), dtype="int16") * 1000
    recorder._callback(nonzero_input, 1024, None, None)

    assert len(queued_items) == 1
    assert queued_items[0][0] == "audio"
    recorder.stop()


def test_start_paused_true_then_resume_callback_queues_zero_silence(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """After start(paused=True) then resume(), one delivered callback with nonzero input

    queues one writer item and the count of queued items of kind "silence"
    equals 0.
    """
    recorder = AudioRecorder(output_path)
    recorder.start(paused=True)
    recorder.resume()
    queued_items = spy_queued_items(recorder)

    nonzero_input = np.ones((1024, 1), dtype="int16") * 1000
    recorder._callback(nonzero_input, 1024, None, None)

    assert len(queued_items) == 1
    assert queued_items[0][0] == "audio"
    recorder.stop()
