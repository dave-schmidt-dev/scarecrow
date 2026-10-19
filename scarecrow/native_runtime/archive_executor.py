"""Owned bounded daemon workers for archive commands."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future
from queue import Empty, Full, Queue

log = logging.getLogger("scarecrow.native_runtime.recording_documents")


class ArchiveExecutor:
    """Owned bounded daemon workers; terminal queued commands still get outcomes."""

    def __init__(self, max_workers: int) -> None:
        self._queue = Queue(maxsize=16)
        self._stopping = threading.Event()
        self._admission_lock = threading.Lock()
        self._threads = [
            threading.Thread(
                target=self._run, daemon=True, name=f"scarecrow-archive-{i}"
            )
            for i in range(max_workers)
        ]
        for worker in self._threads:
            worker.start()

    def submit(self, callback) -> Future:
        with self._admission_lock:
            if self._stopping.is_set():
                raise RuntimeError("archive executor is shutting down")
            future = Future()
            try:
                self._queue.put_nowait((callback, future))
            except Full as exc:
                raise RuntimeError("archive executor queue full") from exc
        return future

    def _run(self) -> None:
        while True:
            try:
                callback, future = self._queue.get(timeout=0.05)
            except Empty:
                if self._stopping.is_set():
                    return
                continue
            try:
                future.set_result(callback())
            except Exception as exc:
                future.set_exception(exc)

    def shutdown(self, wait_timeout: float) -> None:
        with self._admission_lock:
            self._stopping.set()
        deadline = time.monotonic() + max(0.0, wait_timeout)
        for worker in self._threads:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if any(worker.is_alive() for worker in self._threads):
            log.warning("Archive drain deadline reached; reconcile in-flight outcomes")
