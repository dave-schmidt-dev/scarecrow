"""Unit tests for env-var-aware Config fields."""

import pytest

from scarecrow.config import Config


def test_two_column_bucket_seconds_default_is_5(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Config() with no env var returns the default bucket size of 5."""
    monkeypatch.delenv("SCARECROW_TWO_COLUMN_BUCKET_SECONDS", raising=False)
    assert Config().TWO_COLUMN_BUCKET_SECONDS == 5


def test_two_column_bucket_seconds_env_var_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCARECROW_TWO_COLUMN_BUCKET_SECONDS is picked up at instantiation time."""
    monkeypatch.setenv("SCARECROW_TWO_COLUMN_BUCKET_SECONDS", "8")
    assert Config().TWO_COLUMN_BUCKET_SECONDS == 8


def test_two_column_bucket_seconds_invalid_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-integer SCARECROW_TWO_COLUMN_BUCKET_SECONDS raises a clear ValueError."""
    monkeypatch.setenv("SCARECROW_TWO_COLUMN_BUCKET_SECONDS", "abc")
    with pytest.raises(
        ValueError, match="SCARECROW_TWO_COLUMN_BUCKET_SECONDS must be an integer"
    ):
        Config()


def test_two_column_bucket_seconds_empty_string_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty SCARECROW_TWO_COLUMN_BUCKET_SECONDS raises a clear ValueError."""
    monkeypatch.setenv("SCARECROW_TWO_COLUMN_BUCKET_SECONDS", "")
    with pytest.raises(
        ValueError, match="SCARECROW_TWO_COLUMN_BUCKET_SECONDS must be an integer"
    ):
        Config()


def test_mic_cap_exceeds_sys_cap() -> None:
    """Invariant: mic VAD max-buffer (sys-active variant) MUST be strictly
    greater than sys VAD max-buffer.

    If mic drains before sys, the echo filter has no sys content in
    _recent_sys yet and mic bleed leaks through (duplicate transcripts in
    both columns). Observed 2026-06-09 when this invariant was briefly
    violated; see HISTORY.md.
    """
    cfg = Config()
    assert (
        cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE > cfg.SYS_VAD_MAX_BUFFER_SECONDS
    ), (
        f"VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE="
        f"{cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE} must exceed "
        f"SYS_VAD_MAX_BUFFER_SECONDS={cfg.SYS_VAD_MAX_BUFFER_SECONDS} so sys "
        "drains first and populates the echo filter before mic checks it"
    )
