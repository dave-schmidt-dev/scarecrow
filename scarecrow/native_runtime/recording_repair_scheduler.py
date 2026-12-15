"""Background repair for stale recordings with saved speech gaps."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scarecrow.capture_executor.gap_recovery import (
    _recovery_progress_signature,
    is_saved_gap_capture,
    saved_stt_gap_recovery_sessions,
)
from scarecrow.runtime_protocol import RuntimeState
from scarecrow.session import read_active_marker, session_is_live
from scarecrow.transcription_models import is_not_ready_reason


@dataclass(frozen=True, slots=True)
class _Candidate:
    """One exact stale owner snapshot selected for repair."""

    name: str
    marker: dict


@dataclass
class _CompletionSignal:
    """The matching runtime callback outcome for one post-processing start."""

    event: threading.Event
    success: bool | None = None

    @classmethod
    def create(cls) -> _CompletionSignal:
        """Make a signal that can be set before the waiter starts."""
        return cls(threading.Event())

    def notify(self, success: bool) -> None:
        """Publish the callback result before waking the scheduler."""
        self.success = bool(success)
        self.event.set()


class RecordingRepairScheduler:
    """Repair old speech gaps without reserving the live capture slot.

    Gap repair runs before native post-processing. The scheduler can yield
    between transcribed slices while the owner captures a new recording. Once
    all saved gaps have been attempted, old pipeline admissions are resumed in
    order when the capture runtime becomes idle.
    """

    def __init__(
        self,
        runtime,
        recordings_root: Path,
        *,
        run_after_stop: Callable | None = None,
        wait_interval: float = 0.2,
    ) -> None:
        self.runtime = runtime
        self.recordings_root = recordings_root
        self._run_after_stop = run_after_stop
        self._wait_interval = max(0.02, wait_interval)
        self._condition = threading.Condition()
        self._gap_queue: list[_Candidate] = []
        self._admission_queue: list[str] = []
        self._queued: set[str] = set()
        self._completed: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._admission_state: dict[
            str, tuple[RuntimeState, bool, object | None, object | None]
        ] = {}
        self._completion_signals: dict[str, _CompletionSignal] = {}
        self._stop = False
        self._thread: threading.Thread | None = None

    def schedule(self) -> bool:
        """Queue all current stale candidates and start one worker if needed."""
        candidates, live_owners = saved_stt_gap_recovery_sessions(self.recordings_root)
        for _name in live_owners:
            self._status(
                "Skipped speech recovery for a live recording owner",
                warning=True,
            )
        with self._condition:
            for name, marker in candidates:
                if name in self._queued or name in self._completed:
                    continue
                self._queued.add(name)
                self._attempts[name] = 0
                self._gap_queue.append(_Candidate(name, marker))
            self._gap_queue.sort(key=lambda item: item.name)
            if not self._gap_queue and not self._admission_queue:
                return False
            if self._thread is None or not self._thread.is_alive():
                self._stop = False
                self._thread = threading.Thread(
                    target=self._run,
                    name="scarecrow-saved-gap-recovery",
                    daemon=True,
                )
                self._thread.start()
            self._condition.notify_all()
        if candidates:
            self._status(
                f"Queued saved speech recovery for {len(candidates)} recording(s)",
                recovery=True,
                recovery_count=len(candidates),
            )
        return bool(candidates or self._admission_queue)

    def stop(self, timeout: float = 1.0) -> None:
        """Request cancellation and wait briefly for the current slice."""
        with self._condition:
            self._stop = True
            worker = self._thread
            self._condition.notify_all()
        if worker is not None and worker is not threading.current_thread():
            worker.join(max(0.0, timeout))

    def _run(self) -> None:
        while not self._is_stopping():
            candidate = self._next_gap_candidate()
            if candidate is not None:
                result = self._repair_candidate(candidate)
                if result in {"ready", "skip"}:
                    with self._condition:
                        self._gap_queue = [
                            item
                            for item in self._gap_queue
                            if item.name != candidate.name
                        ]
                        if result == "ready":
                            self._admission_queue.append(candidate.name)
                        else:
                            self._queued.discard(candidate.name)
                elif result == "deferred":
                    with self._condition:
                        self._gap_queue = [
                            item
                            for item in self._gap_queue
                            if item.name != candidate.name
                        ]
                        self._queued.discard(candidate.name)
                elif result == "retry":
                    with self._condition:
                        candidate = next(
                            (
                                item
                                for item in self._gap_queue
                                if item.name == candidate.name
                            ),
                            candidate,
                        )
                        self._gap_queue = [
                            item
                            for item in self._gap_queue
                            if item.name != candidate.name
                        ]
                        self._gap_queue.append(candidate)
                    self._wait(self._wait_interval)
                continue
            session_name = self._next_admission()
            if session_name is not None:
                admission = self._admit_postprocessing(session_name)
                if admission == "human_wait":
                    self._remove_admission(session_name)
                    with self._condition:
                        self._queued.discard(session_name)
                        self._thread = None
                        self._condition.notify_all()
                    return
                if admission in {"failed", "skipped"}:
                    self._remove_admission(session_name)
                    with self._condition:
                        self._queued.discard(session_name)
                    continue
                if admission == "deferred":
                    self._wait_for_idle()
                    continue
                completion = self._wait_for_postprocessing(session_name)
                if completion == "finished":
                    with self._condition:
                        self._completed.add(session_name)
                        self._queued.discard(session_name)
                elif completion == "failed":
                    self._remove_admission(session_name)
                    with self._condition:
                        self._queued.discard(session_name)
                elif completion == "human_wait":
                    self._remove_admission(session_name)
                    with self._condition:
                        self._queued.discard(session_name)
                        self._thread = None
                        self._condition.notify_all()
                    return
                elif completion == "concurrent":
                    self._remove_admission(session_name)
                    self._admission_state.pop(session_name, None)
                    with self._condition:
                        self._queued.discard(session_name)
                continue
            with self._condition:
                self._thread = None
                self._condition.notify_all()
                return

    def _next_gap_candidate(self) -> _Candidate | None:
        with self._condition:
            return self._gap_queue[0] if self._gap_queue else None

    def _next_admission(self) -> str | None:
        with self._condition:
            if self._gap_queue or not self._admission_queue:
                return None
            return self._admission_queue[0]

    def _repair_candidate(self, candidate: _Candidate) -> str:
        session_dir = self.recordings_root / candidate.name
        from scarecrow import gap_fills
        from scarecrow.gap_fill_job import run_after_stop_hook

        run_after_stop = self._run_after_stop or run_after_stop_hook
        before = _recovery_progress_signature(session_dir)
        claim = self._claim_stale_session(session_dir, candidate.marker)
        if claim is None:
            if session_is_live(session_dir):
                self._status(
                    "Skipped speech recovery after the recording owner became live",
                    warning=True,
                )
                return "skip"
            refreshed, _live = saved_stt_gap_recovery_sessions(self.recordings_root)
            current = next(
                (item for item in refreshed if item[0] == candidate.name), None
            )
            if current is None:
                return "skip"
            with self._condition:
                refreshed = _Candidate(*current)
                self._gap_queue = [
                    refreshed if item.name == candidate.name else item
                    for item in self._gap_queue
                ]
            return "retry"

        outcome = None
        yielded = False
        try:
            outcome = run_after_stop(
                session_dir,
                progress=self._progress,
                cancelled=self._is_stopping,
                should_yield=lambda: (
                    self._is_stopping()
                    or self._capture_is_busy()
                    or session_is_live(session_dir)
                ),
            )
            yielded = outcome is not None and bool(getattr(outcome, "yielded", False))
        except Exception:
            self._status(
                "Saved speech recovery failed; the recording remains protected",
                warning=True,
                recovery=True,
            )
        finally:
            claim.close()
        if yielded:
            return "retry"

        try:
            state = gap_fills.recovery_status(session_dir)
        except Exception:
            state = {"pending": True, "capacity_blocked": False}
        if not state.get("pending", True):
            return "ready"
        after = _recovery_progress_signature(session_dir)
        if state.get("capacity_blocked"):
            if after != before:
                self._attempts[candidate.name] = 0
                return "retry"
            self._report_deferred("manifest_capacity")
            return "deferred"

        cause = self._retry_exhaustion_cause(session_dir)
        if cause is not None:
            self._report_deferred(cause)
            return "deferred"

        if after != before:
            self._attempts[candidate.name] = 0
            return "retry"

        attempts = self._attempts.get(candidate.name, 0) + 1
        self._attempts[candidate.name] = attempts
        if attempts < 3:
            self._wait((0.25, 0.5)[attempts - 1])
            return "retry"
        cause = (
            "recovery_unavailable"
            if outcome is None or not getattr(outcome, "available", False)
            else "retry_exhausted"
        )
        self._report_deferred(cause)
        return "deferred"

    @staticmethod
    def _claim_stale_session(session_dir: Path, expected_marker: dict):
        """Lock and revalidate an unchanged dead marker before reading audio."""
        marker_path = session_dir / ".active"
        lock_path = session_dir / ".active.claim.lock"
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError:
            return None
        handle = os.fdopen(fd, "a+")
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                handle.close()
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                return None
            current_marker = read_active_marker(session_dir)
            if (
                current_marker != expected_marker
                or current_marker is None
                or current_marker.get("owner") != "local-capture"
                or current_marker.get("phase") is not None
                or session_is_live(session_dir)
                or not marker_path.is_file()
                or not is_saved_gap_capture(session_dir, current_marker)
            ):
                handle.close()
                return None
            return handle
        except Exception:
            handle.close()
            return None

    def _admit_postprocessing(self, session_name: str) -> str:
        runtime = self.runtime
        with runtime._lock:
            if (
                self._is_stopping()
                or not runtime._accepting
                or self._capture_is_busy()
                or runtime.writer_lease.owner is not None
            ):
                return "deferred"
            prior_state = runtime._state
            prior_ready = bool(runtime._postprocessing_ready)
            prior_session = getattr(runtime.capture, "session", None)
            self._admission_state[session_name] = (
                prior_state,
                prior_ready,
                prior_session,
                None,
            )
            runtime._state = RuntimeState.PROCESSING
            try:
                recovered = runtime.recover_postprocessing(session_name, announce=False)
            except Exception:
                self._record_recovered_session(session_name)
                self._restore_admission_state(session_name)
                self._admission_state.pop(session_name, None)
                self._status(
                    "Saved speech recovery could not resume post-processing",
                    warning=True,
                    recovery=True,
                )
                return "failed"
            if not recovered:
                self._record_recovered_session(session_name)
                self._restore_admission_state(session_name)
                self._admission_state.pop(session_name, None)
                self._status(
                    "Saved speech recovery could not resume post-processing",
                    warning=True,
                    recovery=True,
                )
                return "skipped"
            self._record_recovered_session(session_name)
            ready = bool(runtime._postprocessing_ready)
        if not ready:
            capture = runtime.capture
            human_wait = bool(
                getattr(capture, "post_processing_pending", False)
                and not getattr(capture, "postprocessing_resumable", True)
            )
            if human_wait:
                self._admission_state.pop(session_name, None)
                self._status(
                    "Saved recording needs manual post-processing recovery",
                    warning=True,
                    recovery=True,
                )
                return "human_wait"
            self._restore_admission_state(session_name)
            self._admission_state.pop(session_name, None)
            self._status(
                "Saved speech recovery could not prepare post-processing",
                warning=True,
                recovery=True,
            )
            return "failed"
        completion = _CompletionSignal.create()
        try:
            self._completion_signals[session_name] = completion
            with runtime._lock:
                runtime._saved_gap_repair_completion_observer = completion
            started = runtime.start_pending_postprocessing()
        except Exception:
            started = False
        if not started:
            if completion.event.is_set() and completion.success:
                return "started"
            pipeline = getattr(runtime.capture, "_pipeline_thread", None)
            if pipeline is not None and pipeline.is_alive():
                return "started"
            self._clear_completion_signal(session_name, completion)
            self._restore_admission_state(session_name)
            self._admission_state.pop(session_name, None)
            self._status(
                "Saved speech recovery post-processing did not start",
                warning=True,
                recovery=True,
            )
            return "failed"
        return "started"

    def _restore_admission_state(self, session_name: str) -> bool:
        """Undo only this scheduler's idle-to-processing reservation."""
        state = self._admission_state.get(session_name)
        if state is None:
            return False
        prior_state, prior_ready, prior_session, recovered_session = state
        runtime = self.runtime
        with runtime._lock:
            if (
                not runtime._accepting
                or runtime._state is not RuntimeState.PROCESSING
                or runtime.writer_lease.owner is not None
                or bool(getattr(runtime.capture, "_recording", False))
            ):
                return False
            current_session = getattr(runtime.capture, "session", None)
            if (
                current_session is not prior_session
                and current_session is not recovered_session
            ):
                return False
            pipeline = getattr(runtime.capture, "_pipeline_thread", None)
            if pipeline is not None and pipeline.is_alive():
                return False
            runtime._state = prior_state
            runtime._postprocessing_ready = prior_ready
            self._admission_state.pop(session_name, None)
            return True

    def _record_recovered_session(self, session_name: str) -> None:
        """Pin the exact capture session this admission is allowed to restore."""
        state = self._admission_state.get(session_name)
        if state is None:
            return
        self._admission_state[session_name] = (
            *state[:3],
            getattr(self.runtime.capture, "session", None),
        )

    def _remove_admission(self, session_name: str) -> None:
        with self._condition:
            self._admission_queue = [
                name for name in self._admission_queue if name != session_name
            ]

    def _clear_completion_signal(
        self, session_name: str, signal: _CompletionSignal
    ) -> None:
        """Remove only this admission's observer from the shared coordinator."""
        self._completion_signals.pop(session_name, None)
        with self.runtime._lock:
            if (
                getattr(self.runtime, "_saved_gap_repair_completion_observer", None)
                is signal
            ):
                self.runtime._saved_gap_repair_completion_observer = None

    def _wait_for_postprocessing(self, session_name: str) -> str:
        completion = self._completion_signals.get(session_name)
        if completion is None:
            return "concurrent"
        while not self._is_stopping():
            if not completion.event.wait(self._wait_interval):
                continue
            runtime = self.runtime
            with runtime._lock:
                capture = runtime.capture
                current_session = getattr(capture, "session", None)
                admission_state = self._admission_state.get(session_name)
                if admission_state is None or (
                    current_session is not admission_state[2]
                    and current_session is not admission_state[3]
                ):
                    self._clear_completion_signal(session_name, completion)
                    return "concurrent"
                state = runtime._state
                pending = bool(getattr(capture, "post_processing_pending", False))
                if (
                    completion.success is True
                    and state in {RuntimeState.STOPPED, RuntimeState.DISCARDED}
                    and not pending
                ):
                    self._clear_completion_signal(session_name, completion)
                    self._remove_admission(session_name)
                    self._admission_state.pop(session_name, None)
                    return "finished"
                if pending and not getattr(capture, "postprocessing_resumable", True):
                    self._clear_completion_signal(session_name, completion)
                    self._admission_state.pop(session_name, None)
                    return "human_wait"
                restored = self._restore_admission_state(session_name)
                self._clear_completion_signal(session_name, completion)
                if restored:
                    self._status(
                        "Saved post-processing failed; the recording remains protected",
                        warning=True,
                        recovery=True,
                    )
                    return "failed"
                return "concurrent"
        return "stopped"

    def _wait_for_idle(self) -> None:
        while not self._is_stopping() and self._capture_is_busy():
            self._wait(self._wait_interval)

    def _wait(self, duration: float) -> None:
        with self._condition:
            if not self._stop:
                self._condition.wait(duration)

    def _runtime_state(self) -> str:
        state = getattr(self.runtime, "state", "")
        return str(getattr(state, "value", state))

    def _capture_is_busy(self) -> bool:
        if self._runtime_state() in {"recording", "paused", "processing"}:
            return True
        if getattr(self.runtime.writer_lease, "owner", None) is not None:
            return True
        capture = self.runtime.capture
        pipeline = getattr(capture, "_pipeline_thread", None)
        return bool(getattr(capture, "_recording", False)) or bool(
            pipeline is not None and pipeline.is_alive()
        )

    def _is_stopping(self) -> bool:
        with self._condition:
            closed = getattr(self.runtime, "_closed", None)
            return self._stop or bool(closed is not None and closed.is_set())

    @staticmethod
    def _retry_exhaustion_cause(session_dir: Path) -> str | None:
        from scarecrow import gap_fills

        rows = gap_fills.load_rows(session_dir)
        if rows is None:
            return None
        safe_reason = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
        digest = gap_fills.gaps_digest(session_dir)
        causes = set()
        blockers = set()
        exhausted = False
        for row in rows:
            if (
                row.get("status") == gap_fills.NOT_ATTEMPTED
                and is_not_ready_reason(row.get("reason"))
                and row.get("gaps_sha256") == digest
            ):
                # Deferred, not exhausted: the retry budget is untouched and
                # the owner has a recovery action (install the model).
                blockers.add(row["reason"])
                continue
            if row.get("status") != gap_fills.FAILED:
                continue
            provenance = row.get("provenance", {})
            exhausted = exhausted or provenance.get("retry_exhausted") is True
            reason = row.get("reason")
            if isinstance(reason, str) and safe_reason.fullmatch(reason):
                causes.add(reason)
        if exhausted:
            return ",".join(sorted(causes | blockers)) or "retry_exhausted"
        return ",".join(sorted(blockers)) or None

    def _report_deferred(self, cause: str) -> None:
        safe_cause = (
            cause
            if re.fullmatch(r"[a-z][a-z0-9_,]{0,127}", cause)
            else "retry_exhausted"
        )
        self._status(
            "Saved speech recovery remains pending; summary is held",
            warning=True,
            recovery=True,
            recovery_cause=safe_cause,
        )

    def _progress(self, message: str) -> None:
        self._status(message, recovery=True)

    def _status(self, message: str, **fields) -> None:
        emit = getattr(self.runtime, "emit_status", None)
        if callable(emit):
            with contextlib.suppress(Exception):
                emit(message, **fields)


def schedule_saved_gap_recovery(runtime) -> bool:
    """Start one runtime-owned scheduler after the bridge handshake."""
    capture = getattr(runtime, "capture", None)
    recordings_root = getattr(
        getattr(runtime, "document_store", None), "recordings_root", None
    )
    if recordings_root is None:
        config = getattr(capture, "_default_cfg", None)
        if not callable(config):
            return False
        try:
            recordings_root = config().DEFAULT_RECORDINGS_DIR
        except (AttributeError, OSError, TypeError, ValueError):
            return False
    recordings_root = Path(recordings_root).expanduser().resolve()
    with runtime._lock:
        scheduler = getattr(runtime, "_saved_gap_repair_scheduler", None)
        if scheduler is None:
            scheduler = RecordingRepairScheduler(runtime, recordings_root)
            runtime._saved_gap_repair_scheduler = scheduler
    return scheduler.schedule()
