"""Bounded live scheduling on top of the shared 3.2 voice inference supervisor.

This module owns no child process, adapter or model: ``get_supervisor`` returns
the one shared ``VoiceInferenceSupervisor`` (created lazily, on the scheduler
thread, never in a capture callback). The scheduler adds only what live work
needs: a bounded backlog, a deadline counted from the offer (a job that waits
behind an excerpt job is dropped, never sent late), cancel, crash recovery
visibility and an honest status. Every failure becomes an ``unavailable``
result; nothing blocks capture and nothing falls back silently.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from scarecrow.live_diarization_ipc import (
    REJECT_BACKLOG,
    REJECT_CALLBACK,
    REJECT_ENVIRONMENT,
    REJECT_STOPPED,
    REJECT_UNDECLARED,
    Decision,
    IPCError,
    LiveJob,
    in_capture_callback,
    validate_job,
)
from scarecrow.voice_inference_protocol import ERR_CANCELLED, ERR_DEADLINE, JOB_LIVE
from scarecrow.voice_inference_supervisor import (
    QueueFullError,
    VoiceInferenceSupervisor,
)

log = logging.getLogger(__name__)
TERMINAL = frozenset({"done", "failed", "cancelled"})
INFERENCE_UNAVAILABLE = "inference_unavailable"


@dataclass(frozen=True)
class LiveResult:
    """Terminal outcome of one live job; ``vector`` only when ``status=="done"``."""

    job: LiveJob
    status: str  # done | unavailable
    reason: str = ""
    vector: tuple[float, ...] | None = None
    recovered: bool = False
    waited_s: float = 0.0


@dataclass
class _Entry:
    job: LiveJob
    queued_at: float
    deadline_at: float
    sup_job: str | None = None
    cancelled: bool = False
    cancel_sent: bool = False
    timed_out: bool = False


class LiveDiarizationScheduler:
    """Queue/deadline/cancel/recovery for live jobs; never infers in-process."""

    def __init__(
        self,
        get_supervisor: Callable[[], VoiceInferenceSupervisor],
        on_result: Callable[[LiveResult], None],
        *,
        max_backlog: int = 8,
        deadline_s: float = 5.0,
        max_inflight: int = 1,
        device: str = "cpu",
        poll_s: float = 0.02,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get, self._on_result = get_supervisor, on_result
        self.max_backlog, self.deadline_s = max_backlog, deadline_s
        self.max_inflight, self.device = max_inflight, device
        self._poll, self._clock = poll_s, clock
        self._cond = threading.Condition()
        self._queue: deque[_Entry] = deque()
        self._inflight: list[_Entry] = []
        self._stopping = False
        self._counts = dict.fromkeys(
            (
                "offered",
                "done",
                "dropped",
                "expired",
                "failed",
                "cancelled",
                "recovered",
            ),
            0,
        )
        self._last_failure: str | None = None
        self._spawns = 0
        self._thread = threading.Thread(
            target=self._run, name="live-diarization", daemon=True
        )
        self._thread.start()

    # -- capture-safe API: bounded enqueue only ----------------------------
    def offer(self, job: LiveJob) -> Decision:
        """Enqueue without loading, inferring or waiting; refusal is explicit."""
        try:
            validate_job(job)
        except IPCError:
            return Decision(False, REJECT_UNDECLARED)
        with self._cond:
            if self._stopping:
                return Decision(False, REJECT_STOPPED)
            if len(self._queue) + len(self._inflight) >= self.max_backlog:
                self._counts["dropped"] += 1
                self._last_failure = REJECT_BACKLOG
                return Decision(False, REJECT_BACKLOG)
            now = self._clock()
            self._queue.append(_Entry(job, now, now + self.deadline_s))
            self._counts["offered"] += 1
            self._cond.notify_all()
        return Decision(True)

    def cancel(self, turn_id: str) -> bool:
        """Cancel a queued or running live job for ``turn_id``."""
        hit = False
        with self._cond:
            for entry in [*self._queue, *self._inflight]:
                if entry.job.turn_id == turn_id and not entry.cancelled:
                    entry.cancelled, hit = True, True
            self._cond.notify_all()
        return hit

    def status(self) -> dict:
        """Visible backlog, device and failure state; a short lock only."""
        with self._cond:
            failed = self._last_failure is not None
            return {
                "state": "stopped"
                if self._stopping
                else "degraded"
                if failed
                else "busy"
                if self._queue or self._inflight
                else "idle",
                "backlog": len(self._queue),
                "inflight": len(self._inflight),
                "max_backlog": self.max_backlog,
                "deadline_s": self.deadline_s,
                "device": self.device,
                "last_failure": self._last_failure,
                "child_spawns": self._spawns,
                **self._counts,
            }

    # -- refused entry points ----------------------------------------------
    def run_blocking(self, job: LiveJob, timeout: float) -> Decision:
        """Offer and wait for idle; refused on a capture callback thread."""
        if in_capture_callback():
            return Decision(False, REJECT_CALLBACK)
        decision = self.offer(job)
        if decision.accepted:
            self.wait_idle(timeout)
        return decision

    def wait_idle(self, timeout: float) -> bool:
        """Wait (bounded) until nothing is queued or running."""
        if in_capture_callback():
            return False
        end = self._clock() + timeout
        with self._cond:
            while self._queue or self._inflight:
                left = end - self._clock()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.05))
        return True

    def change_environment(self, _mapping: dict) -> Decision:
        """Parent environment and network policy never change for inference."""
        return Decision(False, REJECT_ENVIRONMENT)

    def terminate_owned(self, timeout: float = 5.0) -> bool:
        """Refuse new work, cancel every owned job and wait until all are terminal.

        The shared child keeps serving other jobs; only live work ends here.
        """
        with self._cond:
            self._stopping = True
            for entry in [*self._queue, *self._inflight]:
                entry.cancelled = True
            self._cond.notify_all()
        end = self._clock() + timeout
        with self._cond:
            while self._queue or self._inflight:
                left = end - self._clock()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.05))
        return True

    def stop(self, timeout: float = 5.0) -> bool:
        """Terminate owned work and join the scheduler thread."""
        ok = self.terminate_owned(timeout)
        self._thread.join(timeout=timeout)
        return ok and not self._thread.is_alive()

    # -- scheduler thread --------------------------------------------------
    def _deliver(self, entry: _Entry, status: str, reason: str = "", **extra) -> None:
        waited = max(self._clock() - entry.queued_at, 0.0)
        with self._cond:
            if status == "done":
                self._counts["done"] += 1
                self._last_failure = None
            else:
                key = {ERR_DEADLINE: "expired", ERR_CANCELLED: "cancelled"}.get(
                    reason, "failed"
                )
                self._counts[key] += 1
                if key == "failed":
                    self._last_failure = reason
        try:
            self._on_result(
                LiveResult(entry.job, status, reason, waited_s=waited, **extra)
            )
        except Exception:
            log.exception("live diarization result consumer failed")
        with self._cond:
            if entry in self._inflight:
                self._inflight.remove(entry)
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._stopping and not self._queue and not self._inflight:
                    return
                now = self._clock()
                dead = [e for e in self._queue if e.cancelled or now >= e.deadline_at]
                for entry in dead:
                    self._queue.remove(entry)
                launch = []
                while (
                    self._queue
                    and len(self._inflight) + len(launch) < self.max_inflight
                ):
                    launch.append(self._queue.popleft())
                self._inflight.extend(launch)
                running = [e for e in self._inflight if e.sup_job is not None]
            for entry in dead:
                reason = ERR_CANCELLED if entry.cancelled else ERR_DEADLINE
                self._deliver(entry, "unavailable", reason)
            for entry in launch:
                self._launch(entry)
            for entry in running:
                self._poll_running(entry)
            with self._cond:
                self._cond.wait(self._poll)

    def _launch(self, entry: _Entry) -> None:
        try:
            sup = self._get()
            entry.sup_job = sup.submit(entry.job.pcm, kind=JOB_LIVE)
            self._spawns = sup.spawns
        except QueueFullError:
            with self._cond:  # shared queue busy: retry until the deadline
                self._inflight.remove(entry)
                self._queue.appendleft(entry)
        except Exception as exc:
            log.warning("live inference unavailable: %s", type(exc).__name__)
            self._deliver(entry, "unavailable", INFERENCE_UNAVAILABLE)

    def _poll_running(self, entry: _Entry) -> None:
        sup = None
        try:
            sup = self._get()
            self._spawns = sup.spawns
            job = sup.job(entry.sup_job or "")
        except Exception as exc:  # never let a lookup failure kill this thread
            log.warning("live inference poll failed: %s", type(exc).__name__)
            if sup is not None and entry.sup_job:
                with contextlib.suppress(Exception):
                    sup.cancel(entry.sup_job)
            self._deliver(entry, "unavailable", INFERENCE_UNAVAILABLE)
            return
        if job is None:
            self._deliver(entry, "unavailable", INFERENCE_UNAVAILABLE)
        elif job.state in TERMINAL:
            self._finish(entry, job)
        elif not entry.cancel_sent and (
            entry.cancelled or self._clock() >= entry.deadline_at
        ):
            entry.cancel_sent, entry.timed_out = True, not entry.cancelled
            try:
                sup.cancel(job.job_id)
            except Exception as exc:  # the job still ends; keep this thread alive
                log.warning("live inference cancel failed: %s", type(exc).__name__)

    def _finish(self, entry: _Entry, job) -> None:
        if job.state == "done" and job.vector:
            with self._cond:
                self._counts["recovered"] += job.attempts > 1
            self._deliver(
                entry,
                "done",
                vector=tuple(job.vector),
                recovered=job.attempts > 1,
            )
            return
        reason = job.error or ERR_CANCELLED
        if entry.timed_out:
            reason = ERR_DEADLINE
        self._deliver(entry, "unavailable", reason)
