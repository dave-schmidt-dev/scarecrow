"""Unit tests for AudioRecorder using mocked sounddevice."""

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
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
    import soundfile as real_sf

    mock = MagicMock()
    mock.LibsndfileError = real_sf.LibsndfileError
    mock.SoundFileError = real_sf.SoundFileError
    mock_file = MagicMock()
    mock.SoundFile.return_value = mock_file
    with patch.dict("sys.modules", {"soundfile": mock}):
        yield mock, mock_file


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


def test_peak_level_returns_correct_value(output_path: Path, mock_sd, mock_sf) -> None:
    """peak_level property returns the value set by the callback, under lock."""
    recorder = AudioRecorder(output_path)
    recorder.start()

    indata = np.full((1024, 1), 32767, dtype="int16")
    recorder._callback(indata, 1024, None, None)

    assert recorder.peak_level == pytest.approx(32767 / 32768.0)
    recorder.stop()


def test_drain_to_silence_returns_none_when_empty(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence must return None when the audio buffer is empty."""
    recorder = AudioRecorder(output_path)
    recorder.start()

    result = recorder.drain_to_silence()

    assert result is None
    recorder.stop()


def test_drain_to_silence_drains_at_silence_boundary(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence must return audio up to the silence boundary."""
    from scarecrow.config import Config

    cfg = Config(
        SAMPLE_RATE=16000,
        RECORDING_SAMPLE_RATE=16000,
        VAD_MIN_SILENCE_MS=750,
    )
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # Inject loud chunks followed by silent ones.
    # VAD_MIN_SILENCE_MS=750ms; at 16000 Hz with 1600-sample chunks (0.1s each),
    # min_silent_chunks = ceil(750ms / 100ms) = 8.  We need 7 loud + 8 silent
    # so the silence boundary is found mid-buffer (silence_end > 0).
    loud_chunk = np.full((1600, 1), 16000, dtype="int16")
    silent_chunk = np.zeros((1600, 1), dtype="int16")

    with recorder._buffer_lock:
        for _ in range(7):
            recorder._audio_chunks.append(loud_chunk.copy())
            recorder._chunk_energies.append(0.5)  # loud — well above threshold
        for _ in range(8):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)  # silent — below threshold

    result = recorder.drain_to_silence()

    # Should have drained something (loud portion up to or through silence)
    assert result is not None
    audio, energies = result
    assert len(audio) > 0
    assert isinstance(energies, list)
    recorder.stop()


