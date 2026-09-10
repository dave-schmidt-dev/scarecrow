"""Policy tests for the shared tiered-AEC-recovery decision module.

Every scenario here was a real field failure first; the comments name which,
because the constants look arbitrary until you know what they are protecting
against. The policy takes its clock as an argument precisely so these can run
without a device — the effects still need hardware, the decisions do not.
"""

from __future__ import annotations

import pytest

from scarecrow.aec_recovery import (
    DEVICE_LOSS_THRESHOLD,
    EPISODE_WARNING,
    FLAP_ABANDON_WARNING,
    FULL_REBUILD_BACKOFF,
    MAX_REBUILD_ATTEMPTS,
    MAX_RECOVERY_ATTEMPTS,
    REBUILD_ABANDON_WARNING,
    RECOVERY_STABLE_SECONDS,
    UNAVAILABLE_WARNING,
    WARMUP_GRACE,
    AECObservation,
    AECRecoveryDecision,
    AECRecoveryPolicy,
)

START = 1000.0


def alive(now: float, *, started_at: float = START, **kw) -> AECObservation:
    return AECObservation(
        now=now,
        aec_present=True,
        aec_alive=True,
        aec_has_callback=True,
        aec_started_at=started_at,
        **kw,
    )


def dead(now: float, *, started_at: float = START, **kw) -> AECObservation:
    return AECObservation(
        now=now,
        aec_present=True,
        aec_alive=False,
        aec_has_callback=False,
        aec_started_at=started_at,
        **kw,
    )


def absent(now: float, *, started_at: float = START, **kw) -> AECObservation:
    return AECObservation(
        now=now,
        aec_present=False,
        aec_alive=False,
        aec_has_callback=False,
        aec_started_at=started_at,
        **kw,
    )


def run_tier1(policy: AECRecoveryPolicy, obs: AECObservation):
    """Evaluate, then charge the attempt the way a successful owner would."""
    outcome = policy.evaluate(obs)
    if outcome.decision is AECRecoveryDecision.TIER1_RESTART:
        policy.note_tier1_restarted()
    return outcome


class TestWarmupGrace:
    def test_cold_start_is_not_a_failure(self) -> None:
        """A capture that has not yet had time to deliver is not dead.

        The whole point of the grace: opening an aggregate takes seconds, and
        treating that silence as death restarts the stream underneath a
        capture that was about to work.
        """
        policy = AECRecoveryPolicy()
        outcome = policy.evaluate(dead(START + WARMUP_GRACE - 0.5))
        assert outcome.decision is AECRecoveryDecision.NONE
        assert policy.recovery_failures == 0

    def test_grace_expiry_releases_recovery(self) -> None:
        policy = AECRecoveryPolicy()
        outcome = policy.evaluate(dead(START + WARMUP_GRACE + 0.1))
        assert outcome.decision is AECRecoveryDecision.TIER1_RESTART

    def test_grace_is_per_instance_not_per_session(self) -> None:
        """A replacement installed 10 minutes in still gets its own 10s.

        Measuring against session elapsed would give a mid-session
        replacement no warm-up at all and restart it instantly, forever.
        """
        policy = AECRecoveryPolicy()
        late = START + 600.0
        assert (
            policy.evaluate(dead(late + 1.0, started_at=late)).decision
            is AECRecoveryDecision.NONE
        )

    def test_warmup_shrinks_to_loss_threshold_once_matured(self) -> None:
        policy = AECRecoveryPolicy()
        assert policy.warmup_threshold(START, START + 1.0) == WARMUP_GRACE
        assert (
            policy.warmup_threshold(START, START + WARMUP_GRACE + 1.0)
            == DEVICE_LOSS_THRESHOLD
        )


