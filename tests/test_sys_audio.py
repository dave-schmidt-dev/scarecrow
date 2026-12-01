"""Contract tests for aggregate-fed SystemAudioCapture."""

from __future__ import annotations

import queue
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow.audio_util import ChunkBuffer
from scarecrow.batch_policy import BatchGatePolicy
from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings
from scarecrow.config import Config
from scarecrow.system_audio_terminal import SystemAudioTerminalError


@pytest.fixture()
def output_path(tmp_path: Path) -> Path:
    return tmp_path / "audio_sys.wav"


@pytest.fixture()
def mock_sf():
    import soundfile as real_sf

    mock = MagicMock()
    mock.LibsndfileError = real_sf.LibsndfileError
    mock.SoundFileError = real_sf.SoundFileError
    mock_file = MagicMock()
    mock.SoundFile.return_value = mock_file
    with patch.dict("sys.modules", {"soundfile": mock}):
        yield mock, mock_file


def _make_capture(output_path: Path, sample_rate: int = 48000):
    from scarecrow.sys_audio import SystemAudioCapture

    return SystemAudioCapture(output_path, sample_rate=sample_rate)


def _append_buffer_chunks(capture, *chunks: tuple[np.ndarray, float]) -> None:
    """Populate the production ChunkBuffer through its one supported seam."""
    for chunk, energy in chunks:
        capture._transcription_buffer.append(chunk, energy)


def test_sys_poll_drain_hard_cap_preserves_order_and_vad_boundary(
    output_path: Path, mock_sf
) -> None:
    """Continuous system speech drains at five seconds with no sample loss."""
    from scarecrow.sys_audio import SystemAudioCapture

    submissions: list[tuple[str, np.ndarray, int]] = []
    transcriber = MagicMock()
    transcriber.transcribe_batch.return_value = "ok"
    transcriber.consecutive_failures = 0
    coordinator = BatchCoordinator(
        BatchCoordinatorBindings(
            transcriber=transcriber,
            on_transcript=MagicMock(),
            on_warning=MagicMock(),
            on_error=MagicMock(),
            post_to_ui=lambda callback, *args: callback(*args),
            cfg=Config(),
            mic_muted=lambda: True,
            sys_muted=lambda: False,
            rotation_guard=lambda: False,
            on_submit=lambda source, audio, elapsed: submissions.append(
                (source, audio, elapsed)
            ),
        )
    )
    capture = SystemAudioCapture(output_path, sample_rate=48000)
    capture.start()

    speech_chunks = [
        np.full(12000, 0.15 + index * 0.002, dtype=np.float32) for index in range(28)
    ]
    silence_chunk = np.zeros(12000, dtype=np.float32)
    expected_speech = np.concatenate(
        [
            np.full(
                4000,
                np.int16(chunk[0] * 32768) / 32768.0,
                dtype=np.float32,
            )
            for chunk in speech_chunks
        ]
    )

    def ingest_and_poll(chunk: np.ndarray, quarter_seconds: int) -> None:
        capture.ingest_frames(chunk)
        coordinator.poll_drain(None, capture, quarter_seconds // 4)

    try:
        # Twenty 250ms chunks are exactly five seconds; the hard cap must
        # submit this continuous stream without waiting for a silence boundary.
        for index, chunk in enumerate(speech_chunks[:20], start=1):
            ingest_and_poll(chunk, index)
        assert len(submissions) == 1, "continuous system audio was not submitted at 5s"
        assert submissions[0][0] == "sys"
        assert submissions[0][2] == 0
        assert len(submissions[0][1]) == 5 * 16000
        np.testing.assert_allclose(submissions[0][1], expected_speech[: 5 * 16000])

        # The remaining two seconds stay buffered until five 250ms silent
        # chunks establish the configured 1.25-second VAD boundary.
        for index, chunk in enumerate(speech_chunks[20:], start=21):
            ingest_and_poll(chunk, index)
        assert len(submissions) == 1
        for index in range(29, 33):
            ingest_and_poll(silence_chunk, index)
        assert len(submissions) == 1
        assert capture.buffer_seconds == pytest.approx(3.0)
        ingest_and_poll(silence_chunk, 33)

        assert len(submissions) == 2
        assert submissions[1][0] == "sys"
        assert submissions[1][2] == 5
        expected_silent_tail = np.zeros(5 * 4000, dtype=np.float32)
        expected_submitted = np.concatenate([expected_speech, expected_silent_tail])
        submitted = np.concatenate([audio for _, audio, _ in submissions])
        np.testing.assert_allclose(submitted, expected_submitted, atol=1e-6)
    finally:
        coordinator.shutdown(wait=True)
        capture.stop()


def test_sys_capture_start_stop_uses_aggregate_format(
    output_path: Path, mock_sf
) -> None:
    _, mock_file = mock_sf
    capture = _make_capture(output_path)
    capture.start()

    mock_sf[0].SoundFile.assert_called_once_with(
        output_path,
        mode="w",
        samplerate=48000,
        channels=1,
        subtype="PCM_16",
    )

    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    capture.stop()

    mock_file.close.assert_called_once()
    assert capture.is_durably_closed is True
    assert capture.is_recording is False


def test_sys_capture_peak_level_decays(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.ones(1024, dtype=np.float32))
    first_read = capture.peak_level
    second_read = capture.peak_level
    capture.stop()

    assert first_read == pytest.approx(1.0, abs=1e-4)
    assert second_read == pytest.approx(first_read - capture._peak_decay, abs=1e-6)


def test_sys_capture_writes_mono_aggregate_frames(output_path: Path, mock_sf) -> None:
    _, mock_file = mock_sf
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.full(1024, 0.25, dtype=np.float32))
    capture.stop()

    written = mock_file.write.call_args[0][0]
    assert written.shape == (1024,)
    assert written.dtype == np.int16
    assert np.all(written == 8192)