def test_buffer_seconds_reflects_buffered_audio(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """buffer_seconds must return the correct duration based on buffered audio."""
    from scarecrow.config import Config

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # Inject 1600 samples at 16000 Hz = 0.1 seconds
    chunk = np.zeros((1600, 1), dtype="int16")
    with recorder._buffer_lock:
        recorder._audio_chunks.append(chunk)
        recorder._chunk_energies.append(0.0)

    assert recorder.buffer_seconds == pytest.approx(0.1)
    recorder.stop()


def test_drain_to_silence_uses_ceil_for_silence_chunks(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence must use ceiling division for min_silent_chunks.

    Regression: BUG floor division underestimates required silence with
    non-even chunk sizes. With 1700-sample chunks at 16kHz, 600ms silence
    requires ceil(9600/1700)=6 chunks, not floor(9600/1700)=5.
    """
    from scarecrow.config import Config

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # Use 1700-sample chunks (non-even division with 600ms silence at 16kHz)
    # min_silence_samples = 16000 * 600 / 1000 = 9600
    # floor(9600 / 1700) = 5 chunks = 531ms (WRONG - less than 600ms)
    # ceil(9600 / 1700) = 6 chunks = 637ms (CORRECT - at least 600ms)
    loud_chunk = np.full((1700, 1), 16000, dtype="int16")
    silent_chunk = np.zeros((1700, 1), dtype="int16")

    # 7 loud chunks + exactly 5 silent chunks
    # With floor division (bug): 5 >= 5, would drain
    # With ceil division (fix): 5 < 6, should NOT drain (not enough silence)
    with recorder._buffer_lock:
        for _ in range(7):
            recorder._audio_chunks.append(loud_chunk.copy())
            recorder._chunk_energies.append(0.5)
        for _ in range(5):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)

    # Total audio: 12 * 1700 / 16000 = 1.275s (above 0.5s minimum)
    # But only 5 silent chunks = 531ms < 600ms required
    # With the ceil fix, this should NOT drain (returns None or hard-drain if > max)
    # Since 1.275s < 30s max, it should return None
    result = recorder.drain_to_silence(min_silence_ms=600)
    assert result is None, (
        "drain_to_silence with 5 silent chunks at 1700 samples should NOT drain "
        "(ceil(9600/1700)=6 chunks required, only 5 provided)"
    )

    # Now add the 6th silent chunk — should drain
    with recorder._buffer_lock:
        recorder._audio_chunks.append(silent_chunk.copy())
        recorder._chunk_energies.append(0.0)

    result = recorder.drain_to_silence(min_silence_ms=600)
    assert result is not None, (
        "drain_to_silence with 6 silent chunks at 1700 samples SHOULD drain "
        "(ceil(9600/1700)=6 chunks required, 6 provided)"
    )
    recorder.stop()


def test_leading_silence_trimmed_trailing_speech_preserved(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Leading silent chunks are trimmed; speech that follows is NOT discarded.

    Regression: the old silence_end==0 branch called .clear() on both buffers,
    dropping any loud chunks that came AFTER the leading silence run.
    """
    from scarecrow.config import Config

    cfg = Config(
        SAMPLE_RATE=16000,
        RECORDING_SAMPLE_RATE=16000,
        VAD_MIN_SILENCE_MS=750,
    )
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # At 16000 Hz with 1600-sample chunks (0.1 s each):
    # min_silent_chunks = ceil(750 ms / 100 ms) = 8.
    # Buffer layout: 8 silent chunks then 2 loud chunks (total 1.0 s).
    # Scanning backward hits loud chunks first (resets consecutive count),
    # then 8 silent chunks → silence_end = 0, consecutive_silent = 8.
    loud_chunk = np.full((1600, 1), 16000, dtype="int16")
    silent_chunk = np.zeros((1600, 1), dtype="int16")
    n_silent = 8
    n_loud = 2

    with recorder._buffer_lock:
        for _ in range(n_silent):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)
        for _ in range(n_loud):
            recorder._audio_chunks.append(loud_chunk.copy())
            recorder._chunk_energies.append(0.5)

    result = recorder.drain_to_silence()

    # Must return None (the silence boundary is at the start — no segment to emit)
    assert result is None, (
        "drain_to_silence should return None when silence is at start"
    )
    # The loud chunks that followed the silence MUST still be in the buffer
    assert len(recorder._audio_chunks) == n_loud, (
        f"Expected {n_loud} loud chunks remaining, got {len(recorder._audio_chunks)}"
    )
    assert len(recorder._chunk_energies) == n_loud
    recorder.stop()


def test_callback_survives_unexpected_exception(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Callback must not crash on unexpected errors."""
    import threading

    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)

    # Block the writer thread so we can fill the queue without it draining
    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    recorder.start()

    # Inject one item to engage the writer thread and then block it inside
    # slow_write — at this point the writer has dequeued that 1 item, so the
    # queue is empty and we can fill all WRITER_QUEUE_SIZE slots.
    recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))
    release.wait(timeout=2)  # wait until writer is blocked inside slow_write

    # Fill queue to capacity (writer is blocked, won't drain these)
    import scarecrow.config as cfg

    for _ in range(cfg.WRITER_QUEUE_SIZE):
        recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))

    indata = np.ones((1024, 1), dtype="int16") * 1000
    # Should not crash even with queue full
    recorder._callback(indata, 1024, None, None)

    # Audio is dropped but transcription buffer still gets it
    assert len(recorder._audio_chunks) == 1

    # Unblock writer so stop() can complete
    block.set()
    mock_file.write.side_effect = None
    recorder.stop()


def test_writer_thread_flushes_on_stop(output_path: Path, mock_sd, mock_sf) -> None:
    """Writer thread must write all queued audio before stop() returns."""
    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)
    recorder.start()

    # Enqueue several chunks via the callback
    for _ in range(5):
        indata = np.ones((1024, 1), dtype="int16") * 500
        recorder._callback(indata, 1024, None, None)

    recorder.stop()

    # Writer thread should have written all 5 chunks
    assert mock_file.write.call_count == 5


def test_writer_thread_handles_disk_error(output_path: Path, mock_sd, mock_sf) -> None:
    """Writer thread must set _disk_write_failed on OSError."""
    _, mock_file = mock_sf
    mock_file.write.side_effect = OSError("disk full")
    recorder = AudioRecorder(output_path)
    recorder.start()

    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)

    recorder.stop()

    assert recorder.disk_write_failed is True


def test_writer_thread_handles_assertion_error(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Writer thread must catch AssertionError and set disk_write_failed."""
    import time

    _, mock_file = mock_sf
    mock_file.write.side_effect = AssertionError("soundfile internal assertion failed")
    recorder = AudioRecorder(output_path)
    recorder.start()

    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)
    time.sleep(0.05)

    assert recorder.disk_write_failed is True
    recorder.stop()
    assert recorder._writer_crashed is False


def test_stop_bounded_when_writer_fails_libsndfile_error_and_queue_full(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """stop() must return within bound and set disk_write_failed on full queue."""
    import contextlib
    import queue
    import time

    import soundfile as sf

    _, mock_file = mock_sf
    mock_file.write.side_effect = sf.LibsndfileError("disk write failed")
    recorder = AudioRecorder(output_path)
    recorder._writer_join_timeout = 0.5
    recorder.start()

    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)
    time.sleep(0.05)

    while True:
        try:
            recorder._write_queue.put_nowait(("audio", np.zeros((1, 1), dtype="int16")))
        except queue.Full:
            break

    start_time = time.monotonic()
    stop_thread = threading.Thread(target=recorder.stop)
    stop_thread.start()
    stop_thread.join(timeout=1.5)
    elapsed = time.monotonic() - start_time

    try:
        assert not stop_thread.is_alive(), (
            "stop() hung on put(None) with full queue and dead writer"
        )
        assert elapsed <= recorder._writer_join_timeout + 0.5
        assert recorder.disk_write_failed is True
    finally:
        if stop_thread.is_alive():
            with contextlib.suppress(Exception):
                while not recorder._write_queue.empty():
                    recorder._write_queue.get_nowait()
            stop_thread.join(timeout=1.0)


def test_full_queue_shutdown_eventually_closes_after_writer_unblocks(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """A timed-out stop must still let the old writer drain and exit."""
    import queue

    _, mock_file = mock_sf
    entered = threading.Event()
    unblock = threading.Event()

    def blocked_write(_data):
        entered.set()
        unblock.wait(timeout=5)

    mock_file.write.side_effect = blocked_write
    recorder = AudioRecorder(output_path)
    recorder._writer_join_timeout = 0.1
    recorder.start()
    writer = recorder._writer_thread
    recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))
    assert entered.wait(timeout=2)
    while True:
        try:
            recorder._write_queue.put_nowait(("audio", np.zeros((1, 1), dtype="int16")))
        except queue.Full:
            break
    queued_chunks = recorder._write_queue.qsize() + 1
    marker = output_path.with_name(output_path.name + ".incomplete")

    try:
        recorder.stop()
        assert recorder.disk_write_failed is True
        assert writer is not None and writer.is_alive()
        assert marker.exists()
    finally:
        unblock.set()
        if writer is not None:
            writer.join(timeout=3)

    assert writer is not None and not writer.is_alive()
    assert mock_file.write.call_count == queued_chunks
    mock_file.close.assert_called_once()
    assert recorder.is_durably_closed is True
    assert not marker.exists()


