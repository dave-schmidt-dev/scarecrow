"""Public contract tests for :class:`scarecrow.batching.BatchCoordinator`.

Policy and job-ledger details belong to their own test modules. This file
covers only behavior visible through the coordinator facade.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from dataclasses import FrozenInstanceError

import numpy as np
import pytest

from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings
from scarecrow.config import Config

AUDIO = np.full(1000, 0.1, dtype=np.float32)


class FakeRecorder:
    """Hardware-free recorder/capture stand-in with configurable drains."""

    def __init__(
        self,
        *,
        drain_to_silence_result=None,
        drain_buffer_result=None,
        drain_buffer_with_energies_result=None,
        buffer_seconds: float = 0.0,
    ) -> None:
        self.drain_to_silence_result = drain_to_silence_result
        self.drain_buffer_result = drain_buffer_result
        self.drain_buffer_with_energies_result = drain_buffer_with_energies_result
        self.buffer_seconds = buffer_seconds
        self.drain_to_silence_calls: list[dict] = []
        self.drain_buffer_calls = 0
        self.drain_buffer_with_energies_calls = 0

    def drain_to_silence(self, **kwargs):
        self.drain_to_silence_calls.append(kwargs)
        result = self.drain_to_silence_result
        self.drain_to_silence_result = None
        return result

    def drain_buffer(self):
        self.drain_buffer_calls += 1
        return self.drain_buffer_result

    def drain_buffer_with_energies(self):
        self.drain_buffer_with_energies_calls += 1
        if self.drain_buffer_with_energies_result is not None:
            return self.drain_buffer_with_energies_result
        if self.drain_buffer_result is None:
            return None
        return self.drain_buffer_result, [1.0] * 10


class FakeTranscriber:
    """Synchronous, deterministic transcriber double."""

    def __init__(self, *, text: str = "", consecutive_failures: int = 0) -> None:
        self.text = text
        self.consecutive_failures = consecutive_failures
        self.calls: list[dict] = []

    def transcribe_batch(
        self,
        audio,
        batch_elapsed,
        *,
        source: str = "mic",
        emit_callback: bool = True,
        max_retries: int | None = None,
    ):
        self.calls.append(
            {
                "audio": audio,
                "batch_elapsed": batch_elapsed,
                "source": source,
                "emit_callback": emit_callback,
                "max_retries": max_retries,
            }
        )
        return self.text or f"{source} text"


class BlockingTranscriber(FakeTranscriber):
    """Block the first worker call so public busy/FIFO state is observable."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.invocations: list[str] = []

    def transcribe_batch(self, audio, batch_elapsed, *, source="mic", **kwargs):
        self.invocations.append(source)
        if len(self.invocations) == 1:
            self.started.set()
            assert self.release.wait(2.0)
        return super().transcribe_batch(audio, batch_elapsed, source=source, **kwargs)


class FailingTranscriber(FakeTranscriber):
    """Transcriber that fails every worker call."""

    def transcribe_batch(self, *args, **kwargs):
        raise RuntimeError("synthetic transcription failure")


