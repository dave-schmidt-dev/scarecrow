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

import numpy as np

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
        self.paused = False

    def drain_to_silence(self, **kwargs):
        self.drain_to_silence_calls.append(kwargs)
        result = self.drain_to_silence_result
        # Real recorder drains are destructive. Consume the static fixture
        # result too, so pause_drain's repeated drain loop cannot spin on a
        # non-consuming fake.
        self.drain_to_silence_result = None
        return result

    def drain_buffer(self):
        self.drain_buffer_calls += 1
        return self.drain_buffer_result

    def drain_buffer_with_energies(self):
        """B1.3/A1.3: the sys AND mic force-flush call sites (pause_drain
        Stage 2, _boundary_drain_unconditional, _boundary_drain_checked)
        drain via this method now instead of drain_buffer() — B1.3 wired
        sys first, A1.3 mirrored it for mic. drain_buffer() stays in use
        only at flush_final, for BOTH sources, which both B1.3 (sys) and
        A1.3 (mic) deliberately leave ungated — see batching.py.

        If drain_buffer_with_energies_result is set explicitly, it wins.
        Otherwise falls back to (drain_buffer_result, real-speech-passing
        energies) — or None if drain_buffer_result is also None — so every
        pre-B1.3/A1.3 test that only ever set drain_buffer_result keeps
        exercising "real speech, submit unchanged" without per-test edits.
        """
        self.drain_buffer_with_energies_calls += 1
        if self.drain_buffer_with_energies_result is not None:
            return self.drain_buffer_with_energies_result
        if self.drain_buffer_result is None:
            return None
        return self.drain_buffer_result, [1.0] * 10

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False


class SequencedRecorder(FakeRecorder):
    """Recorder fake that exposes multiple silence-delimited segments."""

    def __init__(self, segments) -> None:
        super().__init__(drain_buffer_with_energies_result=None)
        self.segments = list(segments)

    def drain_to_silence(self, **kwargs):
        self.drain_to_silence_calls.append(kwargs)
        if not self.segments:
            return None
        return self.segments.pop(0)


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