def test_full_queue_sets_warning(output_path: Path, mock_sd, mock_sf) -> None:
    """A full write queue must set _disk_write_failed and a warning."""
    import threading

    _, mock_file = mock_sf
    recorder = AudioRecorder(output_path)

    # Block the writer thread so the queue stays full during the callback
    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    recorder.start()

    # Inject one item to engage the writer, then wait for it to block inside
    # slow_write — at this point the writer has dequeued that 1 item, so the
    # queue is empty and we can fill all WRITER_QUEUE_SIZE slots.
    recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))
    release.wait(timeout=2)

    import scarecrow.config as cfg

    # Fill queue to capacity (writer is blocked, won't drain these)
    for _ in range(cfg.WRITER_QUEUE_SIZE):
        recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))

    # Next callback should detect full queue
    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)

    assert recorder._disk_write_failed is True
    assert "queue full" in (recorder._last_warning or "").lower()

    # Unblock writer so stop() can complete
    block.set()
    mock_file.write.side_effect = None
    recorder.stop()


def test_stop_without_start_is_safe(output_path: Path, mock_sd, mock_sf) -> None:
    """stop() without start() must not crash."""
    recorder = AudioRecorder(output_path)
    recorder.stop()  # Should not raise


# ---------------------------------------------------------------------------
# Bug: batch transcription gets 44100Hz audio but Parakeet expects 16000Hz
# ---------------------------------------------------------------------------


