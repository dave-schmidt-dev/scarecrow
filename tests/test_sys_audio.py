"""Unit tests for SystemAudioCapture and find_system_audio_device."""

import queue
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# find_system_audio_device
# ---------------------------------------------------------------------------


def _make_device(name: str, max_input_channels: int) -> dict:
    return {"name": name, "max_input_channels": max_input_channels}


def test_find_system_audio_device_not_found() -> None:
    """find_system_audio_device returns None when no matching device exists."""
    devices = [
        _make_device("Built-in Microphone", 1),
        _make_device("USB Audio", 2),
    ]
    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = devices
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        from scarecrow.sys_audio import find_system_audio_device

        result = find_system_audio_device("Scarecrow Tap")
    assert result is None


def test_find_system_audio_device_found() -> None:
    """find_system_audio_device returns the correct index."""
    devices = [
        _make_device("Built-in Microphone", 1),
        _make_device("Scarecrow Tap", 2),
        _make_device("USB Audio", 2),
    ]
    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = devices
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        from scarecrow.sys_audio import find_system_audio_device

        result = find_system_audio_device("Scarecrow Tap")
    assert result == 1


def test_find_system_audio_device_case_insensitive() -> None:
    """find_system_audio_device matches case-insensitively."""
    devices = [
        _make_device("Built-in Microphone", 1),
        _make_device("Scarecrow Tap", 2),
    ]
    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = devices
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        from scarecrow.sys_audio import find_system_audio_device

        result = find_system_audio_device(name="scarecrow tap")
    assert result == 1


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def output_path(tmp_path: Path) -> Path:
    return tmp_path / "audio_sys.wav"


@pytest.fixture()
def mock_sd():
    """Patch sounddevice so no real audio hardware is touched."""
    mock = MagicMock()
    mock_stream = MagicMock()
    mock.InputStream.return_value = mock_stream

    # query_devices(device) — returns device info dict
    dev_info = {"default_samplerate": 48000.0, "max_input_channels": 2}
    mock.query_devices.return_value = dev_info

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


# ---------------------------------------------------------------------------
# SystemAudioCapture — start / stop
# ---------------------------------------------------------------------------


def test_sys_capture_start_stop(output_path: Path, mock_sd, mock_sf) -> None:
    """start() opens InputStream + SoundFile with correct params; stop() tears down."""
    from scarecrow.sys_audio import SystemAudioCapture

    mock_sd_module, mock_stream = mock_sd
    mock_sf_module, mock_file = mock_sf

    capture = SystemAudioCapture(output_path, device=3)
    capture.start()

    # SoundFile opened with sample rate and channels from query_devices
    mock_sf_module.SoundFile.assert_called_once_with(
        output_path,
        mode="w",
        samplerate=48000,
        channels=2,
        subtype="PCM_16",
    )

    # InputStream opened with device and matching sample rate / channels
    call_kwargs = mock_sd_module.InputStream.call_args.kwargs
    assert call_kwargs["device"] == 3
    assert call_kwargs["samplerate"] == 48000
    assert call_kwargs["channels"] == 2

    # Stream was started
    mock_stream.start.assert_called_once()

    capture.stop()

    # Stream was stopped and closed
    mock_stream.stop.assert_called_once()
    mock_stream.close.assert_called_once()

    # SoundFile closed (either by writer thread or safety net in stop)
    mock_file.close.assert_called()


# ---------------------------------------------------------------------------
# Peak level decay
# ---------------------------------------------------------------------------


