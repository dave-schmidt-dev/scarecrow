"""
Writer-thread crash resilience and full-write-queue backpressure/shutdown behavior.
"""

import threading
from pathlib import Path

import numpy as np

from scarecrow.recorder import AudioRecorder
from tests._recorder_support import mock_sd as mock_sd
from tests._recorder_support import mock_sf as mock_sf
from tests._recorder_support import output_path as output_path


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


def test_writer_thread_handles_disk_error(
    output_path: Path, mock_sd, mock_sf, caplog
) -> None:
    """Writer thread must set _disk_write_failed on OSError."""
    _, mock_file = mock_sf
    mock_file.write.side_effect = OSError("disk full")
    recorder = AudioRecorder(output_path)
    recorder.start()

    indata = np.ones((1024, 1), dtype="int16") * 500
    recorder._callback(indata, 1024, None, None)
    recorder._callback(indata, 1024, None, None)

    recorder.stop()

    assert recorder.disk_write_failed is True
    assert mock_file.write.call_count == 2
    assert sum(r.message == "Audio file write failed" for r in caplog.records) == 1
    assert "disk may be full" in recorder._last_warning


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