def test_drain_buffer_returns_float32(tmp_path: Path) -> None:
    """drain_buffer must return float32 audio normalized to [-1, 1]."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=44100)
        recorder.start()

        # Simulate audio callback with int16 data
        indata = (np.random.randn(1024, 1) * 10000).astype("int16")
        recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        assert audio.dtype == np.float32
        assert audio.max() <= 1.0
        assert audio.min() >= -1.0
        recorder.stop()


def test_drain_buffer_resamples_to_stt_rate(tmp_path: Path) -> None:
    """drain_buffer downsamples 48kHz recording audio to 16kHz for STT."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=48000)

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=48000, cfg=cfg)
        recorder.start()

        # Simulate 1 second of audio at 48000Hz: 48 chunks of 1024 = 49152 samples
        for _ in range(48):
            indata = np.zeros((1024, 1), dtype="int16")
            recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        # Output should be ~1/3 of input length (16kHz vs 48kHz)
        assert len(audio) == pytest.approx(49152 // 3, rel=0.05)
        recorder.stop()


def test_finalize_audio_no_resample_when_rates_match(tmp_path: Path) -> None:
    """drain_buffer output length is unchanged when recording and STT rates match."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000, cfg=cfg)
        recorder.start()

        for _ in range(16):
            indata = np.zeros((1024, 1), dtype="int16")
            recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        assert len(audio) == 16 * 1024
        recorder.stop()


# ---------------------------------------------------------------------------
# Bug: audio buffer not populated (callback doesn't buffer when paused)
# ---------------------------------------------------------------------------


def test_callback_does_not_buffer_when_paused(tmp_path: Path) -> None:
    """Paused callback should NOT accumulate audio in the batch buffer."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        recorder.start()
        recorder.pause()

        indata = np.zeros((1024, 1), dtype="int16")
        recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is None


def test_callback_buffers_when_recording(tmp_path: Path) -> None:
    """Recording callback must accumulate audio in the batch buffer."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000, cfg=cfg)
        recorder.start()

        indata = np.ones((1024, 1), dtype="int16") * 500
        recorder._callback(indata, 1024, None, None)

        audio = recorder.drain_buffer()
        assert audio is not None
        assert len(audio) == 1024


# ---------------------------------------------------------------------------
# Bug: drain_buffer empties on second call (double-drain returns nothing)
# ---------------------------------------------------------------------------


def test_drain_buffer_empties_after_drain(tmp_path: Path) -> None:
    """drain_buffer should return None on second call with no new audio."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        recorder.start()

        indata = np.zeros((1024, 1), dtype="int16")
        recorder._callback(indata, 1024, None, None)

        first = recorder.drain_buffer()
        assert first is not None

        second = recorder.drain_buffer()
        assert second is None
        recorder.stop()


# ---------------------------------------------------------------------------
# Audio level meter: peak_level tracks mic input
# ---------------------------------------------------------------------------


def test_peak_level_updates_on_audio(tmp_path: Path) -> None:
    """peak_level should reflect the loudest sample in the last callback."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    # Explicit cfg so the test is isolated from global config mutations
    # (e.g. context-menu tests leaving MIC_GAIN=2.0 on the singleton).
    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000, MIC_GAIN=1.0)
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", cfg=cfg)
        recorder.start()

        assert recorder.peak_level == 0.0

        # Simulate loud audio (half of int16 max)
        indata = np.ones((1024, 1), dtype="int16") * 16384
        recorder._callback(indata, 1024, None, None)

        assert recorder.peak_level == pytest.approx(0.5, abs=0.01)
        recorder.stop()


def test_peak_level_zero_when_paused(tmp_path: Path) -> None:
    """peak_level should be 0 when paused."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000, MIC_GAIN=1.0)
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", cfg=cfg)
        recorder.start()
        recorder.pause()

        indata = np.ones((1024, 1), dtype="int16") * 16384
        recorder._callback(indata, 1024, None, None)

        assert recorder.peak_level == 0.0
        recorder.stop()


# ---------------------------------------------------------------------------
# Bug: drain_buffer overlap caused duplicate words in batch transcripts
# The 2s overlap meant the same words appeared at end of one batch and
# start of the next. drain_buffer must clear completely.
# ---------------------------------------------------------------------------


def test_drain_buffer_clears_completely(tmp_path: Path) -> None:
    """drain_buffer must return all audio and leave buffer empty — no overlap."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000)
        recorder.start()

        # Simulate 3 seconds of audio (48 chunks of 1024 = 49152 samples)
        for _ in range(48):
            indata = np.ones((1024, 1), dtype="int16") * 100
            recorder._callback(indata, 1024, None, None)

        first = recorder.drain_buffer()
        assert first is not None
        assert len(first) == 48 * 1024

        # Second drain must be empty — no overlap retained
        second = recorder.drain_buffer()
        assert second is None
        recorder.stop()


# ---------------------------------------------------------------------------
# Pre-gain FLAC invariant: disk=pre-gain, buffer=post-gain, RMS=pre-gain
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Bug: device-loss watchdog reverted explicit mic selections every tick.
# default_device_changed compared the current default against the *opened*
# device, so any hand-picked off-default mic looked "changed" on every 1s tick
# and restart_stream (which omitted device=) reverted it to the system default
# — the chosen mic never registered audio. (HISTORY 2026-06-25)
# ---------------------------------------------------------------------------


def test_default_device_changed_false_for_pinned_off_default_device(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """A pinned device that isn't the system default must not look 'changed'.

    This is the exact failure: user selects a non-default mic; the watchdog
    used to see default != opened and revert the selection within one tick.
    """
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]  # system default input is device 3
    recorder = AudioRecorder(output_path, device=7)  # user explicitly pinned 7
    recorder.start()

    # default (3) != opened (7), but 7 was an intentional pick — not a fault.
    assert recorder.default_device_changed is False
    recorder.stop()


def test_default_device_changed_true_when_tracking_default_shifts(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """With no pinned device, a genuine default shift must still be detected."""
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]
    recorder = AudioRecorder(output_path)  # device=None → follow the default
    recorder.start()

    assert recorder.default_device_changed is False  # unchanged so far

    mock_sd_module.default.device = [9, 5]  # default input moved 3 → 9
    assert recorder.default_device_changed is True
    recorder.stop()


def test_restart_stream_reopens_on_pinned_device(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """restart_stream must reopen on the pinned device, not the default.

    Regression: restart_stream omitted device=, so recovery silently reverted
    a hand-picked mic to the system default.
    """
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]
    recorder = AudioRecorder(output_path, device=7)
    recorder.start()
    mock_sd_module.InputStream.reset_mock()

    recorder.restart_stream()

    _, kwargs = mock_sd_module.InputStream.call_args
    assert kwargs["device"] == 7
    assert recorder._opened_device_id == 7
    recorder.stop()


def test_restart_stream_follows_default_when_unpinned(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Unpinned restart re-snapshots the new default and clears the change."""
    mock_sd_module, _ = mock_sd
    mock_sd_module.default.device = [3, 5]
    recorder = AudioRecorder(output_path)  # follow the default
    recorder.start()

    mock_sd_module.default.device = [9, 5]  # default moved while open
    assert recorder.default_device_changed is True

    recorder.restart_stream()

    _, kwargs = mock_sd_module.InputStream.call_args
    assert kwargs["device"] is None  # still following the default
    assert recorder._opened_device_id == 9  # reopened on the new default
    assert recorder.default_device_changed is False  # baseline re-snapshotted
    recorder.stop()


def test_callback_disk_pregain_buffer_postgain(tmp_path: Path) -> None:
    """Three-way invariant when MIC_GAIN != 1.0:
    1. Write queue (disk) receives pre-gain audio (original samples).
    2. Transcription buffer receives post-gain audio (gain-adjusted).
    3. RMS (chunk_energies) is computed from pre-gain audio.
    """
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000, MIC_GAIN=0.5)
    mocks = {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    with patch.dict("sys.modules", mocks):
        recorder = AudioRecorder(
            tmp_path / "audio.wav",
            sample_rate=16000,
            cfg=cfg,
        )
        # Bypass start() to avoid writer thread consuming queue items.
        recorder._recording = True

        indata = np.full((1024, 1), 1000, dtype=np.int16)
        recorder._callback(indata, 1024, None, None)

        # 1. Disk queue receives pre-gain audio (1000)
        tag, queued = recorder._write_queue.get_nowait()
        assert tag == "audio"
        assert queued.shape == indata.shape
        assert np.all(queued == 1000), "write queue: pre-gain"

        # 2. Transcription buffer receives post-gain (500)
        assert len(recorder._audio_chunks) == 1
        chunk = recorder._audio_chunks[0]
        assert np.all(chunk == 500), "audio_chunks: post-gain"

        # 3. RMS from pre-gain signal (1000 / 32768)
        assert len(recorder._chunk_energies) == 1
        pregain = np.full((1024, 1), 1000, dtype=np.float32)
        expected_rms = float(
            np.sqrt(np.mean((pregain / 32768.0) ** 2)),
        )
        assert recorder._chunk_energies[0] == pytest.approx(
            expected_rms,
            rel=1e-5,
        )


# ---------------------------------------------------------------------------
# Durable-close contract (INV-2 + INV-1)
# ---------------------------------------------------------------------------


def _make_recorder_with_real_wav_path(tmp_path: Path, mock_sd, mock_sf):
    """Helper: create AudioRecorder whose _output_path is a real tmp file path."""
    _, mock_file = mock_sf
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    return recorder, wav_path, mock_file


def test_soundfile_closed_once_by_writer(tmp_path: Path, mock_sd, mock_sf) -> None:
    """INV-2 GATE: stop() must NOT close the SoundFile; writer closes it exactly once.

    With writer blocked inside a slow write and a short join timeout, stop()
    must return without calling mock_file.close().  After the writer is
    released and joins, close must have been called exactly once — by the
    writer thread.
    """
    _, mock_file = mock_sf
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    recorder._writer_join_timeout = 0.2

    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    recorder.start()

    # Enqueue one chunk so the writer blocks inside slow_write
    recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))
    release.wait(timeout=2)

    # stop() returns while writer is still blocked (join timeout)
    recorder.stop()

    # stop() must NOT have called close on the SoundFile (writer owns it)
    assert mock_file.close.call_count == 0, (
        "stop() must not close the SoundFile while the writer thread is still alive"
    )

    # Unblock writer and wait for it to finish
    block.set()
    mock_file.write.side_effect = None
    if recorder._writer_thread is not None:
        recorder._writer_thread.join(timeout=5)

    # Writer must have closed the file exactly once
    assert mock_file.close.call_count == 1, (
        "Writer thread must close the SoundFile exactly once"
    )