def test_sys_capture_peak_level_decays(output_path: Path, mock_sd, mock_sf) -> None:
    """peak_level decays by _peak_decay on each read."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    # Inject a max-amplitude chunk to push _held_peak to 1.0
    indata = np.full((1024, 2), 32767, dtype="int16")
    capture._callback(indata, 1024, None, None)

    first_read = capture.peak_level
    second_read = capture.peak_level

    assert first_read == pytest.approx(1.0, abs=1e-4)
    assert second_read == pytest.approx(first_read - capture._peak_decay, abs=1e-6)

    capture.stop()


# ---------------------------------------------------------------------------
# Write queue
# ---------------------------------------------------------------------------


def test_sys_capture_writes_wav(output_path: Path, mock_sd, mock_sf) -> None:
    """Callback enqueues audio data so the writer thread can write it to file."""
    _, mock_file = mock_sf
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    indata = np.zeros((1024, 2), dtype="int16")
    capture._callback(indata, 1024, None, None)

    # stop() joins the writer thread, so all queued data must have been written
    capture.stop()

    assert mock_file.write.call_count >= 1
    written = mock_file.write.call_args[0][0]
    assert written.shape == (1024, 2)


# ---------------------------------------------------------------------------
# Pause / resume
# ---------------------------------------------------------------------------


def test_sys_capture_pause_resume(output_path: Path, mock_sd, mock_sf) -> None:
    """pause() stops the stream; resume() starts it again."""
    from scarecrow.sys_audio import SystemAudioCapture

    _, mock_stream = mock_sd

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    assert mock_stream.start.call_count == 1

    capture.pause()
    assert capture._paused is True
    assert mock_stream.stop.call_count == 1

    capture.resume()
    assert capture._paused is False
    assert mock_stream.start.call_count == 2

    capture.stop()


# ---------------------------------------------------------------------------
# Callback ignored when not recording
# ---------------------------------------------------------------------------


def test_sys_capture_callback_ignores_when_not_recording(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Callback must not enqueue data when _recording is False."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    # Force _recording off without going through stop() teardown
    capture._recording = False

    indata = np.ones((1024, 2), dtype="int16") * 500
    capture._callback(indata, 1024, None, None)

    assert capture._write_queue.empty()

    # Clean up — stop() is safe to call even after manually clearing _recording
    capture.stop()


# ---------------------------------------------------------------------------
# Session.compress_sys_audio
# ---------------------------------------------------------------------------


def test_compress_sys_audio_streaming(tmp_path: Path) -> None:
    """compress_sys_audio converts audio_sys.wav → audio_sys.flac and deletes WAV."""
    import numpy as np
    import soundfile as sf

    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)

    # Write a real 2-channel WAV at 48kHz
    audio = np.zeros((48000, 2), dtype=np.float32)  # 1 second stereo silence
    sf.write(session.audio_sys_path, audio, 48000)
    assert session.audio_sys_path.exists()

    result = session.compress_sys_audio()

    assert result is not None
    assert result.suffix == ".flac"
    assert result.exists()
    assert not session.audio_sys_path.exists()  # WAV deleted
    session.finalize()


def test_compress_sys_audio_no_file(tmp_path: Path) -> None:
    """compress_sys_audio returns None when audio_sys.wav does not exist."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    assert not session.audio_sys_path.exists()

    result = session.compress_sys_audio()

    assert result is None
    session.finalize()


def test_compress_sys_audio_independent_of_mic(tmp_path: Path) -> None:
    """compress_sys_audio succeeds even when audio.wav (mic) is absent."""
    import numpy as np
    import soundfile as sf

    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)

    # Only create the sys audio WAV — no mic WAV
    audio = np.zeros((48000, 2), dtype=np.float32)
    sf.write(session.audio_sys_path, audio, 48000)
    assert not session.audio_path.exists()

    # compress_audio (mic) returns None — sys audio should still compress fine
    mic_result = session.compress_audio()
    assert mic_result is None

    sys_result = session.compress_sys_audio()
    assert sys_result is not None
    assert sys_result.suffix == ".flac"
    session.finalize()


# ---------------------------------------------------------------------------
# Transcription buffer — drain_buffer
# ---------------------------------------------------------------------------


def _make_capture(output_path: Path, mock_sd, mock_sf):
    """Helper: instantiate SystemAudioCapture without touching real hardware."""
    from scarecrow.sys_audio import SystemAudioCapture

    return SystemAudioCapture(output_path, device=0)