class BlockingFirstTranscriber(FakeTranscriber):
    """Block the first real executor invocation until explicitly released."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.invocations: list[tuple[str, object]] = []

    def transcribe_batch(self, audio, batch_elapsed, *, source="mic", **kwargs):
        self.invocations.append((source, audio))
        if len(self.invocations) == 1:
            self.started.set()
            assert self.release.wait(timeout=2.0)
        return super().transcribe_batch(audio, batch_elapsed, source=source, **kwargs)


class RecordingHungFuture(Future):
    """Future double that records the timeout budget without sleeping."""

    def __init__(self, timeouts: list[float | None]) -> None:
        super().__init__()
        self.timeouts = timeouts

    def result(self, timeout=None):
        self.timeouts.append(timeout)
        raise TimeoutError()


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

    def tracked(source, audio, elapsed, **kwargs):
        order.append(source)
        return original(source, audio, elapsed, **kwargs)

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
    coordinator._mic_queue = [Future()]
    coordinator._sys_queue = [Future()]

    assert coordinator.has_pending() is True
    snapshot = coordinator.pending()
    assert set(snapshot) == {f1, f2}

    coordinator.drop_pending(snapshot)

    assert coordinator._batch_futures == set()
    assert coordinator._batch_meta == {}
    assert coordinator._mic_queue == []
    assert coordinator._sys_queue == []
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


def test_zero_abs_floor_does_not_rescue_silence() -> None:
    """Disabling the absolute floor must not disable the speech-ratio gate."""
    bindings, *_ = _bindings(cfg=Config(VAD_MIC_ABS_ENERGY_FLOOR=0.0))
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.0] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert order == []


def test_poll_drain_rescues_short_high_energy_mic_burst() -> None:
    """A brief, energetic utterance must survive the ratio gate.

    The 2026-09-06 owner replay measured 9.5% primary speech frames but mean
    adjusted energy 0.00286. Playback-only drains stayed below the existing
    0.002 absolute floor, so that floor is the safe second signal.
    """
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    energies = [0.03] + [0.0] * 9  # 10% speech, mean 0.003
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, energies))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert order == ["mic"]


# ---------------------------------------------------------------------------
# _soft_drain_mic — low-floor rescue streak (VAD_LOW_FLOOR_STREAK)
#
# Regression coverage for the 2026-07 live-session hallucination bug: the
# low-floor rescue fired on 100% of mic drains for an entire ~101s session
# (primary speech-ratio ~0-12%, low-floor ratio ~87-100%), and Parakeet
# hallucinated filler tokens on the admitted near-silence. The fix requires
# VAD_LOW_FLOOR_STREAK (default 2) consecutive qualifying drains before the
# rescue submits, accumulating (never discarding) audio across the streak
# since AudioRecorder.drain_to_silence() is destructive.
# ---------------------------------------------------------------------------


def test_soft_drain_mic_low_floor_single_drain_does_not_submit_immediately() -> None:
    """Core regression: a single low-floor-qualifying drain reproducing the
    live failure mode (primary~0%, low~100%) must NOT submit — it must only
    accumulate. This is the exact shape that fired on every drain in the
    live session."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    audio = np.full(10, 0.1, dtype=np.float32)
    # energy_floor = 0.003 * 0.5 = 0.0015; low_floor = 0.003 * 0.15 = 0.00045.
    # 0.001 is below energy_floor (primary=0%) but above low_floor (low=100%).
    mic = FakeRecorder(drain_to_silence_result=(audio, [0.001] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert order == []
    assert coordinator._mic_future is None
    assert coordinator._low_floor_streak == 1
    assert len(coordinator._low_floor_pending_audio) == 1
    assert np.array_equal(coordinator._low_floor_pending_audio[0], audio)


def test_soft_drain_mic_low_floor_streak_submits_concatenated_audio() -> None:
    """VAD_LOW_FLOOR_STREAK=2 (explicit override, decoupled from whatever
    the shipped default currently is) consecutive qualifying drains result
    in exactly one submit(), with audio equal to the concatenation of both
    drains and batch_elapsed equal to the window-start captured at the
    FIRST drain of the streak (not the second/last)."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(
        transcriber=transcriber, cfg=Config(VAD_LOW_FLOOR_STREAK=2)
    )
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 3  # distinct from either drain's `elapsed`
    audio1 = np.full(10, 0.1, dtype=np.float32)
    audio2 = np.full(10, 0.2, dtype=np.float32)
    mic = FakeRecorder(drain_to_silence_result=(audio1, [0.001] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)
    assert coordinator._mic_future is None  # streak 1/2 — nothing submitted yet

    mic.drain_to_silence_result = (audio2, [0.001] * 10)
    coordinator.poll_drain(mic, None, elapsed=10)

    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    call = transcriber.calls[0]
    assert np.array_equal(call["audio"], np.concatenate([audio1, audio2]))
    # The FIRST drain's window-start (3), not the second drain's `elapsed` (10).
    assert call["batch_elapsed"] == 3
    # Accumulator fully reset after the streak-confirmed submit.
    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    # The window-start still advances to the LAST drain's elapsed, bounding
    # the next drain's window correctly.
    assert coordinator._batch_window_start == 10


def test_soft_drain_mic_primary_pass_mid_streak_prepends_pending_audio() -> None:
    """A primary-threshold-passing drain occurring mid-streak submits
    IMMEDIATELY, but must PREPEND (not discard) the in-progress low-floor
    accumulation — the accumulated audio is the contiguous quiet leading
    edge of this same utterance (drain_to_silence()/drain_buffer() only
    ever return the tail left after the previous drain), so silently
    dropping it here would truncate that leading edge (bug-hunter review
    2026-07-24, Finding 1b — this replaces an earlier version of this test
    that asserted the OLD, now-fixed, discard-on-real-speech behavior).
    The submitted batch_elapsed must be the STREAK's earlier window-start,
    not the intervening one."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    low_audio = np.full(10, 0.05, dtype=np.float32)
    real_audio = np.full(10, 0.9, dtype=np.float32)
    mic = FakeRecorder(drain_to_silence_result=(low_audio, [0.001] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)  # streak 1/2, accumulates
    assert coordinator._low_floor_streak == 1
    assert coordinator._low_floor_pending_elapsed == 0  # default _batch_window_start

    mic.drain_to_silence_result = (real_audio, [0.01] * 10)  # primary gate passes
    coordinator.poll_drain(mic, None, elapsed=10)

    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(
        transcriber.calls[0]["audio"], np.concatenate([low_audio, real_audio])
    )
    # The streak's earlier window-start (0), not the intervening drain's
    # elapsed (5) or this drain's elapsed (10).
    assert transcriber.calls[0]["batch_elapsed"] == 0
    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert coordinator._batch_window_start == 10

    # A later low-floor-qualifying drain starts a FRESH streak at 1 — it
    # does not resume or inherit the already-submitted accumulation.
    mic.drain_to_silence_result = (low_audio, [0.001] * 10)
    coordinator.poll_drain(mic, None, elapsed=15)
    assert coordinator._low_floor_streak == 1
    assert len(transcriber.calls) == 1  # no new submit yet


def test_soft_drain_mic_low_floor_fail_clears_accumulator() -> None:
    """A drain that fails even the low-floor check discards any in-progress
    streak/accumulator — accumulated audio does not survive a genuine
    silence gap."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    low_audio = np.full(10, 0.05, dtype=np.float32)
    mic = FakeRecorder(drain_to_silence_result=(low_audio, [0.001] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)  # streak 1/2
    assert coordinator._low_floor_streak == 1

    mic.drain_to_silence_result = (low_audio, [0.0] * 10)  # fails even low-floor
    coordinator.poll_drain(mic, None, elapsed=10)

    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert coordinator._mic_future is None  # never submitted


def test_reset_windows_flushes_low_floor_accumulator() -> None:
    """reset_windows() (segment rotation / device-refresh boundary) must
    FLUSH (submit) a pending low-floor streak, not silently discard it —
    the streak's audio is unconfirmed-but-not-yet-disproven, same as
    anywhere else (bug-hunter review 2026-07-24, Finding 1). Only a
    genuinely busy mic slot may still cause a loss here (see
    _flush_low_floor_boundary()'s docstring) — not exercised by this test,
    which has a free slot."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1

    coordinator.reset_windows(50)

    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert coordinator._low_floor_streak == 0
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(transcriber.calls[0]["audio"], pending_audio)
    assert transcriber.calls[0]["batch_elapsed"] == 3
    assert coordinator._batch_window_start == 50
    assert coordinator._sys_batch_window_start == 50


def test_reset_mic_window_flushes_low_floor_accumulator() -> None:
    """reset_mic_window() (device-switch boundary) must FLUSH (submit) a
    pending low-floor streak, not silently discard it — same reasoning as
    reset_windows() above (bug-hunter review 2026-07-24, Finding 1)."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1

    coordinator.reset_mic_window(50)

    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert coordinator._low_floor_streak == 0
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(transcriber.calls[0]["audio"], pending_audio)
    assert transcriber.calls[0]["batch_elapsed"] == 3
    assert coordinator._batch_window_start == 50


def test_reset_windows_discards_low_floor_accumulator_if_mic_slot_busy() -> None:
    """The one deliberate exception: if the mic slot is genuinely busy
    when reset_windows() fires, the pending streak is discarded rather
    than carried across the identity boundary (see
    _flush_low_floor_boundary()'s docstring) — carrying it forward would
    reintroduce the exact "stale low-floor audio bleeds across a
    rotation/device-switch boundary" hazard this reset hook exists to
    prevent."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy_future: Future = Future()  # never completed — mic slot stays busy
    coordinator._mic_future = busy_future
    coordinator._batch_futures.add(busy_future)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1

    coordinator.reset_windows(50)

    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert coordinator._low_floor_streak == 0
    # Still busy — nothing new was submitted (the pending audio was
    # discarded, not queued behind the busy future).
    assert coordinator._mic_future is busy_future
    busy_future.set_result(None)  # let the never-collected future clean up


def test_boundary_drain_unconditional_mid_streak_merges_with_fresh_remainder() -> None:
    """boundary_drain() (check_busy=False — segment rotation)
    must not let a pending low-floor streak survive past it (bug-hunter
    review 2026-07-24, Finding 1). When the boundary's own
    mic.drain_buffer() also returns fresh audio, the two are MERGED into
    a single submission — not two separate submits, as originally
    directed — because this method drains+submits unconditionally with
    no busy check, so a prior separate submit would occupy the
    single-worker mic slot and cause this method's own fresh-remainder
    submit to be silently dropped via the pre-existing PM-7 busy-slot
    behavior every time. See _boundary_drain_unconditional's inline
    comment for the full reasoning behind this deviation."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    fresh_audio = np.full(6, 0.2, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    mic = FakeRecorder(drain_buffer_result=fresh_audio)

    coordinator.boundary_drain(mic, None, elapsed=20)

    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(
        transcriber.calls[0]["audio"], np.concatenate([pending_audio, fresh_audio])
    )
    assert transcriber.calls[0]["batch_elapsed"] == 3
    assert coordinator._batch_window_start == 20


def test_boundary_drain_unconditional_no_fresh_remainder_flushes_standalone() -> None:
    """Same boundary as above, but the recorder has nothing fresh to
    drain right now — the pending streak must still be flushed on its
    own, not left to survive the boundary."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    mic = FakeRecorder(drain_buffer_result=None)

    coordinator.boundary_drain(mic, None, elapsed=20)

    assert coordinator._low_floor_streak == 0
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(transcriber.calls[0]["audio"], pending_audio)
    assert transcriber.calls[0]["batch_elapsed"] == 3


def test_boundary_drain_checked_mid_streak_merges_with_fresh_remainder() -> None:
    """boundary_drain(check_busy=True) (``_handle_flush``) reproduces
    Finding 1's exact repro shape: a pending low-floor streak plus a
    fresh remainder drained by the flush must merge into one correctly
    (non-stale) timestamped submission — not survive to combine with a
    LATER poll's audio under a stale elapsed."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    fresh_audio = np.full(6, 0.2, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    mic = FakeRecorder(drain_buffer_result=fresh_audio)

    coordinator.boundary_drain(mic, None, elapsed=20, check_busy=True)

    assert coordinator._low_floor_streak == 0
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(
        transcriber.calls[0]["audio"], np.concatenate([pending_audio, fresh_audio])
    )
    assert transcriber.calls[0]["batch_elapsed"] == 3

    # A SUBSEQUENT low-floor-qualifying poll starts a genuinely fresh
    # streak — it must not resume or combine with the already-flushed
    # accumulation (this is the exact stale-timestamp splice Finding 1
    # described, now precluded by the flush above).
    low_audio = np.full(10, 0.05, dtype=np.float32)
    mic2 = FakeRecorder(drain_to_silence_result=(low_audio, [0.001] * 10))
    coordinator.poll_drain(mic2, None, elapsed=25)
    assert coordinator._low_floor_streak == 1
    assert coordinator._low_floor_pending_elapsed == 20  # this drain's own window-start
    assert len(transcriber.calls) == 1  # no new submit yet


def test_boundary_drain_checked_busy_mic_slot_leaves_accumulator_untouched() -> None:
    """A busy mic slot at a checked boundary (``_handle_flush``) must
    defer (show "queued" status) WITHOUT touching mic.drain_buffer() at
    all — so a pending low-floor streak is simply left untouched too,
    safely carrying forward to be picked up by the next normal drain (no
    merge, no loss, no special-case handling needed here)."""
    bindings, _transcripts, _warnings, _errors, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy_future: Future = Future()  # never completed — mic slot stays busy
    coordinator._mic_future = busy_future
    coordinator._batch_futures.add(busy_future)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    mic = FakeRecorder(drain_buffer_result=np.full(6, 0.2, dtype=np.float32))

    coordinator.boundary_drain(mic, None, elapsed=20, check_busy=True)

    assert mic.drain_buffer_calls == 0  # never touched — deferred before draining
    assert coordinator._low_floor_streak == 1
    assert len(coordinator._low_floor_pending_audio) == 1
    assert np.array_equal(coordinator._low_floor_pending_audio[0], pending_audio)
    assert any("mic still transcribing" in msg for msg, _ in statuses)
    busy_future.set_result(None)  # let the never-collected future clean up


def test_pause_drain_mid_streak_flushes_accumulator_not_glued_across_pause() -> None:
    """pause_drain()'s Stage 2 hard-flush must flush a low-floor streak
    left pending going into the call rather than let it survive the
    pause — otherwise a LATER post-resume drain would glue pre-pause and
    post-pause audio together under a stale (pre-pause) timestamp across
    an arbitrarily long gap (bug-hunter review 2026-07-24, Finding 1's
    higher-harm pause variant)."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    # Stage 1's own _soft_drain_mic call must not further disturb the
    # pre-set streak — drain_to_silence_result=None makes it a no-op, and
    # drain_buffer_result=None means Stage 2 has no fresh remainder either
    # (isolates this test to the accumulator-survival question).
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=None)

    coordinator.pause_drain(mic, None, elapsed=20)

    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert np.array_equal(transcriber.calls[0]["audio"], pending_audio)
    assert transcriber.calls[0]["batch_elapsed"] == 3


def test_flush_final_mid_streak_prepends_pending_audio_not_lost() -> None:
    """flush_final() (shutdown) must not silently drop a low-floor streak
    left mid-accumulation — merge it into whatever mic.drain_buffer()
    returns, same mechanic as every other flush site (bug-hunter review
    2026-07-24, Finding 2)."""
    transcriber = FakeTranscriber()
    bindings, transcripts, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    fresh_audio = np.full(6, 0.2, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    mic = FakeRecorder(drain_buffer_result=fresh_audio)

    coordinator.flush_final(mic, None)

    assert coordinator._low_floor_streak == 0
    assert len(transcriber.calls) == 1
    assert np.array_equal(
        transcriber.calls[0]["audio"], np.concatenate([pending_audio, fresh_audio])
    )
    assert transcriber.calls[0]["batch_elapsed"] == 3
    assert transcripts == [("mic text", 3, True, "mic")]


# ---------------------------------------------------------------------------
# merge_low_floor_pending() / discard_low_floor_pending() — the public
# primitives used by app.py's action_mute_mic() (bug-hunter review round 2
# 2026-07-24, Finding 1: mute is a drain/gap boundary of the same class as
# pause/rotation/shutdown and must not strand a pending streak either).
# ---------------------------------------------------------------------------


def test_merge_low_floor_pending_with_streak_and_fresh_audio() -> None:
    """A pending streak plus fresh audio merge into one buffer, stamped
    with the streak's earlier elapsed rather than the caller's fallback."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    fresh_audio = np.full(6, 0.2, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1

    result = coordinator.merge_low_floor_pending(fresh_audio)

    assert result is not None
    merged_audio, elapsed = result
    assert np.array_equal(merged_audio, np.concatenate([pending_audio, fresh_audio]))
    assert elapsed == 3
    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []


def test_merge_low_floor_pending_with_streak_and_no_fresh_audio() -> None:
    """A pending streak with no accompanying fresh audio (e.g. drain_buffer
    returned None) still returns the pending audio alone, not lost."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1

    result = coordinator.merge_low_floor_pending(None)

    assert result is not None
    merged_audio, elapsed = result
    assert np.array_equal(merged_audio, pending_audio)
    assert elapsed == 3


def test_merge_low_floor_pending_no_streak_passes_through_fresh_audio() -> None:
    """No streak pending: fresh audio passes through unchanged, stamped
    with the current (not-yet-swapped) mic window-start — the caller is
    expected to call swap_window() itself only once it knows a submit is
    actually happening, so the window only advances alongside a real
    submit."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 42
    fresh_audio = np.full(6, 0.2, dtype=np.float32)

    result = coordinator.merge_low_floor_pending(fresh_audio)

    assert result is not None
    merged_audio, elapsed = result
    assert np.array_equal(merged_audio, fresh_audio)
    assert elapsed == 42


def test_merge_low_floor_pending_no_streak_no_audio_returns_none() -> None:
    """Nothing pending and nothing fresh: nothing to submit."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    assert coordinator.merge_low_floor_pending(None) is None


def test_discard_low_floor_pending_clears_without_submitting() -> None:
    """discard_low_floor_pending() drops the streak silently — no submit,
    mirroring action_mute_mic()'s pre-existing busy-executor discard
    policy for its own fresh audio."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    coordinator._low_floor_pending_audio = [np.full(4, 0.1, dtype=np.float32)]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1

    coordinator.discard_low_floor_pending()

    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._low_floor_pending_elapsed is None
    assert len(transcriber.calls) == 0


def test_poll_drain_mic_always_uses_default_max_buffer() -> None:
    """`_soft_drain_mic` always hard-drains at `VAD_MAX_BUFFER_SECONDS`,
    whether or not sys audio is currently active — the sys-active
    buffer-cap shrink is retired."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(drain_to_silence_result=None, buffer_seconds=5.0)
    mic = FakeRecorder(drain_to_silence_result=None)

    coordinator.poll_drain(mic, sys_cap, elapsed=5)

    assert mic.drain_to_silence_calls == [
        {"max_buffer_seconds": bindings.cfg.VAD_MAX_BUFFER_SECONDS}
    ]


def test_poll_drain_sys_speech_gate_does_not_force_zero_max_buffer_on_mic() -> None:
    """A speech-gated sys batch must not cause the next mic drain to
    hard-flush — the force-mic-drain phase-lock is retired; mic always uses
    its own VAD_MAX_BUFFER_SECONDS cadence regardless of sys activity."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(
        drain_to_silence_result=(AUDIO, [0.02] * 10), buffer_seconds=0.0
    )
    mic = FakeRecorder(drain_to_silence_result=None)

    coordinator.poll_drain(mic, sys_cap, elapsed=5)

    assert mic.drain_to_silence_calls == [
        {"max_buffer_seconds": bindings.cfg.VAD_MAX_BUFFER_SECONDS}
    ]


# ---------------------------------------------------------------------------
# boundary_drain — unconditional rotation variant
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


def test_boundary_drain_respects_mute() -> None:
    bindings, *_ = _bindings(mic_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.boundary_drain(mic, sys_cap, elapsed=10)

    assert mic.drain_buffer_calls == 0
    assert sys_cap.drain_buffer_with_energies_calls == 1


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

    # A1.3: mic drains via drain_buffer_with_energies() now too (so the
    # abs-floor gate has chunk energies to gate on), same as sys since B1.3.
    assert mic.drain_buffer_with_energies_calls == 1
    assert sys_cap.drain_buffer_with_energies_calls == 1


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


def test_pause_drain_queues_all_busy_mic_segments_and_keeps_sys_independent() -> None:
    """Pause queues each accepted mic segment behind existing mic work.

    The two silence-delimited mic segments must remain separate submissions;
    the system lane is still admitted while the mic lane is logically busy.
    """
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)
    order = _track_submit_order(coordinator)
    mic_audio_1 = np.full(5, 0.1, dtype=np.float32)
    mic_audio_2 = np.full(7, 0.2, dtype=np.float32)
    sys_audio = np.full(3, 0.3, dtype=np.float32)
    mic = SequencedRecorder(
        [
            (mic_audio_1, [0.05] * len(mic_audio_1)),
            (mic_audio_2, [0.05] * len(mic_audio_2)),
        ]
    )
    sys_cap = SequencedRecorder([(sys_audio, [0.05] * len(sys_audio))])

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert order == ["sys", "mic", "mic"]
    assert coordinator._mic_future is busy
    assert len(coordinator._mic_queue) == 2
    assert (
        sum(source == "mic" for source, _elapsed in coordinator._batch_meta.values())
        == 2
    )

    # The original in-flight job is the source-level queue predecessor.
    queued_mic = tuple(coordinator._mic_queue)
    busy.set_result("")
    _wait(*queued_mic)
    assert coordinator._reap_source_future("mic") is True
    coordinator.reap()
    assert coordinator.has_pending() is False

    transcriber = bindings.transcriber
    assert transcriber is not None
    assert [call["source"] for call in transcriber.calls] == [
        "sys",
        "mic",
        "mic",
    ]
    assert np.array_equal(transcriber.calls[1]["audio"], mic_audio_1)
    assert np.array_equal(transcriber.calls[2]["audio"], mic_audio_2)


def test_pause_drain_preserves_observed_below_floor_tail_while_mic_busy() -> None:
    """The attended 0.001145-mean tail reaches the busy-source queue.

    Its ratio clears the ordinary speech-frame gate but its long-window mean
    falls below the 0.002 absolute floor. At a busy Pause boundary there is no
    later drain that could recover it, so dropping it recreates the observed
    loss even when queueing itself is correct.
    """
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._mic_future = busy
    coordinator._batch_futures.add(busy)
    audio = np.full(10, 0.1, dtype=np.float32)
    energies = [0.002] * 2 + [0.00093125] * 8
    assert abs(sum(energies) / len(energies) - 0.001145) < 1e-12
    mic = FakeRecorder(drain_to_silence_result=(audio, energies))

    coordinator.pause_drain(mic, None, elapsed=40)

    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert coordinator._mic_future is busy
    assert len(coordinator._mic_queue) == 1
    queued = coordinator._mic_queue[0]
    busy.set_result("")
    _wait(queued)
    assert coordinator._reap_source_future("mic") is True
    transcriber = bindings.transcriber
    assert transcriber is not None
    assert len(transcriber.calls) == 1
    assert np.array_equal(transcriber.calls[0]["audio"], audio)

    # The exception is scoped to the observed busy-source condition. The
    # identical profile remains suppressed on an ordinary non-busy Pause.
    idle_bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    idle_coordinator = BatchCoordinator(idle_bindings)
    idle_mic = FakeRecorder(drain_to_silence_result=(audio, energies))
    idle_coordinator.pause_drain(idle_mic, None, elapsed=40)
    assert idle_coordinator._mic_future is None
    assert idle_coordinator._mic_abs_floor_suppressed_count == 1


def test_pause_drain_queues_all_busy_sys_segments_and_keeps_mic_independent() -> None:
    """The queueing guarantee is symmetric for a busy system lane."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    busy = Future()
    coordinator._sys_future = busy
    coordinator._batch_futures.add(busy)
    order = _track_submit_order(coordinator)
    sys_audio_1 = np.full(5, 0.1, dtype=np.float32)
    sys_audio_2 = np.full(7, 0.2, dtype=np.float32)
    mic_audio = np.full(3, 0.3, dtype=np.float32)
    sys_cap = SequencedRecorder(
        [
            (sys_audio_1, [0.05] * len(sys_audio_1)),
            (sys_audio_2, [0.05] * len(sys_audio_2)),
        ]
    )
    mic = SequencedRecorder([(mic_audio, [0.05] * len(mic_audio))])

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert order == ["sys", "sys", "mic"]
    assert coordinator._sys_future is busy
    assert len(coordinator._sys_queue) == 2
    queued_sys = tuple(coordinator._sys_queue)
    mic_future = coordinator._mic_future
    assert mic_future is not None

    busy.set_result("")
    _wait(*queued_sys, mic_future)
    assert coordinator._reap_source_future("sys") is True
    coordinator.reap()
    assert coordinator.has_pending() is False

    transcriber = bindings.transcriber
    assert transcriber is not None
    assert [call["source"] for call in transcriber.calls] == ["sys", "sys", "mic"]
    assert np.array_equal(transcriber.calls[0]["audio"], sys_audio_1)
    assert np.array_equal(transcriber.calls[1]["audio"], sys_audio_2)
    assert np.array_equal(transcriber.calls[2]["audio"], mic_audio)


def test_pause_drain_real_executor_queues_until_first_mic_job_releases() -> None:
    """A blocked first job cannot let pause segments run or be duplicated."""
    transcriber = BlockingFirstTranscriber()
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    first_audio = np.full(2, 0.01, dtype=np.float32)
    mic_audio_1 = np.full(3, 0.02, dtype=np.float32)
    mic_audio_2 = np.full(4, 0.03, dtype=np.float32)
    first = coordinator.submit("mic", first_audio, 1)
    assert first is True
    assert coordinator._mic_future is not None
    first_future = coordinator._mic_future
    assert transcriber.started.wait(timeout=2.0)

    mic = SequencedRecorder(
        [
            (mic_audio_1, [0.05] * len(mic_audio_1)),
            (mic_audio_2, [0.05] * len(mic_audio_2)),
        ]
    )
    coordinator.pause_drain(mic, None, elapsed=20)

    queued = tuple(coordinator._mic_queue)
    assert len(queued) == 2
    assert all(not future.done() for future in queued)
    assert transcriber.invocations == [("mic", first_audio)]

    transcriber.release.set()
    _wait(first_future, *queued)
    assert coordinator._reap_source_future("mic") is True
    coordinator.reap()
    assert coordinator.has_pending() is False
    assert [source for source, _audio in transcriber.invocations] == [
        "mic",
        "mic",
        "mic",
    ]
    assert np.array_equal(transcriber.calls[0]["audio"], first_audio)
    assert np.array_equal(transcriber.calls[1]["audio"], mic_audio_1)
    assert np.array_equal(transcriber.calls[2]["audio"], mic_audio_2)


def test_pause_drain_ignores_mute() -> None:
    bindings, *_ = _bindings(mic_muted=lambda: True, sys_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=AUDIO)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    # A1.3: mic Stage 2 drains via drain_buffer_with_energies() now too.
    assert mic.drain_buffer_with_energies_calls == 1
    assert sys_cap.drain_buffer_with_energies_calls == 1


# ---------------------------------------------------------------------------
# B1.3 — _sys_gate_helper: near-silence gate for the sys force-flush sites
# (pause_drain Stage 2, _boundary_drain_unconditional,
# _boundary_drain_checked). Sys has no low-floor tier / pending-merge (that
# machinery is mic-only, see _soft_drain_mic) — a plain accept/suppress
# check reusing _drain_sys_gate_and_submit's exact speech-ratio gate.
# flush_final's sys flush is deliberately NOT routed through this helper —
# see the comment at that call site in batching.py and the regression test
# at the end of this section.
# ---------------------------------------------------------------------------


def _silence_energies() -> list[float]:
    return [0.0] * 10  # speech_ratio 0.0 — below SYS_VAD_MIN_SPEECH_RATIO


def _speech_energies() -> list[float]:
    return [1.0] * 10  # speech_ratio 1.0 — comfortably passes the gate


def test_sys_gate_helper_suppresses_near_silence_and_surfaces_aggregate() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)

    result = coordinator._sys_gate_helper(AUDIO, _silence_energies())

    assert result is None
    assert coordinator._sys_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence sys buffer(s)", False)]


def test_sys_gate_helper_counter_accumulates_across_calls() -> None:
    """AGGREGATE, not per-drop (B1-confirmed design) — a repeat suppression
    bumps the same running counter rather than resetting or staying silent
    on the 2nd+ occurrence."""
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator._sys_gate_helper(AUDIO, _silence_energies())
    coordinator._sys_gate_helper(AUDIO, _silence_energies())

    assert coordinator._sys_suppressed_count == 2
    assert [s[0] for s in statuses] == [
        "Suppressed 1 near-silence sys buffer(s)",
        "Suppressed 2 near-silence sys buffer(s)",
    ]


def test_sys_gate_helper_passes_through_real_speech_unchanged() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)

    result = coordinator._sys_gate_helper(AUDIO, _speech_energies())

    assert result is AUDIO
    assert coordinator._sys_suppressed_count == 0
    assert statuses == []


def test_sys_gate_helper_empty_audio_returns_none() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    result = coordinator._sys_gate_helper([], _speech_energies())

    assert result is None
    assert coordinator._sys_suppressed_count == 0


def test_sys_gate_helper_empty_chunk_energies_passes_through() -> None:
    """Defensive-only case (a real capture always populates one energy per
    chunk — see drain_buffer_with_energies) — mirrors the `if
    chunk_energies:` no-op convention _drain_sys_gate_and_submit/
    _soft_drain_mic already use elsewhere in this file: no gate data means
    no gating, not a crash and not a suppression."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    result = coordinator._sys_gate_helper(AUDIO, [])

    assert result is AUDIO
    assert coordinator._sys_suppressed_count == 0


# ---------------------------------------------------------------------------
# B1.3 — site wiring. Each of the 3 gated sites: a near-silence sys buffer
# suppresses (no submit, window-start unchanged, counter increments, exactly
# one on_status) and a real-speech sys buffer still submits exactly as
# before this change.
# ---------------------------------------------------------------------------


def test_pause_drain_sys_suppresses_near_silence_buffer() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._sys_batch_window_start = 4
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=None)
    sys_cap = FakeRecorder(
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=(AUDIO, _silence_energies()),
    )

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert "sys" not in order
    assert coordinator._sys_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence sys buffer(s)", False)]
    # Suppressed — window-start must NOT advance (mirrors
    # _drain_sys_gate_and_submit's return-before-swap).
    assert coordinator._sys_batch_window_start == 4


def test_pause_drain_sys_still_submits_real_speech() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=None)
    sys_cap = FakeRecorder(
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=(AUDIO, _speech_energies()),
    )

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert order == ["sys"]
    assert coordinator._sys_suppressed_count == 0
    assert coordinator._sys_batch_window_start == 20


def test_boundary_drain_unconditional_sys_suppresses_near_silence_buffer() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._sys_batch_window_start = 4
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_result=None)
    sys_cap = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, _silence_energies())
    )

    coordinator.boundary_drain(mic, sys_cap, elapsed=10)

    assert "sys" not in order
    assert coordinator._sys_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence sys buffer(s)", False)]
    assert coordinator._sys_batch_window_start == 4


def test_boundary_drain_unconditional_sys_still_submits_real_speech() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_result=None)
    sys_cap = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, _speech_energies())
    )

    coordinator.boundary_drain(mic, sys_cap, elapsed=10)

    assert order == ["sys"]
    assert coordinator._sys_suppressed_count == 0
    assert coordinator._sys_batch_window_start == 10


def test_boundary_drain_checked_sys_suppresses_near_silence_buffer() -> None:
    bindings, _, _, _, statuses = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._sys_batch_window_start = 4
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_result=None)
    sys_cap = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, _silence_energies())
    )

    coordinator.boundary_drain(mic, sys_cap, elapsed=10, check_busy=True)

    assert "sys" not in order
    assert coordinator._sys_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence sys buffer(s)", False)]
    assert coordinator._sys_batch_window_start == 4


def test_boundary_drain_checked_sys_still_submits_real_speech() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_result=None)
    sys_cap = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, _speech_energies())
    )

    coordinator.boundary_drain(mic, sys_cap, elapsed=10, check_busy=True)

    assert order == ["sys"]
    assert coordinator._sys_suppressed_count == 0
    assert coordinator._sys_batch_window_start == 10


def test_flush_final_sys_flush_not_gated_by_b13() -> None:
    """B1.3 deliberately leaves flush_final's sys flush ungated — see the
    comment on that call site in batching.py: on_status is inert by the
    time this runs (flush_final's real caller runs after ScarecrowApp has
    already exit()ed/unmounted), so gating there would create a silent,
    unsurfaced drop instead of fixing one. Pins the still-raw drain_buffer()
    call so a future edit can't silently route this site through
    _sys_gate_helper without deliberately revisiting that decision."""
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    sys_cap = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(None, sys_cap)

    assert sys_cap.drain_buffer_calls == 1
    assert sys_cap.drain_buffer_with_energies_calls == 0
    assert coordinator._sys_suppressed_count == 0
    assert [t[3] for t in transcripts] == ["sys"]


# ---------------------------------------------------------------------------
# A1.3 — _mic_abs_floor_gate_helper: mic-side mirror of B1.3's
# _sys_gate_helper (above). A THIRD, ADDITIONAL check layered on top of the
# existing two-tier low-floor rescue/streak system (_soft_drain_mic /
# _low_floor_pending_audio et al., tested extensively earlier in this file)
# — not a replacement for it. Compares MEAN aggregate chunk energy (not
# peak) against Config.VAD_MIC_ABS_ENERGY_FLOOR, per A0.5a's
# energy-separability diagnostic. Wired into poll_drain (_soft_drain_mic's
# primary-gate-passed branch), pause_drain Stage 2, and both
# boundary_drain variants. flush_final's mic flush is deliberately NOT
# routed through this helper, for the same reasons B1.3 exempted
# flush_final's sys flush (verified fresh for mic, not assumed) — see the
# comment at that call site in batching.py and the regression test at the
# end of this section.
# ---------------------------------------------------------------------------


def _mic_bleed_energies() -> list[float]:
    return [0.0015] * 10  # MEAN 0.0015 — below a 0.002 test floor


def _mic_speech_energies() -> list[float]:
    return [0.02] * 10  # MEAN 0.02 — comfortably above a 0.002 test floor


def _cfg_with_mic_abs_floor(floor: float) -> Config:
    return Config(VAD_MIC_ABS_ENERGY_FLOOR=floor)


def test_mic_abs_floor_gate_helper_suppresses_near_silence_and_surfaces_aggregate() -> (
    None
):
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)

    result = coordinator._mic_abs_floor_gate_helper(AUDIO, _mic_bleed_energies())

    assert result is None
    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence mic buffer(s)", False)]


def test_mic_abs_floor_gate_helper_counter_accumulates_across_calls() -> None:
    """AGGREGATE, not per-drop (B1-confirmed design, mirrors sys) — a
    repeat suppression bumps the same running counter rather than
    resetting or staying silent on the 2nd+ occurrence."""
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)

    coordinator._mic_abs_floor_gate_helper(AUDIO, _mic_bleed_energies())
    coordinator._mic_abs_floor_gate_helper(AUDIO, _mic_bleed_energies())

    assert coordinator._mic_abs_floor_suppressed_count == 2
    assert [s[0] for s in statuses] == [
        "Suppressed 1 near-silence mic buffer(s)",
        "Suppressed 2 near-silence mic buffer(s)",
    ]


def test_mic_abs_floor_gate_helper_passes_through_real_speech_unchanged() -> None:
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)

    result = coordinator._mic_abs_floor_gate_helper(AUDIO, _mic_speech_energies())

    assert result is AUDIO
    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert statuses == []


def test_mic_abs_floor_gate_helper_empty_audio_returns_none() -> None:
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)

    result = coordinator._mic_abs_floor_gate_helper([], _mic_speech_energies())

    assert result is None
    assert coordinator._mic_abs_floor_suppressed_count == 0


def test_mic_abs_floor_gate_helper_empty_chunk_energies_passes_through() -> None:
    """Defensive-only case (a real capture always populates one energy per
    chunk) — mirrors the `if chunk_energies:` no-op convention used
    elsewhere in this file: no gate data means no gating."""
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)

    result = coordinator._mic_abs_floor_gate_helper(AUDIO, [])

    assert result is AUDIO
    assert coordinator._mic_abs_floor_suppressed_count == 0


def test_mic_abs_floor_gate_helper_default_floor_is_true_noop() -> None:
    """At floor=0.0 (explicit override — no longer the shipped default
    since A2.6 activation) even an all-zero-energy buffer must pass
    through unfiltered — MEAN of non-negative RMS values is always
    >= 0, so `mean < 0.0` can never be true (A1.2's own inertness
    argument, see VAD_MIC_ABS_ENERGY_FLOOR's docstring in config.py)."""
    bindings, _, _, _, statuses = _bindings(cfg=Config(VAD_MIC_ABS_ENERGY_FLOOR=0.0))
    coordinator = BatchCoordinator(bindings)

    result = coordinator._mic_abs_floor_gate_helper(AUDIO, [0.0] * 10)

    assert result is AUDIO
    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert statuses == []


# ---------------------------------------------------------------------------
# A1.3 — site wiring. Each of the 4 gated sites (poll/_soft_drain_mic's
# primary-gate-passed branch, pause Stage 2, both boundary variants): a
# near-silence mic buffer suppresses (no submit, window-start advances because
# the drained audio cannot belong to a later batch),
# counter increments, exactly one on_status) and a real-speech mic buffer
# still submits exactly as before this change. flush_final is covered
# separately below (deliberately NOT gated).
# ---------------------------------------------------------------------------


def test_poll_drain_mic_abs_floor_gate_suppresses_primary_pass_buffer() -> None:
    """The abs-floor gate applies at _soft_drain_mic's PRIMARY-gate-passed
    branch — proving the two tiers are independent: a buffer whose chunk
    energies clear the existing ratio-based low-floor tier outright (never
    even entering that nested branch) can still be suppressed by the
    abs-floor gate on MEAN aggregate energy."""
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.003))
    coordinator = BatchCoordinator(bindings)
    audio = np.full(10, 0.1, dtype=np.float32)
    # energy_floor for the ratio gate = VAD_SILENCE_THRESHOLD*0.5 = 0.0015;
    # every chunk here (0.002) clears it, so speech_ratio = 1.0 passes the
    # PRIMARY ratio gate outright. MEAN energy (0.002) is still below this
    # test's 0.003 abs floor, though — a different, independent statistic.
    mic = FakeRecorder(drain_to_silence_result=(audio, [0.002] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert coordinator._mic_future is None
    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence mic buffer(s)", False)]
    # Suppressed at the abs-floor stage, not the low-floor streak stage —
    # the low-floor accumulator was never entered/touched.
    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []


def test_poll_drain_mic_abs_floor_gate_still_submits_real_speech() -> None:
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.003))
    coordinator = BatchCoordinator(bindings)
    audio = np.full(10, 0.1, dtype=np.float32)
    mic = FakeRecorder(drain_to_silence_result=(audio, [0.01] * 10))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert coordinator._mic_future is not None
    assert coordinator._mic_abs_floor_suppressed_count == 0


def test_soft_drain_discarded_windows_advance_next_mic_timestamp() -> None:
    """Both destructive suppression exits consume audio permanently, so a
    later real utterance starts at the newest discarded boundary rather than
    the stale initial window start."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(
        transcriber=transcriber, cfg=_cfg_with_mic_abs_floor(0.003)
    )
    coordinator = BatchCoordinator(bindings)
    audio = np.full(10, 0.1, dtype=np.float32)

    # Primary and low-floor gates reject this drain outright.
    coordinator.poll_drain(
        FakeRecorder(drain_to_silence_result=(audio, [0.0] * 10)),
        None,
        elapsed=3,
    )
    assert coordinator._batch_window_start == 3

    # This drain clears the ratio gate but is rejected by the abs floor.
    coordinator.poll_drain(
        FakeRecorder(drain_to_silence_result=(audio, [0.002] * 10)),
        None,
        elapsed=7,
    )
    assert coordinator._batch_window_start == 7

    coordinator.poll_drain(
        FakeRecorder(drain_to_silence_result=(audio, [0.01] * 10)),
        None,
        elapsed=12,
    )
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert transcriber.calls[0]["batch_elapsed"] == 7


def test_pause_drain_mic_suppresses_near_silence_buffer() -> None:
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 4
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=(AUDIO, _mic_bleed_energies()),
    )
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=None)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert "mic" not in order
    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence mic buffer(s)", False)]
    assert coordinator._batch_window_start == 20


def test_pause_drain_mic_still_submits_real_speech() -> None:
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=(AUDIO, _mic_speech_energies()),
    )
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=None)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert order == ["mic"]
    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert coordinator._batch_window_start == 20


def test_boundary_drain_unconditional_mic_suppresses_near_silence_buffer() -> None:
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 4
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, _mic_bleed_energies()))

    coordinator.boundary_drain(mic, None, elapsed=10)

    assert "mic" not in order
    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence mic buffer(s)", False)]
    assert coordinator._batch_window_start == 10


def test_boundary_drain_unconditional_mic_still_submits_real_speech() -> None:
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, _mic_speech_energies())
    )

    coordinator.boundary_drain(mic, None, elapsed=10)

    assert order == ["mic"]
    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert coordinator._batch_window_start == 10


def test_boundary_drain_checked_mic_suppresses_near_silence_buffer() -> None:
    bindings, _, _, _, statuses = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    coordinator._batch_window_start = 4
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, _mic_bleed_energies()))

    coordinator.boundary_drain(mic, None, elapsed=10, check_busy=True)

    assert "mic" not in order
    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence mic buffer(s)", False)]
    assert coordinator._batch_window_start == 10


def test_boundary_drain_checked_mic_still_submits_real_speech() -> None:
    bindings, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(0.002))
    coordinator = BatchCoordinator(bindings)
    order = _track_submit_order(coordinator)
    mic = FakeRecorder(
        drain_buffer_with_energies_result=(AUDIO, _mic_speech_energies())
    )

    coordinator.boundary_drain(mic, None, elapsed=10, check_busy=True)

    assert order == ["mic"]
    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert coordinator._batch_window_start == 10


def test_mic_abs_floor_gate_suppression_preserves_pending_low_floor_streak() -> None:
    """A near-silence FRESH increment suppressed by the abs-floor gate
    must not touch — let alone discard — an already-accumulating
    low-floor streak: the streak's own audio still submits on schedule,
    standalone, exactly as it would if the fresh drain had returned
    nothing at all (mirrors
    test_boundary_drain_unconditional_no_fresh_remainder_flushes_standalone).
    This is the invariant _mic_abs_floor_gate_helper's docstring calls
    out: ONLY the fresh increment is gated, the low-floor pending tier is
    untouched."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(
        transcriber=transcriber, cfg=_cfg_with_mic_abs_floor(0.002)
    )
    coordinator = BatchCoordinator(bindings)
    pending_audio = np.full(4, 0.1, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    fresh_audio = np.full(6, 0.2, dtype=np.float32)
    mic = FakeRecorder(
        drain_buffer_with_energies_result=(fresh_audio, _mic_bleed_energies())
    )

    coordinator.boundary_drain(mic, None, elapsed=20)

    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    # Only the pending streak's audio submitted — the suppressed fresh
    # increment was NOT appended to it.
    assert np.array_equal(transcriber.calls[0]["audio"], pending_audio)
    assert transcriber.calls[0]["batch_elapsed"] == 3


def test_flush_final_mic_flush_not_gated_by_a13() -> None:
    """A1.3 deliberately leaves flush_final's mic flush ungated — mirrors
    B1.3's identical sys exemption, for the same reasons re-verified for
    mic (see the comment on that call site in batching.py): on_status is
    inert by the time this runs (flush_final's real caller runs after
    ScarecrowApp has already exit()ed/unmounted) and a false-suppress here
    is permanent (no next poll tick). Uses an extreme floor (999.0, which
    would suppress literally any real buffer if the gate were wired here)
    to prove the site is truly ungated, not merely passing by chance —
    and pins the still-raw drain_buffer() call so a future edit can't
    silently route this site through _mic_abs_floor_gate_helper without
    deliberately revisiting that decision."""
    bindings, transcripts, *_ = _bindings(cfg=_cfg_with_mic_abs_floor(999.0))
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_buffer_result=AUDIO)

    coordinator.flush_final(mic, None)

    assert mic.drain_buffer_calls == 1
    assert mic.drain_buffer_with_energies_calls == 0
    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert [t[3] for t in transcripts] == ["mic"]


# ---------------------------------------------------------------------------
# A1.3 — narrow no-op-at-default proof. Full A1.6 hermetic coverage is a
# separate task; this pins A1.3's own wiring point specifically: the
# abs-floor gate must not change submission shape at any of the 4 sites it
# touches when VAD_MIC_ABS_ENERGY_FLOOR is at its shipped default (0.0),
# and A0.6's boundary-replay driver separately confirms this holds against
# the pinned A0.3 corpus fixture end-to-end.
# ---------------------------------------------------------------------------


def test_mic_abs_floor_gate_is_noop_at_default_across_all_wired_sites() -> None:
    """Real bleed-magnitude chunk energies still submit unchanged at
    floor=0.0 (explicit override — no longer the shipped default since
    A2.6 activation) at every site the gate is wired into."""
    bleed_energies = _mic_bleed_energies()
    audio = np.full(10, 0.1, dtype=np.float32)
    disabled_cfg = Config(VAD_MIC_ABS_ENERGY_FLOOR=0.0)

    # poll_drain / _soft_drain_mic — needs a ratio-passing magnitude to
    # reach the primary-gate-passed branch where the abs-floor gate lives
    # (the two tiers are independent gates, exercised separately above).
    bindings, *_ = _bindings(cfg=disabled_cfg)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(audio, [0.01] * 10))
    coordinator.poll_drain(mic, None, elapsed=5)
    assert coordinator._mic_future is not None
    assert coordinator._mic_abs_floor_suppressed_count == 0

    # pause_drain Stage 2
    bindings2, *_ = _bindings(cfg=disabled_cfg)
    coordinator2 = BatchCoordinator(bindings2)
    mic2 = FakeRecorder(
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=(audio, bleed_energies),
    )
    coordinator2.pause_drain(mic2, None, elapsed=20)
    assert coordinator2._mic_future is not None
    assert coordinator2._mic_abs_floor_suppressed_count == 0

    # _boundary_drain_unconditional
    bindings3, *_ = _bindings(cfg=disabled_cfg)
    coordinator3 = BatchCoordinator(bindings3)
    mic3 = FakeRecorder(drain_buffer_with_energies_result=(audio, bleed_energies))
    coordinator3.boundary_drain(mic3, None, elapsed=10)
    assert coordinator3._mic_future is not None
    assert coordinator3._mic_abs_floor_suppressed_count == 0

    # _boundary_drain_checked
    bindings4, *_ = _bindings(cfg=disabled_cfg)
    coordinator4 = BatchCoordinator(bindings4)
    mic4 = FakeRecorder(drain_buffer_with_energies_result=(audio, bleed_energies))
    coordinator4.boundary_drain(mic4, None, elapsed=10, check_busy=True)
    assert coordinator4._mic_future is not None
    assert coordinator4._mic_abs_floor_suppressed_count == 0


