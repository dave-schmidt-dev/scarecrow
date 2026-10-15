"""Causal system-source terminal proof using actual ingestion and writer work."""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.sys_audio import SystemAudioCapture
from scarecrow.system_audio_terminal import SystemAudioTerminalError


class File:
    """Synthetic file effects with explicit write/close observations."""

    def __init__(self):
        self.writes = []
        self.closes = []
        self.write_error = self.close_error = None
        self.write_entered = threading.Event()
        self.write_release = threading.Event()
        self.write_release.set()
        self.close_entered = threading.Event()
        self.close_release = threading.Event()
        self.close_release.set()

    def write(self, pcm):
        self.write_entered.set()
        assert self.write_release.wait(2.0)
        if self.write_error is not None:
            raise self.write_error
        self.writes.append(pcm.copy())

    def close(self):
        self.closes.append(threading.current_thread())
        self.close_entered.set()
        assert self.close_release.wait(2.0)
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def source(tmp_path, monkeypatch):
    file = File()
    monkeypatch.setattr("soundfile.SoundFile", lambda *_args, **_kwargs: file)
    capture = SystemAudioCapture(tmp_path / "system.wav", sample_rate=48000)
    yield capture, file
    # Failed source ownership is deliberately unresolved. Release only these
    # synthetic effects after assertions; never retry the production Stop.
    file.write_release.set()
    file.close_release.set()
    writer = capture._writer_thread
    if writer is not None and writer.ident is not None:
        capture._shutdown_requested.set()
        with contextlib.suppress(queue.Full):
            capture._write_queue.put_nowait(None)
        writer.join(2.0)
        assert not writer.is_alive()


def wait_for(predicate):
    limit = time.monotonic() + 1.0
    while not predicate():
        assert time.monotonic() < limit
        time.sleep(0.001)


def run_in_thread(callback):
    errors = []

    def run():
        try:
            callback()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def assert_replay(capture, error):
    for operation in (capture.stop, capture.start):
        with pytest.raises(SystemAudioTerminalError) as repeated:
            operation()
        assert repeated.value is error
        assert repeated.value.outcome is capture.terminal_outcome


def test_healthy_terminal_proves_all_facts_preserves_buffer_and_restarts(source):
    capture, file = source
    capture.start()
    writer = capture._writer_thread
    capture.ingest_frames(np.full(480, 0.25, np.float32))
    buffer = capture._transcription_buffer
    assert capture.stop(deadline=time.monotonic() + 1.0) == capture._output_path
    outcome = capture.terminal_outcome
    assert outcome.ok and outcome.archive_complete and outcome.file_closed
    assert outcome.open_terminated and outcome.ingestion_terminated
    assert outcome.writer_terminated and not writer.is_alive()
    assert capture._transcription_buffer is buffer
    assert capture.drain_buffer_with_spans() is not None
    assert file.closes == [writer]
    assert not capture._incomplete_marker_path.exists()
    assert capture.stop() == capture._output_path and file.closes == [writer]
    capture.start()
    assert capture.terminal_outcome is None and not capture.is_durably_closed
    capture.stop()


def test_ingestion_timeout_never_signals_writer_or_releases_retained_effects(source):
    capture, file = source
    capture.start()
    writer, buffer, handoff = (
        capture._writer_thread,
        capture._transcription_buffer,
        capture._write_queue,
    )
    entered, release = threading.Event(), threading.Event()
    original = capture._ingest_tail

    def tail(pcm):
        entered.set()
        assert release.wait(2.0)
        original(pcm)

    with patch.object(capture, "_ingest_tail", side_effect=tail):
        ingest, errors = run_in_thread(
            lambda: capture.ingest_frames(np.full(480, 0.25, np.float32))
        )
        assert entered.wait(1.0)
        try:
            with pytest.raises(SystemAudioTerminalError) as first:
                capture.stop(deadline=time.monotonic() + 0.03)
            outcome = first.value.outcome
            assert not outcome.ingestion_terminated and outcome.inflight_ingestions == 1
            assert not outcome.writer_terminated and not outcome.file_closed
            assert capture._writer_thread is writer and writer.is_alive()
            assert (
                capture._write_queue is handoff
                and capture._transcription_buffer is buffer
            )
            assert capture._sound_file is file and not file.closes
            assert not capture._shutdown_requested.is_set()
            before = capture.capture_progress["frame_count"]
            capture.ingest_frames(np.ones(480, np.float32))
            assert capture.capture_progress["frame_count"] == before
            assert capture._incomplete_marker_path.exists()
            assert_replay(capture, first.value)
        finally:
            release.set()
            ingest.join(1.0)
        assert not ingest.is_alive() and not errors
        assert capture.drain_buffer_with_spans() is not None
        assert capture.terminal_outcome is outcome and not outcome.ok
        assert not capture._shutdown_requested.is_set() and not file.closes


