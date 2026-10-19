"""
The coordinator engine: lifecycle plus the hottest submit/reap/generation-fencing path,
composed from its mixins and BatchDrainPolicyMixin.
"""

from __future__ import annotations

import functools
import inspect
import math
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import ClassVar

import numpy as np

from scarecrow.batch_policy import (
    BatchCircuitBreakerPolicy,
    BatchDrainPolicyMixin,
    BatchGatePolicy,
    BatchWindowPolicy,
)

from .bookkeeping import _BookkeepingMixin
from .callbacks import _CallbacksMixin
from .dropped_intervals import DroppedIntervalLog
from .models import (
    BatchCoordinatorBindings,
    BatchLossLedger,
)
from .properties import _CoordinatorPropertiesMixin
from .shutdown import _ShutdownMixin
from .span_ledger import SpanLedger
from .state import (
    _SLOW_CAPTURE_SUBMIT,
    _SLOW_STT_QUEUE,
    BatchJobLedger,
    log,
)
from .terminal import _TerminalMixin
from .turn_clock import detection_pcm, freeze_job_spans

# Shared by the slow-capture WARNING (whose original fields stay first, in
# order) and the per-submit DEBUG line, so one parser reads both. ``nan`` means
# no previous poll or no recorded window advance.
_SUBMIT_FIELDS = (
    "source=%s window_elapsed=%d live_elapsed=%d capture_to_submit=%.3fs "
    "audio_seconds=%.3f poll_to_submit=%.3f poll_gap=%.3f held_s=%.3f "
    "prev_drain_kind=%s"
)


