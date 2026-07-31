"""Unit tests for Config.AEC_ENABLED (signal-level AEC, default ON).

Signal-level AEC replaced the old transcript-level echo suppression and is
now the default: SCARECROW_AEC unset must leave AEC_ENABLED True.
SCARECROW_AEC still supports an explicit opt-out (false/0) for
rollback/debugging.
"""

import pytest

from scarecrow.config import Config


def test_aec_enabled_default_is_true() -> None:
    assert Config().AEC_ENABLED is True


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


def test_aec_capture_corpus_default_is_false() -> None:
    assert Config().AEC_CAPTURE_CORPUS is False


def test_aec_capture_corpus_env_var_override_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_CAPTURE_CORPUS", "true")
    assert Config().AEC_CAPTURE_CORPUS is True


def test_aec_capture_corpus_env_var_override_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_CAPTURE_CORPUS", "1")
    assert Config().AEC_CAPTURE_CORPUS is True


def test_aec_capture_corpus_env_var_override_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_CAPTURE_CORPUS", "false")
    assert Config().AEC_CAPTURE_CORPUS is False


def test_aec_capture_corpus_env_var_override_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_CAPTURE_CORPUS", "0")
    assert Config().AEC_CAPTURE_CORPUS is False


def test_aec_capture_corpus_invalid_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_CAPTURE_CORPUS", "maybe")
    with pytest.raises(
        ValueError, match="SCARECROW_AEC_CAPTURE_CORPUS must be a boolean"
    ):
        Config()
