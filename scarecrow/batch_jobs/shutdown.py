"""Final-flush and executor-shutdown orchestration."""

from __future__ import annotations

import functools
import threading
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import TYPE_CHECKING

import numpy as np

from scarecrow.source_span_buffer import SourceDrain
from scarecrow.transcript_words import split_transcription

from .state import log
from .turn_clock import BatchTurn, detection_pcm, freeze_job_spans

if TYPE_CHECKING:
    pass


class _ShutdownMixin:
    """Final-flush and executor-shutdown orchestration."""

    # ------------------------------------------------------------------
    # Final flush / shutdown wait
    # ------------------------------------------------------------------

    def _make_final_job(self, executor, source, cap):
        """Reuse the final drain, rescue, span and single-worker inference path."""
        with self._jobs.lock:
            self._jobs._guard_mutation()
            if (
                self._terminal_requested
                and self._terminal_thread is not threading.current_thread()
            ):
                self._guard_terminal_mutation()
        if cap is None or self._bindings.transcriber is None:
            return None
        audio = self._final_drain(cap)
        elapsed = (
            self._batch_window_start
            if source == "mic"
            else self._sys_batch_window_start
        )
        if source == "mic":
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, elapsed = pending
                audio = (
                    self._spans.concat([pending_audio, audio], self._sample_rate())
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
        if audio is None or len(audio) == 0:
            return None
        spans = freeze_job_spans(
            self._spans.take(audio), len(audio), self._sample_rate()
        )
        self._observe_submission(source, audio, elapsed)
        kwargs = {"emit_callback": False, "max_retries": 0}
        if source == "sys":
            kwargs["source"] = source
        kwargs.update(self._transcribe_kwargs())
        fn = functools.partial(self._bindings.transcriber.transcribe_batch, **kwargs)
        with self._jobs.lock:
            self._jobs._guard_mutation()
            future = executor.submit(
                self._run_final_tail, fn, source, audio, elapsed, spans
            )
            self._jobs.track(
                future,
                source,
                elapsed,
                spans,
                pcm=detection_pcm(audio, self._sample_rate()),
            )
        return future, source, elapsed, spans

    def _run_final_tail(self, fn, source: str, audio, elapsed: int, spans=None):
        """Worker entry for a tail job: locate any loss it reports (R8)."""
        self._result_token.window = (source, elapsed)
        self._result_token.spans = spans
        try:
            return fn(audio, elapsed)
        finally:
            self._result_token.window = None
            self._result_token.spans = None

    def _emit_final_turn(self, turn, *, include_ui, strict=False):
        """Persist text once before publishing its matching frozen span map."""
        if turn.words is None:
            self._bindings.on_transcript(
                turn.text, turn.elapsed, include_ui=include_ui, source=turn.source
            )
        else:
            self._bindings.on_transcript(
                turn.text,
                turn.elapsed,
                include_ui=include_ui,
                source=turn.source,
                words=turn.words,
            )
        self._publish_turn(
            turn.source,
            turn.text,
            turn.elapsed,
            turn.span_map,
            strict=strict,
            pcm=turn.pcm,
            words=turn.words,
        )

    def _flush_final(self, mic, sys_cap, *, include_ui=True) -> None:
        """Keep the legacy final-flush API on the common tail inference path."""
        self._guard_terminal_mutation()
        if self._bindings.transcriber is None:
            return
        executor = self._ensure_executor()
        for source, cap in (("mic", mic), ("sys", sys_cap)):
            try:
                job = self._make_final_job(executor, source, cap)
                if job is None:
                    continue
                future, source, elapsed, spans = job
                text, words = split_transcription(future.result(timeout=30))
            except Exception as exc:
                log.exception("Final %s batch transcription failed", source)
                if include_ui:
                    self._bindings.on_error(f"Final batch transcription failed: {exc}")
                continue
            if text:
                self._emit_final_turn(
                    BatchTurn(
                        source,
                        text,
                        elapsed,
                        spans,
                        self._jobs.pcm.get(future),
                        words=words,
                    ),
                    include_ui=include_ui,
                )

    def _final_drain(self, cap) -> np.ndarray | None:
        """Flush-all drain that registers the source's real span map, if any.

        Captures without a span-aware drain (or returning a non-drain) fall
        back to plain ``drain_buffer()``; their turn is explicit-unknown.
        """
        drain = getattr(cap, "drain_buffer_with_spans", None)
        if callable(drain):
            result = drain()
            if result is None:
                return None
            if isinstance(result, SourceDrain):
                return self._spans.unpack(result)[0]
        return cap.drain_buffer()

    def _wait_for_workers(self) -> tuple[bool, list[BatchTurn]]:
        """app.py origin: ``_wait_for_batch_workers`` (1520-1546).

        Uses the ``self._elapsed`` fallback default — see the extraction
        report; this coordinator has no notion of "current elapsed" outside
        a call argument, so the fallback default is ``0`` instead."""
        self._guard_terminal_mutation()
        timed_out = False
        captured: list[BatchTurn] = []
        deadline = self._monotonic() + self._WORKER_DRAIN_TIMEOUT
        futures = self._jobs.ordered_futures()
        for future in futures:
            source, elapsed = self._batch_meta.get(future, ("mic", 0))
            remaining = max(0.0, deadline - self._monotonic())
            try:
                text, words = split_transcription(future.result(timeout=remaining))
                if text:
                    # Keep the job's frozen span map so the turn can publish
                    # its durable archive row (TURN-MAP-MISSING).
                    captured.append(
                        BatchTurn(
                            source,
                            text,
                            elapsed,
                            self._jobs.spans.get(future),
                            self._jobs.pcm.get(future),
                            words=words,
                        )
                    )
            except FuturesTimeoutError:
                timed_out = True
                log.warning(
                    "Batch worker did not finish within 10s during shutdown; "
                    "proceeding without it."
                )
            except Exception:
                log.exception("Batch worker raised during shutdown")
        with self._jobs.lock:
            self._guard_terminal_mutation()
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
        with self._jobs.lock:
            self._guard_terminal_mutation()
            self._set_ignore_results_admitted(value)

    def _set_ignore_results_admitted(self, value: bool) -> None:
        """app.py origin: ``_ignore_batch_results`` discard-path setter
        (``cleanup_after_exit`` 3001, ``_cleanup_flush_audio`` 3283,
        ``_wait_for_batch_workers``'s timeout branch 1540).

        Both edges advance the generation (contract §3.4). Arming the fence
        must strand the work already in flight; RE-arming it at the next
        session start must strand it too, which the boolean alone could not
        do — that is the defect this fixes, and it is fixed here rather than
        at the call site so app.py inherits it unchanged.
        """
        self._guard_terminal_mutation()
        self._ignore_batch_results = value
        # Queued pause-boundary jobs are already represented in the shared
        # future set, which discard/shutdown will reap or fence. Drop their
        # source-queue references at the generation boundary so they cannot
        # be promoted into a later capture or keep has_inflight() true.
        self._mic_queue.clear()
        self._sys_queue.clear()
        self._advance_generation()

    def _shutdown(self, *, wait=True, grace_seconds=10.0) -> None:
        """Preserve legacy returns while retaining an unjoined executor/helper."""
        self._guard_terminal_mutation()
        thread = self._jobs.begin_shutdown()
        if thread is None:
            return
        if wait:
            thread.join(timeout=max(0.0, grace_seconds))
        if thread.is_alive():
            log.warning("Batch executor shutdown remains in flight")
            return
        if self._jobs.shutdown_error is not None:
            raise self._jobs.shutdown_error
        with self._jobs.lock:
            self._guard_terminal_mutation()
            self._jobs.retire_executor()
            self._jobs.clear()

    def _shutdown_flush(self, mic, sys_cap, *, include_ui: bool = False) -> bool:
        """Fence, wait, and flush final audio as one teardown operation."""
        self._set_ignore_results(True)
        finished, captured = self._wait_for_workers()
        for turn in captured:
            # Persist and publish together: a persisted turn without its span
            # map leaves the archive turn journal incomplete for strict readers.
            self._emit_final_turn(turn, include_ui=include_ui)
        if finished:
            self._flush_final(mic, sys_cap, include_ui=include_ui)
        return finished
