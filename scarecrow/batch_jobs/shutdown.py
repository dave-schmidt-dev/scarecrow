"""Final-flush and executor-shutdown orchestration."""

from __future__ import annotations

import functools
import threading
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import TYPE_CHECKING

import numpy as np

from scarecrow.source_span_buffer import SourceDrain

from .state import log
from .turn_clock import freeze_job_spans

if TYPE_CHECKING:
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture


class _ShutdownMixin:
    """Final-flush and executor-shutdown orchestration."""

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
        # unchanged. There is no gate to feed chunk_energies to here; the
        # span-aware drain is used only so the turn keeps its real span map.
        if mic is not None:
            audio = self._final_drain(mic)
            # A low-floor streak mid-accumulation at shutdown must not be
            # silently lost (bug-hunter review 2026-07-24, Finding 2) —
            # merge it into whatever mic.drain_buffer() returns, same
            # mechanic as every other flush site. See
            # _take_low_floor_pending().
            pending = self._take_low_floor_pending()
            if pending is not None:
                pending_audio, pending_elapsed = pending
                audio = (
                    self._spans.concat([pending_audio, audio], self._sample_rate())
                    if audio is not None and len(audio) > 0
                    else pending_audio
                )
                batch_elapsed = pending_elapsed
            else:
                batch_elapsed = self._batch_window_start
            if audio is not None and len(audio) > 0:
                mic_spans = self._spans.take(audio)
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
                    self._publish_turn(
                        "mic",
                        text,
                        batch_elapsed,
                        freeze_job_spans(mic_spans, len(audio), self._sample_rate()),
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
            sys_audio = self._final_drain(sys_cap)
            if sys_audio is not None and len(sys_audio) > 0:
                sys_spans = self._spans.take(sys_audio)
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
                    self._publish_turn(
                        "sys",
                        text,
                        sys_elapsed,
                        freeze_job_spans(
                            sys_spans, len(sys_audio), self._sample_rate()
                        ),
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