def test_drain_buffer_returns_float32_16khz(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_buffer returns float32 audio resampled to 16kHz."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    # Manually populate with int16 mono data at the device's 48kHz
    sample_rate = 48000
    n_samples = sample_rate  # 1 second of audio
    rng = np.random.default_rng(42)
    chunk = rng.integers(-1000, 1000, size=n_samples, dtype=np.int16)

    with capture._buffer_lock:
        capture._audio_chunks.append(chunk)
        capture._chunk_energies.append(0.05)

    result = capture.drain_buffer()

    assert result is not None
    assert result.dtype == np.float32
    # 1 second at 16kHz = 16000 samples (allow ±1 for rounding)
    assert abs(len(result) - 16000) <= 1


def test_drain_buffer_clears_chunks(output_path: Path, mock_sd, mock_sf) -> None:
    """drain_buffer clears _audio_chunks and _chunk_energies after returning."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    chunk = np.zeros(4800, dtype=np.int16)
    with capture._buffer_lock:
        capture._audio_chunks.append(chunk)
        capture._chunk_energies.append(0.0)

    result = capture.drain_buffer()

    assert result is not None
    assert capture._audio_chunks == []
    assert capture._chunk_energies == []


def test_drain_buffer_returns_none_when_empty(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_buffer returns None when there is no accumulated audio."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    result = capture.drain_buffer()

    assert result is None


# ---------------------------------------------------------------------------
# Transcription buffer — drain_buffer_with_energies
# ---------------------------------------------------------------------------


def test_drain_buffer_with_energies_returns_all_audio_and_energies(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_buffer_with_energies returns all buffered audio plus exactly
    one energy value per chunk (matching input chunk count)."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    sample_rate = 48000
    chunk_a = np.zeros(sample_rate // 2, dtype=np.int16)  # 0.5s
    chunk_b = np.zeros(sample_rate // 2, dtype=np.int16)  # 0.5s
    with capture._buffer_lock:
        capture._audio_chunks.append(chunk_a)
        capture._chunk_energies.append(0.01)
        capture._audio_chunks.append(chunk_b)
        capture._chunk_energies.append(0.02)

    result = capture.drain_buffer_with_energies()

    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    # 1 second total at 16kHz = 16000 samples (allow ±1 for rounding)
    assert abs(len(audio) - 16000) <= 1
    assert energies == [0.01, 0.02]


def test_drain_buffer_with_energies_clears_buffer(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_buffer_with_energies clears _audio_chunks and _chunk_energies
    after returning (flush-all semantics)."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    chunk = np.zeros(4800, dtype=np.int16)
    with capture._buffer_lock:
        capture._audio_chunks.append(chunk)
        capture._chunk_energies.append(0.03)

    result = capture.drain_buffer_with_energies()

    assert result is not None
    assert capture._audio_chunks == []
    assert capture._chunk_energies == []


def test_drain_buffer_with_energies_returns_none_when_empty(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_buffer_with_energies returns None when there is no accumulated
    audio."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    result = capture.drain_buffer_with_energies()

    assert result is None


def test_drain_buffer_unchanged_by_sibling_method(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_buffer's own return shape/behavior is unaffected by the new
    drain_buffer_with_energies method existing alongside it."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    sample_rate = 48000
    n_samples = sample_rate
    rng = np.random.default_rng(42)
    chunk = rng.integers(-1000, 1000, size=n_samples, dtype=np.int16)

    with capture._buffer_lock:
        capture._audio_chunks.append(chunk)
        capture._chunk_energies.append(0.05)

    result = capture.drain_buffer()

    assert result is not None
    assert isinstance(result, np.ndarray)  # not a tuple — unchanged shape
    assert result.dtype == np.float32
    assert abs(len(result) - 16000) <= 1
    assert capture._audio_chunks == []
    assert capture._chunk_energies == []


# ---------------------------------------------------------------------------
# Transcription buffer — buffer_seconds
# ---------------------------------------------------------------------------


def test_buffer_seconds_tracks_accumulation(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """buffer_seconds returns the correct accumulated duration in seconds."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    # Two 0.5-second chunks at 48kHz
    chunk = np.zeros(24000, dtype=np.int16)
    with capture._buffer_lock:
        capture._audio_chunks.append(chunk)
        capture._audio_chunks.append(chunk)
        capture._chunk_energies.extend([0.0, 0.0])

    assert capture.buffer_seconds == pytest.approx(1.0, abs=1e-6)


def test_buffer_seconds_zero_when_empty(output_path: Path, mock_sd, mock_sf) -> None:
    """buffer_seconds returns 0.0 when no audio has been buffered."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    assert capture.buffer_seconds == 0.0


# ---------------------------------------------------------------------------
# Transcription buffer — _callback_inner stereo downmix
# ---------------------------------------------------------------------------


def test_stereo_downmix_in_callback(output_path: Path, mock_sd, mock_sf) -> None:
    """_callback_inner downmixes stereo int16 input to a mono (1D) chunk."""
    capture = _make_capture(output_path, mock_sd, mock_sf)
    # Force _recording=True so callback doesn't bail early
    capture._recording = True

    stereo = np.ones((1024, 2), dtype=np.int16) * 500
    capture._callback_inner(stereo, status=None)

    assert len(capture._audio_chunks) == 1
    mono = capture._audio_chunks[0]
    assert mono.ndim == 1
    assert len(mono) == 1024


def test_mono_passthrough_in_callback(output_path: Path, mock_sd, mock_sf) -> None:
    """_callback_inner stores 1D chunks unchanged when input is already mono."""
    # Build a capture whose device reports 1 channel
    mock_sd_module, _ = mock_sd
    mock_sd_module.query_devices.return_value = {
        "default_samplerate": 48000.0,
        "max_input_channels": 1,
    }
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture._recording = True

    mono_in = np.ones((1024, 1), dtype=np.int16) * 300
    capture._callback_inner(mono_in, status=None)

    assert len(capture._audio_chunks) == 1
    chunk = capture._audio_chunks[0]
    assert chunk.ndim == 1
    assert len(chunk) == 1024


# ---------------------------------------------------------------------------
# Transcription buffer — RMS normalization
# ---------------------------------------------------------------------------


def test_rms_normalization_scale(output_path: Path, mock_sd, mock_sf) -> None:
    """_callback_inner stores RMS energies in the [0, 1] range."""
    capture = _make_capture(output_path, mock_sd, mock_sf)
    capture._recording = True

    # Max-amplitude stereo signal → RMS should be close to 1.0
    loud = np.full((1024, 2), 32767, dtype=np.int16)
    capture._callback_inner(loud, status=None)

    # Silent signal → RMS should be 0.0
    capture._recording = True
    silent = np.zeros((1024, 2), dtype=np.int16)
    capture._callback_inner(silent, status=None)

    assert len(capture._chunk_energies) == 2
    loud_rms, silent_rms = capture._chunk_energies
    assert 0.0 <= loud_rms <= 1.0
    assert loud_rms > 0.9
    assert silent_rms == pytest.approx(0.0, abs=1e-9)


def test_vad_rms_exact_float32_after_downmix_dedup(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """VAD's RMS stays float32-exact when the gain==1.0 downmix is reused.

    Regression guard for the dedup that lets the meter/transcription-buffer
    downmix reuse VAD's pre-gain mono downmix when gain == 1.0: VAD's
    ``_chunk_energies`` value must remain bit-for-bit identical to a
    hand-computed float32 reference (downmix -> float32 division -> square
    -> mean -> sqrt), never a value influenced by the meter's float64
    peak/rms math.
    """
    capture = _make_capture(output_path, mock_sd, mock_sf)
    capture._recording = True
    assert capture._channels == 2  # exercise the multi-channel downmix
    assert capture._gain == 1.0  # exercise the gain == 1.0 reuse path

    rng = np.random.default_rng(7)
    stereo = rng.integers(-32000, 32000, size=(1024, 2), dtype=np.int16)

    capture._callback_inner(stereo, status=None)

    assert len(capture._chunk_energies) == 1
    actual = capture._chunk_energies[0]

    # Hand-computed float32 reference, independent of the production code
    # path: pre-gain downmix to mono, then float32 RMS — matches the
    # documented VAD formula exactly.
    raw_mono_ref = stereo.astype(np.int32).mean(axis=1).astype(np.int16)
    expected = float(np.sqrt(np.mean((raw_mono_ref.astype(np.float32) / 32768.0) ** 2)))
    assert actual == expected  # exact float equality: same float32 formula

    # A naive float64 "merge" of VAD and the meter computations would not
    # match — proving this test would have caught that regression.
    naive_float64_rms = float(
        np.sqrt(np.mean((raw_mono_ref.astype(np.float64) / 32768.0) ** 2))
    )
    assert actual != naive_float64_rms


# ---------------------------------------------------------------------------
# Transcription buffer — drain_to_silence
# ---------------------------------------------------------------------------


def test_drain_to_silence_finds_boundary(output_path: Path, mock_sd, mock_sf) -> None:
    """drain_to_silence returns audio up to the first silence boundary."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    sample_rate = 48000
    # 10 chunks of "speech" (high RMS) followed by 5 chunks of silence.
    # Each chunk = 4800 samples (100 ms at 48kHz).
    chunk_samples = 4800
    speech_chunk = np.full(chunk_samples, 8000, dtype=np.int16)
    silence_chunk = np.zeros(chunk_samples, dtype=np.int16)

    n_speech = 10
    n_silence = 5

    speech_f32 = speech_chunk.astype(np.float32) / 32768.0
    speech_rms = float(np.sqrt(np.mean(speech_f32**2)))
    silence_rms = 0.0

    with capture._buffer_lock:
        for _ in range(n_speech):
            capture._audio_chunks.append(speech_chunk.copy())
            capture._chunk_energies.append(speech_rms)
        for _ in range(n_silence):
            capture._audio_chunks.append(silence_chunk.copy())
            capture._chunk_energies.append(silence_rms)

    # min_silence_ms=400 → needs ceil(400/100) = 4 silent chunks
    result = capture.drain_to_silence(
        silence_threshold=0.01,
        min_silence_ms=400,
        max_buffer_seconds=30,
    )

    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    # The drained portion must not exceed total buffer length
    total_chunks = n_speech + n_silence
    total_samples_48k = total_chunks * chunk_samples
    expected_max_16k = int(total_samples_48k / sample_rate * 16000)
    assert len(audio) <= expected_max_16k + 1
    # Some audio was drained
    assert len(audio) > 0
    assert len(energies) > 0


def test_drain_to_silence_returns_none_when_too_short(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence returns None when buffer is under 0.5 seconds."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    # Only 0.1 seconds of audio (below the 0.5 s minimum)
    tiny = np.zeros(4800, dtype=np.int16)  # 100 ms at 48kHz
    with capture._buffer_lock:
        capture._audio_chunks.append(tiny)
        capture._chunk_energies.append(0.0)

    result = capture.drain_to_silence(silence_threshold=0.01)

    assert result is None


def test_drain_to_silence_returns_none_when_no_silence_found(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence returns None when buffer has no silent region yet."""
    capture = _make_capture(output_path, mock_sd, mock_sf)

    # 1 second of continuous speech — no silence boundary
    speech = np.full(48000, 8000, dtype=np.int16)
    speech_rms = float(np.sqrt(np.mean((speech.astype(np.float32) / 32768.0) ** 2)))
    with capture._buffer_lock:
        capture._audio_chunks.append(speech)
        capture._chunk_energies.append(speech_rms)

    result = capture.drain_to_silence(
        silence_threshold=0.01,
        min_silence_ms=750,
        max_buffer_seconds=30,
    )

    assert result is None


def test_leading_silence_trimmed_trailing_speech_preserved(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Leading silent chunks are trimmed; speech that follows is NOT discarded.

    Regression: the old silence_end==0 branch called .clear() on both buffers,
    dropping any loud chunks that came AFTER the leading silence run.
    """
    capture = _make_capture(output_path, mock_sd, mock_sf)

    # At 48000 Hz with 4800-sample chunks (100 ms each):
    # min_silent_chunks = ceil(400 ms / 100 ms) = 4.
    # Buffer layout: 4 silent chunks then 2 loud chunks (total 0.6 s).
    # Scanning backward hits loud chunks first (resets consecutive count),
    # then 4 silent chunks → silence_end = 0, consecutive_silent = 4.
    chunk_samples = 4800
    speech_chunk = np.full(chunk_samples, 8000, dtype=np.int16)
    silence_chunk = np.zeros(chunk_samples, dtype=np.int16)
    speech_rms = float(
        np.sqrt(np.mean((speech_chunk.astype(np.float32) / 32768.0) ** 2))
    )
    n_silent = 4
    n_loud = 2

    with capture._buffer_lock:
        for _ in range(n_silent):
            capture._audio_chunks.append(silence_chunk.copy())
            capture._chunk_energies.append(0.0)
        for _ in range(n_loud):
            capture._audio_chunks.append(speech_chunk.copy())
            capture._chunk_energies.append(speech_rms)

    result = capture.drain_to_silence(
        silence_threshold=0.01,
        min_silence_ms=400,
        max_buffer_seconds=30,
    )

    # Must return None (the silence boundary is at the start — no segment to emit)
    assert result is None, (
        "drain_to_silence should return None when silence is at start"
    )
    # The loud chunks that followed the silence MUST still be in the buffer
    assert len(capture._audio_chunks) == n_loud, (
        f"Expected {n_loud} loud chunks remaining, got {len(capture._audio_chunks)}"
    )
    assert len(capture._chunk_energies) == n_loud


# ---------------------------------------------------------------------------
# Pre-gain FLAC invariant: disk=pre-gain, buffer=post-gain, RMS=pre-gain
# ---------------------------------------------------------------------------


def test_callback_disk_pregain_buffer_postgain(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Three-way invariant when gain != 1.0:
    1. Write queue (disk) receives pre-gain audio (original samples).
    2. Transcription buffer receives post-gain audio (gain-adjusted mono).
    3. RMS (chunk_energies) is computed from pre-gain audio.
    """
    capture = _make_capture(output_path, mock_sd, mock_sf)
    capture._recording = True
    capture._gain = 0.5

    indata = np.full((1024, 2), 1000, dtype=np.int16)
    capture._callback_inner(indata, status=None)

    # 1. Disk queue receives pre-gain audio — original sample values (1000)
    tag, queued = capture._write_queue.get_nowait()
    assert tag == "audio"
    assert queued.shape == indata.shape
    assert np.all(queued == 1000), "write queue must hold pre-gain audio"

    # 2. Transcription buffer receives post-gain mono (1000 * 0.5 = 500)
    assert len(capture._audio_chunks) == 1
    mono = capture._audio_chunks[0]
    assert mono.ndim == 1
    assert len(mono) == 1024
    assert np.all(mono == 500), "audio_chunks must hold post-gain mono audio"

    # 3. RMS is computed from pre-gain signal (1000 / 32768)
    assert len(capture._chunk_energies) == 1
    pregain = np.full(1024, 1000, dtype=np.float32)
    expected_rms = float(
        np.sqrt(np.mean((pregain / 32768.0) ** 2)),
    )
    assert capture._chunk_energies[0] == pytest.approx(expected_rms, rel=1e-5)


# ---------------------------------------------------------------------------
# Durable-close contract (INV-2 + INV-1)
# ---------------------------------------------------------------------------


def test_sys_soundfile_closed_once_by_writer(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """INV-2 GATE: stop() must NOT close the SoundFile; writer closes it exactly once.

    With writer blocked and a short join timeout, stop() returns without
    calling mock_file.close().  After the writer is released, close is
    called exactly once — by the writer thread.
    """
    from scarecrow.sys_audio import SystemAudioCapture

    _, mock_file = mock_sf
    capture = SystemAudioCapture(output_path, device=0)
    capture._writer_join_timeout = 0.2

    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    capture.start()

    # Enqueue one chunk so the writer blocks inside slow_write
    capture._write_queue.put(("audio", np.zeros((1024, 2), dtype="int16")))
    release.wait(timeout=2)

    capture.stop()

    # stop() must NOT have called close on the SoundFile (writer owns it)
    assert mock_file.close.call_count == 0, (
        "stop() must not close the SoundFile while the writer thread is still alive"
    )

    # Unblock writer and wait for it to finish
    block.set()
    mock_file.write.side_effect = None
    if capture._writer_thread is not None:
        capture._writer_thread.join(timeout=5)

    # Writer must have closed the file exactly once
    assert mock_file.close.call_count == 1, (
        "Writer thread must close the SoundFile exactly once"
    )


def test_sys_durable_close_signal(output_path: Path, mock_sd, mock_sf) -> None:
    """Hung writer → is_durably_closed=False + marker present.
    Clean close → is_durably_closed=True + marker removed.
    """
    from scarecrow.session import segment_wav_is_incomplete
    from scarecrow.sys_audio import SystemAudioCapture

    _, mock_file = mock_sf
    capture = SystemAudioCapture(output_path, device=0)
    capture._writer_join_timeout = 0.2

    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    capture.start()

    marker_path = output_path.with_name(output_path.name + ".incomplete")
    assert marker_path.exists(), "Incomplete marker must exist after start()"

    # Enqueue one chunk and wait for writer to enter slow_write
    capture._write_queue.put(("audio", np.zeros((1024, 2), dtype="int16")))
    release.wait(timeout=2)

    capture.stop()

    # Writer still alive — segment is incomplete
    assert capture.is_durably_closed is False
    assert marker_path.exists(), "Marker must still exist while writer is hung"
    assert segment_wav_is_incomplete(output_path) is True

    # Unblock writer and wait for it to clean up
    block.set()
    mock_file.write.side_effect = None
    if capture._writer_thread is not None:
        capture._writer_thread.join(timeout=5)

    assert capture.is_durably_closed is True
    assert not marker_path.exists(), "Marker must be removed after clean writer close"
    assert segment_wav_is_incomplete(output_path) is False


def test_sys_finalize_rename_after_durable_close_yields_flac_no_partial(
    tmp_path: Path, mock_sd
) -> None:
    """Bug 1 / INV-1 regression (sys channel): the deferred rename
    (``set_pending_name()`` + ``finalize_rename()``) must only ever run once
    the sys writer has durably closed. Mirrors test_recorder.py's
    mic-channel counterpart (CR-8: full real-writer path, no attribute-only
    fallback — this path is feasible headless).

    Uses the real ``soundfile`` package (only ``sounddevice`` is mocked here
    — headless, no CoreAudio tap needed) so the writer thread performs a
    genuine durable close, and a real ``Session`` so ``finalize_rename()``
    and ``compress_sys_audio_segment()`` operate on real files on disk.
    """
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture

    session = Session(base_dir=tmp_path)
    wav_path = session.audio_sys_path_for_segment(1)
    capture = SystemAudioCapture(wav_path, device=0)
    capture.start()

    marker_path = wav_path.with_name(wav_path.name + ".incomplete")
    assert marker_path.exists(), "Marker must exist after start()"

    capture._write_queue.put(("audio", np.zeros((1024, 2), dtype="int16")))
    capture.stop()

    # Durable close lands, and its marker cleanup targets the ORIGINAL path —
    # this must happen strictly BEFORE any directory rename.
    assert capture.is_durably_closed is True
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

    flac_path = session.compress_sys_audio_segment(1)
    assert flac_path is not None
    assert flac_path.exists()
    assert flac_path.suffix == ".flac"
    assert not flac_path.with_name(flac_path.name + ".partial").exists()
    assert not (session.session_dir / "audio_sys.wav.incomplete").exists()

    session.finalize()


# ---------------------------------------------------------------------------
# INV-4: failed start() must not leak SoundFile fd or writer thread
# ---------------------------------------------------------------------------


def test_sys_failed_start_releases_resources(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """INV-4: InputStream construction failure releases all opened resources.

    When InputStream raises, start() must:
    - propagate the exception
    - have closed the SoundFile (via the writer sentinel)
    - have cleaned up the writer thread (_writer_thread is None)
    - have set _stream to None
    """
    from scarecrow.sys_audio import SystemAudioCapture

    mock_sd_module, _ = mock_sd
    _, mock_file = mock_sf
    mock_sd_module.InputStream.side_effect = RuntimeError("device gone")

    capture = SystemAudioCapture(output_path, device=3)

    with pytest.raises(RuntimeError, match="device gone"):
        capture.start()

    # SoundFile must have been closed by the writer thread
    mock_file.close.assert_called()
    # Writer thread must have been joined and cleared
    assert capture._writer_thread is None
    # Stream reference must be cleared
    assert capture._stream is None


# ---------------------------------------------------------------------------
# INV-6: disk_write_failed / frames_dropped surfacing
# ---------------------------------------------------------------------------


def test_sys_disk_write_failed_and_frames_dropped_defaults(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """disk_write_failed/frames_dropped are False/0 on a fresh capture, and
    start() resets them for a new recording run."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    assert capture.disk_write_failed is False
    assert capture.frames_dropped == 0

    # Simulate leftover state from a prior run, then confirm start() resets it.
    capture._disk_write_failed = True
    capture._frames_dropped = 5

    capture.start()

    assert capture.disk_write_failed is False
    assert capture.frames_dropped == 0

    capture.stop()


def test_sys_write_failure_is_surfaced(output_path: Path, mock_sd, mock_sf) -> None:
    """An OSError from SoundFile.write() sets disk_write_failed (INV-6 gate:
    this failure must be surfaced, not silently swallowed)."""
    from scarecrow.sys_audio import SystemAudioCapture

    _, mock_file = mock_sf
    mock_file.write.side_effect = OSError("disk full")

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    assert capture.disk_write_failed is False

    capture._write_queue.put(("audio", np.zeros((1024, 2), dtype="int16")))
    capture.stop()

    assert capture.disk_write_failed is True


def test_sys_stop_writer_hang_sets_disk_write_failed(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """A writer thread that doesn't exit within the join timeout also sets
    disk_write_failed (mirrors AudioRecorder.stop())."""
    from scarecrow.sys_audio import SystemAudioCapture

    _, mock_file = mock_sf
    capture = SystemAudioCapture(output_path, device=0)
    capture._writer_join_timeout = 0.2

    block = threading.Event()
    release = threading.Event()

    def slow_write(data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    capture.start()

    capture._write_queue.put(("audio", np.zeros((1024, 2), dtype="int16")))
    release.wait(timeout=2)

    capture.stop()

    assert capture.disk_write_failed is True

    # Unblock the writer so the background thread doesn't outlive the test.
    block.set()
    mock_file.write.side_effect = None
    if capture._writer_thread is not None:
        capture._writer_thread.join(timeout=5)


def test_sys_frames_dropped_counts_queue_full(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """A full write queue increments frames_dropped instead of silently
    dropping the frame."""
    capture = _make_capture(output_path, mock_sd, mock_sf)
    capture._recording = True

    def _raise_full(*_args, **_kwargs):
        raise queue.Full

    capture._write_queue.put_nowait = _raise_full

    indata = np.zeros((1024, 2), dtype="int16")
    capture._callback_inner(indata, status=None)

    assert capture.frames_dropped >= 1


def test_sys_frames_dropped_counts_queue_full_when_paused(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """A full write queue increments frames_dropped on the paused ("silence")
    enqueue path too."""
    capture = _make_capture(output_path, mock_sd, mock_sf)
    capture._recording = True
    capture._paused = True

    def _raise_full(*_args, **_kwargs):
        raise queue.Full

    capture._write_queue.put_nowait = _raise_full

    indata = np.zeros((1024, 2), dtype="int16")
    capture._callback_inner(indata, status=None)

    assert capture.frames_dropped >= 1


# ---------------------------------------------------------------------------
# Liveness / staleness watchdog primitives
# (is_alive / has_received_callback / seconds_since_last_callback)
# ---------------------------------------------------------------------------


def test_sys_is_alive_false_before_any_callback(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Before start() there is no stream and no callback: is_alive is False,
    has_received_callback is False, and seconds_since_last_callback reads its
    0.0 sentinel."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)

    assert capture.is_alive is False
    assert capture.has_received_callback is False
    assert capture.seconds_since_last_callback == 0.0


def test_sys_has_received_callback_false_until_first_callback(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """start() resets the flag; the first callback flips it True."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    assert capture.has_received_callback is False

    capture._callback(np.zeros((1024, 2), dtype="int16"), 1024, None, None)

    assert capture.has_received_callback is True
    capture.stop()


def test_sys_is_alive_true_within_threshold_then_false_when_stale(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """is_alive is True after a fresh callback, False once the last callback
    ages past the staleness threshold."""
    from scarecrow.sys_audio import STALENESS_THRESHOLD_SECONDS, SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    # A callback marks the stream fresh -> alive.
    capture._callback(np.zeros((1024, 2), dtype="int16"), 1024, None, None)
    assert capture.has_received_callback is True
    assert capture.is_alive is True

    # Back-date the last callback beyond the staleness window (non-zero, so it
    # does not hit the 0.0 sentinel) -> not alive.
    capture._last_callback_time = time.monotonic() - (STALENESS_THRESHOLD_SECONDS + 1.0)
    assert capture.is_alive is False

    capture.stop()


# ---------------------------------------------------------------------------
# restart_stream — in-place stream-only recovery (INV-4 assign-before-start)
# ---------------------------------------------------------------------------


def test_sys_restart_stream_opens_against_passed_device(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """restart_stream opens the new stream on the caller-supplied device_index
    (NOT self._device), reusing start()'s samplerate/channels/dtype, and
    updates self._device to follow the move."""
    from scarecrow.sys_audio import SystemAudioCapture

    mock_sd_module, _ = mock_sd
    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    assert mock_sd_module.InputStream.call_count == 1

    capture.restart_stream(device_index=7)

    assert mock_sd_module.InputStream.call_count == 2
    kwargs = mock_sd_module.InputStream.call_args.kwargs
    assert kwargs["device"] == 7  # caller-supplied, not the original 0
    assert kwargs["samplerate"] == 48000
    assert kwargs["channels"] == 2
    assert kwargs["dtype"] == "int16"
    assert capture._device == 7  # updated to follow the device
    capture.stop()


def test_sys_restart_stream_resets_start_monotonic(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """restart_stream re-stamps the existing _start_monotonic field (Done-when
    requirement). A sentinel the monotonic clock can never return proves it
    actually changed, robust to coarse clock resolution."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    capture._start_monotonic = -999.0
    capture.restart_stream(device_index=0)

    assert capture._start_monotonic != -999.0
    assert capture._start_monotonic > 0.0
    capture.stop()


def test_sys_restart_stream_resets_first_callback_received(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """restart_stream clears has_received_callback; a callback on the restarted
    stream flips it back True."""
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    capture._callback(np.zeros((1024, 2), dtype="int16"), 1024, None, None)
    assert capture.has_received_callback is True

    capture.restart_stream(device_index=0)
    assert capture.has_received_callback is False

    capture._callback(np.zeros((1024, 2), dtype="int16"), 1024, None, None)
    assert capture.has_received_callback is True
    capture.stop()


def test_sys_restart_stream_is_alive_false_until_new_callback_proves_revival(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """restart_stream deliberately does NOT reset _last_callback_time (unlike
    EchoCancelledCapture.restart_stream): is_alive has no thread/handle
    fallback here, so stamping it fresh on restart would read a still-dead
    stream as alive for a full staleness window. is_alive must stay False
    right after restart_stream from a stale state, and only flip True once a
    genuine callback arrives on the new stream."""
    from scarecrow.sys_audio import STALENESS_THRESHOLD_SECONDS, SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    capture._callback(np.zeros((1024, 2), dtype="int16"), 1024, None, None)
    assert capture.is_alive is True

    # Age the capture past staleness before restarting.
    capture._last_callback_time = time.monotonic() - (STALENESS_THRESHOLD_SECONDS + 1.0)
    assert capture.is_alive is False

    capture.restart_stream(device_index=0)
    assert capture.is_alive is False, (
        "restart alone must not mask a dead stream as alive"
    )

    capture._callback(np.zeros((1024, 2), dtype="int16"), 1024, None, None)
    assert capture.is_alive is True
    capture.stop()


def test_sys_restart_stream_start_failure_leaves_stream_assigned_for_cleanup(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """INV-4: a stream.start() failure during restart must not orphan the
    constructed stream. self._stream must be assigned BEFORE .start() so a
    later stop() can still close it -- without that ordering the constructed
    (unstarted) PortAudio handle would be lost in a local variable. Mirrors
    test_aec_capture.py's counterpart in spirit.
    """
    from scarecrow.sys_audio import SystemAudioCapture

    _, mock_stream = mock_sd
    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    # The next stream constructs fine but explodes on start().
    mock_stream.start.side_effect = RuntimeError("device gone")

    with pytest.raises(RuntimeError, match="device gone"):
        capture.restart_stream(device_index=5)

    # The constructed (unstarted) stream must be retained for cleanup.
    assert capture._stream is not None, "constructed stream was not retained"
    # No callback ever arrived on the new stream -- has_received_callback is the
    # primitive that tells the real story (is_alive is masked by the recent
    # start() timestamp).
    assert capture.has_received_callback is False

    # stop() must not raise and must actually close the retained stream.
    mock_stream.start.side_effect = None
    capture.stop()
    mock_stream.close.assert_called()
