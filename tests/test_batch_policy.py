"""Contracts for policy-only batch state."""

from types import SimpleNamespace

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
