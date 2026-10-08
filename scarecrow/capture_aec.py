"""Shared AEC replacement transaction effects.

The recovery policy remains pure in :mod:`scarecrow.aec_recovery`.  This
module owns only the effectful handoff common to the TUI and native adapters:
transfer the one existing Process Tap handle, start one replacement capture,
carry mute state, and close an uncommitted replacement on failure.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from scarecrow import capture, capture_factories
from scarecrow.aec_recovery import (
    AECObservation,
    AECRecoveryDecision,
    AECRecoveryOutcome,
)
from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_lifecycle import OperationKind

log = logging.getLogger(__name__)


class AECReplacementError(RuntimeError):
    """A replacement could not become a live AEC capture."""

    def __init__(self, message, *, mic_tap_handle=None, capture=None):
        super().__init__(message)
        self.mic_tap_handle = mic_tap_handle
        self.capture = capture


_UNSET_HANDLE = object()


@dataclass(frozen=True, slots=True)
class PreparedAECReplacement:
    """One replacement AEC and the handle transferred into it."""

    capture: object
    mic_tap_handle: object

    def resources(self) -> tuple[object, ...]:
        return (self.capture,)


class AECReplacementTransaction(DeviceRebuildTransaction):
    """Device transaction specialized for one aggregate-backed AEC swap."""

    def __init__(self, *, prepare: Callable[[], object]) -> None:
        super().__init__(
            prepare=prepare,
            resources=lambda result: (
                result.resources()
                if isinstance(result, PreparedAECReplacement)
                else (() if result is None else (result,))
            ),
            label="AEC replacement",
        )


def prepare_aec_replacement(
    old_aec: object | None,
    build: Callable[[object], object],
    *,
    mic_muted: bool = False,
    mic_tap_handle: object = _UNSET_HANDLE,
    deadline: float | None = None,
    admission: Callable[[object | None], None] | None = None,
    retain_on_failure: bool = False,
) -> PreparedAECReplacement | None:
    """Transfer the existing tap handle into one fresh, started AEC.

    ``None`` is a deliberate degraded result when no old capture or handle is
    available.  It never creates a second aggregate as a fallback.
    """
    if mic_tap_handle is _UNSET_HANDLE and old_aec is None:
        log.warning("AEC replacement has no old capture/aggregate")
        return None
    if mic_tap_handle is _UNSET_HANDLE:
        try:
            from scarecrow.aec_capture import EchoCancelledCapture

            if isinstance(old_aec, EchoCancelledCapture):
                handle = old_aec.detach_mic_tap_handle(deadline=deadline)
            else:
                handle = old_aec.detach_mic_tap_handle()
        except Exception:
            if not retain_on_failure:
                with contextlib.suppress(Exception):
                    old_aec.stop()
            raise
    else:
        handle = mic_tap_handle
    if handle is None:
        log.warning("AEC replacement has no aggregate handle")
        return None
    try:
        fresh = build(handle)
    except Exception as error:
        if retain_on_failure:
            raise AECReplacementError(
                "AEC replacement build failed",
                mic_tap_handle=handle,
            ) from error
        # The handle has already left the old object.  Give the old adapter a
        # chance to close any remaining stream state before the failed handoff
        # is reported; never leave a detached aggregate owner behind.
        with contextlib.suppress(Exception):
            old_aec.stop()
        raise
    try:
        if admission is not None:
            admission(fresh)
        fresh.start()
        if admission is not None:
            admission(fresh)
        if not bool(getattr(fresh, "is_alive", False)):
            raise AECReplacementError("AEC replacement did not open a live stream")
        if mic_muted:
            if admission is not None:
                admission(fresh)
            fresh.pause(mic=True, far=False)
            if admission is not None:
                admission(fresh)
    except Exception as error:
        if retain_on_failure:
            raise AECReplacementError(
                "AEC replacement start failed",
                mic_tap_handle=handle,
                capture=fresh,
            ) from error
        with contextlib.suppress(Exception):
            fresh.stop()
        raise
    return PreparedAECReplacement(capture=fresh, mic_tap_handle=handle)


__all__ = [
    "AECReplacementError",
    "AECReplacementTransaction",
    "PreparedAECReplacement",
    "prepare_aec_replacement",
]


# Stateful AEC recovery effects receive the app as an explicit adapter.
def build_fresh_aec(
    old_aec,
    cfg,
    mic_muted,
    *,
    mic_tap_handle=None,
    reuse_old_handle=False,
    far_sink_holder=None,
    aec_factory=None,
):
    """Stop the old AEC capture and build a FRESH one (worker-thread only).

    Must be a new object, not stop()->start(): the resampler carries and
    the AEC3 adaptive-filter state are stale for a rebuilt device. Runs off
    the event loop (INV-3) because stream handoff and stream open can block.
    Topology/device-refresh callers pass a pre-built handle after stopping
    the old streams; tier-2 recovery transfers the old handle before
    replacing only the AEC instance.

    ``reuse_old_handle`` is used only by tier-2 recovery. It transfers the
    old capture's live mic-tap handle before teardown and passes it to the
    replacement, preventing a second aggregate creation while the raw mic
    remains open. If the old capture or handle is absent, return ``None``;
    recovery must remain degraded rather than let ``start()`` create a new
    aggregate against live raw input. Direct/test callers that leave this
    flag false retain the standalone construction behavior.
    """
    if reuse_old_handle:

        def _build(handle):
            factory = aec_factory or capture_factories.fresh_aec_factory
            return factory(
                mic_tap_handle=handle,
                cfg=cfg,
                far_sink_holder=far_sink_holder,
            )

        try:
            prepared = prepare_aec_replacement(old_aec, _build, mic_muted=mic_muted)
        except AECReplacementError:
            log.warning(
                "AEC tier-2 replacement did not open a live stream — "
                "remaining on raw mic"
            )
            return None
        if prepared is None:
            return None
        return prepared.capture
    elif old_aec is not None:
        with contextlib.suppress(Exception):
            old_aec.stop()
    factory = aec_factory or capture_factories.fresh_aec_factory
    if mic_tap_handle is not None:
        fresh = factory(
            mic_tap_handle=mic_tap_handle,
            cfg=cfg,
            far_sink_holder=far_sink_holder,
        )
    else:
        fresh = factory(cfg=cfg, far_sink_holder=far_sink_holder)
    try:
        fresh.start()
        if reuse_old_handle and not fresh.is_alive:
            log.warning(
                "AEC tier-2 replacement did not open a live stream — "
                "remaining on raw mic"
            )
            with contextlib.suppress(Exception):
                fresh.stop()
            return None
        if mic_muted:
            fresh.pause(mic=True, far=False)
    except Exception:
        with contextlib.suppress(Exception):
            fresh.stop()
        raise
    return fresh


def _recover_aec_if_dead(app) -> None:
    """Apply shared AEC-recovery decisions through the TUI adapter."""
    if app._mic_muted or app.state is not app.state.__class__.RECORDING:
        return
    if app._capture_busy or app._aec_policy.abandoned:
        return

    aec = app._runtime_capture.resource_view.aec
    raw = app._runtime_capture.resource_view.mic
    now = time.monotonic()
    raw_threshold = (
        app._warmup_threshold(raw._start_monotonic, now)
        if raw is not None
        else app._DEVICE_LOSS_THRESHOLD
    )
    raw_healthy = bool(
        raw is not None
        and raw.has_received_callback
        and not raw.is_stream_dead
        and raw.seconds_since_last_callback < raw_threshold
    )
    raw_unsettled = bool(
        raw is not None
        and (
            not raw.has_received_callback
            or raw.seconds_since_last_callback >= raw_threshold
        )
    )
    obs = AECObservation(
        now=now,
        aec_present=aec is not None,
        aec_alive=bool(getattr(aec, "is_alive", False)),
        aec_has_callback=bool(getattr(aec, "has_received_callback", False)),
        aec_started_at=app._aec_started_at,
        raw_healthy=raw_healthy,
        raw_unsettled=raw_unsettled,
    )
    outcome = app._aec_policy.evaluate(obs)
    _log_aec_recovery_outcome(app, outcome, obs)
    _surface_aec_recovery_warning(app, outcome)

    if outcome.decision is AECRecoveryDecision.TIER1_RESTART:
        recover_aec_tier1(app, aec, obs)
    elif outcome.decision is AECRecoveryDecision.TIER2_REPLACE:
        recover_aec_tier2(app)


def recover_aec_tier1(app, aec: object | None, obs: AECObservation) -> None:
    """Restart the existing AEC stream or fall through to tier 2."""
    if aec is None:
        return
    log.debug("watchdog tag=aec event=restart_call t=%.3f", obs.now)
    try:
        aec.restart_stream(on_phase=app._plane.restart_phase_logger("aec"))
    except Exception:
        log.exception(
            "AEC tier-1 restart_stream failed — falling back to an AEC replacement"
        )
        outcome = app._aec_policy.after_tier1_failure(obs)
        _log_aec_recovery_outcome(app, outcome, obs)
        _surface_aec_recovery_warning(app, outcome)
        if outcome.decision is AECRecoveryDecision.TIER2_REPLACE:
            recover_aec_tier2(app)
        return
    app._aec_policy.note_tier1_restarted()
    app._stamp_aec_started("tier1_restart", at=obs.now)


def _recover_aec_tier2(app) -> None:
    """Replace AEC off-loop while keeping raw-mic fallback and its handle."""
    old_aec = app._runtime_capture.resource_view.aec
    mic_muted = app._mic_muted
    cfg = app._cfg
    app._capture_busy = True
    app._runtime_capture.update_resources(aec=None)

    gap_capture = app._plane.start_aec_tee_gap()

    def blocking():
        return build_fresh_aec(
            old_aec,
            cfg,
            mic_muted,
            reuse_old_handle=True,
            far_sink_holder=app._runtime_capture.resource_view.aggregate,
            aec_factory=app._factories.aec_factory,
        )

    transaction = AECReplacementTransaction(prepare=blocking)

    def done(fresh_aec) -> None:
        outcome = "completed"
        try:
            if fresh_aec is None:
                outcome = "unavailable"
                app._plane.clear_far_sink_target()
                app._runtime_capture.update_resources(aec=None)
                app._capture_busy = False
                message = app._aec_policy.note_tier2_unavailable()
                log.warning("%s", message)
                app._warn_transcript(message)
                app._set_status(message, error=True)
                return
            transaction.commit()
            app._runtime_capture.update_resources(aec=fresh_aec)
            capture._remember_aggregate_sample_rate(app, fresh_aec)
            app._stamp_aec_started("recovery")
            app._aec_policy.note_fresh_capture()
            app._plane.set_far_sink_target(app._runtime_capture.resource_view.system)
            app._capture_busy = False
        except Exception:
            outcome = "error"
            app._plane.clear_far_sink_target()
            app._runtime_capture.update_resources(aec=None)
            app._capture_busy = False
            raise
        finally:
            app._plane.end_aec_tee_gap(gap_capture, outcome)

    def failed(exc) -> None:
        log.exception("AEC recovery rebuild failed", exc_info=exc)
        app._plane.clear_far_sink_target()
        app._runtime_capture.update_resources(aec=None)
        app._capture_busy = False
        app._plane.end_aec_tee_gap(gap_capture, "error")

    try:
        from scarecrow.capture_lifecycle import _dispatch_rebuild_operation

        _dispatch_rebuild_operation(
            app,
            OperationKind.AEC_REPLACEMENT,
            transaction,
            done,
            failed,
            operation_id=f"aec-replacement-{time.monotonic_ns()}",
            label="aec_recovery",
        )
    except Exception as exc:
        failed(exc)


recover_aec_if_dead = _recover_aec_if_dead
recover_aec_tier2 = _recover_aec_tier2


def _stamp_aec_started(app, reason: str, at: float | None = None) -> None:
    """Stamp the current AEC instance's warm-up clock and log the event.

    ``_aec_started_at`` is the anchor every AEC warm-up grace check is
    measured against (``_recover_aec_if_dead``: ``now -
    app._aec_started_at < threshold``), but until 2026-08-06 it was
    assigned at four sites and logged at none — so ``debug.log`` recorded
    when a capture first PROVED alive (``event=alive_flip from=False
    to=True``) with nothing to subtract it from. Warm-up duration was
    therefore not measurable from a log; it could only be approximated
    from the session banner, and only for a cold start.

    Emitting the stamp here closes that gap and follows the existing
    Task B.1 watchdog schema (``tag=<sys|aec> event=<name> t=<monotonic,
    ms precision>``) so these lines interleave with the ``alive_flip`` /
    ``restart_call`` / ``settle_defer`` lines on one timeline.

    ``reason`` names WHICH of the five reset paths ran — that distinction
    is what the cold-start grace turns on, since only ``cold_start`` has
    session-elapsed approximately equal to instance age. The other four
    reset a young clock at an arbitrary session elapsed. Note
    ``tier1_restart`` resets the clock WITHOUT constructing a new capture
    (the existing instance's stream is reopened in place), so it is the
    one reason where "instance age" means stream age, not object age.

    ``at`` lets a caller that already computed a ``time.monotonic()`` for
    the current tick pass it in, so the stamp lands on exactly that tick's
    clock rather than a few microseconds later — behavior-preserving for
    the tier-1 path, which stamped the tick's own ``now``.
    """
    app._aec_started_at = time.monotonic() if at is None else at
    log.debug(
        "watchdog tag=aec event=start reason=%s t=%.3f elapsed=%s",
        reason,
        app._aec_started_at,
        getattr(app, "_elapsed", None),
    )


def _log_aec_recovery_outcome(
    app, outcome: AECRecoveryOutcome, obs: AECObservation
) -> None:
    """Preserve the watchdog event schema while policy owns transitions."""
    if outcome.alive_flipped:
        log.debug(
            "watchdog tag=aec event=alive_flip from=%s to=%s t=%.3f",
            outcome.alive_flipped_from,
            outcome.alive_flipped_to,
            obs.now,
        )
    if outcome.decision not in (AECRecoveryDecision.NONE, AECRecoveryDecision.IDLE):
        log.debug("watchdog tag=aec event=%s t=%.3f", outcome.decision.value, obs.now)


def _surface_aec_recovery_warning(app, outcome: AECRecoveryOutcome) -> None:
    """Keep UI warning effects outside the shared hardware-free policy."""
    if outcome.warning is None:
        return
    if outcome.episode_started:
        log.warning(
            "Signal-level AEC went dead mid-session — STT was falling back "
            "to the raw (uncancelled) mic; attempting recovery"
        )
    else:
        log.warning("%s", outcome.warning)
    app._warn_transcript(outcome.warning)


# Compatibility names used by the thin TUI adapter.  The implementation stays
# in this module so recovery policy/effects do not re-enter ``app.py``.
stamp_aec_started = _stamp_aec_started
log_aec_recovery_outcome = _log_aec_recovery_outcome
surface_aec_recovery_warning = _surface_aec_recovery_warning
