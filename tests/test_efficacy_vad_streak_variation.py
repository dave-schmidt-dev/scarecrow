"""Unit tests for Task C.5's VAD_LOW_FLOOR_STREAK env-var override.

HERMETIC: no daemon, no STT model, no CoreAudio -- constructs bare
``scarecrow.config.Config()`` instances only, monkeypatching
``SCARECROW_VAD_LOW_FLOOR_STREAK`` between them. Verifies the PM-6
requirement that two runs of mode (b)
(``scripts/efficacy_hallucination_corpus.py``) against different streak
values actually resolve DIFFERENT ``Config`` instances -- not a stale or
cached value -- plus the sibling-``SCARECROW_*``-field-style env-parsing
error contract (matching ``SCARECROW_SEGMENT_DURATION_SECONDS`` et al. in
``tests/test_config.py``).
"""

from __future__ import annotations

import pytest

from scarecrow.config import Config


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure no leftover SCARECROW_VAD_LOW_FLOOR_STREAK leaks between tests."""
    monkeypatch.delenv("SCARECROW_VAD_LOW_FLOOR_STREAK", raising=False)


def test_vad_low_floor_streak_default_is_activated_value() -> None:
    """Shipped default (Cluster 2 A2.6 activation, 2026-08-01): 4,
    validated via A1.4/A1.5 measurement + owner manual test."""
    assert Config().VAD_LOW_FLOOR_STREAK == 4


def test_vad_low_floor_streak_env_var_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCARECROW_VAD_LOW_FLOOR_STREAK is picked up at instantiation time."""
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "5")
    assert Config().VAD_LOW_FLOOR_STREAK == 5


def test_vad_low_floor_streak_two_fresh_configs_resolve_differently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM-6: two fresh Config() instances, built with different
    SCARECROW_VAD_LOW_FLOOR_STREAK values in between, must actually resolve
    to different VAD_LOW_FLOOR_STREAK values -- not share a cached or
    module-level value. This is the exact property mode (b)'s per-streak
    sweep (scripts/efficacy_hallucination_corpus.py) depends on: each
    streak in the sweep constructs its own fresh Config() after setting the
    env var, and a stale/cached resolution would silently make every streak
    in the sweep behave identically.
    """
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "1")
    cfg1 = Config()
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "3")
    cfg2 = Config()

    assert cfg1.VAD_LOW_FLOOR_STREAK == 1
    assert cfg2.VAD_LOW_FLOOR_STREAK == 3
    assert cfg1.VAD_LOW_FLOOR_STREAK != cfg2.VAD_LOW_FLOOR_STREAK


def test_vad_low_floor_streak_non_integer_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "abc")
    with pytest.raises(
        ValueError, match="SCARECROW_VAD_LOW_FLOOR_STREAK must be an integer"
    ):
        Config()


def test_vad_low_floor_streak_zero_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "0")
    with pytest.raises(
        ValueError,
        match="SCARECROW_VAD_LOW_FLOOR_STREAK must be a positive integer",
    ):
        Config()


def test_vad_low_floor_streak_negative_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "-1")
    with pytest.raises(
        ValueError,
        match="SCARECROW_VAD_LOW_FLOOR_STREAK must be a positive integer",
    ):
        Config()
