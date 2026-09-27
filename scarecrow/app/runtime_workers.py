"""
Off-loop teardown worker, discard-resource plumbing, and RuntimeCoordinator callback
binding.
"""

from __future__ import annotations

import contextlib

from textual import work
from textual.worker import get_current_worker

from scarecrow.transcriber import TranscriberBindings

from . import state
from .state import _format_elapsed


class RuntimeWorkersMixin:
    """
    Off-loop teardown worker, discard-resource plumbing, and RuntimeCoordinator callback
    binding.
    """

    @work(thread=True)
    def _run_teardown_off_loop(
        self,
        blocking_fn,
        on_complete,
        *,
        on_error=None,
        discard=None,
        on_cancel=None,
        label="",
    ):
        """Run a BLOCKING teardown callable off the event loop, then marshal the
        result back to the loop.

        ``blocking_fn()`` runs in a worker thread — it may ONLY do blocking
        hardware/thread work (``.stop()``/``.join``, ``Future.result``,
        ``sd._terminate``/``_initialize``, aggregate rebuilds,
        ``AudioRecorder(...).start()``) and must NOT read/write ``self.*`` UI
        state or reactives. Its return value is passed to ``on_complete``,
        which runs ON THE LOOP and does all state/UI mutation. ``on_error(exc)``
        also runs on the loop.

        ``discard`` (A.1b): if the worker is cancelled (``worker.is_cancelled``,
        e.g. quit's ``cancel_all()`` fired while ``blocking_fn`` was running),
        ``on_complete`` never runs and the freshly built resource would
        otherwise leak (an abandoned ``AudioRecorder``'s daemon writer thread
        truncates its WAV — INV-1). ``discard(result)`` runs INLINE, still in
        this worker thread — never via ``call_from_thread``, since a
        cancellation this late in shutdown may find the event loop already
        gone. ``on_cancel`` is an optional off-loop notification for callers
        that opened a structured transition marker before dispatch; it runs
        after discard, or when the blocking body raises during cancellation.
        Best-effort: exceptions are logged, never raised.
        """
        worker = get_current_worker()

        def _notify_cancelled() -> None:
            if on_cancel is not None:
                try:
                    on_cancel()
                except Exception:
                    state.log.exception(
                        "Off-loop teardown %r cancellation hook failed", label
                    )

        try:
            result = blocking_fn()
        except Exception as exc:  # funnel to on_error on the loop
            state.log.exception("Off-loop teardown %r failed", label)
            if worker.is_cancelled:
                _notify_cancelled()
            elif on_error is not None:
                self.call_from_thread(on_error, exc)
            return
        if worker.is_cancelled:
            try:
                if discard is not None:
                    discard(result)
            except Exception:
                state.log.exception(
                    "Off-loop teardown %r discard-on-cancel failed", label
                )
            finally:
                _notify_cancelled()
            return
        self.call_from_thread(on_complete, result)

    def _discard_off_loop(self, discard_fn, *, label: str = "") -> None:
        """Dispatch a resource-discard teardown off the event loop (A.1b).

        Used from a ``_done`` callback's OWN generation-staleness branch
        (which runs ON THE LOOP, via ``call_from_thread``, unlike
        ``_run_teardown_off_loop``'s ``worker.is_cancelled`` branch which is
        already off-loop). ``discard_fn`` does blocking ``.stop()`` work, so
        it must not run inline here — but this is running ON the loop, so it
        also must not block waiting for a marshal-back. ``run_worker(...,
        thread=True)`` fires it in a plain worker thread with no on-complete
        marshal at all, satisfying "MUST NOT use call_from_thread" even
        during quit (when the loop may be torn down before the thread runs).
        """
        self.run_worker(
            discard_fn, thread=True, exit_on_error=False, group=f"discard-{label}"
        )

    def _discard_resources(self, *resources) -> None:
        """Best-effort ``.stop()`` on each non-None built-but-not-installed
        resource (A.1b).

        Shared by every dispatch site's ``discard`` closure — an
        ``AudioRecorder``/``SystemAudioCapture``/``EchoCancelledCapture``
        built by a worker but never installed (worker cancelled mid-flight,
        or state moved on before ``_done`` ran) still owns a live PortAudio
        stream and, for the two recorder types, a ``daemon=True`` writer
        thread — left running, an abandoned recorder's WAV is truncated
        (INV-1). Guarded by ``_shutdown_lock`` — the SAME lock
        ``cleanup_after_exit`` holds — so a concurrent discard-quit cleanup
        and a worker discard can't double-free the same recorder (CR-3);
        the lock is an ``RLock`` so nested acquisition (e.g. discard firing
        while ``cleanup_after_exit`` already holds it on this thread) is
        safe. CoreAudio aggregates are intentionally NOT torn down here —
        they're built "private" and OS-reclaimed on process exit.
        """
        with self._shutdown_lock:
            for resource in resources:
                if resource is None:
                    continue
                with contextlib.suppress(Exception):
                    resource.stop()

    def _bind_callbacks(self) -> None:
        if self._transcriber is not None:
            self._transcriber.bind(
                TranscriberBindings(
                    on_batch_result=lambda text, elapsed: self._batch.on_result(
                        text, elapsed, source="mic"
                    ),
                    on_sys_batch_result=lambda text, elapsed: self._batch.on_result(
                        text, elapsed, source="sys"
                    ),
                    on_error=self._on_transcriber_error,
                    on_busy=self._on_daemon_busy,
                )
            )

    def _on_transcriber_error(self, source: str, message: str) -> None:
        self._post_to_ui(self._show_error, f"{source}: {message}")

    def _on_daemon_busy(self, source: str) -> None:
        """Daemon backpressure skip (PM-3). Runs on the batch-transcribe
        worker thread — marshal to the loop like every other transcriber
        callback (INV-3). Not a failure, but must stay visible (INV-6)
        rather than disappear as an indistinguishable silent tick."""
        self._post_to_ui(self._record_daemon_busy, source)

    def _record_daemon_busy(self, source: str) -> None:
        self._daemon_busy_count += 1
        state.log.debug(
            "Daemon busy tick recorded (source=%s, total=%d)",
            source,
            self._daemon_busy_count,
        )
        self._sync_info_bar()

    def _transcript_divider(self, elapsed: int, path) -> str:
        ts = _format_elapsed(elapsed)
        return f"── {ts} · {path} ──"
