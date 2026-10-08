"""Pause-drain join and stop/discard teardown."""

from __future__ import annotations

import contextlib
import math
import threading
import time
from pathlib import Path

from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.sys_audio import SystemAudioCapture
from scarecrow.system_audio_terminal import SystemAudioTerminalError

from .primitives import log


class TeardownMixin:
    """Pause-drain join and stop/discard teardown."""

    def _run_pause_drain(
        self,
        batch: object,
        mic: object,
        system: object,
        elapsed: int,
        generation: int,
        session: object,
    ) -> None:
        """Complete the transcript boundary without delaying hardware pause."""
        error: Exception | None = None
        try:
            batch.pause_drain(mic, system, elapsed)
        except Exception as exc:
            error = exc
            log.exception("Native pause transcript drain failed")
        with self._lock:
            current = (
                generation == self._capture_generation
                and session is self._session
                and self._recording
                and self._paused
                and not self._discarded
            )
            if current:
                self._pause_drain_error = error
        if error is not None and current:
            self._runtime_status(f"Pause transcript drain failed: {error}", error=True)

    def _terminal_deadline(self) -> float:
        token = self.current_operation_token
        if token is None:
            return time.monotonic() + 4.0
        deadline = float(token.deadline)
        if not math.isfinite(deadline):
            raise RuntimeError("capture terminal operation has no finite deadline")
        return deadline

    def _retain_terminal_failure(self, error: Exception, *, close_raw=False) -> None:
        """Retain exact dependent resources with current operation provenance."""
        raw = self._audio_recorder
        if close_raw and raw is not None:
            try:
                raw.stop()
                if getattr(raw, "is_durably_closed", None) is False:
                    error.add_note("Independent raw archive remains incomplete")
            except Exception as secondary:
                error.add_note(f"Independent raw close failed: {secondary!r}")
        token = self.current_operation_token
        operation_id = getattr(token, "operation_id", "direct-terminal")
        generation = getattr(token, "generation", self._capture_generation)
        for name in (
            "_aec_capture",
            "_far_sink_holder",
            "_system_boundary",
            "_sys_capture",
            "_audio_recorder",
            "_poll_thread",
            "_pause_drain_thread",
            "_batch",
            "_session",
        ):
            resource = getattr(self, name, None)
            if resource is not None:
                self.quarantine_resource(
                    f"{operation_id}:{generation}:{name}",
                    operation_id=operation_id,
                    generation=generation,
                    resource=resource,
                    reason=str(error),
                )
        self._sync_resource_projection(state="quarantined")
        self._runtime_status(f"Capture terminal close failed: {error}", error=True)

    def _join_pause_drain_locked(self, deadline: float | None = None) -> None:
        """Join within the owner budget, retaining a live boundary on timeout."""
        deadline = self._terminal_deadline() if deadline is None else deadline
        with self._lock:
            thread = self._pause_drain_thread
        if thread is not None:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                error = RuntimeError("pause transcript drain remains in flight")
                self._retain_terminal_failure(error)
                raise error
        with self._lock:
            if self._pause_drain_thread is thread:
                self._pause_drain_thread = None

    def _join_terminal_workers(self, deadline: float) -> None:
        thread = self._poll_thread
        if thread is not None:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                error = RuntimeError("capture poll remains in flight")
                self._retain_terminal_failure(error)
                raise error
        self._join_pause_drain_locked(deadline)

    def _teardown_sources(self, deadline: float | None = None) -> None:
        """Prove AEC termination before retiring its dependent far sink."""
        deadline = self._terminal_deadline() if deadline is None else deadline
        source = self._aec_capture
        try:
            if isinstance(source, EchoCancelledCapture):
                outcome = source.stop(deadline=deadline)
                if not outcome.ok:
                    raise AECTerminalError(outcome)
            elif source is not None:
                # Explicit legacy injected-source seam; never retry TypeError.
                source.stop()
        except Exception as error:
            self._retain_terminal_failure(error, close_raw=True)
            raise
        system = self._sys_capture
        try:
            if isinstance(system, SystemAudioCapture):
                system.stop(deadline=deadline)
                outcome = system.terminal_outcome
                if outcome is None:
                    raise RuntimeError(
                        "system archive close is unproven: missing source proof"
                    )
                if (
                    not outcome.ok
                    or not outcome.file_closed
                    or not outcome.archive_complete
                ):
                    raise SystemAudioTerminalError(outcome)
            elif system is not None:
                # Explicit legacy injected-source seam; never retry TypeError.
                system.stop()
                if getattr(system, "is_durably_closed", None) is False:
                    raise RuntimeError("system archive close is unproven")
        except Exception as error:
            self._retain_terminal_failure(error, close_raw=True)
            raise
        raw = self._audio_recorder
        stop = getattr(raw, "stop", None)
        if callable(stop):
            try:
                stop()
                if getattr(raw, "is_durably_closed", None) is False:
                    raise RuntimeError("raw archive close is unproven")
            except Exception as error:
                self._retain_terminal_failure(error)
                raise
        try:
            boundary = getattr(self, "_system_boundary", None)
            if boundary is not None:
                boundary.quiesce("terminal", deadline=deadline)
            if self._far_sink_holder is not None:
                self._far_sink_holder.target = None
        except Exception as error:
            self._retain_terminal_failure(error)
            raise
        self._aec_capture = None
        self._sys_capture = None
        self._audio_recorder = None
        self._far_sink_holder = None
        self._mic_tap_handle = None
        self._sync_resource_projection()

    def _stop_impl(self) -> object:
        """Perform the one permitted native capture close."""
        with self._lock:
            if not self._recording and self._session is None:
                return None
            session = self._session
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
            elapsed = self.elapsed
            self._recording = False
            self._paused = False
            self._elapsed = elapsed
            self._stop_event.set()
        deadline = self._terminal_deadline()
        self._join_terminal_workers(deadline)
        return self._stop_locked(session, batch, mic, system, elapsed, deadline)

    def _register_session_address(self, session) -> None:
        """Bind the session's stable recording id to its directory address."""
        book = getattr(self, "_address_book", None)
        directory = getattr(session, "session_dir", None)
        if (
            book is None
            or directory is None
            or Path(directory).resolve().parent != book.root.resolve()
        ):
            return
        book.register(Path(directory).name, Path(directory).name)
        binder = getattr(self, "live_turn_sink", None)
        rid = book.resolve(Path(directory).name).recording_id
        if (
            binder is not None
            and rid is not None
            and hasattr(session, "observe_events")
        ):
            binder.begin(rid, Path(directory).name, session)

    def _finalize_session_rename(self, session) -> None:
        """Run the fenced rename handoff when one is injected, else rename inline."""
        book = getattr(self, "_address_book", None)
        target = session.pending_rename_target()
        rid = book.resolve(session.session_dir.name).recording_id if book else None
        if rid is None or target is None:
            session.finalize_rename()
            return
        receipt = book.handoff(
            rid,
            target,
            session_lock=session._mutation_lock,
            mover=lambda _old, _new: session.finalize_rename(),
        )
        if receipt.status not in ("renamed", "unchanged"):
            log.warning("Rename handoff %s: %s", receipt.status, receipt.detail)

    def _stop_locked(
        self, session, batch, mic, system, elapsed: int, deadline=None
    ) -> object:
        """Finish stop() with the capture operation lock held."""
        self._teardown_sources(deadline)
        flush_error: Exception | None = None
        if batch is not None:
            try:
                batch.flush_final(mic, system, include_ui=False)
            except Exception as exc:
                flush_error = exc
                log.exception("Final native transcript flush failed")
                self._runtime_status(
                    f"Final transcript flush failed: {exc}", warning=True
                )
            with contextlib.suppress(Exception):
                batch.shutdown(wait=True)
        transcriber = self._transcriber
        if transcriber is not None:
            with contextlib.suppress(Exception):
                transcriber.shutdown()
        if session is not None:
            with contextlib.suppress(Exception):
                session.append_event(
                    {
                        "type": "session_metrics",
                        "elapsed": elapsed,
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "word_count": self._word_count,
                    }
                )
            with contextlib.suppress(Exception):
                session.write_end_header()
            with contextlib.suppress(Exception):
                session.finalize()
            with contextlib.suppress(Exception):
                self._finalize_session_rename(session)
            binder = getattr(self, "live_turn_sink", None)
            if binder is not None:
                binder.end()
            # Keep the liveness marker until the owner of post-processing
            # explicitly closes it.  This prevents cleanup/report tools from
            # touching a session between phase 1 and summary/diarization.
            with self._lock:
                self._post_processing_pending = True
        self._batch = None
        self._poll_thread = None
        self.commit_resources(
            generation=self._capture_generation,
            session_id=str(session.session_dir) if session is not None else "",
            segment=self._segment,
            state="closed",
        )
        self._runtime_status("Stopped")
        if flush_error is not None:
            raise RuntimeError("final transcript flush failed") from flush_error
        return str(session.session_dir) if session is not None else None

    def _discard_impl(self) -> object:
        """Perform the one permitted native discard close."""
        with self._lock:
            batch = self._batch
            session = self._session
            self._recording = False
            self._stop_event.set()
        deadline = self._terminal_deadline()
        self._join_terminal_workers(deadline)
        self._teardown_sources(deadline)
        with self._lock:
            self._discarded = True
            self._recording = False
            self._paused = False
        return self._discard_locked(batch, session)

    def _discard_locked(self, batch, session) -> object:
        """Finish discard() with the capture operation lock held."""
        if batch is not None:
            with contextlib.suppress(Exception):
                batch.set_ignore_results(True)
            with contextlib.suppress(Exception):
                batch.shutdown(wait=True)
        if session is None:
            return None
        source = session.session_dir
        target = source.parent / ".discarded" / source.name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            (target / ".active").unlink(missing_ok=True)
        except OSError:
            if target.exists() and not source.exists():
                with contextlib.suppress(OSError):
                    target.rename(source)
            with contextlib.suppress(Exception):
                session.finalize()
            target = source
        self._session = session
        with self._lock:
            self._post_processing_pending = False
        self._batch = None
        self._poll_thread = None
        self.commit_resources(
            generation=self._capture_generation,
            session_id=str(session.session_dir),
            segment=self._segment,
            state="closed",
        )
        self._runtime_status("Discarded")
        return str(target)
