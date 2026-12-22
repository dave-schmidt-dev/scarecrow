"""AEC dead-tap detection and tiered recovery."""

from __future__ import annotations

import contextlib
import time

from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.aec_recovery import (
    AECObservation,
    AECRecoveryDecision,
    AECRecoveryOutcome,
)
from scarecrow.audio_tap import release_held_stream
from scarecrow.capture_aec import AECReplacementTransaction, prepare_aec_replacement
from scarecrow.capture_lifecycle import OperationKind, OperationToken
from scarecrow.capture_resources import ResourceState
from scarecrow.runtime_protocol import RuntimeErrorCode

from .primitives import RuntimeCommandError, log


class AecRecoveryMixin:
    """AEC dead-tap detection and tiered recovery."""

    def recover_aec_if_dead(self) -> bool:
        """Two-tier AEC recovery, at parity with ``ScarecrowApp``.

        Until TASKS.md row 0a this method gave up on its first dead-AEC
        observation, so the Mac app degraded permanently to the raw mic where
        the TUI would have recovered on identical hardware. The decision now
        lives in ``scarecrow.aec_recovery``; only the effects are here.

        Tier 1 reopens the AEC's own stream against the aggregate that already
        exists. Tier 2 replaces the instance, transferring that same live
        handle. Neither creates an aggregate while the raw recorder is open —
        that is the reverted ``sd._terminate``/``sd._initialize`` regression
        guarded by ``scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py``.

        Returns True when this tick actually touched a capture.
        """
        token = self.current_operation_token
        with self._lock:
            if not self._recording or self._paused:
                return False
            aec = self._aec_capture
            if not self._aec_recovery_wanted_locked(aec):
                return False
            obs = AECObservation(
                now=self._monotonic(),
                aec_present=aec is not None,
                aec_alive=bool(getattr(aec, "is_alive", False)),
                aec_has_callback=bool(getattr(aec, "has_received_callback", False)),
                # EchoCancelledCapture has no start clock of its own, and
                # this stamp is the only one resume() and tier 1 re-arm.
                aec_started_at=self._aec_liveness_started_at,
                raw_healthy=self._raw_mic_healthy is True,
                raw_unsettled=self._raw_mic_healthy is False,
            )
        outcome = self._aec_policy.evaluate(obs)
        self._log_aec_outcome(outcome, obs)
        if outcome.warning is not None:
            self._runtime_status(outcome.warning, warning=True)
        # IDLE is an alive capture whose tap has no audio yet (a quiet start
        # or a quiet Resume): nothing to apply, so no lifecycle operation.
        if outcome.decision in (AECRecoveryDecision.NONE, AECRecoveryDecision.IDLE):
            return False
        if token is not None:
            return self._recover_aec_admitted(token, aec, obs, outcome.decision)
        if self._runtime is None:
            raise RuntimeError("AEC recovery requires lifecycle admission")
        handle = self._runtime.dispatch_capture_operation(
            OperationKind.AEC_REPLACEMENT,
            lambda admitted: self._recover_aec_admitted(
                admitted, aec, obs, outcome.decision
            ),
            operation_id=f"aec-recovery-{time.monotonic_ns()}",
            metadata={"decision": outcome.decision.value},
        )
        with contextlib.suppress(Exception):
            outcome = handle.wait(timeout=32.0)
            return bool(outcome.ok and outcome.result)
        return False

    def _aec_recovery_wanted_locked(self, aec: object | None) -> bool:
        """Whether a dead capture is worth recovering. Caller holds the lock.

        A muted mic needs no echo cancellation. The exception is a capture
        whose stream did not restart after Pause: it also carries system
        audio, so it is recovered while system audio is on and unmuted.
        """
        if not self._mic_muted:
            return True
        return (
            getattr(aec, "resume_failed", False) is True
            and self._sys_capture is not None
            and not self._sys_muted
        )

    def _recover_aec_admitted(
        self,
        token: OperationToken,
        aec: object | None,
        obs: AECObservation,
        decision: AECRecoveryDecision,
    ) -> bool:
        """Apply one previously-admitted AEC recovery effect."""
        with self._lock:
            # Pause, Resume, a mute or a capture swap may have landed between
            # the observation and admission. A paused owner must not reopen its
            # stream, and a decision about an earlier stream start is stale.
            if (
                self._paused
                or self._aec_capture is not aec
                or self._aec_liveness_started_at != obs.aec_started_at
                or not self._aec_recovery_wanted_locked(aec)
            ):
                return False
        if decision is AECRecoveryDecision.TIER1_RESTART:
            return self._aec_tier1_restart(aec, obs, token=token)
        if decision is AECRecoveryDecision.TIER2_REPLACE:
            return self._aec_tier2_replace(token=token)
        return False

    def _log_aec_outcome(
        self, outcome: AECRecoveryOutcome, obs: AECObservation
    ) -> None:
        """Emit the watchdog lines the attended ``--debug`` gate reads.

        Same schema as the TUI's, so one analyzer covers both owners.
        """
        if outcome.alive_flipped:
            log.debug(
                "watchdog tag=aec event=alive_flip from=%s to=%s t=%.3f",
                outcome.alive_flipped_from,
                outcome.alive_flipped_to,
                obs.now,
            )
        if outcome.decision is not AECRecoveryDecision.NONE:
            log.debug(
                "watchdog tag=aec event=%s t=%.3f",
                outcome.decision.value,
                obs.now,
            )

    def _aec_tier1_restart(
        self,
        aec: object | None,
        obs: AECObservation,
        *,
        token: OperationToken | None = None,
    ) -> bool:
        """Reopen the existing capture's stream; fall through to tier 2."""
        self._assert_hardware_open_admitted(token)
        self._tap_routing.clear_qualification()
        log.debug("watchdog tag=aec event=restart_call t=%.3f", obs.now)
        try:
            aec.restart_stream()
        except Exception:
            log.exception(
                "AEC tier-1 restart_stream failed — falling back to an AEC replacement"
            )
            outcome = self._aec_policy.after_tier1_failure(obs)
            self._log_aec_outcome(outcome, obs)
            if outcome.warning is not None:
                self._runtime_status(outcome.warning, warning=True)
            if outcome.decision is AECRecoveryDecision.TIER2_REPLACE:
                return self._aec_tier2_replace(token=token)
            return False
        # This in-place source remains in the owner's graph throughout reopen.
        # A superseding Stop either closes it or retains its failed close proof;
        # the late recovery must reject stale admission without quarantining a
        # second reference after Stop has already proved and retired the source.
        self._assert_hardware_open_admitted(token)
        self._aec_policy.note_tier1_restarted()
        self._tap_routing.requalify_in_place()
        with self._lock:
            # The reopened stream is entitled to its own cold-start allowance;
            # without this re-stamp the next tick judges it against the dead
            # instance's age and restarts it again immediately.
            self._stamp_aec_started("tier1_restart", at=self._monotonic())
        return True

    def _aec_tier2_replace(self, *, token: OperationToken | None = None) -> bool:
        """Replace the AEC instance inside an admitted lifecycle operation."""
        if token is None:
            if self._runtime is None:
                raise RuntimeError("AEC replacement requires lifecycle admission")
            handle = self._runtime.dispatch_capture_operation(
                OperationKind.AEC_REPLACEMENT,
                lambda admitted: self._aec_tier2_replace(token=admitted),
                operation_id=f"aec-replacement-{time.monotonic_ns()}",
            )
            with contextlib.suppress(Exception):
                outcome = handle.wait(timeout=32.0)
                return bool(outcome.ok and outcome.result)
            return False
        self._assert_hardware_open_admitted(token)
        self._tap_routing.clear_qualification()
        deadline = token.deadline
        with self._lock:
            old_aec = self._aec_capture
            mic_muted = self._mic_muted
        typed_handoff = isinstance(old_aec, EchoCancelledCapture)
        transferred_handle = None
        gap_capture = None
        gap_outcome = "unavailable"

        if typed_handoff:
            try:
                self._assert_hardware_open_admitted(token)
                transferred_handle = old_aec.detach_mic_tap_handle(deadline=deadline)
            except Exception as error:
                log.exception("AEC tier-2 source termination is unproven")
                self._retain_aec_handoff_failure(
                    error, token, old_aec=old_aec, handle=None
                )
                return False
            if transferred_handle is None:
                with self._lock:
                    self._aec_capture = None
                    self._sync_resource_projection(state=ResourceState.LIVE)
                self._runtime_status(
                    self._aec_policy.note_tier2_unavailable(), warning=True
                )
                return False
            system = self._sys_capture
            begin_gap = getattr(system, "begin_aec_gap", None)
            if callable(begin_gap):
                try:
                    if begin_gap() is not None:
                        gap_capture = system
                        self._record_aec_gap_event(system, "start")
                except Exception as error:
                    try:
                        self._finish_aec_gap(gap_capture, "error")
                    except Exception as cleanup_error:
                        error.add_note(
                            f"AEC gap cleanup also failed: {cleanup_error!r}"
                        )
                    self._retain_aec_handoff_failure(
                        error, token, old_aec=old_aec, handle=transferred_handle
                    )
                    return False
            with self._lock:
                # The old source is terminally stopped; route STT to raw while
                # its exact aggregate handle is held for the replacement.
                self._aec_capture = None
                self._sync_resource_projection(state=ResourceState.LIVE)

        boundary = getattr(self, "_system_boundary", None)
        if boundary is not None:
            try:
                if typed_handoff:
                    boundary.quiesce("aec_tier2", deadline=deadline)
                else:
                    boundary.quiesce("aec_tier2")
                batch = getattr(self, "_batch", None)
                drain = getattr(batch, "boundary_drain", None)
                if callable(drain):
                    drain(self._stt_source(), self._sys_capture, self.elapsed)
                if typed_handoff:
                    self._close_system_boundary(deadline=deadline)
                else:
                    # Legacy injected boundaries retain their pre-typed API.
                    boundary.close_system()
                    self._sys_capture = None
            except Exception as error:
                if not typed_handoff:
                    raise
                gap_outcome = "error"
                self._retain_aec_handoff_failure(
                    error,
                    token,
                    old_aec=old_aec,
                    handle=transferred_handle,
                )
                self._finish_aec_gap(gap_capture, gap_outcome)
                return False
        if not typed_handoff:
            with self._lock:
                # Legacy injected captures keep their existing retry path.
                self._aec_capture = None
                self._sync_resource_projection(state=ResourceState.LIVE)
        transaction = AECReplacementTransaction(
            prepare=(
                (
                    lambda: self._build_fresh_aec(
                        old_aec,
                        mic_muted=mic_muted,
                        transferred_handle=transferred_handle,
                        deadline=deadline,
                        token=token,
                    )
                )
                if typed_handoff
                else (lambda: self._build_fresh_aec(old_aec, mic_muted=mic_muted))
            )
        )
        fresh = None
        retryable = False
        try:
            fresh = transaction.prepare()
            if fresh is not None:
                self._assert_hardware_open_admitted(token, resource=fresh)
                active = self._runtime.lifecycle.active if self._runtime else None
                if active is None or active.token.operation_id != token.operation_id:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.STALE, "stale AEC replacement result"
                    )
                transaction.commit()
        except Exception as error:
            if typed_handoff:
                gap_outcome = "error"
                failed_capture = getattr(error, "capture", None)
                if failed_capture is None:
                    failed_capture = transaction.prepared
                if failed_capture is not None:
                    try:
                        if isinstance(failed_capture, EchoCancelledCapture):
                            failed_capture.stop(deadline=deadline)
                        else:
                            failed_capture.stop()
                    except Exception as cleanup_error:
                        error.add_note(
                            f"fresh AEC cleanup also failed: {cleanup_error!r}"
                        )
                log.exception("AEC tier-2 replacement failed closed")
                self._retain_aec_handoff_failure(
                    error,
                    token,
                    old_aec=old_aec,
                    handle=transferred_handle,
                    fresh=failed_capture,
                )
                fresh = None
                self._finish_aec_gap(gap_capture, gap_outcome)
                return False
            # Legacy adapter failures retain the bounded retry behavior.
            retryable = True
            log.exception("AEC tier-2 replacement failed — remaining on raw mic")
            transaction.rollback()
            fresh = None
        finally:
            with self._lock:
                if fresh is not None:
                    self._aec_capture = fresh
                    self._stamp_aec_started("recovery")
                    self._sync_resource_projection(state=ResourceState.LIVE)
        if boundary is not None:
            if fresh is not None:
                try:
                    self._resume_system_boundary()
                except Exception as error:
                    if not typed_handoff:
                        raise
                    gap_outcome = "error"
                    self._retain_aec_handoff_failure(
                        error,
                        token,
                        old_aec=old_aec,
                        handle=transferred_handle,
                        fresh=fresh,
                        restore_old=False,
                    )
                    self._finish_aec_gap(gap_capture, gap_outcome)
                    return False
            try:
                boundary.flush_events()
            except Exception as error:
                if not typed_handoff:
                    raise
                gap_outcome = "error"
                self._retain_aec_handoff_failure(
                    error,
                    token,
                    old_aec=old_aec,
                    handle=transferred_handle,
                    fresh=fresh,
                    restore_old=False,
                )
                self._finish_aec_gap(gap_capture, gap_outcome)
                return False
        if fresh is None:
            self._tap_routing.clear_qualification()
            if not retryable:
                # The aggregate is gone; no later attempt can rebuild on it.
                self._runtime_status(
                    self._aec_policy.note_tier2_unavailable(), warning=True
                )
            self._finish_aec_gap(gap_capture, gap_outcome)
            return False
        # A fresh instance inherits no alive run, so it cannot clear the
        # give-up budget on its very first alive tick.
        self._aec_policy.note_fresh_capture()
        gap_outcome = "completed"
        self._finish_aec_gap(gap_capture, gap_outcome)
        return True

    def _record_aec_gap_event(self, source: object, phase: str) -> None:
        event = next(
            (
                item
                for item in reversed(getattr(source, "aec_gap_events", ()))
                if item.get("phase") == phase
            ),
            None,
        )
        if event is not None and self._session is not None:
            self._session.append_event(
                {
                    **event,
                    "elapsed": self.elapsed,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )

    def _finish_aec_gap(self, source: object | None, outcome: str) -> None:
        if source is None:
            return
        source.end_aec_gap(outcome)
        self._record_aec_gap_event(source, "end")

    def _retain_aec_handoff_failure(
        self,
        error: Exception,
        token: OperationToken,
        *,
        old_aec: object | None,
        handle: object | None,
        fresh: object | None = None,
        restore_old: bool = True,
    ) -> None:
        self._tap_routing.clear_qualification()
        if restore_old:
            with self._lock:
                self._aec_capture = old_aec
        self._retain_terminal_failure(error)
        if handle is not None:
            # No later owner will start on this aggregate.
            release_held_stream(handle)
        for label, resource in (
            ("transferred-handle", handle),
            ("old-aec", old_aec),
            ("fresh-aec", fresh),
        ):
            if resource is not None:
                self.quarantine_resource(
                    f"{token.operation_id}:{token.generation}:aec-tier2:{label}",
                    operation_id=token.operation_id,
                    generation=token.generation,
                    resource=resource,
                    reason=str(error),
                )

    def _build_fresh_aec(
        self,
        old_aec: object,
        *,
        mic_muted: bool,
        transferred_handle: object | None = None,
        deadline: float | None = None,
        token: OperationToken | None = None,
    ) -> object | None:
        """Transfer the live aggregate handle into a brand-new AEC instance.

        A new object, not stop()/start(): the resampler carriers and AEC3
        adaptive-filter state are stale for a reopened device. Mirrors
        ``ScarecrowApp._build_fresh_aec(reuse_old_handle=True)``, but builds
        through ``_make_aec`` so an injected factory still applies. Returning
        None means stay degraded — never create a second aggregate here.
        """
        self._assert_hardware_open_admitted(token)

        def admitted_factory(handle):
            self._assert_hardware_open_admitted(token)
            capture = self._make_aec(handle)
            self._assert_hardware_open_admitted(token, resource=capture)
            return capture

        if transferred_handle is None:
            prepared = prepare_aec_replacement(
                old_aec,
                admitted_factory,
                mic_muted=mic_muted,
            )
        else:
            prepared = prepare_aec_replacement(
                None,
                admitted_factory,
                mic_muted=mic_muted,
                mic_tap_handle=transferred_handle,
                deadline=deadline,
                admission=lambda resource: self._assert_hardware_open_admitted(
                    token, resource=resource
                ),
                retain_on_failure=True,
            )
        return None if prepared is None else prepared.capture
