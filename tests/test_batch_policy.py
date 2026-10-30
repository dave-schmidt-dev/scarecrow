"""Contracts for policy-only batch state."""

from types import SimpleNamespace

import pytest

from scarecrow.batch_policy import (
    BatchCircuitBreakerPolicy,
    BatchGatePolicy,
    BatchWindowPolicy,
)


def test_window_policy_preserves_source_read_swap_boundaries() -> None:
    policy = BatchWindowPolicy()
    policy.reset(10)
    assert policy.swap("mic", 20) == 10
    assert policy.swap("sys", 30) == 10
    assert policy.mic_start == 20
    assert policy.sys_start == 30
    policy.reset_mic(40)
    assert policy.mic_start == 40
    assert policy.sys_start == 30


def test_breaker_policy_opens_then_allows_one_probe() -> None:
    opened: list[str] = []
    restored: list[str] = []
    policy = BatchCircuitBreakerPolicy(cooldown_start=2.0, cooldown_max=4.0)

    assert not policy.admit(10.0, 3, on_open=lambda: opened.append("open"))
    assert not policy.admit(11.0, 3, on_open=lambda: opened.append("open"))
    assert policy.admit(12.0, 3, on_open=lambda: opened.append("open"))
    policy.settle(12.5, 0, on_restored=lambda: restored.append("restored"))

    assert opened == ["open"]
    assert restored == ["restored"]
    assert policy.opened_at is None


def test_gate_policy_keeps_vad_measurements_pure() -> None:
    cfg = SimpleNamespace(
        SYS_VAD_SILENCE_THRESHOLD=0.2,
        SYS_VAD_MIN_SPEECH_RATIO=0.5,
        VAD_SILENCE_THRESHOLD=0.2,
        VAD_MIN_SPEECH_RATIO=0.25,
        VAD_MIC_ABS_ENERGY_FLOOR=0.002,
    )
    policy = BatchGatePolicy()

    assert policy.system_accepts([0.0, 0.0], cfg) is False
    profile, low_ratio, rescue = policy.mic_low_floor_profile([0.04, 0.04], cfg)
    assert profile is not None
    assert profile.speech_ratio == 0.0
    assert low_ratio == 1.0
    assert rescue is True
    assert policy.absolute_floor_accepts([0.001], 0.002) is False
    assert policy.absolute_floor_accepts([0.001], 0.002, preserve_below_floor=True)


def test_mic_drain_energy_summary_covers_no_silence_and_quiet_speech() -> None:
    """Drain diagnostics retain only numeric VAD evidence for both timelines."""
    no_silence = BatchGatePolicy.mic_drain_energy_summary(
        [0.004] * 300,
        threshold=0.003,
        window_seconds=30.0,
    )
    assert no_silence.chunk_count == 300
    assert no_silence.mean_adjusted_energy == pytest.approx(0.004)
    assert no_silence.max_adjusted_energy == 0.004
    assert no_silence.below_silence_fraction == 0.0
    assert no_silence.longest_below_silence_ms == 0.0
    assert no_silence.primary_speech_fraction == 1.0
    assert no_silence.low_floor_fraction == 1.0

    quiet_speech = BatchGatePolicy.mic_drain_energy_summary(
        [0.001] * 4 + [0.0001] * 6,
        threshold=0.003,
        window_seconds=1.0,
    )
    assert quiet_speech.chunk_count == 10
    assert quiet_speech.mean_adjusted_energy == pytest.approx(0.00046)
    assert quiet_speech.max_adjusted_energy == 0.001
    assert quiet_speech.below_silence_fraction == 1.0
    assert quiet_speech.longest_below_silence_ms == 1000.0
    assert quiet_speech.primary_speech_fraction == 0.0
    assert quiet_speech.low_floor_fraction == 0.4


