"""Admission and single-flight scheduling for the existing live summary runtime.

This mixin preserves the scheduler's current triggers, STT/detector yielding,
suspension accounting and generation fences. It never selects or applies a
benchmark candidate policy; the canonical baseline constants remain unchanged.
"""

from __future__ import annotations

import logging
import signal
import threading

from scarecrow.live_summary_lifecycle import (
    DROP_RESUME_FAILED,
    DROP_SUSPEND_ABANDONED,
)

log = logging.getLogger("scarecrow.live_summary")


class LiveSummarySchedulingMixin:
    """Share the existing admission/refresh mechanism without changing policy."""

    def _busy(self) -> bool:
        if self._detector is not None:
            try:
                if self._detector.busy():
                    return True
            except Exception:
                log.debug("Live summary detector probe failed", exc_info=True)
        if self._transcriber is not None:
            try:
                return self._transcriber.pending_batches() > 0
            except Exception:
                log.debug("Live summary transcriber probe failed", exc_info=True)
        return False

    def _poll_admission(self) -> None:
        with self._lock:
            self._poll_admission_locked()

    def _poll_admission_locked(self) -> None:
        with self._lock:
            child = self._child
            in_flight = self._in_flight
            stopped = self._child_stopped
            stopped_since = self._stopped_since
            abandoned = self._abandoned_current
            generation, session_dir = self._generation, self._session_dir
        if child is None or session_dir is None:
            return
        if not in_flight:
            # A child stopped while idle is resumed once STT and detection are
            # quiet, so its idle stop never counts against the next refresh.
            if stopped and not self._busy():
                self._resume(child, stopped_since)
            return
        expired = (
            stopped
            and stopped_since is not None
            and (self._clock() - stopped_since > self._suspend_limit)
        )
        if stopped:
            if expired and not abandoned:
                with self._lock:
                    self.abandoned += 1
                    self._abandoned_generation = generation
                    self._abandoned_current = True
                    job_kind = self._job_kind
                log.warning(
                    "Live summary refresh suspended over %.1fs; abandoned",
                    self._suspend_limit,
                )
                # Resuming would let the abandoned generation compete with STT,
                # so the child is killed; the next refresh spawns a fresh one.
                self._set_activity(None)
                self._drop_child(child, reason=DROP_SUSPEND_ABANDONED, kind=job_kind)
            elif not self._busy():
                self._resume(child, stopped_since)
        elif self._busy() and not abandoned:
            with self._lock:
                if self._child is child and self._signal(child.pid, signal.SIGSTOP):
                    self._child_stopped, self._stopped_since = True, self._clock()
                    self._set_activity("yielding")

    def _resume(self, child, stopped_since: float | None) -> None:
        """Resume and bank suspension only after the child accepted SIGCONT."""
        with self._lock:
            if self._child is not child or self._stopped_since != stopped_since:
                return
            if not self._signal(child.pid, signal.SIGCONT):
                self._set_activity(None)
                self._drop_child(child, reason=DROP_RESUME_FAILED, kind=self._job_kind)
                return
            if stopped_since is not None:
                self._suspended_total += self._clock() - stopped_since
            self._child_stopped, self._stopped_since = False, None
            if self._in_flight:
                self._set_activity(self._activity_resume_phase)

    def _suspended_now(self) -> float:
        """Banked suspended seconds plus any open suspension (lock held)."""
        open_stop = self._stopped_since
        return self._suspended_total + (
            self._clock() - open_stop if open_stop is not None else 0.0
        )

    def _signal(self, pid: int, sig: int) -> bool:
        try:
            self._signal_fn(pid, sig)
            return True
        except Exception:
            log.debug("Live summary signal %s to %s failed", sig, pid, exc_info=True)
            return False

    def _trigger_ready(self) -> bool:
        with self._lock:
            if not self._projection_ready:
                return False
            if self._child_failed:
                return self._annotation_dirty
            stored = self._stored_state
            pending = bool(self._pending_lines)
            if stored is None and not pending and not self._annotation_dirty:
                return False
            if self._clock() < self._next_allowed:
                return False
            if (
                pending
                and "summary" not in self._unavailable_kinds
                and (
                    self._pending_words >= self._word_trigger
                    or self._clock() - self._last_refresh >= self._refresh_interval
                )
            ):
                return True
            return self._annotation_dirty

    def _maybe_start_refresh(self) -> None:
        self._agenda_reconcile()
        with self._lock:
            self._format_reconcile()
            if self._in_flight:
                return
            candidate = self._format_candidate()
            summary_due = self._trigger_ready()
            if candidate is not None and (self._format_slot or not summary_due):
                if not self._busy():
                    self._start_format(candidate)
                elif (
                    self._activity is None
                    or self._activity["reason"] != "transcript_punctuation"
                ):
                    self._set_activity("yielding", reason="transcript_punctuation")
                return
            if self._agenda_slot or not summary_due:
                agenda_job = self._agenda_candidate()
                if agenda_job is not None:
                    if not self._busy():
                        self._start_agenda(agenda_job)
                    elif (
                        self._activity is None
                        or self._activity["reason"] != "new_conversation"
                    ):
                        self._set_activity("yielding", reason="new_conversation")
                    return
            if not summary_due:
                return
            reason = (
                "updated_notes_tasks" if self._annotation_dirty else "new_conversation"
            )
            if self._busy():
                if self._activity is None or self._activity["reason"] != reason:
                    self._set_activity("yielding", reason=reason)
                return
            self._in_flight = True
            self._job_kind = "summary"
            self._job_id += 1
            self._generation += 1
            generation = self._generation
            self._set_activity("preparing", reason=reason)
        worker = threading.Thread(
            target=self._execute_refresh, args=(generation,), daemon=True
        )
        with self._lock:
            self._worker = worker
        worker.start()

    def _execute_refresh(self, generation: int) -> None:
        from scarecrow.live_summary import DUTY_FACTOR

        with self._lock:
            if not self._valid_generation(generation):
                return
            started, suspended = self._clock(), self._suspended_now()
        try:
            self._refresh_once(generation)
        except Exception:
            log.warning("Live summary refresh failed", exc_info=True)
        finally:
            with self._lock:
                ended = self._clock()
                active = (ended - started) - (self._suspended_now() - suspended)
                if self._generation == generation:
                    self._format_slot = True
                    self._agenda_slot = True
                    self._job_kind = None
                    self._next_allowed = max(
                        self._next_allowed, ended + DUTY_FACTOR * max(0.0, active)
                    )
                    self._set_activity(None)
                    self._in_flight = False
                    self._abandoned_current = False
                    self._abandoned_generation = 0