class TestIdleVersusDead:
    def test_callbackless_but_alive_with_healthy_raw_is_idle(self) -> None:
        """Silence on the far end is not a fault when nothing is playing.

        Churning the aggregate for an idle tap is how a working session gets
        broken by its own watchdog.
        """
        policy = AECRecoveryPolicy()
        obs = AECObservation(
            now=START + WARMUP_GRACE + 1.0,
            aec_present=True,
            aec_alive=True,
            aec_has_callback=False,
            aec_started_at=START,
            raw_healthy=True,
        )
        assert policy.evaluate(obs).decision is AECRecoveryDecision.IDLE
        assert policy.recovery_failures == 0

    def test_callbackless_without_healthy_raw_is_not_idle(self) -> None:
        policy = AECRecoveryPolicy()
        obs = AECObservation(
            now=START + WARMUP_GRACE + 1.0,
            aec_present=True,
            aec_alive=True,
            aec_has_callback=False,
            aec_started_at=START,
            raw_healthy=False,
        )
        assert policy.evaluate(obs).decision is AECRecoveryDecision.TIER1_RESTART


class TestTier1Flap:
    def test_gives_up_after_max_attempts(self) -> None:
        """The 2026-07-23 Bluetooth-switch storm.

        Each restart briefly succeeded and died again seconds later. Any
        reset-on-first-alive rule lets that loop run for the whole session.
        """
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        for attempt in range(MAX_RECOVERY_ATTEMPTS):
            outcome = run_tier1(policy, dead(now))
            assert outcome.decision is AECRecoveryDecision.TIER1_RESTART, attempt
            now += DEVICE_LOSS_THRESHOLD + 0.1
        outcome = policy.evaluate(dead(now))
        assert outcome.decision is AECRecoveryDecision.ABANDON_FLAP
        assert outcome.warning == FLAP_ABANDON_WARNING
        assert policy.abandoned is True

    def test_brief_revival_does_not_refund_the_budget(self) -> None:
        """One alive tick between deaths is the flap signature, not recovery."""
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        for _ in range(MAX_RECOVERY_ATTEMPTS):
            run_tier1(policy, dead(now))
            now += 1.0
            policy.evaluate(alive(now))  # brief revival
            now += DEVICE_LOSS_THRESHOLD + 0.1
        assert policy.recovery_failures == MAX_RECOVERY_ATTEMPTS
        assert policy.evaluate(dead(now)).decision is AECRecoveryDecision.ABANDON_FLAP

    def test_sustained_alive_run_clears_the_budget(self) -> None:
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        run_tier1(policy, dead(now))
        assert policy.recovery_failures == 1
        now += 1.0
        policy.evaluate(alive(now))  # starts the stability clock
        policy.evaluate(alive(now + RECOVERY_STABLE_SECONDS - 0.1))
        assert policy.recovery_failures == 1, "not sustained long enough yet"
        policy.evaluate(alive(now + RECOVERY_STABLE_SECONDS + 0.1))
        assert policy.recovery_failures == 0
        assert policy.recovery_failing is False

    def test_entry_backoff_rate_limits_attempts(self) -> None:
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        first = run_tier1(policy, dead(now))
        assert first.decision is AECRecoveryDecision.TIER1_RESTART
        assert (
            policy.evaluate(dead(now + DEVICE_LOSS_THRESHOLD - 0.1)).decision
            is AECRecoveryDecision.NONE
        )

    def test_failed_restart_does_not_consume_an_attempt(self) -> None:
        """A raise revived nothing, so it must not eat tier-1 budget."""
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        assert policy.evaluate(dead(now)).decision is AECRecoveryDecision.TIER1_RESTART
        # Owner's restart_stream() raised: no note_tier1_restarted() call.
        outcome = policy.after_tier1_failure(dead(now))
        assert outcome.decision is AECRecoveryDecision.TIER2_REPLACE
        assert policy.recovery_failures == 0