def test_durable_close_before_downstream_read(tmp_path: Path, mock_sd, mock_sf) -> None:
    """INV-1 GATE: incomplete stop leaves is_durably_closed=False + marker present.

    Hung writer → is_durably_closed is False and .incomplete marker exists.
    After releasing the writer and joining → marker is gone and
    is_durably_closed is True.
    """
    _, mock_file = mock_sf
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    recorder._writer_join_timeout = 0.2

    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    recorder.start()

    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Incomplete marker must exist after start()"

    # Enqueue one chunk and wait for writer to enter slow_write
    recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))
    release.wait(timeout=2)

    recorder.stop()

    # Writer still alive — segment is incomplete
    assert recorder.is_durably_closed is False
    assert marker_path.exists(), "Marker must still exist while writer is hung"

    from scarecrow.session import segment_wav_is_incomplete

    assert segment_wav_is_incomplete(wav_path) is True

    # Unblock writer and wait for it to clean up
    block.set()
    mock_file.write.side_effect = None
    if recorder._writer_thread is not None:
        recorder._writer_thread.join(timeout=5)

    assert recorder.is_durably_closed is True
    assert not marker_path.exists(), "Marker must be removed after clean writer close"
    assert segment_wav_is_incomplete(wav_path) is False


def test_writer_crash_marks_incomplete(tmp_path: Path, mock_sd, mock_sf) -> None:
    """A non-OSError exception in the writer loop sets is_durably_closed=False,
    leaves the .incomplete marker, and sets _disk_write_failed=True.
    """
    _, mock_file = mock_sf
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)

    mock_file.write.side_effect = RuntimeError("unexpected crash")
    recorder.start()

    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)

    recorder.stop()

    assert recorder.is_durably_closed is False
    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Marker must persist after writer crash"
    assert recorder._disk_write_failed is True