def test_ingestion_and_blocked_writer_share_one_absolute_deadline(source):
    capture, file = source
    file.write_release.clear()
    capture.start()
    entered, release = threading.Event(), threading.Event()
    original_tail = capture._ingest_tail

    def tail(pcm):
        entered.set()
        assert release.wait(2.0)
        original_tail(pcm)

    with patch.object(capture, "_ingest_tail", side_effect=tail):
        ingest, errors = run_in_thread(
            lambda: capture.ingest_frames(np.ones(480, np.float32))
        )
        assert entered.wait(1.0) and file.write_entered.wait(1.0)
        deadline = time.monotonic() + 0.15
        with (
            patch.object(
                capture, "_fence_ingestion", wraps=capture._fence_ingestion
            ) as fence,
            patch.object(
                capture,
                "_bounded_writer_shutdown",
                wraps=capture._bounded_writer_shutdown,
            ) as shutdown,
        ):
            stop, stop_errors = run_in_thread(lambda: capture.stop(deadline=deadline))
            wait_for(lambda: capture._source_closing)
            time.sleep(0.06)
            release.set()
            stop.join(0.25)
            ingest.join(1.0)
            assert not stop.is_alive() and not ingest.is_alive() and not errors
            assert len(stop_errors) == 1 and isinstance(
                stop_errors[0], SystemAudioTerminalError
            )
            assert fence.call_args.args == (deadline,) and shutdown.call_args.args == (
                deadline,
            )
        outcome = stop_errors[0].outcome
        assert outcome.ingestion_terminated and not outcome.writer_terminated
        assert not outcome.file_closed and not capture.is_durably_closed


@pytest.mark.parametrize("failure", ["write", "crash", "close", "drop"])
def test_archive_failure_retains_exact_ownership_and_never_retries_close(
    source, failure
):
    capture, file = source
    if failure == "write":
        file.write_error = OSError("synthetic write failure")
    elif failure == "crash":
        file.write_error = RuntimeError("synthetic writer crash")
    elif failure == "close":
        file.close_error = OSError("synthetic close failure")
    capture.start()
    writer, buffer = capture._writer_thread, capture._transcription_buffer
    if failure == "drop":
        with patch.object(capture._write_queue, "put_nowait", side_effect=queue.Full):
            capture.ingest_frames(np.ones(480, np.float32))
    else:
        capture.ingest_frames(np.ones(480, np.float32))
    with pytest.raises(
        SystemAudioTerminalError, match="system archive close is unproven"
    ) as first:
        capture.stop()
    outcome = first.value.outcome
    assert (
        outcome.open_terminated
        and outcome.ingestion_terminated
        and outcome.writer_terminated
    )
    assert outcome.file_closed is (failure != "close")
    assert not outcome.archive_complete and not capture.is_durably_closed
    assert outcome.dropped_frames == (1 if failure == "drop" else 0)
    assert capture._sound_file is file and capture._writer_thread is writer
    assert (
        capture._transcription_buffer is buffer
        and capture.drain_buffer_with_spans() is not None
    )
    assert not writer.is_alive() and file.closes == [writer]
    assert capture._incomplete_marker_path.exists()
    assert_replay(capture, first.value)
    assert file.closes == [writer]


