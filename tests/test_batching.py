"""Unit tests for scarecrow.batching.BatchCoordinator, in isolation.

No Textual App involved — the coordinator is exercised directly with fakes
for recorders/transcriber and plain-function callbacks. See
``scarecrow/batching.py``'s module docstring and phase3-touchpoints.md for
the app.py methods each coordinator method replaces.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from unittest.mock import MagicMock

from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings
from scarecrow.config import Config

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRecorder:
    """Stand-in for AudioRecorder/SystemAudioCapture — duck-typed, no hardware."""

    def __init__(
        self,
        *,
        drain_to_silence_result=None,
        drain_buffer_result=None,
        buffer_seconds: float = 0.0,
    ) -> None:
        self.drain_to_silence_result = drain_to_silence_result
        self.drain_buffer_result = drain_buffer_result
        self.buffer_seconds = buffer_seconds
        self.drain_to_silence_calls: list[dict] = []
        self.drain_buffer_calls = 0
        self.paused = False

    def drain_to_silence(self, **kwargs):
        self.drain_to_silence_calls.append(kwargs)
        return self.drain_to_silence_result

    def drain_buffer(self):
        self.drain_buffer_calls += 1
        return self.drain_buffer_result

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False


class FakeTranscriber:
    """Stand-in for scarecrow.transcriber.Transcriber.

    Unlike the real Transcriber, this does NOT dispatch on_batch_result/
    on_sys_batch_result itself (those are exercised directly in the
    result-emission tests below) — it just records calls and returns text
    synchronously, which is all submit()/flush_final() need.
    """

    def __init__(self, *, text: str = "", consecutive_failures: int = 0) -> None:
        self.text = text
        self.consecutive_failures = consecutive_failures
        self.calls: list[dict] = []
        self.thread_names: list[str] = []

    def transcribe_batch(
        self,
        audio,
        batch_elapsed,
        *,
        source: str = "mic",
        emit_callback: bool = True,
        max_retries: int | None = None,
    ):
        self.thread_names.append(threading.current_thread().name)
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


def _bindings(**overrides) -> BatchCoordinatorBindings:
    transcripts: list[tuple] = overrides.pop("_transcripts", [])
    warnings: list[str] = overrides.pop("_warnings", [])
    errors: list[str] = overrides.pop("_errors", [])
    statuses: list[tuple] = overrides.pop("_statuses", [])

    def on_transcript(text, batch_elapsed=None, *, include_ui=True, source="mic"):
        transcripts.append((text, batch_elapsed, include_ui, source))

    def on_warning(message):
        warnings.append(message)

    def on_error(message):
        errors.append(message)

    def on_status(message, *, error=False):
        statuses.append((message, error))

    def post_to_ui(callback, *args):
        callback(*args)

    defaults = dict(
        transcriber=FakeTranscriber(),
        on_transcript=on_transcript,
        on_warning=on_warning,
        on_error=on_error,
        post_to_ui=post_to_ui,
        cfg=Config(),
        mic_muted=lambda: False,
        sys_muted=lambda: False,
        rotation_guard=lambda: False,
        on_status=on_status,
    )
    defaults.update(overrides)
    bindings = BatchCoordinatorBindings(**defaults)
    # Stash the observation lists on the bindings object for test access —
    # harmless (dataclass has no __slots__ conflict; this is just Python
    # attribute assignment on a slots=True dataclass instance would fail,
    # so return them alongside instead).
    return bindings, transcripts, warnings, errors, statuses


def _track_submit_order(coordinator: BatchCoordinator) -> list[str]:
    """Mirrors tests/test_app_echo_ordering.py's _track_submit_order helper."""
    order: list[str] = []
    original = coordinator.submit

    def tracked(source, audio, elapsed):
        order.append(source)
        return original(source, audio, elapsed)

    coordinator.submit = tracked  # type: ignore[method-assign]
    return order


