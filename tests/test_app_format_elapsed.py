"""Unit tests for the shared `_format_elapsed` helper.

Regression coverage for the extraction of duplicated h/m/s formatting logic
that previously lived independently in InfoBar.render, _transcript_divider,
and _collect_shutdown_metrics (all three used byte-identical code). See
tests/test_app_infobar.py, tests/test_app_shutdown.py, and
tests/test_app_vad_events.py for coverage of the call sites themselves.
"""

from __future__ import annotations

from scarecrow.shutdown import _format_elapsed


def test_format_elapsed_zero() -> None:
    assert _format_elapsed(0) == "00:00:00"


def test_format_elapsed_seconds_only() -> None:
    assert _format_elapsed(5) == "00:00:05"


def test_format_elapsed_minutes_and_seconds() -> None:
    assert _format_elapsed(125) == "00:02:05"


def test_format_elapsed_hours_minutes_seconds() -> None:
    assert _format_elapsed(3661) == "01:01:01"


def test_format_elapsed_exact_hour_boundary() -> None:
    assert _format_elapsed(3600) == "01:00:00"


def test_format_elapsed_multi_digit_hours() -> None:
    assert _format_elapsed(36000) == "10:00:00"
