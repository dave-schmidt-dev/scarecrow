"""Tiered-AEC-recovery policy, extracted for both capture owners to share.

Only ``ScarecrowHeadlessCaptureOwner`` consumes it today. The TUI still runs
its own copy of this logic, so the two can drift until that swap lands;
TASKS.md row 0a records why it was deferred (four TUI test files assert
against ``ScarecrowApp``'s private recovery attributes and log lines, so the
swap cannot be shown behavior-preserving by running them unmodified).

The TUI (``ScarecrowApp._recover_aec_if_dead``) and the native capture owner
(``ScarecrowHeadlessCaptureOwner.recover_aec_if_dead``) both watch the same
``EchoCancelledCapture`` for the same failure, but until now only the TUI knew
how to act on it: the native owner degraded to the raw mic on its first
dead-AEC observation and never retried, so the Mac app was strictly worse than
the TUI on identical hardware (TASKS.md row 0a).

This module owns the *decision*; each owner keeps its own *effects*. Nothing
here performs IO, touches CoreAudio, or reads a clock of its own — the caller
supplies ``now`` — so the policy that governs an audio-observable behaviour is
exercisable without a device.

Design constraints inherited from the TUI's postmortems, all of which this
policy must keep true (``scarecrow/app.py`` documents each at length):

* Tier 1 reopens only the AEC's own stream against the aggregate that already
  exists. Tier 2 replaces the AEC instance while *reusing* that aggregate
  handle. Neither ever creates an aggregate while the raw recorder is live —
  that is the ``sd._terminate``/``sd._initialize`` path which silently kills
  every other open stream in the process (reverted regression 8ea48bd/c1b65b3,
  guarded by ``scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py``).
* Tier 2 carries its own, much longer backoff, deliberately independent of
  tier 1's fast cadence. A persistently failing tier 1 must not pull tier 2
  onto that ~3s cadence.
* Give-up counters reset only after a *sustained* alive run, so a flap (brief
  revival, then re-death every 2-4s) still climbs to the cap instead of
  resetting the budget forever.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass, field

__all__ = [
    "AECObservation",
    "AECRecoveryDecision",
    "AECRecoveryOutcome",
    "AECRecoveryPolicy",
]

# Seconds without a callback before a warmed-up capture counts as dead. Mirrors
# ScarecrowApp._DEVICE_LOSS_THRESHOLD, and also gates re-entry into recovery.
DEVICE_LOSS_THRESHOLD = 3.0
# A capture instance or reopened stream is judged against its OWN age, never
# the session's: a mid-session replacement must get a fair first callback.
WARMUP_GRACE = 10.0
# Tier 2 runs off tier 1's cadence entirely. See the module docstring.
FULL_REBUILD_BACKOFF = 30.0
# An alive run must last this long before it clears the give-up budget.
RECOVERY_STABLE_SECONDS = 8.0
# Consecutive tier-1 restarts that never stayed alive before abandoning.
MAX_RECOVERY_ATTEMPTS = 3
# Consecutive tier-2 replacements that never reached a live capture.
MAX_REBUILD_ATTEMPTS = 3

EPISODE_WARNING = "Echo cancellation dropped — recovering cleaned mic"
FLAP_ABANDON_WARNING = (
    "Echo cancellation kept dropping — staying on raw mic for the rest of this session"
)
REBUILD_ABANDON_WARNING = (
    "Echo cancellation failed to recover after multiple attempts — staying on "
    "raw mic for the rest of this session"
)
# Tier 2 ran to completion and produced no capture at all: a different fact
# from "kept dropping", because the far-end tee went with it and the user
# should be told system audio is gone, not just that the mic is raw.
UNAVAILABLE_WARNING = (
    "Echo cancellation unavailable — staying on raw mic; system audio remains "
    "unavailable during recovery"
)


class AECRecoveryDecision(enum.Enum):
    """What the owner should do for this tick."""

    NONE = "none"
    # The aggregate legitimately has no far-end audio yet while the physical
    # raw mic is healthy: idle, not dead. Never churn the aggregate for this.
    IDLE = "idle"
    TIER1_RESTART = "tier1_restart"
    TIER2_REPLACE = "tier2_replace"
    # Tier 2 was reached but its own backoff has not elapsed.
    TIER2_THROTTLED = "tier2_throttled"
    # The raw recorder's stream is itself unsettled; replacing the AEC now is
    # the confirmed feedback-loop trigger. Retry on a later tick.
    TIER2_DEFERRED = "tier2_deferred"
    ABANDON_FLAP = "abandon_flap"
    ABANDON_REBUILD = "abandon_rebuild"


@dataclass(frozen=True)
class AECObservation:
    """One tick's reading of the two captures the policy arbitrates between."""

    now: float
    aec_present: bool
    aec_alive: bool
    aec_has_callback: bool
    aec_started_at: float
    # The raw mic is healthy enough that a callback-less aggregate should be
    # read as idle rather than dead.
    raw_healthy: bool = False
    # The raw recorder's own watchdog may restart its stream on the shared
    # mic; tier 2 must not run concurrently with that.
    raw_unsettled: bool = False