def test_system_profile_and_accepts_malformed_inputs_never_admit() -> None:
    """Malformed energies and gain never admit speech under any threshold."""
    cfg = SimpleNamespace(
        SYS_VAD_SILENCE_THRESHOLD=0.002,
        SYS_VAD_MAX_THRESHOLD=0.010,
        SYS_VAD_MIN_SPEECH_RATIO=0.05,
        SYS_GAIN=1.0,
    )
    policy = BatchGatePolicy()

    # Empty
    assert policy.system_accepts([], cfg) is False
    eval_empty = policy.system_profile([], cfg)
    assert eval_empty.accepted is False
    assert eval_empty.rejection_reason == "malformed_empty"
    refresh_empty = policy.system_profile([], cfg, refresh_compat=True)
    assert refresh_empty.accepted is False
    assert refresh_empty.rejection_reason == "malformed_empty"

    # NaN / Inf / Negative
    for bad in [[float("nan"), 0.005], [float("inf"), 0.005], [-0.001, 0.005]]:
        assert policy.system_accepts(bad, cfg) is False
        eval_bad = policy.system_profile(bad, cfg)
        assert eval_bad.accepted is False
        assert eval_bad.rejection_reason == "malformed_non_finite_or_negative"
        refresh_bad = policy.system_profile(bad, cfg, refresh_compat=True)
        assert refresh_bad.accepted is False
        assert refresh_bad.rejection_reason == "malformed_non_finite_or_negative"

    # All-zero
    assert policy.system_accepts([0.0, 0.0, 0.0], cfg) is False
    eval_zero = policy.system_profile([0.0, 0.0, 0.0], cfg)
    assert eval_zero.accepted is False
    assert eval_zero.rejection_reason == "all_zero"

    # Invalid gain
    for bad_gain in [-1.0, 0.0, float("nan"), float("inf")]:
        eval_gain = policy.system_profile([0.005] * 10, cfg, gain=bad_gain)
        assert eval_gain.accepted is False
        assert eval_gain.rejection_reason == "invalid_gain"
        refresh_gain = policy.system_profile(
            [0.005] * 10, cfg, gain=bad_gain, refresh_compat=True
        )
        assert refresh_gain.accepted is False
        assert refresh_gain.rejection_reason == "invalid_gain"


def test_system_profile_silence_floor_and_stationary_noise() -> None:
    """Silence fixtures and stationary noise are rejected with content-free reasons."""
    cfg = SimpleNamespace(
        SYS_VAD_SILENCE_THRESHOLD=0.002,
        SYS_VAD_MAX_THRESHOLD=0.010,
        SYS_VAD_MIN_SPEECH_RATIO=0.05,
        SYS_VAD_MAX_STATIONARY_ENERGY=0.010,
    )
    policy = BatchGatePolicy()

    # Steady synthetic silence level ~0.00076
    eval_silence = policy.system_profile([0.00076] * 20, cfg)
    assert eval_silence.accepted is False
    assert eval_silence.rejection_reason == "below_silence_floor"

    # Stationary noise with RMS ~0.002 (ratio < 2.0)
    stationary = [0.00195 + 0.00005 * (i % 3) for i in range(25)]
    eval_noise = policy.system_profile(stationary, cfg)
    assert eval_noise.accepted is False
    assert eval_noise.rejection_reason == "stationary_noise"

    # Quiet speech with genuine dynamic bursts (max 0.006, min 0.0001)
    speech = [0.0001] * 10 + [0.005, 0.006, 0.004, 0.005] + [0.0001] * 10
    eval_speech = policy.system_profile(speech, cfg)
    assert eval_speech.accepted is True
    assert eval_speech.rejection_reason is None
    assert eval_speech.threshold >= 0.002


def test_system_threshold_bounded_relative_to_noise() -> None:
    """Threshold decision is bounded between minimum floor and maximum ceiling."""
    cfg = SimpleNamespace(
        SYS_VAD_SILENCE_THRESHOLD=0.002,
        SYS_VAD_MAX_THRESHOLD=0.010,
    )
    policy = BatchGatePolicy()

    # Pure silence noise floor (~0.0001) bounds up to base_threshold (0.002)
    t_low = policy.system_threshold([0.0001] * 20, cfg)
    assert t_low == pytest.approx(0.002)

    # Moderate noise floor (~0.002) scales noise * 2.5 = 0.005
    t_mid = policy.system_threshold([0.002] * 20, cfg)
    assert t_mid == pytest.approx(0.005)

    # Loud noise floor (~0.006) bounds down to max_threshold (0.010)
    t_high = policy.system_threshold([0.006] * 20, cfg)
    assert t_high == pytest.approx(0.010)


def test_refresh_compatibility_keeps_the_prior_system_boundary_and_gate() -> None:
    """Device refresh retains the former 0.010 boundary and ratio threshold."""
    cfg = SimpleNamespace(
        SYS_VAD_SILENCE_THRESHOLD=0.002,
        SYS_VAD_MAX_THRESHOLD=0.010,
        SYS_VAD_REFRESH_SILENCE_THRESHOLD=0.010,
        SYS_VAD_MIN_SPEECH_RATIO=0.05,
        SYS_GAIN=1.0,
    )
    policy = BatchGatePolicy()
    quiet_dynamic = [0.0002] * 10 + [0.004] * 10

    live = policy.system_profile(quiet_dynamic, cfg)
    refresh = policy.system_profile(quiet_dynamic, cfg, refresh_compat=True)

    assert live.accepted is True
    assert live.threshold == pytest.approx(0.002)
    assert refresh.accepted is False
    assert refresh.threshold == pytest.approx(0.010)
    assert refresh.rejection_reason == "low_speech_ratio"