class CallbackTranscriber(FakeTranscriber):
    """Worker double that invokes a coordinator result callback in-flight."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.callback = None

    def transcribe_batch(self, audio, batch_elapsed, *, source="mic", **kwargs):
        self.started.set()
        assert self.release.wait(2.0)
        if self.callback is not None:
            self.callback("stale result", batch_elapsed, source=source)
        return "worker result"


def _bindings(**overrides):
    transcripts: list[tuple] = overrides.pop("_transcripts", [])
    warnings: list[str] = overrides.pop("_warnings", [])
    errors: list[str] = overrides.pop("_errors", [])
    statuses: list[tuple] = overrides.pop("_statuses", [])
    submissions: list[tuple[str, object, int]] = overrides.pop("_submissions", [])

    def on_transcript(text, batch_elapsed=None, *, include_ui=True, source="mic"):
        transcripts.append((text, batch_elapsed, include_ui, source))

    def on_warning(message, **_kwargs):
        warnings.append(message)

    def on_error(message):
        errors.append(message)

    def on_status(message, *, error=False):
        statuses.append((message, error))

    def on_submit(source, audio, elapsed):
        submissions.append((source, audio, elapsed))

    defaults = dict(
        transcriber=FakeTranscriber(),
        on_transcript=on_transcript,
        on_warning=on_warning,
        on_error=on_error,
        post_to_ui=lambda callback, *args: callback(*args),
        cfg=Config(),
        mic_muted=lambda: False,
        sys_muted=lambda: False,
        rotation_guard=lambda: False,
        on_status=on_status,
        on_submit=on_submit,
    )
    defaults.update(overrides)
    return (
        BatchCoordinatorBindings(**defaults),
        transcripts,
        warnings,
        errors,
        statuses,
        submissions,
    )


def _wait(*futures: Future | None, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    for future in futures:
        if future is None:
            continue
        future.result(timeout=max(0.0, deadline - time.monotonic()))


def _wait_pending(coordinator: BatchCoordinator) -> None:
    _wait(*coordinator.snapshot.pending_futures)


def test_submit_rejects_empty_audio() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", [], 0) is False
    assert coordinator.snapshot.pending_count == 0


def test_slow_capture_submit_logs_bounded_timing_metadata(caplog) -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    clock = iter((10.0, 12.0))
    coordinator._impl._monotonic = lambda: next(clock)
    coordinator._impl._note_live_elapsed(12)

    with caplog.at_level("WARNING", logger="scarecrow.batch_jobs"):
        coordinator._impl._observe_submission("mic", AUDIO, 2)

    assert "Slow capture buffering before STT submit" in caplog.text
    assert "source=mic" in caplog.text
    assert "window_elapsed=2" in caplog.text
    assert "live_elapsed=12" in caplog.text
    assert "audio_seconds=" in caplog.text
    # Net of the window's own 1000-sample (0.0625 s) length: 12.0 - 0.0625.
    assert "capture_to_submit=11.938s" in caplog.text


def test_capture_to_submit_excludes_the_windows_own_audio_length(caplog) -> None:
    """A 5 s window submitted promptly after its capture is not slow buffering."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    rate = coordinator._impl._sample_rate()
    window = np.full(5 * rate, 0.1, dtype=np.float32)
    clock = iter((10.0, 10.2))
    coordinator._impl._monotonic = lambda: next(clock)
    coordinator._impl._note_live_elapsed(15)

    with caplog.at_level("WARNING", logger="scarecrow.batch_jobs"):
        # Window stamped 5 s behind live: raw delay is 5.2 s, net is 0.2 s.
        coordinator._impl._observe_submission("mic", window, 10)

    assert "Slow capture buffering before STT submit" not in caplog.text


def test_capture_to_submit_still_warns_on_real_buffering_delay(caplog) -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    rate = coordinator._impl._sample_rate()
    window = np.full(5 * rate, 0.1, dtype=np.float32)
    clock = iter((10.0, 11.5))
    coordinator._impl._monotonic = lambda: next(clock)
    coordinator._impl._note_live_elapsed(15)

    with caplog.at_level("WARNING", logger="scarecrow.batch_jobs"):
        coordinator._impl._observe_submission("mic", window, 10)

    assert "capture_to_submit=1.500s" in caplog.text


def test_fast_capture_submit_does_not_warn(caplog) -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    clock = iter((10.0, 10.1))
    coordinator._impl._monotonic = lambda: next(clock)
    coordinator._impl._note_live_elapsed(2)

    with caplog.at_level("WARNING", logger="scarecrow.batch_jobs"):
        coordinator._impl._observe_submission("sys", AUDIO, 2)

    assert "Slow capture buffering before STT submit" not in caplog.text


def test_public_submit_reports_busy_source_and_loss() -> None:
    transcriber = BlockingTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 0) is True
    assert transcriber.started.wait(1.0)
    assert coordinator.submit("mic", AUDIO, 1) is False
    assert coordinator.snapshot.mic_busy is True
    assert coordinator.snapshot.loss.inflight_skips == 1

    transcriber.release.set()
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)


def test_public_submit_allows_sys_while_mic_is_busy() -> None:
    transcriber = BlockingTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 0) is True
    assert transcriber.started.wait(1.0)
    assert coordinator.submit("sys", AUDIO, 1) is True
    assert coordinator.snapshot.mic_busy is True
    assert coordinator.snapshot.sys_busy is True
    assert coordinator.snapshot.pending_count == 2

    transcriber.release.set()
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)


