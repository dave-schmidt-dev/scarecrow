"""Ordered Process steps, their ``processing_step`` events, and a 5 s heartbeat.

One :class:`ProcessingSteps` tracker exists per native processing run.  The
capture owner (``scarecrow/capture_executor/postprocessing.py``) creates it,
announces every step as ``pending``, and reports ``admission`` and ``publish``
where that work runs.  It hands the tracker down as ``step_callback`` through
``run_native_post_session_pipeline`` and ``run_native_pipeline``
(``scarecrow/native_runtime/summary_versions.py``) to
:func:`scarecrow.pipeline.run_post_session_pipeline`, which reports
``diarize``, ``speaker_review``, ``generate`` and ``review``.
``run_native_pipeline`` also flips the active step to ``waiting`` for the
duration of every human decision.  ``publish`` covers the release of the
recording's processing marker (``complete_postprocessing``), the point at which
the recording stops being protected and shows as complete; the ordered runner
itself has no publish work of its own. The native completion callback reports
``compress`` last, while shrinking the published recording's audio.

Wire shape
----------
One bridge event frame per update; the envelope is the same as for every other
runtime event::

    {"version": 1, "type": "event", "sequence": <int>,
     "event": "processing_step",
     "state": <runtime state, normally "processing">,
     "timestamp": <unix seconds, float>,
     "payload": {
         "step": "admission" | "diarize" | "speaker_review"
                 | "generate" | "review" | "publish" | "compress",
         "state": "pending" | "running" | "waiting" | "done" | "failed"
                  | "skipped",
         "index": <int, 1-based position in the fixed order above>,
         "total": <int, number of steps in the run, currently 7>,
         "detail": <str, "" or one fixed phrase, at most 200 characters>,
         "elapsed_s": <float, seconds since the step started, 0.1 s resolution>,
         "error": <null, or "<ExceptionClass> during <step>" when failed>
     }}

The envelope ``state`` is the runtime state; the payload ``state`` is the step
state.  The payload carries exactly these seven keys.

Client rules:

- Key steps by ``step``; every event replaces the previous one for that step.
  ``index`` and ``total`` never change within a run.  A run (including a
  retry or a recovery restart) begins with one ``pending`` event per step, in
  order.
- ``running`` and ``waiting`` repeat every ``PROCESSING_STEP_HEARTBEAT_SECONDS``
  (5 s) with a rising ``elapsed_s`` for as long as the step lasts, including a
  blocking model load and generate.  No heartbeat follows a step's terminal
  event.  There is no percent: generation has no progress callback.
- ``waiting`` means the step is blocked on a speaker, summary or task decision;
  it returns to ``running`` when the answer arrives (for example while a
  correction regenerates the summary).
- Every step ends in exactly one terminal state: ``done``, ``failed`` or
  ``skipped``.  After a failure, every step that had not finished is
  ``skipped``.  An owner Skip or Discard request ends the active step and every
  unfinished step as ``skipped`` with detail ``"stop requested"``.  A step that
  does not apply is ``skipped`` with detail ``"not needed"`` or, after Stop
  without summary, ``"summary skipped"``.  A ``failed`` step's detail is
  ``""`` or, for a typed summary failure, its fixed reason phrase
  (``summarizer.incomplete_reasons.REASONS``); never the running detail.
- ``elapsed_s`` is ``0.0`` for a step that never started.
- ``detail`` and ``error`` are content-free: fixed phrases, an exception class
  name and a step name only; never transcript, summary, path or exception
  message text.

Threading: the heartbeat is one named daemon thread per active step.  It is
stopped, and joined outside the tracker lock, whenever that step ends: done,
failed (including an exception escaping :meth:`ProcessingSteps.step`), skipped
or :meth:`ProcessingSteps.close`.  All emissions are serialized under the
tracker lock, so a heartbeat can never follow its step's terminal event.  A
failing event sink is logged and swallowed; progress never changes the outcome
of the work it describes.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator

from scarecrow.runtime_protocol import (
    MAX_PROCESSING_STEP_TEXT,
    PROCESSING_STEP_HEARTBEAT_SECONDS,
    PROCESSING_STEP_ORDER,
    TERMINAL_STEP_STATES,
    ProcessingStepName,
    ProcessingStepState,
    ProcessingStepUpdate,
)

log = logging.getLogger(__name__)

NOT_NEEDED = "not needed"
SUMMARY_SKIPPED = "summary skipped"
STOP_REQUESTED = "stop requested"
HEARTBEAT_THREAD_NAME = "scarecrow-processing-step-heartbeat"
_JOIN_SECONDS = 2.0


def _clip(text: str) -> str:
    return str(text)[:MAX_PROCESSING_STEP_TEXT]


class ProcessingSteps:
    """One run's ordered Process steps and their ``processing_step`` events.

    Args:
        emit: Sink for each :class:`ProcessingStepUpdate`.  ``None`` makes the
            tracker inert: every method is a no-op (the default for callers,
            such as the CLI, that show no step list).
        steps: The declared steps, in display order.  Methods called with a
            valid step name that is not declared are no-ops.
        stop_errors: Exception classes that mean the owner asked processing
            to stop; they end steps as ``skipped`` instead of ``failed``.
        heartbeat_seconds: Interval between heartbeat events.
        clock: Monotonic clock used for ``elapsed_s``; injectable for tests.
    """

    def __init__(
        self,
        emit: Callable[[ProcessingStepUpdate], object] | None = None,
        steps: Iterable[ProcessingStepName | str] = PROCESSING_STEP_ORDER,
        *,
        stop_errors: tuple[type[BaseException], ...] = (),
        heartbeat_seconds: float = PROCESSING_STEP_HEARTBEAT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        order = tuple(ProcessingStepName(step) for step in steps)
        if len(set(order)) != len(order):
            raise ValueError("processing steps must be unique")
        if heartbeat_seconds <= 0:
            raise ValueError("heartbeat interval must be positive")
        self._emit = emit
        self._order = order if emit is not None else ()
        self._stop_errors = stop_errors
        self._heartbeat_seconds = float(heartbeat_seconds)
        self._clock = clock
        self._lock = threading.RLock()
        self._states = {step: ProcessingStepState.PENDING for step in self._order}
        self._details = dict.fromkeys(self._order, "")
        self._errors: dict[ProcessingStepName, str] = {}
        self._started: dict[ProcessingStepName, float] = {}
        self._finished: dict[ProcessingStepName, float] = {}
        self._active: ProcessingStepName | None = None
        self._beat_stop: threading.Event | None = None
        self._beat_thread: threading.Thread | None = None
        self._sink_failed = False

    def announce(self) -> None:
        """Emit one ``pending`` event per declared step, in order."""
        with self._lock:
            for step in self._order:
                self._publish_locked(step)

    def start(self, name: ProcessingStepName | str, *, detail: str = "") -> None:
        """Mark a pending step ``running`` and start its heartbeat."""
        step = ProcessingStepName(name)
        thread = None
        with self._lock:
            if step not in self._states or self._active is step:
                return
            if self._states[step] in TERMINAL_STEP_STATES:
                return
            if self._active is not None:
                log.warning(
                    "processing step %s started while %s was active",
                    step.value,
                    self._active.value,
                )
                thread = self._end_locked(self._active, ProcessingStepState.DONE)
            self._active = step
            self._started[step] = self._clock()
            self._details[step] = _clip(detail)
            self._states[step] = ProcessingStepState.RUNNING
            self._publish_locked(step)
            stop = threading.Event()
            self._beat_stop = stop
            self._beat_thread = threading.Thread(
                target=self._beat,
                args=(step, stop),
                name=HEARTBEAT_THREAD_NAME,
                daemon=True,
            )
            self._beat_thread.start()
        self._join(thread)

    def done(self, name: ProcessingStepName | str) -> None:
        """Mark the active step ``done``; a no-op for any other step."""
        step = ProcessingStepName(name)
        with self._lock:
            if self._active is not step:
                return
            thread = self._end_locked(step, ProcessingStepState.DONE)
        self._join(thread)

    def fail(self, name: ProcessingStepName | str, error: BaseException) -> None:
        """End an unfinished step as failed (or stopped) and skip the rest."""
        step = ProcessingStepName(name)
        with self._lock:
            if step not in self._states:
                return
            if self._states[step] in TERMINAL_STEP_STATES:
                return
            thread = self._end_with_error_locked(step, error)
            self._skip_unfinished_locked(
                STOP_REQUESTED if isinstance(error, self._stop_errors) else ""
            )
        self._join(thread)

    def skip(self, *names: ProcessingStepName | str, detail: str = "") -> None:
        """Mark each named unfinished step ``skipped``."""
        steps = [ProcessingStepName(name) for name in names]
        threads = []
        with self._lock:
            for step in steps:
                if step not in self._states:
                    continue
                if self._states[step] in TERMINAL_STEP_STATES:
                    continue
                threads.append(
                    self._end_locked(step, ProcessingStepState.SKIPPED, detail=detail)
                )
        for thread in threads:
            self._join(thread)

    def close(
        self,
        error: BaseException | None = None,
        *,
        stopped: bool = False,
        hold: Iterable[ProcessingStepName] = (),
    ) -> None:
        """End the run: finish the active step and skip every unfinished step.

        Idempotent.  With ``error`` (or ``stopped``) the active step ends as
        failed (or skipped); without either it ends as failed with the
        content-free class ``Incomplete``. Steps in ``hold`` retain their state.
        """
        held = frozenset(hold)
        with self._lock:
            thread = None
            stop = stopped or isinstance(error, self._stop_errors)
            if self._active is not None and self._active not in held:
                if stop:
                    thread = self._end_locked(
                        self._active,
                        ProcessingStepState.SKIPPED,
                        detail=STOP_REQUESTED,
                    )
                else:
                    thread = self._end_with_error_locked(self._active, error)
            self._skip_unfinished_locked(STOP_REQUESTED if stop else "", held)
        self._join(thread)

    @contextlib.contextmanager
    def step(
        self, name: ProcessingStepName | str, *, detail: str = ""
    ) -> Iterator[None]:
        """Run one step: ``running`` on entry, ``done`` on return.

        An exception escaping the body ends the step as failed (or skipped for
        a ``stop_errors`` class), skips every unfinished step, and propagates.
        """
        self.start(name, detail=detail)
        try:
            yield
        except BaseException as exc:
            self.fail(name, exc)
            raise
        self.done(name)

    @contextlib.contextmanager
    def waiting(self) -> Iterator[None]:
        """Show the active step as ``waiting`` while a human decision blocks."""
        with self._lock:
            step = self._active
            if step is not None:
                self._states[step] = ProcessingStepState.WAITING
                self._publish_locked(step)
        try:
            yield
        finally:
            with self._lock:
                if (
                    step is not None
                    and self._active is step
                    and self._states[step] is ProcessingStepState.WAITING
                ):
                    self._states[step] = ProcessingStepState.RUNNING
                    self._publish_locked(step)

    def _end_with_error_locked(
        self, step: ProcessingStepName, error: BaseException | None
    ) -> threading.Thread | None:
        if isinstance(error, self._stop_errors):
            return self._end_locked(
                step, ProcessingStepState.SKIPPED, detail=STOP_REQUESTED
            )
        kind = type(error).__name__ if error is not None else "Incomplete"
        self._errors[step] = _clip(f"{kind} during {step.value}")
        # Only typed errors carry a reason phrase; never the running detail.
        reason = getattr(error, "step_detail", "")
        return self._end_locked(
            step,
            ProcessingStepState.FAILED,
            detail=reason if isinstance(reason, str) else "",
        )

    def _skip_unfinished_locked(
        self, detail: str, held: frozenset[ProcessingStepName] = frozenset()
    ) -> None:
        for step in self._order:
            if step not in held and self._states[step] not in TERMINAL_STEP_STATES:
                self._end_locked(step, ProcessingStepState.SKIPPED, detail=detail)

    def _end_locked(
        self,
        step: ProcessingStepName,
        state: ProcessingStepState,
        *,
        detail: str | None = None,
    ) -> threading.Thread | None:
        """Set a terminal state; return the heartbeat thread to join, if any."""
        thread = None
        if self._active is step:
            self._active = None
            if self._beat_stop is not None:
                self._beat_stop.set()
            thread, self._beat_stop, self._beat_thread = self._beat_thread, None, None
        if step in self._started:
            self._finished[step] = self._clock()
        if detail is not None:
            self._details[step] = _clip(detail)
        self._states[step] = state
        self._publish_locked(step)
        return thread

    def _elapsed_locked(self, step: ProcessingStepName) -> float:
        started = self._started.get(step)
        if started is None:
            return 0.0
        end = self._finished.get(step)
        return round(max(0.0, (self._clock() if end is None else end) - started), 1)

    def _publish_locked(self, step: ProcessingStepName) -> None:
        state = self._states[step]
        try:
            update = ProcessingStepUpdate(
                step=step,
                state=state,
                index=self._order.index(step) + 1,
                total=len(self._order),
                detail=self._details[step],
                elapsed_s=self._elapsed_locked(step),
                error=(
                    self._errors.get(step, f"Incomplete during {step.value}")
                    if state is ProcessingStepState.FAILED
                    else None
                ),
            )
            self._emit(update)
        except Exception:
            if not self._sink_failed:
                self._sink_failed = True
                log.warning("processing step event was not published", exc_info=True)

    def _beat(self, step: ProcessingStepName, stop: threading.Event) -> None:
        while not stop.wait(self._heartbeat_seconds):
            with self._lock:
                if stop.is_set() or self._active is not step:
                    return
                self._publish_locked(step)

    @staticmethod
    def _join(thread: threading.Thread | None) -> None:
        if thread is None or thread is threading.current_thread():
            return
        thread.join(_JOIN_SECONDS)
        if thread.is_alive():
            log.warning("processing step heartbeat did not stop promptly")


def warn_progress(progress: Callable[..., object], message: str) -> None:
    """Send ``message`` through ``progress`` as a warning when it accepts one.

    Native runs pass ``RuntimeEvents.emit_status`` (which takes ``warning=``),
    so the message reaches the client as a warning event; plain one-argument
    progress callbacks (reprocess, tests) still get the text.
    """
    try:
        parameters = inspect.signature(progress).parameters.values()
    except (TypeError, ValueError):
        parameters = ()
    if any(p.name == "warning" or p.kind is p.VAR_KEYWORD for p in parameters):
        progress(message, warning=True)
    else:
        progress(message)


DIARIZE_FAILED = "Diarization failed; continuing without speaker labels"


def warn_failure(progress: Callable[..., object], message: str) -> None:
    """Log the exception being handled, then report ``message`` as a warning."""
    log.exception(message)
    warn_progress(progress, message)


__all__ = [
    "DIARIZE_FAILED",
    "HEARTBEAT_THREAD_NAME",
    "NOT_NEEDED",
    "STOP_REQUESTED",
    "SUMMARY_SKIPPED",
    "ProcessingSteps",
    "warn_failure",
    "warn_progress",
]