def _wait(*futures: Future | None, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    for f in futures:
        if f is None:
            continue
        remaining = max(0.0, deadline - time.monotonic())
        f.result(timeout=remaining)


AUDIO = [0.1] * 1000  # any truthy len()-able sequence stands in for np.ndarray


# ---------------------------------------------------------------------------
# _ensure_executor — single-worker guard (moved from
# test_batch_executor_is_single_worker)
# ---------------------------------------------------------------------------


def test_ensure_executor_is_single_worker() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    executor = coordinator._ensure_executor()

    assert executor._max_workers == 1
    # Idempotent — a second call returns the same executor.
    assert coordinator._ensure_executor() is executor


# ---------------------------------------------------------------------------
# submit() — busy/reap semantics + circuit breaker
# ---------------------------------------------------------------------------


def test_submit_returns_false_for_empty_audio() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", [], 0) is False


def test_submit_returns_false_when_source_slot_busy() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)

    result = coordinator.submit("mic", AUDIO, 0)

    assert result is False
    assert coordinator._mic_future is busy  # untouched, not resubmitted

    busy.set_result("")  # cleanup so nothing dangles


def test_submit_busy_mic_does_not_block_sys() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)

    result = coordinator.submit("sys", AUDIO, 0)

    assert result is True
    assert coordinator._sys_future is not None
    _wait(coordinator._sys_future)
    busy.set_result("")


def test_submit_tracks_future_and_meta() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 42) is True
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)

    assert coordinator._mic_future in coordinator._batch_futures
    assert coordinator._batch_meta[coordinator._mic_future] == ("mic", 42)


def test_submit_circuit_breaker_stops_submission_and_warns_once() -> None:
    transcriber = FakeTranscriber(consecutive_failures=3)
    bindings, _, warnings, _, statuses = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)

    assert coordinator.submit("mic", AUDIO, 0) is False
    assert coordinator.submit("sys", AUDIO, 0) is False  # still tripped

    assert coordinator._circuit_breaker_shown is True
    assert len(warnings) == 1
    assert "Transcription unavailable" in warnings[0]
    assert statuses == [("Transcription unavailable", True)]


# ---------------------------------------------------------------------------
# reap() / _reap_source_future / has_inflight / both_done
# ---------------------------------------------------------------------------


def test_reap_removes_completed_futures_and_warns_on_exception() -> None:
    bindings, _, warnings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    failed = Future()
    failed.set_exception(RuntimeError("boom"))
    pending = Future()
    coordinator._batch_futures = {failed, pending}
    coordinator._batch_meta = {failed: ("mic", 1), pending: ("sys", 2)}

    coordinator.reap()

    assert coordinator._batch_futures == {pending}
    assert list(coordinator._batch_meta) == [pending]
    assert any("Batch transcription failed" in w for w in warnings)


def test_has_inflight_and_both_done() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator.both_done() is True
    assert coordinator.has_inflight("mic") is False

    busy = Future()
    coordinator._mic_future = busy
    assert coordinator.has_inflight("mic") is True
    assert coordinator.has_inflight("sys") is False
    assert coordinator.both_done() is False

    busy.set_result("")
    # has_inflight is "not yet done", not "not yet reaped" — a completed
    # future is no longer in-flight even before _reap_source_future runs.
    assert coordinator.has_inflight("mic") is False
    assert coordinator.both_done() is True


# ---------------------------------------------------------------------------
# has_pending / pending / drop_pending
# ---------------------------------------------------------------------------


def test_has_pending_pending_and_drop_pending() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator.has_pending() is False
    assert coordinator.pending() == []

    f1, f2 = Future(), Future()
    coordinator._batch_futures = {f1, f2}
    coordinator._batch_meta = {f1: ("mic", 0), f2: ("sys", 0)}
    coordinator._mic_future = f1
    coordinator._sys_future = f2

    assert coordinator.has_pending() is True
    snapshot = coordinator.pending()
    assert set(snapshot) == {f1, f2}

    coordinator.drop_pending(snapshot)

    assert coordinator._batch_futures == set()
    assert coordinator._batch_meta == {}
    # Matches _switch_input_device's _done/_err verbatim: only the shared set
    # + meta are cleared. Per-source future refs are NOT touched (finding #6).
    assert coordinator._mic_future is f1
    assert coordinator._sys_future is f2


