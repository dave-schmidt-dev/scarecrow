"""Unit tests for Config.AEC_ENABLED (Stage C signal-level AEC, default OFF).

Rollback safety for the whole Stage C feature: SCARECROW_AEC unset/false
must keep AEC_ENABLED False so the default behavior is unchanged (INV-safe
rollback per the integration contract's commit-sequencing note).
"""

import pytest

from scarecrow.config import Config


def test_aec_enabled_default_is_false() -> None:
    assert Config().AEC_ENABLED is False


def test_aec_enabled_env_var_override_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_AEC", "true")
    assert Config().AEC_ENABLED is True


def test_aec_enabled_env_var_override_1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_AEC", "1")
    assert Config().AEC_ENABLED is True


def test_aec_enabled_env_var_explicit_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_AEC", "false")
    assert Config().AEC_ENABLED is False


def test_aec_enabled_env_var_override_0(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_AEC", "0")
    assert Config().AEC_ENABLED is False


def test_aec_enabled_invalid_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_AEC", "maybe")
    with pytest.raises(ValueError, match="SCARECROW_AEC must be a boolean"):
        Config()