# ---------------------------------------------------------------------------
# A1.6 — hermetic no-op regression guard, `_soft_drain_mic` itself (CV-8).
#
# A1.3's own tests above (test_mic_abs_floor_gate_is_noop_at_default_across_
# all_wired_sites et al.) already pin the no-op at each of the 4 wired call
# sites, but with a single uniform bleed-energy profile. This section adds
# the piece that task is explicit is NOT its scope ("Full A1.6 hermetic
# coverage is a separate task"): a *varied* synthetic chunk_energies sweep
# run through `_soft_drain_mic` (via `poll_drain`, the entry point named in
# the plan text) at the Config's real shipped defaults (no override), with
# the expected submit/skip decision derived independently of the gate under
# test — from the ratio-only primary-gate logic `_soft_drain_mic`'s
# primary-gate-passed branch used BEFORE A1.3 (commit aa86566's diff shows
# that branch called `self.submit(...)` directly on the drained `audio`,
# with no gate call at all) — rather than merely asserting "no suppression
# happened," which would also pass if the gate helper were deleted outright
# and prove nothing about it actually running.
# ---------------------------------------------------------------------------


def _primary_gate_would_submit(chunk_energies: list[float], cfg: Config) -> bool:
    """Independent re-derivation of `_soft_drain_mic`'s PRE-A1.3
    primary-gate decision (ratio-only: `speech_ratio >= VAD_MIN_SPEECH_
    RATIO`, using `VAD_SILENCE_THRESHOLD * 0.5` as the per-chunk speech
    floor) — see the primary-gate block in `_soft_drain_mic` and A1.3's own
    diff (commit aa86566) which shows this is exactly what the
    primary-gate-passed branch submitted unconditionally before the
    abs-floor gate was inserted. Used as the expected-decision oracle
    below, deliberately NOT calling `_mic_abs_floor_gate_helper` or
    `_soft_drain_mic` itself, so the comparison is meaningful rather than
    circular."""
    energy_floor = cfg.VAD_SILENCE_THRESHOLD * 0.5
    speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
    speech_ratio = speech_chunks / len(chunk_energies)
    return speech_ratio >= cfg.VAD_MIN_SPEECH_RATIO