def test_sys_capture_progress_separates_ingest_from_successful_write(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.zeros(32, dtype=np.float32))
    capture.stop()

    progress = capture.capture_progress
    assert progress["frame_count"] == 1
    assert progress["first_frame_at"] > 0
    assert progress["write_count"] == 1
    assert progress["last_write_at"] > 0


def test_sys_failed_write_does_not_advance_successful_progress(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    capture._sound_file = mock_sf[1]
    mock_sf[1].write.side_effect = OSError("disk full")

    capture._write_chunk(np.zeros(8, dtype="int16"))

    progress = capture.capture_progress
    assert progress["write_count"] == 0
    assert progress["write_failed"] is True


def test_sys_capture_pause_resume_gates_ingestion(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.ones(1024, dtype=np.float32))
    before_pause = capture.buffer_seconds

    capture.pause()
    capture.ingest_frames(np.ones(1024, dtype=np.float32))
    assert capture._paused is True
    assert capture.buffer_seconds == before_pause

    capture.resume()
    capture.ingest_frames(np.ones(1024, dtype=np.float32))
    assert capture._paused is False
    assert capture.buffer_seconds == pytest.approx(before_pause * 2)
    capture.stop()


def test_sys_capture_ingestion_ignored_after_recording_gate_closes(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    capture.start()
    capture._recording = False
    capture.ingest_frames(np.ones(1024, dtype=np.float32))
    assert capture._write_queue.empty()
    assert capture.buffer_seconds == 0.0
    capture.stop()


def test_drain_buffer_returns_float32_16khz(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    chunk = np.zeros(48000, dtype=np.int16)
    _append_buffer_chunks(capture, (chunk, 0.05))

    result = capture.drain_buffer()

    assert result is not None
    assert result.dtype == np.float32
    assert abs(len(result) - 16000) <= 1


def test_drain_buffer_with_energies_returns_audio_and_energies(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    _append_buffer_chunks(
        capture,
        (np.ones(4800, dtype=np.int16), 0.5),
        (np.zeros(4800, dtype=np.int16), 0.0),
    )

    result = capture.drain_buffer_with_energies()

    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert energies == [0.5, 0.0]
    assert capture.buffer_seconds == 0.0


def test_drain_buffer_returns_none_when_empty(output_path: Path, mock_sf) -> None:
    assert _make_capture(output_path).drain_buffer() is None


def test_buffer_seconds_tracks_accumulation(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    _append_buffer_chunks(
        capture,
        (np.zeros(24000, dtype=np.int16), 0.0),
        (np.zeros(24000, dtype=np.int16), 0.0),
    )
    assert capture.buffer_seconds == pytest.approx(1.0)


def test_ingest_is_mono_and_rms_is_pre_gain(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    capture._recording = True
    capture._gain = 0.5
    capture.ingest_frames(np.full(1024, 1000 / 32768.0, dtype=np.float32))

    tag, queued = capture._write_queue.get_nowait()
    assert tag == "audio"
    assert np.all(queued == 1000)
    expected = 1000 / 32768.0
    result = capture.drain_buffer_with_energies()
    assert result is not None
    buffered_audio, energies = result
    assert buffered_audio.ndim == 1
    assert np.all(buffered_audio == pytest.approx(500 / 32768.0))
    assert energies == pytest.approx([expected], rel=1e-5)


def test_ingest_does_not_block_when_queue_is_full(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    capture._recording = True

    def raise_full(*_args, **_kwargs):
        raise queue.Full

    capture._write_queue.put_nowait = raise_full
    capture.ingest_frames(np.zeros(1024, dtype=np.float32))

    assert capture.frames_dropped == 1


def test_drain_to_silence_finds_boundary(output_path: Path, mock_sf) -> None:
    capture = _make_capture(output_path)
    speech = np.full(4800, 8000, dtype=np.int16)
    silence = np.zeros(4800, dtype=np.int16)
    speech_rms = float(np.sqrt(np.mean((speech.astype(np.float32) / 32768.0) ** 2)))
    _append_buffer_chunks(
        capture,
        *([(speech.copy(), speech_rms)] * 10),
        *([(silence.copy(), 0.0)] * 5),
    )

    result = capture.drain_to_silence(
        silence_threshold=0.01, min_silence_ms=400, max_buffer_seconds=30
    )

    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert len(audio) > 0
    assert energies


def test_drain_to_silence_keeps_speech_after_leading_silence(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    silence = np.zeros(4800, dtype=np.int16)
    speech = np.full(4800, 8000, dtype=np.int16)
    speech_rms = float(np.sqrt(np.mean((speech.astype(np.float32) / 32768.0) ** 2)))
    _append_buffer_chunks(
        capture,
        *([(silence.copy(), 0.0)] * 4),
        *([(speech.copy(), speech_rms)] * 2),
    )

    assert capture.drain_to_silence(silence_threshold=0.01, min_silence_ms=400) is None
    assert capture.buffer_seconds == pytest.approx(0.2)


def test_sys_transcription_buffer_matches_shared_chunk_buffer(
    output_path: Path, mock_sf
) -> None:
    """The capture has one shared buffer owner, with byte and RMS parity."""
    capture = _make_capture(output_path)
    expected = ChunkBuffer(48000, 16000, input_format="int16")
    frames = [
        np.linspace(-0.5, 0.5, 4800, dtype=np.float32),
        np.full(4800, 0.25, dtype=np.float32),
    ]

    capture._recording = True
    for frame in frames:
        raw = np.clip(frame * 32768.0, -32768.0, 32767.0).astype(np.int16)
        rms = float(np.sqrt(np.mean((raw.astype(np.float32) / 32768.0) ** 2)))
        expected.append(raw, rms)
        capture.ingest_frames(frame)

    assert isinstance(capture._transcription_buffer, ChunkBuffer)
    assert not hasattr(capture, "_audio_chunks")
    assert not hasattr(capture, "_chunk_energies")
    assert not hasattr(capture, "_buffer_lock")
    actual = capture.drain_buffer_with_energies()
    expected_result = expected.drain_buffer_with_energies()
    assert actual is not None
    assert expected_result is not None
    actual_audio, actual_energies = actual
    expected_audio, expected_energies = expected_result
    assert np.array_equal(actual_audio, expected_audio)
    assert actual_energies == expected_energies


def test_start_resets_shared_buffer_and_stop_preserves_terminal_drain(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.full(4800, 0.5, dtype=np.float32))
    capture.stop()

    # Starting a new session drops the previous session's undrained buffer.
    capture.start()
    capture.ingest_frames(np.full(4800, 0.25, dtype=np.float32))
    capture.stop()

    result = capture.drain_buffer_with_energies()
    assert result is not None
    audio, energies = result
    assert np.all(audio == pytest.approx(0.25))
    assert len(energies) == 1
    assert energies[0] == pytest.approx(0.25)


def test_sys_soundfile_closed_once_by_writer(output_path: Path, mock_sf) -> None:
    _, mock_file = mock_sf
    capture = _make_capture(output_path)
    capture._writer_join_timeout = 0.1
    block = threading.Event()
    release = threading.Event()

    def slow_write(_data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    capture.start()
    capture._write_queue.put(("audio", np.zeros(1024, dtype=np.int16)))
    assert release.wait(timeout=2)

    with pytest.raises(SystemAudioTerminalError):
        capture.stop()
    assert mock_file.close.call_count == 0

    block.set()
    mock_file.write.side_effect = None
    if capture._writer_thread is not None:
        capture._writer_thread.join(timeout=5)
    assert mock_file.close.call_count == 1


def test_sys_durable_close_marker_contract(output_path: Path, mock_sf) -> None:
    from scarecrow.session import segment_wav_is_incomplete

    _, mock_file = mock_sf
    capture = _make_capture(output_path)
    capture._writer_join_timeout = 0.1
    block = threading.Event()
    release = threading.Event()

    def slow_write(_data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    capture.start()
    marker = output_path.with_name(output_path.name + ".incomplete")
    assert marker.exists()
    capture._write_queue.put(("audio", np.zeros(1024, dtype=np.int16)))
    assert release.wait(timeout=2)

    with pytest.raises(SystemAudioTerminalError):
        capture.stop()
    assert not capture.is_durably_closed
    assert marker.exists()
    assert segment_wav_is_incomplete(output_path)

    block.set()
    mock_file.write.side_effect = None
    if capture._writer_thread is not None:
        capture._writer_thread.join(timeout=5)
    assert not capture.is_durably_closed
    assert marker.exists()
    assert capture.terminal_outcome.writer_terminated is False


def test_sys_finalize_rename_after_durable_close_keeps_complete_wav(
    tmp_path: Path,
) -> None:
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture

    session = Session(base_dir=tmp_path)
    wav_path = session.audio_sys_path_for_segment(1)
    capture = SystemAudioCapture(wav_path, sample_rate=48000)
    capture.start()
    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    capture.stop()
    assert capture.is_durably_closed

    session.set_pending_name("jordan and theo")
    original_dir = session.session_dir
    session.finalize_rename()
    assert session.session_dir != original_dir
    assert not original_dir.exists()
    assert (session.session_dir / wav_path.name).exists()
    assert not (session.session_dir / (wav_path.name + ".incomplete")).exists()
    session.finalize()


def test_sys_start_requires_configured_rate(output_path: Path, mock_sf) -> None:
    from scarecrow.sys_audio import SystemAudioCapture

    with pytest.raises(ValueError, match="sample_rate is required"):
        SystemAudioCapture(output_path)


def test_sys_failed_soundfile_open_has_no_writer_leak(
    output_path: Path,
) -> None:
    mock = MagicMock()
    mock.SoundFile.side_effect = RuntimeError("disk unavailable")
    with patch.dict("sys.modules", {"soundfile": mock}):
        from scarecrow.sys_audio import SystemAudioCapture

        capture = SystemAudioCapture(output_path, sample_rate=48000)
        with pytest.raises(RuntimeError, match="disk unavailable"):
            capture.start()
        assert capture._writer_thread is None
        assert capture.is_recording is False


def test_sys_write_failure_is_surfaced(output_path: Path, mock_sf) -> None:
    import soundfile as sf

    _, mock_file = mock_sf
    mock_file.write.side_effect = sf.LibsndfileError("disk full")
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    with pytest.raises(SystemAudioTerminalError):
        capture.stop()
    assert capture.disk_write_failed is True


def test_sys_writer_handles_assertion_error(output_path: Path, mock_sf) -> None:
    """System audio writer must catch AssertionError and set disk_write_failed."""
    _, mock_file = mock_sf
    mock_file.write.side_effect = AssertionError("soundfile internal assertion failed")
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    with pytest.raises(SystemAudioTerminalError):
        capture.stop()
    assert capture.disk_write_failed is True


def test_sys_stop_bounded_when_writer_fails_libsndfile_error_and_queue_full(
    output_path: Path, mock_sf
) -> None:
    """stop() must return within bound and set disk_write_failed on full queue."""
    import contextlib
    import time

    import soundfile as sf

    _, mock_file = mock_sf
    mock_file.write.side_effect = sf.LibsndfileError("disk write failed")
    capture = _make_capture(output_path)
    capture._writer_join_timeout = 0.5
    capture.start()

    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    time.sleep(0.05)

    while True:
        try:
            capture._write_queue.put_nowait(("audio", np.zeros(1, dtype="int16")))
        except queue.Full:
            break

    start_time = time.monotonic()
    stop_errors = []

    def stop_with_expected_error():
        try:
            capture.stop()
        except BaseException as error:
            stop_errors.append(error)

    stop_thread = threading.Thread(target=stop_with_expected_error)
    stop_thread.start()
    stop_thread.join(timeout=1.5)
    elapsed = time.monotonic() - start_time

    try:
        assert not stop_thread.is_alive(), (
            "stop() hung on put(None) with full queue and dead writer"
        )
        assert elapsed <= capture._writer_join_timeout + 0.5
        assert capture.disk_write_failed is True
        assert len(stop_errors) == 1
        assert isinstance(stop_errors[0], SystemAudioTerminalError)
    finally:
        if stop_thread.is_alive():
            with contextlib.suppress(Exception):
                while not capture._write_queue.empty():
                    capture._write_queue.get_nowait()
            stop_thread.join(timeout=1.0)


def test_sys_full_queue_shutdown_eventually_closes_after_writer_unblocks(
    output_path: Path, mock_sf
) -> None:
    """Timed-out shutdown must not strand the aggregate writer on an empty queue."""
    _, mock_file = mock_sf
    entered = threading.Event()
    unblock = threading.Event()

    def blocked_write(_data):
        entered.set()
        unblock.wait(timeout=5)

    mock_file.write.side_effect = blocked_write
    capture = _make_capture(output_path)
    capture._writer_join_timeout = 0.1
    capture.start()
    writer = capture._writer_thread
    capture._write_queue.put(("audio", np.zeros(1, dtype="int16")))
    assert entered.wait(timeout=2)
    while True:
        try:
            capture._write_queue.put_nowait(("audio", np.zeros(1, dtype="int16")))
        except queue.Full:
            break
    queued_chunks = capture._write_queue.qsize() + 1
    marker = output_path.with_name(output_path.name + ".incomplete")

    try:
        with pytest.raises(SystemAudioTerminalError):
            capture.stop()
        assert capture.disk_write_failed is True
        assert writer is not None and writer.is_alive()
        assert marker.exists()
    finally:
        unblock.set()
        if writer is not None:
            writer.join(timeout=3)

    assert writer is not None and not writer.is_alive()
    assert mock_file.write.call_count == queued_chunks
    mock_file.close.assert_called_once()
    assert capture.is_durably_closed is False
    assert marker.exists()
    assert capture.terminal_outcome.writer_terminated is False


def test_sys_start_refuses_second_writer_while_prior_writer_is_alive(
    output_path: Path, mock_sf
) -> None:
    """A timed-out stop must not allow a second writer on the shared queue."""
    mock_sf_module, mock_file = mock_sf
    entered = threading.Event()
    unblock = threading.Event()

    def blocked_write(_data):
        entered.set()
        unblock.wait(timeout=5)

    mock_file.write.side_effect = blocked_write
    capture = _make_capture(output_path)
    capture._writer_join_timeout = 0.1
    capture.start()
    writer = capture._writer_thread
    capture._write_queue.put(("audio", np.zeros(1, dtype="int16")))
    assert entered.wait(timeout=2)
    with pytest.raises(SystemAudioTerminalError):
        capture.stop()
    mock_sf_module.SoundFile.side_effect = AssertionError("second SoundFile opened")

    try:
        with pytest.raises(RuntimeError, match="writer"):
            capture.start()
        assert capture._writer_thread is writer
        assert mock_sf_module.SoundFile.call_count == 1
    finally:
        unblock.set()
        if writer is not None:
            writer.join(timeout=3)


def test_sys_stop_writer_hang_sets_disk_write_failed(
    output_path: Path, mock_sf
) -> None:
    _, mock_file = mock_sf
    capture = _make_capture(output_path)
    capture._writer_join_timeout = 0.1
    block = threading.Event()
    release = threading.Event()

    def slow_write(_data):
        release.set()
        block.wait()

    mock_file.write.side_effect = slow_write
    capture.start()
    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    assert release.wait(timeout=2)
    with pytest.raises(SystemAudioTerminalError):
        capture.stop()
    assert capture.disk_write_failed is True

    block.set()
    mock_file.write.side_effect = None
    if capture._writer_thread is not None:
        capture._writer_thread.join(timeout=5)


def test_aggregate_rate_is_explicit_and_preserved(output_path: Path, mock_sf) -> None:
    _, mock_file = mock_sf
    capture = _make_capture(output_path, sample_rate=44100)
    capture.start()
    capture.ingest_frames(np.zeros(441, dtype=np.float32))
    capture.stop()

    assert mock_sf[0].SoundFile.call_args.kwargs["samplerate"] == 44100
    assert capture.buffer_seconds == pytest.approx(441 / 44100)
    assert mock_file.close.call_count == 1


def test_sys_soundfile_close_exception_is_disk_write_failure(
    output_path: Path, mock_sf
) -> None:
    """A SoundFile.close() exception is a visible capture failure, not a
    clean completion (INV-1 / INV-6)."""
    _, mock_file = mock_sf
    mock_file.close.side_effect = OSError("flush failed")
    capture = _make_capture(output_path)
    capture.start()
    capture.ingest_frames(np.zeros(1024, dtype=np.float32))
    with pytest.raises(SystemAudioTerminalError):
        capture.stop()

    assert capture.disk_write_failed is True
    assert capture.is_durably_closed is False
    marker = output_path.with_name(output_path.name + ".incomplete")
    assert marker.exists(), "Marker must persist after a failed close"


def test_sys_capture_energy_snapshot_is_isolated_and_non_draining(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    cfg = Config()
    gate = BatchGatePolicy()
    assert capture.transcription_energies_snapshot() == ()
    assert gate.system_threshold(
        capture.transcription_energies_snapshot(), cfg
    ) == pytest.approx(0.002)

    # Snapshot captures only bounded energy metadata; it never drains PCM.
    for _ in range(10):
        _append_buffer_chunks(capture, (np.zeros(1600, dtype=np.int16), 0.0005))
    for i in range(10):
        _append_buffer_chunks(
            capture, (np.full(1600, 100, dtype=np.int16), 0.0040 + i * 0.0002)
        )

    snapshot = capture.transcription_energies_snapshot()
    assert len(snapshot) == 20
    assert snapshot[:10] == pytest.approx((0.0005,) * 10)
    assert gate.system_threshold(snapshot, cfg) == pytest.approx(0.002)
    assert capture.buffer_seconds == pytest.approx(20 * 1600 / 48000)

    # A later append cannot mutate an earlier snapshot.
    _append_buffer_chunks(capture, (np.full(1600, 200, dtype=np.int16), 0.008))
    assert len(snapshot) == 20
    assert len(capture.transcription_energies_snapshot()) == 21


def test_sys_capture_drain_to_silence_preserves_quiet_speech_and_bounds(
    output_path: Path, mock_sf
) -> None:
    capture = _make_capture(output_path)
    # Quiet speech chunks around 0.0040 RMS, then silence around 0.0005 RMS.
    quiet_speech = np.full(4800, 131, dtype=np.int16)  # ~0.004 RMS
    silence = np.zeros(4800, dtype=np.int16)
    _append_buffer_chunks(
        capture,
        *([(quiet_speech.copy(), 0.0040)] * 10),
        *([(silence.copy(), 0.0002)] * 6),
    )
    # Default silence threshold 0.002 should cleanly find the silence boundary
    # without cutting into the 0.004 quiet speech
    result = capture.drain_to_silence(min_silence_ms=400, max_buffer_seconds=30)
    assert result is not None
    audio, energies = result
    assert len(audio) > 0
    # Drained speech energies are around 0.004
    assert max(energies) == pytest.approx(0.0040)


def test_sys_capture_raw_pcm_bytes_are_unmodified_by_vad_or_gain(
    output_path: Path, mock_sf
) -> None:
    """Archival WAV writer and buffer receive unmodified raw PCM samples."""
    capture = _make_capture(output_path, sample_rate=48000)
    capture._gain = 2.0  # Meter/display gain must NOT mutate raw bytes
    raw_input = np.array([1234, -5678, 9012, -3456], dtype=np.int16)
    capture.start()
    capture.ingest_frames(raw_input.astype(np.float32) / 32768.0)
    capture.stop()

    _, mock_file = mock_sf
    assert mock_file.write.call_count >= 1
    written_data = mock_file.write.call_args[0][0]
    # Written data must match raw_input exactly without gain 2.0 applied
    assert np.array_equal(written_data[:4], raw_input)