# ---------------------------------------------------------------------------
# poll_drain — sys-before-mic ordering + mute gating
# ---------------------------------------------------------------------------


def test_poll_drain_submits_sys_before_mic() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)

    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))
    sys_cap = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))

    coordinator.poll_drain(mic, sys_cap, elapsed=5)

    assert order == ["sys", "mic"]


def test_poll_drain_skips_muted_sources() -> None:
    bindings, *_ = _bindings(mic_muted=lambda: True, sys_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))
    sys_cap = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))

    coordinator.poll_drain(mic, sys_cap, elapsed=5)

    assert mic.drain_to_silence_calls == []
    assert sys_cap.drain_to_silence_calls == []


def test_poll_drain_respects_rotation_guard() -> None:
    bindings, _, warnings, *_ = _bindings(rotation_guard=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))
    sys_cap = FakeRecorder(drain_to_silence_result=(AUDIO, [0.05] * 10))

    coordinator.poll_drain(mic, sys_cap, elapsed=5)

    assert mic.drain_to_silence_calls == []
    assert sys_cap.drain_to_silence_calls == []
    assert warnings  # tripwire surfaced a warning


def test_poll_drain_low_speech_ratio_is_skipped() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    # All-silence chunk energies -> speech ratio 0, below both thresholds.
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.0] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert order == []


def test_poll_drain_sys_speech_gate_marks_active_and_sets_force_drain() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(
        drain_to_silence_result=(AUDIO, [0.02] * 10), buffer_seconds=0.0
    )

    coordinator.poll_drain(None, sys_cap, elapsed=5)

    assert coordinator._last_sys_active_ts is not None
    assert coordinator._force_mic_drain_pending is True


def test_poll_drain_force_mic_drain_forces_zero_max_buffer_and_clears_flag() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._force_mic_drain_pending = True
    mic = FakeRecorder(drain_to_silence_result=None)

    coordinator.poll_drain(mic, None, elapsed=5)

    assert mic.drain_to_silence_calls == [{"max_buffer_seconds": 0.0}]
    assert coordinator._force_mic_drain_pending is False


# ---------------------------------------------------------------------------
# _mic_max_buffer_seconds / _is_sys_active
# ---------------------------------------------------------------------------


def test_mic_max_buffer_default_when_sys_silent() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert (
        coordinator._mic_max_buffer_seconds(None) == bindings.cfg.VAD_MAX_BUFFER_SECONDS
    )


def test_mic_max_buffer_shrinks_when_sys_buffer_has_audio() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(buffer_seconds=1.0)

    assert (
        coordinator._mic_max_buffer_seconds(sys_cap)
        == bindings.cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
    )


def test_mic_max_buffer_shrinks_within_grace_window_after_sys_batch() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._last_sys_active_ts = time.monotonic()

    assert (
        coordinator._mic_max_buffer_seconds(None)
        == bindings.cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
    )


def test_mic_max_buffer_returns_to_default_after_grace_expires() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._last_sys_active_ts = (
        time.monotonic() - bindings.cfg.SYS_ACTIVE_GRACE_SECONDS - 1.0
    )

    assert (
        coordinator._mic_max_buffer_seconds(None) == bindings.cfg.VAD_MAX_BUFFER_SECONDS
    )


# ---------------------------------------------------------------------------
# boundary_drain — unconditional (rotate/sys-focus) variant
# ---------------------------------------------------------------------------


def test_boundary_drain_submits_sys_before_mic() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=10)

    assert order == ["sys", "mic"]


def test_boundary_drain_swaps_window_before_submit_by_default() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 3
    coordinator._sys_batch_window_start = 4
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=99)

    assert coordinator._batch_window_start == 99
    assert coordinator._sys_batch_window_start == 99