# Each profile is deliberately chosen to CLEAR the primary ratio gate
# outright (so control reaches the abs-floor-gated line in `_soft_drain_
# mic` rather than diverting into the separate low-floor-rescue streak
# tier, which never calls `_mic_abs_floor_gate_helper` on its own
# per-drain audio — see that tier's `return` at the end of its branch).
# Mix of near-zero, moderate, and high energies per profile, per A1.6's
# "covering a range of values" requirement. mean_energy for every profile
# is verified > 0.0 below (a structural fact, not a coincidence: reaching
# this branch requires enough non-zero chunks to clear the 0.15 ratio,
# which floors the mean above zero too) — proving the abs-floor gate's own
# `mean_energy < 0.0` comparison is exercised on a real, non-degenerate
# value each time, not vacuously on an all-zero buffer.
#
# "minimal_pass" exists specifically so the disabled-default regression
# guard below stays sensitive down near zero, not just above the other
# profiles' means: A1.4/A1.5 (scripts/fixtures/aec-corpus/A1.4-lever-ab-
# comparison.md, A1.5-overfit-guard-report.md) validated
# VAD_MIC_ABS_ENERGY_FLOOR=0.002 as the production CANDIDATE value
# (carried forward to A1.6/A1.7/A2.6, not yet shipped as the default) — the
# single most likely accidental-default regression is that candidate
# leaking into the default. A profile with mean > 0.002 (e.g. the other
# three below) would NOT catch that: 0.002 wouldn't be `< mean`, so no
# suppression would fire either way and the test would pass regardless.
# "minimal_pass" mean (0.0004) sits below the candidate, so shipping it as
# the default flips this profile's decision and the guard test fails.
_A16_ENERGY_PROFILES: dict[str, list[float]] = {
    # 8 exact-zero chunks + 2 chunks just above the primary speech floor
    # (0.0015) — ratio = 2/10 = 0.2, just clears the 0.15 threshold. Mean
    # 0.0004 is BELOW the A1.4/A1.5 candidate floor (0.002), unlike the
    # other three profiles — see the module comment above.
    "minimal_pass": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.002, 0.002],
    # 8 exact-zero chunks + 2 high chunks — ratio = 2/10 = 0.2, just
    # clears the 0.15 threshold. The near-zero majority is what would trip
    # a misconfigured *positive* floor even though the mean is still low.
    "near_zero_heavy": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.02, 0.03],
    # Smooth ramp from near-zero through moderate — 8/10 chunks clear the
    # speech floor (0.0015), ratio = 0.8.
    "moderate_ramp": [
        0.0005,
        0.001,
        0.0015,
        0.002,
        0.003,
        0.004,
        0.005,
        0.006,
        0.007,
        0.008,
    ],
    # All comfortably above the speech floor — typical real-speech
    # magnitude, ratio = 1.0.
    "all_high": [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.10],
}


