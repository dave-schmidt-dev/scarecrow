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
