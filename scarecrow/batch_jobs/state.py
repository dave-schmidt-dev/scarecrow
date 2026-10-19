"""
Executor/future ledger (BatchJobLedger) plus the module logger and slow-operation
diagnostic thresholds shared by the coordinator's shutdown and callback mixins.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor


class BatchJobLedger:
    """Own the temporary executor/future graph behind ``BatchCoordinator``."""

    def __init__(self) -> None:
        self.executor: ThreadPoolExecutor | None = None
        self.futures: set[Future] = set()
        self.meta: dict[Future, tuple[str, int]] = {}
        self.current: dict[str, Future | None] = {"mic": None, "sys": None}
        self.queues: dict[str, list[Future]] = {"mic": [], "sys": []}
        self.spans: dict[Future, object] = {}
        self.job_tokens: dict[Future, object] = {}
        # Detection PCM tail per job, so flush and terminal turns carry it too.
        self.pcm: dict[Future, object] = {}
        self.published: dict[object, object] = {}
        self.lock = threading.RLock()
        self.shutdown_thread: threading.Thread | None = None
        self.shutdown_error: BaseException | None = None
        self.terminal_error: BaseException | None = None

    def _guard_mutation(self) -> None:
        if self.terminal_error is not None:
            raise self.terminal_error

    def ensure_executor(self) -> ThreadPoolExecutor:
        with self.lock:
            self._guard_mutation()
            if self.shutdown_thread is not None:
                raise RuntimeError(
                    "Batch executor shutdown retains unresolved ownership"
                )
            if self.executor is None:
                self.executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="batch-transcribe",
                )
            return self.executor

    def track(
        self,
        future: Future,
        source: str,
        elapsed: int,
        spans=None,
        token=None,
        *,
        pcm=None,
    ) -> None:
        with self.lock:
            self._guard_mutation()
            self.futures.add(future)
            self.meta[future] = (source, elapsed)
            self.spans[future] = spans
            self.pcm[future] = pcm
            if token is not None:
                self.job_tokens[future] = token

    def source_future(self, source: str) -> Future | None:
        return self.current[source]

    def discard(self, future: Future) -> None:
        with self.lock:
            self._guard_mutation()
            self.futures.discard(future)
            self.meta.pop(future, None)
            self.spans.pop(future, None)
            self.pcm.pop(future, None)
            token = self.job_tokens.pop(future, None)
            self.published.pop(token, None)

    def clear(self) -> None:
        with self.lock:
            self._guard_mutation()
            self.futures.clear()
            self.meta.clear()
            self.queues["mic"].clear()
            self.queues["sys"].clear()
            self.spans.clear()
            self.pcm.clear()
            self.job_tokens.clear()
            self.published.clear()

    def close(self, *, wait: bool, cancel_futures: bool = True) -> None:
        self._guard_mutation()
        thread = self.begin_shutdown(cancel_futures=cancel_futures)
        if thread is not None and wait:
            thread.join()
        if thread is None or not thread.is_alive():
            if self.shutdown_error is not None:
                raise self.shutdown_error
            self.retire_executor()

    def begin_shutdown(self, *, cancel_futures: bool = True):
        """Start exactly one owned helper; success proves the executor joined."""
        with self.lock:
            self._guard_mutation()
            if self.executor is None:
                return None
            if self.shutdown_thread is None:
                executor = self.executor

                def close():
                    try:
                        executor.shutdown(wait=True, cancel_futures=cancel_futures)
                    except BaseException as exc:
                        self.shutdown_error = exc

                self.shutdown_thread = threading.Thread(
                    target=close, name="batch-shutdown", daemon=True
                )
                self.shutdown_thread.start()
            return self.shutdown_thread

    def retire_executor(self) -> None:
        """Drop executor ownership only after its actual helper has terminated."""
        with self.lock:
            self._guard_mutation()
            thread = self.shutdown_thread
            if thread is not None and (thread.is_alive() or self.shutdown_error):
                raise RuntimeError("Batch executor termination is unproven")
            self.executor = self.shutdown_thread = None
            self.queues["mic"].clear()
            self.queues["sys"].clear()

    def ordered_futures(self) -> list[Future]:
        futures = list(self.meta)
        futures.extend(f for f in self.futures if f not in self.meta)
        futures.sort(key=lambda future: self.meta.get(future, ("mic", 0))[1])
        return futures

    def snapshot(self) -> Iterable[Future]:
        return tuple(self.futures)


log = logging.getLogger("scarecrow.batch_jobs")

_SLOW_CAPTURE_SUBMIT = 1.0
_SLOW_STT_QUEUE = 0.5
_SLOW_RESULT_DELIVERY = 0.25