def test_soft_drain_mic_profiles_clear_primary_gate_and_have_nonzero_mean() -> None:
    """Sanity-checks the fixture table itself: every profile above must
    reach the abs-floor-gated branch (primary gate passes) and must have a
    strictly positive mean (the structural reason `< 0.0` can never fire
    at the default floor). If either fails for a profile, the profile
    doesn't exercise what this section claims and the table needs fixing,
    not the assertions below."""
    cfg = Config()
    for name, energies in _A16_ENERGY_PROFILES.items():
        assert _primary_gate_would_submit(energies, cfg), (
            f"profile {name!r} does not clear the primary ratio gate — it "
            "would divert into the low-floor-rescue tier instead of "
            "reaching the abs-floor-gated branch"
        )
        assert sum(energies) / len(energies) > 0.0, (
            f"profile {name!r} has a non-positive mean energy"
        )


def test_soft_drain_mic_abs_floor_disabled_matches_pre_a13_baseline() -> None:
    """CV-8 / A1.6: at floor=0.0 (explicit override — this was the shipped
    default pre-A2.6; the shipped default is now the A1.4/A1.5-validated
    0.002), draining each varied synthetic profile through `poll_drain` ->
    `_soft_drain_mic` submits IDENTICALLY to the independently-derived
    pre-A1.3 primary-gate-only decision, for every profile in the table —
    and `_mic_abs_floor_suppressed_count` never moves off 0. This is the
    direct regression guard: if the gate were disabled (floor=0.0) but
    still suppressed something, or the gate's comparison operator were
    inverted (`<` -> `>`/`>=`), at least one profile here would newly
    suppress and this test would fail — see
    test_soft_drain_mic_abs_floor_flipped_comparison_would_be_caught below
    for that inversion proven directly rather than asserted."""
    cfg = Config(VAD_MIC_ABS_ENERGY_FLOOR=0.0)  # explicit disabled override
    audio = np.full(10, 0.1, dtype=np.float32)

    for name, energies in _A16_ENERGY_PROFILES.items():
        transcriber = FakeTranscriber()
        bindings, *_ = _bindings(transcriber=transcriber, cfg=cfg)
        coordinator = BatchCoordinator(bindings)
        mic = FakeRecorder(drain_to_silence_result=(audio, energies))

        coordinator.poll_drain(mic, None, elapsed=5)

        expected_submit = _primary_gate_would_submit(energies, cfg)
        assert expected_submit, f"profile {name!r} setup regressed"
        actual_submitted = coordinator._mic_future is not None
        assert actual_submitted == expected_submit, (
            f"profile {name!r}: pre-A1.3 baseline says submit="
            f"{expected_submit}, actual (gate wired, disabled default) "
            f"says submit={actual_submitted}"
        )
        assert coordinator._mic_abs_floor_suppressed_count == 0, (
            f"profile {name!r} was suppressed by the abs-floor gate at "
            "the disabled default"
        )
        _wait(coordinator._mic_future)
        assert len(transcriber.calls) == 1
        # Byte-identical: the exact same array object reaches the
        # transcriber, unmodified/uncopied by the gate helper.
        assert transcriber.calls[0]["audio"] is audio


