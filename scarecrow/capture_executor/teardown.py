"""Pause-drain join and stop/discard teardown."""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path

from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.batch_jobs.dropped_intervals import write_sidecar
from scarecrow.batching import BatchCoordinator, BatchTerminalError
from scarecrow.recorder import AudioRecorder
from scarecrow.recording_document import DocumentValidationError
from scarecrow.session.rename_handoff import RecordingFence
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
        if self._terminal_admitted_deadline is not None:
            return self._terminal_admitted_deadline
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
                raw.stop(deadline=self._terminal_deadline()) if isinstance(
                    raw, AudioRecorder
                ) else raw.stop()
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
        batch = self._batch
        if isinstance(batch, BatchCoordinator):
            from scarecrow.pending_batch import MARKER_NAME, write_pending_batch

            write_pending_batch(
                self._default_cfg().DEFAULT_RECORDINGS_DIR / MARKER_NAME,
                batch.snapshot.active_count,
            )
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

    def _teardown_sources(self, deadline: float | None = None, *, retire=True) -> None:
        """Prove AEC termination before retiring its dependent far sink."""
        deadline = self._terminal_deadline() if deadline is None else deadline
        source = self._aec_capture
        try:
            if isinstance(source, EchoCancelledCapture):
                budget_expired_at_entry = time.monotonic() >= deadline
                try:
                    outcome = source.stop(deadline=deadline)
                    if not outcome.ok:
                        raise AECTerminalError(outcome)
                except AECTerminalError as error:
                    outcome = error.outcome
                    log.error(
                        "AEC terminal evidence budget_expired_at_entry=%s "
                        "callbacks_terminated=%s opens_terminated=%s "
                        "dsp_terminated=%s corpus_terminated=%s stream_closed=%s "
                        "aggregate_released=%s deadline_exceeded=%s error_count=%d",
                        budget_expired_at_entry,
                        bool(outcome.callbacks_terminated),
                        bool(outcome.opens_terminated),
                        bool(outcome.dsp_terminated),
                        bool(outcome.corpus_terminated),
                        bool(outcome.stream_closed),
                        bool(outcome.aggregate_released),
                        bool(outcome.deadline_exceeded),
                        len(outcome.errors),
                    )
                    raise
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
                stop(deadline=deadline) if isinstance(raw, AudioRecorder) else stop()
                if getattr(raw, "is_durably_closed", None) is False:
                    raise RuntimeError("raw archive close is unproven")
            except Exception as error:
                self._retain_terminal_failure(error)
                raise
        try:
            boundary = getattr(self, "_system_boundary", None)
            if boundary is not None:
                boundary.quiesce("terminal", deadline=deadline)
        except Exception as error:
            self._retain_terminal_failure(error)
            raise
        if retire:
            self._retire_terminal_sources()

    def _retire_terminal_sources(self) -> None:
        """Clear proven sources only after the whole terminal effect commits."""
        self._check_terminal_commit()
        self._tap_routing.clear_qualification()
        if self._far_sink_holder is not None:
            self._far_sink_holder.target = None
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
            self._tap_routing.clear_qualification()
            # The poll loop ends with the stop event, so the stop path itself
            # resets call-mode gain and marks the health sidecar idle.
            self._clear_mic_call_mode()
        self._publish_capture_idle()
        deadline = self._terminal_deadline()
        self._join_terminal_workers(deadline)
        # Resolve any raw-only prefix before source teardown closes the AEC
        # stream, then trim only callback-time-proven overlap.
        mic = self._stt_source()
        if self._pending_raw_flush:
            snapshot = getattr(batch, "snapshot", None)
            if getattr(snapshot, "pending_count", 0):
                # Keep terminal ownership with raw while an older mic job is
                # unsettled; submitting another handoff could race its failure
                # and strand Stop before the batch fence is installed.
                self._pending_raw_flush = False
                self._pending_raw_boundary_ns = None
                self._pending_raw_handoff_drain = None
                self._stt_source_kind = "raw"
                mic = self._audio_recorder
            else:
                self._discard_raw_if_aec_alive()
                mic = self._stt_source()
        if mic is self._aec_capture:
            self._discard_raw_if_aec_alive()
            mic = self._stt_source()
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

        def warn(detail: str) -> None:
            message = f"Session rename remains pending: {detail}"
            log.warning(message)
            try:
                self._runtime_status(message, warning=True)
            except Exception:
                log.exception("Could not emit session rename warning status")

        try:
            book = getattr(self, "_address_book", None)
            target = session.pending_rename_target()
            rid = book.resolve(session.session_dir.name).recording_id if book else None
            if (
                book is not None
                and rid is None
                and target is not None
                and session.session_dir.parent.resolve() == book.root.resolve()
            ):
                # Journal the move even when the session was never registered,
                # but only in the book's own root; elsewhere rename inline.
                address = session.session_dir.name
                try:
                    book.register(address, address)
                    rid = book.resolve(address).recording_id
                except DocumentValidationError:
                    log.warning("Session outside the address book root; rename inline")
            if rid is None or target is None:
                session.finalize_rename()
                return

            def handoff():
                return book.handoff(
                    rid,
                    target,
                    session_lock=session._mutation_lock,
                    mover=lambda _old, new: session.finalize_rename(target=new.name),
                    wait_timeout=min(
                        5.0, max(0.0, self._terminal_deadline() - time.monotonic())
                    ),
                )

            receipt = handoff()
            if receipt.status == "aborted":
                receipt = handoff()
            recovered = receipt.status == "recovery"
            if recovered:
                current = book.current_address(rid)
                recovery_address = (
                    target
                    if (book.root / target).is_dir()
                    and (current is None or not (book.root / current).is_dir())
                    else current
                )
                if recovery_address is None:
                    recovery_address = target
                fence = RecordingFence(book.root)
                with fence.lease(
                    recovery_address,
                    exclusive=True,
                    timeout=min(
                        5.0, max(0.0, self._terminal_deadline() - time.monotonic())
                    ),
                ):
                    fence.check(recovery_address)
                    receipt = book.recover(rid)
            if receipt.status == "unchanged":
                session.finalize_rename(target=receipt.address if recovered else target)
            elif (
                receipt.status == "renamed"
                and session.pending_rename_target() is not None
            ):
                session.finalize_rename(target=receipt.address)
            if receipt.status not in ("renamed", "unchanged"):
                warn(f"{receipt.status}: {receipt.detail}")
        except Exception as exc:
            warn(str(exc))

    def _terminate_batch(self, batch, mic, system, deadline, *, flush):
        """Use the typed batch domain; retain the explicit legacy injected seam."""
        self._check_terminal_commit()
        if isinstance(batch, BatchCoordinator):
            outcome = batch.terminate(
                mic, system, deadline=deadline, flush=flush, include_ui=False
            )
            if not outcome.ok:
                raise RuntimeError("batch terminal closure is unproven")
        elif batch is not None:
            if flush:
                batch.flush_final(mic, system, include_ui=False)
            else:
                batch.set_ignore_results(True)
            batch.shutdown(wait=True)
        self._check_terminal_commit()

    def _write_stt_gaps(self, session, batch) -> bool:
        """Leave ``stt_gaps.json`` where live STT dropped audio; never fail Stop.

        Runs before finalize so the sidecar moves with a renamed session.
        """
        if batch is None:
            return False
        try:
            intervals, truncated = getattr(batch.snapshot, "dropped", ((), 0))
            if not intervals and not truncated:
                return False
            seconds = write_sidecar(session.session_dir, intervals, truncated)
        except Exception:
            log.exception("Could not record dropped transcription intervals")
            return False
        count = len(intervals) + truncated
        self._runtime_status(
            f"Live transcription skipped {count} "
            f"stretch{'es' if count != 1 else ''} of audio ({seconds:.0f} s)",
            warning=True,
        )
        return any(
            isinstance(item, dict)
            and item.get("bucket") == "pending_stt"
            and item.get("ranges")
            for item in intervals
        )

    def _durable_pending_stt_handoff(self, error, session, batch) -> bool:
        """Accept a timed-out worker only after its exact audio range is saved."""
        if not isinstance(error, BatchTerminalError):
            return False
        outcome = error.outcome
        if not outcome.deadline_exceeded or not any(
            isinstance(item, FuturesTimeoutError) for item in outcome.errors
        ):
            return False
        resources = outcome.resources
        if resources is None:
            return False
        pending = list(resources.futures) + [
            item[0] for item in outcome.final_jobs if item
        ]
        if not any(not future.done() for future in pending):
            return False
        if not self._write_stt_gaps(session, batch):
            return False
        self._runtime_status(
            "Speech worker timed out; saved audio is queued for automatic repair",
            warning=True,
        )
        return True

    def _stop_locked(
        self, session, batch, mic, system, elapsed: int, deadline=None
    ) -> object:
        """Commit session completion only after sources and batch prove closure."""
        # Kill the live summary child before finalizing/renaming and before any
        # post-processing begins; end() never writes summary.md.
        self._end_live_summary()
        self._end_agenda()
        self._teardown_sources(deadline, retire=False)
        # Archive already-known STT losses before waiting for a worker that may
        # exceed the Stop deadline. On timeout the batch adds its unresolved
        # in-flight ranges and this second write durably hands those off too.
        self._write_stt_gaps(session, batch)
        try:
            # Reserve part of the terminal budget for journaling and closing the
            # session if a worker misses its flush deadline.
            remaining = max(0.0, deadline - time.monotonic())
            handoff_reserve = min(1.0, remaining * 0.25)
            self._terminate_batch(
                batch,
                mic,
                system,
                max(time.monotonic() + 0.01, deadline - handoff_reserve),
                flush=True,
            )
        except Exception as error:
            if self._durable_pending_stt_handoff(error, session, batch):
                pass
            else:
                self._write_stt_gaps(session, batch)
                raise
        if self._transcriber is not None:
            # Actual Transcriber owns no worker; preserve the legacy injected seam.
            self._transcriber.shutdown()
            self._check_terminal_commit()
        if session is not None:
            self._write_stt_gaps(session, batch)
            session.append_event(
                {
                    "type": "session_metrics",
                    "elapsed": elapsed,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "word_count": self._word_count,
                }
            )
            drain_archive = getattr(session, "drain_archive_spans", None)
            if callable(drain_archive):
                drain_archive(deadline)
            for effect in (
                session.write_end_header,
                session.finalize,
                lambda: self._finalize_session_rename(session),
            ):
                self._check_terminal_commit()
                effect()
                self._check_terminal_commit()
            binder = getattr(self, "live_turn_sink", None)
            if binder is not None:
                binder.end(deadline=deadline)
        result = str(session.session_dir) if session is not None else None
        with self._terminal_condition:
            self._check_terminal_commit()
            self._retire_terminal_sources()
            self._batch = self._poll_thread = None
            self.commit_resources(
                generation=self._capture_generation,
                session_id=str(session.session_dir) if session is not None else "",
                segment=self._segment,
                state="closed",
            )
            if session is not None:
                with self._lock:
                    self._post_processing_pending = True
            self._runtime_status("Stopped")
            self._terminal_result, self._terminal_done = result, True
        return result

    def _discard_impl(self) -> object:
        """Prove closed capture and batch ownership before relocating a discard."""
        with self._lock:
            batch, session = self._batch, self._session
            mic, system = self._stt_source(), self._sys_capture
            self._recording = False
            self._stop_event.set()
            # Like stop: the poll loop is ending, so discard itself resets
            # call-mode gain and marks the health sidecar idle.
            self._clear_mic_call_mode()
        self._publish_capture_idle()
        deadline = self._terminal_deadline()
        self._join_terminal_workers(deadline)
        self._teardown_sources(deadline, retire=False)
        self._terminate_batch(batch, mic, system, deadline, flush=False)
        # Close the live binding and its archive journal while the folder still
        # exists; otherwise the next Start closes them against a moved folder.
        binder = getattr(self, "live_turn_sink", None)
        if binder is not None and session is not None:
            try:
                binder.end(deadline=deadline)
            except Exception:
                log.warning(
                    "Live transcript binding did not close before discard",
                    exc_info=True,
                )
        return self._discard_locked(batch, session)

    def _discard_locked(self, batch, session) -> object:
        """Relocation or marker failure remains a failed retained terminal effect."""
        if session is None:
            return None
        source = session.session_dir
        target = source.parent / ".discarded" / source.name
        self._check_terminal_commit()
        session.finalize()
        self._check_terminal_commit()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            self._check_terminal_commit()
            self._end_agenda()
            source.rename(target)
            self._check_terminal_commit()
            (target / ".active").unlink(missing_ok=True)
            self._check_terminal_commit()
        except BaseException as error:
            if target.exists() and not source.exists():
                try:
                    target.rename(source)
                except OSError as rollback_error:
                    error.add_note(
                        f"Discard relocation rollback failed: {rollback_error}"
                    )
            preserved = source if source.exists() else target
            self._runtime_status(
                f"Discard failed; recording directory: {preserved}: {error}", error=True
            )
            raise
        result = str(target)
        with self._terminal_condition:
            self._check_terminal_commit()
            self._retire_terminal_sources()
            with self._lock:
                self._discarded = True
                self._paused = self._post_processing_pending = False
            self._batch = self._poll_thread = None
            self.commit_resources(
                generation=self._capture_generation,
                session_id=str(session.session_dir),
                segment=self._segment,
                state="closed",
            )
            self._runtime_status("Discarded")
            self._terminal_result, self._terminal_done = result, True
        return result