def test_late_writer_completion_cannot_promote_failed_terminal_or_remove_marker(source):
    capture, file = source
    file.write_release.clear()
    capture.start()
    writer = capture._writer_thread
    capture.ingest_frames(np.ones(480, np.float32))
    assert file.write_entered.wait(1.0)
    with pytest.raises(SystemAudioTerminalError) as first:
        capture.stop(deadline=time.monotonic() + 0.03)
    outcome = capture.terminal_outcome
    file.write_release.set()
    writer.join(1.0)
    assert not writer.is_alive() and file.closes == [writer]
    assert capture._file_closed and not outcome.file_closed
    assert capture.terminal_outcome is outcome and not capture.is_durably_closed
    assert capture._incomplete_marker_path.exists() and capture._sound_file is file
    assert_replay(capture, first.value)


@pytest.mark.parametrize("prior_success", [False, True])
def test_pending_constructor_timeout_retains_late_handle_and_invalidates_old_proof(
    source, monkeypatch, prior_success
):
    capture, _original_file = source
    if prior_success:
        capture.start()
        capture.stop()
        assert capture.terminal_outcome.ok
    entered, release, late_file = threading.Event(), threading.Event(), File()
    calls = []

    def constructor(*_args, **_kwargs):
        calls.append(True)
        entered.set()
        assert release.wait(2.0)
        return late_file

    monkeypatch.setattr("soundfile.SoundFile", constructor)
    opener, errors = run_in_thread(capture.start)
    assert entered.wait(1.0)
    try:
        assert capture.terminal_outcome is None and not capture.is_durably_closed
        with pytest.raises(SystemAudioTerminalError) as first:
            capture.stop(deadline=time.monotonic() + 0.03)
        assert not first.value.outcome.open_terminated
        assert (
            not first.value.outcome.file_closed
            and not capture._shutdown_requested.is_set()
        )
    finally:
        release.set()
        opener.join(1.0)
    assert not opener.is_alive() and errors == [first.value]
    assert capture._sound_file is late_file and capture._writer_thread is None
    assert not capture.is_recording and not late_file.closes
    assert calls == [True] and capture._incomplete_marker_path.exists()
    assert_replay(capture, first.value)
    assert calls == [True] and not late_file.closes
    # Dispose only the synthetic handle after retained-proof assertions.
    late_file.close()


def test_stop_waits_for_pending_constructor_and_never_enables_late_ingestion(
    source, monkeypatch
):
    capture, file = source
    entered, release = threading.Event(), threading.Event()

    def constructor(*_args, **_kwargs):
        entered.set()
        assert release.wait(2.0)
        return file

    monkeypatch.setattr("soundfile.SoundFile", constructor)
    opener, errors = run_in_thread(capture.start)
    assert entered.wait(1.0)
    stopper, stop_errors = run_in_thread(
        lambda: capture.stop(deadline=time.monotonic() + 1.0)
    )
    wait_for(lambda: capture._source_closing)
    assert stopper.is_alive() and not file.closes
    release.set()
    opener.join(1.0)
    stopper.join(1.0)
    assert (
        not opener.is_alive()
        and not stopper.is_alive()
        and not errors
        and not stop_errors
    )
    assert capture.terminal_outcome.ok and not capture.is_recording
    assert len(file.closes) == 1 and not file.writes
    capture.ingest_frames(np.ones(480, np.float32))
    assert capture.capture_progress["frame_count"] == 0


def test_stop_covers_admitted_writer_start_and_retains_late_started_thread(source):
    capture, file = source
    entered, release = threading.Event(), threading.Event()
    original_start = threading.Thread.start

    def start(thread):
        if thread.name == "sys-wav-writer":
            entered.set()
            assert release.wait(2.0)
        original_start(thread)

    with patch.object(threading.Thread, "start", start):
        opener, errors = run_in_thread(capture.start)
        assert entered.wait(1.0)
        try:
            with pytest.raises(SystemAudioTerminalError) as first:
                capture.stop(deadline=time.monotonic() + 0.03)
            assert not first.value.outcome.open_terminated
            assert not first.value.outcome.file_closed and not file.closes
        finally:
            release.set()
            opener.join(1.0)
    assert not opener.is_alive() and errors == [first.value]
    assert capture._writer_thread.is_alive() and not capture.is_recording
    assert not capture._shutdown_requested.is_set()
    assert_replay(capture, first.value)