def test_soft_drain_mic_abs_floor_flipped_comparison_would_be_caught() -> None:
    """Directly proves the profiles above are NOT a vacuous pass: with the
    floor raised just above the smallest profile's mean (simulating an
    accidentally-raised default — the exact class of regression A1.6 is a
    guard against), that profile's decision flips (submit -> suppressed),
    on the SAME `_soft_drain_mic` path exercised above. Confirms the
    hermetic-no-op test above is actually sensitive to the gate's own
    comparison firing, not merely asserting whatever the code currently
    does."""
    smallest_mean = min(sum(e) / len(e) for e in _A16_ENERGY_PROFILES.values())
    assert smallest_mean == sum(_A16_ENERGY_PROFILES["minimal_pass"]) / 10
    regressed_cfg = Config(VAD_MIC_ABS_ENERGY_FLOOR=smallest_mean + 0.0001)
    audio = np.full(10, 0.1, dtype=np.float32)
    bindings, *_ = _bindings(cfg=regressed_cfg)
    coordinator = BatchCoordinator(bindings)
    energies = _A16_ENERGY_PROFILES["minimal_pass"]
    mic = FakeRecorder(drain_to_silence_result=(audio, energies))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert coordinator._mic_future is None
    assert coordinator._mic_abs_floor_suppressed_count == 1