def test_public_reap_removes_completed_and_surfaces_failure() -> None:
    warnings: list[str] = []
    bindings, *_ = _bindings(transcriber=FailingTranscriber(), _warnings=warnings)
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 3) is True
    future = coordinator.snapshot.pending_futures[0]
    with pytest.raises(RuntimeError, match="synthetic"):
        future.result(timeout=1.0)
    coordinator.reap()

    assert coordinator.snapshot.pending_count == 0
    assert any("Batch transcription failed" in warning for warning in warnings)
    coordinator.shutdown(wait=True)


def test_circuit_breaker_uses_public_loss_and_surface_callbacks() -> None:
    warnings: list[str] = []
    statuses: list[tuple] = []
    bindings, *_ = _bindings(
        transcriber=FakeTranscriber(consecutive_failures=3),
        _warnings=warnings,
        _statuses=statuses,
    )
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 0) is False
    assert coordinator.submit("sys", AUDIO, 0) is False
    assert coordinator.snapshot.loss.breaker_skips == 2
    assert len(warnings) == 1
    assert statuses == [("Transcription unavailable", True)]


def test_snapshot_is_immutable_and_exposes_submission_state() -> None:
    transcriber = BlockingTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 42) is True
    assert transcriber.started.wait(1.0)
    snapshot = coordinator.snapshot
    assert snapshot.pending_count == 1
    assert snapshot.active_count == 1
    assert snapshot.mic_busy is True
    assert isinstance(snapshot.pending_futures, tuple)
    with pytest.raises(FrozenInstanceError):
        snapshot.generation = 99  # type: ignore[misc]

    transcriber.release.set()
    _wait_pending(coordinator)
    coordinator.reap()
    assert coordinator.snapshot.pending_count == 0
    assert coordinator.snapshot.mic_busy is False
    coordinator.shutdown(wait=True)


def test_poll_drain_preserves_sys_before_mic_order() -> None:
    submissions: list[tuple[str, object, int]] = []
    bindings, *_ = _bindings(_submissions=submissions)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))
    sys_cap = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))

    coordinator.poll_drain(mic, sys_cap, elapsed=5)

    assert [source for source, _, _ in submissions] == ["sys", "mic"]
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)


def test_boundary_drain_preserves_sys_before_mic_order() -> None:
    submissions: list[tuple[str, object, int]] = []
    bindings, *_ = _bindings(_submissions=submissions)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, [1.0] * 10))
    sys_cap = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, [1.0] * 10))

    coordinator.boundary_drain(mic, sys_cap, elapsed=8)

    assert [source for source, _, _ in submissions] == ["sys", "mic"]
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)


def test_poll_drain_honors_mute_and_rotation_boundaries() -> None:
    bindings, *_ = _bindings(mic_muted=lambda: True, sys_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))
    sys_cap = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))

    coordinator.poll_drain(mic, sys_cap, elapsed=5)
    assert mic.drain_to_silence_calls == []
    assert sys_cap.drain_to_silence_calls == []

    warnings: list[str] = []
    guarded, *_ = _bindings(rotation_guard=lambda: True, _warnings=warnings)
    BatchCoordinator(guarded).poll_drain(mic, sys_cap, elapsed=6)
    assert warnings


def test_pause_drain_queues_fifo_work_behind_busy_source() -> None:
    transcriber = BlockingTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    assert coordinator.submit("mic", AUDIO, 0) is True
    assert transcriber.started.wait(1.0)

    recorder = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, [1.0] * 10))
    coordinator.pause_drain(recorder, None, elapsed=10)
    assert coordinator.snapshot.pending_count == 2
    assert coordinator.snapshot.mic_busy is True

    transcriber.release.set()
    _wait_pending(coordinator)
    assert transcriber.invocations[:2] == ["mic", "mic"]
    coordinator.shutdown(wait=True)


def test_public_loss_ledger_tracks_dropped_audio() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator.record_loss("busy_skips", 1600)
    coordinator.record_loss("failed_drops", 800)
    loss = coordinator.snapshot.loss

    assert loss.busy_skips == 1
    assert loss.failed_drops == 1
    assert loss.dropped_audio_seconds == pytest.approx(0.15)


