"""One admitted batch deadline and truthful future/delivery/executor proof."""

from __future__ import annotations

import math
import threading
from concurrent.futures import TimeoutError as FuturesTimeoutError

from scarecrow.transcript_words import split_transcription

from .models import BatchTerminalError, BatchTerminalOutcome, BatchTerminalResources
from .state import log
from .turn_clock import BatchTurn


class _TerminalMixin:
    """Own terminal admission without creating another inference executor."""

    def _init_terminal(self) -> None:
        self._terminal_lock = threading.Lock()
        self._terminal_thread = None
        self._delivery_condition = threading.Condition(self._jobs.lock)
        self._terminal_requested = False
        self._terminal_outcome = None
        self._terminal_resources = None
        self._terminal_producers = ()
        self._terminal_final_jobs = []
        self._deliveries_inflight = 0
        self._delivery_errors = []
        self._live_sink_errors = {}

    def _guard_terminal_mutation(self) -> None:
        if self._jobs.terminal_error is not None:
            raise self._jobs.terminal_error
        if self._terminal_requested:
            raise RuntimeError("Batch terminal ownership is fenced")

    def _cache_terminal_failure(self, outcome):
        """Freeze one failure for the leader, waiters and all mutation guards."""
        with self._delivery_condition:
            if self._jobs.terminal_error is None:
                self._terminal_requested = self._ignore_batch_results = True
                self._terminal_outcome = outcome
                self._jobs.terminal_error = BatchTerminalError(outcome)
            self._delivery_condition.notify_all()
            return self._jobs.terminal_error

    def _record_pending_stt_gap(self, source, elapsed, spans) -> None:
        """Persist the exact archived range of a worker that missed Stop."""
        if spans is None or not getattr(spans, "spans", None):
            return
        samples = sum(getattr(span, "sample_count", 0) or 0 for span in spans.spans)
        rate = getattr(spans.spans[0].context, "sample_rate", 0)
        if samples > 0 and rate > 0:
            self._dropped.record(
                source,
                elapsed,
                samples,
                rate,
                "pending_stt",
                span_map=spans,
                bounds="audio",
            )

    def _freeze_terminal_resources(self):
        jobs = self._jobs
        futures = jobs.ordered_futures()
        for future in (
            *jobs.current.values(),
            *jobs.queues["mic"],
            *jobs.queues["sys"],
        ):
            if future is not None and future not in futures:
                futures.append(future)
        return BatchTerminalResources(
            jobs,
            self._spans,
            jobs.executor,
            tuple(futures),
            tuple(jobs.meta.items()),
            tuple(jobs.current.items()),
            tuple((source, tuple(queue)) for source, queue in jobs.queues.items()),
            tuple(jobs.spans.items()),
            self._terminal_producers,
        )

    def _terminate(self, mic, sys_cap, *, deadline, flush=True, include_ui=False):
        """Close one frozen graph or retain it with a permanent failed receipt."""
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)
        ):
            raise ValueError("Batch terminate requires a finite absolute deadline")
        with self._delivery_condition:
            if self._jobs.terminal_error is not None:
                raise self._jobs.terminal_error
            if self._terminal_outcome is not None:
                return self._terminal_outcome
        if not self._terminal_lock.acquire(
            timeout=max(0.0, deadline - self._monotonic())
        ):
            with self._delivery_condition:
                if self._terminal_resources is None:
                    self._terminal_resources = self._freeze_terminal_resources()
                error = self._cache_terminal_failure(
                    BatchTerminalOutcome(
                        deadline_exceeded=True,
                        errors=(
                            RuntimeError("Batch terminal operation remains in flight"),
                        ),
                        resources=self._terminal_resources,
                        already_published=tuple(self._jobs.published.values()),
                        final_jobs=tuple(self._terminal_final_jobs),
                        shutdown_thread=self._jobs.shutdown_thread,
                    )
                )
            raise error
        try:
            if self._terminal_outcome is not None:
                if not self._terminal_outcome.ok:
                    raise self._jobs.terminal_error
                return self._terminal_outcome
            with self._delivery_condition:
                self._terminal_requested = self._ignore_batch_results = True
                self._terminal_thread = threading.current_thread()
                self._generation_value += 1
                self._terminal_producers = (mic, sys_cap)
                self._terminal_resources = self._freeze_terminal_resources()
            outcome = self._finish_terminal(mic, sys_cap, deadline, flush, include_ui)
            with self._delivery_condition:
                if self._jobs.terminal_error is not None:
                    raise self._jobs.terminal_error
                if not outcome.ok:
                    raise self._cache_terminal_failure(outcome)
                self._terminal_outcome = outcome
                return outcome
        finally:
            self._terminal_thread = None
            self._terminal_lock.release()

    def _finish_terminal(self, mic, sys_cap, deadline, flush, include_ui):
        errors, staged = [], []
        published = []
        resources = self._terminal_resources
        with self._delivery_condition:
            while self._deliveries_inflight and self._monotonic() < deadline:
                self._delivery_condition.wait(
                    timeout=max(0.0, deadline - self._monotonic())
                )
            deliveries_done = self._deliveries_inflight == 0
            errors.extend(self._delivery_errors)
            published.extend(self._jobs.published.values())
            live_sink_errors = dict(getattr(self, "_live_sink_errors", {}))
        for msg, count in live_sink_errors.items():
            if count > 1:
                log.warning("Live turn sink failure summary: %s (x%d)", msg, count)
        completed = True
        for future in resources.futures:
            source, elapsed = self._jobs.meta.get(future, ("mic", 0))
            try:
                text, words = split_transcription(
                    future.result(timeout=max(0.0, deadline - self._monotonic()))
                )
                token = self._jobs.job_tokens.get(future)
                if text and token not in self._jobs.published:
                    staged.append(
                        BatchTurn(
                            source,
                            text,
                            elapsed,
                            self._jobs.spans.get(future),
                            self._jobs.pcm.get(future),
                            words=words,
                        )
                    )
            except BaseException as exc:
                errors.append(exc)
                if isinstance(exc, FuturesTimeoutError):
                    self._record_pending_stt_gap(
                        source, elapsed, self._jobs.spans.get(future)
                    )
                completed = completed and future.done()
        tails_done = not flush
        if (
            flush
            and completed
            and deliveries_done
            and not errors
            and self._monotonic() < deadline
        ):
            drained = 0
            try:
                if self._bindings.transcriber is None and (
                    mic is not None or sys_cap is not None
                ):
                    raise RuntimeError("Final batch transcriber unavailable")
                executor = (
                    self._jobs.ensure_executor()
                    if self._bindings.transcriber is not None
                    else None
                )
                for source, cap in (("mic", mic), ("sys", sys_cap)):
                    if self._monotonic() >= deadline:
                        tails_done = False
                        break
                    job = self._make_final_job(executor, source, cap)
                    drained += 1
                    tails_done = drained == 2
                    if job is None:
                        continue
                    self._terminal_final_jobs.append(job)
                    future, source, elapsed, spans = job
                    text, words = split_transcription(
                        future.result(timeout=max(0.0, deadline - self._monotonic()))
                    )
                    if text:
                        staged.append(
                            BatchTurn(
                                source,
                                text,
                                elapsed,
                                spans,
                                self._jobs.pcm.get(future),
                                words=words,
                            )
                        )
            except BaseException as exc:
                errors.append(exc)
                if isinstance(exc, FuturesTimeoutError):
                    for future, source, elapsed, spans in self._terminal_final_jobs:
                        if not future.done():
                            self._record_pending_stt_gap(source, elapsed, spans)
                completed = completed and all(
                    job[0].done() for job in self._terminal_final_jobs
                )
        executor_done = self._executor is None
        if not executor_done:
            try:
                thread = self._jobs.begin_shutdown(cancel_futures=False)
                thread.join(timeout=max(0.0, deadline - self._monotonic()))
                executor_done = (
                    not thread.is_alive() and self._jobs.shutdown_error is None
                )
                if self._jobs.shutdown_error is not None:
                    errors.append(self._jobs.shutdown_error)
            except BaseException as exc:
                errors.append(exc)
                executor_done = False
        expired = self._monotonic() > deadline
        if self._jobs.terminal_error is not None:
            return self._terminal_outcome
        if (
            completed
            and tails_done
            and deliveries_done
            and executor_done
            and not errors
            and not expired
        ):
            for turn in staged:
                try:
                    if self._jobs.terminal_error is not None:
                        return self._terminal_outcome
                    # A failed live publication may follow a successful file write.
                    if turn.words is None:
                        self._bindings.on_transcript(
                            turn.text,
                            turn.elapsed,
                            include_ui=include_ui,
                            source=turn.source,
                        )
                    else:
                        self._bindings.on_transcript(
                            turn.text,
                            turn.elapsed,
                            include_ui=include_ui,
                            source=turn.source,
                            words=turn.words,
                        )
                    published.append(turn)
                    if self._jobs.terminal_error is not None:
                        return self._terminal_outcome
                    self._publish_turn(
                        turn.source,
                        turn.text,
                        turn.elapsed,
                        turn.span_map,
                        strict=True,
                        pcm=turn.pcm,
                        words=turn.words,
                    )
                except BaseException as exc:
                    errors.append(exc)
                    break
                if self._monotonic() > deadline:
                    expired = True
                    break
        outcome = BatchTerminalOutcome(
            completed,
            tails_done,
            executor_done,
            deliveries_done,
            expired,
            tuple(errors),
            tuple(published),
            resources,
            tuple(self._terminal_final_jobs),
            self._jobs.shutdown_thread,
        )
        if outcome.ok:
            with self._jobs.lock:
                if self._jobs.terminal_error is not None:
                    return self._terminal_outcome
                self._jobs.retire_executor()
                self._jobs.clear()
                self._jobs.current = {"mic": None, "sys": None}
                self._terminal_final_jobs.clear()
        return outcome