def test_soft_drain_mic_abs_floor_a14_candidate_value_as_default_would_be_caught() -> (
    None
):
    """The single most likely real-world default regression here is not an
    arbitrary positive floor, but the A1.4/A1.5-validated CANDIDATE value
    (`VAD_MIC_ABS_ENERGY_FLOOR=0.002`, see scripts/fixtures/aec-corpus/
    A1.4-lever-ab-comparison.md §3 and A1.5-overfit-guard-report.md's "net
    call") leaking into the shipped default ahead of A1.7/A2.6's live
    activation gate. Proves that exact scenario flips "minimal_pass"
    (mean 0.0004, well below 0.002) from submit to suppressed on the same
    `_soft_drain_mic` path — this guard is not just sensitive to *some*
    hypothetical floor, but specifically to the candidate value most
    likely to actually ship prematurely."""
    audio = np.full(10, 0.1, dtype=np.float32)
    bindings, *_ = _bindings(cfg=Config(VAD_MIC_ABS_ENERGY_FLOOR=0.002))
    coordinator = BatchCoordinator(bindings)
    energies = _A16_ENERGY_PROFILES["minimal_pass"]
    mic = FakeRecorder(drain_to_silence_result=(audio, energies))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert coordinator._mic_future is None
    assert coordinator._mic_abs_floor_suppressed_count == 1


# ---------------------------------------------------------------------------
# A1.7 — tail preservation (CV-6/PM-6, B1-confirmed). A real trailing
# utterance must still reach submit() through the gated drain paths, for
# BOTH loss-class shapes the plan calls out: a short (<2s) tail drained at
# a pause boundary, and a long (>=5s) continuous tail with no interior
# silence boundary drained at poll_drain's primary-gate-passed branch.
#
# Both profiles use REALISTIC genuine-speech energy (mean 0.02), matching
# A0.5a's measured per-buffer speech means (0.020693 raw, 0.020322
# fixed-window mean / 0.019597 fixed-window p50 —
# scripts/fixtures/aec-corpus/A0.5a-energy-separability-verdict.md §§2a/3a)
# and this file's own `_mic_speech_energies()` helper (same 0.02 value,
# defined above in the A1.3 section) — not an arbitrarily large number
# picked to trivially clear the gate. Chunks are framed at 10ms each
# (A0.5a §1: "10ms frames"), so tail LENGTH in chunk/sample count maps
# directly to tail duration: 150 chunks = 1.5s (<2s), 550 chunks = 5.5s
# (>=5s).
#
# Both tests run at VAD_MIC_ABS_ENERGY_FLOOR=0.002 (the A1.4/A1.5-validated
# candidate value — same `_cfg_with_mic_abs_floor(0.002)` pattern the A1.3
# section above uses throughout) rather than the shipped disabled default
# (0.0). At 0.0 the gate is a structural no-op (A1.2's own inertness
# argument — see VAD_MIC_ABS_ENERGY_FLOOR's config.py docstring and
# test_mic_abs_floor_gate_helper_default_floor_is_true_noop above), so a
# tail-preservation test at the default would pass trivially even if the
# gate/merge interaction were broken — it would never exercise the `<
# cfg.VAD_MIC_ABS_ENERGY_FLOOR` comparison at all. At 0.002 a regression
# that suppresses real speech, or a merge that truncates/drops a tail,
# flips these tests from submit to no-submit or from the expected
# concatenated audio array to a wrong one — see the two tests' own
# assertions on the exact merged array and `batch_elapsed`, not just
# "something got submitted".
# ---------------------------------------------------------------------------


_TAIL_SPEECH_ENERGY = 0.02  # see module comment above for the citation


