"""
Durable .tmp-rename close contract (INV-1/INV-2), failed-start resource release
(INV-4/INV-6), and the three INVARIANTS.md gate tests.
"""

import threading
import time
from pathlib import Path

import numpy as np
import pytest

from scarecrow.recorder import AudioRecorder
from tests._recorder_support import mock_sd as mock_sd
from tests._recorder_support import mock_sf as mock_sf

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


def test_raw_writer_join_consumes_remaining_absolute_deadline(tmp_path, mock_sd):
    """Actual writer retains its file and marker after the admitted budget expires."""
    from unittest.mock import patch

    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder.start()
    writer = recorder._writer_thread
    entered, release = threading.Event(), threading.Event()
    write = recorder._sound_file.write

    def blocked(data):
        entered.set()
        assert release.wait(2.0)
        write(data)

    with patch.object(recorder._sound_file, "write", side_effect=blocked):
        recorder._write_queue.put(("audio", np.ones((1024, 1), dtype="int16")))
        assert entered.wait(1.0)
        started = time.monotonic()
        try:
            recorder.stop(deadline=started + 0.05)
            assert time.monotonic() - started < 0.3
            assert writer.is_alive() and recorder._writer_thread is writer
            assert not recorder.is_durably_closed
            assert recorder._output_path.with_name("audio.wav.incomplete").exists()
        finally:
            release.set()
            writer.join(1.0)
    assert not writer.is_alive() and recorder.is_durably_closed


@pytest.mark.parametrize("failure", ["stop", "close", "both"])
def test_actual_raw_stream_failure_retains_primary_and_independent_wav_close(
    tmp_path, mock_sd, failure
):
    from unittest.mock import patch

    stream = mock_sd[1]
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder.start()
    file = recorder._sound_file
    primary = OSError(f"synthetic raw {failure} failure")
    if failure in ("stop", "both"):
        stream.stop.side_effect = primary
    if failure in ("close", "both"):
        stream.close.side_effect = (
            OSError("secondary close failure") if failure == "both" else primary
        )
    with patch.object(file, "close", wraps=file.close) as close:
        with pytest.raises(OSError) as caught:
            recorder.stop()
        assert caught.value is primary
        assert recorder._stream is stream
        assert recorder.is_durably_closed and close.call_count == 1
        assert recorder._writer_thread is None
        for operation in (recorder.stop, recorder.start, recorder.restart_stream):
            with pytest.raises(OSError) as replayed:
                operation()
            assert replayed.value is primary
        assert stream.stop.call_count == stream.close.call_count == 1
        assert close.call_count == 1
        if failure == "both":
            assert any("secondary close failure" in note for note in primary.__notes__)


async def test_native_owner_retains_actual_raw_stop_failure_and_active_session():
    from unittest.mock import patch

    from tests.native_pipeline_harness import native_pipeline

    async with native_pipeline(with_runtime=True) as owner:
        raw, session, batch = owner.audio_recorder, owner.session, owner._batch
        stream, file = raw._stream, raw._sound_file
        primary = RuntimeError("synthetic PortAudio stop failure")
        with (
            patch.object(stream, "stop", side_effect=primary) as stop,
            patch.object(stream, "close", wraps=stream.close) as close,
        ):
            response = owner._runtime.dispatch_operation(
                {"command": "stop", "request_id": "raw-stop-failure"}
            ).wait(2.0)
            assert not response.ok
            assert owner._terminal_error is primary
            assert owner.audio_recorder is raw and raw._stream is stream
            assert file.closed and raw.is_durably_closed
            assert owner._batch is batch and owner.session is session
            assert (
                session.active_marker_path.exists()
                and not owner.post_processing_pending
            )
            assert owner.resource_snapshot.state.value == "quarantined"
            for operation in (owner.stop, owner.discard, raw.stop, raw.start):
                with pytest.raises(RuntimeError) as replayed:
                    operation()
                assert replayed.value is primary
            assert stop.call_count == close.call_count == 1
            messages = [
                event.payload.get("message", "")
                for event in owner._runtime.drain_events()
            ]
            assert "Stopped" not in messages
            assert any(str(primary) in message for message in messages)
        stream.stop()
        batch.shutdown(wait=True)
