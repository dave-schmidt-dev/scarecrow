"""Batch job execution and FIFO/result bookkeeping.

``BatchJobLedger`` owns executor, source slots, and future ordering. The
private coordinator engine owns submission, result fencing, loss accounting,
and shutdown; VAD/drain/window policy is supplied by
``BatchDrainPolicyMixin`` from :mod:`scarecrow.batch_policy`.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

import numpy as np

from scarecrow.batch_policy import (
    BatchCircuitBreakerPolicy,
    BatchDrainPolicyMixin,
    BatchGatePolicy,
    BatchWindowPolicy,
)


class BatchJobLedger:
    """Own the temporary executor/future graph behind ``BatchCoordinator``."""

    def __init__(self) -> None:
        self.executor: ThreadPoolExecutor | None = None
        self.futures: set[Future] = set()
        self.meta: dict[Future, tuple[str, int]] = {}
        self.current: dict[str, Future | None] = {"mic": None, "sys": None}
        self.queues: dict[str, list[Future]] = {"mic": [], "sys": []}
        self.lock = threading.Lock()

    def ensure_executor(self) -> ThreadPoolExecutor:
        if self.executor is None:
            self.executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="batch-transcribe",
            )
        return self.executor

    def track(self, future: Future, source: str, elapsed: int) -> None:
        self.futures.add(future)
        self.meta[future] = (source, elapsed)

    def source_future(self, source: str) -> Future | None:
        return self.current[source]

    def set_source_future(self, source: str, future: Future | None) -> None:
        self.current[source] = future

    def source_queue(self, source: str) -> list[Future]:
        return self.queues[source]

    def discard(self, future: Future) -> None:
        self.futures.discard(future)
        self.meta.pop(future, None)

    def clear(self) -> None:
        self.futures.clear()
        self.meta.clear()
        self.queues["mic"].clear()
        self.queues["sys"].clear()

    def close(self, *, wait: bool, cancel_futures: bool = True) -> None:
        if self.executor is not None:
            self.executor.shutdown(wait=wait, cancel_futures=cancel_futures)
        self.executor = None
        self.queues["mic"].clear()
        self.queues["sys"].clear()

    def ordered_futures(self) -> list[Future]:
        futures = list(self.meta)
        futures.extend(f for f in self.futures if f not in self.meta)
        futures.sort(key=lambda future: self.meta.get(future, ("mic", 0))[1])
        return futures

    def snapshot(self) -> Iterable[Future]:
        return tuple(self.futures)


if TYPE_CHECKING:
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)

_SLOW_CAPTURE_SUBMIT = 1.0
_SLOW_STT_QUEUE = 0.5
_SLOW_RESULT_DELIVERY = 0.25


@dataclass(slots=True)
class BatchCoordinatorBindings:
    """Callbacks + injected dependencies for BatchCoordinator.

    TranscriberBindings-style: a plain data holder, no behavior. Field
    signatures match the exact ScarecrowApp callables they're bound to today
    — see the comment on each field.

    Binding lifetime (footgun): every field EXCEPT the mute-state providers
    is captured by value once, at ScarecrowApp.__init__ time. If any bound
    callable (transcriber, on_transcript, on_warning, on_error, post_to_ui,
    on_status) is reassigned on the app AFTER construction, the coordinator
    keeps calling the stale original — the pre-extraction app.py did a fresh
    ``self._X(...)`` lookup per call. Today only mic/sys mute state is
    reassigned post-construction, which is why those two alone are passed as
    providers (``lambda: self._mic_muted``) that read live. Any future field
    that can be swapped at runtime must likewise become a provider.
    """

    transcriber: Transcriber | None
    # ScarecrowApp._record_transcript(text, batch_elapsed=None, *,
    # include_ui=True, source="mic") — records one finished transcript line.
    on_transcript: Callable[..., None]
    # ScarecrowApp._warn_transcript(message, *, dedup_key=None) — non-fatal
    # warning surfacing; dedup_key folds same-category warnings into one line.
    on_warning: Callable[..., None]
    # ScarecrowApp._show_error(message) — DISTINCT from on_warning. Used only
    # by flush_final's exception path (gated by include_ui at the call site).
    on_error: Callable[[str], None]
    # ScarecrowApp._post_to_ui(callback, *args) — marshal a worker-thread
    # callback onto the Textual event loop via call_from_thread.
    post_to_ui: Callable[..., None]
    cfg: Config
    # Per-source mute-state providers (ScarecrowApp._mic_muted / _sys_muted
    # read live, not snapshotted at construction).
    mic_muted: Callable[[], bool]
    sys_muted: Callable[[], bool]
    # CV-2 tripwire: True while a teardown worker (rotation / device switch /
    # device-refresh) owns the recorders off-loop. A runtime
    # backstop only for the three drain entry points below — the PRIMARY
    # gate stays at the app.py call sites (each already checks
    # ``_rotation_pending`` before ever calling into the coordinator).
    rotation_guard: Callable[[], bool]
    # ScarecrowApp._set_status(message, *, error=False) — used by the
    # circuit breaker and by boundary_drain's check_busy "queued" status.
    # Optional: callers that don't need it may pass None.
    on_status: Callable[..., None] | None = None
    # Fired with the batch source when a tick is skipped because that source's
    # previous transcription is still running (contract §3.5). Mirrors
    # TranscriberBindings.on_busy, which covers daemon-side backpressure; this
    # one covers coordinator-side backpressure. Optional.
    on_busy: Callable[[str], None] | None = None
    # Optional observation hook for deterministic replay/tests. It fires only
    # after admission, before the worker is queued, and never replaces job
    # execution.
    on_submit: Callable[[str, object, int], None] | None = None


@dataclass
class BatchLossLedger:
    """Per-session accounting of every batch this coordinator did not deliver.

    Task 1.5 contract §3.5. Before this existed the in-flight skip in
    ``submit`` was a bare ``log.warning``: audio was dropped with no counter
    and no surface, which is a silent loss (INV-1). Every discard path now
    lands in exactly one bucket, and ``dropped_audio_seconds`` is the number
    a human actually cares about.
    """

    busy_skips: int = 0
    inflight_skips: int = 0
    breaker_skips: int = 0
    stale_drops: int = 0
    timeout_drops: int = 0
    transport_drops: int = 0
    unavailable_drops: int = 0
    gpu_drops: int = 0
    worker_drops: int = 0
    protocol_drops: int = 0
    failed_drops: int = 0
    dropped_audio_seconds: float = 0.0

    def record(self, bucket: str, samples: int = 0, *, sample_rate: int) -> None:
        """Increment *bucket* and, when audio was lost with it, the seconds."""
        setattr(self, bucket, getattr(self, bucket, 0) + 1)
        if samples and sample_rate > 0:
            self.dropped_audio_seconds += samples / sample_rate

    @property
    def total_drops(self) -> int:
        return sum(
            value
            for name, value in vars(self).items()
            if name != "dropped_audio_seconds" and isinstance(value, int)
        )

    def as_dict(self) -> dict[str, float]:
        return dict(vars(self))


@dataclass(frozen=True, slots=True)
class BatchLossSnapshot:
    """Immutable loss counters exposed through ``BatchSnapshot``."""

    busy_skips: int
    inflight_skips: int
    breaker_skips: int
    stale_drops: int
    timeout_drops: int
    transport_drops: int
    unavailable_drops: int
    gpu_drops: int
    worker_drops: int
    protocol_drops: int
    failed_drops: int
    dropped_audio_seconds: float


@dataclass(frozen=True, slots=True)
class BatchSnapshot:
    """Immutable coordinator state projection for callers and teardown."""

    generation: int
    pending_futures: tuple[Future, ...]
    pending_count: int
    active_count: int
    mic_busy: bool
    sys_busy: bool
    mic_window_start: int
    sys_window_start: int
    low_floor_streak: int
    low_floor_pending_count: int
    low_floor_pending_elapsed: int | None
    loss: BatchLossSnapshot


class _BatchCoordinatorCore(BatchDrainPolicyMixin):
    """Owns batch-transcription executor/futures/window state.

    See the module docstring for extraction context. Every public method
    below documents the app.py method(s) whose body it absorbed.
    """

    # app.py origin: 3383 (ClassVar[int] = 3, moved with submit()'s circuit
    # breaker per phase3-touchpoints.md finding #1).
    _MAX_CONSECUTIVE_FAILURES: ClassVar[int] = 3
    # Half-open breaker lease (contract §3.3). The breaker used to open
    # permanently — "Restart Scarecrow to retry" — which was survivable only
    # because the deadline was 600 s and a trip was rare. With a 30 s deadline
    # three slow ticks would end transcription for the session, so shortening
    # the deadline REQUIRES the breaker to be able to close again.
    _BREAKER_COOLDOWN_START: ClassVar[float] = 60.0
    _BREAKER_COOLDOWN_MAX: ClassVar[float] = 300.0
    # Shutdown drain bound, named so a test can shorten it. The worker that
    # exceeds it is abandoned, never joined: shutting the executor down would
    # join a live Metal thread and a later _ensure_executor() would then run
    # a SECOND thread against the Metal Device singleton (SIGSEGV).
    _WORKER_DRAIN_TIMEOUT: ClassVar[float] = 10.0

    def __init__(self, bindings: BatchCoordinatorBindings) -> None:
        self._bindings = bindings
        # app.py origin: __init__ init block, 508-543.
        self._jobs = BatchJobLedger()
        # Scoped by _submit_drain for pause-boundary segments. Keeping this
        # internal avoids changing submit()'s call shape for app/test hooks.
        self._allow_busy_submit: bool = False
        self._window_policy = BatchWindowPolicy()
        self._gate_policy = BatchGatePolicy()
        self._ignore_batch_results: bool = False
        # Late-result fencing (contract §3.4). ``_ignore_batch_results`` alone
        # carries no identity: app.py builds ONE coordinator for the process
        # and re-arms it with set_ignore_results(False) at every session start,
        # so a result submitted before a discard could land after the fence
        # re-opened and attach to the next session. Every submission closes
        # over the generation live at submit time and is refused if it has
        # moved on. (The native runtime builds a fresh coordinator per session
        # and was already fenced by object identity; this makes both surfaces
        # correct for the same reason.)
        self._generation_value: int = 0
        self._result_token = threading.local()
        self._loss = BatchLossLedger()
        self._breaker_policy = BatchCircuitBreakerPolicy(
            cooldown_start=self._BREAKER_COOLDOWN_START,
            cooldown_max=self._BREAKER_COOLDOWN_MAX,
        )
        # Low-floor rescue streak accumulator (mic-only — see
        # _soft_drain_mic). AudioRecorder.drain_to_silence() is destructive,
        # so audio that qualifies for the low-floor rescue but hasn't yet
        # cleared VAD_LOW_FLOOR_STREAK consecutive drains is accumulated
        # here rather than discarded or submitted early — otherwise the
        # leading edge of a genuine quiet utterance would be silently lost.
        self._low_floor_pending_audio: list[np.ndarray] = []
        self._low_floor_pending_elapsed: int | None = None
        self._low_floor_streak: int = 0
        # B1.3: aggregate near-silence suppression counter for the sys
        # force-flush gate (_sys_gate_helper) — see its docstring for the
        # B1-confirmed INV-6 aggregate-surfacing design. Sys-only; sys has
        # no low-floor tier so this is a plain counter, not a streak.
        self._sys_suppressed_count: int = 0
        # A1.3: aggregate near-silence suppression counter for the mic
        # abs-energy-floor gate (_mic_abs_floor_gate_helper) — mic-side
        # mirror of the above, same B1-confirmed INV-6 aggregate-surfacing
        # design. A THIRD, additional gate layered on top of the existing
        # two-tier low-floor rescue/streak system (_low_floor_streak et
        # al., below) — not a replacement for it. See
        # _mic_abs_floor_gate_helper's docstring.
        self._mic_abs_floor_suppressed_count: int = 0
        self._live_elapsed: int | None = None
        self._poll_started_at: float | None = None

    def _note_live_elapsed(self, elapsed: int) -> None:
        """Stamp the current VAD poll for text-free submission diagnostics."""
        self._live_elapsed = elapsed
        self._poll_started_at = self._monotonic()

    @property
    def _batch_window_start(self) -> int:
        """Compatibility view over :class:`BatchWindowPolicy`."""
        return self._window_policy.mic_start

    @_batch_window_start.setter
    def _batch_window_start(self, value: int) -> None:
        self._window_policy.mic_start = value

    @property
    def _sys_batch_window_start(self) -> int:
        """Compatibility view over :class:`BatchWindowPolicy`."""
        return self._window_policy.sys_start

    @_sys_batch_window_start.setter
    def _sys_batch_window_start(self, value: int) -> None:
        self._window_policy.sys_start = value

    @property
    def _circuit_breaker_shown(self) -> bool:
        return self._breaker_policy.shown

    @_circuit_breaker_shown.setter
    def _circuit_breaker_shown(self, value: bool) -> None:
        self._breaker_policy.shown = value

    @property
    def _breaker_opened_at(self) -> float | None:
        return self._breaker_policy.opened_at

    @_breaker_opened_at.setter
    def _breaker_opened_at(self, value: float | None) -> None:
        self._breaker_policy.opened_at = value

    @property
    def _breaker_cooldown(self) -> float:
        return self._breaker_policy.cooldown

    @_breaker_cooldown.setter
    def _breaker_cooldown(self, value: float) -> None:
        self._breaker_policy.cooldown = value

    @property
    def _breaker_probe_inflight(self) -> bool:
        return self._breaker_policy.probe_inflight

    @_breaker_probe_inflight.setter
    def _breaker_probe_inflight(self, value: bool) -> None:
        self._breaker_policy.probe_inflight = value

    @property
    def _executor(self) -> ThreadPoolExecutor | None:
        return self._jobs.executor

    @_executor.setter
    def _executor(self, value: ThreadPoolExecutor | None) -> None:
        self._jobs.executor = value

    @property
    def _batch_futures(self) -> set[Future[str | None]]:
        return self._jobs.futures

    @_batch_futures.setter
    def _batch_futures(self, value: set[Future[str | None]]) -> None:
        self._jobs.futures = value

    @property
    def _batch_meta(self) -> dict[Future[str | None], tuple[str, int]]:
        return self._jobs.meta

    @_batch_meta.setter
    def _batch_meta(self, value: dict[Future[str | None], tuple[str, int]]) -> None:
        self._jobs.meta = value

    @property
    def _mic_future(self) -> Future[str | None] | None:
        return self._jobs.current["mic"]

    @_mic_future.setter
    def _mic_future(self, value: Future[str | None] | None) -> None:
        self._jobs.current["mic"] = value

    @property
    def _sys_future(self) -> Future[str | None] | None:
        return self._jobs.current["sys"]

    @_sys_future.setter
    def _sys_future(self, value: Future[str | None] | None) -> None:
        self._jobs.current["sys"] = value

    @property
    def _mic_queue(self) -> list[Future[str | None]]:
        return self._jobs.queues["mic"]

    @_mic_queue.setter
    def _mic_queue(self, value: list[Future[str | None]]) -> None:
        self._jobs.queues["mic"] = value

    @property
    def _sys_queue(self) -> list[Future[str | None]]:
        return self._jobs.queues["sys"]

    @_sys_queue.setter
    def _sys_queue(self, value: list[Future[str | None]]) -> None:
        self._jobs.queues["sys"] = value

    # ------------------------------------------------------------------
    # Drain entry points (poll_drain / boundary_drain / pause_drain)
    # ------------------------------------------------------------------
    def _submit_drain(
        self, source: str, audio, elapsed: int, *, allow_busy: bool = False
    ) -> bool:
        """Submit a drained segment, optionally queueing behind source work.

        The normal submission API keeps its per-source backpressure contract.
        Pause is the one terminal boundary that may queue accepted segments
        behind an in-flight source job; keeping that choice at this narrow
        helper avoids widening poll/boundary behavior.
        """
        if not allow_busy:
            return self._submit(source, audio, elapsed)
        previous = self._allow_busy_submit
        self._allow_busy_submit = True
        try:
            return self._submit(source, audio, elapsed)
        finally:
            self._allow_busy_submit = previous

    def _observe_submission(self, source: str, audio, elapsed: int) -> None:
        """Notify the optional observer without changing job admission."""
        submitted_at = self._monotonic()
        live_elapsed = self._live_elapsed
        capture_to_submit = 0.0
        if self._poll_started_at is not None and live_elapsed is not None:
            capture_to_submit = max(
                0.0,
                submitted_at
                - (self._poll_started_at - max(0.0, float(live_elapsed - elapsed))),
            )
        audio_seconds = len(audio) / max(1, self._sample_rate())
        if capture_to_submit >= _SLOW_CAPTURE_SUBMIT:
            log.warning(
                "Slow capture buffering before STT submit: source=%s "
                "window_elapsed=%d live_elapsed=%d capture_to_submit=%.3fs "
                "audio_seconds=%.3f",
                source,
                elapsed,
                live_elapsed if live_elapsed is not None else elapsed,
                capture_to_submit,
                audio_seconds,
            )
        observer = self._bindings.on_submit
        if observer is None:
            return
        try:
            observer(source, audio, elapsed)
        except Exception:
            log.exception("Batch submission observer failed for %s", source)

    def _submit(self, source: str, audio, elapsed: int) -> bool:
        """app.py origin: ``_submit_batch_transcription`` (1358-1394), verbatim.

        Includes the circuit breaker (``_circuit_breaker_shown`` /
        ``_MAX_CONSECUTIVE_FAILURES``, finding #1) and the per-source busy
        check via ``_reap_source_future``.
        """
        transcriber = self._bindings.transcriber
        if transcriber is None or len(audio) == 0:
            return False

        # Circuit breaker with a half-open lease (contract §3.3).
        is_probe = False
        if (
            self._breaker_opened_at is not None
            and transcriber.consecutive_failures == 0
            and not self._breaker_probe_inflight
        ):
            # The count was cleared by some path other than our probe (a
            # shutdown drain, a device switch). Leaving the lease armed would
            # keep charging a cooldown against a transcriber that is fine.
            self._settle_breaker_probe()
        if transcriber.consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES:
            admitted = self._admit_breaker_probe()
            if not admitted:
                self._loss.record(
                    "breaker_skips", len(audio), sample_rate=self._sample_rate()
                )
                return False
            is_probe = True

        # A DaemonUnavailable is not a failure, so it does not reach the
        # breaker; it parks a short re-probe backoff instead. Connect
        # fast-fails in 250 ms, so this costs at most one or two ticks.
        # Duck-typed transcribers (and test doubles) need not carry the
        # attribute at all, so a non-numeric value means "no backoff" rather
        # than an error on the submission path.
        until = getattr(transcriber, "unavailable_until", 0.0)
        if not isinstance(until, int | float) or isinstance(until, bool):
            until = 0.0
        if until and self._monotonic() < until:
            self._loss.record(
                "unavailable_drops", len(audio), sample_rate=self._sample_rate()
            )
            return False

        # Per-source busy check — mic and sys can run concurrently. Pause
        # explicitly opts into queueing accepted boundary segments behind an
        # in-flight job on the same source; all other callers retain the
        # existing skip-on-busy behavior.
        if not self._allow_busy_submit and not self._reap_source_future(source):
            log.warning(
                "Skipping %s batch tick while previous %s "
                "transcription is still running",
                source,
                source,
            )
            # Was log-only: a dropped batch with no counter and no surface.
            self._loss.record(
                "inflight_skips", len(audio), sample_rate=self._sample_rate()
            )
            if self._bindings.on_busy is not None:
                self._bindings.on_busy(source)
            return False
        if self._allow_busy_submit:
            # Reap a completed prior job before replacing its per-source
            # reference; leave a still-running job tracked in the shared set.
            self._reap_source_future(source)

        self._observe_submission(source, audio, elapsed)

        queued_at = self._monotonic()
        fn = functools.partial(
            self._run_batch, self._generation_value, source, is_probe, queued_at
        )
        future = self._ensure_executor().submit(fn, audio, elapsed)
        if source == "mic":
            if self._allow_busy_submit and self._mic_future is not None:
                self._mic_queue.append(future)
            else:
                self._mic_future = future
        else:
            if self._allow_busy_submit and self._sys_future is not None:
                self._sys_queue.append(future)
            else:
                self._sys_future = future
        # Keep in shared set for shutdown drain, with metadata for correct
        # attribution.
        self._jobs.track(future, source, elapsed)
        return True

    def _reap(self) -> None:
        """app.py origin: ``_reap_batch_futures`` (1301-1313), verbatim."""
        alive: set[Future[str | None]] = set()
        for future in self._batch_futures:
            if not future.done():
                alive.add(future)
                continue
            try:
                future.result(timeout=0)
            except Exception as exc:
                log.exception("Batch worker failed")
                self._bindings.on_warning(f"Batch transcription failed: {exc}")
        self._batch_futures = alive
        self._batch_meta = {f: v for f, v in self._batch_meta.items() if f in alive}

    def _has_inflight(self, source: str) -> bool:
        """True if *source*'s future exists and is not yet done.

        app.py origin: ``_poll_rotation_flush``'s per-source ``.done()``
        checks (811-812), inverted.
        """
        future = self._mic_future if source == "mic" else self._sys_future
        queue = self._mic_queue if source == "mic" else self._sys_queue
        return (future is not None and not future.done()) or any(
            not queued.done() for queued in queue
        )

    def _both_done(self) -> bool:
        """Convenience wrapper: neither source has an in-flight future."""
        return not self._has_inflight("mic") and not self._has_inflight("sys")

    def _has_pending(self) -> bool:
        """app.py origin: ``bool(self._batch_futures)`` cleanup-needed gate
        (``cleanup_after_exit`` 2985, ``action_mute_mic``/``action_mute_sys``
        1964/1994)."""
        return bool(self._batch_futures)

    def _snapshot(self) -> BatchSnapshot:
        """Return the complete immutable caller-facing state projection."""
        pending = tuple(self._batch_futures)
        loss = self._loss
        loss_snapshot = BatchLossSnapshot(
            busy_skips=loss.busy_skips,
            inflight_skips=loss.inflight_skips,
            breaker_skips=loss.breaker_skips,
            stale_drops=loss.stale_drops,
            timeout_drops=loss.timeout_drops,
            transport_drops=loss.transport_drops,
            unavailable_drops=loss.unavailable_drops,
            gpu_drops=loss.gpu_drops,
            worker_drops=loss.worker_drops,
            protocol_drops=loss.protocol_drops,
            failed_drops=loss.failed_drops,
            dropped_audio_seconds=loss.dropped_audio_seconds,
        )
        active_futures = set(pending)
        for source in ("mic", "sys"):
            current = self._jobs.current[source]
            if current is not None:
                active_futures.add(current)
            active_futures.update(self._jobs.queues[source])
        return BatchSnapshot(
            generation=self._generation_value,
            pending_futures=pending,
            pending_count=len(pending),
            active_count=sum(not future.done() for future in active_futures),
            mic_busy=self._has_inflight("mic"),
            sys_busy=self._has_inflight("sys"),
            mic_window_start=self._batch_window_start,
            sys_window_start=self._sys_batch_window_start,
            low_floor_streak=self._low_floor_streak,
            low_floor_pending_count=len(self._low_floor_pending_audio),
            low_floor_pending_elapsed=self._low_floor_pending_elapsed,
            loss=loss_snapshot,
        )

    def _pending(self) -> list[Future[str | None]]:
        """Snapshot of in-flight futures for a teardown worker to ``.result()``
        on. app.py origin: ``_switch_input_device`` 2140.
        2479."""
        return list(self._batch_futures)

    def _drop_pending(self, futures: list[Future[str | None]] | None = None) -> None:
        """Destructive clear of in-flight batch tracking. ``_switch_input_device``
        ONLY — callers that only need a snapshot use ``pending()``.
        finding #6).

        app.py origin: ``_switch_input_device``'s ``_done``/``_err`` (2171-2172,
        2191-2192) — both unconditionally ``.clear()`` ``_batch_futures``/
        ``_batch_meta`` and (verified against current code, NOT ``_mic_future``/
        ``_sys_future``). *futures* is accepted for call-site symmetry with the
        pre-drain snapshot the caller already waited on via ``pending()``, but
        the clear itself is always total, matching the unconditional
        ``.clear()`` calls — not a selective removal.
        """
        del futures  # accepted for symmetry with pending(); clear is total.
        self._jobs.clear()

    @staticmethod
    def _monotonic() -> float:
        """Clock seam shared by breaker and bounded timing diagnostics."""
        return time.monotonic()

    def _sample_rate(self) -> int:
        cfg = self._bindings.cfg
        return int(getattr(cfg, "SAMPLE_RATE", 16000) or 16000)

    def _admit_breaker_probe(self) -> bool:
        """Return True when this submission may run as the half-open probe."""
        now = self._monotonic()

        def on_open() -> None:
            self._bindings.on_warning(
                "Transcription unavailable — audio is still recording. "
                "Retrying automatically."
            )
            if self._bindings.on_status is not None:
                self._bindings.on_status("Transcription unavailable", error=True)

        return self._breaker_policy.admit(
            now,
            self._bindings.transcriber.consecutive_failures,
            on_open=on_open,
        )

    def _settle_breaker_probe(self) -> None:
        """Close the breaker on a successful probe, or back off and stay open."""
        transcriber = self._bindings.transcriber
        self._breaker_policy.settle(
            self._monotonic(),
            getattr(transcriber, "consecutive_failures", 0),
            on_restored=lambda: (
                self._bindings.on_status("Transcription restored")
                if self._bindings.on_status is not None
                else None
            ),
        )

    def _run_batch(
        self,
        token: int,
        source: str,
        is_probe: bool,
        queued_at: float,
        audio,
        elapsed: int,
    ):
        """Worker entry point: tag the call with its submit-time generation.

        The transcriber fires its result callbacks from inside
        ``transcribe_batch`` on this thread, so the token has to be reachable
        from those callbacks without changing the shared transcriber contract.
        A thread local is exact here and stays correct if the executor ever
        grows past one worker.
        """
        self._result_token.value = token
        try:
            queue_wait = max(0.0, self._monotonic() - queued_at)
            if queue_wait >= _SLOW_STT_QUEUE:
                log.warning(
                    "Slow STT FIFO queue wait: source=%s wait=%.3fs",
                    source,
                    queue_wait,
                )
            return self._bindings.transcriber.transcribe_batch(
                audio, elapsed, source=source
            )
        finally:
            self._result_token.value = None
            if is_probe:
                self._settle_breaker_probe()

    def _accepts_result(self) -> bool:
        """False when this result belongs to a superseded session/generation."""
        if self._ignore_batch_results:
            return False
        token = getattr(self._result_token, "value", None)
        return token is None or token == self._generation_value

    def _advance_generation(self) -> int:
        """Fence every in-flight submission; later results are refused."""
        self._generation_value += 1
        return self._generation_value

    def _reap_source_future(self, source: str) -> bool:
        """Reap the per-source future and promote queued pause work.

        app.py origin: ``_reap_source_future`` (1336-1356), verbatim.
        """
        queue = self._mic_queue if source == "mic" else self._sys_queue
        while True:
            future = self._mic_future if source == "mic" else self._sys_future
            if future is None:
                if not queue:
                    return True
                future = queue.pop(0)
                if source == "mic":
                    self._mic_future = future
                else:
                    self._sys_future = future
            if not future.done():
                return False
            try:
                future.result(timeout=0)
            except Exception as exc:
                log.exception("Batch worker failed (%s)", source)
                self._bindings.on_warning(f"Batch transcription failed: {exc}")
            if source == "mic":
                self._mic_future = None
            else:
                self._sys_future = None
            # Also remove from the shared set used by shutdown.
            self._jobs.discard(future)

    # ------------------------------------------------------------------
    # Final flush / shutdown wait
    # ------------------------------------------------------------------

    def _flush_final(
        self,
        mic: AudioRecorder | None,
        sys_cap: SystemAudioCapture | None,
        *,
        include_ui: bool = True,
    ) -> None:
        """Drain and transcribe remaining audio via the executor.

        app.py origin: ``_flush_final_batch`` (1455-1518).

        All calls go through the single-worker executor so MLX Metal
        inference always runs on the same OS thread — calling
        transcribe_batch() directly on the calling thread causes a Metal
        thread-local-state SIGSEGV (PM-12). Both flushes use
        ``emit_callback=False`` and emit synchronously here (the event loop is
        tearing down at quit, so the async ``on_batch_result`` callback path is
        unavailable). The mic buffer is emitted as-is: echo is cancelled
        upstream at the signal level (AEC3, ``scarecrow.aec_capture``), so
        there is no transcript-level suppression to run at any boundary.
        """
        transcriber = self._bindings.transcriber
        if transcriber is None:
            return

        executor = self._ensure_executor()

        # Flush mic.
        #
        # A1.3 (2026-08-01): deliberately NOT run through
        # _mic_abs_floor_gate_helper, unlike pause_drain/
        # _boundary_drain_unconditional/_boundary_drain_checked — mirrors
        # B1.3's identical exemption for the sys flush just below, and for
        # the SAME two reasons, verified fresh for mic rather than assumed:
        # (1) this is the shutdown-only tail — its one real caller is
        # __main__.py's ``finally`` block via ``app.cleanup_after_exit()``
        # (default ``include_ui=False``), invoked AFTER ``_deferred_quit``
        # has already called ``self.exit()`` on the SAME Textual app
        # instance that owns this mic recorder — i.e. by the time this
        # runs, the app is unmounted and ``on_status`` -> ``_set_status``
        # -> ``_sync_info_bar`` early-returns on ``not self.is_mounted``,
        # so gating here would increment the counter and log.debug but
        # never reach the user — exactly the silent-loss INV-6 gap this
        # task exists to close, not a fix. There IS a second, mounted-app
        # code path in principle — ``ScarecrowApp._stop_recording()`` calls
        # ``cleanup_after_exit(include_ui=True)`` directly, which would flow
        # through this method while the app is still live — but it is
        # confirmed unreachable in current production code: no key binding,
        # no other call site references it anywhere in scarecrow/ (grepped
        # 2026-08-01), it is exercised only by tests calling it directly.
        # The old ``_deferred_quit`` code path that used to call it was
        # replaced (see the comment at _deferred_quit, ~line 4006-4011) with
        # a bare ``self.exit()`` specifically to stop blocking the Textual
        # event loop. So the unmount premise holds for every reachable
        # production path today; if ``_stop_recording`` is ever wired back
        # to a live action, this exemption must be re-checked. (2) A
        # false-suppress here is also permanent (last chance, no next poll
        # tick), unlike the other three gated sites where a suppressed/busy
        # buffer just waits for the next drain. Both reasons are independent
        # of WHICH source is being flushed (mic and sys share this exact
        # call — see below), so the sys-side reasoning carries over
        # unchanged; kept on plain ``drain_buffer()`` (not
        # ``drain_buffer_with_energies()``) since there is no gate to
        # feed chunk_energies to here.
        if mic is not None:
            audio = mic.drain_buffer()
            # A low-floor streak mid-accumulation at shutdown must not be
            # silently lost (bug-hunter review 2026-07-24, Finding 2) —
            # merge it into whatever mic.drain_buffer() returns, same
            # mechanic as every other flush site. See
            # _take_low_floor_pending().
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, pending_elapsed = pending
                audio = (
                    np.concatenate([pending_audio, audio])
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
                batch_elapsed = pending_elapsed
            else:
                batch_elapsed = self._batch_window_start
            if audio is not None and len(audio) > 0:
                self._observe_submission("mic", audio, batch_elapsed)
                try:
                    fn = functools.partial(
                        transcriber.transcribe_batch,
                        emit_callback=False,
                        max_retries=0,
                    )
                    text = executor.submit(fn, audio, batch_elapsed).result(timeout=30)
                except Exception as exc:
                    log.exception("Final mic batch transcription failed")
                    if include_ui:
                        self._bindings.on_error(
                            f"Final batch transcription failed: {exc}"
                        )
                    text = None
                if text:
                    self._bindings.on_transcript(
                        text, batch_elapsed, include_ui=include_ui
                    )

        # Flush sys audio.
        #
        # B1.3 (2026-08-01): deliberately NOT run through _sys_gate_helper,
        # unlike pause_drain/_boundary_drain_unconditional/
        # _boundary_drain_checked. This is the shutdown-only tail: its one
        # real caller is __main__.py's ``finally`` block, which calls
        # ``app.cleanup_after_exit()`` (default ``include_ui=False``) AFTER
        # ``_deferred_quit`` has already called ``self.exit()`` — i.e. the
        # Textual app is unmounted by the time this runs. ``on_status`` ->
        # ``ScarecrowApp._set_status`` -> ``_sync_info_bar`` early-returns
        # on ``not self.is_mounted``, so at this call site the gate's
        # on_status surfacing is inert: the counter would increment and
        # log.debug would fire, but nothing reaches the user — exactly the
        # silent-loss INV-6 gap this task exists to close, not a fix. A
        # false-suppress here is also permanent (last chance, no next
        # tick), unlike the other three sites where a busy/false-suppressed
        # buffer just waits for the next poll. Matches the plan's own
        # "shutdown may be exempt" note (CR-5/CV-6/PM-6).
        if sys_cap is not None:
            sys_audio = sys_cap.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                sys_elapsed = self._sys_batch_window_start
                self._observe_submission("sys", sys_audio, sys_elapsed)
                try:
                    fn = functools.partial(
                        transcriber.transcribe_batch,
                        source="sys",
                        emit_callback=False,
                        max_retries=0,
                    )
                    text = executor.submit(fn, sys_audio, sys_elapsed).result(
                        timeout=30
                    )
                except Exception as exc:
                    log.exception("Final sys batch transcription failed")
                    if include_ui:
                        self._bindings.on_error(
                            f"Final sys batch transcription failed: {exc}"
                        )
                    text = None
                if text:
                    self._bindings.on_transcript(
                        text, sys_elapsed, include_ui=include_ui, source="sys"
                    )

    def _wait_for_workers(self) -> tuple[bool, list[tuple[str, str, int]]]:
        """app.py origin: ``_wait_for_batch_workers`` (1520-1546).

        Uses the ``self._elapsed`` fallback default — see the extraction
        report; this coordinator has no notion of "current elapsed" outside
        a call argument, so the fallback default is ``0`` instead."""
        timed_out = False
        captured: list[tuple[str, str, int]] = []
        deadline = self._monotonic() + self._WORKER_DRAIN_TIMEOUT
        futures = self._jobs.ordered_futures()
        for future in futures:
            source, elapsed = self._batch_meta.get(future, ("mic", 0))
            remaining = max(0.0, deadline - self._monotonic())
            try:
                result = future.result(timeout=remaining)
                if result:
                    captured.append((result, source, elapsed))
            except FuturesTimeoutError:
                timed_out = True
                log.warning(
                    "Batch worker did not finish within 10s during shutdown; "
                    "proceeding without it."
                )
            except Exception:
                log.exception("Batch worker raised during shutdown")
        self._jobs.clear()
        if timed_out:
            self._ignore_batch_results = True
            # The abandoned worker is still running and will still call back.
            self._advance_generation()
            # Do NOT shutdown/recreate the executor. shutdown(wait=False) leaves
            # the old thread alive doing MLX Metal work; the next
            # _ensure_executor() creates a NEW thread, and two threads
            # hitting the Metal Device singleton concurrently causes SIGSEGV.
            # We simply abandon the timed-out future and keep the executor alive.
        return not timed_out, captured

    # ------------------------------------------------------------------
    # State toggles
    # ------------------------------------------------------------------

    def _set_ignore_results(self, value: bool) -> None:
        """app.py origin: ``_ignore_batch_results`` discard-path setter
        (``cleanup_after_exit`` 3001, ``_cleanup_flush_audio`` 3283,
        ``_wait_for_batch_workers``'s timeout branch 1540).

        Both edges advance the generation (contract §3.4). Arming the fence
        must strand the work already in flight; RE-arming it at the next
        session start must strand it too, which the boolean alone could not
        do — that is the defect this fixes, and it is fixed here rather than
        at the call site so app.py inherits it unchanged.
        """
        self._ignore_batch_results = value
        # Queued pause-boundary jobs are already represented in the shared
        # future set, which discard/shutdown will reap or fence. Drop their
        # source-queue references at the generation boundary so they cannot
        # be promoted into a later capture or keep has_inflight() true.
        self._mic_queue.clear()
        self._sys_queue.clear()
        self._advance_generation()

    def _reset_windows(self, elapsed: int) -> None:
        """app.py origin: ``_finalize_rotation._done`` (889-890) and
        ``_sync_audio_devices_if_stale``'s ``_done`` (2404-2405) — both reset
        both window starts to the segment/refresh boundary's elapsed time.

        Also FLUSHES any in-progress low-floor rescue streak (mic-only —
        see ``_soft_drain_mic``) via ``_flush_low_floor_boundary()``:
        stale pre-boundary low-floor audio must not bleed across a
        segment rotation, but it also must not be silently discarded if
        it can be submitted instead (bug-hunter review 2026-07-24,
        Finding 1)."""
        self._flush_low_floor_boundary()
        self._window_policy.reset(elapsed)

    def _reset_mic_window(self, elapsed: int) -> None:
        """Reset ONLY the mic window-start to *elapsed*; sys is untouched.

        app.py origin: ``_switch_input_device``'s ``_done`` (2140-ish,
        currently 1692) — unlike ``reset_windows()``, this boundary is
        mic-only (a device switch never touches the sys capture path).

        Also FLUSHES any in-progress low-floor rescue streak via
        ``_flush_low_floor_boundary()``: stale pre-boundary low-floor
        audio must not bleed across a device switch, but it also must not
        be silently discarded if it can be submitted instead (bug-hunter
        review 2026-07-24, Finding 1)."""
        self._flush_low_floor_boundary()
        self._window_policy.reset_mic(elapsed)

    def _swap_window(self, source: str, elapsed: int) -> int:
        """Read-swap *source*'s window-start to *elapsed*; return the OLD value.

        For ``source`` in ``{"mic", "sys"}``. app.py origin: the
        read-swap-submit sequence at ``action_mute_mic`` (1497-1498) /
        ``action_mute_sys`` (1527-1528) — read the current window-start,
        overwrite it with *elapsed*, then hand the OLD value to the caller to
        key its boundary-drain submit."""
        return self._window_policy.swap(source, elapsed)

    def _shutdown(self, *, wait: bool = True, grace_seconds: float = 10.0) -> None:
        """Shut down the batch executor.

        Serves both call shapes: ``_cleanup_shutdown_executor``'s
        (3315-3336) blocking, bounded-grace-period version (``wait=True``)
        and ``on_unmount``'s (3627-3630) fire-and-forget version
        (``wait=False`` — no grace thread; the process is exiting
        regardless).
        """
        if self._executor is None:
            return
        if wait:
            done = threading.Event()
            executor = self._executor

            def _do_shutdown() -> None:
                executor.shutdown(wait=True, cancel_futures=True)
                done.set()

            t = threading.Thread(target=_do_shutdown, daemon=True)
            t.start()
            if not done.wait(timeout=grace_seconds):
                log.warning(
                    "Batch executor did not shut down within %g s; "
                    "proceeding with cleanup",
                    grace_seconds,
                )
        else:
            self._executor.shutdown(wait=False, cancel_futures=True)
        self._executor = None
        self._mic_queue.clear()
        self._sys_queue.clear()

    def _record_loss(self, bucket: str, samples: int = 0) -> None:
        """Record daemon-reported loss without exposing the mutable ledger."""
        self._loss.record(bucket, samples, sample_rate=self._sample_rate())

    def _on_result(self, text: str, elapsed: int, *, source: str = "mic") -> None:
        """Dispatch a source-tagged transcriber callback."""
        if source == "sys":
            self._on_sys_batch_result(text, elapsed)
        else:
            self._on_batch_result(text, elapsed)

    def _mute_boundary(self, source: str, recorder, elapsed: int) -> None:
        """Drain and submit/discard one source at a mute boundary."""
        self._reap()
        if recorder is None:
            return
        if self._has_pending():
            recorder.drain_buffer()
            if source == "mic":
                self._discard_low_floor_pending()
            return
        audio = recorder.drain_buffer()
        if source == "mic":
            merged = self._merge_low_floor_pending(audio)
            if merged is None:
                return
            audio, batch_elapsed = merged
        else:
            if audio is None or len(audio) == 0:
                return
            batch_elapsed = self._swap_window("sys", elapsed)
        if source == "mic":
            self._swap_window("mic", elapsed)
        self._submit(source, audio, batch_elapsed)

    def _device_rebuild_boundary(
        self, source: str, elapsed: int, recorder=None
    ) -> None:
        """Drain/drop/reset state at a device rebuild boundary."""
        if source == "sys" and recorder is not None:
            self._drain_sys_before_teardown(recorder, elapsed)
        self._drop_pending()
        if source == "mic":
            self._reset_mic_window(elapsed)

    def _shutdown_flush(self, mic, sys_cap, *, include_ui: bool = False) -> bool:
        """Fence, wait, and flush final audio as one teardown operation."""
        self._set_ignore_results(True)
        finished, captured = self._wait_for_workers()
        for text, source, elapsed in captured:
            self._bindings.on_transcript(
                text, elapsed, include_ui=include_ui, source=source
            )
        if finished:
            self._flush_final(mic, sys_cap, include_ui=include_ui)
        return finished

    # ------------------------------------------------------------------
    # Transcriber result callbacks (bound into TranscriberBindings by
    # app.py's _bind_callbacks)
    # ------------------------------------------------------------------

    def _on_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_batch_result`` (1255-1266).

        Mic bleed is cancelled upstream at the signal level (AEC3, see
        ``scarecrow.aec_capture``), so there is no transcript-level echo
        suppression here — the mic result is emitted as-is."""
        if not self._accepts_result():
            log.debug("Dropping late/stale mic batch result")
            self._loss.record("stale_drops", sample_rate=self._sample_rate())
            return
        started = self._monotonic()
        try:
            self._bindings.post_to_ui(
                functools.partial(self._bindings.on_transcript, source="mic"),
                text,
                elapsed,
            )
        finally:
            delivery = max(0.0, self._monotonic() - started)
            if delivery >= _SLOW_RESULT_DELIVERY:
                log.warning(
                    "Slow STT result delivery: source=mic duration=%.3fs",
                    delivery,
                )

    def _on_sys_batch_result(self, text: str, elapsed: int) -> None:
        """app.py origin: ``_on_sys_batch_result`` (1268-1280)."""
        if not self._accepts_result():
            log.debug("Dropping late/stale sys batch result")
            self._loss.record("stale_drops", sample_rate=self._sample_rate())
            return
        started = self._monotonic()
        try:
            self._bindings.post_to_ui(
                functools.partial(self._bindings.on_transcript, source="sys"),
                text,
                elapsed,
            )
        finally:
            delivery = max(0.0, self._monotonic() - started)
            if delivery >= _SLOW_RESULT_DELIVERY:
                log.warning(
                    "Slow STT result delivery: source=sys duration=%.3fs",
                    delivery,
                )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _ensure_executor(self) -> ThreadPoolExecutor:
        """app.py origin: ``_ensure_batch_executor`` (1315-1334)."""
        if self._executor is None:
            # Single worker ensures all MLX/Metal inference runs on the same OS
            # thread. The Metal backend has thread-local state; calling generate()
            # from multiple threads — even serially with a lock — causes a SIGSEGV.
            #
            # This single-worker FIFO also gives submission order == completion
            # order (== display order): for a given window the sys transcript
            # line lands before the mic line via the sys-before-mic .submit()
            # ordering in boundary_drain and pause_drain. If max_workers is ever
            # raised above 1, that guarantee breaks and those call sites need an
            # explicit wait/chain
            # instead of a bare reorder.
            self._jobs.ensure_executor()
        return self._executor

    def _warn_rotation_guard(self, site: str) -> None:
        """CV-2 tripwire fired: a teardown worker owns the recorders right
        now and this drain entry point was invoked anyway. Not expected in
        normal operation (app.py's own ``_rotation_pending`` checks are the
        primary gate) — this is a backstop, so it's surfaced loudly."""
        log.warning("Batch drain refused — rotation in progress (%s)", site)
        self._bindings.on_warning("Batch drain skipped — rotation in progress")


__all__ = [
    "BatchCoordinatorBindings",
    "BatchJobLedger",
    "BatchLossLedger",
    "BatchLossSnapshot",
    "BatchSnapshot",
    "_BatchCoordinatorCore",
]