@dataclass(frozen=True)
class AECRecoveryOutcome:
    """A decision plus the one warning, if any, that should surface now."""

    decision: AECRecoveryDecision
    warning: str | None = None
    # True only on the tick that opens a failure episode, so an owner can log
    # the verbose "went dead mid-session" line exactly once per episode.
    episode_started: bool = False
    # Set on the tick the proven-alive reading changes, so an owner can log the
    # edge. The ``--debug`` hardware gate reads these edges off the log, and
    # the first observation (from ``None``) is as diagnostic as a death:
    # without it, a capture that came alive on its very first tick is
    # indistinguishable from one that never came alive at all.
    alive_flipped: bool = False
    alive_flipped_from: bool | None = None
    alive_flipped_to: bool | None = None

    @property
    def acts(self) -> bool:
        """True when the owner must actually touch a capture."""
        return self.decision in (
            AECRecoveryDecision.TIER1_RESTART,
            AECRecoveryDecision.TIER2_REPLACE,
        )


# Builds an outcome with this tick's alive-state edge already attached.
_OutcomeFactory = Callable[..., AECRecoveryOutcome]


@dataclass
class AECRecoveryPolicy:
    """Mutable give-up/backoff state for one session's AEC recovery."""

    last_recovery_time: float = 0.0
    last_full_rebuild_time: float = 0.0
    # Warn-once latch for the current failure episode.
    recovery_failing: bool = False
    # Tier-1 restarts that never matured into a sustained alive run.
    recovery_failures: int = 0
    # Tier-2 replacements that never reached a confirmed-alive capture.
    full_rebuild_failures: int = 0
    # Start of the current confirmed-alive run, None while not proven alive.
    alive_since: float | None = None
    abandoned: bool = False
    # Previous tick's proven-alive reading; None until first observed, which
    # lets an owner log the None->True edge rather than silently skipping the
    # first alive observation of a fast-starting capture.
    last_alive_state: bool | None = field(default=None)

    def reset_for_new_session(self) -> None:
        """Clear every latch. Only a genuinely new session may do this."""
        self.last_recovery_time = 0.0
        self.last_full_rebuild_time = 0.0
        self.recovery_failing = False
        self.recovery_failures = 0
        self.full_rebuild_failures = 0
        self.alive_since = None
        self.abandoned = False
        self.last_alive_state = None

    def note_tier1_restarted(self) -> None:
        """The owner's ``restart_stream()`` returned without raising.

        The attempt is only spent here, never when it is dispatched: a restart
        the owner declined to make, or one that raised (see
        ``after_tier1_failure``), revived nothing and must not eat budget.
        """
        self.recovery_failures += 1

    def note_tier2_unavailable(self) -> str:
        """Tier 2 finished and produced no capture. Stop; report why."""
        self.abandoned = True
        return UNAVAILABLE_WARNING

    def note_fresh_capture(self) -> None:
        """A replacement instance was installed: it inherits no alive run.

        Without this a fresh capture would adopt the replaced instance's
        matured ``alive_since`` and clear the give-up budget on its very first
        alive tick, which is exactly how a bad device retries forever.
        """
        self.alive_since = None

    def note_warmup_restarted(self) -> None:
        """A pause/resume (or any re-stamp) restarted the warm-up clock.

        The native owner re-stamps ``_aec_liveness_started_at`` on resume; the
        alive run must not survive the gap, or a capture that was healthy
        before the pause skips its warm-up on the way back. ``last_alive_state``
        deliberately survives: it tracks the *instance*, which is the same one
        after a resume, and clearing it would fabricate a first-observation
        edge in the log for a capture already known to be alive.
        """
        self.alive_since = None

    def warmup_threshold(self, started_at: float, now: float) -> float:
        """Grace for one instance, measured against its own start time."""
        if now - started_at < WARMUP_GRACE:
            return WARMUP_GRACE
        return DEVICE_LOSS_THRESHOLD

    def evaluate(self, obs: AECObservation) -> AECRecoveryOutcome:
        """Decide this tick. Callers apply their own gates first."""
        if self.abandoned:
            return AECRecoveryOutcome(AECRecoveryDecision.NONE)

        flip = self._note_alive_state(obs)

        if obs.aec_present:
            if obs.aec_alive and obs.aec_has_callback:
                if self.alive_since is None:
                    self.alive_since = obs.now
                elif obs.now - self.alive_since >= RECOVERY_STABLE_SECONDS:
                    # Sustained, not a flap: the budget is genuinely earned.
                    self.recovery_failing = False
                    self.recovery_failures = 0
                    self.full_rebuild_failures = 0
                return flip(AECRecoveryDecision.NONE)

            # A flap never matures the stability clock.
            self.alive_since = None
            if obs.now - obs.aec_started_at < self.warmup_threshold(
                obs.aec_started_at, obs.now
            ):
                return flip(AECRecoveryDecision.NONE)
            if obs.aec_alive and not obs.aec_has_callback and obs.raw_healthy:
                return flip(AECRecoveryDecision.IDLE)

        if obs.now - self.last_recovery_time < DEVICE_LOSS_THRESHOLD:
            return flip(AECRecoveryDecision.NONE)
        self.last_recovery_time = obs.now

        episode_started = not self.recovery_failing
        if episode_started:
            self.recovery_failing = True

        warning = EPISODE_WARNING if episode_started else None

        if obs.aec_present:
            if self.recovery_failures >= MAX_RECOVERY_ATTEMPTS:
                self.abandoned = True
                return flip(
                    AECRecoveryDecision.ABANDON_FLAP,
                    warning=FLAP_ABANDON_WARNING,
                    episode_started=episode_started,
                )
            return flip(
                AECRecoveryDecision.TIER1_RESTART,
                warning=warning,
                episode_started=episode_started,
            )

        # No instance to restart: tier 1 never runs, so evaluate tier 2 with
        # the episode warning this tick would otherwise have carried.
        return self._evaluate_tier2(
            obs, warning=warning, episode_started=episode_started, flip=flip
        )

    def after_tier1_failure(self, obs: AECObservation) -> AECRecoveryOutcome:
        """Tier 1's ``restart_stream()`` raised: fall through to tier 2.

        No attempt is charged — the tier-1 budget is spent in
        ``note_tier1_restarted`` and a raise never got that far.
        """
        return self._evaluate_tier2(obs)

    def _note_alive_state(self, obs: AECObservation) -> _OutcomeFactory:
        """Fold the alive-state edge into every outcome this tick returns.

        Returning a factory rather than mutating late keeps the edge attached
        to whichever branch wins: an owner that logs flips only on the ticks it
        also acts would lose exactly the death edge it most needs.
        """
        proven = obs.aec_present and obs.aec_alive and obs.aec_has_callback
        previous = self.last_alive_state
        flipped = previous != proven
        self.last_alive_state = proven

        def build(
            decision: AECRecoveryDecision,
            *,
            warning: str | None = None,
            episode_started: bool = False,
        ) -> AECRecoveryOutcome:
            return AECRecoveryOutcome(
                decision,
                warning=warning,
                episode_started=episode_started,
                alive_flipped=flipped,
                alive_flipped_from=previous if flipped else None,
                alive_flipped_to=proven if flipped else None,
            )

        return build

    def _evaluate_tier2(
        self,
        obs: AECObservation,
        *,
        warning: str | None = None,
        episode_started: bool = False,
        flip: _OutcomeFactory | None = None,
    ) -> AECRecoveryOutcome:
        build = flip if flip is not None else AECRecoveryOutcome
        # Every early return below still carries ``warning``: the episode has
        # already been latched by the caller, so a tick that opens an episode
        # and then throttles is the one and only chance to tell the user the
        # AEC dropped. Dropping it there is the silent fallback INV-6 forbids.
        if obs.now - self.last_full_rebuild_time < FULL_REBUILD_BACKOFF:
            return build(
                AECRecoveryDecision.TIER2_THROTTLED,
                warning=warning,
                episode_started=episode_started,
            )
        if obs.raw_unsettled:
            return build(
                AECRecoveryDecision.TIER2_DEFERRED,
                warning=warning,
                episode_started=episode_started,
            )
        if self.full_rebuild_failures >= MAX_REBUILD_ATTEMPTS:
            self.abandoned = True
            return build(
                AECRecoveryDecision.ABANDON_REBUILD,
                warning=REBUILD_ABANDON_WARNING,
                episode_started=episode_started,
            )
        self.last_full_rebuild_time = obs.now
        self.full_rebuild_failures += 1
        return build(
            AECRecoveryDecision.TIER2_REPLACE,
            warning=warning,
            episode_started=episode_started,
        )