class TestTier2:
    def test_absent_capture_goes_straight_to_replacement(self) -> None:
        policy = AECRecoveryPolicy()
        outcome = policy.evaluate(absent(START + WARMUP_GRACE + 1.0))
        assert outcome.decision is AECRecoveryDecision.TIER2_REPLACE
        assert outcome.warning == EPISODE_WARNING

    def test_backoff_is_independent_of_tier1_cadence(self) -> None:
        """Tier 1 failing every ~3s must not drag tier 2 onto that cadence.

        Rebuilding the AEC is expensive and touches the shared device; the
        long backoff is the only thing keeping a bad device from being
        rebuilt continuously.
        """
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        assert (
            policy.evaluate(absent(now)).decision is AECRecoveryDecision.TIER2_REPLACE
        )
        now += DEVICE_LOSS_THRESHOLD + 0.1
        assert (
            policy.evaluate(absent(now)).decision is AECRecoveryDecision.TIER2_THROTTLED
        )
        now = START + WARMUP_GRACE + 1.0 + FULL_REBUILD_BACKOFF + 0.1
        assert (
            policy.evaluate(absent(now)).decision is AECRecoveryDecision.TIER2_REPLACE
        )

    def test_throttled_tick_still_reports_the_episode(self) -> None:
        """INV-6: a drop the user is never told about is the silent fallback.

        The episode latch flips on the tick that opens the episode whether or
        not that tick can act, so the warning has to ride the throttled
        outcome — there is no later tick that will carry it.
        """
        policy = AECRecoveryPolicy()
        policy.last_full_rebuild_time = START + WARMUP_GRACE
        outcome = policy.evaluate(absent(START + WARMUP_GRACE + 1.0))
        assert outcome.decision is AECRecoveryDecision.TIER2_THROTTLED
        assert outcome.warning == EPISODE_WARNING
        assert outcome.episode_started is True

    def test_unsettled_raw_recorder_defers_replacement(self) -> None:
        """Replacing the AEC while the raw stream is restarting is the
        confirmed feedback-loop trigger: both fight over the same device."""
        policy = AECRecoveryPolicy()
        outcome = policy.evaluate(
            absent(START + WARMUP_GRACE + 1.0, raw_unsettled=True)
        )
        assert outcome.decision is AECRecoveryDecision.TIER2_DEFERRED
        assert policy.full_rebuild_failures == 0
        assert policy.last_full_rebuild_time == 0.0, "a deferral is not an attempt"

    def test_gives_up_after_max_rebuilds(self) -> None:
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        for attempt in range(MAX_REBUILD_ATTEMPTS):
            assert (
                policy.evaluate(absent(now)).decision
                is AECRecoveryDecision.TIER2_REPLACE
            ), attempt
            now += FULL_REBUILD_BACKOFF + 0.1
        outcome = policy.evaluate(absent(now))
        assert outcome.decision is AECRecoveryDecision.ABANDON_REBUILD
        assert outcome.warning == REBUILD_ABANDON_WARNING
        assert policy.abandoned is True

    def test_unavailable_completion_abandons_with_its_own_message(self) -> None:
        """Built nothing at all: the far-end tee went too, so say so."""
        policy = AECRecoveryPolicy()
        assert policy.note_tier2_unavailable() == UNAVAILABLE_WARNING
        assert policy.abandoned is True


class TestAbandonLatch:
    def test_abandon_survives_later_ticks(self) -> None:
        policy = AECRecoveryPolicy()
        policy.abandoned = True
        assert policy.evaluate(dead(START + 600.0)).decision is AECRecoveryDecision.NONE
        assert (
            policy.evaluate(alive(START + 600.0)).decision is AECRecoveryDecision.NONE
        )
        assert policy.abandoned is True, "an alive tick must not un-abandon"

    def test_only_a_new_session_clears_it(self) -> None:
        policy = AECRecoveryPolicy()
        policy.abandoned = True
        policy.recovery_failures = MAX_RECOVERY_ATTEMPTS
        policy.full_rebuild_failures = MAX_REBUILD_ATTEMPTS
        policy.last_recovery_time = START + 1.0
        policy.last_full_rebuild_time = START + 2.0
        policy.recovery_failing = True
        policy.alive_since = START + 3.0
        policy.last_alive_state = False
        policy.reset_for_new_session()
        assert policy.abandoned is False
        assert policy.recovery_failures == 0
        assert policy.full_rebuild_failures == 0
        assert policy.last_recovery_time == 0.0
        assert policy.last_full_rebuild_time == 0.0
        assert policy.recovery_failing is False
        assert policy.alive_since is None
        assert policy.last_alive_state is None
        assert (
            policy.evaluate(dead(START + WARMUP_GRACE + 1.0)).decision
            is AECRecoveryDecision.TIER1_RESTART
        )