class _BatchCoordinatorCore(
    _CoordinatorPropertiesMixin,
    _BookkeepingMixin,
    _ShutdownMixin,
    _CallbacksMixin,
    _TerminalMixin,
    BatchDrainPolicyMixin,
):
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
        self._init_terminal()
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
        self._dropped = DroppedIntervalLog()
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
        # Frozen span maps for drained buffers, resolved at submit (span_ledger).
        self._spans = SpanLedger()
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
        self._prev_poll_started_at: float | None = None
        # Per source: (poll clock, drain kind) of the last window-stamp advance,
        # including drains that submit nothing. Diagnostics only.
        self._window_marks: dict[str, tuple[float, str]] = {}
        # The mark that set a low-floor streak's window start, so its eventual
        # submit is timed from that start rather than its last streak drain.
        self._low_floor_pending_mark: tuple[float, str] | None = None

    def _note_live_elapsed(self, elapsed: int) -> None:
        """Stamp the current VAD poll for text-free submission diagnostics."""
        self._live_elapsed = elapsed
        self._prev_poll_started_at = self._poll_started_at
        self._poll_started_at = self._monotonic()

    def _mark_window_advance(self, source: str, kind: str) -> None:
        """Record when (poll clock) and why *source*'s window stamp last moved."""
        started = self._poll_started_at
        self._window_marks[source] = (math.nan if started is None else started, kind)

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
        audio_seconds = len(audio) / max(1, self._sample_rate())
        capture_to_submit = 0.0
        if self._poll_started_at is not None and live_elapsed is not None:
            # Wall time from the window's capture stamp to submission includes
            # the window's own audio length (the audio cannot be submitted
            # before it has all been recorded). Subtract it so the metric is
            # the buffering delay beyond that, which is what the warning means.
            capture_to_submit = max(
                0.0,
                submitted_at
                - (self._poll_started_at - max(0.0, float(live_elapsed - elapsed)))
                - audio_seconds,
            )
        # Float timings that the whole-second capture_to_submit cannot give:
        # poll_to_submit is this poll's own latency, poll_gap the interval since
        # the previous poll, and held_s the wall time since this source's window
        # stamp last advanced (by prev_drain_kind), so held_s - audio_seconds is
        # the buffering delay without the integer elapsed term.
        started, previous = self._poll_started_at, self._prev_poll_started_at
        mark_at, prev_kind = self._window_marks.get(source, (math.nan, "none"))
        fields = (
            source,
            elapsed,
            live_elapsed if live_elapsed is not None else elapsed,
            capture_to_submit,
            audio_seconds,
            math.nan if started is None else submitted_at - started,
            math.nan if started is None or previous is None else started - previous,
            submitted_at - mark_at,
            prev_kind,
        )
        if capture_to_submit >= _SLOW_CAPTURE_SUBMIT:
            log.warning(
                "Slow capture buffering before STT submit: " + _SUBMIT_FIELDS, *fields
            )
        log.debug("capture_submit " + _SUBMIT_FIELDS, *fields)
        observer = self._bindings.on_submit
        if observer is None:
            return
        try:
            observer(source, audio, elapsed)
        except Exception:
            log.exception("Batch submission observer failed for %s", source)

    def _submit(self, source: str, audio, elapsed: int, span_map=None) -> bool:
        """Atomically admit a live job or reject a terminal ownership fence."""
        with self._jobs.lock:
            self._guard_terminal_mutation()
            try:
                return self._submit_admitted(source, audio, elapsed, span_map)
            finally:
                # Every caller advanced the stamp first, admitted or not.
                self._mark_window_advance(source, "submit")

    def _submit_admitted(self, source: str, audio, elapsed: int, span_map=None) -> bool:
        """app.py origin: ``_submit_batch_transcription`` (1358-1394), verbatim.

        *span_map* (a ``FrozenSpanMap`` from the recorder drain) is frozen
        with the job before it is queued; absent, the job carries an explicit
        unknown map, never positions derived from *elapsed*.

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
                self._record_drop("breaker_skips", source, audio, elapsed)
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
            self._record_drop("unavailable_drops", source, audio, elapsed)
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
            self._record_drop("inflight_skips", source, audio, elapsed)
            if self._bindings.on_busy is not None:
                self._bindings.on_busy(source)
            return False
        if self._allow_busy_submit:
            # Reap a completed prior job before replacing its per-source
            # reference; leave a still-running job tracked in the shared set.
            self._reap_source_future(source)

        if span_map is None:
            span_map = self._spans.take(audio)
        frozen_spans = freeze_job_spans(span_map, len(audio), self._sample_rate())
        self._observe_submission(source, audio, elapsed)

        queued_at = self._monotonic()
        job_token = object()
        fn = functools.partial(
            self._run_batch,
            self._generation_value,
            source,
            is_probe,
            queued_at,
            frozen_spans,
            job_token,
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
        self._jobs.track(
            future,
            source,
            elapsed,
            frozen_spans,
            job_token,
            pcm=detection_pcm(audio, self._sample_rate()),
        )
        return True

    def _reap(self) -> None:
        with self._jobs.lock:
            self._guard_terminal_mutation()
            self._reap_admitted()

    def _reap_admitted(self) -> None:
        """app.py origin: ``_reap_batch_futures`` (1301-1313), verbatim."""
        self._guard_terminal_mutation()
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
        for future in self._batch_futures - alive:
            self._jobs.discard(future)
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

    def _transcribe_kwargs(self) -> dict[str, bool]:
        """Job kwargs enabling word timings when the transcriber supports it.

        Duck-typed test transcribers predate ``with_tokens``; only pass the
        kwarg when the callable explicitly declares it, so the legacy
        ``transcribe_batch(audio, elapsed, source=...)`` contract keeps
        working for every existing double.
        """
        method = getattr(self._bindings.transcriber, "transcribe_batch", None)
        if method is None:
            return {}
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return {}
        return {"with_tokens": True} if "with_tokens" in parameters else {}

    def _run_batch(
        self,
        token: int,
        source: str,
        is_probe: bool,
        queued_at: float,
        spans,
        job_token,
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
        self._result_token.spans = spans
        self._result_token.job_token = job_token
        self._result_token.pcm = detection_pcm(audio, self._sample_rate())
        self._result_token.window = (source, elapsed)
        try:
            queue_wait = max(0.0, self._monotonic() - queued_at)
            if queue_wait >= _SLOW_STT_QUEUE:
                log.warning(
                    "Slow STT FIFO queue wait: source=%s wait=%.3fs",
                    source,
                    queue_wait,
                )
            return self._bindings.transcriber.transcribe_batch(
                audio, elapsed, source=source, **self._transcribe_kwargs()
            )
        finally:
            self._result_token.value = None
            self._result_token.spans = None
            self._result_token.job_token = None
            self._result_token.pcm = None
            self._result_token.window = None
            if is_probe:
                self._settle_breaker_probe()

    def _accepts_result(self) -> bool:
        """False when this result belongs to a superseded session/generation."""
        if self._ignore_batch_results or self._terminal_requested:
            return False
        token = getattr(self._result_token, "value", None)
        return token is None or token == self._generation_value

    def _advance_generation(self) -> int:
        """Fence every in-flight submission; later results are refused."""
        self._guard_terminal_mutation()
        self._generation_value += 1
        return self._generation_value

    def _reap_source_future(self, source: str) -> bool:
        """Reap the per-source future and promote queued pause work.

        app.py origin: ``_reap_source_future`` (1336-1356), verbatim.
        """
        self._guard_terminal_mutation()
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
    # Private helpers
    # ------------------------------------------------------------------

    def _ensure_executor(self) -> ThreadPoolExecutor:
        """app.py origin: ``_ensure_batch_executor`` (1315-1334)."""
        self._guard_terminal_mutation()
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