def test_generation_fence_drops_late_worker_result() -> None:
    transcriber = CallbackTranscriber()
    transcripts: list[tuple] = []
    bindings, *_ = _bindings(transcriber=transcriber, _transcripts=transcripts)
    coordinator = BatchCoordinator(bindings)
    transcriber.callback = coordinator.on_result

    assert coordinator.submit("mic", AUDIO, 12) is True
    assert transcriber.started.wait(1.0)
    before = coordinator.snapshot.generation
    coordinator.set_ignore_results(True)
    coordinator.set_ignore_results(False)
    assert coordinator.snapshot.generation > before

    transcriber.release.set()
    _wait_pending(coordinator)
    assert transcripts == []
    assert coordinator.snapshot.loss.stale_drops == 1

    coordinator.on_result("current result", 13)
    assert transcripts[0][0] == "current result"
    coordinator.shutdown(wait=True)


def test_device_rebuild_boundary_resets_only_mic_window() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator.reset_windows(4)

    coordinator.device_rebuild_boundary("mic", 9)
    snapshot = coordinator.snapshot
    assert snapshot.mic_window_start == 9
    assert snapshot.sys_window_start == 4


def test_mute_boundary_submits_audio_and_updates_window() -> None:
    submissions: list[tuple[str, object, int]] = []
    bindings, *_ = _bindings(_submissions=submissions)
    coordinator = BatchCoordinator(bindings)
    recorder = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.mute_boundary("mic", recorder, elapsed=7)

    assert recorder.drain_buffer_calls == 1
    assert [source for source, _, _ in submissions] == ["mic"]
    assert coordinator.snapshot.mic_window_start == 7
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)


def test_suppressed_sys_soft_drain_advances_window_start() -> None:
    submissions: list[tuple[str, object, int]] = []
    bindings, *_ = _bindings(_submissions=submissions)
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(
        drain_to_silence_result=(AUDIO, [0.0] * 10),
    )

    coordinator.poll_drain(None, sys_cap, elapsed=5)
    sys_cap.drain_to_silence_result = (AUDIO, [1.0] * 10)
    coordinator.poll_drain(None, sys_cap, elapsed=9)

    assert [(source, elapsed) for source, _, elapsed in submissions] == [("sys", 5)]
    coordinator.shutdown(wait=True)


def test_suppressed_sys_force_flush_advances_window_start() -> None:
    submissions: list[tuple[str, object, int]] = []
    bindings, *_ = _bindings(_submissions=submissions)
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, [0.0] * 10),
    )

    coordinator.boundary_drain(None, sys_cap, elapsed=5, check_busy=True)
    sys_cap.drain_buffer_with_energies_result = (AUDIO, [1.0] * 10)
    coordinator.boundary_drain(None, sys_cap, elapsed=9, check_busy=True)

    assert [(source, elapsed) for source, _, elapsed in submissions] == [("sys", 5)]
    coordinator.shutdown(wait=True)


def test_shutdown_flush_fences_workers_and_flushes_tail() -> None:
    transcripts: list[tuple] = []
    submissions: list[tuple[str, object, int]] = []
    bindings, *_ = _bindings(
        transcriber=FakeTranscriber(text="tail"),
        _transcripts=transcripts,
        _submissions=submissions,
    )
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)
    before = coordinator.snapshot.generation

    assert coordinator.shutdown_flush(mic, sys_cap, include_ui=False) is True
    assert coordinator.snapshot.generation > before
    assert [source for source, _, _ in submissions] == ["mic", "sys"]
    assert [entry[0] for entry in transcripts] == ["tail", "tail"]
    coordinator.shutdown(wait=True)


def test_flush_final_surfaces_transcriber_error() -> None:
    errors: list[str] = []
    bindings, *_ = _bindings(transcriber=FailingTranscriber(), _errors=errors)
    coordinator = BatchCoordinator(bindings)
    recorder = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(recorder, None, include_ui=True)

    assert len(errors) == 1
    assert "Final batch transcription failed" in errors[0]
    coordinator.shutdown(wait=True)