def test_pause_drain_short_tail_survives_gate_and_low_floor_pending_merge() -> None:
    """Short tail (<2s — 150 chunks @ 10ms = 1.5s) drained at pause_drain's
    Stage 2 hard-drain, WITH an already-accumulating low-floor-pending
    streak in progress — the realistic shape this call site exists for: a
    quiet leading edge was accumulating pre-pause (via Stage 1's
    `_soft_drain_mic`), then the session pauses mid-utterance, and the
    LAST bit of real speech before the pause is this short tail (see
    `pause_drain`'s docstring on `action_pause`).

    Must not be swallowed by the abs-floor gate (real speech, mean 0.02 >>
    the 0.002 test floor) and must not be lost in the low-floor-pending
    merge. `_take_low_floor_pending()`'s own contiguity guarantee does not
    require any minimum length on either side, but this test exists
    specifically to catch a hypothetical regression that introduces one
    (e.g. a change that only merges when the fresh remainder clears some
    length/duration heuristic) — see
    test_mic_abs_floor_gate_suppression_preserves_pending_low_floor_streak
    above for the SUPPRESSED-fresh-audio sibling of this merge path; this
    test is the SUBMITTED-fresh-audio side, not yet covered there."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(
        transcriber=transcriber, cfg=_cfg_with_mic_abs_floor(0.002)
    )
    coordinator = BatchCoordinator(bindings)
    # Pre-existing low-floor streak: a short quiet leading edge accumulated
    # before the pause (mirrors
    # test_mic_abs_floor_gate_suppression_preserves_pending_low_floor_streak's
    # setup).
    pending_audio = np.full(4, 0.05, dtype=np.float32)
    coordinator._low_floor_pending_audio = [pending_audio]
    coordinator._low_floor_pending_elapsed = 3
    coordinator._low_floor_streak = 1
    coordinator._batch_window_start = 12  # distinct from pending_elapsed/elapsed
    # Fresh short tail: 150 chunks/samples = 1.5s of real, above-floor
    # speech energy.
    tail_audio = np.full(150, 0.1, dtype=np.float32)
    tail_energies = [_TAIL_SPEECH_ENERGY] * 150
    mic = FakeRecorder(
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=(tail_audio, tail_energies),
    )
    sys_cap = FakeRecorder(drain_to_silence_result=None, drain_buffer_result=None)

    coordinator.pause_drain(mic, sys_cap, elapsed=20)

    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    call = transcriber.calls[0]
    # Contiguous merge: pending (earlier) + fresh tail (later) — neither
    # half dropped or truncated.
    assert np.array_equal(call["audio"], np.concatenate([pending_audio, tail_audio]))
    assert len(call["audio"]) == len(pending_audio) + len(tail_audio)
    # The streak's earlier window-start (3), not the current
    # _batch_window_start (12) or this drain's elapsed (20).
    assert call["batch_elapsed"] == 3
    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []
    assert coordinator._batch_window_start == 20


def test_poll_drain_long_continuous_tail_survives_abs_floor_gate() -> None:
    """Long tail (>=5s — 550 chunks @ 10ms = 5.5s) with NO interior silence
    boundary — one continuous `drain_to_silence()` result, the shape a real
    uninterrupted utterance produces (`ChunkBuffer.drain_to_silence` only
    chops a buffer at a qualifying silence gap or the max-buffer cap — see
    audio_util.py — neither applies here), drained via `poll_drain` ->
    `_soft_drain_mic`'s PRIMARY-gate-passed branch: chunk_energies at real
    speech level (mean 0.02) clear `VAD_MIN_SPEECH_RATIO` outright (ratio
    1.0, same mechanism as
    test_poll_drain_mic_abs_floor_gate_still_submits_real_speech above, but
    at >=5s/550-chunk length instead of that test's 10-chunk placeholder,
    per this task's realistic-duration requirement) — then the abs-floor
    gate. Must still submit unchanged, and must never divert into the
    low-floor-rescue tier (which would silently swallow the length-implied
    duration assumption this test is guarding)."""
    transcriber = FakeTranscriber()
    bindings, *_ = _bindings(
        transcriber=transcriber, cfg=_cfg_with_mic_abs_floor(0.002)
    )
    coordinator = BatchCoordinator(bindings)
    long_audio = np.full(550, 0.1, dtype=np.float32)
    long_energies = [_TAIL_SPEECH_ENERGY] * 550
    mic = FakeRecorder(drain_to_silence_result=(long_audio, long_energies))

    coordinator.poll_drain(mic, None, elapsed=5)

    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    # Byte-identical: the same array object reaches the transcriber,
    # unmodified/uncopied by the gate helper (mirrors A1.6's identity
    # assertion above).
    assert transcriber.calls[0]["audio"] is long_audio
    # Never diverted into the low-floor-rescue tier — primary ratio gate
    # (ratio=1.0) clears VAD_MIN_SPEECH_RATIO outright, so the abs-floor
    # gate runs directly on this drain's own audio, not a low-floor
    # accumulation.
    assert coordinator._low_floor_streak == 0
    assert coordinator._low_floor_pending_audio == []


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
    coordinator._mic_queue = [done]

    completed, captured = coordinator.wait_for_workers()

    assert completed is True
    assert captured == [("captured text", "mic", 30)]
    assert coordinator._batch_futures == set()
    assert coordinator._batch_meta == {}
    assert coordinator._mic_queue == []


def test_wait_for_workers_captures_multiple_results_in_elapsed_order() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    latest = Future()
    first_equal = Future()
    second_equal = Future()
    earlier = Future()
    missing_metadata = Future()
    for future, result in [
        (latest, "latest"),
        (first_equal, "first equal"),
        (second_equal, "second equal"),
        (earlier, "earlier"),
        (missing_metadata, "missing metadata"),
    ]:
        future.set_result(result)
    coordinator._batch_futures = {
        latest,
        first_equal,
        second_equal,
        earlier,
        missing_metadata,
    }
    coordinator._batch_meta = {
        latest: ("mic", 30),
        first_equal: ("sys", 20),
        second_equal: ("mic", 20),
        earlier: ("sys", 10),
    }

    completed, captured = coordinator.wait_for_workers()

    assert completed is True
    assert captured == [
        ("missing metadata", "mic", 0),
        ("earlier", "sys", 10),
        ("first equal", "sys", 20),
        ("second equal", "mic", 20),
        ("latest", "mic", 30),
    ]


def test_wait_for_workers_survives_timeout() -> None:
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    hung = Future()
    hung.result = MagicMock(side_effect=FuturesTimeoutError())  # type: ignore[method-assign]
    coordinator._batch_futures = {hung}
    coordinator._mic_queue = [hung]

    completed, captured = coordinator.wait_for_workers()

    assert completed is False
    assert captured == []
    assert coordinator._batch_futures == set()
    assert coordinator._mic_queue == []
    assert coordinator._ignore_batch_results is True


def test_wait_for_workers_uses_one_shared_deadline_for_queued_workers() -> None:
    """Each queued future receives only the remaining shared drain budget."""
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    timeouts: list[float | None] = []
    hung = [RecordingHungFuture(timeouts) for _ in range(3)]
    coordinator._batch_futures = set(hung)
    coordinator._batch_meta = {
        future: ("mic", index) for index, future in enumerate(hung)
    }
    # Start at 100; the first future consumes five seconds of the synthetic
    # clock, then the deadline is exceeded before the remaining two futures.
    clock = iter([100.0, 105.0, 111.0, 112.0])
    coordinator._monotonic = lambda: next(clock)  # type: ignore[method-assign]

    completed, captured = coordinator.wait_for_workers()

    assert completed is False
    assert captured == []
    assert timeouts[0] == 5.0
    assert timeouts[1:] == [0.0, 0.0]
    assert sum(timeout or 0.0 for timeout in timeouts) == 5.0


# ---------------------------------------------------------------------------
# set_ignore_results / reset_windows
# ---------------------------------------------------------------------------


def test_set_ignore_results() -> None:
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._mic_queue = [Future()]
    coordinator._sys_queue = [Future()]

    coordinator.set_ignore_results(True)
    assert coordinator._ignore_batch_results is True
    assert coordinator._mic_queue == []
    assert coordinator._sys_queue == []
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
    coordinator._mic_queue = [Future()]
    coordinator._sys_queue = [Future()]

    coordinator.shutdown(wait=False)

    mock_executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    assert coordinator._executor is None
    assert coordinator._mic_queue == []
    assert coordinator._sys_queue == []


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


# ---------------------------------------------------------------------------
# Task 1.7 — bounded STT execution
# (reports/functionality-recovery-contract.md §3.3, §3.4, §3.5)
# ---------------------------------------------------------------------------


class _FailingTranscriber(FakeTranscriber):
    """A transcriber whose failure count the test drives directly."""

    def __init__(self, *, failures: int = 0) -> None:
        super().__init__()
        self.consecutive_failures = failures
        self.unavailable_until = 0.0
        self.probe_calls = 0

    # Mirrors the real Transcriber: a completed call clears the failure
    # streak, which is what the coordinator's probe reads to decide whether
    # the breaker may close.
    recovers: bool = False

    def transcribe_batch(self, audio, batch_elapsed, **kwargs):
        self.probe_calls += 1
        if self.recovers:
            self.consecutive_failures = 0
        return super().transcribe_batch(audio, batch_elapsed, **kwargs)


def test_inflight_skip_is_accounted_and_surfaced() -> None:
    """A batch dropped because its source is still busy must not be silent.

    Before this, ``submit`` returned False after a bare ``log.warning``: the
    audio was gone, nothing counted it, and no surface said so (INV-1).
    """
    busy: list[str] = []
    bindings, *_ = _bindings(on_busy=busy.append)
    coordinator = BatchCoordinator(bindings)
    blocked = Future()
    coordinator._mic_future = blocked  # not done -> slot busy

    audio = np.zeros(32000, dtype=np.float32)
    assert coordinator.submit("mic", audio, 10) is False

    assert coordinator.loss.inflight_skips == 1
    assert coordinator.loss.dropped_audio_seconds == 2.0  # 32000 / 16000
    assert busy == ["mic"]
    blocked.set_result(None)


def test_breaker_half_opens_after_the_cooldown_and_closes_on_success() -> None:
    """The breaker must be able to close again.

    It used to open permanently ("Restart Scarecrow to retry"), which was
    survivable only while the STT deadline was 600 s. With a 30 s deadline,
    three slow ticks would otherwise end transcription for the session.
    """
    transcriber = _FailingTranscriber(failures=3)
    bindings, _t, warnings, _e, statuses = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    now = [1000.0]
    coordinator._monotonic = lambda: now[0]  # type: ignore[method-assign]
    audio = np.zeros(16000, dtype=np.float32)

    # First refusal opens the breaker and warns exactly once.
    assert coordinator.submit("mic", audio, 1) is False
    assert coordinator.submit("mic", audio, 2) is False
    assert len(warnings) == 1
    assert coordinator.loss.breaker_skips == 2

    # Still inside the cooldown.
    now[0] += 59.0
    assert coordinator.submit("mic", audio, 3) is False

    # Cooldown elapsed: exactly one probe is admitted, and it succeeds.
    now[0] += 2.0
    transcriber.recovers = True
    assert coordinator.submit("mic", audio, 4) is True
    _wait(coordinator._mic_future)
    coordinator.shutdown(wait=False)

    assert coordinator._breaker_opened_at is None
    assert coordinator._circuit_breaker_shown is False
    assert ("Transcription restored", False) in statuses


def test_breaker_backs_off_on_a_failed_probe() -> None:
    transcriber = _FailingTranscriber(failures=3)
    bindings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    now = [0.0]
    coordinator._monotonic = lambda: now[0]  # type: ignore[method-assign]
    audio = np.zeros(16000, dtype=np.float32)

    coordinator.submit("mic", audio, 1)  # opens
    seen = []
    for _ in range(3):
        now[0] += coordinator._breaker_cooldown + 1.0
        assert coordinator.submit("mic", audio, 2) is True  # probe admitted
        _wait(coordinator._mic_future)
        coordinator._reap_source_future("mic")
        seen.append(coordinator._breaker_cooldown)
    coordinator.shutdown(wait=False)

    # Doubling, capped — never a permanent open, never a hot retry loop.
    assert seen == [120.0, 240.0, 300.0]  # doubles, then caps
    assert coordinator._breaker_cooldown <= coordinator._BREAKER_COOLDOWN_MAX


def test_daemon_unavailable_backoff_skips_without_opening_the_breaker() -> None:
    transcriber = _FailingTranscriber(failures=0)
    transcriber.unavailable_until = 500.0
    bindings, _t, warnings, *_ = _bindings(transcriber=transcriber)
    coordinator = BatchCoordinator(bindings)
    coordinator._monotonic = lambda: 499.0  # type: ignore[method-assign]

    assert coordinator.submit("mic", np.zeros(16000, dtype=np.float32), 1) is False
    assert coordinator.loss.unavailable_drops == 1
    assert warnings == []  # an availability blip is not a breaker trip


def test_late_result_from_a_previous_generation_is_dropped() -> None:
    """The core stale-result defect: app.py reuses ONE coordinator and re-arms
    the fence at every session start, so a boolean alone lets a result
    submitted before a discard land in the NEXT session."""
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)

    coordinator._result_token.value = coordinator.generation  # in flight now
    coordinator.set_ignore_results(True)  # session ends (discard)
    coordinator.set_ignore_results(False)  # next session starts, fence re-armed

    coordinator.on_batch_result("stale text", 12)
    coordinator.on_sys_batch_result("stale sys text", 12)

    assert transcripts == []
    assert coordinator.loss.stale_drops == 2

    # Control: a result submitted in the current generation still lands.
    coordinator._result_token.value = coordinator.generation
    coordinator.on_batch_result("live text", 13)
    assert [t[0] for t in transcripts] == ["live text"]


def test_worker_drain_timeout_fences_the_abandoned_worker() -> None:
    """wait_for_workers deliberately does NOT shut the executor down, so the
    abandoned worker stays alive and will still call back."""
    bindings, transcripts, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    before = coordinator.generation
    stuck = Future()
    coordinator._batch_futures.add(stuck)
    coordinator._batch_meta[stuck] = ("mic", 5)

    coordinator._WORKER_DRAIN_TIMEOUT = 0.01  # type: ignore[misc]
    ok, captured = coordinator.wait_for_workers()

    assert ok is False and captured == []
    assert coordinator.generation > before
    coordinator._result_token.value = before
    coordinator.on_batch_result("abandoned", 5)
    assert transcripts == []
    stuck.set_result(None)