def test_boundary_drain_swap_before_submit_false_preserves_sys_focus_quirk() -> None:
    """action_sys_focus's quirk: submits with the STALE window, only the
    caller's reset_windows() (called later, off-loop) swaps it."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 3
    coordinator._sys_batch_window_start = 4
    calls: list[tuple] = []
    coordinator.submit = lambda source, audio, elapsed: calls.append(  # type: ignore[method-assign]
        (source, elapsed)
    )
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=99, swap_before_submit=False)

    assert calls == [("sys", 4), ("mic", 3)]
    # Window untouched here — only reset_windows() (called by the caller's
    # off-loop completion handler) swaps it.
    assert coordinator._batch_window_start == 3
    assert coordinator._sys_batch_window_start == 4


def test_boundary_drain_respects_mute() -> None:
    bindings, *_ = _bindings(mic_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=10)

    assert mic.drain_buffer_calls == 0
    assert sys_cap.drain_buffer_calls == 1


def test_boundary_drain_busy_slot_drops_silently() -> None:
    """PM-7 parked/reverted: no on_warning surfaced for a busy-slot drop at
    an unconditional boundary."""
    bindings, _, warnings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)
    mic = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, None, elapsed=10)

    assert warnings == []
    busy.set_result("")


# ---------------------------------------------------------------------------
# boundary_drain — check_busy (handle_flush) variant
# ---------------------------------------------------------------------------


def test_boundary_drain_checked_queues_status_and_skips_mic_when_busy() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)
    mic = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, None, elapsed=10, check_busy=True)

    assert mic.drain_buffer_calls == 0  # buffer NOT drained — stays buffered
    assert statuses == [("Flush queued — mic still transcribing", False)]
    busy.set_result("")


def test_boundary_drain_checked_busy_sys_does_not_block_mic() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._sys_future = busy
    coordinator._batch_futures.add(busy)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=10, check_busy=True)

    assert ("Flush queued — sys still transcribing", False) in statuses
    assert order == ["mic"]  # sys was busy/skipped, mic still submitted
    busy.set_result("")


def test_boundary_drain_checked_ignores_mute() -> None:
    """_handle_flush has no mute guard at all — AS-IS."""
    bindings, *_ = _bindings(mic_muted=lambda: True, sys_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=10, check_busy=True)

    assert mic.drain_buffer_calls == 1
    assert sys_cap.drain_buffer_calls == 1


# ---------------------------------------------------------------------------
# pause_drain — two-stage, sys-before-mic, busy-source independence
# ---------------------------------------------------------------------------


def test_pause_drain_runs_soft_drain_then_force_flush_sys_before_mic() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    # Stage 1 attempted on both (soft drain), unconditionally.
    assert len(mic.drain_to_silence_calls) == 1
    assert len(sys_cap.drain_to_silence_calls) == 1
    # Stage 2: force-flush, sys before mic.
    assert order == ["sys", "mic"]


def test_pause_drain_still_submits_sys_when_mic_slot_busy() -> None:
    """Regression pin (test_pause_still_submits_sys_when_mic_slot_busy)."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert "sys" in order
    assert coordinator._sys_future is not None
    assert coordinator._mic_future is busy  # untouched — mic slot stayed busy
    busy.set_result("")