def test_constructor_failure_cannot_be_reset_or_reopened(source, monkeypatch):
    capture, file = source
    with patch(
        "soundfile.SoundFile", side_effect=OSError("open failed")
    ) as constructor:
        with pytest.raises(OSError, match="open failed"):
            capture.start()
        with pytest.raises(SystemAudioTerminalError) as first:
            capture.stop()
        assert (
            first.value.outcome.open_terminated and not first.value.outcome.file_closed
        )
        assert_replay(capture, first.value)
        constructor.assert_called_once()
    assert not file.closes and capture._incomplete_marker_path.exists()


def test_full_policy_admission_is_counted_and_postfence_calls_have_no_effect(source):
    capture, file = source
    entered, release = threading.Event(), threading.Event()
    visits = []

    class Boundary:
        staging_epoch = None  # This fixture admits legacy PCM, never staged routing.

        @contextlib.contextmanager
        def raw_admission(self):
            visits.append(True)
            entered.set()
            assert release.wait(2.0)
            yield True

    boundary = Boundary()
    capture.bind_routing_boundary(boundary)
    capture.start()
    ingest, errors = run_in_thread(
        lambda: capture.ingest_frames(np.ones(480, np.float32))
    )
    assert entered.wait(1.0)
    try:
        with pytest.raises(SystemAudioTerminalError) as first:
            capture.stop(deadline=time.monotonic() + 0.03)
        assert not first.value.outcome.ingestion_terminated
        assert not capture._shutdown_requested.is_set() and not file.closes
        assert boundary in capture._terminal_resources
        capture.ingest_frames(np.ones(480, np.float32))
        assert visits == [True]
    finally:
        release.set()
        ingest.join(1.0)
    assert not ingest.is_alive() and not errors
    assert capture.capture_progress["frame_count"] == 1
    assert capture.drain_buffer_with_spans() is not None
    assert_replay(capture, first.value)


def test_concurrent_stop_and_blocked_file_close_share_failure_without_repeat(source):
    capture, file = source
    capture.start()
    writer = capture._writer_thread
    file.close_release.clear()
    with patch.object(
        capture._shutdown_requested, "set", wraps=capture._shutdown_requested.set
    ) as signal:
        first, first_errors = run_in_thread(
            lambda: capture.stop(deadline=time.monotonic() + 0.08)
        )
        assert file.close_entered.wait(1.0)
        second, second_errors = run_in_thread(
            lambda: capture.stop(deadline=time.monotonic() + 0.02)
        )
        second.join(0.2)
        first.join(0.2)
        assert not first.is_alive() and not second.is_alive()
        assert len(first_errors) == len(second_errors) == 1
        assert first_errors[0] is second_errors[0]
        assert isinstance(first_errors[0], SystemAudioTerminalError)
        assert not first_errors[0].outcome.file_closed
        signal.assert_called_once()
    assert file.closes == [writer] and capture._sound_file is file
    file.close_release.set()
    writer.join(1.0)
    assert not writer.is_alive() and file.closes == [writer]
    assert not capture.is_durably_closed and capture._incomplete_marker_path.exists()
    assert_replay(capture, first_errors[0])


@pytest.mark.parametrize("deadline", [float("inf"), float("nan")])
def test_nonfinite_deadline_is_rejected_before_source_effects(source, deadline):
    capture, file = source
    capture.start()
    with pytest.raises(ValueError, match="finite"):
        capture.stop(deadline=deadline)
    assert capture.is_recording and capture.terminal_outcome is None and not file.closes
    capture.stop()