def test_clean_stop_removes_marker_and_is_durable(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """Normal start/stop: is_durably_closed=True and .incomplete marker is removed."""
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    recorder.start()

    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Marker must exist after start()"

    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)

    recorder.stop()

    assert recorder.is_durably_closed is True
    assert not marker_path.exists(), "Marker must be removed after clean stop"


def test_finalize_rename_after_durable_close_yields_flac_no_partial(
    tmp_path: Path, mock_sd
) -> None:
    """Bug 1 / INV-1 regression: the deferred rename (``set_pending_name()`` +
    ``finalize_rename()``) must only ever run once the writer has durably
    closed — locking "rename strictly after durable close" at the
    Session/AudioRecorder mechanics level (app.py's ``/mn`` handler and
    ``post_exit_cleanup`` are covered end-to-end in
    ``tests/test_app_notes.py::test_mn_finalize_rename_moves_dir_only_after_durable_close``).

    Uses the real ``soundfile`` package (only ``sounddevice`` is mocked here
    — headless, no hardware) so the writer thread performs a genuine
    durable close, and a real ``Session`` so ``finalize_rename()`` and
    ``compress_audio_segment()`` operate on real files on disk. If the
    directory moved before the writer's marker cleanup ran (the pre-fix
    hazard), that cleanup would target a stale path and silently fail,
    leaving a stray ``.incomplete`` marker that would cause
    ``compress_audio_segment`` to treat the segment as partial.
    """
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    wav_path = session.audio_path_for_segment(1)
    recorder = AudioRecorder(wav_path)
    recorder.start()

    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Marker must exist after start()"

    recorder._write_queue.put(("audio", np.zeros((1024, 1), dtype="int16")))
    recorder.stop()

    # Durable close lands, and its marker cleanup targets the ORIGINAL path —
    # this must happen strictly BEFORE any directory rename.
    assert recorder.is_durably_closed is True
    assert not marker_path.exists(), "Marker must be gone before rename"
    original_dir = session.session_dir

    # Deferred rename — the real Bug 1 fix path (never session.rename()
    # mid-session).
    session.set_pending_name("justin and tom")
    assert session.session_dir == original_dir, (
        "set_pending_name() must not move the dir on its own"
    )
    session.finalize_rename()
    assert session.session_dir != original_dir
    assert not original_dir.exists()

    flac_path = session.compress_audio_segment(1)
    assert flac_path is not None
    assert flac_path.exists()
    assert flac_path.suffix == ".flac"
    assert not flac_path.with_name(flac_path.name + ".partial").exists()
    assert not (session.session_dir / "audio.wav.incomplete").exists()

    session.finalize()