def test_pause_drain_ignores_mute() -> None:
    bindings, *_ = _bindings(mic_muted=lambda: True, sys_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert mic.drain_buffer_calls == 1
    assert sys_cap.drain_buffer_calls == 1


# ---------------------------------------------------------------------------
# on_batch_result / on_sys_batch_result — unconditional emit (mic bleed is
# cancelled upstream at the signal level by AEC, so there is no
# transcript-level suppression left to test here).
# ---------------------------------------------------------------------------


def test_on_sys_batch_result_always_emits() -> None:
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator.on_sys_batch_result("hello from the remote speaker today", 5)

    assert transcripts == [("hello from the remote speaker today", 5, True, "sys")]

    # Duplicate text is still forwarded — there is no suppression logic to
    # dedupe against a prior mic line.
    coordinator.on_batch_result("original mic-only phrase right here", 1)
    coordinator.on_sys_batch_result("original mic-only phrase right here", 6)
    assert transcripts[-1] == ("original mic-only phrase right here", 6, True, "sys")


def test_on_batch_result_emits_mic_text_matching_prior_sys_text() -> None:
    """Regression: mic text must be forwarded even when it duplicates a sys
    line transcribed just before it — AEC cancels the acoustic echo upstream,
    so there is no transcript-level check left to suppress it here."""
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator.on_sys_batch_result("the quick brown fox jumps over the lazy dog", 1)
    coordinator.on_batch_result("the quick brown fox jumps over the lazy dog", 2)

    assert transcripts == [
        ("the quick brown fox jumps over the lazy dog", 1, True, "sys"),
        ("the quick brown fox jumps over the lazy dog", 2, True, "mic"),
    ]


def test_on_batch_result_always_emits_mic_text() -> None:
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator.on_batch_result("completely unrelated original mic speech", 2)

    assert transcripts == [("completely unrelated original mic speech", 2, True, "mic")]


def test_batch_results_ignored_during_shutdown() -> None:
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator.set_ignore_results(True)

    coordinator.on_batch_result("mic text", 1)
    coordinator.on_sys_batch_result("sys text", 2)

    assert transcripts == []


# ---------------------------------------------------------------------------
# flush_final — mic-before-sys order, executor-thread affinity
# ---------------------------------------------------------------------------


def test_flush_final_batch_emits_mic_and_sys() -> None:
    """Both mic and sys are flushed and emitted directly (mic-then-sys
    order); there is no echo filter involved at this boundary anymore —
    mic bleed is cancelled upstream at the signal level by AEC."""
    transcriber = FakeTranscriber()
    bindings, transcripts, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(mic, sys_cap)

    call_order = [c["source"] for c in transcriber.calls]
    assert call_order == ["mic", "sys"]
    assert all(c["emit_callback"] is False for c in transcriber.calls)
    assert all(c["max_retries"] == 0 for c in transcriber.calls)
    sources = [t[3] for t in transcripts]
    assert sources == ["mic", "sys"]


def test_flush_final_batch_runs_on_the_executor_thread() -> None:
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(mic, None)

    assert len(transcriber.thread_names) == 1
    assert transcriber.thread_names[0] != threading.current_thread().name
    assert transcriber.thread_names[0].startswith("batch-transcribe")


def test_flush_final_batch_surfaces_error_via_on_error_not_on_warning() -> None:
    class FailingTranscriber(FakeTranscriber):
        def transcribe_batch(self, *args, **kwargs):
            raise RuntimeError("mlx exploded")

    bindings, _, warnings, errors, _ = _bindings(transcriber=FailingTranscriber())
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(mic, None, include_ui=True)

    assert warnings == []
    assert len(errors) == 1
    assert "Final batch transcription failed" in errors[0]


def test_flush_final_batch_suppresses_ui_error_when_include_ui_false() -> None:
    class FailingTranscriber(FakeTranscriber):
        def transcribe_batch(self, *args, **kwargs):
            raise RuntimeError("mlx exploded")

    bindings, _, _, errors, _ = _bindings(transcriber=FailingTranscriber())
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(mic, None, include_ui=False)

    assert errors == []


# ---------------------------------------------------------------------------
# wait_for_workers
# ---------------------------------------------------------------------------


def test_wait_for_workers_captures_completed_text() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    done = Future()
    done.set_result("captured text")
    coordinator._batch_futures = {done}
    coordinator._batch_meta = {done: ("mic", 30)}

    completed, captured = coordinator.wait_for_workers()

    assert completed is True
    assert captured == [("captured text", "mic", 30)]
    assert coordinator._batch_futures == set()
    assert coordinator._batch_meta == {}


def test_wait_for_workers_survives_timeout() -> None:
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    hung = Future()
    hung.result = MagicMock(side_effect=FuturesTimeoutError())  # type: ignore[method-assign]
    coordinator._batch_futures = {hung}

    completed, captured = coordinator.wait_for_workers()

    assert completed is False
    assert captured == []
    assert coordinator._batch_futures == set()
    assert coordinator._ignore_batch_results is True


# ---------------------------------------------------------------------------
# set_ignore_results / reset_windows / clear_force_drain
# ---------------------------------------------------------------------------


def test_set_ignore_results() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator.set_ignore_results(True)
    assert coordinator._ignore_batch_results is True
    coordinator.set_ignore_results(False)
    assert coordinator._ignore_batch_results is False


def test_reset_windows() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 1
    coordinator._sys_batch_window_start = 2

    coordinator.reset_windows(77)

    assert coordinator._batch_window_start == 77
    assert coordinator._sys_batch_window_start == 77


def test_clear_force_drain() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._force_mic_drain_pending = True

    coordinator.clear_force_drain()

    assert coordinator._force_mic_drain_pending is False


def test_reset_mic_window_touches_mic_only() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 1
    coordinator._sys_batch_window_start = 2

    coordinator.reset_mic_window(77)

    assert coordinator._batch_window_start == 77
    assert coordinator._sys_batch_window_start == 2  # untouched — mic-only


def test_swap_window_mic_returns_old_value_and_stores_new() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 5

    old = coordinator.swap_window("mic", 42)

    assert old == 5  # negative control: would be 42 if this returned the NEW value
    assert coordinator._batch_window_start == 42
    assert coordinator._sys_batch_window_start == 0  # untouched


def test_swap_window_sys_returns_old_value_and_stores_new() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._sys_batch_window_start = 9

    old = coordinator.swap_window("sys", 100)

    assert old == 9  # negative control: would be 100 if this returned the NEW value
    assert coordinator._sys_batch_window_start == 100
    assert coordinator._batch_window_start == 0  # untouched


# ---------------------------------------------------------------------------
# shutdown(wait, grace_seconds)
# ---------------------------------------------------------------------------


def test_shutdown_noop_when_no_executor() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator.shutdown(wait=True)  # must not raise
    coordinator.shutdown(wait=False)


def test_shutdown_wait_false_is_fire_and_forget() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    mock_executor = MagicMock()
    coordinator._executor = mock_executor

    coordinator.shutdown(wait=False)

    mock_executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    assert coordinator._executor is None


def test_shutdown_wait_true_blocks_until_grace_then_clears_executor() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    mock_executor = MagicMock()
    coordinator._executor = mock_executor

    coordinator.shutdown(wait=True, grace_seconds=2.0)

    mock_executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    assert coordinator._executor is None


def test_shutdown_wait_true_survives_grace_timeout() -> None:
    """A MagicMock executor.shutdown() returns immediately, so this exercises
    the happy path; the timeout branch is covered by the log.warning call
    being reachable — verified via a hung real Event instead."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    hang = threading.Event()  # never set -> shutdown() call blocks past grace

    class HangingExecutor:
        def shutdown(self, wait, cancel_futures):
            del wait, cancel_futures
            hang.wait(timeout=5)

    coordinator._executor = HangingExecutor()  # type: ignore[assignment]

    coordinator.shutdown(wait=True, grace_seconds=0.05)

    # shutdown() returned promptly despite the grace-thread still running —
    # this is what makes the grace period non-blocking for the caller.
    assert coordinator._executor is None
    hang.set()


# ---------------------------------------------------------------------------
# _reap_source_future — direct busy/free semantics
# ---------------------------------------------------------------------------


def test_reap_source_future_free_when_none() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator._reap_source_future("mic") is True


def test_reap_source_future_busy_slot_stays_tracked() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)

    assert coordinator._reap_source_future("mic") is False
    assert coordinator._mic_future is busy
    assert busy in coordinator._batch_futures

    busy.set_result("")


def test_reap_source_future_reaps_done_future() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    done = Future()
    done.set_result("text")
    coordinator._mic_future = done
    coordinator._batch_futures.add(done)
    coordinator._batch_meta[done] = ("mic", 0)

    assert coordinator._reap_source_future("mic") is True
    assert coordinator._mic_future is None
    assert done not in coordinator._batch_futures
    assert done not in coordinator._batch_meta
