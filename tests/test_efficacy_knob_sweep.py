"""Unit tests for the generalized ``--knob FIELD=v1,v2,...`` sweep (Task A0.2, PM-4).

HERMETIC: no daemon, no STT model, no CoreAudio, no corpus on disk --
exercises only the CLI-parsing / config-resolution units in
``scripts/efficacy_hallucination_corpus.py``:

  * ``_coerce_knob_value`` -- coerces a CLI string to a
    ``scarecrow.config.Config`` field's declared type via
    ``dataclasses.fields`` introspection (the generalization of what was a
    hardcoded ``int(streak)`` coercion).
  * ``_resolve_fresh_config_for_field`` -- the generalization of
    ``_resolve_fresh_config_for_streak``: sets ``SCARECROW_<FIELD>`` and
    proves a fresh ``Config()`` actually resolved it (PM-6 round-trip
    check), for ANY scalar field, not just ``VAD_LOW_FLOOR_STREAK``.
  * ``_parse_knob_arg`` -- the ``--knob`` argparse ``type=`` callback.
  * ``_resolve_knob_selection`` -- precedence among ``--knob`` and the
    deprecated ``--streak``/``--sweep`` aliases.

Same class of test as ``tests/test_efficacy_vad_streak_variation.py`` (which
covers ``Config``'s own env-var parsing) and
``tests/test_efficacy_corpus_schema.py`` (which covers this script's other
hermetic unit, ``check_corpus_schema``) -- this file covers the sweep
machinery those two don't.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

# Mirror the import mechanism from tests/test_cleanup.py /
# tests/test_efficacy_corpus_schema.py / tests/test_efficacy_speech_preservation.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from efficacy_hallucination_corpus import (  # noqa: E402
    _coerce_knob_value,
    _parse_knob_arg,
    _print_sweep_table,
    _resolve_fresh_config_for_field,
    _resolve_knob_selection,
)

from scarecrow.config import Config  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No leftover SCARECROW_* env vars from this file's --knob overrides
    should leak into other tests (mirrors
    tests/test_efficacy_vad_streak_variation.py's fixture)."""
    for name in (
        "SCARECROW_VAD_LOW_FLOOR_STREAK",
        "SCARECROW_PDF_RENDER_TIMEOUT_SECONDS",
        "SCARECROW_PDF_REPORT_ENABLED",
        "SCARECROW_VAD_SILENCE_THRESHOLD",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# _coerce_knob_value -- CLI string -> Config field's declared type.
# ---------------------------------------------------------------------------


def test_coerce_knob_value_float_field_coerces_string_to_float() -> None:
    """The gate's exact example: "0.001" -> 0.001 as a real float, not a
    string left untouched and not silently truncated to 0."""
    result = _coerce_knob_value("PDF_RENDER_TIMEOUT_SECONDS", "0.001")
    assert result == 0.001
    assert isinstance(result, float)
    assert not isinstance(result, str)


def test_coerce_knob_value_int_field_coerces_string_to_int() -> None:
    result = _coerce_knob_value("VAD_LOW_FLOOR_STREAK", "3")
    assert result == 3
    assert isinstance(result, int)


def test_coerce_knob_value_bool_field_accepts_common_spellings() -> None:
    for spelling, expected in [
        ("true", True),
        ("True", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ]:
        result = _coerce_knob_value("PDF_REPORT_ENABLED", spelling)
        assert result is expected, f"{spelling!r} -> {result!r}, expected {expected!r}"


def test_coerce_knob_value_invalid_int_raises_clear_value_error() -> None:
    """Invalid input for an int field must be rejected HERE, at
    coercion/argument-resolution time, with an actionable ValueError --
    never surface as a bare TypeError deep in the gated drain path
    (_soft_drain_mic / _boundary_drain_*), per the gate's "no TypeError at
    gated drain" requirement."""
    with pytest.raises(ValueError, match="not a valid integer") as exc_info:
        _coerce_knob_value("VAD_LOW_FLOOR_STREAK", "not-a-number")
    assert not isinstance(exc_info.value, TypeError)


def test_coerce_knob_value_invalid_float_raises_clear_value_error() -> None:
    with pytest.raises(ValueError, match="not a valid float"):
        _coerce_knob_value("PDF_RENDER_TIMEOUT_SECONDS", "not-a-number")


def test_coerce_knob_value_invalid_bool_raises_clear_value_error() -> None:
    with pytest.raises(ValueError, match="not a valid boolean"):
        _coerce_knob_value("PDF_REPORT_ENABLED", "maybe")


def test_coerce_knob_value_unknown_field_raises_value_error() -> None:
    with pytest.raises(ValueError, match="is not a scarecrow"):
        _coerce_knob_value("NOT_A_REAL_FIELD", "1")


def test_coerce_knob_value_unsupported_field_type_raises_value_error() -> None:
    """Path-typed fields (e.g. DEFAULT_RECORDINGS_DIR) aren't meaningful
    sweep knobs for this harness -- rejected by declared type, clearly,
    rather than attempting (and failing unpredictably at) a Path(str)
    coercion."""
    with pytest.raises(ValueError, match="doesn't support"):
        _coerce_knob_value("DEFAULT_RECORDINGS_DIR", "/tmp/somewhere")


def test_coerce_knob_value_str_field_passes_through() -> None:
    result = _coerce_knob_value("SUMMARIZER_BACKEND", "gguf")
    assert result == "gguf"
    assert isinstance(result, str)


# ---------------------------------------------------------------------------
# _resolve_fresh_config_for_field -- env override + fresh Config() round-trip.
# ---------------------------------------------------------------------------


def test_resolve_fresh_config_for_field_float_round_trip() -> None:
    """PM-6 for a non-int field: a fresh Config() actually resolves the
    swept float value, not a stale/cached one."""
    cfg, coerced_value = _resolve_fresh_config_for_field(
        "PDF_RENDER_TIMEOUT_SECONDS", "0.001"
    )
    assert coerced_value == 0.001
    assert cfg.PDF_RENDER_TIMEOUT_SECONDS == 0.001
    assert isinstance(cfg, Config)


def test_resolve_fresh_config_for_field_int_round_trip() -> None:
    """Same property proven for VAD_LOW_FLOOR_STREAK -- the original,
    pre-generalization behavior must still hold."""
    cfg, coerced_value = _resolve_fresh_config_for_field("VAD_LOW_FLOOR_STREAK", "5")
    assert coerced_value == 5
    assert cfg.VAD_LOW_FLOOR_STREAK == 5


def test_resolve_fresh_config_for_field_bool_round_trip() -> None:
    cfg, coerced_value = _resolve_fresh_config_for_field("PDF_REPORT_ENABLED", "false")
    assert coerced_value is False
    assert cfg.PDF_REPORT_ENABLED is False


def test_resolve_fresh_config_for_field_two_fresh_configs_resolve_differently() -> None:
    """PM-6, generalized: two fresh Config()s built for different knob
    values in the same run must actually resolve differently -- not share
    a cached/module-level value. Mirrors
    test_efficacy_vad_streak_variation.py's streak-only version of this
    check."""
    cfg1, coerced1 = _resolve_fresh_config_for_field("VAD_LOW_FLOOR_STREAK", "1")
    cfg2, coerced2 = _resolve_fresh_config_for_field("VAD_LOW_FLOOR_STREAK", "3")

    assert cfg1.VAD_LOW_FLOOR_STREAK == 1
    assert cfg2.VAD_LOW_FLOOR_STREAK == 3
    assert coerced1 != coerced2
    assert cfg1.VAD_LOW_FLOOR_STREAK != cfg2.VAD_LOW_FLOOR_STREAK


def test_resolve_fresh_config_for_field_broken_env_override_raises() -> None:
    """VAD_SILENCE_THRESHOLD is a plain dataclass field with NO env-var
    support (no default_factory/_parse_* helper reading
    SCARECROW_VAD_SILENCE_THRESHOLD) -- setting that env var is silently
    ignored by Config(). The round-trip assert must catch this loudly
    (AssertionError), not let a --knob value silently no-op through an
    entire sweep run."""
    with pytest.raises(AssertionError, match="env override missing or broken"):
        _resolve_fresh_config_for_field("VAD_SILENCE_THRESHOLD", "0.999")


# ---------------------------------------------------------------------------
# _parse_knob_arg -- the --knob argparse type= callback.
# ---------------------------------------------------------------------------


def test_parse_knob_arg_single_value() -> None:
    assert _parse_knob_arg("PDF_RENDER_TIMEOUT_SECONDS=0.001") == (
        "PDF_RENDER_TIMEOUT_SECONDS",
        ["0.001"],
    )


def test_parse_knob_arg_multiple_values() -> None:
    assert _parse_knob_arg("VAD_LOW_FLOOR_STREAK=1,2,3") == (
        "VAD_LOW_FLOOR_STREAK",
        ["1", "2", "3"],
    )


def test_parse_knob_arg_strips_whitespace() -> None:
    assert _parse_knob_arg(" VAD_LOW_FLOOR_STREAK = 1, 2 , 3 ") == (
        "VAD_LOW_FLOOR_STREAK",
        ["1", "2", "3"],
    )


def test_parse_knob_arg_missing_equals_raises() -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="expected FIELD=v1,v2"):
        _parse_knob_arg("VAD_LOW_FLOOR_STREAK")


def test_parse_knob_arg_empty_field_name_raises() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        _parse_knob_arg("=1,2,3")


def test_parse_knob_arg_empty_values_raises() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        _parse_knob_arg("VAD_LOW_FLOOR_STREAK=")


# ---------------------------------------------------------------------------
# _resolve_knob_selection -- --knob vs. deprecated --streak/--sweep aliases.
# ---------------------------------------------------------------------------


def test_resolve_knob_selection_defaults_to_vad_low_floor_streak() -> None:
    assert _resolve_knob_selection(
        knob=None, streak=None, sweep=False, default_streak=2
    ) == ("VAD_LOW_FLOOR_STREAK", ["2"])


def test_resolve_knob_selection_sweep_alias() -> None:
    assert _resolve_knob_selection(
        knob=None, streak=None, sweep=True, default_streak=2
    ) == ("VAD_LOW_FLOOR_STREAK", ["1", "2", "3"])


def test_resolve_knob_selection_streak_alias() -> None:
    assert _resolve_knob_selection(
        knob=None, streak=[1, 2, 4], sweep=False, default_streak=2
    ) == ("VAD_LOW_FLOOR_STREAK", ["1", "2", "4"])


def test_resolve_knob_selection_knob_passthrough() -> None:
    knob = ("PDF_RENDER_TIMEOUT_SECONDS", ["0.001", "1.0"])
    assert (
        _resolve_knob_selection(knob=knob, streak=None, sweep=False, default_streak=2)
        == knob
    )


def test_resolve_knob_selection_sweep_takes_precedence_over_streak_and_knob() -> None:
    """argparse's mutually-exclusive group (see main()) prevents more than
    one of knob/streak/sweep from actually being set on a real CLI
    invocation; this just documents/locks the resolution order for a
    caller that doesn't go through argparse."""
    assert _resolve_knob_selection(
        knob=("SOME_FIELD", ["x"]), streak=[9], sweep=True, default_streak=2
    ) == ("VAD_LOW_FLOOR_STREAK", ["1", "2", "3"])


# ---------------------------------------------------------------------------
# _print_sweep_table -- smoke test, generalized column label.
# ---------------------------------------------------------------------------


def test_print_sweep_table_smoke(capsys: pytest.CaptureFixture[str]) -> None:
    """Must not crash on a non-int (float) knob's totals dict, and the
    swept field's name must appear as the column label."""
    _print_sweep_table("PDF_RENDER_TIMEOUT_SECONDS", {0.001: 5, 1.0: 2})
    out = capsys.readouterr().out
    assert "PDF_RENDER_TIMEOUT_SECONDS" in out
    assert "0.001" in out
    assert "5" in out