# ---------------------------------------------------------------------------
# INV-4: failed start() must not leak SoundFile fd or writer thread
# ---------------------------------------------------------------------------


def test_failed_start_releases_resources(tmp_path: Path, mock_sd, mock_sf) -> None:
    """INV-4 GATE: InputStream construction failure releases all opened resources.

    When InputStream raises, start() must:
    - propagate the exception
    - have closed the SoundFile (via the writer sentinel)
    - have cleaned up the writer thread (_writer_thread is None)
    - have set _stream to None
    - have removed the .incomplete marker (writer closed cleanly → is_durably_closed)
    """
    mock_sd_module, mock_file = mock_sd[0], mock_sf[1]
    mock_sd_module.InputStream.side_effect = RuntimeError("device gone")

    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)

    with pytest.raises(RuntimeError, match="device gone"):
        recorder.start()

    # SoundFile must have been closed by the writer thread
    mock_file.close.assert_called()
    # Writer thread must have been joined and cleared
    assert recorder._writer_thread is None
    # Stream reference must be cleared
    assert recorder._stream is None
    # Writer closed the empty file cleanly → durable close → marker removed
    assert recorder.is_durably_closed is True
    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert not marker_path.exists(), (
        "Incomplete marker must be removed after clean writer close"
    )


def test_failed_stream_start_releases_resources(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """INV-4: stream.start() failure releases all opened resources.

    When stream.start() raises after InputStream() succeeded, start() must:
    - propagate the exception
    - have stopped and closed the constructed stream
    - have closed the SoundFile (via the writer sentinel)
    - have set _writer_thread to None and _stream to None
    """
    _, mock_stream = mock_sd
    _, mock_file = mock_sf
    mock_stream.start.side_effect = RuntimeError("cannot start")

    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)

    with pytest.raises(RuntimeError, match="cannot start"):
        recorder.start()

    # The constructed stream must have been stopped and closed in teardown
    mock_file.close.assert_called()
    assert recorder._writer_thread is None
    assert recorder._stream is None