class TestFreshCaptureAndResume:
    def test_replacement_does_not_inherit_a_matured_alive_run(self) -> None:
        """Otherwise the new instance clears the budget on its first tick,
        which re-arms an unbounded retry loop on a genuinely bad device."""
        policy = AECRecoveryPolicy()
        policy.recovery_failures = 2
        policy.alive_since = START
        policy.note_fresh_capture()
        assert policy.alive_since is None
        policy.evaluate(alive(START + 100.0, started_at=START + 99.0))
        assert policy.recovery_failures == 2

    def test_resume_restarts_warmup_without_faking_a_first_observation(self) -> None:
        """The instance is the same one across a pause, so its alive-state
        history is real; only the warm-up clock restarts."""
        policy = AECRecoveryPolicy()
        policy.evaluate(alive(START + 1.0))
        assert policy.last_alive_state is True
        policy.note_warmup_restarted()
        assert policy.alive_since is None
        assert policy.last_alive_state is True
        resumed = START + 300.0
        assert (
            policy.evaluate(dead(resumed + 1.0, started_at=resumed)).decision
            is AECRecoveryDecision.NONE
        ), "resume re-stamps the warm-up clock"


class TestAliveFlipReporting:
    def test_first_observation_is_reported_as_an_edge(self) -> None:
        """The --debug hardware gate reads these off the log; without the
        None edge, alive-on-first-tick and never-alive look identical."""
        policy = AECRecoveryPolicy()
        outcome = policy.evaluate(alive(START + 1.0))
        assert outcome.alive_flipped is True
        assert outcome.alive_flipped_from is None
        assert outcome.alive_flipped_to is True

    def test_steady_state_reports_no_edge(self) -> None:
        policy = AECRecoveryPolicy()
        policy.evaluate(alive(START + 1.0))
        assert policy.evaluate(alive(START + 2.0)).alive_flipped is False

    def test_death_edge_rides_the_acting_outcome(self) -> None:
        policy = AECRecoveryPolicy()
        policy.evaluate(alive(START + 1.0))
        outcome = policy.evaluate(dead(START + WARMUP_GRACE + 1.0))
        assert outcome.decision is AECRecoveryDecision.TIER1_RESTART
        assert (outcome.alive_flipped_from, outcome.alive_flipped_to) == (True, False)


class TestEpisodeWarningOnce:
    def test_warning_is_emitted_once_per_episode(self) -> None:
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        first = run_tier1(policy, dead(now))
        assert first.warning == EPISODE_WARNING
        assert first.episode_started is True
        now += DEVICE_LOSS_THRESHOLD + 0.1
        second = run_tier1(policy, dead(now))
        assert second.decision is AECRecoveryDecision.TIER1_RESTART
        assert second.warning is None
        assert second.episode_started is False

    def test_a_new_episode_warns_again_after_sustained_recovery(self) -> None:
        policy = AECRecoveryPolicy()
        now = START + WARMUP_GRACE + 1.0
        run_tier1(policy, dead(now))
        now += 1.0
        policy.evaluate(alive(now))
        policy.evaluate(alive(now + RECOVERY_STABLE_SECONDS + 0.1))
        now += RECOVERY_STABLE_SECONDS + DEVICE_LOSS_THRESHOLD + 1.0
        assert policy.evaluate(dead(now)).warning == EPISODE_WARNING


if __name__ == "__main__":  # pragma: no cover - convenience
    raise SystemExit(pytest.main([__file__, "-q"]))