# ---------------------------------------------------------------------------
# INV-2: start() must not spawn a second writer over a still-alive one
# ---------------------------------------------------------------------------


def test_start_refuses_when_prior_writer_still_alive(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """INV-2 GATE: start() must not spawn a second writer over a live one.

    Regression: start() unconditionally spawned a new writer thread even when
    a prior writer (left alive by a stop() that hit its join timeout) was
    still running. A second writer thread would then race the first on the
    shared write queue and SoundFile handle — the root of the corruption
    finding INV-2 exists to prevent.
    """
    mock_sd_module, _ = mock_sd
    mock_sf_module, mock_file = mock_sf
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    recorder._writer_join_timeout = 0.2

    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    recorder.start()
    first_writer = recorder._writer_thread

    # Enqueue one chunk so the writer blocks inside slow_write
    recorder._write_queue.put(("audio", np.zeros((1, 1), dtype="int16")))
    release.wait(timeout=2)

    # stop() times out waiting for the hung writer — it is left alive
    recorder.stop()
    assert recorder._writer_thread is not None
    assert recorder._writer_thread.is_alive()

    # A second start() must refuse rather than spawn a second writer thread
    with pytest.raises(RuntimeError, match="writer"):
        recorder.start()

    # No second SoundFile/InputStream must have been opened
    assert mock_sf_module.SoundFile.call_count == 1
    assert mock_sd_module.InputStream.call_count == 1
    # The still-alive original writer must not have been replaced
    assert recorder._writer_thread is first_writer

    # Unblock so teardown is clean
    block.set()
    mock_file.write.side_effect = None
    first_writer.join(timeout=5)


# ---------------------------------------------------------------------------
# INV-4 / INV-6: failed start() must not silently drop a still-alive writer
# ---------------------------------------------------------------------------


def test_failed_start_surfaces_hung_writer_instead_of_silent_leak(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """INV-4/INV-6 GATE: failed-start cleanup must surface a still-alive writer.

    Regression: when stream.start() failed and the writer's cleanup join
    timed out (writer still busy closing the SoundFile it owns), the
    failed-start cleanup path silently did nothing — no warning, no log —
    leaving an unaccounted-for fd/thread instead of surfacing the failure the
    same way stop() does for its equivalent still-alive case.
    """
    _, mock_stream = mock_sd
    _, mock_file = mock_sf
    mock_stream.start.side_effect = RuntimeError("cannot start")

    block = threading.Event()
    release = threading.Event()

    def slow_close():
        release.set()
        block.wait()

    mock_file.close.side_effect = slow_close

    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    recorder._writer_join_timeout = 0.2

    assert recorder._disk_write_failed is False

    with pytest.raises(RuntimeError, match="cannot start"):
        recorder.start()

    # Writer is still blocked inside SoundFile.close() — cleanup join timed out.
    release.wait(timeout=2)
    assert recorder._writer_thread is not None
    assert recorder._writer_thread.is_alive()

    # The still-alive writer must be surfaced, not silently swallowed.
    assert recorder._disk_write_failed is True
    assert recorder.is_durably_closed is False
    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Marker must remain while writer is hung"

    # Unblock and let the writer finish so teardown is clean.
    hung_writer = recorder._writer_thread
    block.set()
    mock_file.close.side_effect = None
    hung_writer.join(timeout=5)


def test_soundfile_close_exception_is_disk_write_failure(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """A SoundFile.close() exception is a visible capture failure, not a
    clean completion: disk_write_failed is set, durable_close stays false,
    and the .incomplete marker remains (INV-1 / INV-6)."""
    _, mock_file = mock_sf
    mock_file.close.side_effect = OSError("flush failed")
    wav_path = tmp_path / "audio.wav"
    recorder = AudioRecorder(wav_path)
    recorder.start()
    recorder._callback(np.ones((1024, 1), dtype="int16") * 500, 1024, None, None)
    recorder.stop()

    assert recorder.disk_write_failed is True
    assert recorder.is_durably_closed is False
    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Marker must persist after a failed close"
